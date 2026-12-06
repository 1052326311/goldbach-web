import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web import handler_get
from web import logging_util
from web.handler_get import GetRoutesMixin


def _close_jsonl_loggers():
    """Release file handles held by cached JSONL loggers so temp dirs can be removed on Windows."""
    for logger in list(logging_util._LOGGER_CACHE.values()):
        for log_handler in list(logger.handlers):
            log_handler.close()
            logger.removeHandler(log_handler)
    logging_util._LOGGER_CACHE.clear()


class _BoardHandler(GetRoutesMixin):
    def __init__(self, app):
        self.APP = app
        self.response = None
        self.logged = []

    def reply(self, status, body):
        self.response = (status, body)
        return self.response

    def public_json(self, payload, catalogue=False):
        self.response = (200, json.dumps(payload).encode("utf-8"))
        return self.response

    def log_error(self, message, *args):
        self.logged.append((message, args))


def _handler_raising(exc):
    def board_snapshot(_desk):
        raise exc

    return _BoardHandler(SimpleNamespace(board_snapshot=board_snapshot))


def _call_board(handler):
    url = urlsplit("/api/task-page?lang=en")
    return handler._get_api_board(SimpleNamespace(slug="goldbach"), "/api/task-page", url)


class BoardInternalErrorTests(unittest.TestCase):
    def test_non_sqlite_error_returns_500_without_escaping(self):
        handler = _handler_raising(RuntimeError("dirty task data: missing 'points'"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertEqual(body, b'{"error":"board_internal_error"}')
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": "board_internal_error"})

    def test_sqlite_operational_error_still_returns_503(self):
        handler = _handler_raising(sqlite3.OperationalError("database is locked"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 503)
        self.assertEqual(body, b'{"error":"board unavailable"}')

    def test_internal_error_emits_structured_event_with_traceback(self):
        handler = _handler_raising(RuntimeError("boom"))
        with patch.object(handler_get, "emit_event") as emit:
            _call_board(handler)
        self.assertEqual(emit.call_count, 1)
        args, kwargs = emit.call_args
        self.assertEqual(args[0], "board_internal_error")
        self.assertEqual(kwargs.get("level"), "ERROR")
        trace_fields = [value for key, value in kwargs.items() if "traceback" in key.lower() and isinstance(value, str)]
        self.assertTrue(trace_fields, f"no traceback field in {kwargs}")
        self.assertTrue(
            any("Traceback" in value and "RuntimeError" in value for value in trace_fields),
            f"traceback field lacks traceback text: {trace_fields}",
        )

    def test_exception_message_is_not_leaked_to_client(self):
        secret = "secret-token-abcdef"
        handler = _handler_raising(RuntimeError(f"boom {secret}"))
        _call_board(handler)
        status, body = handler.response
        self.assertEqual(status, 500)
        self.assertNotIn(secret.encode("utf-8"), body)
        self.assertNotIn(b"boom", body)

    def test_event_record_is_written_to_events_jsonl(self):
        handler = _handler_raising(RuntimeError("boom"))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with patch.dict(os.environ, {"LOG_DIR": tmp}, clear=False):
                _call_board(handler)
            lines = [line for line in Path(tmp, "events.jsonl").read_text(encoding="utf-8").splitlines() if line]
            _close_jsonl_loggers()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["event"], "board_internal_error")
        self.assertEqual(record["level"], "ERROR")
        self.assertEqual(record["desk"], "goldbach")
        self.assertEqual(record["path"], "/api/task-page")
        self.assertIn("RuntimeError", record["detail"])
        self.assertIn("Traceback", record["traceback"])
        self.assertIn("request_id", record)


if __name__ == "__main__":
    unittest.main()
