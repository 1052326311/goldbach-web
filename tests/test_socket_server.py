import importlib.util
import types
import socket
import socketserver
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "ops"
sys.path.insert(0, str(OPS))
runtime_stub = types.ModuleType("runtime")
runtime_stub.request_handler = lambda: None
sys.modules.setdefault("runtime", runtime_stub)
MODULE = OPS / "compose" / "socket_server.py"
SPEC = importlib.util.spec_from_file_location("socket_server", MODULE)
socket_server = importlib.util.module_from_spec(SPEC)
if not hasattr(socketserver, "UnixStreamServer"):
    socketserver.UnixStreamServer = socketserver.TCPServer
SPEC.loader.exec_module(socket_server)


class GatewayTests(unittest.TestCase):
    def make_server(self, max_workers=2):
        entered = threading.Condition()
        active = 0
        peak = 0
        releases = []

        def handler():
            def serve(request, address, server):
                nonlocal active, peak
                gate = threading.Event()
                with entered:
                    active += 1
                    peak = max(peak, active)
                    releases.append(gate)
                    entered.notify_all()
                try:
                    gate.wait()
                finally:
                    with entered:
                        active -= 1
                        entered.notify_all()
            return serve

        with patch.object(socket_server, "request_handler", handler):
            server = socket_server.Gateway(("127.0.0.1", 0), None, max_workers=max_workers)
            server.finish_request = lambda request, address: handler()(request, address, server)
        return server, entered, releases, lambda: (active, peak)

    def test_worker_limit_resumes_accepting_after_release_and_closes_cleanly(self):
        server, entered, releases, counts = self.make_server()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        clients = []
        thread.start()
        try:
            for _ in range(5):
                client = socket.create_connection(server.server_address)
                clients.append(client)
            deadline = time.monotonic() + 2
            with entered:
                while counts()[0] < 2 and time.monotonic() < deadline:
                    entered.wait(deadline - time.monotonic())
            self.assertEqual(counts(), (2, 2))
            with entered:
                releases[0].set()
                deadline = time.monotonic() + 2
                while len(releases) < 3 and time.monotonic() < deadline:
                    entered.wait(deadline - time.monotonic())
                self.assertGreaterEqual(len(releases), 3)
                self.assertEqual(counts()[0], 2)
                self.assertEqual(counts()[1], 2)
                for gate in releases:
                    gate.set()
            with entered:
                deadline = time.monotonic() + 1
                while counts()[0] and time.monotonic() < deadline:
                    entered.wait(0.02)
            self.assertEqual(counts(), (0, 2))
            self.assertGreaterEqual(len(releases), 3)
            server.shutdown()
            server.server_close()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(all(client.fileno() >= 0 for client in clients))
        finally:
            for gate in releases:
                gate.set()
            server.shutdown()
            server.server_close()
            thread.join(2)
            for client in clients:
                client.close()


if __name__ == "__main__":
    unittest.main()
