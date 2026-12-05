"""Tests for dynamic DB-backed task catalogue, zero-click publishing, and CLI integration."""

import argparse
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from deploy import dynamic_tasks, reductions
from deploy.desk import Desk, contributor_pass
from deploy.web.board import BoardCache
from tools import goldbach as cli


SAMPLE_GAPS = [
    {
        "id": "L-goldbach-base-seed",
        "module": "Conjectures.Goldbach.BaseSeed",
        "file": "lean/Conjectures/Goldbach/BaseSeed.lean",
        "statement": "∀ n : ℕ, n + 0 = n",
        "plain_statement": {"zh": "自然数加零不变。", "en": "Adding zero preserves a natural number."},
        "brief": {"zh": "基础引理。", "en": "Base lemma."},
        "source": "https://arxiv.org/abs/2607.27282v2",
        "track": "minor-truncation",
        "program": "foundation",
        "imports": [],
        "depends_on": [],
    }
]


class _FakeApp:
    def __init__(self, tmp: Path):
        self.SECRET = b"test-secret-key-for-dynamic-tasks"
        self.CREDS = tmp / "creds"
        self.CREDS.mkdir(parents=True, exist_ok=True)
        self.CATALOGUE_ROOT = tmp / "catalogue"
        self.CATALOGUE_ROOT.mkdir(parents=True, exist_ok=True)
        self.PUBLIC_SITE = "https://www.goldbach.tech/"
        self.GOLDBACH_CATALOGUE = {
            "gaps": SAMPLE_GAPS,
            "tracks": [
                {
                    "id": "minor-truncation",
                    "title": {"zh": "次弧截断", "en": "Minor truncation"},
                    "description": {"zh": "次弧分析路线", "en": "Minor arc route"},
                    "feeds": [],
                }
            ],
        }
        self.PROBLEMS = {
            "twin-primes": {
                "gaps": [],
                "roadmap": [
                    {"route_id": "sieve-core", "en": ["Sieve core", "Core"], "zh": ["筛法核心", "核心"], "tasks": []}
                ],
            }
        }
        self.DESK = Desk(tmp / "verdicts.sqlite3", SAMPLE_GAPS, self.SECRET)
        self.TWIN = Desk(tmp / "twin-primes.sqlite3", [], self.SECRET, slug="twin-primes")
        self.DESKS = {"goldbach": self.DESK, "twin-primes": self.TWIN}
        self.GAP_DESKS = {g["id"]: "goldbach" for g in SAMPLE_GAPS}
        self.BOARD_CACHE = BoardCache()
        self.invalidated = []

    def gap_desk(self, gap):
        slug = self.GAP_DESKS.get(gap)
        if slug is not None:
            return self.DESKS.get(slug)
        for candidate in sorted(self.DESKS, key=len, reverse=True):
            if gap.startswith(f"L-{candidate}-"):
                scope = self.DESKS[candidate]
                with scope.transaction() as conn:
                    if dynamic_tasks.load_dynamic_task(conn, gap) is not None:
                        return scope
                return None
        return None

    def invalidate_desk_cache(self, desk, *, verdicts=False):
        self.invalidated.append((desk.slug, verdicts))
        self.BOARD_CACHE.invalidate(desk, verdicts=verdicts)


class DynamicTasksTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app = _FakeApp(self.tmp)
        self.now = int(time.time())
        self.uid = 12345678
        self.handle = "publisher-one"
        self.auth_header = contributor_pass(self.app.SECRET, self.uid, self.handle, self.now + 3600)
        self.headers = {"X-Goldbach-Auth": self.auth_header}
        (self.app.CREDS / "task-publisher-uids").write_text(f"# primary publisher\n{self.uid}\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _sample_single_payload(self, task_id="L-goldbach-square-split", statement="∀ a b : ℕ, (a + b) * 1 = a + b"):
        return {
            "problem": "goldbach",
            "route": "minor-truncation",
            "parent_id": "L-goldbach-base-seed",
            "task": {
                "id": task_id,
                "statement": statement,
                "plain_statement": {"zh": "乘一恒等式。", "en": "Multiplying by one is identity."},
                "brief": {"zh": "简单代数检验。", "en": "Simple algebraic check."},
                "source": "https://arxiv.org/abs/2607.27282v2",
                "program": "foundation",
                "depends_on": ["L-goldbach-base-seed"],
                "imports": [],
                "reductions": True,
            },
        }

    def test_allowlist_hot_reloads_from_credentials_file(self):
        with patch.dict(os.environ, {"GOLDBACH_TASK_PUBLISHER_UIDS": "", "GOLDBACH_TASK_PUBLISHER_FILE": ""}):
            self.assertEqual(dynamic_tasks.allowed_publisher_uids(self.app.CREDS), {self.uid})
            p = self.app.CREDS / "task-publisher-uids"
            p.write_text(f"{self.uid}\n99887766 # agent\n", encoding="utf-8")
            os.utime(p, (time.time() + 5, time.time() + 5))
            self.assertEqual(dynamic_tasks.allowed_publisher_uids(self.app.CREDS), {self.uid, 99887766})

    def test_auth_and_allowlist_enforcement(self):
        payload = self._sample_single_payload()
        with patch.dict(os.environ, {"GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": "1", "GOLDBACH_TASK_PUBLISHER_UIDS": ""}):
            status, body = dynamic_tasks.create_tasks(self.app, payload, {}, self.now)
            self.assertEqual(status, 401)
            self.assertEqual(body["error"], "contributor_auth_required")

            other_auth = contributor_pass(self.app.SECRET, 777777, "outsider", self.now + 3600)
            status, body = dynamic_tasks.create_tasks(self.app, payload, {"X-Goldbach-Auth": other_auth}, self.now)
            self.assertEqual(status, 403)
            self.assertEqual(body["error"], "publisher_not_authorized")

            (self.app.CREDS / "task-publisher-uids").unlink()
            status, body = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(status, 503)
            self.assertEqual(body["error"], "dynamic_tasks_unconfigured")

    def test_create_dry_run_and_end_to_end_claim_submit_authorize_resolve(self):
        payload = self._sample_single_payload()
        with patch.dict(os.environ, {"GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": "1", "GOLDBACH_STATEMENT_CHECK_URL": ""}):
            # Dry run validates without writing to SQLite.
            status, dry = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now, dry_run=True)
            self.assertEqual(status, 200)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["tasks"][0]["module"], "Conjectures.Goldbach.SquareSplit")
            self.assertIsNone(self.app.gap_desk("L-goldbach-square-split"))

            # Real publish writes immediately and invalidates caches.
            status, res = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(status, 201)
            self.assertTrue(res["created"])
            self.assertEqual(res["tasks"][0]["file"], "lean/Conjectures/Goldbach/SquareSplit.lean")
            self.assertIn(("goldbach", True), self.app.invalidated)

        # Immediately routable via gap_desk, resolve_module, direct_task, and submit_direct.
        self.assertIs(self.app.gap_desk("L-goldbach-square-split"), self.app.DESK)
        resolved = self.app.DESK.resolve_module("Conjectures.Goldbach.SquareSplit")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["kind"], "prove")
        self.assertEqual(resolved["gap"]["id"], "L-goldbach-square-split")
        self.assertTrue(resolved["gap"]["dynamic"])

        with self.app.DESK.transaction() as conn:
            st, prep = self.app.DESK.direct_task(conn, {"gap": "L-goldbach-square-split", "kind": "prove"}, self.now)
            self.assertEqual(st, 200)
            gap = prep["gap"]
            self.assertEqual(gap["module"], "Conjectures.Goldbach.SquareSplit")
            self.assertTrue(gap["dynamic"])

        # CLI matching_task accepts dynamic task without local gaps.json entry.
        self.assertTrue(cli.matching_task(gap, None, "prove", "goldbach"))
        bad_gap = {**gap, "module": "Conjectures.Goldbach.WrongName"}
        self.assertFalse(cli.matching_task(bad_gap, None, "prove", "goldbach"))

        # Direct submission + CI authorize works end-to-end.
        token = "A" * 43
        src_sha = "1" * 64
        st, sub = self.app.DESK.submit_direct(
            {
                "gap": gap["id"],
                "kind": "prove",
                "module": gap["module"],
                "statement_sha256": reductions.digest(gap["statement"]),
                "source_sha256": src_sha,
                "agent": {"model": "gemini-4-neon", "harness": "codex"},
            },
            f"Bearer {token}",
            self.auth_header,
            "127.0.0.1",
            self.now,
        )
        self.assertEqual(st, 200, sub)
        auth_body = {
            "pr": 0,
            "head": sub["submission_id"],
            "handle": self.handle,
            "gap": gap["id"],
            "kind": "prove",
            "module": gap["module"],
            "run_id": 9001,
            "statement_sha256": reductions.digest(gap["statement"]),
        }
        raw = json.dumps(auth_body).encode()
        sig = "sha256=" + hmac.new(self.app.SECRET, raw, hashlib.sha256).hexdigest()
        st, auth_res = self.app.DESK.authorize(auth_body, sig, raw, self.now)
        self.assertEqual(st, 200, auth_res)
        self.assertTrue(auth_res["authorized"])

    def test_remote_lean_statement_checker_integration(self):
        payload = self._sample_single_payload()
        # Fail closed when checker URL is unconfigured and skip flag is unset.
        with patch.dict(os.environ, {"GOLDBACH_STATEMENT_CHECK_URL": "", "GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": ""}):
            status, body = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(status, 503)
            self.assertEqual(body["error"], "statement_checker_unconfigured")

        # Remote checker rejects invalid Lean proposition.
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = json.dumps(
            {"ok": False, "diagnostic": "unknown identifier 'Foo'"}
        ).encode()
        with patch.dict(os.environ, {"GOLDBACH_STATEMENT_CHECK_URL": "http://127.0.0.1:9999/check-statement"}), \
             patch.object(dynamic_tasks.urllib.request, "urlopen", return_value=fake_resp):
            status, body = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(status, 422)
            self.assertEqual(body["error"], "lean_statement_check_failed")
            self.assertIn("Foo", body["diagnostic"])

        # Remote checker approves Lean proposition -> saved with lean_checked=True.
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value.read.return_value = json.dumps({"ok": True, "elapsed_ms": 1200}).encode()
        with patch.dict(os.environ, {"GOLDBACH_STATEMENT_CHECK_URL": "http://127.0.0.1:9999/check-statement"}), \
             patch.object(dynamic_tasks.urllib.request, "urlopen", return_value=ok_resp):
            status, body = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(status, 201)
            self.assertTrue(body["lean_checked"])

    def test_validation_guards_duplicates_cycles_and_changeset_v1(self):
        with patch.dict(os.environ, {"GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": "1"}):
            # Forbidden keyword in statement.
            bad_stmt = self._sample_single_payload(statement="∀ n : ℕ, sorry")
            status, body = dynamic_tasks.create_tasks(self.app, bad_stmt, self.headers, self.now)
            self.assertEqual(status, 400)
            self.assertEqual(body["error"], "invalid_statement")

            # Duplicate statement against static catalogue.
            dup_stmt = self._sample_single_payload(statement="∀ n : ℕ,   n + 0 = n")
            status, body = dynamic_tasks.create_tasks(self.app, dup_stmt, self.headers, self.now)
            self.assertEqual(status, 409)
            self.assertEqual(body["error"], "duplicate_statement")
            self.assertEqual(body["existing_task_id"], "L-goldbach-base-seed")

            # Dependency cycle within a batch (change-set.v1 style).
            cycle_payload = {
                "version": 1,
                "problem": "goldbach",
                "parent": {
                    "id": "L-goldbach-base-seed",
                    "statement_sha256": reductions.digest(SAMPLE_GAPS[0]["statement"]),
                },
                "tasks": [
                    {
                        "id": "L-goldbach-cycle-a",
                        "statement": "∀ k : ℕ, k + 1 = 1 + k",
                        "plain_statement": {"zh": "A", "en": "A"},
                        "brief": {"zh": "A", "en": "A"},
                        "source": "https://arxiv.org/abs/2607.27282v2",
                        "program": "foundation",
                        "depends_on": ["L-goldbach-cycle-b"],
                        "route": "minor-truncation",
                    },
                    {
                        "id": "L-goldbach-cycle-b",
                        "statement": "∀ k : ℕ, k + 2 = 2 + k",
                        "plain_statement": {"zh": "B", "en": "B"},
                        "brief": {"zh": "B", "en": "B"},
                        "source": "https://arxiv.org/abs/2607.27282v2",
                        "program": "foundation",
                        "depends_on": ["L-goldbach-cycle-a"],
                        "route": "minor-truncation",
                    },
                ],
            }
            status, body = dynamic_tasks.create_tasks(self.app, cycle_payload, self.headers, self.now)
            self.assertEqual(status, 400)
            self.assertEqual(body["error"], "dependency_cycle")

    def test_update_close_reopen_dynamic_route_and_export(self):
        with patch.dict(os.environ, {"GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": "1"}):
            # Create a new dynamic route first.
            st, rres = dynamic_tasks.create_route(
                self.app,
                {
                    "problem": "goldbach",
                    "id": "signed-window",
                    "title": {"zh": "有符号窗口", "en": "Signed window"},
                    "description": {"zh": "动态新路线", "en": "Dynamic route"},
                    "feeds": ["minor-truncation"],
                },
                self.headers,
                self.now,
            )
            self.assertEqual(st, 201, rres)

            # Publish a task directly into the new dynamic route.
            payload = self._sample_single_payload()
            payload["route"] = "signed-window"
            st, _ = dynamic_tasks.create_tasks(self.app, payload, self.headers, self.now)
            self.assertEqual(st, 201)

            # Frozen fields cannot be mutated.
            st, body = dynamic_tasks.update_task(
                self.app, "L-goldbach-square-split", {"statement": "True"}, self.headers, self.now
            )
            self.assertEqual(st, 409)
            self.assertEqual(body["error"], "frozen_field_immutable")

            # Mutable fields update immediately.
            st, body = dynamic_tasks.update_task(
                self.app,
                "L-goldbach-square-split",
                {"brief": {"zh": "更新后的提示", "en": "Updated brief"}},
                self.headers,
                self.now,
            )
            self.assertEqual(st, 200)
            self.assertEqual(body["task"]["brief"]["en"], "Updated brief")

            # Claim, then close -> unsubmitted lease is released and new claims are blocked.
            st, claim_res = self.app.DESK.claim(
                {"handle": "worker-a", "gap": "L-goldbach-square-split"}, "10.0.0.1", self.now
            )
            self.assertEqual(st, 201, claim_res)
            st, close_res = dynamic_tasks.set_task_closed(
                self.app, "L-goldbach-square-split", {"reason": "superseded_by_stronger"}, self.headers, self.now, closed=True
            )
            self.assertEqual(st, 200)
            self.assertTrue(close_res["claims_closed"])
            self.assertEqual(close_res["released_leases"], 1)

            st, blocked = self.app.DESK.claim(
                {"handle": "worker-b", "gap": "L-goldbach-square-split"}, "10.0.0.2", self.now
            )
            self.assertEqual(st, 409)
            self.assertEqual(blocked["error"], "claims_closed")

            # Reopen restores claimability.
            st, reopen_res = dynamic_tasks.set_task_closed(
                self.app, "L-goldbach-square-split", {}, self.headers, self.now, closed=False
            )
            self.assertEqual(st, 200)
            self.assertFalse(reopen_res["claims_closed"])
            st, claim2 = self.app.DESK.claim(
                {"handle": "worker-b", "gap": "L-goldbach-square-split"}, "10.0.0.2", self.now
            )
            self.assertEqual(st, 201, claim2)

            # Export returns both the dynamic route and task.
            st, exported = dynamic_tasks.export_tasks(self.app, "goldbach", self.headers, self.now)
            self.assertEqual(st, 200)
            self.assertEqual(len(exported["routes"]), 1)
            self.assertEqual(len(exported["tasks"]), 1)

    def test_cli_build_task_add_payload_flags(self):
        ns = argparse.Namespace(
            file=None,
            problem="goldbach",
            route="minor-truncation",
            parent="L-goldbach-base-seed",
            id="L-goldbach-cli-demo",
            statement="∀ n : ℕ, n = n",
            zh="自反性",
            en="Reflexivity",
            brief_zh="简述",
            brief_en="Brief",
            source="https://arxiv.org/abs/2607.27282v2",
            program="foundation",
            role="lemma",
            depends_on=["L-goldbach-base-seed"],
            imports=[],
            reductions=True,
            challenge_only=False,
        )
        payload = cli.build_task_add_payload(ns)
        self.assertEqual(payload["problem"], "goldbach")
        self.assertEqual(payload["parent_id"], "L-goldbach-base-seed")
        self.assertEqual(payload["task"]["id"], "L-goldbach-cli-demo")
        self.assertEqual(payload["task"]["track"], "minor-truncation")

    def test_http_handler_routes_end_to_end(self):
        import io
        from email.message import Message
        from deploy.web.handler_get import GetRoutesMixin
        from deploy.web.handler_post import PostRoutesMixin
        from deploy.web.metrics import Metrics

        self.app.METRICS = Metrics()
        self.app.TASK_ROUTE = {"L-goldbach-base-seed": "minor-truncation"}
        self.app.ASSETS = {}

        class FakeHandler(GetRoutesMixin, PostRoutesMixin):
            APP = self.app

            def __init__(self, method, path, body_bytes=b"", extra_headers=None):
                self.command = method
                self.path = path
                self.rfile = io.BytesIO(body_bytes)
                self.connection = MagicMock()
                hdrs = Message()
                if body_bytes:
                    hdrs["Content-Length"] = str(len(body_bytes))
                    hdrs["Content-Type"] = "application/json"
                for k, v in (extra_headers or {}).items():
                    hdrs[k] = v
                self.headers = hdrs
                self.resp_status = None
                self.resp_body = None

            def scope(self, p):
                if p.startswith("/problems/twin-primes/"):
                    return self.APP.TWIN, p.removeprefix("/problems/twin-primes"), "twin-primes"
                return self.APP.DESK, p, "goldbach"

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body, *args, **kwargs):
                self.resp_status = status
                self.resp_body = json.loads(body.decode("utf-8")) if body else None

        def call(method, path, payload=None, extra_headers=None):
            raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
            h = FakeHandler(method, path, raw, extra_headers or self.headers)
            getattr(h, f"do_{method}")()
            return h.resp_status, h.resp_body

        with patch.dict(os.environ, {"GOLDBACH_DYNAMIC_SKIP_LEAN_CHECK": "1"}):
            # 1. POST /api/routes/manage
            st, body = call("POST", "/api/routes/manage", {
                "id": "http-route",
                "title": {"zh": "HTTP 路线", "en": "HTTP route"},
                "description": {"zh": "测试路线", "en": "Test route"},
                "feeds": ["minor-truncation"],
            })
            self.assertEqual(st, 201, body)

            # 2. POST /api/tasks/manage?dry_run=1
            task_req = self._sample_single_payload(task_id="L-goldbach-http-e2e")
            task_req["route"] = "http-route"
            st, body = call("POST", "/api/tasks/manage?dry_run=1", task_req)
            self.assertEqual(st, 200, body)
            self.assertTrue(body["dry_run"])

            # 3. POST /api/tasks/manage (live create)
            st, body = call("POST", "/api/tasks/manage", task_req)
            self.assertEqual(st, 201, body)
            module = body["tasks"][0]["module"]
            self.assertEqual(module, "Conjectures.Goldbach.HttpE2e")

            # 4. GET /api/desk/task?module=... (Jenkins dynamic fallback endpoint)
            st, body = call("GET", f"/api/desk/task?module={module}", extra_headers={})
            self.assertEqual(st, 200, body)
            self.assertEqual(body["gap"]["id"], "L-goldbach-http-e2e")
            self.assertTrue(body["gap"]["dynamic"])

            # 5. PATCH /api/tasks/manage/<id>
            st, body = call("PATCH", "/api/tasks/manage/L-goldbach-http-e2e", {
                "brief": {"zh": "热更新成功", "en": "Hot updated"},
            })
            self.assertEqual(st, 200, body)
            self.assertEqual(body["task"]["brief"]["en"], "Hot updated")

            # 6. POST /api/tasks/manage/<id>/close & reopen
            st, body = call("POST", "/api/tasks/manage/L-goldbach-http-e2e/close", {"reason": "maintenance"})
            self.assertEqual(st, 200, body)
            self.assertTrue(body["claims_closed"])

            st, body = call("POST", "/api/tasks/manage/L-goldbach-http-e2e/reopen", {})
            self.assertEqual(st, 200, body)
            self.assertFalse(body["claims_closed"])

            # 7. GET /api/tasks/manage/export
            st, body = call("GET", "/api/tasks/manage/export?problem=goldbach")
            self.assertEqual(st, 200, body)
            self.assertEqual(len(body["tasks"]), 1)
            self.assertEqual(len(body["routes"]), 1)


if __name__ == "__main__":
    unittest.main()
