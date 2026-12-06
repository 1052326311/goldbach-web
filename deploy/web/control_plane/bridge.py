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
    vmap = verified_imports_map if verified_imports_map is not None else {}
    docs = catalogue_docs or {}
    imported = 0

    def desk_status(tid, mod, gap, proved_in_desk):
        if tid in proved_in_desk or mod in vmap:
            return "proved"
        return "closed" if gap.get("claims_closed") else "open"

    def close_if_open(tid, slug, mod, status):
        resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
        store._conn.execute(
            """
            UPDATE tasks SET status=?, closed_reason=?, resolved_module=?, resolved_sha256=?,
                canonical_submission_id=?, updated_at=?
            WHERE id=? AND desk=? AND status='open'
            """,
            (status, "seed_claims_closed" if status == "closed" else "", *resolution, int(time.time()), tid, slug),
        )

    def current_desk_status(task: sqlite3.Row) -> str:
        # The store calls this under its lock before awarding a seed task, which the Desk may have solved since import.
        desk = desks.get(task["desk"])
        proved: set[str] = set()
        if desk is not None:
            try:
                with desk.transaction() as conn:
                    proved = set(desk.proved_gaps(conn))
            except sqlite3.Error:
                pass
        gap = (getattr(desk, "gaps", None) or {}).get(task["id"], {})
        status = desk_status(task["id"], task["module"], gap, proved)
        if status != "open":
            close_if_open(task["id"], task["desk"], task["module"], status)
        return status

    with store._tx():
        store.desk_task_status = current_desk_status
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
                status = desk_status(tid, mod, gap, proved_in_desk)
                resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
                closed_reason = "seed_claims_closed" if status == "closed" else ""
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
                        "seed", status, closed_reason,
                        1, now,
                        json.dumps(gap.get("depends_on") or []),
                        json.dumps(gap.get("imports") or []),
                        json.dumps(meta, ensure_ascii=False),
                        "seed-import", now,
                        *resolution,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    imported += 1
                elif status != "open":
                    close_if_open(tid, slug, mod, status)
    return imported


def _deterministic_run_id(key: str) -> int:
    """Stable positive 48-bit run_id distinct from legacy GitHub Actions run IDs."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    # High-bit namespace (9 * 10^14 .. 9.9 * 10^14) fits cleanly inside 2^53 JS safe integers.
    return 900_000_000_000_000 + (int.from_bytes(digest[:6], "big") % 90_000_000_000_000)


def sync_verified_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Bridge an accepted pull-worker proof/refutation/assembly verdict into the original Desk DB."""
    if not app or job_result.get("verdict") != "accepted" or job_result.get("submission_state") == "superseded":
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


def sync_dynamic_tasks_to_desks(app: Any, store: PlatformStore, task_ids: list[str] | None = None) -> int:
    """Project dynamic tasks from PlatformStore into live original DESKS + BOARD_CACHE so the untouched frontend displays them."""
    if app is None:
        return 0
    desks = getattr(app, "DESKS", None) or {}
    if not desks:
        return 0

    with store._lock:
        if task_ids is not None:
            if not task_ids:
                return 0
            placeholders = ",".join("?" for _ in task_ids)
            rows = store._conn.execute(
                f"SELECT * FROM tasks WHERE origin != 'seed' AND id IN ({placeholders}) ORDER BY created_at ASC",
                tuple(task_ids),
            ).fetchall()
        else:
            rows = store._conn.execute(
                "SELECT * FROM tasks WHERE origin != 'seed' ORDER BY created_at ASC"
            ).fetchall()

    touched_desks: set[str] = set()
    synced = 0
    gap_desks = getattr(app, "GAP_DESKS", None)
    task_route = getattr(app, "TASK_ROUTE", None)
    goldbach_gaps = getattr(app, "GAPS", None)
    problems = getattr(app, "PROBLEMS", None)

    for row in rows:
        slug = row["desk"]
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        tid = row["id"]
        meta = json.loads(row["metadata_json"] or "{}")
        plain = meta.get("plain_statement")
        if not isinstance(plain, dict) or not (plain.get("zh") or plain.get("en")):
            plain = {"zh": tid, "en": tid}
        brief = meta.get("brief")
        if not isinstance(brief, dict):
            brief = {"zh": "", "en": ""}
        stmt = row["statement"]
        route_id = row["route_id"] or "default"
        gap = {
            "id": tid,
            "module": row["module"],
            "file": row["file"],
            "statement": stmt,
            "plain_statement": plain,
            "brief": brief,
            "source": meta.get("source") or "",
            "program": meta.get("program") or "",
            "track": route_id,
            "parallel": True,
            "assumptions": [],
            "depends_on": json.loads(row["depends_on_json"] or "[]"),
            "imports": json.loads(row["imports_json"] or "[]"),
            "role": "lemma",
        }
        already = tid in desk_obj.gaps
        desk_obj.gaps[tid] = gap
        desk_obj.statement_hashes[tid] = hashlib.sha256(stmt.encode("utf-8")).hexdigest()
        if isinstance(gap_desks, dict):
            gap_desks[tid] = slug
        if isinstance(task_route, dict):
            task_route[tid] = route_id
        if not already:
            if slug == "goldbach" and isinstance(goldbach_gaps, list):
                if not any(g.get("id") == tid for g in goldbach_gaps):
                    goldbach_gaps.append(gap)
            elif isinstance(problems, dict) and slug in problems:
                pgaps = problems[slug].get("gaps")
                if isinstance(pgaps, list) and not any(g.get("id") == tid for g in pgaps):
                    pgaps.append(gap)
        try:
            with desk_obj.transaction(write=True) as dconn:
                if dconn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_task_openings'"
                ).fetchone():
                    dconn.execute(
                        "INSERT OR IGNORE INTO goldbach_task_openings(gap, opened_at) VALUES (?, ?)",
                        (tid, int(row["opened_at"] or row["created_at"] or time.time())),
                    )
        except sqlite3.Error:
            pass
        touched_desks.add(slug)
        synced += 1

    if touched_desks and hasattr(app, "invalidate_desk_cache"):
        for slug in touched_desks:
            try:
                app.invalidate_desk_cache(desks[slug], verdicts=True)
            except Exception:
                pass
    return synced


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
