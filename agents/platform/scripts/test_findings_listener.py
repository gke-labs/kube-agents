"""Tests for the findings listener (findings_listener.py)."""

from __future__ import annotations

import http.server
import json
import os
import re
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

import audit_report_store as store  # noqa: E402
import findings_key  # noqa: E402
import findings_listener as listener  # noqa: E402
import findings_queue  # noqa: E402
from test_audit_report_store import BROKER, ISSUER, POD_PREFIX, RSAKey, mint  # noqa: E402

FINDINGS_KEY = findings_key.derive("the-session-kv-key")
EVENTS_KEY = findings_key.derive_events("the-session-kv-key")
RECORD_INSERT_KEY = findings_key.derive_record_insert("the-session-kv-key")
RECORD_INSERT_PATH = "/v1/post-merge/records"
RECORD_INSERT_BODY = (
    b'{"url": "https://github.com/example/fleet/pull/12", "finding_id": "no-pdb.prod.shop.Deployment/checkout", '
    b'"cluster": "prod", "namespace": "shop", "object": "Deployment/checkout", "origin": "audit"}'
)
# Requests to the record insert family that the allowlist refuses, with the status. None is forwarded.
RECORD_INSERT_REFUSED = (
    ("GET", "/v1/post-merge/records", 405),
    ("PUT", "/v1/post-merge/records", 405),
    ("PATCH", "/v1/post-merge/records", 405),
    ("DELETE", "/v1/post-merge/records", 405),
    ("POST", "/v1/post-merge/records/", 404),
    ("POST", "/v1/post-merge/records/1", 404),
    ("DELETE", "/v1/post-merge/records/1", 404),
    ("POST", "/v1/post-merge/recordsx", 404),
    ("POST", "/v1/post-merge/records/%2e%2e/clean-merges", 404),
    ("POST", "/V1/post-merge/records", 404),
    # The other route of Session KV under /v1/post-merge, and the prefix itself.
    ("GET", "/v1/post-merge/clean-merges", 404),
    ("POST", "/v1/post-merge/clean-merges", 404),
    ("GET", "/v1/post-merge", 404),
    ("POST", "/v1/post-merge", 404),
    ("POST", "/v1/post-merge/", 404),
    ("POST", "/v1/proposals/opened", 404),
    # A finding id in a findings route: PATCH alone.
    ("POST", "/v1/findings/records", 405),
)
EVENTS_QUERY = "since=2027-01-01+21%3A00%3A00&since_id=40&limit=500"
# Requests to the events family that the allowlist refuses, with the status. None is forwarded.
EVENTS_REFUSED = (
    ("POST", "/v1/events", 405),
    ("PUT", "/v1/events", 405),
    ("PATCH", "/v1/events", 405),
    ("DELETE", "/v1/events", 405),
    ("GET", "/v1/events/", 404),
    ("GET", "/v1/events/1", 404),
    ("GET", "/v1/events/ranked", 404),
    ("GET", "/v1/eventsx", 404),
    ("GET", "/v1/events/%2e%2e/board", 404),
    ("GET", "/V1/events", 404),
    ("GET", "/v1/intercepted-events", 404),
    # A finding id in a findings route: PATCH alone.
    ("GET", "/v1/findings/events", 405),
)
FINDING = "gke-node-pool-autoupgrade.acme.prod-1"
# Each admitted request: the method, the path, the query (or ""), and a body (or None).
ADMITTED = (
    ("POST", "/v1/findings", "", b'{"findings": []}'),
    ("GET", "/v1/findings", "cluster=prod-1&state=surfaced&severity=high&limit=5&project=acme&check_prefix=gke-", None),
    ("GET", "/v1/findings/ranked", "", None),
    ("GET", "/v1/findings/additions", "day=2027-01-01", None),
    ("POST", "/v1/findings/expire-snoozes", "", None),
    ("POST", f"/v1/findings/{FINDING}/surfaced", "", b'{"chat_id": "c"}'),
    ("POST", f"/v1/findings/{FINDING}/verified", "", b'{"outcome": "resolved"}'),
    ("PATCH", f"/v1/findings/{FINDING}", "", b'{"state": "dismissed"}'),
    ("GET", "/v1/findings/publication/nudge", "", None),
    ("PUT", "/v1/findings/publication/nudge", "", b'{"last_run": "r"}'),
)
# Requests the allowlist refuses, with the status. None is forwarded.
REFUSED = (
    ("GET", "/v1/board", 404),
    ("POST", "/v1/board/actions", 404),
    ("GET", "/v1/sessions", 404),
    ("GET", "/healthz", 404),
    ("GET", "/", 404),
    ("GET", "/v1/findingsx", 404),
    ("GET", "/v1/findings/", 404),
    ("GET", "/v1/findings//ranked", 404),
    ("GET", "/v1/findings/ranked/", 404),
    ("POST", f"/v1/findings/{FINDING}/surfaced/more", 404),
    ("POST", f"/v1/findings/{FINDING}/unknown", 404),
    ("GET", "/v1/findings/publication/nudge/more", 404),
    ("PATCH", "/v1/findings/UPPER", 404),
    ("PATCH", "/v1/findings/..", 404),
    ("PATCH", "/v1/findings/%2e%2e", 404),
    ("POST", "/v1/findings/a%2Fb/surfaced", 404),
    ("GET", "/v1/findings/..%2Fboard", 404),
    ("GET", "/v1/findings/../board", 404),
    ("GET", "/V1/findings", 404),
    ("DELETE", "/v1/findings", 405),
    ("PUT", "/v1/findings", 405),
    ("POST", "/v1/findings/ranked", 405),
    ("GET", f"/v1/findings/{FINDING}", 405),
    ("DELETE", f"/v1/findings/{FINDING}", 405),
    ("GET", f"/v1/findings/{FINDING}/surfaced", 405),
    ("POST", "/v1/findings/publication/nudge", 405),
    ("DELETE", "/v1/findings/publication/nudge", 405),
)
SESSION_KV_SOURCE = Path(__file__).resolve().parent / "session_kv_server.py"
SESSION_KV_ROUTE_RE = re.compile(r'^@app\.(get|post|put|patch|delete)\("(/v1/findings[^"]*)"', re.MULTILINE)
SESSION_KV_EVENTS_ROUTE_RE = re.compile(r'^@app\.(get|post|put|patch|delete)\("(/v1/events(?:[/?][^"]*)?)"', re.MULTILINE)
SESSION_KV_POST_MERGE_ROUTE_RE = re.compile(r'^@app\.(get|post|put|patch|delete)\("(/v1/post-merge(?:[/?][^"]*)?)"', re.MULTILINE)
# The parameters of the two read handlers of Session KV that take filters, as its source declares them.
SESSION_KV_HANDLER_RE = r"^def %s\((.*?)\) ->"
PARAMETER_NAME_RE = re.compile(r"(\w+):")
# Raw request paths, as the server hands them over: the test client rewrites some of them before it sends.
RAW_REFUSED = (
    b"/v1/findings/..",
    b"/v1/findings/../board",
    b"/v1/findings/./ranked",
    b"/v1/findings/%2e%2e/board",
    b"/v1/findings/a%2Fb",
    b"/v1/findings/ranked%00",
    b"/v1/findings/a b",
    b"/v1/findings/\xc3\xa9",
    b"/v1/findings//",
    b"//v1/findings",
    b"/v1/board",
)


class ListenerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.key = RSAKey("k1")
        env = {
            listener.ALLOWED_SUBJECT_ENV: BROKER,
            listener.ALLOWED_POD_PREFIX_ENV: POD_PREFIX,
            listener.LISTENER_KEY_ENV: FINDINGS_KEY,
            listener.LISTENER_EVENTS_KEY_ENV: EVENTS_KEY,
            listener.LISTENER_RECORD_INSERT_KEY_ENV: RECORD_INSERT_KEY,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.forwards: list[tuple[str, str, bytes, str]] = []
        self.answer = (200, b'{"ok": true}')
        self.verifier = store.TokenVerifier(fetch=lambda: (ISSUER, [self.key.jwk()]))
        self.client = TestClient(listener.create_app(self.verifier, forward=self.forward))
        self.token = mint(self.key, aud=[listener.AUDIENCE])

    def forward(self, method: str, target: str, body: bytes, findings_api_key: str) -> tuple[int, bytes]:
        self.forwards.append((method, target, body, findings_api_key))
        return self.answer

    def call(self, method: str, path: str, body: bytes | None = None, token: str | None = "default", headers=None):
        headers = dict(headers or {})
        if token == "default":
            token = self.token
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.request(method, path, content=body, headers=headers)


class AllowlistTests(ListenerTestCase):
    def test_each_of_the_ten_routes_is_forwarded_with_the_findings_key(self) -> None:
        for method, path, query, body in ADMITTED:
            with self.subTest(method=method, path=path):
                self.forwards.clear()
                response = self.call(method, path + ("?" + query if query else ""), body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, b'{"ok": true}')
                self.assertEqual(
                    self.forwards, [(method, path + ("?" + query if query else ""), body or b"", FINDINGS_KEY)]
                )

    def test_the_allowlist_is_the_findings_routes_of_session_kv(self) -> None:
        declared = set()
        for verb, path in SESSION_KV_ROUTE_RE.findall(SESSION_KV_SOURCE.read_text(encoding="utf-8")):
            rest = path[len(listener.FINDINGS_PREFIX):]
            segments = tuple(None if part.startswith("{") else part for part in rest.split("/")[1:])
            declared.add((verb.upper(), segments))
        self.assertEqual(len(declared), 10)
        self.assertEqual({(route.method, route.segments) for route in listener.ROUTES}, declared)

    def test_each_other_method_and_path_is_refused_before_a_forward(self) -> None:
        for method, path, status in REFUSED:
            with self.subTest(method=method, path=path):
                response = self.call(method, path, b"{}")
                self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(self.forwards, [])

    def test_a_raw_path_off_the_allowlist_matches_no_route(self) -> None:
        for method in ("GET", "POST", "PATCH", "PUT"):
            for raw_path in RAW_REFUSED:
                with self.subTest(method=method, raw_path=raw_path):
                    with self.assertRaises(store.Refused) as refused:
                        listener.match_route(method, raw_path)
                    self.assertIn(refused.exception.status, (404, 405))
        self.assertEqual(listener.match_route("GET", b"/v1/findings/ranked")[1], "/v1/findings/ranked")

    def test_a_segment_has_the_form_of_a_finding_id(self) -> None:
        self.assertEqual(listener.SEGMENT_RE.pattern, findings_queue.FINDING_ID_RE.pattern)

    def test_the_query_names_are_the_parameters_of_the_two_read_handlers(self) -> None:
        source = SESSION_KV_SOURCE.read_text(encoding="utf-8")
        for handler, segments in (("get_findings", ()), ("get_finding_additions", ("additions",))):
            with self.subTest(handler=handler):
                declared = re.search(SESSION_KV_HANDLER_RE % handler, source, re.MULTILINE | re.DOTALL)
                self.assertIsNotNone(declared)
                (route,) = [r for r in listener.ROUTES if r.method == "GET" and r.segments == segments]
                self.assertEqual(set(route.query), set(PARAMETER_NAME_RE.findall(declared.group(1))))
        self.assertEqual([r.segments for r in listener.ROUTES if r.query], [(), ("additions",)])

    def test_the_events_read_is_forwarded_with_the_events_key_alone(self) -> None:
        response = self.call("GET", "/v1/events?" + EVENTS_QUERY)
        self.assertEqual((response.status_code, response.content), (200, b'{"ok": true}'))
        self.assertEqual(self.forwards, [("GET", "/v1/events?" + EVENTS_QUERY, b"", EVENTS_KEY)])
        self.assertNotEqual(EVENTS_KEY, FINDINGS_KEY)

    def test_each_findings_route_is_forwarded_without_the_events_key(self) -> None:
        for method, path, query, body in ADMITTED:
            self.call(method, path + ("?" + query if query else ""), body)
        self.assertEqual(len(self.forwards), len(ADMITTED))
        self.assertEqual({forwarded[3] for forwarded in self.forwards}, {FINDINGS_KEY})

    def test_each_other_method_and_path_of_the_events_family_is_refused_before_a_forward(self) -> None:
        for method, path, status in EVENTS_REFUSED:
            with self.subTest(method=method, path=path):
                response = self.call(method, path + "?" + EVENTS_QUERY, b"{}")
                self.assertEqual(response.status_code, status, response.text)
        for raw_path in (b"/v1/events/..", b"/v1/events/../findings", b"//v1/events", b"/v1/events%00", b"/v1/events/"):
            with self.subTest(raw_path=raw_path), self.assertRaises(store.Refused):
                listener.match_route("GET", raw_path)
        self.assertEqual(self.forwards, [])

    def test_the_events_allowlist_is_the_events_read_of_session_kv(self) -> None:
        source = SESSION_KV_SOURCE.read_text(encoding="utf-8")
        self.assertEqual(SESSION_KV_EVENTS_ROUTE_RE.findall(source), [("get", "/v1/events")])
        self.assertEqual(listener.EVENTS_ROUTES, (listener.Route("GET", (), query=("since", "since_id", "limit")),))
        declared = re.search(SESSION_KV_HANDLER_RE % "list_events", source, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(declared)
        self.assertEqual(set(listener.EVENTS_ROUTES[0].query), set(PARAMETER_NAME_RE.findall(declared.group(1))))
        self.assertEqual(listener.FAMILIES, (listener.FINDINGS, listener.EVENTS, listener.RECORD_INSERT))
        self.assertIs(listener.FINDINGS.routes, listener.ROUTES)

    def test_the_record_insert_is_forwarded_with_the_record_insert_key_alone(self) -> None:
        response = self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
        self.assertEqual((response.status_code, response.content), (200, b'{"ok": true}'))
        self.assertEqual(self.forwards, [("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY, RECORD_INSERT_KEY)])
        self.assertNotIn(RECORD_INSERT_KEY, (FINDINGS_KEY, EVENTS_KEY))

    def test_each_other_route_is_forwarded_without_the_record_insert_key(self) -> None:
        for method, path, query, body in ADMITTED:
            self.call(method, path + ("?" + query if query else ""), body)
        self.call("GET", "/v1/events?" + EVENTS_QUERY)
        self.assertEqual(len(self.forwards), len(ADMITTED) + 1)
        self.assertEqual({forwarded[3] for forwarded in self.forwards}, {FINDINGS_KEY, EVENTS_KEY})

    def test_each_other_method_and_path_of_the_record_insert_family_is_refused_before_a_forward(self) -> None:
        for method, path, status in RECORD_INSERT_REFUSED:
            with self.subTest(method=method, path=path):
                response = self.call(method, path, RECORD_INSERT_BODY)
                self.assertEqual(response.status_code, status, response.text)
        for raw_path in (
            b"/v1/post-merge/records/..",
            b"/v1/post-merge/records/../clean-merges",
            b"//v1/post-merge/records",
            b"/v1/post-merge/records%00",
            b"/v1/post-merge/records/",
            b"/v1/post-merge/clean-merges",
            b"/v1/post-merge/./records",
        ):
            with self.subTest(raw_path=raw_path), self.assertRaises(store.Refused):
                listener.match_route("POST", raw_path)
        self.assertEqual(self.forwards, [])

    def test_the_record_insert_allowlist_is_the_record_insert_of_session_kv(self) -> None:
        source = SESSION_KV_SOURCE.read_text(encoding="utf-8")
        declared = SESSION_KV_POST_MERGE_ROUTE_RE.findall(source)
        self.assertEqual(sorted(declared), [("get", "/v1/post-merge/clean-merges"), ("post", "/v1/post-merge/records")])
        self.assertEqual(listener.RECORD_INSERT_PREFIX, "/v1/post-merge/records")
        self.assertEqual(listener.RECORD_INSERT_ROUTES, (listener.Route("POST", (), body=True),))
        self.assertEqual(listener.RECORD_INSERT_ROUTES[0].query, ())
        self.assertIs(listener.RECORD_INSERT.routes, listener.RECORD_INSERT_ROUTES)
        self.assertEqual(
            [family.prefix for family in listener.FAMILIES], ["/v1/findings", "/v1/events", "/v1/post-merge/records"]
        )

    def test_the_record_insert_takes_no_query(self) -> None:
        for query in ("track_risk=true", "url=x", "x"):
            with self.subTest(query=query):
                self.assertEqual(self.call("POST", RECORD_INSERT_PATH + "?" + query, RECORD_INSERT_BODY).status_code, 400)
        self.assertEqual(self.forwards, [])

    def test_a_route_without_a_body_forwards_none(self) -> None:
        self.call("POST", "/v1/findings/expire-snoozes", b'{"ignored": true}')
        self.call("GET", "/v1/findings/ranked", b'{"ignored": true}')
        self.assertEqual([forwarded[2] for forwarded in self.forwards], [b"", b""])


class QueryTests(ListenerTestCase):
    def test_the_query_is_rebuilt_from_the_parameters_the_route_takes(self) -> None:
        response = self.call("GET", "/v1/findings?cluster=a%20b&limit=5")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.forwards[0][1], "/v1/findings?cluster=a+b&limit=5")

    def test_a_query_the_route_does_not_take_is_refused(self) -> None:
        for path in (
            "/v1/findings?unknown=1",
            "/v1/findings?limit=1&limit=2",
            "/v1/findings/ranked?cluster=a",
            "/v1/findings/additions?day=2027-01-01&cluster=a",
            "/v1/findings/publication/nudge?x=1",
            "/v1/findings?cluster",
            "/v1/findings?cluster=" + "a" * listener.QUERY_MAX_BYTES,
        ):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path).status_code, 400)
        self.assertEqual(self.call("POST", "/v1/findings?cluster=a", b"{}").status_code, 400)
        self.assertEqual(self.forwards, [])

    def test_a_query_the_events_read_does_not_take_is_refused(self) -> None:
        for query in (
            "since=x&cluster=a",
            "since=x&since=y",
            "since=x&limit=1&limit=2",
            "since=x&state=surfaced",
            "since",
            "since=" + "a" * listener.QUERY_MAX_BYTES,
        ):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", "/v1/events?" + query).status_code, 400)
        self.assertEqual(self.forwards, [])
        # What the parameters say is Session KV's to judge: the listener only rebuilds the query.
        self.assertEqual(self.call("GET", "/v1/events?since=x").status_code, 200)
        self.assertEqual(self.call("GET", "/v1/events").status_code, 200)
        self.assertEqual([forwarded[1] for forwarded in self.forwards], ["/v1/events?since=x", "/v1/events"])


class CallerTests(ListenerTestCase):
    def test_a_request_with_no_token_is_refused_whatever_the_path(self) -> None:
        for method, path in (
            ("GET", "/v1/findings/ranked"), ("GET", "/v1/board"), ("DELETE", "/v1/findings"), ("GET", "/v1/events?since=x"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, token=None).status_code, 401)
        self.assertEqual(self.forwards, [])

    def test_the_record_insert_has_the_caller_check_of_each_other_route(self) -> None:
        other_subject = mint(self.key, aud=[listener.AUDIENCE], sub="system:serviceaccount:agents:other")
        exec_tier_pod = {"kubernetes.io": {"pod": {"name": POD_PREFIX + "exec-tier-7d9f8c6b5-x2k4q"}}}
        other_pod = mint(self.key, aud=[listener.AUDIENCE], **exec_tier_pod)
        for name, token, status in (
            ("no token", None, 401),
            ("the audience of the report store", mint(self.key), 401),
            ("another subject", other_subject, 403),
            ("another pod", other_pod, 403),
        ):
            with self.subTest(token=name):
                self.assertEqual(self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY, token=token).status_code, status)
        self.assertEqual(self.forwards, [])

    def test_a_token_of_the_report_store_audience_is_refused(self) -> None:
        response = self.call("GET", "/v1/findings/ranked", token=mint(self.key))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "wrong audience"})
        self.assertEqual(self.forwards, [])

    def test_a_token_of_this_audience_does_not_pass_the_report_store(self) -> None:
        env = {store.ALLOWED_SUBJECT_ENV: BROKER, store.ALLOWED_POD_PREFIX_ENV: POD_PREFIX}
        with mock.patch.dict(os.environ, env), self.assertRaises(store.AuthRefused) as refused:
            self.verifier.verify(f"Bearer {self.token}")
        self.assertEqual((refused.exception.status, refused.exception.reason), (401, "wrong audience"))

    def test_another_subject_or_pod_is_refused(self) -> None:
        other_subject = mint(self.key, aud=[listener.AUDIENCE], sub="system:serviceaccount:agents:other")
        exec_tier_pod = {"kubernetes.io": {"pod": {"name": POD_PREFIX + "exec-tier-7d9f8c6b5-x2k4q"}}}
        other_pod = mint(self.key, aud=[listener.AUDIENCE], **exec_tier_pod)
        for token in (other_subject, other_pod):
            self.assertEqual(self.call("GET", "/v1/findings/ranked", token=token).status_code, 403)
            self.assertEqual(self.call("GET", "/v1/events?since=x", token=token).status_code, 403)
        self.assertEqual(self.call("GET", "/v1/events?since=x", token=mint(self.key)).status_code, 401)
        self.assertEqual(self.forwards, [])

    def test_an_unset_subject_or_prefix_refuses_every_token(self) -> None:
        for name in (listener.ALLOWED_SUBJECT_ENV, listener.ALLOWED_POD_PREFIX_ENV):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}):
                self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 403)
        self.assertEqual(self.forwards, [])

    def test_the_report_store_names_do_not_set_this_listener(self) -> None:
        env = {
            listener.ALLOWED_SUBJECT_ENV: "",
            listener.ALLOWED_POD_PREFIX_ENV: "",
            store.ALLOWED_SUBJECT_ENV: BROKER,
            store.ALLOWED_POD_PREFIX_ENV: POD_PREFIX,
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 403)


