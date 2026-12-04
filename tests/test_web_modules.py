import json
import sys
import tempfile
import unittest
from pathlib import Path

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

    def test_desk_decomposition_and_asset_bundles(self):
        import desk as desk_mod
        from web.desk import leases, models, moderation, protocol, schema, scoring, verdicts
        import importlib.util

        desk_lines = (ROOT / "deploy/desk.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(desk_lines), 300, f"deploy/desk.py grew to {len(desk_lines)} lines")
        for mod in (leases, models, moderation, protocol, schema, scoring, verdicts):
            self.assertIsNotNone(mod)
        for mixin in (moderation.ModerationMixin, leases.LeasesMixin, verdicts.VerdictsMixin, scoring.ScoringMixin):
            self.assertTrue(issubclass(desk_mod.Desk, mixin))

        # Verify sync_models.py points to the extracted models catalog with intact markers.
        models_text = (ROOT / "deploy/web/desk/models.py").read_text(encoding="utf-8")
        self.assertIn("# BEGIN MODEL_CATALOG", models_text)
        self.assertIn("# END MODEL_CATALOG", models_text)
        sync_text = (ROOT / "tools/sync_models.py").read_text(encoding="utf-8")
        self.assertIn('"web" / "desk" / "models.py"', sync_text)

        # Verify assembled site.js, site.css, and standalone tools/goldbach.py match modular sources byte-for-byte.
        spec = importlib.util.spec_from_file_location("build_assets", ROOT / "tools/build_assets.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        self.assertEqual(builder.main(["--check"]), 0)
        for rel_src, pattern, _ in builder.BUNDLES:
            parts = sorted((ROOT / rel_src).glob(pattern))
            self.assertGreaterEqual(len(parts), 7)
            for part in parts:
                nlines = len(part.read_text(encoding="utf-8").splitlines())
                self.assertLessEqual(nlines, 550, f"Modular source {part.name} grew to {nlines} lines")
