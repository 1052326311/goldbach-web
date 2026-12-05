"""Container runtime adapter for Goldbach v3 under ops/compose/socket_server.py (/runner.py).

Exports `request_handler()` expected by the dual-slot Compose container image:
- Persists all v3 state under `${STATE_DIRECTORY}/v3`.
- Lazily seeds tasks and SHA-256-verified proofs from `${DATA_ROOT}/current` + `objects.git` on first boot.
- Satisfies `control.py` /health contract (`status == "ok"` and `site_revision == SITE_SHA`).
- Exposes a one-time, self-locking `POST /api/v1/admin/bootstrap` endpoint on staging only
  (gated by SHA-256 of a one-time bootstrap secret and `COUNT(api_tokens) == 0`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from server import policy
from server.app import GoldbachApplication, make_handler_class
from server.store import PlatformStore, StoreError, atomic_write_bytes

# Only the SHA-256 hash of the one-time staging bootstrap secret is stored here (never plaintext).
# Permanently disabled as soon as any token exists in api_tokens or when WEB_ENV != "staging".
STAGING_BOOTSTRAP_SHA256 = "f81f0809c9502b67d6b67fdd98a53be8a67f7031c8e4d0d27a49e207509d7dbb"

_INIT_LOCK = threading.Lock()
_CACHED_HANDLER: type | None = None


def _active_slot() -> str | None:
    release_root = os.environ.get("RELEASE_ROOT")
    if not release_root:
        return None
    status_file = Path(release_root) / "status.json"
    try:
        return json.loads(status_file.read_bytes()).get("active_slot")
    except (OSError, ValueError):
        return None


def _git_extract_verified_blobs(objects_git: Path, rev: str, verified_map: dict[str, str]) -> dict[str, tuple[str, bytes, str, str]]:
    """Extract and strictly SHA-256-verify Lean proof blobs from bare objects.git without touching disk."""
    if not objects_git.exists() or not verified_map:
        return {}
    entries = [(mod, policy.module_to_relpath(mod), sha.lower()) for mod, sha in sorted(verified_map.items()) if policy.PROOF_MODULE_RE.fullmatch(mod) and isinstance(sha, str) and len(sha) == 64]
    if not entries:
        return {}
    query = "".join(f"{rev}:{rel}\n" for _, rel, _ in entries).encode("utf-8")
    try:
        proc = subprocess.run(
            ["git", "--git-dir", str(objects_git), "cat-file", "--batch"],
            input=query,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[v3-runtime] objects.git batch read skipped: {exc}", file=sys.stderr, flush=True)
        return {}
    if proc.returncode != 0:
        return {}

    buf = proc.stdout
    pos = 0
    verified_blobs: dict[str, tuple[str, bytes, str, str]] = {}
    for mod, rel, expected_sha in entries:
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
        verified_blobs[mod] = (rel, blob, actual_sha, decl)
    return verified_blobs


def _auto_seed_from_data_root(store: PlatformStore) -> None:
    """One-time safe seed on an empty DB using mounted DATA_ROOT/current + objects.git."""
    with store._lock:
        existing_tasks = store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    if existing_tasks > 0:
        return

    data_root_env = os.environ.get("DATA_ROOT")
    if not data_root_env:
        return
    data_root = Path(data_root_env)
    snapshot = data_root / "current"
    if not snapshot.exists():
        return
    try:
        snapshot = snapshot.resolve(strict=True)
    except OSError:
        return

    rev_file = snapshot / "revision"
    rev = rev_file.read_text(encoding="ascii").strip() if rev_file.is_file() else "refs/heads/main"
    vidx_path = snapshot / "verified-imports.json"
    verified_map = json.loads(vidx_path.read_text(encoding="utf-8")) if vidx_path.is_file() else {}
    verified_blobs = _git_extract_verified_blobs(data_root / "objects.git", rev, verified_map)

    desks_data: dict[str, dict[str, Any]] = {}
    gaps_path = snapshot / "gaps.json"
    if gaps_path.is_file():
        desks_data["goldbach"] = json.loads(gaps_path.read_text(encoding="utf-8"))
    probs_path = snapshot / "problems.json"
    if probs_path.is_file():
        for slug, cfg in json.loads(probs_path.read_text(encoding="utf-8")).items():
            if isinstance(cfg, dict) and "gaps" in cfg:
                desks_data[slug] = cfg

    now = int(time.time())
    post_writes: list[tuple[Path, bytes]] = []
    imported_tasks = 0
    with store._tx():
        if store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] > 0:
            return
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
                is_proved = mod in verified_blobs
                status = "proved" if is_proved else ("closed" if gap.get("claims_closed") else "open")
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
                        lean_checked_at, resolved_module, resolved_sha256, resolved_decl,
                        canonical_submission_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        tid, slug, str(gap.get("track") or gap.get("route") or "default"),
                        mod, fpath, stmt, policy.sha256_text(stmt),
                        "seed", status, "seed_claims_closed" if status == "closed" else "",
                        1, now,
                        json.dumps(gap.get("depends_on") or []),
                        json.dumps(gap.get("imports") or []),
                        json.dumps(meta, ensure_ascii=False),
                        "seed-import", now,
                        mod if is_proved else None,
                        verified_blobs[mod][2] if is_proved else None,
                        verified_blobs[mod][3] if is_proved else None,
                        "seed" if is_proved else None,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    imported_tasks += 1

        for mod, (rel, raw, actual_sha, decl) in verified_blobs.items():
            dest = policy.safe_join(store.proofs_dir, rel)
            row = store._conn.execute("SELECT id, desk FROM tasks WHERE module = ?", (mod,)).fetchone()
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
                    json.dumps([{"path": rel, "sha256": actual_sha, "bytes": len(raw)}]),
                    json.dumps({"origin": "seed"}), now,
                ),
            )
            post_writes.append((dest, raw))

    with store._lock:
        for dest, raw in post_writes:
            atomic_write_bytes(dest, raw)
        store._rebuild_verified_index_locked()
    print(f"[v3-runtime] auto-seeded {imported_tasks} tasks and {len(post_writes)} verified proofs from {snapshot.name}", flush=True)


def request_handler():
    global _CACHED_HANDLER
    if _CACHED_HANDLER is not None:
        return _CACHED_HANDLER

    with _INIT_LOCK:
        if _CACHED_HANDLER is not None:
            return _CACHED_HANDLER

        state_base = Path(os.environ.get("STATE_DIRECTORY", "/state"))
        store = PlatformStore(state_base / "v3")
        try:
            _auto_seed_from_data_root(store)
        except Exception as exc:
            print(f"[v3-runtime] non-fatal auto-seed warning: {exc}", file=sys.stderr, flush=True)

        public_origin = os.environ.get("PUBLIC_ORIGIN", "https://staging.goldbach.tech")
        web_env = os.environ.get("WEB_ENV", "staging")
        site_sha = os.environ.get("SITE_SHA", "dev")
        app = GoldbachApplication(store, public_origin=public_origin)
        BaseHandler = make_handler_class(app)

        class RuntimeHandler(BaseHandler):
            def end_headers(self) -> None:
                if web_env == "staging":
                    self.send_header("X-Robots-Tag", "noindex, nofollow")
                super().end_headers()

            def _dispatch(self, method: str) -> None:
                path = self.path.partition("?")[0].rstrip("/") or "/"
                if method in ("GET", "HEAD") and path == "/health":
                    ov = app.store.overview()
                    payload: dict[str, Any] = {
                        "status": "ok",
                        "environment": web_env,
                        "site_revision": site_sha,
                        "uptime_seconds": int(time.time()) - app.started_at,
                        **ov,
                    }
                    slot = _active_slot()
                    if slot:
                        payload["active_slot"] = slot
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
