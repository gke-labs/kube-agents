#!/usr/bin/env python3
"""The broker's two findings write routes: who may write, the body, and the relay.

docs/designs/platform-as-profile-state-homes.md, "Who may write", "What holds
a shadow run", "What the rule cannot hold alone" and the row "The table of
streams"; questions 3 and 5. Exactly two of the six write verbs reach the
findings listener, and only for the nudge's row: the surfaced mark
(``POST /v1/findings/<id>/surfaced``) and the snooze expiry
(``POST /v1/findings/expire-snoozes``). The other four are not routed.

A fake listener records what reaches it, so each refusal can show that
nothing did. The claims are stand-ins on the nudge's pair (the golden
fixtures are on another profile), admitted by a stand-in gate; the fixtures
cover the forms the gate itself refuses.
"""

from __future__ import annotations

import dataclasses
import http.client
import inspect
import json
import os
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import credential_proxy
import findings_listener
from credential_proxy import CredentialProxyHandler
from test_audit_report_routes import CLAIMS_ONLY, REPORT, REPORT_COLLECTOR, TARGETED_SCHEDULE, RoutesTestCase
from test_credential_proxy_profile import VALID, audit_records, task_keys_of
from test_findings_read_routes import LISTENER_TOKEN

PREFIX = credential_proxy.FINDINGS_PREFIX
# The nudge's names (confirmed by the owner of its built-in row).
PROFILE = "helpers"
STREAM = "findings-morning-nudge"
CANARY = "findings-morning-nudge-canary"
PUBLISHER = "nudge"
# The read allowlist of an install that runs the nudge and its canary.
PAIRS = frozenset({(PROFILE, STREAM), (PROFILE, CANARY)})
FINDING = "finding-1"
SURFACED = f"{PREFIX}/{FINDING}/surfaced"
EXPIRE = f"{PREFIX}/expire-snoozes"
VERB_SURFACED = "surfaced"
VERB_EXPIRE = "expire-snoozes"
# The nudge's row of the table of streams, as the operator renders it.
NUDGE_ROW = {"verbs": [VERB_SURFACED, VERB_EXPIRE], "publisher": PUBLISHER, "source": "", "checkFamily": ""}
TABLE = {"version": 1, "rows": {STREAM: NUDGE_ROW}}
# What findings_nudge.py sends on a surfaced mark: the publisher alone, or the
# publisher with the class and the run of an addition.
MARK = {"publisher": PUBLISHER}
ADDITION_MARK = {"publisher": PUBLISHER, "added_class": "new", "run": "run-1"}
# The other four write verbs of the queue, by the listener's method and path.
OTHER_VERBS = (
    ("register", "POST", PREFIX),
    ("update", "PATCH", f"{PREFIX}/{FINDING}"),
    ("verification", "POST", f"{PREFIX}/{FINDING}/verified"),
    ("publisher record", "PUT", f"{PREFIX}/publication/{PUBLISHER}"),
)
# A text of the listener's answer that the broker never passes on: the answers
# are status only.
ANSWER_MARKER = "a-finding-row-never-passed-on"
ANSWER = json.dumps({"id": FINDING, "title": ANSWER_MARKER, "expired": 3}).encode()


def table_from_env(table: object) -> object:
    """The table of streams as the broker parses it from its setting; None is the setting unset. No warning is printed."""
    with mock.patch.dict(os.environ):
        os.environ.pop(credential_proxy.FINDINGS_WRITE_STREAMS_ENV, None)
        if table is not None:
            os.environ[credential_proxy.FINDINGS_WRITE_STREAMS_ENV] = table if isinstance(table, str) else json.dumps(table)
        with mock.patch.object(credential_proxy.LOGGER, "warning"):
            return credential_proxy.findings_write_streams_from_env()


class WriteListener:
    """A local listener that records every request, its body included, and answers as told."""

    def __init__(self):
        self.seen: list[dict] = []
        self.answer: tuple[int, bytes] = (200, ANSWER)
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                listener.seen.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "content_length": self.headers.get("Content-Length"),
                    "body": self.rfile.read(length) if length else b"",
                })
                status, payload = listener.answer
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_PUT = do_DELETE = do_POST = do_PATCH = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _Admits:
    """A gate that admits any token as the principal with the changes given, and a request with none as it is."""

    def __init__(self, **changes):
        self.changes = changes

    def admit(self, principal, token):
        if token is None:
            return principal
        return dataclasses.replace(principal, caller="task stand-in", **self.changes)


