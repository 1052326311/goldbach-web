"""Dynamic DB-backed task catalogue, publisher allowlist, validation, and management APIs."""

from graphlib import CycleError, TopologicalSorter
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
import urllib.error
import urllib.request

try:
    import reductions
    from web.desk.protocol import verify_contributor_pass
    from web.logging_util import emit_event
except ImportError:
    from . import reductions
    from .web.desk.protocol import verify_contributor_pass
    from .web.logging_util import emit_event


SCHEMA = """
CREATE TABLE IF NOT EXISTS dynamic_tasks (
    id TEXT PRIMARY KEY,
    module TEXT NOT NULL UNIQUE,
    file TEXT NOT NULL UNIQUE,
    statement TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    descriptor_json TEXT NOT NULL,
    claims_closed INTEGER NOT NULL DEFAULT 0,
    closed_reason TEXT,
    author_uid INTEGER NOT NULL,
    author_handle TEXT NOT NULL,
    lean_checked_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dynamic_tasks_stmt_sha ON dynamic_tasks(statement_sha256);
CREATE INDEX IF NOT EXISTS idx_dynamic_tasks_module ON dynamic_tasks(module);
CREATE TABLE IF NOT EXISTS dynamic_routes (
    id TEXT PRIMARY KEY,
    descriptor_json TEXT NOT NULL,
    author_uid INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dynamic_task_audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_uid INTEGER NOT NULL,
    actor_handle TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dynamic_task_audit_task ON dynamic_task_audit(task_id, seq DESC);
"""

MAX_BATCH_TASKS = 16
MAX_BODY_BYTES = 128 * 1024
MAX_STATEMENT_LEN = 4000
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
TASK_ID_RE = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
PROOF_MODULE_RE = re.compile(r"Conjectures\.[A-Z][A-Za-z0-9_]*\.[A-Z][A-Za-z0-9_]*", re.ASCII)
IMPORT_MODULE_RE = re.compile(r"(?:ResearchSupport|Conjectures)(?:\.[A-Za-z][A-Za-z0-9_]*)+", re.ASCII)
FORBIDDEN_STATEMENT_WORDS = re.compile(
    r"\b(?:sorry|admit|axiom|opaque|unsafe|partial|native_decide|bv_decide|ofReduce|reduceNat|reduceBool)\b",
    re.ASCII,
)
REFUTATION_DESKS = frozenset({
    "goldbach",
    "twin-primes",
    "quadratic-primes",
    "no-three-in-line",
    "square-packing",
    "log-rank",
    "joshi-abc",
})
UPDATABLE_FIELDS = frozenset({
    "plain_statement",
    "brief",
    "source",
    "track",
    "program",
    "role",
    "imports",
    "depends_on",
    "reductions",
    "challenge_only",
})
FROZEN_FIELDS = frozenset({"id", "module", "file", "statement", "statement_sha256"})

_ALLOWLIST_LOCK = Lock()
_ALLOWLIST_CACHE = {}


def proof_location(slug: str, ident: str) -> dict:
    """Derive canonical Lean module and file path from desk slug and task ID."""
    prefix = f"L-{slug}-"
    suffix = ident.removeprefix(prefix)
    if suffix == ident or not SLUG_RE.fullmatch(suffix) or len(ident) > 64:
        raise ValueError(f"Invalid task ID for {slug}: {ident}")

    def pascal(words: str) -> str:
        return "".join(word.capitalize() for word in words.split("-"))

    name = pascal(re.sub(r"(?<=\d)-(?=\d)", "-part-", suffix))
    if name[0].isdigit():
        name = "Lemma" + name
    module = f"Conjectures.{pascal(slug)}.{name}"
    return {"module": module, "file": f"lean/{module.replace('.', '/')}.lean"}


def normalize_statement(statement: str) -> str:
    return re.sub(r"\s+", " ", statement.strip())


def statement_digest(statement: str) -> str:
    return reductions.digest(statement)


def normalized_statement_digest(statement: str) -> str:
    return reductions.digest(normalize_statement(statement))


def _numeric_pattern(statement: str):
    tokens = re.findall(r"\w+|[^\w\s]", statement)
    return tuple(None if t.isascii() and t.isdecimal() else t for t in tokens)


