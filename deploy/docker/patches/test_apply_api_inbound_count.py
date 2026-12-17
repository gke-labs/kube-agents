"""Unit tests for apply_api_inbound_count.py and its verifier.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The applier's contract against a miniature API-server module, and the verifier
against the same stub patched and unpatched.
"""

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import verify_api_inbound_count as verify
from apply_api_inbound_count import API_SERVER_RELATIVE, MARKER, RELAY_HEADER, RELAY_VALUE, ROUTES_ANCHOR, apply

# The shape of connect()'s route registration at v2026.9.14.
API_SERVER_STUB = '''from functools import wraps
import logging

logger = logging.getLogger(__name__)


class APIServerAdapter:
    def _http_route_table(self):
        return [("POST", "/v1/responses", self._handle_responses), ("GET", "/health", self._handle_health)]

    async def _handle_responses(self, request):
        return request.answer

    async def _handle_health(self, request):
        return request.answer

    async def connect(self):
        if self._app is not None:
            for method, path, handler in self._http_route_table():
                self._app.router.add_route(method, path, handler)
                self._app.router.add_route(method, f"/p/{{profile}}{path}", handler)
'''


def stage(source=API_SERVER_STUB):
    root = Path(tempfile.mkdtemp())
    path = root / API_SERVER_RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    return root


def run_verifier(root):
    with mock.patch.object(verify, "HERMES", root), mock.patch.object(verify, "FAILURES", []):
        rc = verify.main()
        return rc, list(verify.FAILURES)


class _Router:
    def __init__(self):
        self.routes = []

    def add_route(self, method, path, handler):
        self.routes.append((method, path, handler))


class _Answer:
    def __init__(self, status):
        self.status = status


class _Request:
    def __init__(self, status, headers=None):
        self.answer = _Answer(status)
        self.headers = headers or {}


def load(root):
    """Import the patched stub with a recording invoke_hook; return (module, calls)."""
    calls = []
    lifecycle = types.ModuleType("hermes_cli.lifecycle")
    lifecycle.invoke_hook = lambda name, **kwargs: calls.append((name, kwargs))
    package = types.ModuleType("hermes_cli")
    package.lifecycle = lifecycle
    patcher = mock.patch.dict(sys.modules, {"hermes_cli": package, "hermes_cli.lifecycle": lifecycle})
    patcher.start()
    module = types.ModuleType("patched_api_server")
    exec(compile((root / API_SERVER_RELATIVE).read_text(), "patched_api_server", "exec"), module.__dict__)
    return module, calls, patcher


def registered(module):
    adapter = module.APIServerAdapter()
    adapter._app = types.SimpleNamespace(router=_Router())
    asyncio.run(adapter.connect())
    return adapter._app.router.routes


class ApplierTest(unittest.TestCase):
    def test_the_wrap_follows_the_loop(self):
        root = stage()
        apply(root)
        patched = (root / API_SERVER_RELATIVE).read_text()
        self.assertIn(ROUTES_ANCHOR, patched, "the upstream loop stays")
        self.assertLess(patched.index(ROUTES_ANCHOR), patched.index(MARKER))

    def test_a_second_apply_is_refused(self):
        root = stage()
        apply(root)
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_moved_anchor_is_refused(self):
        root = stage(API_SERVER_STUB.replace("for method, path, handler in", "for method, path, h in"))
        with self.assertRaises(SystemExit):
            apply(root)
        self.assertNotIn(MARKER, (root / API_SERVER_RELATIVE).read_text())


class BehaviourTest(unittest.TestCase):
    def setUp(self):
        root = stage()
        apply(root)
        self.module, self.calls, patcher = load(root)
        self.addCleanup(patcher.stop)
        self.routes = registered(self.module)

    def handler(self, method, path):
        return [h for m, p, h in self.routes if (m, p) == (method, path)][0]

    def test_a_persons_turn_counts_once_and_its_profile_mirror_too(self):
        for path in ("/v1/responses", "/p/{profile}/v1/responses"):
            asyncio.run(self.handler("POST", path)(_Request(200)))
        self.assertEqual(
            [("kube_api_inbound", {"platform": "api_server", "path": "/v1/responses"})] * 2, self.calls)

    def test_a_relayed_turn_does_not_count(self):
        asyncio.run(self.handler("POST", "/v1/responses")(_Request(200, {RELAY_HEADER: RELAY_VALUE})))
        self.assertEqual([], self.calls)

    def test_an_unanswered_turn_does_not_count(self):
        for status in (400, 401, 503):
            asyncio.run(self.handler("POST", "/v1/responses")(_Request(status)))
        self.assertEqual([], self.calls)

    def test_another_route_is_registered_unwrapped(self):
        adapter_handler = self.handler("GET", "/health")
        self.assertEqual("_handle_health", adapter_handler.__name__)
        asyncio.run(adapter_handler(_Request(200)))
        self.assertEqual([], self.calls)

    def test_a_hook_that_raises_never_costs_the_turn(self):
        sys.modules["hermes_cli.lifecycle"].invoke_hook = mock.Mock(side_effect=RuntimeError("boom"))
        answer = asyncio.run(self.handler("POST", "/v1/responses")(_Request(200)))
        self.assertEqual(200, answer.status)


class VerifierTest(unittest.TestCase):
    def test_the_patched_stub_passes(self):
        root = stage()
        apply(root)
        rc, failures = run_verifier(root)
        self.assertEqual((0, []), (rc, failures))

    def test_the_unpatched_stub_fails(self):
        with self.assertRaises(SystemExit):
            run_verifier(stage())

    def test_a_helper_that_counts_relayed_turns_fails(self):
        root = stage()
        apply(root)
        path = root / API_SERVER_RELATIVE
        path.write_text(path.read_text().replace("and not relayed", "and True"))
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("relayed" in f for f in failures), failures)


if __name__ == "__main__":
    unittest.main()
