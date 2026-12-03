import base64
import gzip
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RuntimeVerifiedImports(unittest.TestCase):
    def test_verified_imports_gzip_etag_and_304(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            data_root = base / "data"
            snap = data_root / "snapshots" / ("a" * 40)
            snap.mkdir(parents=True)
            (data_root / "current").symlink_to(snap)
            (snap / "revision").write_text("a" * 40, encoding="ascii")
            (snap / "openings.json").write_text("{}", encoding="ascii")
            (snap / "gaps.json").write_text(json.dumps({"gaps": []}), encoding="utf-8")
            (snap / "problems.json").write_text("{}", encoding="utf-8")
            payload = json.dumps({"modules": {f"M{i}": "0" * 64 for i in range(64)}}).encode("utf-8")
            (snap / "verified-imports.json").write_bytes(payload)

            state = base / "state"
            release = base / "release"
            creds = base / "creds"
            for d in (state, release, creds):
                d.mkdir()
            (creds / "webhook").write_bytes(b"test-webhook-secret")
            (creds / "staging-basic").write_bytes(b"staging:secret")

            env = dict(
                os.environ,
                DATA_ROOT=str(data_root),
                RELEASE_ROOT=str(release),
                STATE_DIRECTORY=str(state),
                CREDENTIALS_DIRECTORY=str(creds),
                WEB_ENV="staging",
                PUBLIC_ORIGIN="https://staging.goldbach.tech",
                SITE_SHA="b" * 40,
            )
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "ops/runtime.py")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                if not line:
                    raise AssertionError(f"runtime failed to start: {proc.stderr.read()}")
                port = int(line)
                auth = "Basic " + base64.b64encode(b"staging:secret").decode("ascii")

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth, "Accept-Encoding": "gzip"})
                    resp = conn.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
                    self.assertEqual(resp.getheader("Cache-Control"), "public, max-age=60")
                    self.assertEqual(resp.getheader("Vary"), "Accept-Encoding")
                    etag = resp.getheader("ETag")
                    self.assertEqual(etag, '"' + hashlib.sha256(body).hexdigest() + '"')
                    self.assertEqual(gzip.decompress(body), payload)

                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth, "Accept-Encoding": "gzip", "If-None-Match": etag})
                    resp304 = conn.getresponse()
                    self.assertEqual(resp304.status, 304)
                    self.assertEqual(resp304.read(), b"")
                    self.assertEqual(resp304.getheader("ETag"), etag)

                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth})
                    resp_plain = conn.getresponse()
                    plain = resp_plain.read()
                    self.assertEqual(resp_plain.status, 200)
                    self.assertIsNone(resp_plain.getheader("Content-Encoding"))
                    self.assertEqual(resp_plain.getheader("Cache-Control"), "public, max-age=60")
                    self.assertEqual(plain, payload)

                    conn.request("GET", "/theme.js", headers={"Authorization": auth, "Accept-Encoding": "gzip"})
                    resp_theme = conn.getresponse()
                    theme_body = resp_theme.read()
                    self.assertEqual(resp_theme.status, 200)
                    self.assertEqual(resp_theme.getheader("Content-Encoding"), "gzip")
                    self.assertIn(b"goldbach-theme", gzip.decompress(theme_body))

                    conn.request("GET", "/api/track", headers={"Authorization": auth})
                    resp_track = conn.getresponse()
                    self.assertEqual(resp_track.status, 200)
                    self.assertEqual(resp_track.getheader("Cache-Control"), "no-store")
                    self.assertEqual(json.loads(resp_track.read()), {"clicks": {"zhihu-question": 0}})

                    conn.request(
                        "POST",
                        "/api/track",
                        body=json.dumps({"key": "zhihu-question"}).encode(),
                        headers={"Authorization": auth, "Content-Type": "application/json"},
                    )
                    resp_post = conn.getresponse()
                    self.assertEqual(resp_post.status, 200)
                    self.assertEqual(json.loads(resp_post.read()), {"ok": True})

                    conn.request("GET", "/api/track", headers={"Authorization": auth})
                    resp_track2 = conn.getresponse()
                    self.assertEqual(json.loads(resp_track2.read()), {"clicks": {"zhihu-question": 1}})

                    conn.request(
                        "POST",
                        "/api/track",
                        body=json.dumps({"key": "unknown"}).encode(),
                        headers={"Authorization": auth, "Content-Type": "application/json"},
                    )
                    resp_bad = conn.getresponse()
                    resp_bad.read()
                    self.assertEqual(resp_bad.status, 400)

                    # Verify 3-tuple /health, /release-status, and /api/metrics.
                    conn.request("GET", "/health", headers={"Authorization": auth})
                    resp_health = conn.getresponse()
                    health = json.loads(resp_health.read())
                    self.assertEqual(resp_health.status, 200)
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["environment"], "staging")
                    self.assertEqual(health["site_revision"], "b" * 40)
                    self.assertEqual(health["catalogue_revision"], "a" * 40)
                    self.assertEqual(health["proof_base_revision"], hashlib.sha256(payload).hexdigest()[:16])

                    conn.request("GET", "/api/metrics", headers={"Authorization": auth})
                    resp_metrics = conn.getresponse()
                    metrics = json.loads(resp_metrics.read())
                    self.assertEqual(resp_metrics.status, 200)
                    self.assertGreaterEqual(metrics["requests"]["total"], 6)
                    self.assertGreaterEqual(metrics["errors"]["client"], 1)

                    conn.request("GET", "/release-status", headers={"Authorization": auth})
                    resp_rel = conn.getresponse()
                    rel = json.loads(resp_rel.read())
                    self.assertEqual(resp_rel.status, 200)
                    self.assertEqual(rel["proof_base_revision"], hashlib.sha256(payload).hexdigest()[:16])
                    self.assertEqual(rel["catalogue_revision"], "a" * 40)

                    # Verify structured hourly JSONL access log is emitted under STATE_DIRECTORY/logs.
                    log_file = state / "logs" / "access.jsonl"
                    self.assertTrue(log_file.is_file())
                    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                    self.assertGreaterEqual(len(records), 6)
                    paths = {r["path"] for r in records}
                    self.assertIn("/health", paths)
                    self.assertIn("/verified-imports.json", paths)
                    sample = next(r for r in records if r["path"] == "/health")
                    self.assertEqual(sample["status"], 200)
                    self.assertEqual(sample["env"], "staging")
                    self.assertEqual(sample["site_revision"], "b" * 40)
                    self.assertIsInstance(sample["latency_ms"], (int, float))
                    self.assertTrue(sample["request_id"])
                finally:
                    conn.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