def _balanced_delimiters(text: str) -> bool:
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    for ch in text:
        if ch in "([{":
            stack.append(ch)
        elif ch in pairs:
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def check_statement_syntax(statement: str) -> str | None:
    if not isinstance(statement, str) or not statement.strip():
        return "statement must be a non-empty string"
    if len(statement) > MAX_STATEMENT_LEN:
        return f"statement exceeds {MAX_STATEMENT_LEN} characters"
    if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in statement):
        return "statement contains control characters"
    if '"' in statement or "«" in statement or "»" in statement:
        return "statement cannot contain quotes or guillemets"
    match = FORBIDDEN_STATEMENT_WORDS.search(statement)
    if match:
        return f"statement contains forbidden keyword {match.group(0)!r}"
    if not _balanced_delimiters(statement):
        return "statement has unbalanced brackets or parentheses"
    return None


def _is_bilingual(value) -> bool:
    return (
        isinstance(value, dict)
        and set(value.keys()) == {"zh", "en"}
        and all(isinstance(value[k], str) and 0 < len(value[k].strip()) <= 2000 for k in ("zh", "en"))
    )


def _table_exists(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _descriptor_from_row(descriptor_json: str, claims_closed: int, closed_reason: str | None) -> dict:
    gap = {**json.loads(descriptor_json), "parallel": True, "dynamic": True}
    if claims_closed:
        gap["claims_closed"] = True
        if closed_reason:
            gap["claims_closed_reason"] = closed_reason
    else:
        gap.pop("claims_closed", None)
        gap.pop("claims_closed_reason", None)
    return gap


def load_dynamic_tasks(conn) -> dict:
    if not _table_exists(conn, "dynamic_tasks"):
        return {}
    return {
        key: _descriptor_from_row(data, closed, reason)
        for key, data, closed, reason in conn.execute(
            "SELECT id, descriptor_json, claims_closed, closed_reason FROM dynamic_tasks"
        )
    }


def load_dynamic_task(conn, gap_id: str) -> dict | None:
    if not _table_exists(conn, "dynamic_tasks"):
        return None
    row = conn.execute(
        "SELECT descriptor_json, claims_closed, closed_reason FROM dynamic_tasks WHERE id = ?",
        (gap_id,),
    ).fetchone()
    if row is None:
        return None
    return _descriptor_from_row(row[0], row[1], row[2])


def load_dynamic_task_by_module(conn, module: str) -> dict | None:
    if not _table_exists(conn, "dynamic_tasks"):
        return None
    row = conn.execute(
        "SELECT descriptor_json, claims_closed, closed_reason FROM dynamic_tasks WHERE module = ?",
        (module,),
    ).fetchone()
    if row is None:
        return None
    return _descriptor_from_row(row[0], row[1], row[2])


def load_dynamic_routes(conn) -> list[dict]:
    if not _table_exists(conn, "dynamic_routes"):
        return []
    return [
        json.loads(row[0])
        for row in conn.execute("SELECT descriptor_json FROM dynamic_routes ORDER BY created_at, id")
    ]


def _parse_uid_tokens(text: str) -> set[int]:
    uids = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0]
        for token in re.split(r"[\s,]+", line.strip()):
            if not token:
                continue
            if re.fullmatch(r"[1-9][0-9]{0,18}", token):
                uids.add(int(token))
    return uids


def allowed_publisher_uids(creds_dir=None) -> set[int]:
    """Read allowed publisher GitHub UIDs from hot-reloaded credentials file + env var."""
    uids = _parse_uid_tokens(os.environ.get("GOLDBACH_TASK_PUBLISHER_UIDS", ""))
    file_path = None
    env_file = os.environ.get("GOLDBACH_TASK_PUBLISHER_FILE", "").strip()
    if env_file:
        file_path = Path(env_file)
    elif creds_dir is not None:
        file_path = Path(creds_dir) / "task-publisher-uids"
    if file_path is not None:
        try:
            st = file_path.stat()
            cache_key = str(file_path)
            with _ALLOWLIST_LOCK:
                cached = _ALLOWLIST_CACHE.get(cache_key)
                if cached is None or cached[0] != (st.st_mtime_ns, st.st_size):
                    parsed = _parse_uid_tokens(file_path.read_text(encoding="utf-8"))
                    _ALLOWLIST_CACHE[cache_key] = ((st.st_mtime_ns, st.st_size), parsed)
                else:
                    parsed = cached[1]
            uids |= parsed
        except OSError:
            pass
    return uids


