"""Run one release on a private loopback port, with immutable data per request."""
import base64
import datetime
import gzip
import hashlib
import hmac
import importlib.util
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from content import compare, source
from compose.banner import staging_banner
import re

WEB = Path(__file__).resolve().parents[1] / "deploy"
sys.path.insert(0,str(WEB))
from web.graph import build_fact_graph_db, query_graph_summary, query_subgraph
from web.registry import build_registry_payload
POOL = Path(os.environ["DATA_ROOT"])
STATE = Path(os.environ["RELEASE_ROOT"])
STAGING = os.environ["WEB_ENV"] == "staging"
guard = threading.Lock()
generation = None
handler = None


def _build_access_logger():
    log_dir_env = os.getenv("LOG_DIR")
    if log_dir_env:
        log_dir = Path(log_dir_env)
    elif os.getenv("STATE_DIRECTORY"):
        log_dir = Path(os.environ["STATE_DIRECTORY"]) / "logs"
    else:
        return None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("goldbach.web.access")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            rotator = TimedRotatingFileHandler(
                str(log_dir / "access.jsonl"),
                when="H",
                interval=1,
                backupCount=int(os.getenv("LOG_BACKUP_HOURS", "168")),
                utc=True,
                encoding="utf-8",
            )
            rotator.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(rotator)
        return logger
    except OSError:
        return None


ACCESS_LOGGER = _build_access_logger()


def _active_slot():
    statusfile = STATE / "status.json"
    try:
        return json.loads(statusfile.read_bytes()).get("active_slot")
    except (OSError, ValueError):
        return None


