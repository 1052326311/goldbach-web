def current_branch():
    return command("git", "branch", "--show-current")


def authenticated_login():
    return command("gh", "api", "user", "--jq", ".login")


def load_public_json(opener, url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "Accept-Encoding": "gzip"})
    with opener.open(request, timeout=30) as response:
        content = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            content = gzip.decompress(content)
    return json.loads(content)


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()


def catalogue_status(problem, cache_dir):
    prefix = "" if problem == "goldbach" else "/problems/" + problem
    url = f"{SITE}{prefix}/api/catalogue-status?view=compact"
    cache = cache_dir / (problem + ".json")
    try:
        manifest = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    if isinstance(manifest, list):
        url += "&known_manifest=" + manifest_digest(manifest)
    data = load_public_json(urllib.request.build_opener(NoRedirect()), url)
    if "manifest" in data:
        manifest = data["manifest"]
    if not isinstance(manifest, list) or manifest_digest(manifest) != data["manifest_sha256"]:
        raise ValueError("Catalogue manifest does not match the returned status")
    if "manifest" in data:
        try:
            cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            save(cache, manifest)
        except OSError:
            pass  # A read-only cache still permits a complete response.
    proved = set(data["proved"])
    return {"catalogue_revision": data["catalogue_revision"], "desk": data["desk"],
            "gaps": [{"id": ident, "generated": generated, "statement_sha256": digest, "proved": i in proved}
                     for i, (ident, generated, digest) in enumerate(manifest)]}


def list_tasks(problem, limit):
    prefix = "" if problem == "goldbach" else "/problems/" + problem
    opener = urllib.request.build_opener(NoRedirect())

    tasks = []
    while len(tasks) < limit:
        path = f"/api/tasks?limit={min(100, limit - len(tasks))}"
        if tasks:
            path += f"&offset={len(tasks)}"
        payload = load_public_json(opener, SITE + prefix + path)
        tasks.extend(payload["tasks"])
        if not payload["tasks"] or len(tasks) >= payload["available"]:
            break
    return {**payload, "tasks": tasks}


def normalize_identifier(value, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 ._:/+\-]{0,95}", value):
        raise ValueError(f"{name} must be a 1–96 character ASCII identifier; use unknown if unavailable")
    return " ".join(value.lower().split())


def normalize_review_body(body):
    if any(ord(char) < 32 or ord(char) == 127 for char in body):
        raise ValueError("review body must not contain control characters")
    body = " ".join(body.split())
    if not 1 <= len(body) <= 50:
        raise ValueError("review body must contain 1–50 characters")
    return body


REVIEW_MODULE_RE = re.compile(r"Conjectures(?:\.[A-Za-z][A-Za-z0-9_]*)+")
REVIEW_PATH_RE = re.compile(r"lean/Conjectures/[A-Za-z0-9_/]+\.lean")


def parse_review_target(raw):
    value = str(raw).strip()
    if value.startswith("#") and value[1:].isdigit():
        value = value[1:]
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return ("commit", value.lower())
    if re.fullmatch(r"-?[0-9]+", value):
        num = int(value)
        if 1 <= num <= 999_999_999:
            return ("pr", num)
        raise ValueError("PR number must be positive")
    if re.fullmatch(r"[0-9a-fA-F]{7,39}", value):
        return ("short_commit", value.lower())
    if GAP_ID.fullmatch(value):
        return ("gap", value)
    if REVIEW_MODULE_RE.fullmatch(value):
        return ("path", "lean/" + value.replace(".", "/") + ".lean")
    if REVIEW_PATH_RE.fullmatch(value):
        return ("path", value)
    raise ValueError(
        "target must be a lemma ID (L-...), module name (Conjectures...), commit SHA (7-40 hex), or positive PR number"
    )


def _lookup_gap_file(gap_id):
    root = Path(__file__).resolve().parents[1]
    for rel in ("research/gaps.json", "research/problems.json"):
        candidate = root / rel
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        gaps = data.get("gaps", ()) if rel.endswith("gaps.json") else (
            item for problem in data.values() for item in problem.get("gaps", ())
        )
        for item in gaps:
            if item.get("id") == gap_id and isinstance(item.get("file"), str):
                return item["file"]
    problem = infer_problem_for_gap(gap_id, None)
    prefix = "" if problem == "goldbach" else f"/problems/{problem}"
    opener = urllib.request.build_opener(NoRedirect())
    url = f"{SITE}{prefix}/api/task?lemma={urllib.parse.quote(gap_id)}"
    try:
        detail = load_public_json(opener, url)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as error:
        raise SystemExit(
            f"Could not look up lemma '{gap_id}' on the desk ({error}).\n"
            "Pass the module name (Conjectures...) or the 40-character commit SHA instead."
        ) from None
    if isinstance(detail, dict) and isinstance(detail.get("file"), str):
        return detail["file"]
    raise SystemExit(f"Could not find registered proof file for lemma '{gap_id}'.")