def _authenticate_publisher(app, desk, headers, now):
    auth = headers.get("X-Goldbach-Auth")
    verified = verify_contributor_pass(app.SECRET, auth, now) if auth else None
    if verified is None:
        return None, (401, {"error": "contributor_auth_required"})
    uid, handle = verified
    ban = desk.ban_status(uid, handle, now)
    if ban is not None:
        return None, (
            403,
            {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            },
        )
    allowlist = allowed_publisher_uids(getattr(app, "CREDS", None))
    if not allowlist:
        return None, (503, {"error": "dynamic_tasks_unconfigured"})
    if uid not in allowlist:
        return None, (403, {"error": "publisher_not_authorized"})
    return (uid, handle), None


def _known_route_ids(app, desk, conn) -> set[str]:
    routes = set()
    if desk.slug == "goldbach":
        for track in app.GOLDBACH_CATALOGUE.get("tracks", []):
            if isinstance(track.get("id"), str):
                routes.add(track["id"])
    else:
        problem = app.PROBLEMS.get(desk.slug, {})
        for idx, stage in enumerate(problem.get("roadmap", [])):
            rid = stage.get("route_id") or stage.get("route_source") or f"stage-{idx + 1}"
            routes.add(rid)
    for route in load_dynamic_routes(conn):
        if isinstance(route.get("id"), str):
            routes.add(route["id"])
    return routes


def _verified_imports_set(app) -> set[str] | None:
    root = getattr(app, "CATALOGUE_ROOT", None)
    if root is None:
        return None
    path = Path(root) / "verified-imports.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_bytes())
        return set(data.keys()) if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _normalize_create_payload(body: dict, default_problem: str):
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    problem = body.get("problem", default_problem)
    if not isinstance(problem, str) or not SLUG_RE.fullmatch(problem):
        raise ValueError("invalid problem slug")
    default_route = body.get("route") or body.get("track")
    if "tasks" in body:
        raw_tasks = body["tasks"]
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError("tasks must be a non-empty list")
    elif "task" in body:
        if not isinstance(body["task"], dict):
            raise ValueError("task must be an object")
        raw_tasks = [body["task"]]
    elif "id" in body and "statement" in body:
        raw_tasks = [body]
    else:
        raise ValueError("missing task or tasks payload")
    if len(raw_tasks) > MAX_BATCH_TASKS:
        raise ValueError(f"at most {MAX_BATCH_TASKS} tasks per request")

    parent = body.get("parent")
    parent_id = body.get("parent_id")
    if parent is not None:
        if not isinstance(parent, dict) or not isinstance(parent.get("id"), str):
            raise ValueError("invalid parent object")
        parent_id = parent["id"]

    tasks = []
    for idx, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise ValueError(f"tasks[{idx}] must be an object")
        entry = dict(item)
        if not entry.get("track") and entry.get("route"):
            entry["track"] = entry["route"]
        if not entry.get("track") and isinstance(default_route, str) and default_route.strip():
            entry["track"] = default_route.strip()
        if parent_id and not entry.get("route_parent"):
            entry["route_parent"] = parent_id
        tasks.append(entry)
    meta = {
        "parent": parent if isinstance(parent, dict) else ({"id": parent_id} if parent_id else None),
        "motivation": body.get("motivation"),
        "route_note": body.get("route_note"),
        "links": body.get("links"),
        "request_id": body.get("request_id"),
    }
    return problem, tasks, meta


def _validate_imports(imports, verified_imports: set[str] | None, label: str):
    if imports is None:
        return []
    if not isinstance(imports, list) or any(not isinstance(m, str) or not IMPORT_MODULE_RE.fullmatch(m) for m in imports):
        raise ValueError(f"{label}: invalid imports list")
    if len(set(imports)) != len(imports):
        raise ValueError(f"{label}: duplicate entries in imports")
    if verified_imports is not None:
        unknown = [m for m in imports if m not in verified_imports]
        if unknown:
            raise ValueError(f"{label}: unverified imports {unknown}")
    return list(imports)


def _validate_depends_on(depends_on, label: str):
    if depends_on is None:
        return []
    if not isinstance(depends_on, list) or any(not isinstance(d, str) or not TASK_ID_RE.fullmatch(d) for d in depends_on):
        raise ValueError(f"{label}: invalid depends_on list")
    if len(set(depends_on)) != len(depends_on):
        raise ValueError(f"{label}: duplicate entries in depends_on")
    return list(depends_on)


