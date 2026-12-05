from contextlib import redirect_stdout
from email.message import Message
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from deploy.web import image_cdn, oss_cdn, static_release, storage
from tools import build_assets, publish_frontend


class FrontendPublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, GOLDBACH_STATIC_MANIFEST_DIR=str(self.root / "markers"),
                                    GOLDBACH_STATIC_CDN="1", GOLDBACH_IMAGE_CDN="1", GOLDBACH_PUBLISH_ASSETS="1"))
        static_release.published_urls.cache_clear()
        self.addCleanup(static_release.published_urls.cache_clear)
        self.put = self.enterContext(patch.object(oss_cdn, "put"))
        self.verify = self.enterContext(patch.object(oss_cdn, "verify"))

    def test_build_publishes_only_public_assets_and_writes_both_previews(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(build_assets.main(["--check"]), 0)
        self.put.assert_not_called()
        output = self.root / "html"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(build_assets.main(["--upload", "--preview-dir", str(output)]), 0)
        files = static_release.files()
        public_routes = {path[1:] for path, mime in storage.ASSETS.items() if mime not in ("text/html", "text/plain")}
        self.assertEqual(set(files), public_routes)
        release = static_release.manifest(files)["bundle"]
        for name, (mime, body) in files.items():
            self.put.assert_any_call(f"assets/site/{release}/{name}", body, mime, immutable=True)
            self.verify.assert_any_call(f"assets/site/{release}/{name}", body, mime)
        self.assertEqual(self.put.call_count, len(files))
        html = (output / "index.html").read_text()
        self.assertEqual(html, (output / f"index-{release}.html").read_text())
        self.assertIn(f'{image_cdn.ORIGIN}/assets/site/{release}/site.js" data-site-script="http://', html)
        self.assertIn(f'{release}/share-card.css', html)
        self.assertIn('id="agent-brand-sprite"', html)
        self.assertNotIn("<!-- sponsor wall -->", html)
        static_release.publish()
        self.assertEqual(self.put.call_count, len(files))

    def test_dry_run_reports_candidate_without_writes(self):
        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(build_assets.main(["--upload", "--dry-run"]), 0)
        result = json.loads(printed.getvalue())
        self.assertIn(f"assets/site/{result['bundle']}/site.js", result["objects"])
        self.assertFalse((self.root / "markers").exists())
        self.put.assert_not_called()
        self.verify.assert_not_called()

    def test_existing_marker_repairs_an_asset_missing_from_the_edge(self):
        from urllib.error import HTTPError
        record = static_release.publish()
        self.put.reset_mock()
        key = f"assets/site/{record['bundle']}/site.js"
        def check(path, *_):
            if path == key and not self.put.called:
                raise HTTPError(path, 404, "Missing", {}, None)
        self.verify.side_effect = check
        self.assertEqual(static_release.publish(), record)
        self.assertEqual(self.put.call_count, 1)
        self.assertEqual(self.put.call_args.args[0], key)

    def test_failed_release_preserves_working_urls_and_preview(self):
        output = self.root / "html"
        with redirect_stdout(io.StringIO()):
            publish_frontend.publish_local(output)
        latest = (output / "index.html").read_bytes()
        current = static_release.files()
        current["site.js"] = "text/javascript", b"new release"
        candidate = static_release.manifest(current)
        with patch.object(static_release, "files", return_value=current):
            self.verify.side_effect = ValueError("CDN mismatch")
            with self.assertRaises(ValueError):
                publish_frontend.publish_local(output)
            self.assertFalse(static_release.recorded(candidate))
            self.assertFalse((output / f"index-{candidate['bundle']}.html").exists())
        self.assertEqual((output / "index.html").read_bytes(), latest)

    def test_nested_scripts_keep_site_origin_and_mirror_sprite(self):
        static_release.publish()
        versions = storage.build_asset_versions(image_cdn.ROOT)
        page = '<script src="../../site.js"></script><script src="../../share-card.js"></script><i data-brand-sprite="../../agent-icons.svg"></i>'
        html = storage.version_assets(versions, page, "../../", "www.movan.tech")
        for name in ("site.js", "share-card.js"):
            self.assertIn(f'src="{static_release.url(name)}" data-site-script="../../{name}"', html)
        self.assertIn('data-brand-sprite="../../agent-icons.svg?v=', html)


class CloudRequestsTests(unittest.TestCase):
    def test_separate_credentials_and_rotation(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": folder}, clear=True):
            path = Path(folder) / "oss-media.json"
            path.write_text(json.dumps({"OSS_ACCESS_KEY_ID": "fixture-id", "OSS_ACCESS_KEY_SECRET": "fixture-secret"}))
            self.assertEqual(oss_cdn.credentials("media").get_credential().access_key_id, "fixture-id")
            with self.assertRaises(ValueError):
                oss_cdn.credentials("publisher")
            path.write_text(json.dumps({"OSS_ACCESS_KEY_ID": "rotated-id", "OSS_ACCESS_KEY_SECRET": "rotated-secret",
                                        "OSS_SESSION_TOKEN": "fixture-token"}))
            active = oss_cdn.credentials("media").get_credential()
            self.assertEqual((active.access_key_id, active.security_token), ("rotated-id", "fixture-token"))
        oss_cdn._identity.cache_clear()

    def test_oss_headers_and_cdn_invalidation(self):
        from alibabacloud_cdn20180510.client import Client
        key = "uploads/sponsors/5-2.png"
        with patch.object(oss_cdn, "oss_client") as get:
            oss_cdn.put(key, b"public png", "image/png", immutable=False)
            req = get.return_value.put_object.call_args.args[0]
            self.assertEqual((req.bucket, req.key, req.cache_control), ("goldbach-web", key, oss_cdn.LOGO_CACHE))
            self.assertEqual(get.call_args.args, ("media",))
            oss_cdn.delete_logo(key)
            self.assertEqual(get.return_value.delete_object.call_args.args[0].key, key)
            with self.assertRaises(ValueError):
                oss_cdn.delete_logo("assets/site/unrelated")
        with patch.object(oss_cdn, "credentials"), patch.object(Client, "refresh_object_caches") as refresh:
            refresh.return_value.body.refresh_task_id = "task"
            oss_cdn.refresh_logo(key)
            request = refresh.call_args.args[0]
            self.assertEqual((request.object_path, request.object_type), (image_cdn.ORIGIN + "/" + key, "File"))
            refresh.return_value.body.refresh_task_id = None
            with self.assertRaises(RuntimeError):
                oss_cdn.refresh_logo(key)

    def test_verification_rejects_wrong_bytes_content_type_and_redirects(self):
        key = "uploads/sponsors/5-2.png"
        url = image_cdn.ORIGIN + "/" + key
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        response.geturl.return_value = url
        response.headers = Message()
        response.headers["Content-Type"] = "image/png"
        response.read.return_value = b"current"
        with patch.object(oss_cdn, "urlopen", return_value=response):
            oss_cdn.verify(key, b"current", "image/png")
            for data, mime, target in ((b"wrong", "image/png", url), (b"current", "text/html", url),
                                      (b"current", "image/png", "https://example.org/")):
                response.geturl.return_value = target
                with self.assertRaises(ValueError):
                    oss_cdn.verify(key, data, mime)
