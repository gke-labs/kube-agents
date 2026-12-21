#!/usr/bin/env python3
"""The broker's findings read routes: who may read, the query, and the relay.

docs/designs/platform-as-profile-state-homes.md, "How the broker holds a
read". A fake listener records what reaches it, so each refusal can show that
nothing did. Task credentials are the golden fixtures, verified by the real
ProfileTaskGate; a stand-in gate covers the forms that have no fixture.
"""

from __future__ import annotations

import base64
import dataclasses
import http.client
import inspect
import json
import os
import socket
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import credential_proxy
import findings_listener
from credential_proxy import CredentialProxyHandler
from test_audit_report_routes import CLAIMS_ONLY, REPORT, REPORT_COLLECTOR, TARGETED_SCHEDULE, RoutesTestCase
from test_credential_proxy_profile import VALID, audit_records, expected_task_keys, task_keys_of

PREFIX = credential_proxy.FINDINGS_PREFIX
PUBLISHER = "findings-nudge"
# The four read routes, each as a request that the listener takes.
READS = (
    f"{PREFIX}/ranked",
    PREFIX,
    f"{PREFIX}/additions",
    f"{PREFIX}/publication/{PUBLISHER}",
)
# The six write pairs of the queue: the broker relays none.
POST_WRITES = (
    PREFIX,
    f"{PREFIX}/expire-snoozes",
    f"{PREFIX}/finding-1/surfaced",
    f"{PREFIX}/finding-1/verified",
)
OTHER_METHOD_WRITES = (
    ("PATCH", f"{PREFIX}/finding-1"),
    ("PUT", f"{PREFIX}/publication/{PUBLISHER}"),
    ("DELETE", f"{PREFIX}/finding-1"),
)
ANSWER = json.dumps({"findings": []}).encode()
# A synthetic token of a shape credential_shapes redacts.
TOKEN_SHAPE = "ghp_" + "Z" * 36
NAMESPACE = "kubeagents-system"
LISTENER_URL = f"http://platform-agent-findings-listener.{NAMESPACE}.svc.cluster.local:8701"
# The profile and the stream of the REPORT fixture: one pair of the read allowlist.
REPORT_PROFILE = REPORT["claims"]["profile"]
REPORT_STREAM = REPORT["claims"]["trigger"]["stream"]
# The stream of the stand-in claims (_report_claims), on the profile of the fixture.
STAND_IN_STREAM = "findings-nudge"


def listener_token(audience: object, marker: str = "a") -> str:
    """A token in the form of a projected ServiceAccount token with the audience given. It is signed by nothing."""

    def part(document: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(document).encode()).decode().rstrip("=")

    return ".".join((part({"alg": "RS256"}), part({"aud": audience, "sub": "broker"}), f"signature-{marker}"))


LISTENER_TOKEN = listener_token([credential_proxy.FINDINGS_LISTENER_AUDIENCE])


def long_token(over: int) -> str:
    """A token of the listener's audience whose length is the size limit of the token file plus ``over``."""
    return LISTENER_TOKEN + "a" * (credential_proxy.FINDINGS_LISTENER_TOKEN_MAX_CHARS + over - len(LISTENER_TOKEN))


class FakeListener:
    """A local listener that records every request and answers as told."""

    def __init__(self):
        self.seen: list[dict] = []
        self.answer: tuple[int, bytes] = (200, ANSWER)
        self.delay = 0.0
        # Bytes that the Content-Length names beyond the body that is sent.
        self.length_beyond_the_body = 0
        # Seconds between two bytes of the body; 0 sends the body in one write.
        self.drip = 0.0
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                listener.seen.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "header_names": sorted(name.lower() for name in self.headers.keys()),
                })
                if listener.delay:
                    time.sleep(listener.delay)
                status, payload = listener.answer
                try:
                    self.send_response(status)
                    self.send_header("X-Listener-Other", "never-passed-on")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload) + listener.length_beyond_the_body))
                    self.end_headers()
                    if listener.drip:
                        for index in range(len(payload)):
                            self.wfile.write(payload[index : index + 1])
                            self.wfile.flush()
                            time.sleep(listener.drip)
                    else:
                        self.wfile.write(payload)
                except OSError:
                    pass

            do_GET = do_PUT = do_DELETE = do_POST = do_PATCH = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _Admits:
    """A gate that admits any token as the principal with the changes given: for a form with no fixture."""

    def __init__(self, **changes):
        self.changes = changes

    def admit(self, principal, token):
        return dataclasses.replace(principal, caller="task stand-in", **self.changes)


def _schedule_trigger(stream=STAND_IN_STREAM, origin="builtin", name=None):
    return types.SimpleNamespace(origin=origin, stream=stream, name=f"schedule/{stream}" if name is None else name)


def _report_claims(profile=REPORT_PROFILE, trigger="schedule", **changes):
    claims = {
        "report_only": True, "repo_read_only": False, "claims_only": False, "target": None, "profile": profile,
        "trigger": _schedule_trigger() if trigger == "schedule" else trigger, "task": "task-1", "jti": "jti-1",
    }
    claims.update(changes)
    return types.SimpleNamespace(**claims)


class FindingsTestCase(RoutesTestCase):
    def setUp(self):
        super().setUp()
        for attribute in ("findings_relay", "findings_read_pairs"):
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.listener = FakeListener()
        self.addCleanup(self.listener.close)
        self.listener_token_file = self.tmp / "listener-token"
        self.listener_token_file.write_text(LISTENER_TOKEN + "\n", encoding="utf-8")
        CredentialProxyHandler.findings_relay = self.relay()
        CredentialProxyHandler.findings_read_pairs = frozenset({(REPORT_PROFILE, REPORT_STREAM)})
        self.addCleanup(self.assert_the_listener_token_is_not_logged)

    def relay(self, **changes):
        fields = {"host": "127.0.0.1", "port": self.listener.port, "token_file": str(self.listener_token_file)}
        fields.update(changes)
        return credential_proxy.FindingsRelay(**fields)

    def read(self, path, token=REPORT["token"]):
        return self.request("GET", path, token=token)

    def assert_read(self, path, status_body, relayed=None):
        status, answer = status_body
        self.assertEqual(200, status, answer)
        self.assertEqual({"findings": []}, answer)
        seen = self.listener.seen[-1]
        self.assertEqual("GET", seen["method"])
        self.assertEqual(path if relayed is None else relayed, seen["path"])
        # The broker's own token for the listener, read from the file: compared, never printed.
        self.assertTrue(seen["authorization"] == f"Bearer {LISTENER_TOKEN}", "the listener saw another Authorization")

    def assert_not_relayed(self, status_body, status=403, rule=None, code=None):
        got, answer = status_body
        self.assertEqual(status, got, answer)
        if rule is not None:
            self.assertEqual(rule, answer.get("rule"), answer)
        if code is not None:
            self.assertEqual(code, answer.get("code"), answer)
        self.assertEqual([], self.listener.seen, "a request that was not permitted reached the listener")
        self.assertEqual([], self.store.seen, "a findings request reached the report store")

    def assert_the_listener_token_is_not_logged(self):
        self.assertNotIn(LISTENER_TOKEN, "\n".join(self.records))