def _trigger(stream=STREAM, origin="builtin", name=None):
    return types.SimpleNamespace(origin=origin, stream=stream, name=f"schedule/{stream}" if name is None else name)


def _claims(profile=PROFILE, trigger="schedule", **changes):
    claims = {
        "report_only": True, "repo_read_only": False, "claims_only": False, "target": None, "profile": profile,
        "trigger": _trigger() if trigger == "schedule" else trigger, "task": "task-1", "jti": "jti-1",
    }
    claims.update(changes)
    return types.SimpleNamespace(**claims)


class WriteTestCase(RoutesTestCase):
    def setUp(self):
        super().setUp()
        for attribute in ("findings_relay", "findings_read_pairs", "findings_write_streams"):
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.listener = WriteListener()
        self.addCleanup(self.listener.close)
        token_file = self.tmp / "listener-token"
        token_file.write_text(LISTENER_TOKEN + "\n", encoding="utf-8")
        CredentialProxyHandler.findings_relay = credential_proxy.FindingsRelay(
            host="127.0.0.1", port=self.listener.server.server_port, token_file=str(token_file)
        )
        CredentialProxyHandler.findings_read_pairs = PAIRS
        CredentialProxyHandler.findings_write_streams = table_from_env(TABLE)
        self.as_nudge()
        self.addCleanup(self.assert_the_listener_token_is_not_logged)

    def as_nudge(self, **changes):
        """The stand-in gate admits the nudge's built-in run, with the changes given to its claims."""
        CredentialProxyHandler.profile_gate = _Admits(task=_claims(**changes), task_target=None)

    def write(self, path, body=None, token="stand-in"):
        if body is None:
            body = json.dumps(MARK).encode() if path.split("?", 1)[0].endswith("/surfaced") else b""
        elif not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return self.request("POST", path, token=token, body=body)

    def assert_written(self, path, status_body, forwarded):
        """The broker relayed one POST of ``path`` with the body ``forwarded`` (None: no body), and answered status only."""
        status, answer = status_body
        self.assertEqual(200, status, answer)
        self.assertNotIn(ANSWER_MARKER, json.dumps(answer), "the listener's answer came back")
        seen = self.listener.seen[-1]
        self.assertEqual(("POST", path), (seen["method"], seen["path"]))
        self.assertTrue(seen["authorization"] == f"Bearer {LISTENER_TOKEN}", "the listener saw another Authorization")
        if forwarded is None:
            self.assertEqual(b"", seen["body"])
            self.assertIn(seen["content_length"], (None, "0"))
        else:
            self.assertEqual(forwarded, json.loads(seen["body"]))

    def assert_not_written(self, status_body, status=403, rule=None, code=None):
        got, answer = status_body
        self.assertEqual(status, got, answer)
        if rule is not None:
            self.assertEqual(rule, answer.get("rule"), answer)
        if code is not None:
            self.assertEqual(code, answer.get("code"), answer)
        self.assertEqual([], self.listener.seen, "a write that was not permitted reached the listener")
        self.assertEqual([], self.store.seen, "a findings write reached the report store")

    def assert_the_listener_token_is_not_logged(self):
        self.assertNotIn(LISTENER_TOKEN, "\n".join(self.records))


