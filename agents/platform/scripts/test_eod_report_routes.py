#!/usr/bin/env python3
"""The broker's weekday recap read (#10605): who reaches it, what it relays, and what it answers.

The route relays one GET to the findings listener, which forwards it to Session
KV's GET /v1/events with the events key. The listener is faked at the findings
relay (FindingsRelay.read), so what is asserted is what the broker would send it.
"""

from __future__ import annotations

import base64
import dataclasses
import email.message
import json
import logging
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy as cp
import credential_proxy_client as client
import findings_listener
from test_credential_proxy_profile import audit_records, task_keys_of

_SWITCH = mock.patch.dict(os.environ, {cp.EOD_REPORT_ROUTES_ENV: cp.EOD_REPORT_ROUTES_ON})


def setUpModule():
    # The route answers only with the broker's switch on; the tests that hold
    # the switch itself turn it off inside.
    _SWITCH.start()


def tearDownModule():
    _SWITCH.stop()


EVENTS = cp.EOD_REPORT_EVENTS_ROUTE
SINCE_QUERY = "since=2026-12-18+21%3A00%3A00"
READ = f"{EVENTS}?{SINCE_QUERY}"
PAGED = f"{EVENTS}?{SINCE_QUERY}&since_id=42&limit=500"
SCRIPT = "eod-event-watcher-daily-report"


def tick(**over) -> types.SimpleNamespace:
    """A stand-in for a verified report credential of the recap script's built-in run."""
    trigger = dict(name=f"schedule/{SCRIPT}", origin="builtin", stream=SCRIPT, script=SCRIPT)
    changes = over.pop("trigger", {})
    trigger.update(changes or {})
    fields = dict(
        report_only=True, repo_read_only=False, claims_only=False, profile="helpers", target=None,
        trigger=None if changes is None else types.SimpleNamespace(**trigger), permits=frozenset(),
    )
    fields.update(over)
    return types.SimpleNamespace(**fields)


class FakeRelay:
    """The findings relay: records each target and answers one fixed (status, body), or raises."""

    def __init__(self, status: int = 200, body: dict | bytes | None = None, raises: Exception | None = None):
        self.targets: list[str] = []
        self.status = status
        self.body = body if isinstance(body, bytes) else json.dumps(
            body if body is not None else {"events": [], "truncated": False, "next_since_id": 0}
        ).encode("utf-8")
        self.raises = raises

    def read(self, target: str) -> tuple[int, bytes]:
        self.targets.append(target)
        if self.raises is not None:
            raise self.raises
        return self.status, self.body


def serve(task, method: str, path: str, relay=None) -> tuple[int, object]:
    principal = cp.Principal(workload="w", uid="u", role=cp.CALLER_ROLE_PROFILE, pod="p", pod_uid="u")
    handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
    handler.principal = dataclasses.replace(principal, task=task)
    handler.command, handler.path = method, path
    handler.findings_relay = relay
    handler.broker_role = "stateful"
    replies: list = []
    handler._json = lambda status, body: replies.append((int(status), body))
    handler._write_audit_report_answer = lambda status, payload: replies.append((int(status), json.loads(payload)))
    handler._log_eod_report_read = lambda *a, **k: None
    handler._handle_eod_report()
    assert len(replies) == 1, replies
    return replies[0]


def admit(task, method: str, path: str) -> tuple[bool, list]:
    """The handler's task gate (_admit_task) with a gate that admits ``task``."""
    principal = cp.Principal(workload="w", uid="u", role=cp.CALLER_ROLE_PROFILE, pod="p", pod_uid="u")

    class Admits:
        def admit(self, principal, token):
            return dataclasses.replace(principal, task=task, task_target=None)

    handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
    handler.headers = email.message.Message()
    handler.headers[cp.TASK_CREDENTIAL_HEADER] = "a-report-credential"
    handler.command, handler.path = method, path
    handler.profile_gate = Admits()
    replies: list = []
    handler._json = lambda status, body: replies.append((status, body))
    return handler._admit_task(principal), replies


