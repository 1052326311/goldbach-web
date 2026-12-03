"""Run one release on a private loopback port, with immutable data per request."""
import base64
import gzip
import hmac
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from content import compare, source
from compose.banner import staging_banner
import re

WEB = Path(__file__).resolve().parents[1] / "deploy"
sys.path.insert(0,str(WEB))
POOL = Path(os.environ["DATA_ROOT"])
STATE = Path(os.environ["RELEASE_ROOT"])
STAGING = os.environ["WEB_ENV"] == "staging"
guard = threading.Lock()
generation = None
handler = None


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
        class Site(app.Handler):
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
                    return self.reply(200,json.dumps(dict(current,environment=os.environ["WEB_ENV"],serving_sha=os.environ["SITE_SHA"],data_sha=snapshot.name)).encode())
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