class AdmittedTest(WriteTestCase):
    """The nudge's built-in run, on its pair and its row, writes by each verb of its row."""

    def test_the_nudges_run_marks_a_finding_surfaced(self):
        # Rule: G2. The body is built again from publisher, added_class and run.
        for body in (MARK, ADDITION_MARK):
            with self.subTest(body=body):
                self.assert_written(SURFACED, self.write(SURFACED, body), forwarded=body)
        self.assertEqual(2, len(self.listener.seen))

    def test_the_body_of_a_mark_is_built_again(self):
        # The same fields in another order and spacing reach the listener as
        # one JSON object of the allowed fields.
        raw = b'{ "run" : "run-1", "added_class":"new",   "publisher":"nudge" }'
        self.assert_written(SURFACED, self.write(SURFACED, raw), forwarded=ADDITION_MARK)
        self.assertNotEqual(raw, self.listener.seen[-1]["body"])

    def test_the_nudges_run_expires_snoozes_and_sends_no_body(self):
        # Rule: G1. findings_nudge.py sends {}; an empty body passes too. The
        # broker forwards none.
        for body in (b"", b"{}"):
            with self.subTest(body=body):
                self.assert_written(EXPIRE, self.write(EXPIRE, body), forwarded=None)

    def test_the_answer_is_the_listeners_status_alone(self):
        # The status, with an empty body: no word of the broker's own that
        # reads as a success on a 4xx or a 5xx, and nothing of the listener's.
        for status in (200, 404, 400, 409, 500):
            for path in (SURFACED, EXPIRE):
                with self.subTest(status=status, path=path):
                    self.listener.answer = (status, ANSWER)
                    connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                    self.addCleanup(connection.close)
                    body = json.dumps(MARK).encode() if path == SURFACED else b""
                    connection.request("POST", path, body=body, headers={credential_proxy.TASK_CREDENTIAL_HEADER: "stand-in"})
                    response = connection.getresponse()
                    raw = response.read()
                    self.assertEqual(status, response.status, raw)
                    self.assertEqual(b"", raw)

    def test_any_finding_id_of_the_listeners_segment_form(self):
        for finding in ("a", "f-1.2_3", "0" * 100):
            path = f"{PREFIX}/{finding}/surfaced"
            with self.subTest(finding=finding[:12]):
                self.assert_written(path, self.write(path, MARK), forwarded=MARK)


