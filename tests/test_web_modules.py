import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web.board import BoardCache, accepts_gzip, verdict_summary
from web.graph import build_fact_graph_db, query_graph_summary, query_subgraph
from web.handler_auth import AuthAndSponsorMixin
from web.handler_get import GetRoutesMixin
from web.handler_post import PostRoutesMixin
from web.pages import problem_formula
from web.registry import build_registry_payload, summarize_lean_toolkits
from web.share import RANKINGS_PAGE_SIZE, SHARE_SITES


class WebModulesTests(unittest.TestCase):
    def test_fact_graph_build_summary_and_subgraph_with_live_overlay(self):
        gaps_doc = {
            "gaps": [
                {
                    "id": "L-goldbach-root",
                    "role": "endpoint",
                    "track": "circle",
                    "depends_on": ["L-goldbach-mid"],
                    "plain_statement": {"zh": "强哥德巴赫总目标", "en": "Strong Goldbach endpoint"},
                },
                {
                    "id": "L-goldbach-mid",
                    "role": "target",
                    "track": "circle",
                    "depends_on": ["L-goldbach-leaf"],
                    "cuts": [{"status": "live", "children": ["L-goldbach-cut-1"]}],
                    "plain_statement": {"zh": "中间引理", "en": "Intermediate lemma"},
                },
                {
                    "id": "L-goldbach-leaf",
                    "role": "target",
                    "proved": True,
                    "plain_statement": {"zh": "基础引理", "en": "Base lemma"},
                },
                {
                    "id": "L-goldbach-cut-1",
                    "role": "target",
                    "plain_statement": {"zh": "子拆解引理", "en": "Cut child"},
                },
                {
                    "id": "L-goldbach-isolated",
                    "role": "target",
                    "plain_statement": {"zh": "孤立题", "en": "Isolated task"},
                },
            ]
        }
        problems_doc = {
            "erdos": {
                "gaps": [
                    {"id": "L-erdos-p1", "depends_on": [], "plain_statement": {"zh": "E1", "en": "E1"}},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "fact-graph.sqlite"
            meta = build_fact_graph_db(
                db,
                gaps_doc,
                problems_doc,
                verified_imports={"Conjectures.Goldbach.A": "0" * 64, "ResearchSupport.Defs": "1" * 64},
            )
            self.assertEqual(meta["node_count"], "6")
            self.assertEqual(meta["edge_count"], "3")
            self.assertEqual(meta["connected_nodes"], "4")
            self.assertEqual(meta["isolated_nodes"], "2")

            summary = query_graph_summary(db, desk="goldbach", limit=10)
            self.assertEqual(summary["stats"]["node_count"], 5)
            self.assertEqual(summary["stats"]["connected_nodes"], 4)
            self.assertEqual(summary["stats"]["isolated_nodes"], 1)

            overlay = lambda tid, desk: {"active_claims": 3} if tid == "L-goldbach-mid" else {"active_claims": 0}
            sub = query_subgraph(db, "L-goldbach-mid", depth=1, limit=50, live_overlay=overlay)
            self.assertIsNotNone(sub)
            ids = {n["id"] for n in sub["nodes"]}
            self.assertEqual(ids, {"L-goldbach-root", "L-goldbach-mid", "L-goldbach-leaf", "L-goldbach-cut-1"})
            mid = next(n for n in sub["nodes"] if n["id"] == "L-goldbach-mid")
            self.assertEqual(mid["active_claims"], 3)
            self.assertEqual(mid["hop"], 0)
            kinds = {(e["src"], e["dst"], e["kind"]) for e in sub["edges"]}
            self.assertIn(("L-goldbach-leaf", "L-goldbach-mid", "depends_on"), kinds)
            self.assertIn(("L-goldbach-cut-1", "L-goldbach-mid", "cut"), kinds)
            self.assertIsNone(query_subgraph(db, "L-nonexistent"))

    def test_toolkit_and_skill_registry_with_manifest_override(self):
        verified = {
            "Conjectures.Goldbach.A": "0" * 64,
            "Conjectures.Goldbach.B": "1" * 64,
            "Conjectures.Erdos.P1": "2" * 64,
            "ResearchSupport.Defs": "3" * 64,
        }
        ns = summarize_lean_toolkits(verified)
        self.assertEqual(ns["total_modules"], 4)
        self.assertEqual(ns["namespaces"][0], {"namespace": "Conjectures.Goldbach", "modules": 2})

        with tempfile.TemporaryDirectory() as folder:
            snap = Path(folder)
            payload = build_registry_payload(
                origin="https://staging.goldbach.tech/",
                cli_path=ROOT / "tools/goldbach.py",
                snapshot_dir=snap,
                verified_imports=verified,
            )
            self.assertEqual(payload["schema"], "goldbach-tools-registry/v1")
            self.assertTrue(payload["cli"]["sha256"])
            self.assertEqual(payload["cli"]["download_url"], "https://staging.goldbach.tech/downloads/goldbach-cli/goldbach.py")
            self.assertGreaterEqual(len(payload["skills"]), 4)
            self.assertEqual(payload["lean_toolkits"]["total_modules"], 4)

            (snap / "tools-manifest.json").write_text(json.dumps({
                "skills": [{"id": "custom-skill", "name": "Custom"}],
                "toolkits": [{"id": "grh-toolkit", "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit"}],
            }), encoding="utf-8")
            overridden = build_registry_payload(
                origin="https://staging.goldbach.tech",
                cli_path=ROOT / "tools/goldbach.py",
                snapshot_dir=snap,
                verified_imports=verified,
            )
            self.assertEqual(overridden["skills"], [{"id": "custom-skill", "name": "Custom"}])
            self.assertEqual(len(overridden["lean_toolkits"]["external"]), 1)

    def test_board_cache_isolation_and_server_line_budget(self):
        cache_a = BoardCache()
        cache_b = BoardCache()
        sentinel = object()
        cache_a.snapshots[sentinel] = (999999.0, {"gaps": []}, {})
        cache_a.claim_counts[sentinel] = (999999.0, {"L-1": (1, 0)})
        cache_a.rankings_snapshots[sentinel] = (999999.0, ({}, {}))
        cache_a.verdict_cache[sentinel] = (("k",), ([], {}, 0))

        self.assertNotIn(sentinel, cache_b.snapshots)
        lock1 = cache_a.desk_lock(sentinel)
        self.assertIs(lock1, cache_a.desk_lock(sentinel))

        cache_a.invalidate_claim_counts(sentinel)
        self.assertNotIn(sentinel, cache_a.claim_counts)
        self.assertIn(sentinel, cache_a.snapshots)

        cache_a.invalidate(sentinel, verdicts=True)
        self.assertNotIn(sentinel, cache_a.snapshots)
        self.assertNotIn(sentinel, cache_a.rankings_snapshots)
        self.assertNotIn(sentinel, cache_a.verdict_cache)
        self.assertEqual(cache_a.gen[sentinel], 1)
        self.assertEqual(cache_a.verdict_gen[sentinel], 1)

        self.assertTrue(accepts_gzip("br, gzip;q=0.8"))
        self.assertFalse(accepts_gzip("gzip;q=0"))
        self.assertIn("has_manifest", verdict_summary(manifest=True))
        self.assertIn("<math>", problem_formula({"formula": "c < K_ε rad(abc)^(1+ε)"}))
        self.assertEqual(RANKINGS_PAGE_SIZE, 12)
        self.assertGreaterEqual(len(SHARE_SITES), 2)
        self.assertTrue(hasattr(AuthAndSponsorMixin, "zhihu_request"))
        self.assertTrue(hasattr(GetRoutesMixin, "do_GET"))
        self.assertTrue(hasattr(PostRoutesMixin, "do_POST"))

        server_lines = (ROOT / "deploy/server.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(server_lines), 500, f"deploy/server.py grew to {len(server_lines)} lines")

    def test_post_routes_supersede_routes_by_gap_and_invalidates_cache_on_release(self):
        import io
        from types import SimpleNamespace

        class _DummyDesk:
            def __init__(self, name):
                self.name = name
                self.dispatch = None

        cache = BoardCache()
        goldbach_desk = _DummyDesk("goldbach")
        erdos_desk = _DummyDesk("erdos")
        invalidated = []
        dispatched = []

        def dispatch_fn(target_desk, released):
            def _dispatch(path, body, headers, client_ip, raw):
                dispatched.append((target_desk.name, path, body.get("gap")))
                return 200, {"stored": True, "released": released, "protected": False}
            return _dispatch

        app = SimpleNamespace(
            DESK=goldbach_desk,
            BOARD_CACHE=cache,
            gap_desk=lambda gap: erdos_desk if gap == "L-erdos-p1" else None,
            invalidate_desk_cache=lambda d, verdicts=False: (invalidated.append((d.name, verdicts)), cache.invalidate(d, verdicts=verdicts)),
        )

        class DummyHandler(PostRoutesMixin):
            APP = app
            connection = SimpleNamespace(settimeout=lambda _t: None)

            def __init__(self, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw)), "X-Goldbach-Signature": "sha256=test"}
                self.response = None

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body):
                self.response = (status, json.loads(body.decode("utf-8")))
                return self.response

        # 1) When released == 0, multi-desk routing selects erdos_desk without invalidating caches.
        erdos_desk.dispatch = dispatch_fn(erdos_desk, released=0)
        cache.claim_counts[erdos_desk] = (999999.0, {"L-erdos-p1": (1, 1)})
        h0 = DummyHandler({"pr": 0, "gap": "L-erdos-p1"})
        h0.desk_post(goldbach_desk, "/api/desk/supersede", "goldbach")
        self.assertEqual(h0.response, (200, {"stored": True, "released": 0, "protected": False}))
        self.assertEqual(dispatched[-1], ("erdos", "/api/desk/supersede", "L-erdos-p1"))
        self.assertEqual(invalidated, [])
        self.assertIn(erdos_desk, cache.claim_counts)

        # 2) When released > 0, both desk snapshot cache and claim_counts cache are invalidated for erdos_desk.
        erdos_desk.dispatch = dispatch_fn(erdos_desk, released=1)
        h1 = DummyHandler({"pr": 0, "gap": "L-erdos-p1"})
        h1.desk_post(goldbach_desk, "/api/desk/supersede", "goldbach")
        self.assertEqual(h1.response, (200, {"stored": True, "released": 1, "protected": False}))
        self.assertEqual(invalidated, [("erdos", False)])
        self.assertNotIn(erdos_desk, cache.claim_counts)

    def test_desk_decomposition_and_asset_bundles(self):
        import desk as desk_mod
        from web.desk import (
            auth_recover,
            claim,
            display,
            models,
            moderation,
            protocol,
            rewards,
            schema,
            scoring,
            submissions,
            verdicts,
        )
        import importlib.util

        desk_lines = (ROOT / "deploy/desk.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(desk_lines), 300, f"deploy/desk.py grew to {len(desk_lines)} lines")
        self.assertFalse((ROOT / "deploy/web/desk/leases.py").exists(), "legacy leases.py should stay split")
        for mod in (auth_recover, claim, display, models, moderation, protocol, rewards, schema, scoring, submissions, verdicts):
            self.assertIsNotNone(mod)
        for mixin in (
            moderation.ModerationMixin,
            rewards.RewardsMixin,
            display.DisplayMixin,
            auth_recover.AuthRecoverMixin,
            claim.ClaimMixin,
            submissions.SubmissionsMixin,
            verdicts.VerdictsMixin,
            scoring.ScoringMixin,
        ):
            self.assertTrue(issubclass(desk_mod.Desk, mixin))
        for fname, limit in (
            ("auth_recover.py", 350),
            ("claim.py", 400),
            ("display.py", 200),
            ("rewards.py", 250),
            ("submissions.py", 500),
            ("moderation.py", 300),
            ("protocol.py", 200),
            ("schema.py", 380),
            ("scoring.py", 400),
            ("verdicts.py", 630),
        ):
            nlines = len((ROOT / "deploy/web/desk" / fname).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(nlines, limit, f"deploy/web/desk/{fname} grew to {nlines} lines")

        # Verify sync_models.py points to the extracted models catalog with intact markers.
        models_text = (ROOT / "deploy/web/desk/models.py").read_text(encoding="utf-8")
        self.assertIn("# BEGIN MODEL_CATALOG", models_text)
        self.assertIn("# END MODEL_CATALOG", models_text)
        sync_text = (ROOT / "tools/sync_models.py").read_text(encoding="utf-8")
        self.assertIn('"web" / "desk" / "models.py"', sync_text)

        # Verify assembled site.js, site.css, and standalone tools/goldbach.py match modular sources.
        spec = importlib.util.spec_from_file_location("build_assets", ROOT / "tools/build_assets.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        self.assertEqual(builder.main(["--check"]), 0)
        for rel_src, module_names, _, _ in builder.BUNDLES:
            self.assertGreaterEqual(len(module_names), 9)
            for mod_name in module_names:
                part = ROOT / rel_src / mod_name
                self.assertTrue(part.is_file(), f"Missing modular source {part}")
                nlines = len(part.read_text(encoding="utf-8").splitlines())
                self.assertLessEqual(nlines, 550, f"Modular source {part.name} grew to {nlines} lines")

    def test_cli_package_direct_imports_and_unit_behavior(self):
        import sys as _sys
        if str(ROOT) not in _sys.path:
            _sys.path.insert(0, str(ROOT))
        from tools.cli import (
            catalogue,
            config,
            entrypoint,
            http_auth,
            lean_guard,
            models,
            recovery,
            review,
            submissions,
        )

        for mod in (config, http_auth, models, lean_guard, catalogue, review, submissions, recovery, entrypoint):
            self.assertIsNotNone(mod)

        errors, warnings, suggestion = models.lint_model_id("claude-opus-4-6")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(suggestion, "claude-opus-4-6")

        bad_errors, _, _ = models.lint_model_id("openrouter/anthropic/claude-opus-4-6")
        self.assertTrue(bad_errors)

        catalog = models.local_model_catalog(limit=5)
        self.assertGreaterEqual(len(catalog.get("providers", [])), 1)

        self.assertEqual(review.parse_review_target("L-goldbach-1"), ("gap", "L-goldbach-1"))
        self.assertEqual(review.parse_review_target("#42"), ("pr", 42))
        self.assertEqual(review.normalize_review_body("  clean   proof  "), "clean proof")
        with self.assertRaises(ValueError):
            review.normalize_review_body("bad\r\nline")

        digest = http_auth.manifest_digest([{"id": "L-goldbach-1", "statement": "True"}])
        self.assertEqual(len(digest), 64)

        with tempfile.TemporaryDirectory() as folder:
            gap = {"statement": "True", "theorem": "foo", "module": "Conjectures.Goldbach.Foo"}
            with self.assertRaises(SystemExit):
                lean_guard.local_check_proof(b"theorem foo : True := by sorry\n", gap, Path(folder))

        # Verify standalone bundled tools/goldbach.py works offline in an empty directory under python -I.
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            standalone = Path(folder) / "goldbach.py"
            shutil.copy2(ROOT / "tools/goldbach.py", standalone)
            res = subprocess.run(
                [_sys.executable, "-I", str(standalone), "models", "--offline", "--json", "--provider", "MiniMax"],
                cwd=folder,
                capture_output=True,
                text=True,
                check=True,
            )
            offline_payload = json.loads(res.stdout)
            self.assertIn("minimax-m4", {m["id"] for m in offline_payload["models"]})
            self.assertEqual([p["name"] for p in offline_payload["providers"]], ["MiniMax"])
            # Verify tail page (>100 models) and org alias lookup (--provider zai) match repo catalog.
            tail_res = subprocess.run(
                [_sys.executable, "-I", str(standalone), "models", "--offline", "--offset", "100", "--json"],
                cwd=folder,
                capture_output=True,
                text=True,
                check=True,
            )
            tail_payload = json.loads(tail_res.stdout)
            self.assertGreater(tail_payload["models_total"], 100)
            self.assertGreater(len(tail_payload["models"]), 0)
            alias_res = subprocess.run(
                [_sys.executable, "-I", str(standalone), "models", "--offline", "--provider", "zai", "--json"],
                cwd=folder,
                capture_output=True,
                text=True,
                check=True,
            )
            alias_payload = json.loads(alias_res.stdout)
            self.assertGreater(len(alias_payload["models"]), 0)

    def test_css_layers_single_light_root_and_tokens(self):
        import re

        css = (ROOT / "deploy/site.css").read_text(encoding="utf-8")
        no_comments = re.sub(r"/\*[\s\S]*?\*/", "", css)
        light_roots = re.findall(r"(?<![A-Za-z0-9_-]):root\s*\{", no_comments)
        self.assertEqual(len(light_roots), 1, f"Expected 1 consolidated light :root block, found {len(light_roots)}")
        for required_token in ("--paper:", "--ink:", "--gutter:", "--col-gap:", "--rhythm:", "interpolate-size:"):
            self.assertIn(required_token, no_comments)
        # Ensure all JS source files are genuine ES Modules with explicit exports.
        js_sources = sorted((ROOT / "deploy/src/js").glob("*.mjs"))
        self.assertEqual(len(js_sources), 13)
        for js_file in js_sources:
            self.assertIn("export ", js_file.read_text(encoding="utf-8"), f"{js_file.name} missing ES Module export")

    def test_sync_public_logos_mirrors_wall_and_caches(self):
        import http.server
        import threading
        import importlib.util

        spec = importlib.util.spec_from_file_location("sync_public_logos", ROOT / "ops/snapshots/sync_public_logos.py")
        sync_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync_mod)
        import sponsors as sp

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        html_body = (
            '<section class="shell sponsor-wall sponsor-wall-participant" id="supporting-orgs">'
            '<div class="sponsor-grid"><figure><img src="sponsors/logo/6-1.png" alt="">'
            '<figcaption>Lab Alpha</figcaption></figure></div></section>'
            '<section class="shell sponsor-wall sponsor-wall-sponsor" id="sponsor-orgs">'
            '<div class="sponsor-grid"><figure><a href="https://example.org">'
            '<img src="https://static.goldbach.tech/uploads/sponsors/3-0.png" alt="知乎科学"></a>'
            '<figcaption>知乎科学</figcaption></figure></div></section>'
        ).encode("utf-8")

        for prefix in ("/", "../../", "/goldbach/", "https://www.movan.tech/goldbach/"):
            alternate = html_body.decode().replace('src="sponsors/logo/', f'src="{prefix}sponsors/logo/')
            self.assertEqual([item["id"] for item in sync_mod.parse_public_wall(alternate)], [6, 3])

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == "/?lang=zh":
                    body, ctype = html_body, "text/html"
                elif self.path in ("/sponsors/logo/6-1.png", "/sponsors/logo/3-0.png"):
                    body, ctype = png_bytes, "image/png"
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            with tempfile.TemporaryDirectory() as folder:
                db_path = Path(folder) / "contributor-links.sqlite3"
                total1, dl1 = sync_mod.sync_from_origin(origin, db_path)
                self.assertEqual((total1, dl1), (2, 2))
                total2, dl2 = sync_mod.sync_from_origin(origin, db_path)
                self.assertEqual((total2, dl2), (2, 0))
                wall_html = sp.wall(db_path, "zh", "")
                self.assertIn("sponsors/logo/6-1.png", wall_html)
                self.assertIn("sponsors/logo/3-0.png", wall_html)
                self.assertIn("sponsors/logo/3-0.png", sp.coinitiator_lockup(db_path, "zh", ""))
                self.assertEqual(sp.public_logo_record(db_path, "6", "1")[0], png_bytes)
                with patch.dict(os.environ, WEB_ENV="staging", GOLDBACH_IMAGE_CDN="1"), \
                        patch.object(sp.image_cdn, "publication", return_value=("", {}, frozenset())):
                    cdn_logo = "https://static.goldbach.tech/uploads/sponsors/3-0.png"
                    self.assertIn(cdn_logo, sp.wall(db_path, "zh", ""))
                    self.assertIn(cdn_logo, sp.coinitiator_lockup(db_path, "zh", ""))
                    self.assertIn('src="sponsors/logo/6-1.png"', sp.wall(db_path, "zh", ""))
                    # Independent staging submissions can have the same ID and revision.
                    with sqlite3.connect(db_path) as db:
                        db.execute("UPDATE sponsor_logos SET owner='local-user' WHERE id=3")
                    self.assertIn('src="sponsors/logo/3-0.png"', sp.wall(db_path, "zh", ""))
                    self.assertNotIn(cdn_logo, sp.coinitiator_lockup(db_path, "zh", ""))
        finally:
            server.shutdown()
            server.server_close()
