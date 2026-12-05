"""Bridge between Goldbach v3 control-plane store and the preserved original Desk/Frontend runtime.

Responsibilities:
- Seed existing catalogue tasks from `deploy/server.py` DESKS into PlatformStore (idempotent, <100ms).
- Mirror accepted v3 pull-worker proofs back into the original Desk `verdicts` table and invalidate
  BOARD_CACHE so the untouched original frontend immediately displays newly verified lemmas.
- Merge control-plane verified proofs on top of the snapshot `verified-imports.json` so existing
  verified proofs are never lost or emptied on startup.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

from . import policy
from .store import PlatformStore


def seed_tasks_from_desks(
    store: PlatformStore,
    desks: dict[str, Any],
    *,
    catalogue_docs: dict[str, dict[str, Any]] | None = None,
    verified_imports_map: dict[str, str] | None = None,
) -> int:
    """Idempotently sync tasks & routes from existing DESKS into PlatformStore without touching proofs_dir."""
    now = int(time.time())
    vmap = verified_imports_map or {}
    docs = catalogue_docs or {}
    imported = 0

    with store._tx():
        for slug, desk_obj in desks.items():
            store._conn.execute(
                "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                (slug, slug, slug, now),
            )
            doc = docs.get(slug) or {}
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

            proved_in_desk: set[str] = set()
            try:
                with desk_obj.transaction() as dconn:
                    proved_in_desk = set(desk_obj.proved_gaps(dconn))
            except Exception:
                proved_in_desk = set()

            gaps_map = getattr(desk_obj, "gaps", {}) or {}
            for gap in gaps_map.values():
                if not isinstance(gap, dict):
                    continue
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
                is_proved = (tid in proved_in_desk) or (mod in vmap)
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
                        lean_checked_at, resolved_module, resolved_sha256,
                        canonical_submission_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
                        vmap.get(mod) if is_proved else None,
                        "seed" if is_proved else None,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    imported += 1
    return imported


def _deterministic_run_id(key: str) -> int:
    """Stable positive 48-bit run_id distinct from legacy GitHub Actions run IDs."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    # High-bit namespace (9 * 10^14 .. 9.9 * 10^14) fits cleanly inside 2^53 JS safe integers.
    return 900_000_000_000_000 + (int.from_bytes(digest[:6], "big") % 90_000_000_000_000)


def sync_verified_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Bridge an accepted pull-worker proof/refutation/assembly verdict into the original Desk DB."""
    if not app or job_result.get("verdict") != "accepted":
        return False

    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False

    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or "")
    if not task_id:
        return False

    task = store.get_task(task_id)
    if not task:
        return False

    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(task["desk"])
    if desk_obj is None or task_id not in getattr(desk_obj, "gaps", {}):
        return False

    kind = "prove" if job["kind"] == "assembly" else str(payload.get("kind") or "prove")
    if kind not in ("prove", "refute"):
        return False

    module = task.get("resolved_module") or task["module"]
    sha = task.get("resolved_sha256")
    if not sha:
        with store._lock:
            row = store._conn.execute(
                "SELECT entry_sha256 FROM verified_proofs WHERE module = ?",
                (module,),
            ).fetchone()
        sha = row["entry_sha256"] if row else None
    if not sha or len(sha) != 64:
        return False

    run_id = _deterministic_run_id(f"v3:{job_id}:{task_id}:{module}:{sha}")
    record = {
        "lemma_id": task_id,
        "verdict": "ACCEPTED",
        "kind": kind,
        "module": module,
        "run_id": run_id,
        "run_attempt": 1,
        "provider": "goldbach-v3-worker",
        "manifest": {
            "rests_on": [{"module": module, "sha256": sha}],
            "defs": [],
        },
    }
    raw_body = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    try:
        from ..desk.schema import ensure_verdicts_table
    except ImportError:
        from web.desk.schema import ensure_verdicts_table  # type: ignore[no-redef]

    try:
        with desk_obj.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk_obj.db_path)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                (run_id, 1, raw_body),
            )
            if inserted.rowcount == 1:
                desk_obj.record_verdict(record, conn)
        if inserted.rowcount == 1 and hasattr(app, "invalidate_desk_cache"):
            app.invalidate_desk_cache(desk_obj, verdicts=True)
        return inserted.rowcount == 1
    except (sqlite3.Error, ValueError):
        return False


def merge_verified_imports_bytes(snapshot_map: dict[str, str] | None, store: PlatformStore | None) -> bytes:
    """Merge snapshot verified-imports.json with newly verified control-plane proofs (never losing snapshot entries)."""
    merged: dict[str, str] = dict(snapshot_map or {})
    if store is not None:
        try:
            cp_map = json.loads(store.get_verified_imports_bytes())
            if isinstance(cp_map, dict):
                merged.update(cp_map)
        except (ValueError, OSError):
            pass
    return (json.dumps(merged, sort_keys=True, indent=2) + "\n").encode("utf-8")