class RouteTest(WriteTestCase):
    """findings.write.route: the two paths whole; the other four verbs are not routed."""

    def test_each_other_verb_is_not_routed(self):
        for name, method, path in OTHER_VERBS:
            with self.subTest(name):
                self.assertFalse(credential_proxy.findings_write_permits(method, path))
                # A report credential is held at the gate; a caller with no
                # task gets the answer of an unknown route (a POST) or of a
                # method the broker does not serve.
                status, answer = self.request(method, path, token="stand-in", body=b"{}")
                self.assertIn(status, (403, 404, 501), answer)
                if status == 403:
                    self.assertEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, answer.get("rule"), answer)
                status, answer = self.request(method, path, token=None, body=b"{}")
                if method == "POST":
                    self.assertEqual((404, {"status": "not_found"}), (status, answer))
                else:
                    self.assertEqual(501, status, answer)
        self.assertEqual([], self.listener.seen)

    def test_a_path_that_is_no_write_route(self):
        for method, path in (
            ("GET", SURFACED),
            ("GET", EXPIRE),
            ("PUT", EXPIRE),
            ("POST", f"{EXPIRE}/"),
            ("POST", f"{SURFACED}/"),
            ("POST", f"{PREFIX}/{FINDING}/surfaced/more"),
            ("POST", f"{PREFIX}/a/b/surfaced"),
            ("POST", f"{PREFIX}/Upper/surfaced"),
            ("POST", f"{PREFIX}/a%2Fb/surfaced"),
            ("POST", f"{PREFIX}//surfaced"),
            ("POST", f"{PREFIX}/{'a' * 101}/surfaced"),
            ("POST", f"{PREFIX}/expire-snoozes/more"),
            ("POST", f"{PREFIX}x/expire-snoozes"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(credential_proxy.findings_write_permits(method, path))
                status, answer = self.request(method, path, token="stand-in", body=b"{}")
                self.assertNotEqual(200, status, answer)
        self.assertEqual([], self.listener.seen)

    def test_the_write_routes_are_the_listeners_two(self):
        cp = credential_proxy
        self.assertEqual(2, len(cp.FINDINGS_WRITE_ROUTES))
        self.assertTrue(all(method == "POST" for method, _ in cp.FINDINGS_WRITE_ROUTES))
        self.assertTrue(cp.findings_write_permits("POST", SURFACED))
        self.assertTrue(cp.findings_write_permits("POST", EXPIRE))
        listened = {(route.method, route.segments) for route in findings_listener.ROUTES}
        self.assertIn(("POST", ("expire-snoozes",)), listened)
        self.assertIn(("POST", (None, "surfaced")), listened)
        for route in findings_listener.ROUTES:
            if (route.method, route.segments) in {("POST", ("expire-snoozes",)), ("POST", (None, "surfaced"))}:
                continue
            path = PREFIX + "".join("/" + (segment or FINDING) for segment in route.segments)
            with self.subTest(method=route.method, path=path):
                self.assertFalse(cp.findings_write_permits(route.method, path))
        # The read list holds no write pair, and the write list no read.
        for method, path in (("POST", SURFACED), ("POST", EXPIRE)):
            self.assertFalse(cp.findings_read_permits(method, path))
        for method, pattern in cp.FINDINGS_READ_ROUTES:
            self.assertFalse(any(method == m and pattern.pattern == p.pattern for m, p in cp.FINDINGS_WRITE_ROUTES))


class RefusedTest(WriteTestCase):
    """Each condition of "Who may write" that does not hold, with its rule id; nothing reaches the listener."""

    def refused(self, rule, token="stand-in", status=403):
        for path in (SURFACED, EXPIRE):
            with self.subTest(path=path):
                self.assert_not_written(self.write(path, token=token), status=status, rule=rule)

    def test_role(self):
        # findings.write.role: the role table refuses another role first.
        self.authenticator.principal = self.shell
        for path in (SURFACED, EXPIRE):
            with self.subTest(path=path):
                self.assert_not_written(self.write(path, token=None), code="CALLER_ROLE_FORBIDDEN")
        self.assertEqual(
            credential_proxy.RULE_FINDINGS_WRITE_ROLE,
            credential_proxy.findings_write_permitted(
                credential_proxy.CALLER_ROLE_SHELL, _claims(), PAIRS, table_from_env(TABLE), VERB_SURFACED
            ),
        )

    def test_no_task_credential(self):
        # findings.write.no-task-credential
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_NO_TASK, token=None)

    def test_a_claims_only_credential(self):
        self.set_gate("read")
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_NO_TASK, token=CLAIMS_ONLY["token"])

    def test_a_task_with_a_cluster_target(self):
        # findings.write.task-target
        self.set_gate("read")
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_TASK_TARGET, token=VALID["token"])
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_TASK_TARGET, token=TARGETED_SCHEDULE["token"])

    def test_a_trigger_origin_that_is_not_builtin(self):
        # findings.write.trigger-origin
        for name, trigger in (("no trigger", None), ("a user schedule", _trigger(origin="user"))):
            with self.subTest(name):
                self.as_nudge(trigger=trigger)
                self.refused(credential_proxy.RULE_FINDINGS_WRITE_TRIGGER_ORIGIN)

    def test_a_trigger_with_no_stream_or_another_name(self):
        # findings.write.trigger-stream
        for name, trigger in (
            ("no stream", _trigger(stream="")),
            ("a bare source", _trigger(name="schedule")),
            ("an event name", _trigger(name="alerts/firing")),
            ("another stream's name", _trigger(name="schedule/other")),
        ):
            with self.subTest(name):
                self.as_nudge(trigger=trigger)
                self.refused(credential_proxy.RULE_FINDINGS_WRITE_TRIGGER_STREAM)

    def test_a_report_credential_with_an_event_trigger(self):
        # The fixture: builtin, with the name of a collector, no `schedule/<stream>`.
        self.set_gate("unattended")
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_TRIGGER_STREAM, token=REPORT_COLLECTOR["token"])

    def test_the_canary_stream_even_with_a_pair_and_a_row(self):
        # findings.write.canary: the suffix rule, whatever the table says.
        self.as_nudge(trigger=_trigger(stream=CANARY))
        CredentialProxyHandler.findings_write_streams = table_from_env(
            {"version": 1, "rows": {STREAM: NUDGE_ROW, CANARY: NUDGE_ROW}}
        )
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_CANARY)

    def test_the_canary_pair_alone_writes_nothing(self):
        # The read allowlist names only the canary's pair, and the table has
        # the nudge's row alone: the suffix rule refuses, and with no suffix
        # rule the missing row would.
        CredentialProxyHandler.findings_read_pairs = frozenset({(PROFILE, CANARY)})
        self.as_nudge(trigger=_trigger(stream=CANARY))
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_CANARY)
        with mock.patch.object(credential_proxy, "findings_queue_write_canary_refusal", return_value=None):
            self.refused(credential_proxy.RULE_FINDINGS_WRITE_NO_ROW)
        # The live stream on the canary-only list: no pair.
        self.as_nudge()
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_PAIR)

    def test_a_pair_off_the_read_allowlist(self):
        # findings.write.pair: the allowlist is CREDENTIAL_PROXY_FINDINGS_READ_PAIRS.
        for name, pairs in (
            ("another stream of the profile", frozenset({(PROFILE, "weekly-review")})),
            ("the stream on another profile", frozenset({("fleet-audit", STREAM)})),
            ("the two parts in two entries", frozenset({(PROFILE, "weekly-review"), ("fleet-audit", STREAM)})),
            ("an empty list", frozenset()),
        ):
            with self.subTest(name):
                CredentialProxyHandler.findings_read_pairs = pairs
                self.refused(credential_proxy.RULE_FINDINGS_WRITE_PAIR)
        # The report list does not count.
        self.assertNotIn(PROFILE, CredentialProxyHandler.report_profiles)

    def test_no_row_for_the_stream(self):
        # findings.write.no-row
        for name, table in (
            ("no rows", {"version": 1, "rows": {}}),
            ("a row of another stream", {"version": 1, "rows": {"weekly-review": NUDGE_ROW}}),
        ):
            with self.subTest(name):
                CredentialProxyHandler.findings_write_streams = table_from_env(table)
                self.refused(credential_proxy.RULE_FINDINGS_WRITE_NO_ROW)

    def test_a_table_the_broker_cannot_read_gives_no_write(self):
        # An absent table, an unknown version or an unknown column: no queue write.
        unknown_column = dict(NUDGE_ROW, chat_id="")
        for name, table in (
            ("the setting unset", None),
            ("the setting empty", ""),
            ("no JSON", "{"),
            ("no version", {"rows": {STREAM: NUDGE_ROW}}),
            ("an unknown version", {"version": 2, "rows": {STREAM: NUDGE_ROW}}),
            ("a version that is text", {"version": "1", "rows": {STREAM: NUDGE_ROW}}),
            ("an unknown column", {"version": 1, "rows": {STREAM: unknown_column}}),
            ("an unknown key beside the rows", {"version": 1, "rows": {STREAM: NUDGE_ROW}, "more": {}}),
            ("rows that are a list", {"version": 1, "rows": [NUDGE_ROW]}),
            ("verbs that are text", {"version": 1, "rows": {STREAM: dict(NUDGE_ROW, verbs="surfaced")}}),
        ):
            with self.subTest(name):
                CredentialProxyHandler.findings_write_streams = table_from_env(table)
                self.refused(credential_proxy.RULE_FINDINGS_WRITE_NO_ROW)

    def test_a_row_that_does_not_name_the_verb(self):
        # findings.write.verb
        for verbs, refused in (
            ([VERB_SURFACED], (EXPIRE,)),
            ([VERB_EXPIRE], (SURFACED,)),
            ([], (SURFACED, EXPIRE)),
            (["register", "update", "verified", "publication"], (SURFACED, EXPIRE)),
        ):
            with self.subTest(verbs=verbs):
                CredentialProxyHandler.findings_write_streams = table_from_env(
                    {"version": 1, "rows": {STREAM: dict(NUDGE_ROW, verbs=verbs)}}
                )
                for path in refused:
                    self.assert_not_written(self.write(path), rule=credential_proxy.RULE_FINDINGS_WRITE_VERB)

    def test_a_publisher_that_is_not_the_rows(self):
        # findings.write.publisher
        for name, body in (
            ("the first-run delivery's publisher", {"publisher": "first_report"}),
            ("no publisher", {"added_class": "new", "run": "run-1"}),
            ("an empty publisher", {"publisher": ""}),
            ("a publisher that is no text", {"publisher": ["nudge"]}),
        ):
            with self.subTest(name):
                status, answer = self.write(SURFACED, body)
                self.assert_not_written((status, answer), status=status, rule=credential_proxy.RULE_FINDINGS_WRITE_PUBLISHER)
                self.assertIn(status, (400, 403), answer)
        # A row of another publisher refuses the nudge's.
        CredentialProxyHandler.findings_write_streams = table_from_env(
            {"version": 1, "rows": {STREAM: dict(NUDGE_ROW, publisher="first_report")}}
        )
        status, answer = self.write(SURFACED, MARK)
        self.assert_not_written((status, answer), status=status, rule=credential_proxy.RULE_FINDINGS_WRITE_PUBLISHER)

    def test_a_field_of_a_mark_beyond_the_allowed_three(self):
        # findings.write.body
        for field in ("chat_id", "thread_id", "source", "state", "id", "Publisher"):
            with self.subTest(field=field):
                self.assert_not_written(
                    self.write(SURFACED, dict(MARK, **{field: "x"})), status=400,
                    rule=credential_proxy.RULE_FINDINGS_WRITE_BODY,
                )
        for name, raw in (
            ("no JSON", b"{"),
            ("a list", b'[{"publisher":"nudge"}]'),
            ("text", b'"nudge"'),
            ("no body", b""),
            ("a field twice", b'{"publisher":"nudge","publisher":"nudge"}'),
        ):
            with self.subTest(name):
                self.assert_not_written(self.write(SURFACED, raw), status=400, rule=credential_proxy.RULE_FINDINGS_WRITE_BODY)

    def test_a_mark_with_a_lone_surrogate(self):
        # A JSON escape spells a code point with no UTF-8 form: the mark cannot
        # be built again, so it is refused as a body of no form, with an answer
        # and the rule, not a fault.
        for raw in (
            b'{"publisher":"nudge","added_class":"new","run":"\\ud800"}',
            b'{"publisher":"nudge","added_class":"\\udfff","run":"r"}',
            b'{"publisher":"\\ud800"}',
        ):
            with self.subTest(raw=raw):
                self.assert_not_written(self.write(SURFACED, raw), status=400, rule=credential_proxy.RULE_FINDINGS_WRITE_BODY)

    def test_a_surfaced_mark_for_a_row_that_names_a_source(self):
        # findings.write.source: the design holds a mark to the row's source
        # through Session KV's source parameter, which the broker does not
        # forward, so a row with a source gets no mark. The expiry names no
        # finding and stays the row's.
        CredentialProxyHandler.findings_write_streams = table_from_env(
            {"version": 1, "rows": {STREAM: dict(NUDGE_ROW, source="inventory")}}
        )
        self.assert_not_written(self.write(SURFACED, MARK), rule=credential_proxy.RULE_FINDINGS_WRITE_SOURCE)
        self.assert_written(EXPIRE, self.write(EXPIRE), forwarded=None)

    def test_a_body_over_the_cap(self):
        cap = credential_proxy.FINDINGS_WRITE_BODY_MAX_BYTES
        body = dict(MARK, run="r" * cap)
        for path in (SURFACED, EXPIRE):
            with self.subTest(path=path):
                self.assert_not_written(self.write(path, body), status=413, rule=credential_proxy.RULE_FINDINGS_WRITE_BODY)

    def test_an_expiry_with_a_body_other_than_an_empty_object(self):
        for raw in (b'{"x":1}', b'{"publisher":"nudge"}', b"[]", b"null", b"0", b"{"):
            with self.subTest(raw=raw):
                self.assert_not_written(self.write(EXPIRE, raw), status=400, rule=credential_proxy.RULE_FINDINGS_WRITE_BODY)

    def test_any_query(self):
        # findings.write.query: the nudge's row names no source, so a write takes no query.
        for path in (f"{SURFACED}?source=x", f"{SURFACED}?a=1", f"{EXPIRE}?source=", f"{EXPIRE}?x=1&y=2"):
            with self.subTest(path=path):
                self.assert_not_written(self.write(path), status=400, rule=credential_proxy.RULE_FINDINGS_WRITE_QUERY)

    def test_the_rule_is_asked_ahead_of_the_body_and_the_query(self):
        # A caller with no write learns nothing of the body or query checks.
        self.assert_not_written(
            self.write(f"{SURFACED}?source=x", {"chat_id": "x"}, token=None),
            rule=credential_proxy.RULE_FINDINGS_WRITE_NO_TASK,
        )

    def test_a_namespace_credential_is_refused_at_the_gate(self):
        claims = _claims(report_only=False, target=types.SimpleNamespace(namespace="team-a"))
        CredentialProxyHandler.profile_gate = _Admits(task=claims, task_target=None, task_namespace="team-a")
        self.refused(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE)

    def test_a_repository_read_credential_is_refused_at_the_gate(self):
        CredentialProxyHandler.profile_gate = _Admits(task=_claims(report_only=False, repo_read_only=True), task_target=None)
        self.refused(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE)

    def test_the_golden_report_credential_is_not_the_nudges_pair(self):
        # The fixture's profile and stream are on no write pair of this install.
        self.set_gate("unattended")
        self.refused(credential_proxy.RULE_FINDINGS_WRITE_PAIR, token=REPORT["token"])


