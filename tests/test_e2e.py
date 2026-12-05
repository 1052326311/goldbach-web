"""Full end-to-end test suite for Goldbach v3 (Server + CLI + Worker + Seed Importer)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.import_seed import import_catalogue
from server.app import create_server
from server.store import PlatformStore
from worker.engines import MockEngine
from worker.runner import WorkerDaemon, WorkerHttpClient


class GoldbachV3EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gb-v3-test-")
        self.tmp_path = Path(self.tmp.name)
        self.state_dir = self.tmp_path / "state"
        self.store = PlatformStore(self.state_dir)
        self.httpd, self.app = create_server(
            self.store,
            host="127.0.0.1",
            port=0,
            public_origin="https://v3.goldbach.tech",
        )
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

        self.admin_tok = self.store.issue_token("alice", ["admin", "publish", "submit"])["token"]
        self.user_tok = self.store.issue_token("bob", ["submit"])["token"]
        self.worker_tok = self.store.issue_token("worker-1", ["worker"])["token"]

        self.worker = WorkerDaemon(
            client=WorkerHttpClient(self.base_url, self.worker_tok),
            engine=MockEngine(),
            worker_id="worker-1",
            capabilities=["standard", "grh", "statement"],
            slots=2,
            overlay_dir=self.tmp_path / "worker-overlay",
            poll_interval=0.1,
            heartbeat_interval=60.0,
        )
        self.worker.send_heartbeat()
        self.worker_thread = threading.Thread(target=self.worker.serve_forever, daemon=True)
        self.worker_thread.start()

    def tearDown(self) -> None:
        self.worker.stop()
        self.worker_thread.join(timeout=3)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()
        self.tmp.cleanup()

    def run_cli(self, *args: str, token: str | None = None, expect_ok: bool = True) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(ROOT / "cli" / "gb.py"), "--url", self.base_url]
        if token:
            cmd.extend(["--token", token])
        cmd.extend(args)
        env = dict(os.environ)
        env.update({
            "PYTHONUTF8": "1",
            "XDG_CONFIG_HOME": str(self.tmp_path / "cfg"),
            "XDG_STATE_HOME": str(self.tmp_path / "cli-state"),
        })
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env, timeout=20)
        if expect_ok and proc.returncode != 0:
            self.fail(f"CLI failed ({proc.returncode}): {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc

    def test_01_full_lifecycle_publish_submit_folder_cut_assembly_and_sync(self) -> None:
        raw_cli = WorkerHttpClient(self.base_url, "").call("GET", "/downloads/gb.py")[0].decode("utf-8")
        self.assertIn("DEFAULT_URL = 'https://v3.goldbach.tech'", raw_cli)
        html = WorkerHttpClient(self.base_url, "").call("GET", "/")[0].decode("utf-8")
        self.assertIn("Goldbach v3", html)

        # Scope enforcement
        bad_pub = self.run_cli(
            "task", "add", "--desk", "goldbach", "--id", "L-goldbach-unauth-test",
            "--statement", "∀ n : ℕ, n = n",
            token=self.user_tok, expect_ok=False,
        )
        self.assertNotEqual(bad_pub.returncode, 0)
        self.assertIn("403", bad_pub.stderr)

        # Publish dynamic task via Worker check_statement
        pub = self.run_cli(
            "task", "add",
            "--desk", "goldbach",
            "--id", "L-goldbach-base-lemma",
            "--statement", "∀ n : ℕ, n + 0 = n",
            "--zh", "自然数加零等于自身",
            "--en", "Natural plus zero equals itself",
            "--wait",
            token=self.admin_tok,
        )
        self.assertEqual(json.loads(pub.stdout)["result"]["verdict"], "accepted")

        # Invalid statement rejected
        bad_stmt = self.run_cli(
            "task", "add",
            "--desk", "goldbach",
            "--id", "L-goldbach-bad-stmt",
            "--statement", "INVALID_LEAN_PROP",
            "--wait",
            token=self.admin_tok, expect_ok=False,
        )
        self.assertEqual(bad_stmt.returncode, 2)

        # Trivial `True` cheat on a concrete mathematical goal MUST be rejected without mutating state
        cheat_true = self.tmp_path / "CheatTrue.lean"
        cheat_true.write_text("import Mathlib\n\ntheorem fake_proof : True := trivial\n", encoding="utf-8")
        sub_cheat = self.run_cli(
            "submit", "L-goldbach-base-lemma", str(cheat_true),
            "--model", "gpt-5.4", "--harness", "codex", "--wait", "--poll-interval", "0.1", "--json",
            token=self.user_tok, expect_ok=False,
        )
        self.assertEqual(sub_cheat.returncode, 2)
        self.assertEqual(json.loads(sub_cheat.stdout)["state"], "rejected")
        self.assertEqual(self.store.get_task("L-goldbach-base-lemma")["status"], "open")
        self.assertNotIn("Conjectures.Goldbach.BaseLemma", self.store.get_verified_imports_map())

        # Valid single-file proof matching frozen statement
        proof1 = self.tmp_path / "BaseLemma.lean"
        proof1.write_text("import Mathlib\n\ntheorem base_lemma : (∀ n : ℕ, n + 0 = n) := by\n  intro n\n  rfl\n", encoding="utf-8")
        sub1 = self.run_cli(
            "submit", "L-goldbach-base-lemma", str(proof1),
            "--model", "gpt-5.4", "--harness", "codex", "--wait", "--poll-interval", "0.1", "--json",
            token=self.user_tok,
        )
        res1 = json.loads(sub1.stdout)
        self.assertEqual(res1["state"], "accepted")
        self.assertGreaterEqual(res1["points_awarded"], 1)
        self.assertIn("Conjectures.Goldbach.BaseLemma", self.store.get_verified_imports_map())

        # Downstream multi-file folder submission (GBDL v2)
        self.run_cli(
            "task", "add",
            "--desk", "goldbach",
            "--id", "L-goldbach-folder-task",
            "--statement", "∀ n : ℕ, n + 0 + 0 = n",
            "--depends-on", "L-goldbach-base-lemma",
            "--imports", "Conjectures.Goldbach.BaseLemma",
            "--wait",
            token=self.admin_tok,
        )
        folder = self.tmp_path / "folder_proof"
        (folder / "FolderTask").mkdir(parents=True)
        (folder / "FolderTask" / "Helper.lean").write_text(
            "import Mathlib\nimport Conjectures.Goldbach.BaseLemma\n\ndef helper_id (n : ℕ) : ℕ := n\n",
            encoding="utf-8",
        )
        (folder / "FolderTask.lean").write_text(
            "import Mathlib\nimport Conjectures.Goldbach.BaseLemma\nimport Conjectures.Goldbach.FolderTask.Helper\n\n"
            "theorem folder_main : (∀ n : ℕ, n + 0 + 0 = n) := by\n  intro n\n  rfl\n",
            encoding="utf-8",
        )
        sub2 = self.run_cli(
            "submit", "L-goldbach-folder-task", str(folder),
            "--model", "claude-4", "--harness", "claude-code", "--wait", "--poll-interval", "0.1", "--json",
            token=self.user_tok,
        )
        res2 = json.loads(sub2.stdout)
        self.assertEqual(res2["state"], "accepted")
        self.assertEqual(res2["file_count"], 2)
        vmap2 = self.store.get_verified_imports_map()
        self.assertIn("Conjectures.Goldbach.FolderTask", vmap2)
        self.assertIn("Conjectures.Goldbach.FolderTask.Helper", vmap2)

        snap = self.worker.sync_proof_overlay()
        self.assertTrue((snap / "lean" / "Conjectures" / "Goldbach" / "BaseLemma.lean").is_file())

        # Cut -> prove both concrete child statements -> auto-assembly -> parent proved
        self.run_cli(
            "task", "add",
            "--desk", "goldbach",
            "--id", "L-goldbach-parent-goal",
            "--statement", "∀ a b : ℕ, a + b = b + a",
            "--wait",
            token=self.admin_tok,
        )
        cut_file = self.tmp_path / "CutParent.lean"
        cut_file.write_text(
            "import Mathlib\n"
            "-- premise: ∀ a : ℕ, a + 0 = a\n"
            "-- premise: ∀ a b : ℕ, a + Nat.succ b = Nat.succ (a + b)\n"
            "theorem add_comm_cut : (∀ a b : ℕ, a + b = b + a) := by\n  omega\n",
            encoding="utf-8",
        )
        sub_cut = self.run_cli(
            "submit", "L-goldbach-parent-goal", str(cut_file),
            "--kind", "cut", "--model", "gpt-5.4", "--harness", "codex",
            "--wait", "--poll-interval", "0.1", "--json",
            token=self.user_tok,
        )
        self.assertEqual(json.loads(sub_cut.stdout)["state"], "accepted")

        parent_detail = self.store.get_task("L-goldbach-parent-goal")
        child_ids = parent_detail["reductions"][0]["premises"]
        self.assertEqual(len(child_ids), 2)

        for idx, cid in enumerate(child_ids):
            child_task = self.store.get_task(cid)
            cf = self.tmp_path / f"Child{idx}.lean"
            cf.write_text(
                f"import Mathlib\n\ntheorem child_lemma_{idx} : ({child_task['statement']}) := by\n  omega\n",
                encoding="utf-8",
            )
            sc = self.run_cli(
                "submit", cid, str(cf), "--wait", "--poll-interval", "0.1", "--json",
                token=self.user_tok,
            )
            self.assertEqual(json.loads(sc.stdout)["state"], "accepted")

        deadline = time.time() + 5.0
        while time.time() < deadline:
            if self.store.get_task("L-goldbach-parent-goal")["status"] == "proved":
                break
            time.sleep(0.1)
        solved_parent = self.store.get_task("L-goldbach-parent-goal")
        self.assertEqual(solved_parent["status"], "proved")
        self.assertTrue(solved_parent["resolved_module"].startswith("Conjectures.Cuts.Assembly"))

        # Static guardrail rejects sorry before hitting worker
        bad_proof = self.tmp_path / "Bad.lean"
        bad_proof.write_text("import Mathlib\n\ntheorem cheat : True := by sorry\n", encoding="utf-8")
        self.run_cli(
            "task", "add", "--desk", "goldbach", "--id", "L-goldbach-refute-me",
            "--statement", "1 = 2", "--skip-lean-check", token=self.admin_tok,
        )
        fail_guard = self.run_cli(
            "submit", "L-goldbach-refute-me", str(bad_proof),
            token=self.user_tok, expect_ok=False,
        )
        self.assertEqual(fail_guard.returncode, 1)
        self.assertIn("sorry", fail_guard.stderr)

        # Refutation marks task refuted
        ref_proof = self.tmp_path / "Refute.lean"
        ref_proof.write_text("import Mathlib\n\ntheorem refutation : ¬ (1 = 2) := by decide\n", encoding="utf-8")
        sub_ref = self.run_cli(
            "submit", "L-goldbach-refute-me", str(ref_proof),
            "--kind", "refute", "--wait", "--poll-interval", "0.1", "--json",
            token=self.user_tok,
        )
        self.assertEqual(json.loads(sub_ref.stdout)["state"], "accepted")
        self.assertEqual(self.store.get_task("L-goldbach-refute-me")["status"], "refuted")

        ranks = json.loads(self.run_cli("rankings").stdout)["rankings"]
        self.assertEqual(ranks[0]["handle"], "bob")
        workers = json.loads(self.run_cli("workers").stdout)["workers"]
        self.assertEqual(len(workers), 1)
        self.assertTrue(workers[0]["online"])

    def test_02_seed_importer_and_supersede(self) -> None:
        seed_dir = self.tmp_path / "seed"
        (seed_dir / "lean" / "Conjectures" / "Goldbach").mkdir(parents=True)
        done_src = b"import Mathlib\ntheorem already_done_thm : True := trivial\n"
        (seed_dir / "lean" / "Conjectures" / "Goldbach" / "AlreadyDone.lean").write_bytes(done_src)
        done_sha = hashlib.sha256(done_src).hexdigest()
        # Unverified file sitting on disk must NOT auto-mark its task proved!
        (seed_dir / "lean" / "Conjectures" / "Goldbach" / "OpenSeed.lean").write_bytes(
            b"import Mathlib\ntheorem stray : 2 + 2 = 4 := rfl\n"
        )

        gaps_json = seed_dir / "gaps.json"
        gaps_json.write_text(json.dumps({
            "tracks": [{"id": "t1", "title": {"zh": "路线1", "en": "Track 1"}}],
            "gaps": [
                {
                    "id": "L-goldbach-already-done",
                    "module": "Conjectures.Goldbach.AlreadyDone",
                    "file": "lean/Conjectures/Goldbach/AlreadyDone.lean",
                    "statement": "True",
                    "track": "t1",
                },
                {
                    "id": "L-goldbach-open-seed",
                    "module": "Conjectures.Goldbach.OpenSeed",
                    "file": "lean/Conjectures/Goldbach/OpenSeed.lean",
                    "statement": "2 + 2 = 4",
                    "track": "t1",
                },
            ],
        }), encoding="utf-8")
        vidx = seed_dir / "verified-imports.json"
        vidx.write_text(json.dumps({"Conjectures.Goldbach.AlreadyDone": done_sha}), encoding="utf-8")

        counts = import_catalogue(
            self.store,
            gaps_path=gaps_json,
            problems_path=None,
            verified_index_path=vidx,
            lean_root=seed_dir,
        )
        self.assertEqual(counts["tasks"], 2)
        self.assertEqual(counts["proved_tasks"], 1)
        self.assertEqual(self.store.get_task("L-goldbach-already-done")["status"], "proved")
        self.assertEqual(self.store.get_task("L-goldbach-open-seed")["status"], "open")
        _, downloaded = self.store.read_verified_proof_file("Conjectures.Goldbach.AlreadyDone")
        self.assertEqual(downloaded, done_src)

        self.worker.stop()
        self.worker_thread.join(timeout=3)
        actor = self.store.authenticate_token(self.user_tok)
        s1 = self.store.create_submission(
            task_id="L-goldbach-open-seed", kind="prove",
            files={"Proof.lean": b"import Mathlib\ntheorem p1 : 2 + 2 = 4 := rfl\n"},
            actor=actor,
        )
        s2 = self.store.create_submission(
            task_id="L-goldbach-open-seed", kind="prove",
            files={"Proof.lean": b"import Mathlib\ntheorem p2 : 2 + 2 = 4 := by decide\n"},
            actor=actor,
        )
        self.assertIn(s1["submission_id"], s2["superseded"])
        self.assertEqual(self.store.get_submission(s1["submission_id"])["state"], "superseded")
        self.assertEqual(self.store.get_submission(s2["submission_id"])["state"], "queued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
