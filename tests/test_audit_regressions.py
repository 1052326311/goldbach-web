"""Regression tests covering all 11 findings from Section 7 of REVIEW_REPORT.md (P0-1..5 & #1..6)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import socket
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.import_seed import SeedIntegrityError, import_catalogue
from server.app import GoldbachApplication, create_server, make_handler_class
from server.store import PlatformStore, StoreError
from worker.engines import LeckEngine, MockEngine, stage_overlaid_base
from worker.runner import WorkerDaemon, WorkerHttpClient


class AuditRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gb-v3-reg-")
        self.tmp_path = Path(self.tmp.name)
        self.store = PlatformStore(self.tmp_path / "state")
        self.httpd, self.app = create_server(self.store, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.srv_thread.start()

        self.admin = self.store.issue_token("admin", ["admin", "publish", "submit"])
        self.alice = self.store.issue_token("alice", ["submit"])
        self.bob = self.store.issue_token("bob", ["submit"])
        self.w1 = self.store.issue_token("worker-a", ["worker"])
        self.w2 = self.store.issue_token("worker-b", ["worker"])
        self.opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()
        self.tmp.cleanup()

    def http(self, method: str, path: str, *, token: str = "", body: bytes | None = None, content_type: str = "application/json", headers: dict[str, str] | None = None) -> tuple[int, Any]:
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if body is not None:
            hdrs["Content-Type"] = content_type
        req = Request(self.base_url + path, data=body, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=10) as r:
                raw = r.read()
                return r.status, json.loads(raw.decode("utf-8")) if raw.startswith((b"{", b"[")) else raw
        except HTTPError as err:
            raw = err.read()
            return err.code, json.loads(raw.decode("utf-8")) if raw.startswith((b"{", b"[")) else raw

    # P0-1: Unix Socket handler address_string() safety (no IndexError on empty client_address)
    def test_p0_1_unix_socket_address_string_safety(self) -> None:
        handler_cls = make_handler_class(self.app)
        h = handler_cls.__new__(handler_cls)
        for bad_addr in ("", (), None, ("127.0.0.1", 0)):
            h.client_address = bad_addr
            self.assertTrue(isinstance(h.address_string(), str) and len(h.address_string()) > 0)

    # P0-2: Missing outside-guard.mjs MUST fail with verdict='error' (never skip!)
    def test_p0_2_leck_engine_fails_when_guard_missing(self) -> None:
        fake_base = self.tmp_path / "empty-base"
        (fake_base / "lean").mkdir(parents=True)
        eng = LeckEngine(
            proof_base=fake_base,
            toolchain=fake_base,
            controller_dir=fake_base,
            ownership_check=fake_base / "own.sh",
        )
        job = {
            "payload": {
                "entry_file": "lean/Conjectures/Goldbach/Foo.lean",
                "module": "Conjectures.Goldbach.Foo",
                "kind": "prove",
                "statement": "True",
            }
        }
        res = eng.run_verify(job, {"lean/Conjectures/Goldbach/Foo.lean": "theorem t : True := trivial"}, lambda: fake_base)
        self.assertEqual(res["verdict"], "error")
        self.assertIn("outside-guard.mjs", res["diagnostic"])

    # P0-3: Overlaid base staging MUST NOT mutate hardlinked proof_base inode
    def test_p0_3_overlay_never_mutates_proof_base(self) -> None:
        base = self.tmp_path / "trusted-base"
        target_rel = Path("lean/Conjectures/Goldbach/Shared.lean")
        orig_file = base / target_rel
        orig_file.parent.mkdir(parents=True)
        orig_bytes = b"import Mathlib\ntheorem orig : True := trivial\n"
        orig_file.write_bytes(orig_bytes)
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()

        ov1 = self.tmp_path / "ov1"
        ov2 = self.tmp_path / "ov2"
        (ov1 / target_rel).parent.mkdir(parents=True)
        (ov2 / target_rel).parent.mkdir(parents=True)
        (ov1 / target_rel).write_bytes(b"-- job 1 content\n")
        (ov2 / target_rel).write_bytes(b"-- job 2 content\n")

        st1 = self.tmp_path / "stage1"
        st2 = self.tmp_path / "stage2"
        stage_overlaid_base(base, ov1, st1)
        stage_overlaid_base(base, ov2, st2)

        self.assertEqual(hashlib.sha256(orig_file.read_bytes()).hexdigest(), orig_sha)
        self.assertEqual((st1 / target_rel).read_bytes(), b"-- job 1 content\n")
        self.assertEqual((st2 / target_rel).read_bytes(), b"-- job 2 content\n")

    # P0-4: Rejected Cut & late concurrent prove MUST NOT pollute or overwrite verified_proofs
    def test_p0_4_rejected_cut_and_late_prove_do_not_corrupt_proof_vault(self) -> None:
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-race-task", "statement": "∀ x : ℕ, x = x"}],
            actor=self.store.authenticate_token(self.admin["token"]),
            skip_lean_check=True,
        )
        # 1) Rejected Cut (only 1 premise) must publish NOTHING and mark BOTH submission & job rejected
        sub_cut = self.store.create_submission(
            task_id="L-goldbach-race-task",
            kind="cut",
            files={"Proof.lean": "import Mathlib\ntheorem bad_cut : (∀ x : ℕ, x = x) := by intro x; rfl\n".encode("utf-8")},
            actor=self.store.authenticate_token(self.alice["token"]),
        )
        w1_actor = self.store.authenticate_token(self.w1["token"])
        leased = self.store.worker_lease_job(actor=w1_actor, worker_id="worker-a", capabilities=["standard"])
        res_cut = self.store.worker_complete_job(
            leased["job_id"],
            actor=w1_actor,
            lease_token=leased["lease_token"],
            body={"verdict": "accepted", "children": ["only one premise"]},
        )
        self.assertEqual(res_cut["verdict"], "rejected")
        self.assertEqual(self.store.get_submission(sub_cut["submission_id"])["state"], "rejected")
        self.assertEqual(self.store.get_job(leased["job_id"], viewer=self.store.authenticate_token(self.admin["token"]))["result"]["verdict"], "rejected")
        self.assertEqual(self.store.get_verified_imports_map(), {})

        # 2) Two concurrent prove submissions: alice finishes first and wins; bob finishes second -> superseded & immutable!
        src_alice = "import Mathlib\ntheorem alice_win : (∀ x : ℕ, x = x) := by intro x; rfl\n".encode("utf-8")
        src_bob = "import Mathlib\ntheorem bob_late : (∀ x : ℕ, x = x) := by intro x; exact rfl\n".encode("utf-8")
        s_alice = self.store.create_submission(
            task_id="L-goldbach-race-task", kind="prove", files={"Proof.lean": src_alice},
            actor=self.store.authenticate_token(self.alice["token"]),
        )
        s_bob = self.store.create_submission(
            task_id="L-goldbach-race-task", kind="prove", files={"Proof.lean": src_bob},
            actor=self.store.authenticate_token(self.bob["token"]),
        )
        w2_actor = self.store.authenticate_token(self.w2["token"])
        j_alice = self.store.worker_lease_job(actor=w1_actor, worker_id="worker-a", capabilities=["standard"])
        j_bob = self.store.worker_lease_job(actor=w2_actor, worker_id="worker-b", capabilities=["standard"])

        self.store.worker_complete_job(j_alice["job_id"], actor=w1_actor, lease_token=j_alice["lease_token"], body={"verdict": "accepted"})
        out_bob = self.store.worker_complete_job(j_bob["job_id"], actor=w2_actor, lease_token=j_bob["lease_token"], body={"verdict": "accepted"})

        self.assertEqual(out_bob["submission_state"], "superseded")
        self.assertEqual(out_bob["points_awarded"], 0)
        self.assertEqual(self.store.get_task("L-goldbach-race-task")["canonical_submission_id"], s_alice["submission_id"])
        _, disk_bytes = self.store.read_verified_proof_file("Conjectures.Goldbach.RaceTask")
        self.assertEqual(disk_bytes, src_alice)

    # P0-5: Seed importer rejects missing --lean-root, missing file, or SHA-256 mismatch with full rollback
    def test_p0_5_seed_importer_strict_integrity(self) -> None:
        seed = self.tmp_path / "bad-seed"
        (seed / "lean" / "Conjectures" / "Goldbach").mkdir(parents=True)
        (seed / "lean" / "Conjectures" / "Goldbach" / "ModA.lean").write_bytes(b"theorem a : True := trivial\n")
        vidx = seed / "verified-imports.json"
        vidx.write_text(json.dumps({"Conjectures.Goldbach.ModA": "0" * 64}), encoding="utf-8")

        # Missing --lean-root
        with self.assertRaises(SeedIntegrityError):
            import_catalogue(self.store, gaps_path=None, problems_path=None, verified_index_path=vidx, lean_root=None)
        # Digest mismatch
        with self.assertRaises(SeedIntegrityError):
            import_catalogue(self.store, gaps_path=None, problems_path=None, verified_index_path=vidx, lean_root=seed)
        self.assertEqual(self.store.get_verified_imports_map(), {})

    # #1: Colliding check_statement draft batches roll back cleanly (zero half-batch leak, in_transaction=False)
    def test_issue_1_draft_batch_conflict_rolls_back_atomically(self) -> None:
        admin_actor = self.store.authenticate_token(self.admin["token"])
        w1_actor = self.store.authenticate_token(self.w1["token"])

        r1 = self.store.create_tasks(
            desk="goldbach",
            items=[
                {"id": "L-goldbach-b1-a", "statement": "1 + 1 = 2"},
                {"id": "L-goldbach-collide", "statement": "2 + 2 = 4"},
            ],
            actor=admin_actor,
        )
        r2 = self.store.create_tasks(
            desk="goldbach",
            items=[
                {"id": "L-goldbach-b2-only", "statement": "3 + 3 = 6"},
                {"id": "L-goldbach-collide", "statement": "4 + 4 = 8"},
            ],
            actor=admin_actor,
        )
        j1 = self.store.worker_lease_job(actor=w1_actor, worker_id="worker-a", capabilities=["statement"])
        j2 = self.store.worker_lease_job(actor=w1_actor, worker_id="worker-a", capabilities=["statement"])
        self.store.worker_complete_job(j1["job_id"], actor=w1_actor, lease_token=j1["lease_token"], body={"verdict": "accepted"})
        out2 = self.store.worker_complete_job(j2["job_id"], actor=w1_actor, lease_token=j2["lease_token"], body={"verdict": "accepted"})

        self.assertEqual(out2["verdict"], "rejected")
        self.assertFalse(self.store._conn.in_transaction)
        # First item of colliding batch 2 MUST NOT have leaked into tasks!
        with self.assertRaises(StoreError):
            self.store.get_task("L-goldbach-b2-only")

    # #2: No public lease_token leak, strict worker lease ownership & expiry, diagnostic privacy
    def test_issue_2_job_privacy_and_worker_lease_enforcement(self) -> None:
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-sec-task", "statement": "5 = 5"}],
            actor=self.store.authenticate_token(self.admin["token"]),
            skip_lean_check=True,
        )
        sub = self.store.create_submission(
            task_id="L-goldbach-sec-task", kind="prove",
            files={"Proof.lean": b"import Mathlib\ntheorem t : 5 = 5 := rfl\n"},
            actor=self.store.authenticate_token(self.alice["token"]),
        )
        w1_actor = self.store.authenticate_token(self.w1["token"])
        leased = self.store.worker_lease_job(actor=w1_actor, worker_id="worker-a", capabilities=["standard"])

        # Public GET /api/v1/jobs/{id} MUST NOT expose lease_token, payload, or result
        st, pub_job = self.http("GET", f"/api/v1/jobs/{leased['job_id']}")
        self.assertEqual(st, 200)
        self.assertNotIn("lease_token", pub_job)
        self.assertNotIn("payload", pub_job)

        # Foreign worker-b CANNOT access payload, renew, or complete worker-a's lease
        st_pay, _ = self.http("GET", f"/api/v1/worker/jobs/{leased['job_id']}/payload", token=self.w2["token"], headers={"X-Goldbach-Lease": leased["lease_token"]})
        self.assertEqual(st_pay, 403)
        st_ren, _ = self.http("POST", f"/api/v1/worker/jobs/{leased['job_id']}/renew", token=self.w2["token"], body=json.dumps({"lease_token": leased["lease_token"]}).encode())
        self.assertEqual(st_ren, 403)
        st_res, _ = self.http("POST", f"/api/v1/worker/jobs/{leased['job_id']}/result", token=self.w2["token"], body=json.dumps({"lease_token": leased["lease_token"], "verdict": "accepted"}).encode())
        self.assertEqual(st_res, 403)

        # Expired lease rejected even for owning worker-a
        with self.store._tx():
            self.store._conn.execute("UPDATE jobs SET lease_expires_at = ? WHERE id = ?", (int(time.time()) - 10, leased["job_id"]))
        st_exp, exp_body = self.http("POST", f"/api/v1/worker/jobs/{leased['job_id']}/result", token=self.w1["token"], body=json.dumps({"lease_token": leased["lease_token"], "verdict": "accepted"}).encode())
        self.assertEqual(st_exp, 409)
        self.assertEqual(exp_body["error"], "lease_expired")

        # Unauthenticated submission detail hides diagnostic; owner sees it
        with self.store._tx():
            self.store._conn.execute("UPDATE submissions SET diagnostic='secret compiler error' WHERE id=?", (sub["submission_id"],))
        _, pub_sub = self.http("GET", f"/api/v1/submissions/{sub['submission_id']}")
        self.assertNotIn("diagnostic", pub_sub)
        _, own_sub = self.http("GET", f"/api/v1/submissions/{sub['submission_id']}", token=self.alice["token"])
        self.assertEqual(own_sub["diagnostic"], "secret compiler error")

    # #3: Two-level nested Cut with distinct theorem names & resolved proof module mapping
    def test_issue_3_two_level_nested_cut_assembly_uses_resolved_modules_and_decls(self) -> None:
        w_daemon = WorkerDaemon(
            client=WorkerHttpClient(self.base_url, self.w1["token"]),
            engine=MockEngine(),
            worker_id="worker-a",
            capabilities=["standard", "statement"],
            slots=1,
            overlay_dir=self.tmp_path / "w-ov",
        )
        admin_actor = self.store.authenticate_token(self.admin["token"])
        alice_actor = self.store.authenticate_token(self.alice["token"])
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-grandparent", "statement": "∀ x y : ℕ, x + y = y + x"}],
            actor=admin_actor,
            skip_lean_check=True,
        )
        # Level 1 Cut on grandparent
        self.store.create_submission(
            task_id="L-goldbach-grandparent", kind="cut",
            files={"Proof.lean": b"import Mathlib\n-- premise: \xe2\x88\x80 x : \xe2\x84\x95, x + 0 = x\n-- premise: \xe2\x88\x80 x y : \xe2\x84\x95, x + Nat.succ y = Nat.succ (x + y)\ntheorem cut_lvl1 : (\xe2\x88\x80 x y : \xe2\x84\x95, x + y = y + x) := by omega\n"},
            actor=alice_actor,
        )
        self.assertTrue(w_daemon.run_once())
        c1, c2 = self.store.get_task("L-goldbach-grandparent")["reductions"][0]["premises"]

        # Level 2 Cut on child c1
        c1_stmt = self.store.get_task(c1)["statement"]
        self.store.create_submission(
            task_id=c1, kind="cut",
            files={"Proof.lean": f"import Mathlib\n-- premise: 0 + 0 = 0\n-- premise: ∀ k : ℕ, k + 0 = k → Nat.succ k + 0 = Nat.succ k\ntheorem cut_lvl2 : ({c1_stmt}) := by omega\n".encode()},
            actor=alice_actor,
        )
        self.assertTrue(w_daemon.run_once())
        l1, l2 = self.store.get_task(c1)["reductions"][0]["premises"]

        # Prove leaves l1, l2 with distinct theorem names
        for lid, thm in ((l1, "leaf_base_thm"), (l2, "leaf_step_thm")):
            st = self.store.get_task(lid)["statement"]
            self.store.create_submission(
                task_id=lid, kind="prove",
                files={"Proof.lean": f"import Mathlib\ntheorem {thm} : ({st}) := by omega\n".encode()},
                actor=alice_actor,
            )
            self.assertTrue(w_daemon.run_once())
        # Auto-assembly runs for c1
        self.assertTrue(w_daemon.run_once())
        c1_done = self.store.get_task(c1)
        self.assertEqual(c1_done["status"], "proved")
        self.assertTrue(c1_done["resolved_module"].startswith("Conjectures.Cuts.Assembly"))

        # Prove sibling c2 -> triggers grandparent assembly!
        c2_stmt = self.store.get_task(c2)["statement"]
        self.store.create_submission(
            task_id=c2, kind="prove",
            files={"Proof.lean": f"import Mathlib\ntheorem sibling_c2_thm : ({c2_stmt}) := by omega\n".encode()},
            actor=alice_actor,
        )
        self.assertTrue(w_daemon.run_once())  # verify c2
        self.assertTrue(w_daemon.run_once())  # assembly grandparent

        gp = self.store.get_task("L-goldbach-grandparent")
        self.assertEqual(gp["status"], "proved")
        _, asm_bytes = self.store.read_verified_proof_file(gp["resolved_module"])
        asm_text = asm_bytes.decode("utf-8")
        # Must import c1's ACTUAL Assembly module (NOT unproduced Task module) and apply custom decl names!
        self.assertIn(f"import {c1_done['resolved_module']}", asm_text)
        self.assertIn("cut_lvl1", asm_text)
        self.assertIn(c1_done["resolved_decl"], asm_text)
        self.assertIn("sibling_c2_thm", asm_text)

    # #4: Worker partial sync failure MUST NOT advance _known_verified_sha
    def test_issue_4_worker_partial_sync_does_not_advance_version(self) -> None:
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-sync-ok", "statement": "7 = 7"}],
            actor=self.store.authenticate_token(self.admin["token"]),
            skip_lean_check=True,
        )
        client = WorkerHttpClient(self.base_url, self.w1["token"])
        w_daemon = WorkerDaemon(
            client=client, engine=MockEngine(), worker_id="worker-a",
            capabilities=["standard"], slots=1, overlay_dir=self.tmp_path / "sync-ov",
        )
        self.store.create_submission(
            task_id="L-goldbach-sync-ok", kind="prove",
            files={"Proof.lean": b"import Mathlib\ntheorem s7 : 7 = 7 := rfl\n"},
            actor=self.store.authenticate_token(self.alice["token"]),
        )
        self.assertTrue(w_daemon.run_once())

        # Force a corrupt download on first sync attempt -> _known_verified_sha MUST stay empty
        orig_call = client.call
        def corrupt_once(method, path, **kw):
            if path == "/api/v1/worker/proofs/file":
                return b"CORRUPTED BYTES", {"X-Goldbach-File": "lean/Conjectures/Goldbach/SyncOk.lean"}
            return orig_call(method, path, **kw)

        prev_sha = w_daemon._known_verified_sha
        client.call = corrupt_once  # type: ignore[method-assign]
        w_daemon.sync_proof_overlay()
        self.assertEqual(w_daemon._known_verified_sha, prev_sha)

        # Restore real client -> retry succeeds & advances _known_verified_sha into immutable snapshot
        client.call = orig_call  # type: ignore[method-assign]
        snap = w_daemon.sync_proof_overlay()
        self.assertNotEqual(w_daemon._known_verified_sha, prev_sha)
        self.assertTrue((snap / "lean" / "Conjectures" / "Goldbach" / "SyncOk.lean").is_file())

    # #5: PATCH depends_on validates dangling refs & cycles; refuted dep -> blocked_refuted
    def test_issue_5_patch_depends_on_cycle_and_refuted_readiness(self) -> None:
        admin_actor = self.store.authenticate_token(self.admin["token"])
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {"id": "L-goldbach-dep-a", "statement": "10 = 10"},
                {"id": "L-goldbach-dep-b", "statement": "11 = 11", "depends_on": ["L-goldbach-dep-a"]},
            ],
            actor=admin_actor,
            skip_lean_check=True,
        )
        with self.assertRaises(StoreError) as ctx_miss:
            self.store.update_task_metadata("L-goldbach-dep-a", {"depends_on": ["L-goldbach-nonexistent"]}, actor_handle="admin")
        self.assertEqual(ctx_miss.exception.code, "unknown_dependency")

        with self.assertRaises(StoreError) as ctx_cyc:
            self.store.update_task_metadata("L-goldbach-dep-a", {"depends_on": ["L-goldbach-dep-b"]}, actor_handle="admin")
        self.assertEqual(ctx_cyc.exception.code, "cyclic_dependency")

        # Mark dep-a refuted -> dep-b readiness becomes blocked_refuted (NOT ready!)
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET status='refuted' WHERE id='L-goldbach-dep-a'")
        self.assertEqual(self.store.get_task("L-goldbach-dep-b")["readiness"], "blocked_refuted")

    # #6: Gzip bomb rejected immediately with 413; unsafe tar path rejected
    def test_issue_6_gzip_bomb_and_unsafe_tar_rejected(self) -> None:
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-bomb-task", "statement": "9 = 9"}],
            actor=self.store.authenticate_token(self.admin["token"]),
            skip_lean_check=True,
        )
        bomb = gzip.compress(b"\x00" * (12 * 1024 * 1024))
        st, body = self.http(
            "POST",
            "/api/v1/submissions?task_id=L-goldbach-bomb-task&kind=prove",
            token=self.alice["token"],
            body=bomb,
            content_type="application/gzip",
        )
        self.assertEqual(st, 413)
        self.assertEqual(body["error"], "decompressed_payload_too_large")

        # Tar with path traversal member
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tf:
            ti = tarfile.TarInfo(name="../../escape.lean")
            payload = b"theorem x : 9 = 9 := rfl\n"
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        st2, body2 = self.http(
            "POST",
            "/api/v1/submissions?task_id=L-goldbach-bomb-task&kind=prove",
            token=self.alice["token"],
            body=gzip.compress(tar_buf.getvalue()),
            content_type="application/gzip",
        )
        self.assertEqual(st2, 400)
        self.assertEqual(body2["error"], "invalid_path")


if __name__ == "__main__":
    unittest.main(verbosity=2)
