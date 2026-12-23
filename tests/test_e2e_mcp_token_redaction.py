"""tests/e2e/test_agent_api_health.py: the bearer token never reaches a traceback (#10236).

urllib and http.client keep the request's header bytes in their frames'
locals. A failure raised inside an except block, or chained with "from exc",
carries those frames into a `--showlocals` traceback. `_rpc` raises and fails
only after its try, so no such frame is chained.
"""

import http.server
import pathlib
import socket
import sys
import threading
import traceback
import types
import unittest

# CI runs tests/ with unittest, on a runner without pytest; the e2e module
# imports it for pytest.fail. A stand-in with the same raise shape lets this
# test run there too, rather than being skipped.
try:
    import pytest
except ImportError:  # pragma: no cover - depends on the runner
    class _Failed(Exception):
        pass

    def _fail(msg: str = "", pytrace: bool = True):
        raise _Failed(msg)

    _fail.Exception = _Failed
    pytest = types.ModuleType("pytest")
    pytest.fail = _fail
    sys.modules["pytest"] = pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "e2e"))
import test_agent_api_health as health  # noqa: E402

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

SENTINEL = "TOKEN-redaction-sentinel-0123456789"


class _Token:
    value = SENTINEL

    def __repr__(self) -> str:
        return "<redacted>"


def _locals_text(exc: BaseException) -> str:
    return "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Refuse(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.send_response(400)
        self.end_headers()
        self.wfile.write(b"bad request")

    def log_message(self, *args):
        pass


class TokenRedactionTest(unittest.TestCase):
    def test_a_transport_failure_chains_no_frame_holding_the_token(self):
        with self.assertRaises(health._Transport) as ctx:
            health._rpc(f"http://127.0.0.1:{_closed_port()}", _Token(), "initialize", {}, timeout=5)
        exc = ctx.exception
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        self.assertNotIn(SENTINEL, _locals_text(exc))

    def test_a_refused_request_fails_with_no_frame_holding_the_token(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Refuse)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with self.assertRaises(pytest.fail.Exception) as ctx:
            health._rpc(f"http://127.0.0.1:{srv.server_address[1]}", _Token(), "initialize", {}, timeout=5)
        exc = ctx.exception
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        self.assertNotIn(SENTINEL, _locals_text(exc))
