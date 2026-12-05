"""Build, publish and identify one immutable release of public frontend assets."""
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError

from . import image_cdn, oss_cdn

EXTRA_FILES = {
    "discussion.js": "text/javascript", "presence.js": "text/javascript", "share-card.js": "text/javascript",
    "site.js": "text/javascript", "sponsor-upload.js": "text/javascript", "theme.js": "text/javascript",
    "share-card.css": "text/css", "sponsor-settings.css": "text/css",
}


def files():
    from .community import QR_CODES, qr_asset

    result = {}
    for name, mime in (image_cdn.PUBLIC_FILES | EXTRA_FILES).items():
        path = image_cdn.ROOT / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing regular public release asset {name}")
        result[name] = mime, path.read_bytes()
    for path in QR_CODES:
        result[path[1:]] = "image/svg+xml", qr_asset(path)
    return result


def manifest(contents):
    hashes = {name: hashlib.sha256(data).hexdigest() for name, (_, data) in contents.items()}
    bundle = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"bundle": bundle, "files": hashes, "origin": image_cdn.ORIGIN}


def marker(record):
    state = os.environ.get("STATE_DIRECTORY")
    default = Path(state) / "asset-publications" if state else image_cdn.ROOT.parent / ".local" / "asset-publications"
    return Path(os.environ.get("GOLDBACH_STATIC_MANIFEST_DIR", default)) / (record["bundle"] + ".json")


def recorded(record):
    try:
        return json.loads(marker(record).read_bytes()) == record
    except (ValueError, OSError):
        return False


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(dir=path.parent)
    temp = Path(filename)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        temp.chmod(0o644)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def publish():
    oss_cdn.check_target()
    contents = files()
    record = manifest(contents)
    previous = recorded(record)
    for name, (mime, data) in contents.items():
        key = f"assets/site/{record['bundle']}/{name}"
        if previous:
            try:
                oss_cdn.verify(key, data, mime)
                continue
            except HTTPError as exc:
                if exc.code not in (403, 404, 410):
                    raise
        oss_cdn.put(key, data, mime, immutable=True)
        oss_cdn.verify(key, data, mime)
    if not previous:
        atomic(marker(record), json.dumps(record, sort_keys=True).encode())
    published_urls.cache_clear()
    return record


@cache
def published_urls():
    try:
        record = manifest(files())
    except (OSError, ValueError):
        return {}
    if recorded(record):
        return {name: f"{image_cdn.ORIGIN}/assets/site/{record['bundle']}/{name}" for name in record["files"]}
    return {}


def url(name):
    if os.getenv("GOLDBACH_STATIC_CDN", os.getenv("GOLDBACH_PUBLISH_ASSETS", "0")) == "1":
        return published_urls().get(name)
    return None
