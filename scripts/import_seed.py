#!/usr/bin/env python3
"""Strict one-shot seed importer: migrate verified mathematical assets into Goldbach v3.

Enforces strict integrity guarantees:
- Every entry in verified-imports.json MUST have a matching non-symlink source file under --lean-root
  whose SHA-256 strictly matches the trusted index digest. Missing files or digest mismatches abort
  the entire migration with a rollback.
- Tasks are marked 'proved' ONLY when their module is present in the verified-imports index (never
  merely because an unverified file happens to exist on disk).
- Every task file path and verified proof path is strictly confined underneath the target root.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import policy
from server.store import PlatformStore, atomic_write_bytes


class SeedIntegrityError(RuntimeError):
    """Raised when seed sources are missing, malformed, or fail SHA-256 verification."""


def import_catalogue(
    store: PlatformStore,
    *,
    gaps_path: Path | None,
    problems_path: Path | None,
    verified_index_path: Path | None,
    lean_root: Path | None,
) -> dict[str, int]:
    now = int(time.time())
    verified_map: dict[str, str] = {}
    if verified_index_path is not None:
        if not verified_index_path.is_file():
            raise SeedIntegrityError(f"verified-imports file not found: {verified_index_path}")
        verified_map = json.loads(verified_index_path.read_text(encoding="utf-8"))
        if not isinstance(verified_map, dict):
            raise SeedIntegrityError("verified-imports.json must be a JSON object")

    if verified_map and (lean_root is None or not lean_root.is_dir()):
        raise SeedIntegrityError("--lean-root directory is required when importing verified-imports.json")

    # Pre-validate ALL verified proof files & SHA-256 digests BEFORE mutating DB or disk
    verified_blobs: dict[str, tuple[str, bytes, str, str]] = {}
    for mod, expected_sha in sorted(verified_map.items()):
        if not policy.PROOF_MODULE_RE.fullmatch(mod):
            raise SeedIntegrityError(f"invalid verified module name: {mod!r}")
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            raise SeedIntegrityError(f"invalid expected SHA-256 for {mod!r}")
        relpath = policy.module_to_relpath(mod)
        try:
            src = policy.safe_join(lean_root, relpath)  # type: ignore[arg-type]
        except ValueError as exc:
            raise SeedIntegrityError(f"unsafe verified path for {mod!r}: {exc}") from exc
        if src.is_symlink() or not src.is_file():
            raise SeedIntegrityError(f"missing verified source file for {mod}: expected {src}")
        raw = src.read_bytes()
        actual_sha = policy.sha256_bytes(raw)
        if actual_sha != expected_sha.lower():
            raise SeedIntegrityError(
                f"SHA-256 mismatch for {mod}: index={expected_sha.lower()} actual={actual_sha}"
            )
        decl_name = policy.extract_theorem_name(raw.decode("utf-8"), mod)
        verified_blobs[mod] = (relpath, raw, actual_sha, decl_name)

    desks_data: dict[str, dict] = {}
    if gaps_path is not None:
        if not gaps_path.is_file():
            raise SeedIntegrityError(f"gaps.json not found: {gaps_path}")
        desks_data["goldbach"] = json.loads(gaps_path.read_text(encoding="utf-8"))
    if problems_path is not None:
        if not problems_path.is_file():
            raise SeedIntegrityError(f"problems.json not found: {problems_path}")
        probs = json.loads(problems_path.read_text(encoding="utf-8"))
        for slug, cfg in probs.items():
            if isinstance(cfg, dict) and "gaps" in cfg:
                desks_data[slug] = cfg

    counts = {"desks": 0, "routes": 0, "tasks": 0, "proved_tasks": 0, "verified_proofs": 0}
    post_commit_writes: list[tuple[Path, bytes]] = []

    with store._tx():
        for slug, doc in desks_data.items():
            store._conn.execute(
                "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                (slug, slug, slug, now),
            )
            counts["desks"] += 1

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
                counts["routes"] += 1

            for gap in doc.get("gaps") or []:
                tid = str(gap.get("id", "")).strip()
                mod = str(gap.get("module", "")).strip()
                fpath = str(gap.get("file", "")).strip()
                stmt = policy.normalize_statement(str(gap.get("statement", "")))
                if not (tid and mod and fpath and stmt):
                    continue
                if not fpath.startswith("lean/Conjectures/") or not fpath.endswith(".lean"):
                    raise SeedIntegrityError(f"unsafe task file path for {tid!r}: {fpath!r}")
                # Verify path containment cleanly
                policy.safe_join(store.proofs_dir, fpath)

                # Mark proved ONLY if backed by a digest-verified entry in verified-imports.json
                is_proved = mod in verified_blobs
                status = "proved" if is_proved else ("closed" if gap.get("claims_closed") else "open")
                resolved_mod = mod if is_proved else None
                resolved_sha = verified_blobs[mod][2] if is_proved else None
                resolved_decl = verified_blobs[mod][3] if is_proved else None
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
                        resolved_mod, resolved_sha, resolved_decl,
                        "seed" if is_proved else None,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    counts["tasks"] += 1
                    if status == "proved":
                        counts["proved_tasks"] += 1

        for mod, (relpath, raw, actual_sha, decl_name) in verified_blobs.items():
            dest = policy.safe_join(store.proofs_dir, relpath)
            row = store._conn.execute("SELECT id, desk FROM tasks WHERE module = ?", (mod,)).fetchone()
            task_id = row["id"] if row else f"seed:{mod}"
            desk = row["desk"] if row else "goldbach"
            store._conn.execute(
                """
                INSERT OR REPLACE INTO verified_proofs(
                    module, desk, task_id, submission_id, entry_file, entry_sha256,
                    decl_name, files_json, manifest_json, verified_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    mod, desk, task_id, "seed", relpath, actual_sha, decl_name,
                    json.dumps([{"path": relpath, "sha256": actual_sha, "bytes": len(raw)}]),
                    json.dumps({"origin": "seed"}),
                    now,
                ),
            )
            post_commit_writes.append((dest, raw))
            counts["verified_proofs"] += 1

    # Promote verified files & rebuild index ONLY AFTER DB commit succeeded
    with store._lock:
        for dest, raw in post_commit_writes:
            atomic_write_bytes(dest, raw)
        store._rebuild_verified_index_locked()

    return counts


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Strictly import verified mathematical seed assets into Goldbach v3")
    p.add_argument("--state", required=True, help="Target Goldbach v3 state directory")
    p.add_argument("--gaps", help="Path to research/gaps.json")
    p.add_argument("--problems", help="Path to research/problems.json")
    p.add_argument("--verified-imports", help="Path to verified-imports.json")
    p.add_argument("--lean-root", help="Repo root containing lean/Conjectures/**/*.lean (required with --verified-imports)")
    args = p.parse_args(argv)

    store = PlatformStore(args.state)
    try:
        counts = import_catalogue(
            store,
            gaps_path=Path(args.gaps) if args.gaps else None,
            problems_path=Path(args.problems) if args.problems else None,
            verified_index_path=Path(args.verified_imports) if args.verified_imports else None,
            lean_root=Path(args.lean_root) if args.lean_root else None,
        )
        print(json.dumps({"ok": True, **counts}, indent=2))
    except SeedIntegrityError as exc:
        print(f"SEED IMPORT FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
    finally:
        store.close()


if __name__ == "__main__":
    main()
