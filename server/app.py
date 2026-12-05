"""HTTP + Unix-socket server for Goldbach v3 control plane (zero external dependencies)."""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import json
import os
import re
import socketserver
import struct
import tarfile
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import dashboard, policy
from .store import PlatformStore, StoreError

MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB max HTTP payload
MAX_DECOMPRESSED_BYTES = policy.MAX_BUNDLE_BYTES + 1024 * 1024  # 9 MiB hard cap against gzip bombs


def _bounded_gzip_decompress(raw: bytes, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    """Stream-decompress gzip with a strict upper bound on output bytes."""
    out = bytearray()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                if len(out) + len(chunk) > max_bytes:
                    raise StoreError(
                        "decompressed_payload_too_large",
                        f"decompressed bundle exceeds {max_bytes} bytes",
                        status=413,
                    )
                out.extend(chunk)
    except StoreError:
        raise
    except (OSError, EOFError) as exc:
        raise StoreError("invalid_gzip", f"failed to decompress gzip body: {exc}")
    return bytes(out)


def _parse_submission_payload(content_type: str, raw_body: bytes, qs: dict[str, list[str]]) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Accept JSON ({task_id, kind, model, harness, files: [...]}) or bounded gzipped GBDL/tar."""
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("", "application/json"):
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError("invalid_json", f"invalid JSON body: {exc}")
        if not isinstance(body, dict):
            raise StoreError("invalid_json", "JSON body must be an object")
        files: dict[str, bytes] = {}
        total = 0
        if isinstance(body.get("files"), list):
            if len(body["files"]) > policy.MAX_BUNDLE_FILES:
                raise StoreError("too_many_files", f"file count exceeds {policy.MAX_BUNDLE_FILES}", status=413)
            for item in body["files"]:
                if not isinstance(item, dict) or "path" not in item:
                    raise StoreError("invalid_files", "each file entry must have 'path'")
                rel = str(item["path"]).lstrip("/")
                if "content_b64" in item:
                    raw = base64.b64decode(item["content_b64"])
                elif "content" in item:
                    raw = str(item["content"]).encode("utf-8")
                else:
                    raise StoreError("invalid_files", f"file {rel!r} missing content")
                if len(raw) > policy.MAX_FILE_BYTES:
                    raise StoreError("file_too_large", f"{rel} exceeds {policy.MAX_FILE_BYTES} bytes", status=413)
                total += len(raw)
                if total > policy.MAX_BUNDLE_BYTES:
                    raise StoreError("bundle_too_large", f"bundle exceeds {policy.MAX_BUNDLE_BYTES} bytes", status=413)
                files[rel] = raw
        elif "source" in body:
            entry = str(body.get("entry_file") or "Proof.lean")
            raw = str(body["source"]).encode("utf-8")
            if len(raw) > policy.MAX_FILE_BYTES:
                raise StoreError("file_too_large", f"{entry} exceeds {policy.MAX_FILE_BYTES} bytes", status=413)
            files[entry] = raw
        else:
            raise StoreError("missing_files", "submission requires 'files' list or 'source' string")
        return body, files

    if ct in ("application/gzip", "application/octet-stream"):
        unpacked = _bounded_gzip_decompress(raw_body)
        meta = {
            "task_id": (qs.get("task_id") or [""])[0],
            "kind": (qs.get("kind") or ["prove"])[0],
            "model": (qs.get("model") or [""])[0],
            "harness": (qs.get("harness") or [""])[0],
            "harness_version": (qs.get("harness_version") or [""])[0],
        }
        files = {}
        total = 0
        if unpacked.startswith(b"GBDL\x01"):
            off = 5
            if len(unpacked) < off + 4:
                raise StoreError("invalid_bundle", "truncated GBDL v1 header")
            lean_len = struct.unpack("<I", unpacked[off : off + 4])[0]
            off += 4
            if lean_len > policy.MAX_FILE_BYTES or off + lean_len > len(unpacked):
                raise StoreError("invalid_bundle", "invalid or oversized GBDL v1 payload", status=413)
            files["Proof.lean"] = unpacked[off : off + lean_len]
        elif unpacked.startswith(b"GBDL\x02"):
            off = 5
            if len(unpacked) < off + 4:
                raise StoreError("invalid_bundle", "truncated GBDL v2 header")
            count = struct.unpack("<I", unpacked[off : off + 4])[0]
            off += 4
            if count == 0 or count > policy.MAX_BUNDLE_FILES:
                raise StoreError("too_many_files", f"GBDL v2 file count must be 1..{policy.MAX_BUNDLE_FILES}", status=413)
            for _ in range(count):
                if off + 4 > len(unpacked):
                    raise StoreError("invalid_bundle", "truncated GBDL v2 path length")
                plen = struct.unpack("<I", unpacked[off : off + 4])[0]
                off += 4
                if plen == 0 or plen > 512 or off + plen + 36 > len(unpacked):
                    raise StoreError("invalid_bundle", "invalid GBDL v2 entry header")
                rel = unpacked[off : off + plen].decode("utf-8")
                off += plen
                expected_sha = unpacked[off : off + 32].hex()
                off += 32
                size = struct.unpack("<I", unpacked[off : off + 4])[0]
                off += 4
                if size > policy.MAX_FILE_BYTES or off + size > len(unpacked):
                    raise StoreError("file_too_large", f"{rel} invalid/oversized entry", status=413)
                total += size
                if total > policy.MAX_BUNDLE_BYTES:
                    raise StoreError("bundle_too_large", f"bundle exceeds {policy.MAX_BUNDLE_BYTES} bytes", status=413)
                data = unpacked[off : off + size]
                off += size
                if policy.sha256_bytes(data) != expected_sha:
                    raise StoreError("digest_mismatch", f"SHA-256 mismatch for {rel}")
                files[rel] = data
        else:
            try:
                with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as tf:
                    file_count = 0
                    for member in tf:
                        if member.isdir():
                            continue
                        if not member.isfile() or member.issym() or member.islnk():
                            raise StoreError("invalid_bundle", f"tar member {member.name!r} must be a regular file")
                        file_count += 1
                        if file_count > policy.MAX_BUNDLE_FILES:
                            raise StoreError("too_many_files", f"tar exceeds {policy.MAX_BUNDLE_FILES} files", status=413)
                        if member.size < 0 or member.size > policy.MAX_FILE_BYTES:
                            raise StoreError("file_too_large", f"tar member {member.name!r} exceeds {policy.MAX_FILE_BYTES} bytes", status=413)
                        total += member.size
                        if total > policy.MAX_BUNDLE_BYTES:
                            raise StoreError("bundle_too_large", f"tar exceeds {policy.MAX_BUNDLE_BYTES} bytes", status=413)
                        raw_name = member.name.replace("\\", "/")
                        parts = [pt for pt in raw_name.split("/") if pt != ""]
                        if raw_name.startswith("/") or ".." in parts:
                            raise StoreError("invalid_path", f"unsafe tar path {member.name!r}")
                        rel = raw_name
                        while rel.startswith("./"):
                            rel = rel[2:]
                        if not rel or rel.startswith("/"):
                            raise StoreError("invalid_path", f"unsafe tar path {member.name!r}")
                        f = tf.extractfile(member)
                        if f is None:
                            raise StoreError("invalid_bundle", f"cannot read tar member {member.name!r}")
                        data = f.read(policy.MAX_FILE_BYTES + 1)
                        if len(data) > policy.MAX_FILE_BYTES:
                            raise StoreError("file_too_large", f"tar member {member.name!r} exceeded declared size", status=413)
                        files[rel] = data
            except StoreError:
                raise
            except tarfile.TarError as exc:
                raise StoreError("invalid_bundle", f"unsupported binary bundle: {exc}")
        return meta, files

    raise StoreError("unsupported_media_type", f"unsupported Content-Type {ct!r}", status=415)


class GoldbachApplication:
    def __init__(self, store: PlatformStore, *, public_origin: str, cli_path: Path | None = None):
        self.store = store
        self.public_origin = public_origin.rstrip("/")
        self.cli_path = cli_path or (Path(__file__).resolve().parents[1] / "cli" / "gb.py")
        self.started_at = int(time.time())

    def render_cli_bytes(self) -> bytes:
        text = self.cli_path.read_text(encoding="utf-8")
        patched = re.sub(
            r'^DEFAULT_URL\s*=\s*["\'][^"\']*["\']',
            f'DEFAULT_URL = {self.public_origin!r}',
            text,
            count=1,
            flags=re.MULTILINE,
        )
        return patched.encode("utf-8")


def make_handler_class(app: GoldbachApplication) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self) -> str:
            addr = getattr(self, "client_address", None)
            if isinstance(addr, tuple) and addr:
                return str(addr[0])
            if isinstance(addr, str) and addr:
                return addr
            return "unix"

        def log_message(self, fmt: str, *args: Any) -> None:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{ts}] {self.address_string()} {fmt % args}", flush=True)

        def _has_unread_body(self) -> bool:
            if getattr(self, "_body_consumed", False):
                return False
            if self.headers.get("Transfer-Encoding"):
                return True
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                return False
            try:
                return int(raw_len) != 0
            except ValueError:
                return True

        def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
            close_conn = self._has_unread_body()
            if close_conn:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if close_conn:
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers)

        def _read_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._body_consumed = True
                return b""
            try:
                length = int(raw_len)
            except ValueError:
                raise StoreError("invalid_content_length", "invalid Content-Length")
            if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                raise StoreError("payload_too_large", f"body exceeds {MAX_REQUEST_BODY_BYTES} bytes", status=413)
            data = self.rfile.read(length) if length else b""
            self._body_consumed = True
            return data

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_body()
            if not raw:
                return {}
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise StoreError("invalid_json", f"invalid JSON: {exc}")
            if not isinstance(obj, dict):
                raise StoreError("invalid_json", "JSON body must be an object")
            return obj

        def _bearer_token(self) -> str:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return (self.headers.get("X-Goldbach-Token") or "").strip()

        def _require_auth(self, scope: str | None = None) -> dict[str, Any]:
            return app.store.authenticate_token(self._bearer_token(), required_scope=scope)

        def _optional_auth(self) -> dict[str, Any] | None:
            return app.store.try_authenticate_token(self._bearer_token())

        def _dispatch(self, method: str) -> None:
            self._body_consumed = False
            parsed = urlparse(self.path)
            path = unquote(parsed.path).rstrip("/") or "/"
            qs = parse_qs(parsed.query)
            q1 = lambda key, default="": (qs.get(key) or [default])[0]

            try:
                # ---------------- GET / HEAD ----------------
                if method in ("GET", "HEAD"):
                    if path == "/":
                        self._send_bytes(200, dashboard.DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    if path == "/health":
                        ov = app.store.overview()
                        self._send_json(200, {"status": "ok", "uptime_seconds": int(time.time()) - app.started_at, **ov})
                        return
                    if path == "/verified-imports.json":
                        raw = app.store.get_verified_imports_bytes()
                        etag = f'"{policy.sha256_bytes(raw)[:16]}"'
                        if self.headers.get("If-None-Match") == etag:
                            self._send_bytes(304, b"", "application/json", {"ETag": etag})
                            return
                        self._send_bytes(200, raw, "application/json; charset=utf-8", {"ETag": etag})
                        return
                    if path in ("/downloads/gb.py", "/downloads/goldbach-cli/gb.py"):
                        cli_bytes = app.render_cli_bytes()
                        self._send_bytes(
                            200,
                            cli_bytes,
                            "text/x-python; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="gb.py"'},
                        )
                        return
                    if path == "/api/v1/policy":
                        self._send_json(200, policy.export_policy_document(app.store.verified_imports_sha256()))
                        return
                    if path == "/api/v1/overview":
                        self._send_json(200, app.store.overview())
                        return
                    if path == "/api/v1/whoami":
                        actor = self._require_auth()
                        self._send_json(200, actor)
                        return
                    if path == "/api/v1/desks":
                        self._send_json(200, {"desks": app.store.list_desks()})
                        return
                    if path == "/api/v1/tasks":
                        res = app.store.list_tasks(
                            desk=q1("desk") or None,
                            status=q1("status", "open"),
                            ready_only=q1("ready_only") in ("1", "true", "yes"),
                            query=q1("q") or None,
                            limit=int(q1("limit", "50")),
                            offset=int(q1("offset", "0")),
                        )
                        self._send_json(200, res)
                        return
                    m = re.fullmatch(r"/api/v1/tasks/([^/]+)", path)
                    if m:
                        self._send_json(200, app.store.get_task(m.group(1)))
                        return
                    if path == "/api/v1/submissions":
                        subs = app.store.list_submissions(
                            handle=q1("handle") or None,
                            task_id=q1("task_id") or None,
                            limit=int(q1("limit", "30")),
                        )
                        self._send_json(200, {"submissions": subs})
                        return
                    m = re.fullmatch(r"/api/v1/submissions/([^/]+)", path)
                    if m:
                        viewer = self._optional_auth()
                        self._send_json(200, app.store.get_submission(m.group(1), viewer=viewer))
                        return
                    m = re.fullmatch(r"/api/v1/jobs/([^/]+)", path)
                    if m:
                        viewer = self._optional_auth()
                        self._send_json(200, app.store.get_job(m.group(1), viewer=viewer))
                        return
                    if path == "/api/v1/workers":
                        self._send_json(200, {"workers": app.store.list_workers()})
                        return
                    if path == "/api/v1/rankings":
                        self._send_json(200, {"rankings": app.store.rankings(limit=int(q1("limit", "50")))})
                        return
                    # Worker GET endpoints (strict lease ownership check on payload)
                    m = re.fullmatch(r"/api/v1/worker/jobs/([^/]+)/payload", path)
                    if m:
                        actor = self._require_auth("worker")
                        lease_token = (self.headers.get("X-Goldbach-Lease") or q1("lease_token")).strip()
                        job_meta, files = app.store.get_job_bundle_files(m.group(1), actor=actor, lease_token=lease_token)
                        self._send_json(200, {"job": job_meta, "files": files})
                        return
                    if path == "/api/v1/worker/proofs/sync":
                        self._require_auth("worker")
                        known = q1("known_sha")
                        cur_sha = app.store.verified_imports_sha256()
                        if known and known == cur_sha:
                            self._send_json(200, {"up_to_date": True, "sha256": cur_sha})
                            return
                        self._send_json(200, {"up_to_date": False, "sha256": cur_sha, "modules": app.store.get_verified_imports_map()})
                        return
                    if path == "/api/v1/worker/proofs/file":
                        self._require_auth("worker")
                        mod = q1("module")
                        if not mod:
                            raise StoreError("missing_module", "query parameter 'module' is required")
                        relpath, data = app.store.read_verified_proof_file(mod)
                        self._send_bytes(200, data, "text/plain; charset=utf-8", {"X-Goldbach-File": relpath})
                        return
                    if path == "/api/v1/admin/tokens":
                        self._require_auth("admin")
                        self._send_json(200, {"tokens": app.store.list_tokens()})
                        return

                # ---------------- POST ----------------
                elif method == "POST":
                    if path == "/api/v1/prepare":
                        body = self._read_json()
                        tid = str(body.get("task_id", "")).strip()
                        kind = str(body.get("kind", "prove")).strip()
                        self._send_json(200, app.store.prepare_task_target(tid, kind=kind))
                        return
                    if path == "/api/v1/submissions":
                        actor = self._require_auth("submit")
                        raw = self._read_body()
                        meta, files = _parse_submission_payload(self.headers.get("Content-Type", ""), raw, qs)
                        res = app.store.create_submission(
                            task_id=str(meta.get("task_id", "")).strip(),
                            kind=str(meta.get("kind", "prove")).strip(),
                            files=files,
                            actor=actor,
                            model=str(meta.get("model", "")),
                            harness=str(meta.get("harness", "")),
                            harness_version=str(meta.get("harness_version", "")),
                        )
                        self._send_json(201, res)
                        return
                    m = re.fullmatch(r"/api/v1/submissions/([^/]+)/cancel", path)
                    if m:
                        actor = self._require_auth("submit")
                        self._send_json(200, app.store.cancel_submission(m.group(1), actor=actor))
                        return
                    if path == "/api/v1/tasks":
                        actor = self._require_auth("publish")
                        body = self._read_json()
                        desk = str(body.get("desk") or body.get("problem") or "goldbach").strip()
                        items = body.get("tasks") if isinstance(body.get("tasks"), list) else [body]
                        skip_lean = q1("skip_lean_check") in ("1", "true", "yes") or bool(body.get("skip_lean_check"))
                        if skip_lean and "admin" not in actor["scopes"]:
                            raise StoreError("forbidden", "skip_lean_check requires admin scope", status=403)
                        dry_run = q1("dry_run") in ("1", "true", "yes") or bool(body.get("dry_run"))
                        res = app.store.create_tasks(
                            desk=desk, items=items, actor=actor, skip_lean_check=skip_lean, dry_run=dry_run
                        )
                        self._send_json(201 if res.get("status") == "published" else 202, res)
                        return
                    m = re.fullmatch(r"/api/v1/tasks/([^/]+)/(close|reopen)", path)
                    if m:
                        actor = self._require_auth("publish")
                        body = self._read_json()
                        res = app.store.set_task_closed(
                            m.group(1),
                            closed=(m.group(2) == "close"),
                            reason=str(body.get("reason", "")),
                            actor_handle=actor["handle"],
                        )
                        self._send_json(200, res)
                        return
                    if path == "/api/v1/routes":
                        actor = self._require_auth("publish")
                        body = self._read_json()
                        res = app.store.upsert_route(
                            desk=str(body.get("desk", "goldbach")).strip(),
                            route_id=str(body.get("id", "")).strip(),
                            title_zh=str(body.get("title_zh", "")),
                            title_en=str(body.get("title_en", "")),
                            description_zh=str(body.get("description_zh", "")),
                            description_en=str(body.get("description_en", "")),
                            feeds=body.get("feeds") or [],
                            actor_handle=actor["handle"],
                        )
                        self._send_json(201, res)
                        return
                    # Worker POST endpoints
                    if path == "/api/v1/worker/heartbeat":
                        actor = self._require_auth("worker")
                        body = self._read_json()
                        self._send_json(200, app.store.worker_heartbeat(actor=actor, body=body))
                        return
                    if path == "/api/v1/worker/lease":
                        actor = self._require_auth("worker")
                        body = self._read_json()
                        wid = str(body.get("worker_id") or actor["handle"]).strip()
                        caps = body.get("capabilities") or ["standard", "statement"]
                        lease_s = int(body.get("lease_seconds", 120))
                        job = app.store.worker_lease_job(actor=actor, worker_id=wid, capabilities=caps, lease_seconds=lease_s)
                        self._send_json(200, {"job": job})
                        return
                    m = re.fullmatch(r"/api/v1/worker/jobs/([^/]+)/renew", path)
                    if m:
                        actor = self._require_auth("worker")
                        body = self._read_json()
                        res = app.store.worker_renew_job(
                            m.group(1),
                            actor=actor,
                            lease_token=str(body.get("lease_token", "")),
                            stage=str(body.get("stage", "running")),
                            lease_seconds=int(body.get("lease_seconds", 120)),
                        )
                        self._send_json(200, res)
                        return
                    m = re.fullmatch(r"/api/v1/worker/jobs/([^/]+)/result", path)
                    if m:
                        actor = self._require_auth("worker")
                        body = self._read_json()
                        res = app.store.worker_complete_job(
                            m.group(1),
                            actor=actor,
                            lease_token=str(body.get("lease_token", "")),
                            body=body,
                        )
                        self._send_json(200, res)
                        return
                    if path == "/api/v1/admin/tokens":
                        actor = self._require_auth("admin")
                        body = self._read_json()
                        res = app.store.issue_token(
                            handle=str(body.get("handle", "")),
                            scopes=body.get("scopes") or ["submit"],
                            label=str(body.get("label", "")),
                            ttl_seconds=body.get("ttl_seconds"),
                            issued_by=actor["handle"],
                        )
                        self._send_json(201, res)
                        return

                # ---------------- PATCH ----------------
                elif method == "PATCH":
                    m = re.fullmatch(r"/api/v1/tasks/([^/]+)", path)
                    if m:
                        actor = self._require_auth("publish")
                        body = self._read_json()
                        self._send_json(200, app.store.update_task_metadata(m.group(1), body, actor_handle=actor["handle"]))
                        return

                # ---------------- DELETE ----------------
                elif method == "DELETE":
                    m = re.fullmatch(r"/api/v1/admin/tokens/([^/]+)", path)
                    if m:
                        actor = self._require_auth("admin")
                        ok = app.store.revoke_token(m.group(1), revoked_by=actor["handle"])
                        self._send_json(200 if ok else 404, {"revoked": ok, "token_id": m.group(1)})
                        return

                self._send_json(404, {"error": "not_found", "path": path})
            except StoreError as exc:
                payload: dict[str, Any] = {"error": exc.code, "message": exc.message}
                if exc.details is not None:
                    payload["details"] = exc.details
                self._send_json(exc.status, payload)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "message": str(exc)})

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_HEAD(self) -> None:
            self._dispatch("HEAD")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return Handler


if hasattr(socketserver, "UnixStreamServer"):
    class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True

        def server_bind(self) -> None:
            sock_path = Path(self.server_address)
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            sock_path.unlink(missing_ok=True)
            super().server_bind()
            self.server_name = "localhost"
            self.server_port = 0
            os.chmod(sock_path, 0o666)

        def get_request(self) -> tuple[Any, tuple[str, int]]:
            conn, _ = super().get_request()
            conn.settimeout(30)
            return conn, ("127.0.0.1", 0)


def create_server(
    store: PlatformStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    unix_socket: str | None = None,
    public_origin: str = "https://www.goldbach.tech",
) -> tuple[Any, GoldbachApplication]:
    app = GoldbachApplication(store, public_origin=public_origin)
    handler_cls = make_handler_class(app)
    if unix_socket:
        if not hasattr(socketserver, "UnixStreamServer"):
            raise RuntimeError("Unix sockets are not supported on this OS")
        httpd = ThreadingUnixHTTPServer(unix_socket, handler_cls)
    else:
        httpd = ThreadingHTTPServer((host, port), handler_cls)
        httpd.daemon_threads = True
    return httpd, app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Goldbach v3 standalone control-plane server")
    parser.add_argument("--state", default=os.environ.get("GB_STATE_DIR", "/var/lib/goldbach-v3"))
    parser.add_argument("--host", default=os.environ.get("GB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GB_PORT", "8787")))
    parser.add_argument("--unix-socket", default=os.environ.get("GB_UNIX_SOCKET", ""))
    parser.add_argument("--public-origin", default=os.environ.get("GB_PUBLIC_ORIGIN", "https://www.goldbach.tech"))
    args = parser.parse_args(argv)

    store = PlatformStore(args.state)
    httpd, _ = create_server(
        store,
        host=args.host,
        port=args.port,
        unix_socket=args.unix_socket or None,
        public_origin=args.public_origin,
    )
    where = args.unix_socket if args.unix_socket else f"http://{args.host}:{args.port}"
    print(f"Goldbach v3 server listening on {where} (state={store.state_dir}, origin={args.public_origin})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