# Paths and queries the route refuses, each beside a well-formed read.
PATH_VARIANTS = (
    EVENTS,
    EVENTS + "?",
    EVENTS + "/?" + SINCE_QUERY,
    EVENTS + "/x?" + SINCE_QUERY,
    EVENTS + "s?" + SINCE_QUERY,
    cp.EOD_REPORT_PREFIX,
    cp.EOD_REPORT_PREFIX + "?" + SINCE_QUERY,
    cp.EOD_REPORT_PREFIX + "other?" + SINCE_QUERY,
    "/v1/helpers/eod-event-watcher-daily-report/%65vents?" + SINCE_QUERY,
    "/v1/helpers/other-script/events?" + SINCE_QUERY,
    "/v1/events?" + SINCE_QUERY,
    # No since, or one not in the ledger's form.
    EVENTS + "?since_id=1",
    EVENTS + "?limit=10",
    EVENTS + "?since=",
    EVENTS + "?since=yesterday",
    EVENTS + "?since=2026-12-18T21:00:00",
    EVENTS + "?since=2026-12-18+21:00",
    EVENTS + "?since=2026-12-18+21:00:00+OR+1",
    # A parameter the read does not take, or one twice.
    READ + "&x=1",
    READ + "&reason=OutOfBandChange",
    READ + "&cluster=prod",
    READ + "&since=2026-12-17+21:00:00",
    READ + "&since_id=1&since_id=2",
    READ + "&Since_id=1",
    # A cursor or a page size not in its form.
    READ + "&since_id=-1",
    READ + "&since_id=1e3",
    READ + "&since_id=" + "9" * 20,
    READ + "&limit=",
    READ + "&limit=10000",
    READ + "&limit=-1",
    # Not a query the strict parse takes, or not ASCII.
    READ + "&",
    READ + "&&limit=1",
    READ + "#frag",
    READ + "&limit=%E2%91%A0",
    EVENTS + "?since=2026-12-18 21:00:00",
)


