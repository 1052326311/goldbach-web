import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web.graph import build_fact_graph_db, query_graph_summary, query_subgraph
from web.registry import build_registry_payload, summarize_lean_toolkits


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