class FullReadTest(FindingsTestCase):
    def test_a_builtin_scheduled_run_of_a_listed_pair_reads_each_route(self):
        for path in READS:
            with self.subTest(path=path):
                self.assert_read(path, self.read(path))
        self.assertEqual(len(READS), len(self.listener.seen))
        self.assertTrue(any("findings-read GET" in record and "outcome=relayed" in record for record in self.records))

    def test_the_pair_reads_beside_other_entries(self):
        CredentialProxyHandler.findings_read_pairs = frozenset({
            (REPORT_PROFILE, REPORT_STREAM), (REPORT_PROFILE, f"{REPORT_STREAM}-canary"), ("fleet-audit", "weekly-review"),
        })
        self.assert_read(READS[0], self.read(READS[0]))

    def test_the_setting_gives_the_read_to_its_pair_alone(self):
        # From the parser to the answer: the entry of the pair reads, and a
        # plain profile name names no pair. The test sets the handler's list
        # itself; test_serve_takes_the_list_from_the_parser holds serve().
        for value, reads in (
            (f"{REPORT_PROFILE}:{REPORT_STREAM}", True),
            (REPORT_PROFILE, False),
            (f"{REPORT_PROFILE}:{STAND_IN_STREAM}", False),
        ):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {credential_proxy.FINDINGS_READ_PAIRS_ENV: value}):
                    with mock.patch.object(credential_proxy.LOGGER, "warning"):
                        CredentialProxyHandler.findings_read_pairs = credential_proxy.findings_read_pairs_from_env()
                del self.listener.seen[:]
                if reads:
                    self.assert_read(READS[0], self.read(READS[0]))
                else:
                    self.assert_not_relayed(self.read(READS[0]), rule=credential_proxy.RULE_FINDINGS_PROFILE)

    def test_the_relay_sends_headers_of_its_own_alone(self):
        self.request("GET", READS[0], token=REPORT["token"], headers={"X-Caller-Header": "never-passed-on"})
        seen = self.listener.seen[-1]
        self.assertEqual(["accept", "accept-encoding", "authorization", "host"], seen["header_names"])

    def test_a_query_of_the_route_is_relayed_built_again(self):
        path = f"{PREFIX}?cluster=cluster-a&project=proj-a&state=open&severity=high&limit=5&check_prefix=cost."
        self.assert_read(path, self.read(path))
        self.assert_read(f"{PREFIX}/additions?day=2026-12-15", self.read(f"{PREFIX}/additions?day=2026-12-15"))
        # A value is escaped again, so the listener reads one parameter.
        self.assert_read(None, self.read(f"{PREFIX}?cluster=a%26state%3Dopen"), relayed=f"{PREFIX}?cluster=a%26state%3Dopen")
        self.assert_read(None, self.read(f"{PREFIX}?"), relayed=PREFIX)
        # A query whose form as it came is not its form as it is built again.
        self.assert_read(None, self.read(f"{PREFIX}?project=p%20q&cluster=a,b"), relayed=f"{PREFIX}?project=p+q&cluster=a%2Cb")

    def test_the_listeners_own_answer_comes_back(self):
        for status, body in ((404, {"detail": "no publication row"}), (400, {"detail": "bad day"}), (503, {"error": "Session KV did not answer"})):
            with self.subTest(status=status):
                self.listener.answer = (status, json.dumps(body).encode())
                self.assertEqual((status, body), self.read(READS[3]))


class RefusedTest(FindingsTestCase):
    def refused(self, rule, token=REPORT["token"]):
        for path in READS + (f"{PREFIX}?cluster=cluster-a",):
            with self.subTest(path=path):
                self.assert_not_relayed(self.read(path, token=token), rule=rule)

    def test_no_task_credential(self):
        self.refused(credential_proxy.RULE_FINDINGS_NO_TASK, token=None)

    def test_a_claims_only_credential(self):
        self.set_gate("read")
        self.refused(credential_proxy.RULE_FINDINGS_NO_TASK, token=CLAIMS_ONLY["token"])

    def test_a_report_credential_with_an_event_trigger(self):
        # The fixture's trigger has the origin builtin and the name of a
        # collector, which is no `schedule/<stream>`.
        self.refused(credential_proxy.RULE_FINDINGS_TRIGGER_STREAM, token=REPORT_COLLECTOR["token"])

    def test_a_trigger_of_another_origin_or_with_no_stream_name(self):
        for name, trigger, rule in (
            ("no trigger", None, credential_proxy.RULE_FINDINGS_TRIGGER_ORIGIN),
            ("a user schedule", _schedule_trigger(origin="user"), credential_proxy.RULE_FINDINGS_TRIGGER_ORIGIN),
            ("no stream", _schedule_trigger(stream=""), credential_proxy.RULE_FINDINGS_TRIGGER_STREAM),
            ("a bare source", _schedule_trigger(name="schedule"), credential_proxy.RULE_FINDINGS_TRIGGER_STREAM),
            ("an event name", _schedule_trigger(name="alerts/firing"), credential_proxy.RULE_FINDINGS_TRIGGER_STREAM),
            ("another stream's name", _schedule_trigger(name="schedule/other"), credential_proxy.RULE_FINDINGS_TRIGGER_STREAM),
        ):
            with self.subTest(name):
                CredentialProxyHandler.profile_gate = _Admits(task=_report_claims(trigger=trigger), task_target=None)
                self.assert_not_relayed(self.read(READS[0], token="stand-in"), rule=rule)

    def test_a_task_with_a_cluster_target(self):
        self.set_gate("read")
        self.refused(credential_proxy.RULE_FINDINGS_TASK_TARGET, token=VALID["token"])
        self.refused(credential_proxy.RULE_FINDINGS_TASK_TARGET, token=TARGETED_SCHEDULE["token"])

    def test_a_task_with_a_project_target(self):
        target = types.SimpleNamespace(project="proj-a", is_project=True)
        claims = _report_claims(report_only=False, target=target)
        CredentialProxyHandler.profile_gate = _Admits(task=claims, task_target=object())
        self.refused(credential_proxy.RULE_FINDINGS_TASK_TARGET, token="stand-in")

    def test_a_namespace_credential_is_refused_at_the_gate(self):
        claims = _report_claims(report_only=False, target=types.SimpleNamespace(namespace="team-a"))
        CredentialProxyHandler.profile_gate = _Admits(task=claims, task_target=None, task_namespace="team-a")
        self.refused(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE, token="stand-in")

    def test_a_repository_read_credential_is_refused_at_the_gate(self):
        claims = _report_claims(report_only=False, repo_read_only=True)
        CredentialProxyHandler.profile_gate = _Admits(task=claims, task_target=None)
        self.refused(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE, token="stand-in")

    def test_a_profile_off_the_read_allowlist(self):
        # The report list names the profile; that list does not count here.
        # The stream of the task is on the read allowlist, with another profile.
        self.assertIn(REPORT_PROFILE, CredentialProxyHandler.report_profiles)
        CredentialProxyHandler.findings_read_pairs = frozenset({("fleet-audit", REPORT_STREAM)})
        self.refused(credential_proxy.RULE_FINDINGS_PROFILE)

    def test_a_listed_profile_on_another_stream(self):
        CredentialProxyHandler.findings_read_pairs = frozenset({(REPORT_PROFILE, "weekly-review")})
        self.refused(credential_proxy.RULE_FINDINGS_PROFILE)

    def test_the_profile_and_the_stream_in_two_entries(self):
        CredentialProxyHandler.findings_read_pairs = frozenset({
            (REPORT_PROFILE, "weekly-review"), ("fleet-audit", REPORT_STREAM),
        })
        self.refused(credential_proxy.RULE_FINDINGS_PROFILE)

    def test_an_empty_read_allowlist(self):
        CredentialProxyHandler.findings_read_pairs = frozenset()
        self.refused(credential_proxy.RULE_FINDINGS_PROFILE)

    def test_each_other_role(self):
        self.authenticator.principal = self.shell
        for path in READS + (f"{PREFIX}?cluster=cluster-a", f"{PREFIX}/", f"{PREFIX}/no-such-route"):
            with self.subTest(path=path):
                self.assert_not_relayed(self.read(path, token=None), code="CALLER_ROLE_FORBIDDEN")

    def test_a_refusal_is_one_line_with_its_rule(self):
        self.read(READS[0], token=None)
        self.assertTrue(
            any(f"status=403 outcome={credential_proxy.RULE_FINDINGS_NO_TASK}" in record for record in self.records),
            self.records,
        )


