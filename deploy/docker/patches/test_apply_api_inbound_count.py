"""Unit tests for apply_api_inbound_count.py and its verifier.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The applier's contract against a miniature API-server module, and the verifier
against the same stub patched and unpatched.
"""

import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import re

import eval_run_tag
import kanban_wake_guard
import verify_api_inbound_count as verify
from apply_api_inbound_count import (
    API_SERVER_RELATIVE,
    EVAL_RUN_HEADER,
    MARKER,
    PERSON_TURN_HEADER,
    PERSON_TURN_PLATFORM,
    RELAY_HEADER,
    ROUTES_ANCHOR,
    UNCOUNTED_HEADERS,
    WAKE_HEADER,
    apply,
)

REPO = Path(__file__).resolve().parents[3]

# The shape of connect()'s route registration at v2026.9.14, without the
# module's own `wraps` and `logger`: the helper must bind every name it reads.
API_SERVER_STUB = '''class APIServerAdapter:
    def _http_route_table(self):
        return [
            ("POST", "/v1/responses", self._handle_responses),
            ("GET", "/health", self._handle_health),
            ("POST", "/api/sessions", self._handle_create_session),
            ("POST", "/api/sessions/{session_id}/chat", self._handle_session_chat),
            ("POST", "/api/sessions/{session_id}/chat/stream", self._handle_session_chat_stream),
        ]

    async def _handle_responses(self, request):
        return request.answer

    async def _handle_create_session(self, request):
        return request.answer

    async def _handle_session_chat(self, request):
        return request.answer

    async def _handle_session_chat_stream(self, request):
        return request.answer

    async def _handle_health(self, request):
        return request.answer

    async def connect(self):
        if self._app is not None:
            for method, path, handler in self._http_route_table():
                self._app.router.add_route(method, path, handler)
                self._app.router.add_route(method, f"/p/{{profile}}{path}", handler)
'''


def stage(source=API_SERVER_STUB, with_loader=True):
    root = Path(tempfile.mkdtemp())
    path = root / API_SERVER_RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    if with_loader:
        (root / verify.LOADER_RELATIVE).write_text(Path(__file__).with_name("chat_turn_metrics.py").read_text())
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
    """Import the patched stub with a recording chat_metrics registry; return (module, calls, patcher)."""
    calls = []
    metrics = types.ModuleType("chat_metrics.metrics")
    metrics.REGISTRY = types.SimpleNamespace(record_inbound=calls.append)
    package = types.ModuleType("chat_metrics")
    package.metrics = metrics
    # The real loader, fresh per test so its import-once cache starts empty.
    spec = importlib.util.spec_from_file_location("gateway.chat_turn_metrics", Path(__file__).with_name("chat_turn_metrics.py"))
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    gateway = types.ModuleType("gateway")
    gateway.chat_turn_metrics = loader
    patcher = mock.patch.dict(sys.modules, {
        "chat_metrics": package, "chat_metrics.metrics": metrics,
        "gateway": gateway, "gateway.chat_turn_metrics": loader,
    })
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
        self.assertEqual(["api_server", "api_server"], self.calls)

    def test_a_turn_with_any_marker_value_does_not_count(self):
        for header in UNCOUNTED_HEADERS:
            for value in ("hermes-bridge", "ci-deploy", "1", "anything"):
                asyncio.run(self.handler("POST", "/v1/responses")(_Request(200, {header: value})))
        self.assertEqual([], self.calls)

    def test_a_blank_marker_is_no_marker(self):
        asyncio.run(self.handler("POST", "/v1/responses")(_Request(200, {RELAY_HEADER: " "})))
        self.assertEqual(["api_server"], self.calls)

    def test_an_unanswered_turn_does_not_count(self):
        for status in (400, 401, 503):
            asyncio.run(self.handler("POST", "/v1/responses")(_Request(status)))
        self.assertEqual([], self.calls)

    def test_another_route_is_registered_unwrapped(self):
        adapter_handler = self.handler("GET", "/health")
        self.assertEqual("_handle_health", adapter_handler.__name__)
        asyncio.run(adapter_handler(_Request(200)))
        self.assertEqual([], self.calls)

    def test_a_registry_that_raises_never_costs_the_turn(self):
        sys.modules["chat_metrics.metrics"].REGISTRY = types.SimpleNamespace(record_inbound=mock.Mock(side_effect=RuntimeError("boom")))
        answer = asyncio.run(self.handler("POST", "/v1/responses")(_Request(200)))
        self.assertEqual(200, answer.status)

    SESSION_TURN_PATHS = (
        "/api/sessions/{session_id}/chat",
        "/p/{profile}/api/sessions/{session_id}/chat",
        "/api/sessions/{session_id}/chat/stream",
        "/p/{profile}/api/sessions/{session_id}/chat/stream",
    )

    def test_a_person_turn_on_a_session_route_counts_once_on_each_route_and_mirror(self):
        for path in self.SESSION_TURN_PATHS:
            asyncio.run(self.handler("POST", path)(_Request(200, {PERSON_TURN_HEADER: "web-console"})))
        self.assertEqual([PERSON_TURN_PLATFORM] * len(self.SESSION_TURN_PATHS), self.calls)

    def test_an_unmarked_or_blank_session_turn_does_not_count(self):
        for path in self.SESSION_TURN_PATHS:
            for headers in ({}, {PERSON_TURN_HEADER: "  "}):
                asyncio.run(self.handler("POST", path)(_Request(200, headers)))
        self.assertEqual([], self.calls)

    def test_an_unanswered_person_turn_does_not_count(self):
        # The console's 404 -> recreate -> retry: only the answered retry counts.
        path = "/api/sessions/{session_id}/chat"
        for status in (404, 400, 502, 200):
            asyncio.run(self.handler("POST", path)(_Request(status, {PERSON_TURN_HEADER: "web-console"})))
        self.assertEqual([PERSON_TURN_PLATFORM], self.calls)

    def test_a_person_turn_that_also_carries_a_machine_marker_does_not_count(self):
        for header in UNCOUNTED_HEADERS:
            asyncio.run(self.handler("POST", "/api/sessions/{session_id}/chat")(
                _Request(200, {PERSON_TURN_HEADER: "web-console", header: "1"})))
        self.assertEqual([], self.calls)

    def test_the_person_header_does_not_change_an_agent_api_turn(self):
        asyncio.run(self.handler("POST", "/v1/responses")(_Request(200, {PERSON_TURN_HEADER: "web-console"})))
        self.assertEqual(["api_server"], self.calls)

    def test_session_create_is_registered_unwrapped(self):
        self.assertEqual("_handle_create_session", self.handler("POST", "/api/sessions").__name__)

    def test_no_plugin_means_no_count_and_no_failure(self):
        sys.modules["chat_metrics"] = None
        with self.assertLogs("kube-agents.chat-turn-metrics", "INFO") as logged:
            for _ in range(2):
                answer = asyncio.run(self.handler("POST", "/v1/responses")(_Request(200)))
                self.assertEqual(200, answer.status)
        self.assertEqual([], self.calls)
        self.assertEqual(1, len(logged.records), "a missing plugin is logged once")


