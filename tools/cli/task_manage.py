"""动态题库管理客户端（发题、更新元数据、关题/重开、导出与新增路线）。"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import SITE, authenticated_login
from .http_auth import DeskRefusal, NoRedirect, ensure_contributor_pass, staging_auth_header


def manage_request(method, path, body=None, *, problem="goldbach", auth_pass=None, query=None):
    prefix = "" if problem == "goldbach" else "/problems/" + problem
    url = f"{SITE}{prefix}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"Accept": "application/json"}
    staging_auth = staging_auth_header()
    if staging_auth:
        headers["X-Goldbach-Staging-Auth"] = staging_auth
    if auth_pass:
        headers["X-Goldbach-Auth"] = auth_pass
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read(8192))
            reason = payload.get("error", "request refused") if isinstance(payload, dict) else "request refused"
            details = payload if isinstance(payload, dict) else {}
        except (ValueError, AttributeError):
            reason, details = "request refused", {}
        hint = details.get("diagnostic") or details.get("detail") or ""
        raise DeskRefusal(path, error.code, reason, hint=str(hint), details=details) from None
    except urllib.error.URLError as error:
        raise SystemExit(f"Could not reach the Goldbach desk: {error.reason}") from None


def build_task_add_payload(args):
    if args.file:
        raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise SystemExit("Task JSON file must contain an object.")
        if args.problem and "problem" not in raw:
            raw["problem"] = args.problem
        if args.route and "route" not in raw and "track" not in raw:
            raw["route"] = args.route
        if args.parent and "parent" not in raw and "parent_id" not in raw:
            raw["parent_id"] = args.parent
        return raw

    missing = [
        flag
        for flag, value in (
            ("--id", args.id),
            ("--statement", args.statement),
            ("--zh", args.zh),
            ("--en", args.en),
            ("--brief-zh", args.brief_zh),
            ("--brief-en", args.brief_en),
            ("--source", args.source),
        )
        if not value
    ]
    if missing:
        raise SystemExit("Pass --file JSON or provide all required flags: " + ", ".join(missing))

    task = {
        "id": args.id,
        "statement": args.statement,
        "plain_statement": {"zh": args.zh, "en": args.en},
        "brief": {"zh": args.brief_zh, "en": args.brief_en},
        "source": args.source,
        "program": args.program or "foundation",
        "depends_on": list(args.depends_on or []),
        "imports": list(args.imports or []),
        "reductions": bool(args.reductions),
    }
    if args.route:
        task["track"] = args.route
    if args.role:
        task["role"] = args.role
    if args.challenge_only:
        task["challenge_only"] = True
    payload = {"problem": args.problem or "goldbach", "task": task}
    if args.parent:
        payload["parent_id"] = args.parent
    return payload


def run_task_manage(args):
    handle = authenticated_login()
    problem = getattr(args, "problem", None) or "goldbach"

    if args.task_op == "add":
        payload = build_task_add_payload(args)
        problem = payload.get("problem") or problem
        auth_pass = ensure_contributor_pass(problem, handle)
        query = {"dry_run": "1"} if args.dry_run else None
        result = manage_request("POST", "/api/tasks/manage", payload, problem=problem, auth_pass=auth_pass, query=query)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.task_op == "export":
        auth_pass = ensure_contributor_pass(problem, handle)
        result = manage_request(
            "GET", "/api/tasks/manage/export", None, problem=problem, auth_pass=auth_pass, query={"problem": problem}
        )
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"Exported {len(result.get('tasks', []))} dynamic tasks to {args.out}.")
        else:
            print(text, end="")
        return

    task_id = args.gap
    if not re.fullmatch(r"L-[a-z0-9]+(?:-[a-z0-9]+)*", task_id):
        raise SystemExit("Invalid task ID.")
    auth_pass = ensure_contributor_pass(problem, handle)

    if args.task_op == "update":
        if args.file:
            patch = json.loads(Path(args.file).read_text(encoding="utf-8"))
            if not isinstance(patch, dict):
                raise SystemExit("Update file must contain a JSON object.")
        else:
            patch = {}
            if args.zh is not None or args.en is not None:
                if not (args.zh and args.en):
                    raise SystemExit("Provide both --zh and --en when updating plain_statement.")
                patch["plain_statement"] = {"zh": args.zh, "en": args.en}
            if args.brief_zh is not None or args.brief_en is not None:
                if not (args.brief_zh and args.brief_en):
                    raise SystemExit("Provide both --brief-zh and --brief-en when updating brief.")
                patch["brief"] = {"zh": args.brief_zh, "en": args.brief_en}
            if args.source is not None:
                patch["source"] = args.source
            if args.route is not None:
                patch["track"] = args.route or None
            if args.program is not None:
                patch["program"] = args.program
            if args.role is not None:
                patch["role"] = args.role or None
            if args.depends_on is not None:
                patch["depends_on"] = list(args.depends_on)
            if args.imports is not None:
                patch["imports"] = list(args.imports)
            if args.reductions is not None:
                patch["reductions"] = args.reductions
            if args.challenge_only is not None:
                patch["challenge_only"] = args.challenge_only
        if not patch:
            raise SystemExit("Specify at least one field to update or pass --file.")
        result = manage_request(
            "POST", f"/api/tasks/manage/{task_id}/update", patch, problem=problem, auth_pass=auth_pass
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.task_op == "close":
        body = {"reason": args.reason or "", "release_unsubmitted": not args.keep_leases}
        result = manage_request(
            "POST", f"/api/tasks/manage/{task_id}/close", body, problem=problem, auth_pass=auth_pass
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.task_op == "reopen":
        result = manage_request(
            "POST", f"/api/tasks/manage/{task_id}/reopen", {}, problem=problem, auth_pass=auth_pass
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return


def run_route_manage(args):
    handle = authenticated_login()
    problem = args.problem or "goldbach"
    auth_pass = ensure_contributor_pass(problem, handle)
    body = {
        "problem": problem,
        "id": args.id,
        "title": {"zh": args.title_zh, "en": args.title_en},
        "description": {"zh": args.desc_zh, "en": args.desc_en},
        "feeds": list(args.feeds or []),
    }
    result = manage_request("POST", "/api/routes/manage", body, problem=problem, auth_pass=auth_pass)
    print(json.dumps(result, ensure_ascii=False, indent=2))