class RelayTest(WriteTestCase):
    def test_an_exec_pod_relays_no_write(self):
        CredentialProxyHandler.broker_role = credential_proxy.EXEC_ROLE
        for path in (SURFACED, EXPIRE):
            with self.subTest(path=path):
                status, answer = self.write(path)
                self.assertEqual((404, {"status": "not_found"}), (status, answer))
        self.assertEqual([], self.listener.seen)

    def test_no_relay(self):
        CredentialProxyHandler.findings_relay = None
        for path in (SURFACED, EXPIRE):
            with self.subTest(path=path):
                self.assert_not_written(self.write(path), status=503, code=credential_proxy.FINDINGS_LISTENER_UNCONFIGURED_CODE)


# The tier that AuditRecordTest gives the nudge's claims, and the task keys
# that the record of its write then holds (the other claims are of `_claims`).
NUDGE_TIER = "report"
NUDGE_TASK_KEYS = {
    "task": "task-1", "jti": "jti-1", "profile": PROFILE, "tier": NUDGE_TIER,
    "trigger": f"schedule/{STREAM}", "triggerOrigin": "builtin",
}


class AuditRecordTest(WriteTestCase):
    """An admitted write of each route leaves the broker's tool-execution audit record, with the task keys of its credential (#6674)."""

    def setUp(self):
        super().setUp()
        self.as_nudge(tier=NUDGE_TIER)
        self.audits = audit_records(self)

    def record_of_an_admitted_write(self, path, forwarded):
        """Send one admitted write of ``path``; the mapping of the one audit record that it leaves."""
        before = len(self.audits.pairs)
        self.assert_written(path, self.write(path), forwarded=forwarded)
        (_, audit), = self.audits.of(credential_proxy.FINDINGS_AUDIT_TOOL, since=before)
        self.assertEqual("tool_execution_audit", audit["event_type"])
        self.assertEqual(NUDGE_TASK_KEYS, task_keys_of(audit))
        self.assertNotIn("rule", audit)
        return audit

    def test_a_surfaced_mark_leaves_one_completed_record_with_the_task_keys(self):
        audit = self.record_of_an_admitted_write(SURFACED, forwarded=MARK)
        self.assertEqual(("completed", VERB_SURFACED), (audit["status"], audit["subcommand"]))

    def test_a_snooze_expiry_leaves_one_completed_record_with_the_task_keys(self):
        audit = self.record_of_an_admitted_write(EXPIRE, forwarded=None)
        self.assertEqual(("completed", VERB_EXPIRE), (audit["status"], audit["subcommand"]))


