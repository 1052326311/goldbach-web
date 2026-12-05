"""Container runtime adapter for Goldbach v3 under ops/compose/socket_server.py (/runner.py).

Exports `request_handler()` expected by the dual-slot Compose container image:
- Persists all v3 state under `${STATE_DIRECTORY}/v3`.
- Boots immediately (<100ms) so `/health` responds well within control.py's 25s startup window.
- Seeds tasks and SHA-256-verified proofs from `${DATA_ROOT}/current` + `objects.git` in a
  resumable, idempotent background thread (batched streaming, zero per-file fsync storm,
  never holding store._lock across git/disk I/O).
- Preserves staging Basic-Auth (`Authorization` or `X-Goldbach-Staging-Auth`) when
  `${CREDENTIALS_DIRECTORY}/staging-basic` is mounted.
- Exposes `/health`, `/release-status`, and a one-time self-locking
  `POST /api/v1/admin/bootstrap` on staging only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows local tests
    fcntl = None  # type: ignore[assignment]

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from server import policy
from server.app import GoldbachApplication, make_handler_class
from server.store import PlatformStore

# Only the SHA-256 hash of the one-time staging bootstrap secret is stored here (never plaintext).
# Permanently disabled as soon as any token exists in api_tokens or when WEB_ENV != "staging".
STAGING_BOOTSTRAP_SHA256 = "f81f0809c9502b67d6b67fdd98a53be8a67f7031c8e4d0d27a49e207509d7dbb"

SEED_BATCH_SIZE = 250

_INIT_LOCK = threading.Lock()
_CACHED_HANDLER: type | None = None
_SEED_STATE: dict[str, Any] = {
    "status": "idle",
    "tasks_imported": 0,
    "proofs_total": 0,
    "proofs_done": 0,
    "proofs_written": 0,
    "elapsed_s": 0.0,
    "error": None,
}


def _active_slot() -> str | None:
    release_root = os.environ.get("RELEASE_ROOT")
    if not release_root:
        return None
    status_file = Path(release_root) / "status.json"
    try:
        return json.loads(status_file.read_bytes()).get("active_slot")
    except (OSError, ValueError):
        return None


def _fast_atomic_write(path: Path, data: bytes) -> None:
    """Atomic temp+replace write for bulk initial seeding without per-file fsync stalls."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".seed-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _git_extract_batch(
    objects_git: Path,
    rev: str,
    batch: list[tuple[str, str, str]],
) -> list[tuple[str, str, bytes, str, str]]:
    """Extract and strictly SHA-256-verify a batch of (module, relpath, expected_sha) from objects.git."""
    if not batch:
        return []
    query = "".join(f"{rev}:{rel}\n" for _, rel, _ in batch).encode("utf-8")
    proc = subprocess.run(
        ["git", "--git-dir", str(objects_git), "cat-file", "--batch"],
        input=query,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git cat-file --batch failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")

    buf = proc.stdout
    pos = 0
    verified: list[tuple[str, str, bytes, str, str]] = []
    for mod, rel, expected_sha in batch:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            break
        header = buf[pos:nl].decode("utf-8", "replace")
        pos = nl + 1
        if header.endswith(" missing"):
            continue
        parts = header.split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        size = int(parts[2])
        blob = buf[pos : pos + size]
        pos += size + 1  # trailing LF
        actual_sha = policy.sha256_bytes(blob)
        if actual_sha != expected_sha:
            continue
        try:
            decl = policy.extract_theorem_name(blob.decode("utf-8"), mod)
        except UnicodeDecodeError:
            continue
        verified.append((mod, rel, blob, actual_sha, decl))
    return verified


def _run_background_seed(store: PlatformStore) -> None:
    started = time.monotonic()
    data_root_env = os.environ.get("DATA_ROOT")
    if not data_root_env:
        _SEED_STATE["status"] = "skipped"
        return
    data_root = Path(data_root_env)
    snapshot = data_root / "current"
    if not snapshot.exists():
        _SEED_STATE["status"] = "skipped"
        return
    try:
        snapshot = snapshot.resolve(strict=True)
    except OSError:
        _SEED_STATE["status"] = "skipped"
        return

    lock_path = store.state_dir / ".seed.lock"
    lock_file = lock_path.open("a")
    try:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

        _SEED_STATE["status"] = "running"
        _SEED_STATE["error"] = None

        desks_data: dict[str, dict[str, Any]] = {}
        gaps_path = snapshot / "gaps.json"
        if gaps_path.is_file():
            desks_data["goldbach"] = json.loads(gaps_path.read_text(encoding="utf-8"))
        probs_path = snapshot / "problems.json"
        if probs_path.is_file():
            for slug, cfg in json.loads(probs_path.read_text(encoding="utf-8")).items():
                if isinstance(cfg, dict) and "gaps" in cfg:
                    desks_data[slug] = cfg

        # Phase 1: fast idempotent import of desks, routes, and task catalogue (<100ms).
        now = int(time.time())
        imported_tasks = 0
        with store._tx():
            for slug, doc in desks_data.items():
                store._conn.execute(
                    "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                    (slug, slug, slug, now),
                )
                for tr in doc.get("tracks") or doc.get("roadmap") or []:
                    rid = str(tr.get("id", "")).strip()
                    if not rid or not policy.ROUTE_ID_RE.fullmatch(rid):
                        continue
                    title = tr.get("title") or {}
                    desc = tr.get("description") or {}
                    store._conn.execute(
                        """
                        INSERT OR IGNORE INTO routes(desk, id, title_zh, title_en, description_zh, description_en, feeds_json, created_at)
                        VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (
                            slug, rid,
                            title.get("zh", rid) if isinstance(title, dict) else str(title),
                            title.get("en", rid) if isinstance(title, dict) else str(title),
                            desc.get("zh", "") if isinstance(desc, dict) else str(desc),
                            desc.get("en", "") if isinstance(desc, dict) else str(desc),
                            json.dumps(tr.get("feeds") or []),
                            now,
                        ),
                    )
                for gap in doc.get("gaps") or []:
                    tid = str(gap.get("id", "")).strip()
                    mod = str(gap.get("module", "")).strip()
                    fpath = str(gap.get("file", "")).strip()
                    stmt = policy.normalize_statement(str(gap.get("statement", "")))
                    if not (tid and mod and fpath and stmt):
                        continue
                    if not fpath.startswith("lean/Conjectures/") or not fpath.endswith(".lean"):
                        continue
                    try:
                        policy.safe_join(store.proofs_dir, fpath)
                    except ValueError:
                        continue
                    status = "closed" if gap.get("claims_closed") else "open"
                    meta = {
                        "plain_statement": gap.get("plain_statement") or {},
                        "brief": gap.get("brief") or {},
                        "source": gap.get("source") or "",
                        "program": gap.get("program") or "",
                    }
                    cur = store._conn.execute(
                        """
                        INSERT OR IGNORE INTO tasks(
                            id, desk, route_id, module, file, statement, statement_sha256,
                            origin, status, closed_reason, points_base, opened_at,
                            depends_on_json, imports_json, metadata_json, author_handle,
                            lean_checked_at, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            tid, slug, str(gap.get("track") or gap.get("route") or "default"),
                            mod, fpath, stmt, policy.sha256_text(stmt),
                            "seed", status, "seed_claims_closed" if status == "closed" else "",
                            1, now,
                            json.dumps(gap.get("depends_on") or []),
                            json.dumps(gap.get("imports") or []),
                            json.dumps(meta, ensure_ascii=False),
                            "seed-import", now, now, now,
                        ),
                    )
                    if cur.rowcount:
                        imported_tasks += 1
        _SEED_STATE["tasks_imported"] = imported_tasks

        # Phase 2: resumable, batched SHA-256-verified proof materialization from objects.git.
        vidx_path = snapshot / "verified-imports.json"
        objects_git = data_root / "objects.git"
        if vidx_path.is_file() and objects_git.exists():
            rev_file = snapshot / "revision"
            rev = rev_file.read_text(encoding="ascii").strip() if rev_file.is_file() else "refs/heads/main"
            verified_map = json.loads(vidx_path.read_text(encoding="utf-8"))
            all_entries: list[tuple[str, str, str]] = []
            for mod, sha in sorted(verified_map.items()):
                if policy.PROOF_MODULE_RE.fullmatch(mod) and isinstance(sha, str) and len(sha) == 64:
                    rel = policy.module_to_relpath(mod)
                    try:
                        policy.safe_join(store.proofs_dir, rel)
                    except ValueError:
                        continue
                    all_entries.append((mod, rel, sha.lower()))

            with store._lock:
                existing_vp = {
                    r["module"]: r["entry_sha256"]
                    for r in store._conn.execute("SELECT module, entry_sha256 FROM verified_proofs").fetchall()
                }
                proved_task_mods = {
                    r["module"]
                    for r in store._conn.execute("SELECT module FROM tasks WHERE status = 'proved'").fetchall()
                }
                known_task_mods = {
                    r["module"]
                    for r in store._conn.execute("SELECT module FROM tasks").fetchall()
                }

            pending: list[tuple[str, str, str]] = []
            already_done = 0
            for mod, rel, sha in all_entries:
                dest = policy.safe_join(store.proofs_dir, rel)
                in_db = existing_vp.get(mod) == sha
                task_synced = (mod not in known_task_mods) or (mod in proved_task_mods)
                if in_db and task_synced and dest.is_file():
                    already_done += 1
                else:
                    pending.append((mod, rel, sha))

            _SEED_STATE["proofs_total"] = len(all_entries)
            _SEED_STATE["proofs_done"] = already_done

            written = 0
            for idx in range(0, len(pending), SEED_BATCH_SIZE):
                batch = pending[idx : idx + SEED_BATCH_SIZE]
                # Git extraction and disk writes happen strictly OUTSIDE store._lock.
                verified_batch = _git_extract_batch(objects_git, rev, batch)
                staged: list[tuple[str, str, int, str, str]] = []
                for mod, rel, blob, actual_sha, decl in verified_batch:
                    dest = policy.safe_join(store.proofs_dir, rel)
                    if not (dest.is_file() and dest.stat().st_size == len(blob)):
                        _fast_atomic_write(dest, blob)
                        written += 1
                    staged.append((mod, rel, len(blob), actual_sha, decl))

                if staged:
                    ts = int(time.time())
                    with store._tx():
                        for mod, rel, blen, actual_sha, decl in staged:
                            row = store._conn.execute("SELECT id, desk, status FROM tasks WHERE module = ?", (mod,)).fetchone()
                            store._conn.execute(
                                """
                                INSERT OR REPLACE INTO verified_proofs(
                                    module, desk, task_id, submission_id, entry_file, entry_sha256,
                                    decl_name, files_json, manifest_json, verified_at
                                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                                """,
                                (
                                    mod, row["desk"] if row else "goldbach", row["id"] if row else f"seed:{mod}",
                                    "seed", rel, actual_sha, decl,
                                    json.dumps([{"path": rel, "sha256": actual_sha, "bytes": blen}]),
                                    json.dumps({"origin": "seed"}), ts,
                                ),
                            )
                            if row is not None and row["status"] != "proved":
                                store._conn.execute(
                                    """
                                    UPDATE tasks
                                    SET status = 'proved', closed_reason = '',
                                        resolved_module = ?, resolved_sha256 = ?, resolved_decl = ?,
                                        canonical_submission_id = 'seed', updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (mod, actual_sha, decl, ts, row["id"]),
                                )
                _SEED_STATE["proofs_done"] = already_done + min(idx + SEED_BATCH_SIZE, len(pending))
                _SEED_STATE["proofs_written"] = written
                _SEED_STATE["elapsed_s"] = round(time.monotonic() - started, 2)

            with store._lock:
                store._rebuild_verified_index_locked()

        _SEED_STATE["status"] = "ready"
        _SEED_STATE["elapsed_s"] = round(time.monotonic() - started, 2)
        print(
            f"[v3-runtime] seed ready in {_SEED_STATE['elapsed_s']}s: "
            f"tasks_imported={_SEED_STATE['tasks_imported']} proofs={_SEED_STATE['proofs_done']}/{_SEED_STATE['proofs_total']} "
            f"(written={_SEED_STATE['proofs_written']})",
            flush=True,
        )
    except Exception as exc:
        _SEED_STATE["status"] = "error"
        _SEED_STATE["error"] = f"{type(exc).__name__}: {exc}"
        _SEED_STATE["elapsed_s"] = round(time.monotonic() - started, 2)
        print(f"[v3-runtime] background seed error: {_SEED_STATE['error']}", file=sys.stderr, flush=True)
    finally:
        try:
            lock_file.close()
        except OSError:
            pass


def _load_staging_basic_expected() -> bytes | None:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        return None
    secret_path = Path(cred_dir) / "staging-basic"
    if not secret_path.is_file():
        return None
    secret = secret_path.read_bytes().strip()
    if not secret:
        return None
    return b"Basic " + base64.b64encode(secret)


def request_handler():
    global _CACHED_HANDLER
    if _CACHED_HANDLER is not None:
        return _CACHED_HANDLER

    with _INIT_LOCK:
        if _CACHED_HANDLER is not None:
            return _CACHED_HANDLER

        state_base = Path(os.environ.get("STATE_DIRECTORY", "/state"))
        store = PlatformStore(state_base / "v3")

        seeder = threading.Thread(target=_run_background_seed, args=(store,), name="v3-seed", daemon=True)
        seeder.start()

        public_origin = os.environ.get("PUBLIC_ORIGIN", "https://staging.goldbach.tech")
        web_env = os.environ.get("WEB_ENV", "staging")
        site_sha = os.environ.get("SITE_SHA", "dev")
        staging_expected = _load_staging_basic_expected() if web_env == "staging" else None
        app = GoldbachApplication(store, public_origin=public_origin)
        BaseHandler = make_handler_class(app)

        class RuntimeHandler(BaseHandler):
            def end_headers(self) -> None:
                if web_env == "staging":
                    self.send_header("X-Robots-Tag", "noindex, nofollow")
                super().end_headers()

            def parse_request(self) -> bool:
                if not super().parse_request():
                    return False
                if staging_expected is not None:
                    supplied_auth = (self.headers.get("Authorization") or "").encode("utf-8")
                    supplied_staging = (self.headers.get("X-Goldbach-Staging-Auth") or "").encode("utf-8")
                    if not (
                        hmac.compare_digest(supplied_auth, staging_expected)
                        or hmac.compare_digest(supplied_staging, staging_expected)
                    ):
                        self.send_response(401)
                        self.send_header("WWW-Authenticate", 'Basic realm="Goldbach staging"')
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return False
                return True

            def _dispatch(self, method: str) -> None:
                path = self.path.partition("?")[0].rstrip("/") or "/"
                if method in ("GET", "HEAD") and path == "/health":
                    ov = app.store.overview()
                    payload: dict[str, Any] = {
                        "status": "ok",
                        "environment": web_env,
                        "site_revision": site_sha,
                        "uptime_seconds": int(time.time()) - app.started_at,
                        "seed": dict(_SEED_STATE),
                        **ov,
                    }
                    slot = _active_slot()
                    if slot:
                        payload["active_slot"] = slot
                    self._send_json(200, payload, {"Cache-Control": "no-store"})
                    return

                if method in ("GET", "HEAD") and path == "/release-status":
                    release_root = os.environ.get("RELEASE_ROOT")
                    current: dict[str, Any] = {}
                    if release_root:
                        sf = Path(release_root) / "status.json"
                        try:
                            current = json.loads(sf.read_bytes())
                        except (OSError, ValueError):
                            current = {}
                    payload = {
                        **current,
                        "environment": web_env,
                        "serving_sha": site_sha,
                        "seed": dict(_SEED_STATE),
                    }
                    self._send_json(200, payload, {"Cache-Control": "no-store"})
                    return

                if method == "POST" and path == "/api/v1/admin/bootstrap":
                    if web_env != "staging":
                        self._send_json(404, {"error": "not_found"})
                        return
                    supplied = (self.headers.get("X-Goldbach-Bootstrap") or "").strip()
                    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
                    if not supplied or not hmac.compare_digest(supplied_hash, STAGING_BOOTSTRAP_SHA256):
                        self._send_json(403, {"error": "invalid_bootstrap_secret"})
                        return
                    with app.store._lock:
                        cnt = app.store._conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0]
                    if cnt > 0:
                        self._send_json(403, {"error": "already_bootstrapped"})
                        return
                    admin_tok = app.store.issue_token(
                        "staging-admin", ["admin", "publish", "submit"], label="staging-bootstrap-admin", issued_by="bootstrap"
                    )
                    worker_tok = app.store.issue_token(
                        "staging-worker", ["worker"], label="staging-bootstrap-worker", issued_by="bootstrap"
                    )
                    self._send_json(201, {"admin": admin_tok, "worker": worker_tok}, {"Cache-Control": "no-store"})
                    return

                super()._dispatch(method)

        _CACHED_HANDLER = RuntimeHandler
        return _CACHED_HANDLER