class KeyTests(ListenerTestCase):
    def test_the_key_name_is_the_name_the_start_sets(self) -> None:
        self.assertEqual(listener.LISTENER_KEY_ENV, findings_key.LISTENER_KEY_ENV)

    def test_a_listener_with_no_key_forwards_nothing(self) -> None:
        for value in ("", "   "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {listener.LISTENER_KEY_ENV: value}):
                self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 503)
        self.assertEqual(self.forwards, [])

    def test_the_events_key_name_is_the_name_the_start_sets(self) -> None:
        self.assertEqual(listener.LISTENER_EVENTS_KEY_ENV, findings_key.LISTENER_EVENTS_KEY_ENV)

    def test_a_listener_with_no_events_key_forwards_no_events_read_and_still_the_findings_routes(self) -> None:
        with mock.patch.dict(os.environ, {listener.LISTENER_EVENTS_KEY_ENV: ""}):
            response = self.call("GET", "/v1/events?since=x")
            self.assertEqual((response.status_code, response.json()), (503, {"error": "the listener has no events key"}))
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 200)
        self.assertEqual(self.forwards, [("GET", "/v1/findings/ranked", b"", FINDINGS_KEY)])

    def test_a_listener_with_no_findings_key_forwards_the_events_read_with_the_events_key(self) -> None:
        with mock.patch.dict(os.environ, {listener.LISTENER_KEY_ENV: ""}):
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 503)
            self.assertEqual(self.call("GET", "/v1/events?since=x").status_code, 200)
        self.assertEqual(self.forwards, [("GET", "/v1/events?since=x", b"", EVENTS_KEY)])

    def test_the_record_insert_key_name_is_the_name_the_start_sets(self) -> None:
        self.assertEqual(listener.LISTENER_RECORD_INSERT_KEY_ENV, findings_key.LISTENER_RECORD_INSERT_KEY_ENV)

    def test_a_listener_with_no_record_insert_key_forwards_no_record_insert_and_still_the_other_routes(self) -> None:
        for value in ("", "   "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {listener.LISTENER_RECORD_INSERT_KEY_ENV: value}):
                response = self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
                self.assertEqual(
                    (response.status_code, response.json()), (503, {"error": "the listener has no record insert key"})
                )
        self.assertEqual(self.forwards, [])
        with mock.patch.dict(os.environ, {listener.LISTENER_RECORD_INSERT_KEY_ENV: ""}):
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 200)
            self.assertEqual(self.call("GET", "/v1/events?since=x").status_code, 200)
        self.assertEqual([forwarded[3] for forwarded in self.forwards], [FINDINGS_KEY, EVENTS_KEY])

    def test_a_listener_with_no_other_key_forwards_the_record_insert_with_the_record_insert_key(self) -> None:
        with mock.patch.dict(os.environ, {listener.LISTENER_KEY_ENV: "", listener.LISTENER_EVENTS_KEY_ENV: ""}):
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 503)
            self.assertEqual(self.call("GET", "/v1/events?since=x").status_code, 503)
            self.assertEqual(self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY).status_code, 200)
        self.assertEqual(self.forwards, [("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY, RECORD_INSERT_KEY)])

    def test_the_session_kv_key_in_the_environment_is_not_sent_with_the_record_insert(self) -> None:
        with mock.patch.dict(os.environ, {findings_key.SESSION_KV_AUTH_ENV: "the-session-kv-key"}):
            self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
        self.assertEqual([forwarded[3] for forwarded in self.forwards], [RECORD_INSERT_KEY])

    def test_the_record_insert_log_line_holds_no_key_and_no_body(self) -> None:
        with self.assertLogs(listener.LOGGER, level="INFO") as logs:
            self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
        text = "\n".join(logs.output)
        self.assertIn("POST /v1/post-merge/records -> 200 subject=" + BROKER, text)
        for kept_out in (RECORD_INSERT_KEY, FINDINGS_KEY, EVENTS_KEY, self.token, "no-pdb.prod.shop"):
            self.assertNotIn(kept_out, text)

    def test_the_session_kv_key_in_the_environment_is_not_sent(self) -> None:
        with mock.patch.dict(os.environ, {findings_key.SESSION_KV_AUTH_ENV: "the-session-kv-key"}):
            self.call("GET", "/v1/findings/ranked")
            self.call("GET", "/v1/events?since=x")
        self.assertEqual([forwarded[3] for forwarded in self.forwards], [FINDINGS_KEY, EVENTS_KEY])

    def test_the_log_line_holds_no_key_and_no_token(self) -> None:
        with self.assertLogs(listener.LOGGER, level="INFO") as logs:
            self.call("GET", "/v1/findings/ranked")
            self.call("GET", "/v1/board")
        text = "\n".join(logs.output)
        self.assertIn("GET /v1/findings/ranked -> 200 subject=" + BROKER, text)
        self.assertIn("GET /v1/board -> 404", text)
        self.assertNotIn(FINDINGS_KEY, text)
        self.assertNotIn(self.token, text)

    def test_the_events_log_line_holds_no_key(self) -> None:
        with self.assertLogs(listener.LOGGER, level="INFO") as logs:
            self.call("GET", "/v1/events?since=x")
        text = "\n".join(logs.output)
        self.assertIn("GET /v1/events -> 200 subject=" + BROKER, text)
        self.assertNotIn(EVENTS_KEY, text)
        self.assertNotIn(FINDINGS_KEY, text)


class AnswerTests(ListenerTestCase):
    def test_the_status_and_the_body_of_session_kv_go_back(self) -> None:
        for status in (200, 400, 404, 409, 422, 500, 503):
            with self.subTest(status=status):
                self.answer = (status, b'{"detail": "d"}')
                response = self.call("PATCH", f"/v1/findings/{FINDING}", b"{}")
                self.assertEqual((response.status_code, response.content), (status, b'{"detail": "d"}'))

    def test_a_key_refusal_of_session_kv_is_a_502_and_one_forward(self) -> None:
        self.answer = (listener.SESSION_KV_KEY_REFUSED, b'{"detail": "invalid or missing API key"}')
        response = self.call("GET", "/v1/findings/ranked")
        self.assertEqual((listener.SESSION_KV_KEY_REFUSED, response.status_code), (401, 502))
        self.assertNotIn(b"invalid or missing", response.content)
        self.assertEqual(len(self.forwards), 1)

    def test_a_key_refusal_of_the_events_read_is_a_502_and_one_forward(self) -> None:
        self.answer = (listener.SESSION_KV_KEY_REFUSED, b'{"detail": "invalid or missing API key"}')
        response = self.call("GET", "/v1/events?since=x")
        self.assertEqual((response.status_code, response.json()), (502, {"error": "Session KV refused the events key (401)"}))
        self.assertEqual(len(self.forwards), 1)

    def test_the_answers_of_the_events_read_go_back_as_they_are(self) -> None:
        # 400 for a since Session KV refuses, 404 from a Session KV of a release without the route.
        for status in (200, 400, 404, 503):
            with self.subTest(status=status):
                self.answer = (status, b'{"detail": "d"}')
                response = self.call("GET", "/v1/events?since=x")
                self.assertEqual((response.status_code, response.content), (status, b'{"detail": "d"}'))
        with mock.patch.object(listener, "ANSWER_MAX_BYTES", 8):
            self.answer = (200, b"123456789")
            self.assertEqual(self.call("GET", "/v1/events?since=x").status_code, 502)

    def test_a_key_refusal_of_the_record_insert_is_a_502_and_one_forward(self) -> None:
        self.answer = (listener.SESSION_KV_KEY_REFUSED, b'{"detail": "invalid or missing API key"}')
        response = self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
        self.assertEqual(
            (response.status_code, response.json()), (502, {"error": "Session KV refused the record insert key (401)"})
        )
        self.assertEqual(len(self.forwards), 1)

    def test_the_answers_of_the_record_insert_go_back_as_they_are(self) -> None:
        # 200 for a first record and for a second one of the same url, 400 for a body Session KV refuses.
        for status, answer in ((200, b'{"recorded": true}'), (200, b'{"recorded": false}'), (400, b'{"detail": "d"}'), (503, b"{}")):
            with self.subTest(status=status, answer=answer):
                self.answer = (status, answer)
                response = self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY)
                self.assertEqual((response.status_code, response.content), (status, answer))

    def test_a_record_insert_body_over_the_cap_is_refused_before_a_forward(self) -> None:
        with mock.patch.object(listener, "BODY_MAX_BYTES", 8):
            self.assertEqual(self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY).status_code, 413)
        self.assertEqual(self.forwards, [])

    def test_a_busy_findings_queue_goes_back_as_the_503_it_is(self) -> None:
        self.answer = (503, b'{"detail": "the findings queue is busy: database is locked"}')
        response = self.call("POST", "/v1/findings", b'{"findings": []}')
        self.assertEqual((response.status_code, response.content), self.answer)
        self.assertEqual(len(self.forwards), 1)

    def test_a_redirect_or_an_answer_over_the_cap_is_a_502(self) -> None:
        self.answer = (307, b"")
        self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 502)
        with mock.patch.object(listener, "ANSWER_MAX_BYTES", 8):
            self.answer = (200, b"123456789")
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 502)

    def test_a_body_over_the_cap_is_refused_before_a_forward(self) -> None:
        with mock.patch.object(listener, "BODY_MAX_BYTES", 8):
            self.assertEqual(self.call("POST", "/v1/findings", b"123456789").status_code, 413)
        self.assertEqual(self.forwards, [])