class DecisionTest(unittest.TestCase):
    """findings_write_permitted, with stand-in claims: each condition has a rule of its own."""

    def decide(self, task="nudge", role=credential_proxy.CALLER_ROLE_PROFILE, pairs=PAIRS, table=TABLE, verb=VERB_SURFACED):
        return credential_proxy.findings_write_permitted(
            role, _claims() if task == "nudge" else task, pairs, table_from_env(table), verb
        )

    def test_each_verb_of_the_nudges_row(self):
        self.assertIsNone(self.decide(verb=VERB_SURFACED))
        self.assertIsNone(self.decide(verb=VERB_EXPIRE))

    def test_each_condition_has_its_rule(self):
        cp = credential_proxy
        no_target_field = _claims()
        del no_target_field.target
        canary_row = {"version": 1, "rows": {STREAM: NUDGE_ROW, CANARY: NUDGE_ROW}}
        for name, got, rule in (
            ("the shell", self.decide(role=cp.CALLER_ROLE_SHELL), cp.RULE_FINDINGS_WRITE_ROLE),
            ("no role", self.decide(role=None), cp.RULE_FINDINGS_WRITE_ROLE),
            ("no task", self.decide(task=None), cp.RULE_FINDINGS_WRITE_NO_TASK),
            ("a target", self.decide(task=_claims(target=object())), cp.RULE_FINDINGS_WRITE_TASK_TARGET),
            ("no report credential", self.decide(task=_claims(report_only=False)), cp.RULE_FINDINGS_WRITE_TASK_TARGET),
            ("no target field", self.decide(task=no_target_field), cp.RULE_FINDINGS_WRITE_TASK_TARGET),
            ("no trigger", self.decide(task=_claims(trigger=None)), cp.RULE_FINDINGS_WRITE_TRIGGER_ORIGIN),
            ("another origin", self.decide(task=_claims(trigger=_trigger(origin="user"))), cp.RULE_FINDINGS_WRITE_TRIGGER_ORIGIN),
            ("no stream", self.decide(task=_claims(trigger=_trigger(stream=""))), cp.RULE_FINDINGS_WRITE_TRIGGER_STREAM),
            ("an event name", self.decide(task=_claims(trigger=_trigger(name="alerts/firing"))), cp.RULE_FINDINGS_WRITE_TRIGGER_STREAM),
            ("the canary", self.decide(task=_claims(trigger=_trigger(stream=CANARY)), table=canary_row), cp.RULE_FINDINGS_WRITE_CANARY),
            ("another profile", self.decide(task=_claims(profile="fleet-audit")), cp.RULE_FINDINGS_WRITE_PAIR),
            ("no pair", self.decide(pairs=frozenset()), cp.RULE_FINDINGS_WRITE_PAIR),
            ("no row", self.decide(table={"version": 1, "rows": {}}), cp.RULE_FINDINGS_WRITE_NO_ROW),
            ("no table", self.decide(table=None), cp.RULE_FINDINGS_WRITE_NO_ROW),
            ("the verb off the row", self.decide(table={"version": 1, "rows": {STREAM: dict(NUDGE_ROW, verbs=[VERB_SURFACED])}}, verb=VERB_EXPIRE), cp.RULE_FINDINGS_WRITE_VERB),
            ("a verb of no route", self.decide(verb="register"), cp.RULE_FINDINGS_WRITE_VERB),
            ("a mark for a row with a source", self.decide(table={"version": 1, "rows": {STREAM: dict(NUDGE_ROW, source="s")}}), cp.RULE_FINDINGS_WRITE_SOURCE),
        ):
            with self.subTest(name):
                self.assertEqual(rule, got)

    def test_the_canary_is_asked_ahead_of_the_pair_and_the_table(self):
        cp = credential_proxy
        canary = _claims(trigger=_trigger(stream=CANARY))
        self.assertEqual(cp.RULE_FINDINGS_WRITE_CANARY, self.decide(task=canary, pairs=frozenset(), table=None))

    def test_the_source_rule_has_its_id(self):
        self.assertEqual("findings.write.source", credential_proxy.RULE_FINDINGS_WRITE_SOURCE)
        self.assertIsNone(self.decide(table={"version": 1, "rows": {STREAM: dict(NUDGE_ROW, source="s")}}, verb=VERB_EXPIRE))

    def test_the_rule_ids_are_those_of_the_plan(self):
        cp = credential_proxy
        self.assertEqual(
            ["findings.write.route", "findings.write.role", "findings.write.no-task-credential",
             "findings.write.task-target", "findings.write.trigger-origin", "findings.write.trigger-stream",
             "findings.write.canary", "findings.write.pair", "findings.write.no-row", "findings.write.verb",
             "findings.write.publisher", "findings.write.body", "findings.write.query"],
            [cp.RULE_FINDINGS_WRITE_ROUTE, cp.RULE_FINDINGS_WRITE_ROLE, cp.RULE_FINDINGS_WRITE_NO_TASK,
             cp.RULE_FINDINGS_WRITE_TASK_TARGET, cp.RULE_FINDINGS_WRITE_TRIGGER_ORIGIN,
             cp.RULE_FINDINGS_WRITE_TRIGGER_STREAM, cp.RULE_FINDINGS_WRITE_CANARY, cp.RULE_FINDINGS_WRITE_PAIR,
             cp.RULE_FINDINGS_WRITE_NO_ROW, cp.RULE_FINDINGS_WRITE_VERB, cp.RULE_FINDINGS_WRITE_PUBLISHER,
             cp.RULE_FINDINGS_WRITE_BODY, cp.RULE_FINDINGS_WRITE_QUERY],
        )


class StreamsTableTest(unittest.TestCase):
    def test_the_names_are_those_of_the_plan(self):
        self.assertEqual("CREDENTIAL_PROXY_FINDINGS_WRITE_STREAMS", credential_proxy.FINDINGS_WRITE_STREAMS_ENV)

    def test_the_table_is_read_once_at_the_start(self):
        # No test starts serve(); its source holds the one line that gives the
        # handler the table of the environment.
        self.assertTrue(
            "CredentialProxyHandler.findings_write_streams = findings_write_streams_from_env()\n"
            in inspect.getsource(credential_proxy.serve),
            "serve() does not give the handler the table of the environment",
        )

    def test_the_shipped_empty_table_writes_nothing(self):
        # The operator ships the table with no row.
        streams = table_from_env({"version": 1, "rows": {}})
        self.assertEqual(
            credential_proxy.RULE_FINDINGS_WRITE_NO_ROW,
            credential_proxy.findings_write_permitted(credential_proxy.CALLER_ROLE_PROFILE, _claims(), PAIRS, streams, VERB_SURFACED),
        )


if __name__ == "__main__":
    unittest.main()