class AuditRecordTest(FindingsTestCase):
    """Each findings request writes the broker's tool-execution audit record, with the task keys of its credential."""

    def setUp(self):
        super().setUp()
        self.audits = audit_records(self)

    def record(self, send):
        """What ``send`` answers, with the message and the mapping of the one audit record that it leaves."""
        before = len(self.audits.pairs)
        answer = send()
        (message, audit), = self.audits.of(credential_proxy.FINDINGS_AUDIT_TOOL, since=before)
        self.assertEqual("tool_execution_audit", audit["event_type"])
        return answer, message, audit

    def test_a_relayed_read_writes_a_completed_record_with_the_task_keys(self):
        self.assertEqual(len(credential_proxy.FINDINGS_READ_ROUTES), len(credential_proxy.FINDINGS_AUDIT_SUBCOMMANDS))
        for path, word in zip(READS, ("ranked", "list", "additions", "publication")):
            with self.subTest(path=path):
                answer, message, audit = self.record(lambda: self.read(path))
                self.assert_read(path, answer)
                self.assertEqual(("completed", word), (audit["status"], audit["subcommand"]))
                self.assertEqual(expected_task_keys(REPORT), task_keys_of(audit))
                self.assertNotIn("rule", audit)
                self.assertTrue(message.startswith(f"findings-read GET path={path} principal="), message)

    def test_a_refusal_writes_a_blocked_record_with_its_rule(self):
        for token, rule, keys in (
            (None, credential_proxy.RULE_FINDINGS_NO_TASK, {}),
            (VALID["token"], credential_proxy.RULE_FINDINGS_TASK_TARGET, expected_task_keys(VALID)),
        ):
            with self.subTest(rule=rule):
                if token is not None:
                    # The fixture credential with a cluster target is one of the read tier.
                    self.set_gate("read")
                answer, _, audit = self.record(lambda: self.read(READS[0], token=token))
                self.assert_not_relayed(answer, rule=rule)
                self.assertEqual(("blocked", "ranked", rule), (audit["status"], audit["subcommand"], audit["rule"]))
                self.assertEqual(keys, task_keys_of(audit))

    def test_each_other_answer_writes_one_record_with_its_status_word(self):
        # A path that is no read route: the label of "other", never a text of the path.
        answer, _, audit = self.record(lambda: self.read(f"{PREFIX}/no-such-route", token=None))
        self.assertEqual(404, answer[0])
        self.assertEqual(("rejected", "other"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("no-such-route", json.dumps(audit))
        # A query that the route does not take.
        answer, _, audit = self.record(lambda: self.read(f"{PREFIX}/ranked?cluster=a"))
        self.assertEqual(400, answer[0])
        self.assertEqual(("rejected", "ranked"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("cluster", json.dumps(audit))
        # An answer of the listener in the 4xx range, relayed.
        self.listener.answer = (404, json.dumps({"detail": "no publication row"}).encode())
        answer, _, audit = self.record(lambda: self.read(READS[3]))
        self.assertEqual(404, answer[0])
        self.assertEqual(("rejected", "publication"), (audit["status"], audit["subcommand"]))
        self.assertNotIn(PUBLISHER, json.dumps(audit))
        # No relay: a fault of the broker.
        CredentialProxyHandler.findings_relay = None
        answer, _, audit = self.record(lambda: self.read(READS[0]))
        self.assertEqual(503, answer[0])
        self.assertEqual(("failed", "ranked"), (audit["status"], audit["subcommand"]))
        self.assertEqual(expected_task_keys(REPORT), task_keys_of(audit))


class RouteAndQueryTest(FindingsTestCase):
    def test_a_path_that_is_no_read_route_is_not_found(self):
        for path in (
            f"{PREFIX}/",
            f"{PREFIX}/ranked/",
            f"{PREFIX}/ranked/more",
            f"{PREFIX}/additions/2026-12-15",
            f"{PREFIX}/publication",
            f"{PREFIX}/publication/",
            f"{PREFIX}/publication/Upper",
            f"{PREFIX}/publication/a%2Fb",
            f"{PREFIX}/publication/a/b",
            f"{PREFIX}/finding-1",
            f"{PREFIX}/expire-snoozes",
        ):
            with self.subTest(path=path):
                # A report credential is held to the read routes at the gate;
                # a caller with no task gets the answer of an unknown route.
                self.assert_not_relayed(self.read(path), rule=credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE)
                status, answer = self.read(path, token=None)
                self.assertEqual((404, {"status": "not_found"}), (status, answer))
                self.assertEqual([], self.listener.seen)

    def test_a_path_beside_the_prefix_is_not_a_findings_path(self):
        for path in (f"{PREFIX}x", f"{PREFIX}-old/ranked", "/v1/finding"):
            with self.subTest(path=path):
                self.assertFalse(credential_proxy.is_findings_path(path))
                self.assertEqual((), credential_proxy.required_roles(path))

    def test_a_query_takes_only_the_parameters_of_its_route(self):
        for path in (
            f"{PREFIX}?namespace=team-a",
            f"{PREFIX}?cluster=a&cluster=b",
            f"{PREFIX}?cluster=a&day=2026-12-15",
            f"{PREFIX}?cluster",
            f"{PREFIX}?cluster=a&&state=open",
            f"{PREFIX}/ranked?cluster=a",
            f"{PREFIX}/ranked?limit=5",
            f"{PREFIX}/additions?cluster=a",
            f"{PREFIX}/additions?day=2026-12-15&day=2026-12-14",
            f"{PREFIX}/publication/{PUBLISHER}?day=2026-12-15",
            f"{PREFIX}?cluster=" + "a" * credential_proxy.FINDINGS_QUERY_MAX_BYTES,
        ):
            with self.subTest(path=path[:80]):
                self.assert_not_relayed(self.read(path), status=400, code=credential_proxy.FINDINGS_QUERY_REFUSED_CODE)

    def test_the_query_cap_holds_for_the_query_that_is_built_again(self):
        target = credential_proxy.findings_read_target
        cap = credential_proxy.FINDINGS_QUERY_MAX_BYTES
        # A comma is one byte as it comes and three bytes when it is built again.
        commas = "," * (cap // 3)
        self.assertLess(len("cluster=" + commas), cap)
        self.assertIsNone(target(f"{PREFIX}?cluster={commas}"))
        self.assertEqual(f"{PREFIX}?cluster=%2C%2C", target(f"{PREFIX}?cluster=,,"))
        # A query is ASCII, as the listener takes it.
        self.assertIsNone(target(f"{PREFIX}?cluster=\xe9"))
        self.assertEqual(PREFIX, target(PREFIX))
        self.assertEqual(PREFIX, target(f"{PREFIX}?"))

    def test_the_rule_is_asked_ahead_of_the_query(self):
        # A caller with no read learns nothing of the query check.
        self.assert_not_relayed(
            self.read(f"{PREFIX}?namespace=team-a", token=None), rule=credential_proxy.RULE_FINDINGS_NO_TASK
        )

    def test_the_names_are_the_listeners_read_routes(self):
        gets = [route for route in findings_listener.ROUTES if route.method == "GET"]
        self.assertEqual(len(gets), len(credential_proxy.FINDINGS_READ_ROUTES))
        self.assertTrue(all(method == "GET" for method, _ in credential_proxy.FINDINGS_READ_ROUTES))
        for route in gets:
            path = PREFIX + "".join("/" + (segment or PUBLISHER) for segment in route.segments)
            with self.subTest(path=path):
                self.assertTrue(credential_proxy.findings_read_permits("GET", path))
                self.assertEqual(route.query, credential_proxy.FINDINGS_READ_QUERY.get(path, ()))
        for route in findings_listener.ROUTES:
            if route.method == "GET":
                continue
            path = PREFIX + "".join("/" + (segment or "finding-1") for segment in route.segments)
            with self.subTest(method=route.method, path=path):
                self.assertFalse(credential_proxy.findings_read_permits(route.method, path))
        self.assertEqual(findings_listener.FINDINGS_PREFIX, PREFIX)
        self.assertEqual(findings_listener.SEGMENT_RE.pattern, f"^{credential_proxy._FINDINGS_PUBLISHER}\\Z")
        self.assertEqual(findings_listener.QUERY_MAX_BYTES, credential_proxy.FINDINGS_QUERY_MAX_BYTES)
        self.assertEqual(findings_listener.ANSWER_MAX_BYTES, credential_proxy.FINDINGS_ANSWER_MAX_BYTES)
        self.assertEqual(findings_listener.AUDIENCE, credential_proxy.FINDINGS_LISTENER_AUDIENCE)
        self.assertEqual(findings_listener.LISTEN_PORT, credential_proxy.FINDINGS_LISTENER_PORT)
        self.assertLess(findings_listener.FORWARD_TIMEOUT_SECONDS, credential_proxy.FINDINGS_RELAY_TIMEOUT_SECONDS)


class WriteTest(FindingsTestCase):
    """The broker relays no write of the queue: a write pair gets what an unknown route gets."""

    def test_a_post_pair_is_an_unknown_route_for_a_profile_caller(self):
        for path in POST_WRITES:
            for token in (None, CLAIMS_ONLY["token"]):
                with self.subTest(path=path, credential=bool(token)):
                    self.set_gate("read" if token else "unattended")
                    status, answer = self.request("POST", path, token=token, body=b"{}")
                    self.assertEqual((404, {"status": "not_found"}), (status, answer))
        self.assertEqual([], self.listener.seen)

    def test_a_post_pair_with_a_report_credential_is_refused_at_the_gate(self):
        for path in POST_WRITES:
            with self.subTest(path=path):
                self.assert_not_relayed(
                    self.request("POST", path, token=REPORT["token"], body=b"{}"),
                    rule=credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE,
                )

    def test_a_post_pair_of_another_role_is_refused_by_the_role_table(self):
        self.authenticator.principal = self.shell
        for path in POST_WRITES:
            with self.subTest(path=path):
                self.assert_not_relayed(self.request("POST", path, body=b"{}"), code="CALLER_ROLE_FORBIDDEN")

    def test_each_other_method_is_not_served(self):
        for method, path in OTHER_METHOD_WRITES:
            with self.subTest(method=method, path=path):
                status, _ = self.request(method, path, token=REPORT["token"], body=b"{}")
                self.assertEqual(501, status)
        self.assertEqual([], self.listener.seen)


class RelayRulesTest(FindingsTestCase):
    """The three rules of the relay: when one does not hold, it is not configured and sends nothing."""

    def assert_not_configured(self, status_body):
        self.assert_not_relayed(status_body, status=503, code=credential_proxy.FINDINGS_LISTENER_UNCONFIGURED_CODE)

    def test_no_relay(self):
        CredentialProxyHandler.findings_relay = None
        for path in READS:
            with self.subTest(path=path):
                self.assert_not_configured(self.read(path))

    def test_no_token_file(self):
        self.listener_token_file.unlink()
        self.assert_not_configured(self.read(READS[0]))

    def test_a_token_of_another_audience_is_not_sent(self):
        for name, token in (
            ("the audience of the report store", listener_token(["kubeagents-audit-report-store"])),
            ("the audience of the API server", listener_token(["https://kubernetes.default.svc"])),
            ("two audiences", listener_token([credential_proxy.FINDINGS_LISTENER_AUDIENCE, "another"])),
            ("no audience", listener_token([])),
            ("an audience that is no text", listener_token([7])),
            ("no token", ""),
            ("a token with a space", "opaque-text with-a-space"),
            ("an opaque token", "an-opaque-token"),
            # A token of the listener's audience with one more line: with no
            # character check it has three parts and the right audience.
            ("a token and a second line", LISTENER_TOKEN + "\nsecond-line"),
            ("a token and a second header line", LISTENER_TOKEN + "\r\nX-Other: 1"),
            ("a token with a tab in it", LISTENER_TOKEN[:20] + "\t" + LISTENER_TOKEN[20:]),
            ("a file over the size limit", LISTENER_TOKEN + "a" * credential_proxy.FINDINGS_LISTENER_TOKEN_MAX_CHARS),
            # The size limit is on the file, not on the text between its
            # blanks: a second line past the limit makes the file too long.
            ("blanks, a token to the end of the read, and a second line", " " * 10 + long_token(-9) + "\nsecond-line"),
            ("a token of the size limit and a second line", long_token(0) + "\nsecond-line"),
            ("claims that are no JSON", "a.b.c"),
            ("claims that are no object", ".".join(("a", base64.urlsafe_b64encode(b"[]").decode(), "c"))),
        ):
            with self.subTest(name):
                self.listener_token_file.write_text(token, encoding="utf-8")
                self.assert_not_configured(self.read(READS[0]))
                self.assertNotIn(token or "no-token-text", "\n".join(self.records))

    def test_a_token_whose_audience_is_one_text_is_sent(self):
        token = listener_token(credential_proxy.FINDINGS_LISTENER_AUDIENCE, marker="b")
        self.listener_token_file.write_text(token, encoding="utf-8")
        status, _ = self.read(READS[0])
        self.assertEqual(200, status)
        self.assertTrue(self.listener.seen[-1]["authorization"] == f"Bearer {token}")
        self.assertNotIn(token, "\n".join(self.records))

    def test_the_token_is_read_for_each_call(self):
        self.read(READS[0])
        rotated = listener_token([credential_proxy.FINDINGS_LISTENER_AUDIENCE], marker="rotated")
        self.listener_token_file.write_text(rotated, encoding="utf-8")
        self.read(READS[0])
        self.assertTrue(self.listener.seen[1]["authorization"] == f"Bearer {rotated}")
        self.assertNotIn(rotated, "\n".join(self.records))

    def test_the_environment_gives_the_address_and_no_token_path(self):
        namespace_file = self.tmp / "namespace"
        namespace_file.write_text(NAMESPACE + "\n", encoding="utf-8")
        with mock.patch.object(credential_proxy, "BROKER_NAMESPACE_FILE", str(namespace_file)):
            with mock.patch.dict(os.environ, {credential_proxy.FINDINGS_LISTENER_URL_ENV: LISTENER_URL}):
                relay = credential_proxy.findings_relay_from_env(credential_proxy.ROLE_COMBINED)
                self.assertEqual(
                    (f"platform-agent-findings-listener.{NAMESPACE}.svc.cluster.local", 8701, credential_proxy.FINDINGS_LISTENER_TOKEN_FILE),
                    (relay.host, relay.port, relay.token_file),
                )
                self.assertIsNone(credential_proxy.findings_relay_from_env(credential_proxy.EXEC_ROLE))
            for name in ("FINDINGS_LISTENER_TOKEN_FILE", "FINDINGS_LISTENER_TOKEN_PATH", "AUDIT_REPORT_STORE_TOKEN_FILE"):
                with self.subTest(name=name):
                    environ = {credential_proxy.FINDINGS_LISTENER_URL_ENV: LISTENER_URL, name: str(self.listener_token_file)}
                    with mock.patch.dict(os.environ, environ):
                        relay = credential_proxy.findings_relay_from_env(credential_proxy.ROLE_COMBINED)
                    self.assertEqual(credential_proxy.FINDINGS_LISTENER_TOKEN_FILE, relay.token_file)
            with mock.patch.dict(os.environ, {credential_proxy.FINDINGS_LISTENER_URL_ENV: ""}):
                self.assertIsNone(credential_proxy.findings_relay_from_env(credential_proxy.ROLE_COMBINED))
        self.assertEqual("/var/run/secrets/kubeagents/findings-listener/token", credential_proxy.FINDINGS_LISTENER_TOKEN_FILE)
        source = inspect.getsource(credential_proxy.findings_relay_from_env)
        self.assertEqual(1, source.count("os.environ"), source)
        self.assertIn("os.environ.get(FINDINGS_LISTENER_URL_ENV", source)
        self.assertNotIn("token_file", source)

    def test_an_address_of_another_form_is_not_used(self):
        address = credential_proxy.findings_listener_address
        self.assertEqual((f"platform-agent-findings-listener.{NAMESPACE}.svc.cluster.local", 8701), address(LISTENER_URL, NAMESPACE))
        for url in (
            "",
            f"https://listener.{NAMESPACE}.svc.cluster.local:8701",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8700",
            f"http://listener.{NAMESPACE}.svc.cluster.local",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8701/",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8701/v1",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8701?x=1",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8701#x",
            f"http://user@listener.{NAMESPACE}.svc.cluster.local:8701",
            f"http://listener.{NAMESPACE}.svc:8701",
            f"http://listener.{NAMESPACE}.svc.example.com:8701",
            f"http://listener.{NAMESPACE}.svc.cluster.local.example.com:8701",
            f"http://{NAMESPACE}.svc.cluster.local:8701",
            "http://listener.another-namespace.svc.cluster.local:8701",
            "http://127.0.0.1:8701",
            "http://listener:8701",
            f"http://Listener.{NAMESPACE}.svc.cluster.local:8701",
            f"http://listener.{NAMESPACE}.svc.cluster.local:8701\n",
            f" http://listener.{NAMESPACE}.svc.cluster.local:8701",
        ):
            with self.subTest(url=url):
                self.assertIsNone(address(url, NAMESPACE))
        # With no namespace of its own the broker takes no address.
        self.assertIsNone(address(LISTENER_URL, ""))
        with mock.patch.object(credential_proxy, "BROKER_NAMESPACE_FILE", str(self.tmp / "no-such-file")):
            self.assertEqual("", credential_proxy.broker_namespace())
            with mock.patch.dict(os.environ, {credential_proxy.FINDINGS_LISTENER_URL_ENV: LISTENER_URL}):
                self.assertIsNone(credential_proxy.findings_relay_from_env(credential_proxy.ROLE_COMBINED))

    def test_an_exec_pod_serves_no_findings_path(self):
        CredentialProxyHandler.broker_role = credential_proxy.EXEC_ROLE
        for path in READS:
            with self.subTest(path=path):
                status, answer = self.read(path)
                self.assertEqual((404, {"status": "not_found"}), (status, answer))
        self.assertEqual([], self.listener.seen)


class RelayFailureTest(FindingsTestCase):
    def assert_failed(self, status_body, status, code):
        got, answer = status_body
        self.assertEqual(status, got, answer)
        self.assertEqual(code, answer.get("code"), answer)

    def test_a_listener_that_refuses_the_brokers_token_is_the_brokers_fault(self):
        for refused in (401, 403):
            with self.subTest(status=refused):
                self.listener.answer = (refused, b'{"error":"a-listener-text-never-passed-on"}')
                status, answer = self.read(READS[0])
                self.assert_failed((status, answer), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)
                self.assertNotIn("a-listener-text-never-passed-on", json.dumps(answer))

    def test_a_redirect_is_not_followed_and_not_passed_on(self):
        self.listener.answer = (302, b"{}")
        self.assert_failed(self.read(READS[0]), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)
        self.assertEqual(1, len(self.listener.seen))

    def test_a_status_that_is_no_answer_of_the_listener_is_not_passed_on(self):
        for status in (301, 399, 600, 999):
            with self.subTest(status=status):
                self.listener.answer = (status, b'{"error":"a-listener-text-never-passed-on"}')
                got, answer = self.read(READS[0])
                self.assert_failed((got, answer), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)
                self.assertNotIn("a-listener-text-never-passed-on", json.dumps(answer))

    def test_a_body_that_ends_before_its_length_is_not_passed_on(self):
        self.listener.answer = (200, b'{"findings":[{"id":"a"')
        self.listener.length_beyond_the_body = 78
        got, answer = self.read(READS[0])
        self.assert_failed((got, answer), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)
        self.listener.answer = (200, b"")
        self.assert_failed(self.read(READS[0]), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)
        # The control: the same body with its own length goes back.
        self.listener.length_beyond_the_body = 0
        self.listener.answer = (200, ANSWER)
        self.assertEqual((200, {"findings": []}), self.read(READS[0]))

    def test_the_deadline_cuts_an_answer_that_comes_byte_by_byte(self):
        # Each read gets its byte in time, so only the deadline of the whole
        # relay can end this. The body needs 30 s; the far limit of this test
        # is for a relay with no deadline, which waits for the whole body.
        self.listener.answer = (200, b"x" * 100)
        self.listener.drip = 0.3
        CredentialProxyHandler.findings_relay = self.relay(timeout=5.0, deadline=0.5)
        started = time.monotonic()
        got, answer = self.read(READS[0])
        elapsed = time.monotonic() - started
        self.assert_failed((got, answer), 504, credential_proxy.FINDINGS_LISTENER_TIMEOUT_CODE)
        self.assertLess(elapsed, 15.0)

    def test_claims_that_cannot_be_read_name_no_audience(self):
        deep = "[" * 100000 + "]" * 100000
        part = base64.urlsafe_b64encode(('{"aud":' + deep + "}").encode()).decode().rstrip("=")
        self.assertIsNone(credential_proxy.token_audiences(f"a.{part}.c"))
        self.assertIsNone(credential_proxy.token_audiences("a.b"))
        self.assertIsNone(credential_proxy.token_audiences("a.!!!.c"))
        self.assertEqual(
            (credential_proxy.FINDINGS_LISTENER_AUDIENCE,), credential_proxy.token_audiences(LISTENER_TOKEN)
        )

    def test_an_answer_over_the_cap_is_not_passed_on(self):
        self.listener.answer = (200, json.dumps({"findings": ["x" * 256]}).encode())
        with mock.patch.object(credential_proxy, "FINDINGS_ANSWER_MAX_BYTES", 64):
            self.assert_failed(self.read(READS[0]), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)

    def test_no_listener_at_the_address(self):
        # Bound, never listened on, and held to the end of the test: Linux,
        # where CI runs, refuses a connection to it, and no other process gets
        # the port in the meantime. A system that lets such a connection time
        # out gives the answer of a timeout here.
        dead = socket.socket()
        self.addCleanup(dead.close)
        dead.bind(("127.0.0.1", 0))
        CredentialProxyHandler.findings_relay = self.relay(port=dead.getsockname()[1])
        self.assert_failed(self.read(READS[0]), 502, credential_proxy.FINDINGS_LISTENER_FAILED_CODE)

    def test_a_listener_that_does_not_answer_in_time(self):
        self.listener.delay = 5.0
        CredentialProxyHandler.findings_relay = self.relay(timeout=0.2, deadline=0.2)
        self.assert_failed(self.read(READS[0]), 504, credential_proxy.FINDINGS_LISTENER_TIMEOUT_CODE)


class RedactionTest(FindingsTestCase):
    """A findings answer passes the redaction that a report read passes, and keeps its JSON form."""

    ANSWERS = {
        READS[0]: {"findings": [{"id": "finding-1", "title": f"a key {TOKEN_SHAPE} in a ConfigMap", "severity": "high", "rank": 1}]},
        READS[1]: {"findings": [{"id": "finding-2", "detail": {"evidence": [f"token: {TOKEN_SHAPE}"]}, "cluster": "cluster-a"}]},
        READS[2]: {"day": "2026-12-15", "new": 1, "lines": [f"cost.idle|proj-a|cluster-a {TOKEN_SHAPE}"]},
        READS[3]: {"publisher": PUBLISHER, "kind": "issue", "reference": f"https://example.com/?t={TOKEN_SHAPE}", "content_hash": "abc"},
    }

    def test_a_text_in_the_form_of_a_token_does_not_come_back(self):
        for path, document in self.ANSWERS.items():
            with self.subTest(path=path):
                self.listener.answer = (200, json.dumps(document).encode())
                status, answer = self.read(path)
                self.assertEqual(200, status, answer)
                want = json.loads(json.dumps(document).replace(TOKEN_SHAPE, "[REDACTED]"))
                self.assertEqual(want, answer)
        self.assertTrue(any("findings read redacted shapes=1" in record for record in self.records), self.records)
        self.assertFalse(any(TOKEN_SHAPE in record for record in self.records))

    def test_an_answer_with_nothing_to_redact_passes_byte_for_byte(self):
        stored = b'{"findings": [ {"id": "finding-1"} ]}'
        self.listener.answer = (200, stored)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", READS[0], headers={credential_proxy.TASK_CREDENTIAL_HEADER: REPORT["token"]})
        response = connection.getresponse()
        self.assertEqual((200, stored), (response.status, response.read()))
        self.assertIsNone(response.getheader("X-Listener-Other"))

    def test_an_answer_that_the_redaction_cannot_process_is_a_502_with_no_content(self):
        self.listener.answer = (200, b"\xff" + json.dumps({"findings": ["a-finding-text-never-passed-on"]}).encode())
        status, answer = self.read(READS[0])
        self.assertEqual(502, status, answer)
        self.assertEqual(credential_proxy.FINDINGS_LISTENER_FAILED_CODE, answer.get("code"))
        text = "\n".join(self.records)
        self.assertNotIn("a-finding-text-never-passed-on", text + json.dumps(answer))
        self.assertIn("findings answer unreadable type=ReplyBodyNotUtf8Text", text)
        self.assertIn("status=502 outcome=unreadable", text)


class DecisionTest(unittest.TestCase):
    """findings_read_permitted, with stand-in claims: each condition has a rule of its own."""

    ALLOWLIST = frozenset({(REPORT_PROFILE, STAND_IN_STREAM)})

    def decide(self, task="report", role=credential_proxy.CALLER_ROLE_PROFILE, allowlist=None):
        return credential_proxy.findings_read_permitted(
            role, _report_claims() if task == "report" else task, self.ALLOWLIST if allowlist is None else allowlist
        )

    def test_the_full_read(self):
        self.assertIsNone(self.decide())

    def test_each_pair_of_the_list_reads(self):
        allowlist = frozenset({("fleet-audit", "weekly-brief"), ("fleet-audit", "weekly-brief-canary"), ("helper", "weekly-review")})
        for profile, stream in sorted(allowlist):
            with self.subTest(profile=profile, stream=stream):
                task = _report_claims(profile=profile, trigger=_schedule_trigger(stream=stream))
                self.assertIsNone(self.decide(task=task, allowlist=allowlist))

    def test_the_pair_is_read_whole(self):
        cp = credential_proxy
        other_stream = _report_claims(trigger=_schedule_trigger(stream="weekly-review"))
        two_entries = frozenset({(REPORT_PROFILE, "weekly-review"), ("helper", STAND_IN_STREAM)})
        for name, got in (
            ("the profile of the list on another stream", self.decide(task=other_stream)),
            ("the stream of the list on another profile", self.decide(task=_report_claims(profile="helper"))),
            ("the profile and the stream in two entries", self.decide(allowlist=two_entries)),
            ("the stream of the list with a suffix", self.decide(task=_report_claims(trigger=_schedule_trigger(stream=f"{STAND_IN_STREAM}-canary")))),
            ("the pair in the other order", self.decide(allowlist=frozenset({(STAND_IN_STREAM, REPORT_PROFILE)}))),
            ("a list of plain profile names", self.decide(allowlist=frozenset({REPORT_PROFILE}))),
            ("a list of entries that are not parsed", self.decide(allowlist=frozenset({f"{REPORT_PROFILE}:{STAND_IN_STREAM}"}))),
        ):
            with self.subTest(name):
                self.assertEqual(cp.RULE_FINDINGS_PROFILE, got)

    def test_each_condition_has_its_rule(self):
        cp = credential_proxy
        no_target_field = _report_claims()
        del no_target_field.target
        for name, got, rule in (
            ("claims with no target field", self.decide(task=no_target_field), cp.RULE_FINDINGS_TASK_TARGET),
            ("the shell", self.decide(role=cp.CALLER_ROLE_SHELL), cp.RULE_FINDINGS_ROLE),
            ("the session role", self.decide(role=cp.CALLER_ROLE_SESSION), cp.RULE_FINDINGS_ROLE),
            ("no role", self.decide(role=""), cp.RULE_FINDINGS_ROLE),
            ("no role at all", self.decide(role=None), cp.RULE_FINDINGS_ROLE),
            ("no task", self.decide(task=None), cp.RULE_FINDINGS_NO_TASK),
            ("no report credential", self.decide(task=_report_claims(report_only=False)), cp.RULE_FINDINGS_TASK_TARGET),
            ("a report claim that is no bool", self.decide(task=_report_claims(report_only="yes")), cp.RULE_FINDINGS_TASK_TARGET),
            ("a target", self.decide(task=_report_claims(target=object())), cp.RULE_FINDINGS_TASK_TARGET),
            ("claims with no fields", self.decide(task=object()), cp.RULE_FINDINGS_TASK_TARGET),
            ("no trigger", self.decide(task=_report_claims(trigger=None)), cp.RULE_FINDINGS_TRIGGER_ORIGIN),
            ("another origin", self.decide(task=_report_claims(trigger=_schedule_trigger(origin="user"))), cp.RULE_FINDINGS_TRIGGER_ORIGIN),
            ("no stream", self.decide(task=_report_claims(trigger=_schedule_trigger(stream=""))), cp.RULE_FINDINGS_TRIGGER_STREAM),
            ("a stream that is no text", self.decide(task=_report_claims(trigger=_schedule_trigger(stream=7, name="schedule/7"))), cp.RULE_FINDINGS_TRIGGER_STREAM),
            ("an event name", self.decide(task=_report_claims(trigger=_schedule_trigger(name="alerts/firing"))), cp.RULE_FINDINGS_TRIGGER_STREAM),
            ("a profile off the list", self.decide(task=_report_claims(profile="helper")), cp.RULE_FINDINGS_PROFILE),
            ("no profile", self.decide(task=_report_claims(profile=None)), cp.RULE_FINDINGS_PROFILE),
            ("an empty profile", self.decide(task=_report_claims(profile="")), cp.RULE_FINDINGS_PROFILE),
            ("a profile that is no text", self.decide(task=_report_claims(profile=[REPORT_PROFILE])), cp.RULE_FINDINGS_PROFILE),
            ("an empty profile beside an entry with one", self.decide(task=_report_claims(profile=""), allowlist=frozenset({("", STAND_IN_STREAM)})), cp.RULE_FINDINGS_PROFILE),
            ("an empty list", self.decide(allowlist=frozenset()), cp.RULE_FINDINGS_PROFILE),
        ):
            with self.subTest(name):
                self.assertEqual(rule, got)

    def test_the_rule_ids_are_those_of_the_design(self):
        cp = credential_proxy
        self.assertEqual(
            ["findings.role", "findings.no-task-credential", "findings.task-target", "findings.trigger-origin",
             "findings.trigger-stream", "findings.profile"],
            [cp.RULE_FINDINGS_ROLE, cp.RULE_FINDINGS_NO_TASK, cp.RULE_FINDINGS_TASK_TARGET,
             cp.RULE_FINDINGS_TRIGGER_ORIGIN, cp.RULE_FINDINGS_TRIGGER_STREAM, cp.RULE_FINDINGS_PROFILE],
        )


class ReadPairsTest(unittest.TestCase):
    # The name of the setting when the list held plain profile names. No code reads it.
    OLD_NAME = "CREDENTIAL_PROXY_FINDINGS_READ_PROFILES"
    BRIEF = ("fleet-audit", "upgrade-readiness-weekly-brief")
    CANARY = ("fleet-audit", "upgrade-readiness-weekly-brief-canary")

    def parse(self, value, name=None):
        name = credential_proxy.FINDINGS_READ_PAIRS_ENV if name is None else name
        with mock.patch.dict(os.environ):
            for known in (credential_proxy.FINDINGS_READ_PAIRS_ENV, self.OLD_NAME):
                os.environ.pop(known, None)
            if value is not None:
                os.environ[name] = value
            return credential_proxy.findings_read_pairs_from_env()

    def test_unset_or_empty_names_no_pair(self):
        for value in (None, "", " ", ",", " , "):
            with self.subTest(value=value):
                with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertEqual(frozenset(), self.parse(value))

    def test_an_entry_is_a_profile_and_a_stream(self):
        brief, canary = ":".join(self.BRIEF), ":".join(self.CANARY)
        with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertEqual(frozenset({self.BRIEF}), self.parse(brief))
            self.assertEqual(frozenset({self.BRIEF, self.CANARY}), self.parse(f" {brief}, {canary} ,,{brief}"))
            self.assertEqual(frozenset({("a" * 63, "b" * 63)}), self.parse("a" * 63 + ":" + "b" * 63))
            self.assertEqual(frozenset({("a", "b")}), self.parse("a:b"))

    def test_the_stream_form_takes_each_builtin_row_of_today(self):
        # The names of the operator's built-in table (builtinSchedules) and of the two rows of the weekly brief.
        streams = (
            "compliance-audit-canary", "fleet-consistency-drift-canary", "ai-security-audit-canary",
            "upgrade-retrospective-canary", "feedback-prompt-canary", self.BRIEF[1], self.CANARY[1],
        )
        value = ",".join(f"fleet-audit:{stream}" for stream in streams)
        self.assertEqual(frozenset(("fleet-audit", stream) for stream in streams), self.parse(value))

    def test_an_entry_of_another_form_is_dropped_with_one_warning(self):
        for name, entry in (
            ("a plain profile name", "fleet-audit"),
            ("a plain stream name", self.BRIEF[1]),
            ("no stream", "fleet-audit:"),
            ("no profile", ":weekly-brief"),
            ("the separator alone", ":"),
            ("two separators", "fleet-audit:weekly-brief:more"),
            ("two separators with nothing between them", "fleet-audit::weekly-brief"),
            ("a separator at the end of a pair", "fleet-audit:weekly-brief:"),
            ("a profile that is no label", "Fleet_Audit:weekly-brief"),
            ("a profile with an upper-case letter", "Fleet-Audit:weekly-brief"),
            ("a stream with an upper-case letter", "fleet-audit:Weekly-Brief"),
            ("a profile that starts with a hyphen", "-fleet-audit:weekly-brief"),
            ("a profile that ends with a hyphen", "fleet-audit-:weekly-brief"),
            ("a profile over the limit", "a" * 64 + ":weekly-brief"),
            ("a stream that is no label", "fleet-audit:Weekly_Brief"),
            ("a stream that starts with a hyphen", "fleet-audit:-weekly-brief"),
            ("a stream that ends with a hyphen", "fleet-audit:weekly-brief-"),
            ("a stream over the limit", "fleet-audit:" + "b" * 64),
            ("a stream with its source", "fleet-audit:schedule/weekly-brief"),
            ("a stream with a dot", "fleet-audit:weekly.brief"),
            ("each stream", "fleet-audit:*"),
            ("each profile", "*:weekly-brief"),
            ("a space after the separator", "fleet-audit: weekly-brief"),
            ("a space in front of the separator", "fleet-audit :weekly-brief"),
            ("another separator", "fleet-audit=weekly-brief"),
            ("two streams in one entry", "fleet-audit:weekly-brief|weekly-review"),
        ):
            with self.subTest(name):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    self.assertEqual(frozenset({self.BRIEF}), self.parse(f"{entry},{':'.join(self.BRIEF)}"))
                self.assertEqual(1, len(logs.records), logs.output)
                # The whole line: it names the setting, and it holds no text of the entry.
                self.assertEqual(
                    "ignoring a findings read entry that is not <profile>:<stream> of DNS-1123 labels "
                    f"env={credential_proxy.FINDINGS_READ_PAIRS_ENV}",
                    logs.records[0].getMessage(),
                )
                with mock.patch.object(credential_proxy.LOGGER, "warning"):
                    self.assertEqual(frozenset(), self.parse(entry))

    def test_each_dropped_entry_has_its_warning(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual(frozenset({self.CANARY}), self.parse(f"fleet-audit,{':'.join(self.CANARY)},platform:,a:b:c"))
        self.assertEqual(3, len(logs.records), logs.output)

    def test_the_old_name_alone_gives_an_empty_list(self):
        for value in ("fleet-audit", ":".join(self.BRIEF)):
            with self.subTest(value=value):
                with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertEqual(frozenset(), self.parse(value, name=self.OLD_NAME))
        self.assertNotIn(self.OLD_NAME, inspect.getsource(credential_proxy))

    def test_serve_takes_the_list_from_the_parser(self):
        # No test starts serve(); its source holds the one line that gives
        # the handler the list of the environment.
        self.assertIn(
            "CredentialProxyHandler.findings_read_pairs = findings_read_pairs_from_env()\n",
            inspect.getsource(credential_proxy.serve),
        )

    def test_the_names_are_those_of_the_design(self):
        self.assertEqual("CREDENTIAL_PROXY_FINDINGS_READ_PAIRS", credential_proxy.FINDINGS_READ_PAIRS_ENV)
        self.assertEqual(":", credential_proxy.FINDINGS_READ_PAIR_SEPARATOR)
        self.assertEqual("FINDINGS_LISTENER_URL", credential_proxy.FINDINGS_LISTENER_URL_ENV)


if __name__ == "__main__":
    unittest.main()