def check_statement_remote(statement: str, *, secret: bytes, url: str, imports=None, timeout: int = 30):
    """Verify a Lean proposition via the Jenkins read-only statement check endpoint."""
    payload = json.dumps(
        {"statement": statement, "imports": list(imports or [])},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(secret, payload, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Goldbach-Signature": sig,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(65536))
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read(8192))
        except (ValueError, OSError):
            body = {}
        detail = body.get("diagnostic") or body.get("error") or f"HTTP {err.code}"
        if 400 <= err.code < 500:
            return False, str(detail)[:4000], True
        return False, f"statement checker error: {detail}"[:4000], False
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        return False, f"statement checker unavailable: {err}"[:4000], False
    if not isinstance(data, dict) or data.get("ok") is not True:
        diag = data.get("diagnostic") or data.get("error") if isinstance(data, dict) else "invalid checker response"
        return False, str(diag)[:4000], True
    return True, None, True


def _run_lean_checks(app, validated_tasks: list[dict]):
    check_url = os.environ.get("GOLDBACH_STATEMENT_CHECK_URL", "").strip()
    if not check_url:
        if os.environ.get("GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK") == "1":
            return True, None, None, False
        return False, 503, {"error": "statement_checker_unconfigured"}, False
    for task in validated_tasks:
        ok, diagnostic, deterministic = check_statement_remote(
            task["statement"],
            secret=app.SECRET,
            url=check_url,
            imports=task.get("imports", []),
        )
        if not ok:
            status = 422 if deterministic else 503
            return (
                False,
                status,
                {
                    "error": "lean_statement_check_failed" if deterministic else "statement_checker_unavailable",
                    "task_id": task["id"],
                    "diagnostic": diagnostic,
                },
                False,
            )
    return True, None, None, True


def _collect_global_index(app, current_desk, current_conn):
    """Collect all existing IDs, modules, files, and statement hashes across all desks."""
    ids = set()
    modules = set()
    files = set()
    stmt_hashes = {}
    patterns = set()

    def index_gap(gap):
        gid = gap["id"]
        ids.add(gid)
        if gap.get("module"):
            modules.add(gap["module"].casefold())
        if gap.get("file"):
            files.add(gap["file"].casefold())
        stmt = gap.get("statement", "")
        if stmt:
            stmt_hashes.setdefault(normalized_statement_digest(stmt), gid)
            patterns.add(_numeric_pattern(stmt))

    for slug, scope in app.DESKS.items():
        if scope is current_desk:
            cat = reductions.catalogue(current_conn, scope.gaps)
        else:
            with scope.transaction() as other_conn:
                cat = reductions.catalogue(other_conn, scope.gaps)
        for gap in cat.values():
            index_gap(gap)
    return ids, modules, files, stmt_hashes, patterns


def _validate_and_build_tasks(app, desk, conn, raw_tasks: list[dict], meta: dict):
    known_routes = _known_route_ids(app, desk, conn)
    verified_imports = _verified_imports_set(app)
    all_ids, all_modules, all_files, all_stmt_hashes, all_patterns = _collect_global_index(app, desk, conn)
    desk_catalogue = reductions.catalogue(conn, desk.gaps)

    parent = meta.get("parent")
    if parent is not None:
        pid = parent.get("id")
        if pid not in desk_catalogue:
            return None, None, (404, {"error": "unknown_parent", "parent_id": pid})
        supplied_sha = parent.get("statement_sha256")
        actual_sha = statement_digest(desk_catalogue[pid]["statement"])
        if supplied_sha is not None and supplied_sha != actual_sha:
            return None, None, (409, {"error": "parent_statement_changed", "parent_id": pid, "expected_sha256": actual_sha})

    batch_ids = set()
    batch_modules = set()
    batch_files = set()
    batch_stmt_hashes = {}
    built = []
    warnings = []

    for idx, raw in enumerate(raw_tasks):
        label = f"tasks[{idx}]"
        gid = raw.get("id")
        if not isinstance(gid, str) or not TASK_ID_RE.fullmatch(gid) or len(gid) > 64:
            return None, None, (400, {"error": "invalid_task_id", "detail": f"{label}: invalid id"})
        try:
            loc = proof_location(desk.slug, gid)
        except ValueError as exc:
            return None, None, (400, {"error": "invalid_task_id", "detail": str(exc)})
        if raw.get("module") is not None and raw.get("module") != loc["module"]:
            return None, None, (400, {"error": "invalid_module", "detail": f"{label}: expected module {loc['module']}"})
        if raw.get("file") is not None and raw.get("file") != loc["file"]:
            return None, None, (400, {"error": "invalid_file", "detail": f"{label}: expected file {loc['file']}"})
        if gid in all_ids or gid in batch_ids:
            return None, None, (409, {"error": "duplicate_task_id", "task_id": gid})
        if loc["module"].casefold() in all_modules or loc["module"].casefold() in batch_modules:
            return None, None, (409, {"error": "duplicate_module", "module": loc["module"]})
        if loc["file"].casefold() in all_files or loc["file"].casefold() in batch_files:
            return None, None, (409, {"error": "duplicate_file", "file": loc["file"]})

        statement = raw.get("statement")
        syntax_err = check_statement_syntax(statement)
        if syntax_err:
            return None, None, (400, {"error": "invalid_statement", "task_id": gid, "detail": syntax_err})
        statement = statement.strip()
        norm_sha = normalized_statement_digest(statement)
        conflict_id = all_stmt_hashes.get(norm_sha) or batch_stmt_hashes.get(norm_sha)
        if conflict_id:
            return None, None, (409, {"error": "duplicate_statement", "task_id": gid, "existing_task_id": conflict_id})
        pattern = _numeric_pattern(statement)
        if None in pattern and pattern in all_patterns:
            warnings.append({"task_id": gid, "code": "numeric_instance_pattern"})

        plain = raw.get("plain_statement")
        brief = raw.get("brief")
        if not _is_bilingual(plain):
            return None, None, (400, {"error": "invalid_plain_statement", "task_id": gid})
        if not _is_bilingual(brief):
            return None, None, (400, {"error": "invalid_brief", "task_id": gid})
        source = raw.get("source")
        if not isinstance(source, str) or not source.startswith("https://") or len(source) > 1000:
            return None, None, (400, {"error": "invalid_source", "task_id": gid})

        track = raw.get("track")
        if track is not None:
            if not isinstance(track, str) or not SLUG_RE.fullmatch(track):
                return None, None, (400, {"error": "invalid_track", "task_id": gid})
            if known_routes and track not in known_routes:
                return None, None, (400, {"error": "unknown_route", "task_id": gid, "track": track})

        program = raw.get("program", "foundation")
        if not isinstance(program, str) or not SLUG_RE.fullmatch(program):
            return None, None, (400, {"error": "invalid_program", "task_id": gid})

        role = raw.get("role")
        if role is not None and role not in {"lemma", "target", "conditional", "endpoint", "exploration"}:
            return None, None, (400, {"error": "invalid_role", "task_id": gid})

        reductions_flag = raw.get("reductions", False)
        if not isinstance(reductions_flag, bool):
            return None, None, (400, {"error": "invalid_reductions", "task_id": gid})
        if reductions_flag and desk.slug not in REFUTATION_DESKS:
            return None, None, (400, {"error": "refutations_not_enabled", "task_id": gid})

        try:
            imports = _validate_imports(raw.get("imports", []), verified_imports, label)
            depends_on = _validate_depends_on(raw.get("depends_on", []), label)
        except ValueError as exc:
            return None, None, (400, {"error": "invalid_dependencies", "task_id": gid, "detail": str(exc)})

        descriptor = {
            "id": gid,
            "module": loc["module"],
            "file": loc["file"],
            "statement": statement,
            "plain_statement": {"zh": plain["zh"].strip(), "en": plain["en"].strip()},
            "brief": {"zh": brief["zh"].strip(), "en": brief["en"].strip()},
            "source": source.strip(),
            "program": program,
            "imports": imports,
            "depends_on": depends_on,
            "parallel": True,
            "dynamic": True,
            "reductions": reductions_flag,
        }
        if track:
            descriptor["track"] = track
        if role:
            descriptor["role"] = role
        if raw.get("challenge_only") is True:
            descriptor["challenge_only"] = True
        if isinstance(raw.get("route_parent"), str) and TASK_ID_RE.fullmatch(raw["route_parent"]):
            descriptor["route_parent"] = raw["route_parent"]

        batch_ids.add(gid)
        batch_modules.add(loc["module"].casefold())
        batch_files.add(loc["file"].casefold())
        batch_stmt_hashes[norm_sha] = gid
        built.append(descriptor)

    # Check dependency existence & DAG acyclicity across the full desk catalogue + this batch.
    combined_deps = {gid: list(gap.get("depends_on", [])) for gid, gap in desk_catalogue.items()}
    for task in built:
        combined_deps[task["id"]] = list(task["depends_on"])
    for task in built:
        missing = [dep for dep in task["depends_on"] if dep not in combined_deps]
        if missing:
            return None, None, (400, {"error": "unknown_dependency", "task_id": task["id"], "missing": missing})
    try:
        tuple(TopologicalSorter(combined_deps).static_order())
    except CycleError as exc:
        return None, None, (400, {"error": "dependency_cycle", "detail": str(exc)})

    return built, warnings, None


def create_tasks(app, body, headers, now, *, default_problem="goldbach", dry_run=False):
    try:
        problem, raw_tasks, meta = _normalize_create_payload(body, default_problem)
    except ValueError as exc:
        return 400, {"error": "invalid_payload", "detail": str(exc)}
    desk = app.DESKS.get(problem)
    if desk is None:
        return 404, {"error": "unknown_problem", "problem": problem}
    identity, auth_err = _authenticate_publisher(app, desk, headers, now)
    if auth_err is not None:
        return auth_err
    uid, handle = identity

    with desk.transaction() as conn:
        built, warnings, err = _validate_and_build_tasks(app, desk, conn, raw_tasks, meta)
    if err is not None:
        return err

    ok, err_status, err_payload, lean_checked = _run_lean_checks(app, built)
    if not ok:
        return err_status, err_payload

    origin = getattr(app, "PUBLIC_SITE", "http://localhost/").rstrip("/")
    prefix = "" if problem == "goldbach" else f"/problems/{problem}"
    result_tasks = [
        {
            "id": t["id"],
            "module": t["module"],
            "file": t["file"],
            "statement_sha256": statement_digest(t["statement"]),
            "track": t.get("track"),
            "url": f"{origin}{prefix}/?lemma={t['id']}",
        }
        for t in built
    ]
    if dry_run:
        return 200, {
            "dry_run": True,
            "ok": True,
            "problem": problem,
            "lean_checked": lean_checked,
            "warnings": warnings,
            "tasks": result_tasks,
        }

    # Re-validate inside the write transaction to prevent concurrent race collisions.
    with desk.transaction(write=True) as conn:
        built, warnings, err = _validate_and_build_tasks(app, desk, conn, raw_tasks, meta)
        if err is not None:
            return err
        for task in built:
            stmt_sha = statement_digest(task["statement"])
            conn.execute(
                """INSERT INTO dynamic_tasks
                   (id, module, file, statement, statement_sha256, descriptor_json,
                    claims_closed, closed_reason, author_uid, author_handle,
                    lean_checked_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?, ?)""",
                (
                    task["id"],
                    task["module"],
                    task["file"],
                    task["statement"],
                    stmt_sha,
                    json.dumps(task, ensure_ascii=False, separators=(",", ":")),
                    uid,
                    handle,
                    now if lean_checked else None,
                    now,
                    now,
                ),
            )
            conn.execute("INSERT OR IGNORE INTO goldbach_task_openings VALUES (?, ?)", (task["id"], now))
            conn.execute(
                """INSERT INTO dynamic_task_audit (task_id, action, actor_uid, actor_handle, detail_json, created_at)
                   VALUES (?, 'create', ?, ?, ?, ?)""",
                (
                    task["id"],
                    uid,
                    handle,
                    json.dumps({"track": task.get("track"), "lean_checked": lean_checked}, ensure_ascii=False),
                    now,
                ),
            )
    for task in built:
        desk.openings[task["id"]] = now
    app.invalidate_desk_cache(desk, verdicts=True)
    emit_event(
        "dynamic_tasks_created",
        desk=problem,
        actor_uid=uid,
        actor_handle=handle,
        count=len(built),
        task_ids=[t["id"] for t in built],
    )
    return 201, {
        "created": True,
        "problem": problem,
        "lean_checked": lean_checked,
        "warnings": warnings,
        "tasks": result_tasks,
    }


def update_task(app, task_id: str, body: dict, headers, now):
    if not isinstance(body, dict) or not body:
        return 400, {"error": "invalid_payload"}
    if FROZEN_FIELDS & body.keys():
        return 409, {
            "error": "frozen_field_immutable",
            "fields": sorted(FROZEN_FIELDS & body.keys()),
        }
    unknown = set(body.keys()) - UPDATABLE_FIELDS
    if unknown:
        return 400, {"error": "unknown_fields", "fields": sorted(unknown)}
    desk = app.gap_desk(task_id)
    if desk is None:
        return 404, {"error": "unknown_task"}
    identity, auth_err = _authenticate_publisher(app, desk, headers, now)
    if auth_err is not None:
        return auth_err
    uid, handle = identity

    verified_imports = _verified_imports_set(app)
    with desk.transaction(write=True) as conn:
        row = conn.execute(
            "SELECT descriptor_json, claims_closed, closed_reason FROM dynamic_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return 404, {"error": "not_a_dynamic_task"}
        descriptor = json.loads(row[0])
        known_routes = _known_route_ids(app, desk, conn)

        if "plain_statement" in body:
            if not _is_bilingual(body["plain_statement"]):
                return 400, {"error": "invalid_plain_statement"}
            descriptor["plain_statement"] = {
                "zh": body["plain_statement"]["zh"].strip(),
                "en": body["plain_statement"]["en"].strip(),
            }
        if "brief" in body:
            if not _is_bilingual(body["brief"]):
                return 400, {"error": "invalid_brief"}
            descriptor["brief"] = {
                "zh": body["brief"]["zh"].strip(),
                "en": body["brief"]["en"].strip(),
            }
        if "source" in body:
            src = body["source"]
            if not isinstance(src, str) or not src.startswith("https://") or len(src) > 1000:
                return 400, {"error": "invalid_source"}
            descriptor["source"] = src.strip()
        if "track" in body:
            track = body["track"]
            if track is None:
                descriptor.pop("track", None)
            elif not isinstance(track, str) or not SLUG_RE.fullmatch(track) or (known_routes and track not in known_routes):
                return 400, {"error": "unknown_route"}
            else:
                descriptor["track"] = track
        if "program" in body:
            if not isinstance(body["program"], str) or not SLUG_RE.fullmatch(body["program"]):
                return 400, {"error": "invalid_program"}
            descriptor["program"] = body["program"]
        if "role" in body:
            role = body["role"]
            if role is None:
                descriptor.pop("role", None)
            elif role not in {"lemma", "target", "conditional", "endpoint", "exploration"}:
                return 400, {"error": "invalid_role"}
            else:
                descriptor["role"] = role
        if "reductions" in body:
            if not isinstance(body["reductions"], bool):
                return 400, {"error": "invalid_reductions"}
            if body["reductions"] and desk.slug not in REFUTATION_DESKS:
                return 400, {"error": "refutations_not_enabled"}
            descriptor["reductions"] = body["reductions"]
        if "challenge_only" in body:
            if not isinstance(body["challenge_only"], bool):
                return 400, {"error": "invalid_challenge_only"}
            if body["challenge_only"]:
                descriptor["challenge_only"] = True
            else:
                descriptor.pop("challenge_only", None)
        if "imports" in body:
            try:
                descriptor["imports"] = _validate_imports(body["imports"], verified_imports, task_id)
            except ValueError as exc:
                return 400, {"error": "invalid_imports", "detail": str(exc)}
        if "depends_on" in body:
            try:
                deps = _validate_depends_on(body["depends_on"], task_id)
            except ValueError as exc:
                return 400, {"error": "invalid_depends_on", "detail": str(exc)}
            catalogue = reductions.catalogue(conn, desk.gaps)
            missing = [d for d in deps if d not in catalogue or d == task_id]
            if missing:
                return 400, {"error": "unknown_dependency", "missing": missing}
            graph = {gid: list(gap.get("depends_on", [])) for gid, gap in catalogue.items()}
            graph[task_id] = deps
            try:
                tuple(TopologicalSorter(graph).static_order())
            except CycleError as exc:
                return 400, {"error": "dependency_cycle", "detail": str(exc)}
            descriptor["depends_on"] = deps

        conn.execute(
            "UPDATE dynamic_tasks SET descriptor_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(descriptor, ensure_ascii=False, separators=(",", ":")), now, task_id),
        )
        conn.execute(
            """INSERT INTO dynamic_task_audit (task_id, action, actor_uid, actor_handle, detail_json, created_at)
               VALUES (?, 'update', ?, ?, ?, ?)""",
            (task_id, uid, handle, json.dumps({"fields": sorted(body.keys())}), now),
        )
    app.invalidate_desk_cache(desk, verdicts=False)
    return 200, {"updated": True, "task": _descriptor_from_row(json.dumps(descriptor), row[1], row[2])}


def set_task_closed(app, task_id: str, body: dict, headers, now, *, closed: bool):
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return 400, {"error": "invalid_payload"}
    desk = app.gap_desk(task_id)
    if desk is None:
        return 404, {"error": "unknown_task"}
    identity, auth_err = _authenticate_publisher(app, desk, headers, now)
    if auth_err is not None:
        return auth_err
    uid, handle = identity

    reason = body.get("reason", "")
    if not isinstance(reason, str) or len(reason) > 500:
        return 400, {"error": "invalid_reason"}
    reason = reason.strip() or ("closed_by_publisher" if closed else "")

    with desk.transaction(write=True) as conn:
        exists = conn.execute("SELECT 1 FROM dynamic_tasks WHERE id = ?", (task_id,)).fetchone()
        if exists is None:
            return 404, {"error": "not_a_dynamic_task"}
        conn.execute(
            "UPDATE dynamic_tasks SET claims_closed = ?, closed_reason = ?, updated_at = ? WHERE id = ?",
            (1 if closed else 0, reason if closed else None, now, task_id),
        )
        released = 0
        if closed and body.get("release_unsubmitted", True):
            cur = conn.execute(
                """UPDATE goldbach_leases SET released_at = ?, release_reason = 'superseded'
                   WHERE gap = ? AND submitted_at IS NULL AND released_at IS NULL AND finished_at IS NULL""",
                (now, task_id),
            )
            released = cur.rowcount
        conn.execute(
            """INSERT INTO dynamic_task_audit (task_id, action, actor_uid, actor_handle, detail_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                "close" if closed else "reopen",
                uid,
                handle,
                json.dumps({"reason": reason, "released_leases": released}, ensure_ascii=False),
                now,
            ),
        )
    app.invalidate_desk_cache(desk, verdicts=False)
    emit_event(
        "dynamic_task_closed" if closed else "dynamic_task_reopened",
        desk=desk.slug,
        task_id=task_id,
        actor_uid=uid,
        actor_handle=handle,
    )
    return 200, {
        "task_id": task_id,
        "claims_closed": closed,
        "reason": reason if closed else None,
        "released_leases": released,
    }


def create_route(app, body: dict, headers, now, *, default_problem="goldbach"):
    if not isinstance(body, dict):
        return 400, {"error": "invalid_payload"}
    problem = body.get("problem", default_problem)
    desk = app.DESKS.get(problem)
    if desk is None:
        return 404, {"error": "unknown_problem", "problem": problem}
    identity, auth_err = _authenticate_publisher(app, desk, headers, now)
    if auth_err is not None:
        return auth_err
    uid, handle = identity

    rid = body.get("id")
    if not isinstance(rid, str) or not SLUG_RE.fullmatch(rid) or len(rid) > 64:
        return 400, {"error": "invalid_route_id"}
    title = body.get("title")
    desc = body.get("description")
    if not _is_bilingual(title) or not _is_bilingual(desc):
        return 400, {"error": "invalid_route_copy"}
    feeds = body.get("feeds", [])
    if not isinstance(feeds, list) or any(not isinstance(f, str) or not SLUG_RE.fullmatch(f) for f in feeds):
        return 400, {"error": "invalid_feeds"}

    with desk.transaction(write=True) as conn:
        known = _known_route_ids(app, desk, conn)
        if rid in known:
            return 409, {"error": "duplicate_route_id", "route_id": rid}
        if desk.slug == "goldbach":
            unknown_feeds = [f for f in feeds if f not in known]
            if unknown_feeds:
                return 400, {"error": "unknown_feeds", "feeds": unknown_feeds}
        descriptor = {
            "id": rid,
            "title": {"zh": title["zh"].strip(), "en": title["en"].strip()},
            "description": {"zh": desc["zh"].strip(), "en": desc["en"].strip()},
            "feeds": list(dict.fromkeys(feeds)),
            "dynamic": True,
        }
        conn.execute(
            "INSERT INTO dynamic_routes (id, descriptor_json, author_uid, created_at) VALUES (?, ?, ?, ?)",
            (rid, json.dumps(descriptor, ensure_ascii=False, separators=(",", ":")), uid, now),
        )
        conn.execute(
            """INSERT INTO dynamic_task_audit (task_id, action, actor_uid, actor_handle, detail_json, created_at)
               VALUES (?, 'create_route', ?, ?, ?, ?)""",
            (rid, uid, handle, json.dumps({"problem": problem}), now),
        )
    app.invalidate_desk_cache(desk, verdicts=False)
    return 201, {"created": True, "problem": problem, "route": descriptor}


def export_tasks(app, problem: str, headers, now):
    desk = app.DESKS.get(problem)
    if desk is None:
        return 404, {"error": "unknown_problem", "problem": problem}
    _, auth_err = _authenticate_publisher(app, desk, headers, now)
    if auth_err is not None:
        return auth_err
    with desk.transaction() as conn:
        tasks = list(load_dynamic_tasks(conn).values())
        routes = load_dynamic_routes(conn)
    return 200, {"problem": problem, "routes": routes, "tasks": tasks}