class RouteAndGate(unittest.TestCase):
    def test_the_route_constants_are_the_clients(self):
        self.assertEqual("/v1/helpers/eod-event-watcher-daily-report/", cp.EOD_REPORT_PREFIX)
        self.assertEqual(client.EOD_REPORT_ROUTE_PREFIX + "events", EVENTS)
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(READ))
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(cp.EOD_REPORT_PREFIX))
        # The listener's route and query names, which the target is built for.
        self.assertEqual(findings_listener.EVENTS_PREFIX, cp.EOD_REPORT_LISTENER_ROUTE)
        (route,) = findings_listener.EVENTS_ROUTES
        self.assertEqual(set(route.query), set(cp.EOD_REPORT_QUERY_FORMS))
        self.assertEqual(findings_listener.QUERY_MAX_BYTES, cp.EOD_REPORT_QUERY_MAX_BYTES)
        self.assertEqual(SCRIPT, cp.EOD_REPORT_SCRIPT)
        self.assertEqual("helpers", cp.EOD_REPORT_PROFILE)

    def test_the_target_passes_only_the_three_parameters_rebuilt(self):
        self.assertEqual(f"/v1/events?{SINCE_QUERY}", cp.eod_report_target(READ))
        self.assertEqual(f"/v1/events?{SINCE_QUERY}", cp.eod_report_target(f"{EVENTS}?since=2026-12-18%2021:00:00"))
        self.assertEqual(f"/v1/events?{SINCE_QUERY}&since_id=42&limit=500", cp.eod_report_target(PAGED))
        # In a fixed order, whatever order they came in.
        self.assertEqual(
            f"/v1/events?{SINCE_QUERY}&since_id=7&limit=5",
            cp.eod_report_target(f"{EVENTS}?limit=5&since_id=7&{SINCE_QUERY}"),
        )
        for path in PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertIsNone(cp.eod_report_target(path))

    def test_the_permit_needs_the_script_the_profile_and_a_builtin_run(self):
        for path in (READ, PAGED):
            with self.subTest(admitted=path):
                self.assertTrue(cp.report_eod_report_permits(tick(), "GET", path))
        for name, task in (
            ("the sa-role-watch script", tick(trigger=dict(script="sa-role-watch"))),
            ("another script name", tick(trigger=dict(script="feedback-prompt"))),
            ("a script name with a suffix", tick(trigger=dict(script=SCRIPT + "-x"))),
            ("an empty script claim", tick(trigger=dict(script=""))),
            ("no script claim", types.SimpleNamespace(
                report_only=True, profile="helpers",
                trigger=types.SimpleNamespace(name=f"schedule/{SCRIPT}", origin="builtin", stream=SCRIPT),
            )),
            ("another profile", tick(profile="helpers-cluster")),
            ("the fleet-audit profile", tick(profile="fleet-audit")),
            ("a padded profile", tick(profile=" helpers")),
            ("no profile", tick(profile=None)),
            ("a user origin", tick(trigger=dict(origin="user"))),
            ("an empty origin", tick(trigger=dict(origin=""))),
            ("no trigger", tick(trigger=None)),
        ):
            with self.subTest(refused=name):
                self.assertFalse(cp.report_eod_report_permits(task, "GET", READ))
        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "get"):
            with self.subTest(method=method):
                self.assertFalse(cp.report_eod_report_permits(tick(), method, READ))
        for path in PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertFalse(cp.report_eod_report_permits(tick(), "GET", path))

    def test_the_task_gate_admits_the_report_credential_on_the_read_alone(self):
        for path in (READ, PAGED):
            with self.subTest(admitted=path):
                admitted, replies = admit(tick(), "GET", path)
                self.assertTrue(admitted, replies)
        refused = [
            ("POST", "/v1/exec"),
            ("GET", "/v1/a-route-added-later"),
            ("POST", "/v1/vcs/clone"),
            ("GET", cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE),
            ("POST", READ),
            ("PUT", READ),
            ("DELETE", READ),
        ] + [("GET", path) for path in PATH_VARIANTS]
        for method, path in refused:
            with self.subTest(refused=(method, path)):
                admitted, replies = admit(tick(), method, path)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
        for name, task in (
            ("the sa-role-watch script", tick(trigger=dict(script="sa-role-watch"))),
            ("another profile", tick(profile="fleet-audit")),
            ("an empty script claim", tick(trigger=dict(script=""))),
            ("not a built-in", tick(trigger=dict(origin="user"))),
            ("no trigger", tick(trigger=None)),
        ):
            with self.subTest(refused=name):
                admitted, replies = admit(task, "GET", READ)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_recap_claim_opens_no_sa_role_watch_read(self):
        for path in (
            cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE,
            cp.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE,
            cp.SA_ROLE_WATCH_IAM_POLICY_ROUTE + "?project=mgmt-proj",
        ):
            with self.subTest(path=path):
                self.assertFalse(cp.report_sa_role_watch_permits(tick(), "GET", path))
                admitted, replies = admit(tick(), "GET", path)
                self.assertFalse(admitted)

    def test_the_prefixes_are_apart(self):
        for other in (cp.SA_ROLE_WATCH_PREFIX, cp.FINDINGS_PREFIX, cp.AUDIT_REPORTS_PREFIX):
            with self.subTest(other=other):
                self.assertFalse(cp.EOD_REPORT_PREFIX.startswith(other))
                self.assertFalse(other.startswith(cp.EOD_REPORT_PREFIX.rstrip("/")))
        for path in (READ, PAGED, *PATH_VARIANTS):
            if path.startswith(cp.EOD_REPORT_PREFIX):
                with self.subTest(path=path):
                    self.assertFalse(cp.is_findings_path(path))
                    self.assertFalse(cp.findings_read_permits("GET", path))
                    self.assertIsNone(cp.sa_role_watch_route(path))

    def test_the_route_refuses_every_caller_but_the_scripts_report_credential(self):
        relay = FakeRelay()
        for name, task in (
            ("no task credential", None),
            ("a profile task with a target", tick(report_only=False, target=object())),
            ("a repository-read credential", tick(report_only=False, repo_read_only=True)),
            ("the sa-role-watch script's report credential", tick(trigger=dict(script="sa-role-watch"))),
            ("another profile's report credential", tick(profile="fleet-audit")),
            ("a non-builtin report credential", tick(trigger=dict(origin="user"))),
            ("no trigger", tick(trigger=None)),
        ):
            with self.subTest(refused=name):
                status, body = serve(task, "GET", READ, relay)
                self.assertEqual((403, cp.RULE_EOD_REPORT_ROUTE), (status, body["rule"]))
        for method in ("POST", "PUT", "DELETE"):
            with self.subTest(method=method):
                status, body = serve(tick(), method, READ, relay)
                self.assertEqual((403, cp.RULE_EOD_REPORT_ROUTE), (status, body["rule"]))
        for path in PATH_VARIANTS:
            if path.startswith(cp.EOD_REPORT_PREFIX):
                with self.subTest(path=path):
                    status, body = serve(tick(), "GET", path, relay)
                    self.assertEqual((403, cp.RULE_EOD_REPORT_ROUTE), (status, body["rule"]))
        self.assertEqual([], relay.targets, "a refused caller was relayed")

    def test_the_read_relays_the_rebuilt_target_and_the_answer(self):
        page = {"events": [{"id": 3, "message": "Back-off restarting failed container"}], "truncated": False, "next_since_id": 3}
        relay = FakeRelay(body=page)
        status, body = serve(tick(), "GET", f"{EVENTS}?limit=500&since_id=2&{SINCE_QUERY}", relay)
        self.assertEqual((200, page), (status, body))
        self.assertEqual([f"/v1/events?{SINCE_QUERY}&since_id=2&limit=500"], relay.targets)

    def test_the_listeners_status_comes_back(self):
        for status in (400, 404, 503):
            with self.subTest(status=status):
                answer = {"detail": "the events ledger cannot be read"}
                got = serve(tick(), "GET", READ, FakeRelay(status=status, body=answer))
                self.assertEqual((status, answer), got)

    def test_the_answer_is_redacted(self):
        secret = "ghp_" + "a" * 36
        page = {"events": [{"id": 1, "message": f"token {secret} leaked"}], "truncated": False, "next_since_id": 1}
        status, body = serve(tick(), "GET", READ, FakeRelay(body=page))
        self.assertEqual(200, status)
        self.assertNotIn(secret, json.dumps(body))

    def test_a_relay_that_fails_answers_with_nothing_of_the_listener(self):
        for raised, status, code in (
            (cp.FindingsRelayNotConfigured("no token"), 503, cp.FINDINGS_LISTENER_UNCONFIGURED_CODE),
            (cp.FindingsRelayTimeout("slow"), 504, cp.FINDINGS_LISTENER_TIMEOUT_CODE),
            (cp.FindingsRelayFault("the listener refused the broker's token (status 401)"), 502, cp.FINDINGS_LISTENER_FAILED_CODE),
        ):
            with self.subTest(raised=type(raised).__name__):
                got_status, body = serve(tick(), "GET", READ, FakeRelay(raises=raised))
                self.assertEqual((status, code), (got_status, body["code"]))
                self.assertNotIn(str(raised), json.dumps(body))
        status, body = serve(tick(), "GET", READ, None)
        self.assertEqual((503, cp.FINDINGS_LISTENER_UNCONFIGURED_CODE), (status, body["code"]))

    def test_the_client_sends_a_report_credential_on_the_read_alone(self):
        def segment(value: dict) -> str:
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        nats = {
            "type": "task", "tier": "unattended",
            "trigger": {"name": f"schedule/{SCRIPT}", "origin": "builtin", "stream": SCRIPT, "script": SCRIPT},
        }
        token = f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "task-token"
            token_file.write_text(token, encoding="utf-8")
            with mock.patch.dict(os.environ, {client.TASK_TOKEN_FILE_ENV: str(token_file)}):
                for path in (READ, PAGED, EVENTS):
                    with self.subTest(path=path):
                        self.assertEqual({client.TASK_CREDENTIAL_HEADER: token}, client.task_credential_headers(path))
                for path in (cp.EOD_REPORT_PREFIX, EVENTS + "/", "/v1/exec", "/v1/events", "/v1/helpers/other/events"):
                    with self.subTest(path=path):
                        self.assertEqual({}, client.task_credential_headers(path))