class FakeSessionKV:
    """A stand-in for Session KV on loopback that records each request."""

    def __init__(self, status: int = 200, location: str | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append((self.command, self.path, dict(self.headers.items()), self.rfile.read(length)))
                data = b'{"from": "session-kv"}'
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = _answer  # noqa: N815

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ForwardTests(ListenerTestCase):
    """The real forward, against a stand-in for Session KV."""

    def serve(self, **kwargs) -> FakeSessionKV:
        fake = FakeSessionKV(**kwargs)
        self.addCleanup(fake.stop)
        patcher = mock.patch.object(listener, "SESSION_KV_URL", fake.url)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(listener.create_app(self.verifier))
        return fake

    def test_the_forward_carries_its_own_headers_and_the_body(self) -> None:
        fake = self.serve()
        caller_headers = {"X-Api-Key": "from-the-caller", "Cookie": "a=b", "X-Forwarded-For": "10.0.0.1", "Content-Type": "text/plain"}
        response = self.call("PATCH", f"/v1/findings/{FINDING}", b'{"state": "dismissed"}', headers=caller_headers)
        self.assertEqual((response.status_code, response.content), (200, b'{"from": "session-kv"}'))
        ((method, path, headers, body),) = fake.requests
        self.assertEqual((method, path, body), ("PATCH", f"/v1/findings/{FINDING}", b'{"state": "dismissed"}'))
        self.assertEqual(headers["Authorization"], f"Bearer {FINDINGS_KEY}")
        self.assertEqual(headers["Content-Type"], listener.JSON_MEDIA_TYPE)
        lowered = {name.lower() for name in headers}
        self.assertLessEqual(lowered, {"authorization", "accept", "content-type", "content-length", "host", "user-agent", "accept-encoding", "connection"})
        self.assertNotIn(self.token, json.dumps(headers))

    def test_the_events_forward_carries_the_events_key_and_no_body(self) -> None:
        fake = self.serve()
        response = self.call("GET", "/v1/events?" + EVENTS_QUERY, b'{"ignored": true}', headers={"X-Api-Key": "from-the-caller"})
        self.assertEqual((response.status_code, response.content), (200, b'{"from": "session-kv"}'))
        ((method, path, headers, body),) = fake.requests
        self.assertEqual((method, path, body), ("GET", "/v1/events?" + EVENTS_QUERY, b""))
        self.assertEqual(headers["Authorization"], f"Bearer {EVENTS_KEY}")
        self.assertNotIn("X-Api-Key", headers)
        self.assertNotIn(FINDINGS_KEY, json.dumps(headers))

    def test_the_record_insert_forward_carries_the_record_insert_key_and_the_body(self) -> None:
        fake = self.serve()
        caller_headers = {"X-Api-Key": "from-the-caller", "Content-Type": "text/plain"}
        response = self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY, headers=caller_headers)
        self.assertEqual((response.status_code, response.content), (200, b'{"from": "session-kv"}'))
        ((method, path, headers, body),) = fake.requests
        self.assertEqual((method, path, body), ("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY))
        self.assertEqual(headers["Authorization"], f"Bearer {RECORD_INSERT_KEY}")
        self.assertEqual(headers["Content-Type"], listener.JSON_MEDIA_TYPE)
        self.assertNotIn("X-Api-Key", headers)
        for kept_out in (FINDINGS_KEY, EVENTS_KEY, self.token):
            self.assertNotIn(kept_out, json.dumps(headers))

    def test_a_session_kv_without_the_record_insert_check_gets_one_request_and_the_listener_answers_502(self) -> None:
        fake = self.serve(status=401)
        self.assertEqual(self.call("POST", RECORD_INSERT_PATH, RECORD_INSERT_BODY).status_code, 502)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(fake.requests[0][2]["Authorization"], f"Bearer {RECORD_INSERT_KEY}")

    def test_a_session_kv_without_the_findings_check_gets_one_request_and_the_listener_answers_502(self) -> None:
        fake = self.serve(status=401)
        self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 502)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(fake.requests[0][2]["Authorization"], f"Bearer {FINDINGS_KEY}")

    def test_a_redirect_is_not_followed(self) -> None:
        fake = self.serve(status=307, location="/v1/board")
        self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 502)
        self.assertEqual([request[1] for request in fake.requests], ["/v1/findings/ranked"])

    def test_a_proxy_of_the_environment_is_not_in_the_path(self) -> None:
        fake = self.serve()
        # no_proxy is emptied too: with 127.0.0.1 in it, the call would pass with any proxy handler.
        proxy = {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, proxy):
            self.assertEqual(self.call("GET", "/v1/findings/ranked").status_code, 200)
        self.assertEqual(len(fake.requests), 1)

    def test_session_kv_down_is_a_503(self) -> None:
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        with mock.patch.object(listener, "SESSION_KV_URL", f"http://127.0.0.1:{port}"):
            client = TestClient(listener.create_app(self.verifier))
            response = client.get("/v1/findings/ranked", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(response.status_code, 503)

    def test_an_answer_that_is_not_http_is_a_503_with_a_log_line(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)

            def answer_once() -> None:
                connection, _ = server.accept()
                with connection:
                    connection.recv(65536)
                    connection.sendall(b"this is not http\r\n\r\n")

            thread = threading.Thread(target=answer_once, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.getsockname()[1]}"
            with mock.patch.object(listener, "SESSION_KV_URL", url), self.assertLogs(listener.LOGGER, level="INFO") as logs:
                client = TestClient(listener.create_app(self.verifier))
                response = client.get("/v1/findings/ranked", headers={"Authorization": f"Bearer {self.token}"})
            # A limit, so a request that never reaches the stand-in fails below; it does not hang.
            thread.join(timeout=60)
        self.assertEqual(response.status_code, 503)
        self.assertIn("GET /v1/findings/ranked -> 503 (Session KV did not answer)", logs.output[0])


class BindTests(unittest.TestCase):
    def test_a_taken_port_is_a_loud_alert_and_an_exit(self) -> None:
        with socket.socket() as holder:
            holder.bind(("0.0.0.0", 0))
            holder.listen(1)
            with self.assertLogs(listener.LOGGER, level="ERROR") as logs, self.assertRaises(SystemExit):
                listener.bind_listener(holder.getsockname()[1])
        self.assertIn("ALERT the findings listener cannot bind port", logs.output[0])

    def test_the_port_is_not_the_report_store_port(self) -> None:
        self.assertNotEqual(listener.LISTEN_PORT, store.LISTEN_PORT)


if __name__ == "__main__":
    unittest.main()