def request_handler():
    global generation, handler
    with guard:
        snapshot=(POOL/"current").resolve(strict=True)
        if generation==snapshot: return handler
        spec=importlib.util.spec_from_file_location("goldbach_site",WEB/"server.py")
        app=importlib.util.module_from_spec(spec)
        app.DATA_SNAPSHOT=snapshot
        spec.loader.exec_module(app)
        verified_imports_path=snapshot/"verified-imports.json"
        verified_imports_raw=verified_imports_path.read_bytes() if verified_imports_path.exists() else None
        verified_imports_gz=gzip.compress(verified_imports_raw,compresslevel=6,mtime=0) if verified_imports_raw is not None else None
        proof_base_rev_path=snapshot/"proof-base-revision"
        if proof_base_rev_path.exists():
            proof_base_rev=proof_base_rev_path.read_text(encoding="ascii").strip()
        elif verified_imports_raw is not None:
            proof_base_rev=hashlib.sha256(verified_imports_raw).hexdigest()[:16]
        else:
            proof_base_rev=None
        catalogue_rev=(snapshot/"revision").read_text(encoding="ascii").strip() if (snapshot/"revision").exists() else snapshot.name
        verified_imports_map=json.loads(verified_imports_raw) if verified_imports_raw else {}
        graph_db_path=snapshot/"fact-graph.sqlite"
        if not graph_db_path.is_file() and os.getenv("STATE_DIRECTORY"):
            cache_dir=Path(os.environ["STATE_DIRECTORY"])/"graph-cache"
            try:
                cache_dir.mkdir(parents=True,exist_ok=True)
                cached_graph=cache_dir/f"fact-graph-{catalogue_rev[:16]}.sqlite"
                if not cached_graph.is_file():
                    gaps_doc=json.loads((snapshot/"gaps.json").read_bytes()) if (snapshot/"gaps.json").is_file() else {}
                    problems_doc=json.loads((snapshot/"problems.json").read_bytes()) if (snapshot/"problems.json").is_file() else {}
                    tmp_graph=cache_dir/f".fact-graph-{catalogue_rev[:16]}.tmp"
                    build_fact_graph_db(tmp_graph,gaps_doc,problems_doc,verified_imports_map)
                    os.replace(tmp_graph,cached_graph)
                graph_db_path=cached_graph
            except (OSError,ValueError):
                pass
        registry_bytes=json.dumps(build_registry_payload(
            origin=os.environ["PUBLIC_ORIGIN"],
            cli_path=WEB.parent/"tools/goldbach.py",
            snapshot_dir=snapshot,
            verified_imports=verified_imports_map,
        )).encode("utf-8")

        def live_graph_overlay(task_id, desk_slug):
            desk_obj=app.DESKS.get(desk_slug)
            if desk_obj is None:
                return None
            try:
                counts=app.desk_claim_counts(desk_obj).get(task_id, (0, 0))
                return {"active_claims": counts[0], "pending_verifications": counts[1]}
            except Exception:
                return None

        class Site(app.Handler):
            def handle_one_request(self):
                self._req_started = time.monotonic()
                self._req_id = uuid.uuid4().hex[:12]
                super().handle_one_request()

            def log_request(self, code="-", size="-"):
                super().log_request(code, size)
                if ACCESS_LOGGER is not None:
                    try:
                        raw_path = getattr(self, "path", "") or ""
                        route = raw_path.partition("?")[0]
                        if route.startswith(app.ZHIHU_PATH):
                            route = app.ZHIHU_PATH + "/*"
                        started = getattr(self, "_req_started", None)
                        latency_ms = round((time.monotonic() - started) * 1000.0, 2) if started is not None else None
                        status_code = int(code) if isinstance(code, int) or (isinstance(code, str) and code.isdigit()) else str(code)
                        record = {
                            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "request_id": getattr(self, "_req_id", ""),
                            "method": getattr(self, "command", ""),
                            "path": route,
                            "status": status_code,
                            "latency_ms": latency_ms,
                            "bytes": int(size) if isinstance(size, int) or (isinstance(size, str) and size.isdigit()) else None,
                            "env": os.environ["WEB_ENV"],
                            "site_revision": os.environ["SITE_SHA"],
                        }
                        ACCESS_LOGGER.info(json.dumps(record, separators=(",", ":")))
                    except Exception:
                        pass

            def end_headers(self):
                if STAGING: self.send_header("X-Robots-Tag","noindex, nofollow")
                super().end_headers()

            def parse_request(self):
                if not super().parse_request(): return False
                if STAGING:
                    secret=(Path(os.environ["CREDENTIALS_DIRECTORY"])/"staging-basic").read_bytes().strip()
                    expected=b"Basic "+base64.b64encode(secret)
                    if not secret or not hmac.compare_digest(self.headers.get("Authorization","").encode(),expected):
                        self.send_response(401); self.send_header("WWW-Authenticate",'Basic realm="Goldbach staging"')
                        self.send_header("Cache-Control","no-store"); self.end_headers()
                        return False
                return True

            def reply(self,status,body,content_type="application/json",*args,**kwargs):
                textual=content_type.startswith("text/") or content_type in ("application/javascript","application/json")
                rewrite_origin=textual and (content_type not in ("text/plain","application/json") or self.path.split("?")[0].endswith(("/join.txt","/join-zh.txt")))
                inject_html=content_type=="text/html"
                encoding=args[1] if len(args)>1 else kwargs.get("encoding")
                if (rewrite_origin or inject_html) and status==200 and encoding in (None,"gzip"):
                    if encoding=="gzip": body=gzip.decompress(body)
                    origin=os.environ["PUBLIC_ORIGIN"].rstrip("/").encode()
                    if rewrite_origin:
                        body=body.replace(b"https://www.movan.tech/goldbach/",origin+b"/").replace(b"https://www.goldbach.tech/",origin+b"/")
                    if inject_html:
                        footer=b'<footer><a href="/versions">Git versions / '+ '版本对比'.encode()+b'</a></footer>'
                        if STAGING:
                            if os.getenv("PUBLIC_SNAPSHOT_DB"):
                                body=body.replace(b"</head>", b'<meta name="goldbach-public-snapshot" content="independent"></head>',1)
                            banner=staging_banner(os.getenv("PUBLIC_SNAPSHOT_DB"))
                            body=re.sub(rb"<body(?:\s[^>]*)?>",lambda m:m.group()+banner,body,count=1,flags=re.I)
                        body=body.replace(b"</body>",footer+b"</body>") if b"</body>" in body else body+footer
                    if encoding=="gzip": body=gzip.compress(body,mtime=0)
                return super().reply(status,body,content_type,*args,**kwargs)

            def do_GET(self):
                url=urlsplit(self.path)
                if url.path=="/health":
                    payload={
                        "status":"ok",
                        "environment":os.environ["WEB_ENV"],
                        "site_revision":os.environ["SITE_SHA"],
                        "catalogue_revision":catalogue_rev,
                        "proof_base_revision":proof_base_rev,
                    }
                    slot=_active_slot()
                    if slot:
                        payload["active_slot"]=slot
                    return self.reply(200,json.dumps(payload).encode())
                if url.path in ("/api/tools","/api/skills"):
                    return self.reply(200,registry_bytes)
                if url.path=="/api/graph/summary":
                    if not graph_db_path.is_file():
                        return self.reply(503,b'{"error":"fact_graph_unavailable"}')
                    q=parse_qs(url.query)
                    desk_filter=q.get("desk",[None])[0]
                    try:
                        limit=max(1,min(int(q.get("limit",["20"])[0]),100))
                    except ValueError:
                        return self.reply(400,b'{"error":"invalid_limit"}')
                    return self.reply(200,json.dumps(query_graph_summary(
                        graph_db_path,desk=desk_filter,limit=limit,live_overlay=live_graph_overlay
                    )).encode())
                if url.path=="/api/graph/subgraph":
                    if not graph_db_path.is_file():
                        return self.reply(503,b'{"error":"fact_graph_unavailable"}')
                    q=parse_qs(url.query)
                    root_id=q.get("root",[""])[0].strip()
                    if not root_id or len(root_id)>160:
                        return self.reply(400,b'{"error":"missing_or_invalid_root"}')
                    try:
                        depth=int(q.get("depth",["2"])[0])
                        limit=int(q.get("limit",["80"])[0])
                    except ValueError:
                        return self.reply(400,b'{"error":"invalid_graph_params"}')
                    payload=query_subgraph(graph_db_path,root_id,depth=depth,limit=limit,live_overlay=live_graph_overlay)
                    if payload is None:
                        return self.reply(404,b'{"error":"task_not_found"}')
                    return self.reply(200,json.dumps(payload).encode())
                if url.path=="/downloads/goldbach-cli/goldbach.py": return self.reply(200,(WEB.parent/"tools/goldbach.py").read_bytes(),"text/plain")
                if url.path=="/versions": return self.reply(200,(WEB/"versions.html").read_bytes(),"text/html")
                if url.path=="/verified-imports.json":
                    raw=verified_imports_raw if verified_imports_raw is not None else (snapshot/"verified-imports.json").read_bytes()
                    compress=app.accepts_gzip(self.headers.get("Accept-Encoding",""))
                    body=(verified_imports_gz if verified_imports_gz is not None else gzip.compress(raw,compresslevel=6,mtime=0)) if compress else raw
                    return self.public_conditional(body,encoding="gzip" if compress else None,cache="public, max-age=60",vary=True)
                if url.path=="/release-status":
                    statusfile=STATE/"status.json"
                    current=json.loads(statusfile.read_bytes()) if statusfile.exists() else {}
                    return self.reply(200,json.dumps(dict(current,environment=os.environ["WEB_ENV"],serving_sha=os.environ["SITE_SHA"],data_sha=snapshot.name,catalogue_revision=catalogue_rev,proof_base_revision=proof_base_rev)).encode())
                if url.path in ("/api/versions/diff","/api/versions/source"):
                    q=parse_qs(url.query); db=POOL/"objects.git"
                    try:
                        if url.path.endswith("/source"):
                            return self.reply(200,source(db,q["ref"][0],q["path"][0]),"text/plain")
                        result=compare(db,q["base"][0],q["head"][0],q.get("path",[None])[0],int(q.get("offset",["0"])[0]))
                        return self.reply(200,json.dumps(result).encode())
                    except (ValueError,KeyError,subprocess.SubprocessError):
                        return self.reply(400,b'{"error":"Invalid or unavailable revision or path"}')
                return super().do_GET()
            do_HEAD=do_GET
        handler=Site;generation=snapshot
        return handler


class Server(ThreadingHTTPServer):
    request_queue_size=128
    def finish_request(self,request,address):
        request.settimeout(30)
        request_handler()(request,address,self)


if __name__=="__main__":
    request_handler()
    with Server(("127.0.0.1",0),None) as server:
        print(server.server_port,flush=True)
        server.serve_forever()
