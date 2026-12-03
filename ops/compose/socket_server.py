"""Serve one offline staging release to the host reverse proxy over a Unix socket."""
import os
from pathlib import Path
import socketserver
import sys
sys.path.insert(0, "/app/ops")
from runtime import request_handler


class Gateway(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def get_request(self):
        conn, _ = super().get_request()
        conn.settimeout(30)
        return conn, ("127.0.0.1", 0)

    def finish_request(self, request, address):
        request_handler()(request, address, self)


if __name__ == "__main__":
    request_handler()
    socket = Path("/socket/site.sock")
    socket.unlink(missing_ok=True)
    with Gateway(str(socket), None) as server:
        server.server_name = "localhost"
        server.server_port = 0
        socket.chmod(0o666)
        server.serve_forever()
