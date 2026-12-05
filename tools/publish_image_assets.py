"""Publish the public image bundle, then record exactly what the CDN serves."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from web import image_cdn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upload", action="store_true", help="Upload to goldbach-web, verify and update the release receipt")
    args = parser.parse_args()
    files = list(image_cdn.asset_files())
    if not image_cdn.PUBLIC_FILES.keys() <= {name for name, _, _ in files}:
        raise SystemExit("The release is missing a public asset.")
    hashes = {name: hashlib.sha256(body).hexdigest() for name, _, body in files}
    bundle = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    if args.upload:
        import alibabacloud_oss_v2 as oss
        cfg = oss.config.load_default()
        cfg.region = "cn-beijing"
        cfg.credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()
        client = oss.Client(cfg)
        for name, mime, body in files:
            try:
                client.put_object(oss.PutObjectRequest(
                    bucket="goldbach-web", key=f"assets/site/{bundle}/{name}", body=body, content_type=mime,
                    cache_control="public, max-age=31536000, immutable", forbid_overwrite=True))
            except Exception as error:
                cause = error.unwrap() if isinstance(error, oss.exceptions.OperationError) else error
                if isinstance(cause, oss.exceptions.ServiceError):
                    if cause.status_code == 409 and cause.code == "FileAlreadyExists":
                        continue
                    detail = f"HTTP {cause.status_code}"
                else:
                    detail = type(cause).__name__
                # SDK exception strings can contain signed request details.
                raise SystemExit(f"OSS upload failed for {name} ({detail}).") from None
    for name, mime, body in files:
        url = f"{image_cdn.ORIGIN}/assets/site/{bundle}/{name}"
        with urlopen(Request(url, headers={"Accept-Encoding": "identity"}), timeout=15) as reply:
            if (reply.status != 200 or reply.geturl() != url or reply.headers.get_content_type() != mime
                    or reply.read(len(body) + 1) != body):
                raise SystemExit(f"CDN content or media type mismatch for {name}.")

    receipt = image_cdn.RECEIPT
    previous = json.loads(receipt.read_text()) if receipt.exists() else {}
    data = {"bundle": bundle, "files": hashes, "logos": previous.get("logos", [])}
    if args.upload and data != previous:
        with tempfile.NamedTemporaryFile("w", dir=receipt.parent, delete=False) as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        try:
            os.chmod(handle.name, 0o644)
            os.replace(handle.name, receipt)
        finally:
            Path(handle.name).unlink(missing_ok=True)
    elif not args.upload and data != previous:
        raise SystemExit("The CDN is ready but the release receipt is out of date. Run with --upload.")
    print(f"Verified {len(files)} files at {image_cdn.ORIGIN}/assets/site/{bundle}/")


if __name__ == "__main__":
    main()