class TheRouteSwitch(unittest.TestCase):
    """The route answers only while CREDENTIAL_PROXY_EOD_REPORT_ROUTES is "1"."""

    def test_off_refuses_a_valid_claim(self):
        for value in (None, "", "0", "true", "yes", " 1", "1 "):
            env = {k: v for k, v in os.environ.items() if k != cp.EOD_REPORT_ROUTES_ENV}
            if value is not None:
                env[cp.EOD_REPORT_ROUTES_ENV] = value
            with mock.patch.dict(os.environ, env, clear=True):
                with self.subTest(value=value):
                    relay = FakeRelay()
                    self.assertFalse(cp.report_eod_report_permits(tick(), "GET", READ))
                    admitted, replies = admit(tick(), "GET", READ)
                    self.assertFalse(admitted)
                    self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
                    status, body = serve(tick(), "GET", READ, relay)
                    self.assertEqual((403, cp.RULE_EOD_REPORT_ROUTE), (status, body.get("rule")))
                    self.assertEqual([], relay.targets)

    def test_the_sa_role_watch_switch_does_not_turn_it_on(self):
        env = {k: v for k, v in os.environ.items() if k != cp.EOD_REPORT_ROUTES_ENV}
        env[cp.SA_ROLE_WATCH_ROUTES_ENV] = cp.SA_ROLE_WATCH_ROUTES_ON
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(cp.report_eod_report_permits(tick(), "GET", READ))

    def test_on_serves_a_valid_claim(self):
        with mock.patch.dict(os.environ, {cp.EOD_REPORT_ROUTES_ENV: "1"}):
            self.assertTrue(admit(tick(), "GET", READ)[0])
            status, body = serve(tick(), "GET", READ, FakeRelay())
            self.assertEqual(200, status, body)


