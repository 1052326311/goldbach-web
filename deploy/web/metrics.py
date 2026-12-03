"""In-memory HTTP request counters exposed by GET /api/metrics."""
from collections import Counter
from threading import Lock
import time


class Metrics:
    """In-memory request counters exposed by GET /api/metrics. No I/O on the hot path."""

    SELF_PATH = "/api/metrics"
    METHODS = ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS")
    ENDPOINTS = ("/api/presence", "/api/track", "/health")
    CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx", "other")

    def __init__(self):
        self._lock = Lock()
        self._started_wall = time.time()
        self._started_mono = time.monotonic()
        self._total = 0
        self._self = 0
        self._failed = 0
        self._by_status = Counter()
        self._by_class = Counter(dict.fromkeys(self.CLASSES, 0))
        self._by_method = Counter(dict.fromkeys(self.METHODS + ("OTHER",), 0))
        self._by_endpoint = Counter(dict.fromkeys(self.ENDPOINTS + ("other",), 0))

    def record(self, method, path, code):
        try:
            route = path.partition("?")[0] if isinstance(path, str) else ""
            # Only reads of the endpoint are excluded; a rejected method still counts as an error.
            if route == self.SELF_PATH and method in ("GET", "HEAD"):
                with self._lock:
                    self._self += 1
                return
            if isinstance(code, str) and code.isascii() and code.isdigit():
                code = int(code)
            if isinstance(code, int) and 100 <= code <= 599:
                # int() first: str(HTTPStatus.NOT_IMPLEMENTED) is the enum name before 3.11.
                status, klass = str(int(code)), f"{code // 100}xx"
            else:
                status, klass = "unknown", "other"
            name = method if method in self.METHODS else "OTHER"
            endpoint = route if route in self.ENDPOINTS else "other"
            with self._lock:
                self._total += 1
                self._by_status[status] += 1
                self._by_class[klass] += 1
                self._by_method[name] += 1
                self._by_endpoint[endpoint] += 1
        except Exception:
            # Never let metrics break a response, but surface the loss instead of hiding it.
            try:
                with self._lock:
                    self._failed += 1
            except Exception:
                pass

    def snapshot(self):
        with self._lock:
            total, self_requests, failed = self._total, self._self, self._failed
            by_status, by_class = dict(self._by_status), dict(self._by_class)
            by_method, by_endpoint = dict(self._by_method), dict(self._by_endpoint)
        return {
            "started_at": self._started_wall,
            "uptime_seconds": time.monotonic() - self._started_mono,
            "requests": {"total": total, "by_status": by_status, "by_class": by_class,
                         "by_method": by_method, "by_endpoint": by_endpoint},
            "errors": {"total": by_class["4xx"] + by_class["5xx"],
                       "client": by_class["4xx"], "server": by_class["5xx"]},
            "excluded": {"self": self_requests, "failed": failed},
        }