class ContractTest(unittest.TestCase):
    """The marker headers are written by other components; a rename there must fail here."""

    def test_the_bridge_sends_the_relay_header(self):
        source = (REPO / "a2a" / "hermes-bridge" / "api.go").read_text()
        self.assertRegex(source, rf'apiRelayHeader\s*=\s*"{re.escape(RELAY_HEADER)}"')
        self.assertRegex(source, r'apiRelayValue\s*=\s*"\S+"')

    def test_the_deploy_ping_sends_the_relay_header(self):
        source = (REPO / "hack" / "ci-deploy.sh").read_text()
        self.assertIn(f'CONNECTIVITY_PING_RELAY_HEADER="{RELAY_HEADER}: ', source)

    def test_the_wake_and_eval_headers_are_the_ones_their_patches_set(self):
        self.assertEqual(kanban_wake_guard.WAKE_HEADER, WAKE_HEADER)
        self.assertEqual(eval_run_tag.HEADER, EVAL_RUN_HEADER)

    def test_the_verifier_checks_the_same_headers(self):
        self.assertEqual(tuple(verify.MARKER_HEADERS), UNCOUNTED_HEADERS)
        self.assertEqual(verify.PERSON_TURN_HEADER, PERSON_TURN_HEADER)
        self.assertEqual(verify.PERSON_TURN_PLATFORM, PERSON_TURN_PLATFORM)

    def test_the_web_console_forwards_the_relay_header(self):
        source = (REPO / "a2a" / "cmd" / "web-console" / "main.go").read_text()
        self.assertRegex(source, rf'relayHeader\s*=\s*"{re.escape(RELAY_HEADER)}"')

    def test_the_web_console_sends_the_person_turn_header(self):
        source = (REPO / "a2a" / "cmd" / "web-console" / "main.go").read_text()
        self.assertRegex(source, rf'personTurnHeader\s*=\s*"{re.escape(PERSON_TURN_HEADER)}"')
        self.assertRegex(source, rf'personTurnSource\s*=\s*"{re.escape(verify.PERSON_TURN_VALUE)}"')

    def test_the_person_turn_platform_has_a_chat_metrics_label(self):
        source = (REPO / "agents" / "chat" / "defaults" / "plugins" / "chat_metrics" / "metrics.py").read_text()
        self.assertIn(f'"{PERSON_TURN_PLATFORM}": "api"', source)


class VerifierTest(unittest.TestCase):
    def test_the_patched_stub_passes(self):
        root = stage()
        apply(root)
        rc, failures = run_verifier(root)
        self.assertEqual((0, []), (rc, failures))

    def test_the_unpatched_stub_fails(self):
        with self.assertRaises(SystemExit):
            run_verifier(stage())

    def test_a_missing_registry_loader_fails(self):
        root = stage(with_loader=False)
        apply(root)
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("is not installed" in f for f in failures), failures)

    def test_a_helper_reading_an_unbound_global_fails(self):
        root = stage()
        apply(root)
        path = root / API_SERVER_RELATIVE
        path.write_text(path.read_text().replace("_KUBE_API_INBOUND_LOGGER.warning", "logger.warning"))
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("NameError" in f for f in failures), failures)

    def test_a_helper_that_counts_relayed_turns_fails(self):
        root = stage()
        apply(root)
        path = root / API_SERVER_RELATIVE
        path.write_text(path.read_text().replace("and not marked", "and True"))
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("was counted" in f for f in failures), failures)

    def test_a_helper_that_counts_unmarked_session_turns_fails(self):
        root = stage()
        apply(root)
        path = root / API_SERVER_RELATIVE
        path.write_text(path.read_text().replace("(person or not opt_in)", "True"))
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("unmarked turn was counted" in f for f in failures), failures)

    def test_a_route_table_without_the_session_chat_route_fails(self):
        root = stage(API_SERVER_STUB.replace('"/api/sessions/{session_id}/chat/stream"', '"/api/sessions/{session_id}/stream"'))
        apply(root)
        rc, failures = run_verifier(root)
        self.assertEqual(1, rc)
        self.assertTrue(any("no longer declares" in f for f in failures), failures)


if __name__ == "__main__":
    unittest.main()