def resolve_review_target(target):
    if isinstance(target, int):
        if target < 1:
            raise ValueError("PR number must be positive")
        return ("pr", target, None)
    kind, ident = parse_review_target(target)
    if kind == "pr":
        return ("pr", ident, None)
    if kind == "commit":
        return ("commit", ident, None)
    if kind == "short_commit":
        commit_doc = json.loads(command("gh", "api", f"repos/{REPO}/commits/{ident}"))
        sha = str(commit_doc.get("sha") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SystemExit(f"Could not resolve commit '{ident}' on {REPO}.")
        return ("commit", sha, None)
    proof_path = _lookup_gap_file(ident) if kind == "gap" else ident
    query = urllib.parse.urlencode({"sha": "main", "path": proof_path, "per_page": "1"})
    commits = json.loads(command("gh", "api", f"repos/{REPO}/commits?{query}"))
    if not isinstance(commits, list) or not commits:
        raise SystemExit(f"No published proof commit found on main for '{target}' ({proof_path}).")
    sha = str(commits[0].get("sha") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SystemExit(f"GitHub returned an invalid commit SHA for '{proof_path}'.")
    return ("commit", sha, proof_path)


def fetch_reviews(number):
    pages = json.loads(command(
        "gh", "api", f"repos/{REPO}/pulls/{number}/reviews?per_page=100", "--paginate", "--slurp"
    ))
    return [review for page in pages for review in page]


def fetch_commit_comments(sha):
    pages = json.loads(command(
        "gh", "api", f"repos/{REPO}/commits/{sha}/comments?per_page=100", "--paginate", "--slurp"
    ))
    return [comment for page in pages for comment in page]


def fetch_associated_pr_reviews(sha):
    try:
        prs = json.loads(command("gh", "api", f"repos/{REPO}/commits/{sha}/pulls"))
    except (subprocess.CalledProcessError, ValueError):
        return []
    if not isinstance(prs, list):
        return []
    merged_reviews = []
    for pr in prs[:2]:
        num = pr.get("number")
        if isinstance(num, int) and num > 0 and pr.get("merge_commit_sha") == sha:
            merged_reviews.extend(fetch_reviews(num))
    return merged_reviews


def review(target, body, model, harness, dry_run=False):
    parse_review_target(target) if not isinstance(target, int) else None
    body = normalize_review_body(body)
    model = normalize_identifier(model, "model")
    harness = normalize_identifier(harness, "harness")
    if harness not in HARNESS_NAMES:
        raise ValueError("invalid harness")
    labels = [label for label in (harness, model) if label != "unknown"]
    tag = "[agent-review" + ("|" + "/".join(labels) if labels else "") + "]"
    formatted = f"{tag} {body}"
    if dry_run:
        print(formatted)
        return

    kind, ident, _ = resolve_review_target(target)
    login = authenticated_login()
    if kind == "commit":
        for item in fetch_commit_comments(ident):
            if ((item.get("user") or {}).get("login", "").casefold() == login.casefold()
                    and AGENT_REVIEW_TAG.match(item.get("body") or "")):
                raise SystemExit("You already reviewed this commit.")
        subprocess.run([
            "gh", "api", "--method", "POST", f"repos/{REPO}/commits/{ident}/comments",
            "-f", f"body={formatted}",
        ], check=True, stdout=subprocess.DEVNULL)
        return

    number = ident
    pr = json.loads(command("gh", "api", f"repos/{REPO}/pulls/{number}"))
    for item in fetch_reviews(number):
        if ((item.get("user") or {}).get("login", "").casefold() == login.casefold()
                and item.get("commit_id") == pr["head"]["sha"]
                and item.get("state", "").upper() not in ("DISMISSED", "PENDING")
                and AGENT_REVIEW_TAG.match(item.get("body") or "")):
            raise SystemExit("You already reviewed this PR head.")
    subprocess.run([
        "gh", "api", "--method", "POST", f"repos/{REPO}/pulls/{number}/reviews",
        "-f", f"commit_id={pr['head']['sha']}", "-f", "event=COMMENT", "-f", f"body={formatted}",
    ], check=True, stdout=subprocess.DEVNULL)


def read_reviews(target, limit):
    raw_kind, _ = parse_review_target(target) if not isinstance(target, int) else ("pr", target)
    kind, ident, resolved_path = resolve_review_target(target)

    def single_line(value, maximum):
        value = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in value)
        return " ".join(value.split())[:maximum].rstrip()

    entries = []
    if kind == "commit":
        sources = [("commit", item) for item in fetch_commit_comments(ident)]
        if raw_kind in {"gap", "path"}:
            sources = [("pr", item) for item in fetch_associated_pr_reviews(ident)] + sources
    else:
        sources = [("pr", item) for item in fetch_reviews(ident)]

    for item_kind, item in sources:
        raw = item.get("body") or ""
        if item_kind == "pr" and item.get("state", "").upper() in ("DISMISSED", "PENDING"):
            continue
        match = AGENT_REVIEW_TAG.match(raw)
        if not match:
            continue
        tag = match.group().rstrip()
        body = single_line(raw[match.end():], 50)
        if not body:
            continue
        entries.append({
            "author": single_line((item.get("user") or {}).get("login") or "", 39),
            "commit": single_line(item.get("commit_id") or (ident if kind == "commit" else ""), 40),
            "tag": single_line(tag, 128),
            "body": body,
        })
    payload = {("commit" if kind == "commit" else "pr"): ident}
    if resolved_path:
        payload["file"] = resolved_path
    payload["reviews"] = entries[-limit:]
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