class TheDispatch(unittest.TestCase):
    def test_do_get_sends_the_prefix_to_the_recap_handler(self):
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.path = READ
        handler.command = "GET"
        handler._authenticated = lambda: object()
        handler._refused_while_draining = lambda method: False
        handler._exec_pod_refuses = lambda method, principal: False
        called: list = []
        handler._handle_eod_report = lambda: called.append("eod")
        handler._handle_findings_read = lambda: called.append("findings")
        handler._handle_sa_role_watch = lambda: called.append("sa-role-watch")
        handler.do_GET()
        self.assertEqual(["eod"], called)

    def test_an_exec_pod_does_not_serve_it(self):
        self.assertFalse(cp.exec_pod_serves("GET", READ))


# The claims that the tick of AnAdmittedReadWritesTheAuditRecord carries beside
# the ones of `tick`, and the task keys that its record then holds.
AUDIT_TICK_CLAIMS = dict(task="task-7", jti="JTI7", tier="report")
AUDIT_TICK_KEYS = {
    "task": "task-7", "jti": "JTI7", "profile": "helpers", "tier": "report",
    "trigger": f"schedule/{SCRIPT}", "triggerOrigin": "builtin",
}


class AnAdmittedReadWritesTheAuditRecord(unittest.TestCase):
    """An admitted read leaves the broker's tool-execution audit record, with the task keys of its credential (#6674)."""

    def setUp(self):
        # The record of an answered read is an info line, and the broker logs at that level (DEFAULT_LOG_LEVEL).
        level = cp.LOGGER.level
        cp.LOGGER.setLevel(logging.INFO)
        self.addCleanup(cp.LOGGER.setLevel, level)
        self.audits = audit_records(self)

    def test_an_admitted_read_leaves_one_completed_record_with_the_task_keys(self):
        # `serve` puts a function that does nothing in the place of
        # _log_eod_report_read. This handler keeps the broker's own.
        principal = cp.Principal(workload="w", uid="u", role=cp.CALLER_ROLE_PROFILE, pod="p", pod_uid="u")
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.principal = dataclasses.replace(principal, task=tick(**AUDIT_TICK_CLAIMS))
        handler.command, handler.path = "GET", READ
        handler.findings_relay = relay = FakeRelay()
        handler.broker_role = "stateful"
        replies: list = []
        handler._json = lambda status, body: replies.append(int(status))
        handler._write_audit_report_answer = lambda status, payload: replies.append(int(status))
        handler._handle_eod_report()
        self.assertEqual([200], replies)
        self.assertEqual(1, len(relay.targets))
        (message, audit), = self.audits.pairs
        self.assertEqual("tool_execution_audit", audit["event_type"])
        self.assertEqual(
            (cp.EOD_REPORT_AUDIT_TOOL, cp.EOD_REPORT_AUDIT_SUBCOMMAND, "completed"),
            (audit["tool"], audit["subcommand"], audit["status"]),
        )
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual("p", audit["pod"])
        self.assertTrue(audit["request_id"])
        self.assertNotIn("rule", audit)
        self.assertTrue(message.startswith("eod-report-read GET path="), message)


if __name__ == "__main__":
    unittest.main()
