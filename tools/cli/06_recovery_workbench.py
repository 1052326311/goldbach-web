def infer_problem_for_gap(requested, problem):
    if problem is not None:
        return problem
    if not requested or requested.startswith("L-goldbach-"):
        return "goldbach"
    generated = re.fullmatch(r"L-([a-z]+(?:-[a-z]+)*)-cut-[0-9a-f]{24}", requested)
    if generated:
        return generated[1]
    problems_file = Path(__file__).resolve().parents[1] / "research" / "problems.json"
    if problems_file.is_file():
        try:
            problems = json.loads(problems_file.read_text(encoding="utf-8"))
            for slug, config in problems.items():
                if any(task["id"] == requested for task in config.get("gaps", ())):
                    return slug
        except (OSError, ValueError):
            pass
    return "goldbach"


def recover_lease(
    reason, *, problem=None, gap=None, kind=None, release_all=False, gist=None, challenge_token=None, expires_at=None
):
    if reason not in RELEASE_REASONS:
        raise SystemExit(f"Invalid release reason '{reason}'; choose from: {', '.join(sorted(RELEASE_REASONS))}")
    problem = infer_problem_for_gap(gap, problem)
    handle = authenticated_login()
    scope = {"handle": handle}
    if gap:
        scope["gap"] = gap
    if kind:
        scope["kind"] = kind
    if release_all:
        scope["all"] = True

    if gist is None:
        # Same-machine checkouts that were deleted still have their bearer token in the user state dir;
        # release directly via Bearer token first without touching GitHub Gists or rate limits.
        local_released = []
        try:
            store = user_lease_store_path()
            entries = json.loads(store.read_text(encoding="utf-8")) if store.is_file() else []
        except (OSError, ValueError):
            entries = []
        if isinstance(entries, list):
            matching = [
                item for item in entries
                if isinstance(item, dict)
                and str(item.get("handle", "")).casefold() == handle.casefold()
                and item.get("problem", "goldbach") == problem
                and (not gap or item.get("gap") in (None, gap))
                and (not kind or item.get("kind", "prove") == kind)
                and isinstance(item.get("token"), str)
                and LEASE_TOKEN.fullmatch(item["token"])
            ]
            if len(matching) == 1 or gap or release_all:
                for item in matching:
                    if release_quietly(item["token"], problem=problem, reason=reason):
                        local_released.append(item.get("gap") or "unclassified")
        if local_released:
            try:
                desk("recover-challenge", scope, problem=problem)
            except DeskRefusal as refusal:
                if refusal.reason == "no_unsubmitted_lease":
                    gaps_label = ", ".join(g for g in local_released if g != "unclassified")
                    suffix = f" ({gaps_label})" if gaps_label else ""
                    print(f"Recovered and returned {len(local_released)} unsubmitted assignment(s) to the desk{suffix}.")
                    return

    if gist is not None:
        if not challenge_token or expires_at is None or expires_at < 1:
            raise SystemExit("Provide --challenge <TOKEN> and --expires <UNIX_TIMESTAMP> alongside --gist.")
        result = desk(
            "recover",
            {
                **scope,
                "challenge": challenge_token,
                "gist": gist,
                "expires_at": expires_at,
                "reason": reason,
            },
            problem=problem,
        )
    else:
        try:
            challenge = desk("recover-challenge", scope, problem=problem)
        except DeskRefusal as refusal:
            if refusal.reason == "multiple_unsubmitted_leases":
                items = ", ".join(f"{item['gap']} ({item['kind']})" for item in refusal.details.get("leases", ()))
                raise SystemExit(
                    f"Multiple unsubmitted leases found ({items}); pass --gap <LEMMA_ID> or --all."
                ) from None
            raise
        payload = json.dumps({
            "description": "Goldbach Research temporary lease recovery proof",
            "public": False,
            "files": {challenge["filename"]: {"content": challenge["proof_text"]}},
        }).encode("utf-8")
        try:
            created_raw = subprocess.check_output(
                ["gh", "api", "gists", "--method", "POST", "--input", "-"],
                input=payload, stderr=subprocess.PIPE,
            )
            gist_id = str(json.loads(created_raw)["id"]).lower()
            if not re.fullmatch(r"[a-f0-9]{32}", gist_id):
                raise ValueError("unexpected gist id")
        except (subprocess.CalledProcessError, KeyError, ValueError):
            manual = f"python tools/goldbach.py release --recover {reason}"
            if problem != "goldbach":
                manual += f" --problem {problem}"
            if gap:
                manual += f" --gap {gap}"
            if kind:
                manual += f" --kind {kind}"
            if release_all:
                manual += " --all"
            manual += (
                f" --gist <GIST_URL> --challenge {challenge['challenge']}"
                f" --expires {challenge['expires_at']}"
            )
            raise SystemExit(
                "Could not create a temporary Gist automatically via `gh` (missing `gist` token scope).\n"
                f"Create a secret Gist at https://gist.github.com/ named `{challenge['filename']}` with exact text:\n"
                f"  {challenge['proof_text']}\n"
                f"Then run:\n  {manual}"
            ) from None
        try:
            result = desk(
                "recover",
                {
                    **scope,
                    "challenge": challenge["challenge"],
                    "gist": gist_id,
                    "expires_at": challenge["expires_at"],
                    "reason": reason,
                },
                problem=problem,
            )
        finally:
            subprocess.run(
                ["gh", "api", "--method", "DELETE", f"gists/{gist_id}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )

    try:
        git_dir = Path(command("git", "rev-parse", "--absolute-git-dir"))
        pending_file = pending_claim_path(git_dir / "goldbach-lease.json")
        if pending_file.is_file():
            pending = json.loads(pending_file.read_text(encoding="utf-8"))
            if pending.get("problem", "goldbach") == problem and (not gap or pending.get("gap") == gap):
                pending_file.unlink(missing_ok=True)
    except (subprocess.CalledProcessError, OSError, ValueError):
        pass

    gaps = ", ".join(result.get("gaps") or ())
    suffix = f" ({gaps})" if gaps else ""
    print(f"Recovered and returned {result.get('count', 0)} unsubmitted assignment(s) to the desk{suffix}.")


def release_checkout_lease(path, state, reason):
    """Release the checkout lease on the desk, cleaning up local state even if already terminal."""
    terminal_reason = None
    try:
        desk("release", {"reason": reason}, state["token"], problem=state.get("problem", "goldbach"))
    except DeskRefusal as refusal:
        if refusal.reason in {"invalid_lease", "lease_released", "lease_expired", "lease_completed"}:
            terminal_reason = refusal.reason
        else:
            raise
    forget_user_lease(state["token"])
    path.unlink(missing_ok=True)
    if terminal_reason:
        print(f"Cleared local checkout lease (desk reported: {terminal_reason}).")
    else:
        print("Unfinished assignment returned to the desk.")
    gap = state.get("gap")
    if isinstance(gap, dict) and isinstance(gap.get("file"), str):
        stub = gap["file"]
        if remove_released_stub(gap, state.get("kind", "prove")):
            print(f"Removed the generated stub {stub}; the worktree can be claimed again.")
        elif Path(stub).exists():
            print(f"Note: {stub} was left in place (tracked or edited); remove it before claiming again.")


def workbench_request(state, action, instance):
    return desk("workbench-" + action, {"instance_id": instance}, state["token"],
                problem=state.get("problem", "goldbach"))


def run_workbench(state, argv, instance):
    """Report only while the foreground worker is running. Keep research alive on desk outages."""
    worker = subprocess.Popen(argv)
    try:
        while worker.poll() is None:
            try:
                workbench_request(state, "poll", instance)
            except DeskRefusal as error:
                print(error, file=sys.stderr)
                if error.status in {400, 401, 403, 410}:
                    return worker.wait()
            except (SystemExit, OSError, ValueError) as error:
                print(error, file=sys.stderr)
            try:
                return worker.wait(timeout=60)
            except subprocess.TimeoutExpired:
                continue
        return worker.returncode
    finally:
        if worker.poll() is None:
            worker.terminate()
            try:
                worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
        try:
            workbench_request(state, "close", instance)
        except (SystemExit, OSError, ValueError) as error:
            print(error, file=sys.stderr)


