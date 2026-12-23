"""The schedule tool's surface and plumbing (docs/designs/scheduling-on-profiles.md §6).

This release reads and writes no schedule: every verb of `schedule` and its
`cronjob` alias fails closed with SCHEDULE_NOT_AVAILABLE and makes no call.
What it does carry is the verified requester and interactive claims, from a
profile worker's claims-only or task credential and from a session turn's
credential, to the schedule route's handler and to no other route's.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import credential_proxy
import credential_proxy_client
import mcp_policy
import schedule_tool
import task_credential
from credential_proxy import CredentialProxyHandler, Policy
from test_credential_proxy_profile import (
    CASES,
    CLAIMS_ONLY,
    DOC,
    FORGED_BODY_KEYS,
    POD,
    POD_UID,
    PROFILE_SA,
    REPORT,
    SCHEDULED,
    VALID,
    _RecordingExecutor,
    _StubAuthenticator,
    broker_route_paths,
    expected_task_keys,
    forged_request,
    task_keys_of,
)
import test_credential_proxy_session_credential as session_fixtures

ROUTE = schedule_tool.SCHEDULE_ROUTE
# A targeted task credential carrying the run claims, and one with a
# requester and no interactive.
INTERACTIVE_TASK = CASES["an interactive credential with its requester"]
REQUESTER_ALONE = CASES["a requester alone"]
TAMPERED = CASES["tampered after signing"]
UNTRUSTED = CASES["signed by an untrusted key, naming the trusted one"]
MCPRELAY_GO = Path(__file__).resolve().parents[3] / "a2a" / "worker-adapter" / "mcprelay.go"


def tools_call(tool, action, request_id=1, **arguments):
    return {
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": tool, "arguments": {"action": action, **arguments}},
    }


def not_available_text():
    return f"{schedule_tool.SCHEDULE_NOT_AVAILABLE}: {schedule_tool.SCHEDULE_NOT_AVAILABLE_TEXT}"


class ScheduleToolReplyTest(unittest.TestCase):
    """schedule_tool.reply: the surface, read from the message alone."""

    def test_every_verb_of_the_tool_and_its_alias_is_not_available(self):
        for tool in schedule_tool.TOOL_NAMES:
            for verb in schedule_tool.VERBS:
                with self.subTest(tool=tool, verb=verb):
                    rule, reply = schedule_tool.reply(tools_call(tool, verb, request_id=7, name="daily"))
                    self.assertEqual(schedule_tool.RULE_NOT_AVAILABLE, rule)
                    self.assertEqual(
                        {"jsonrpc": "2.0", "id": 7, "result": {
                            "isError": True, "content": [{"type": "text", "text": not_available_text()}],
                        }},
                        reply,
                    )

    def test_a_call_with_odd_arguments_is_not_available_too(self):
        # Fails closed whatever it is asked: no argument is read in this release.
        for params in ({"name": "schedule"}, {"name": "cronjob", "arguments": "x"},
                       {"name": "schedule", "arguments": {"action": "resnap"}}):
            with self.subTest(params=params):
                rule, reply = schedule_tool.reply({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                self.assertEqual(schedule_tool.RULE_NOT_AVAILABLE, rule)
                self.assertTrue(reply["result"]["isError"])

    def test_the_verbs_and_names_are_the_designs(self):
        self.assertEqual(
            ("list", "get", "history", "create", "update", "pause", "resume", "delete", "run"), schedule_tool.VERBS
        )
        self.assertEqual(("schedule", "cronjob"), schedule_tool.TOOL_NAMES)

    def test_tools_list_offers_the_tool_and_its_alias_with_one_schema(self):
        _, reply = schedule_tool.reply({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = reply["result"]["tools"]
        self.assertEqual(["schedule", "cronjob"], [tool["name"] for tool in tools])
        schema = tools[0]["inputSchema"]
        self.assertEqual(schema, tools[1]["inputSchema"])
        self.assertEqual(["action"], schema["required"])
        self.assertEqual(list(schedule_tool.VERBS), schema["properties"]["action"]["enum"])
        self.assertFalse(schema["additionalProperties"])
        for tool in tools:
            # The model is told what the tool does now: the actions it serves,
            # that create and update go through the person's confirm, and that
            # run asks for one run now.
            for word in ("list", "pause", "resume", "delete", "create", "confirm", "run", "still going"):
                self.assertIn(word, tool["description"])
            self.assertNotIn(schedule_tool.SCHEDULE_NOT_AVAILABLE, tool["description"])

    def test_the_name_is_asked_for_every_action_but_list(self):
        # create takes its name from the call (the gateway refuses one with
        # none), so the schema never tells the model to leave it out.
        description = schedule_tool.INPUT_SCHEMA["properties"]["name"]["description"]
        self.assertEqual("The schedule's name, for every action but list.", description)
        self.assertNotIn("create", description)

    def test_initialize_and_ping_are_answered(self):
        _, reply = schedule_tool.reply({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual("schedule", reply["result"]["serverInfo"]["name"])
        self.assertEqual({"tools": {}}, reply["result"]["capabilities"])
        self.assertEqual((schedule_tool.METHOD_PING, {"jsonrpc": "2.0", "id": 3, "result": {}}),
                         schedule_tool.reply({"jsonrpc": "2.0", "id": 3, "method": "ping"}))
        self.assertEqual((schedule_tool.METHOD_INITIALIZED, None),
                         schedule_tool.reply({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_another_tool_method_or_shape_is_refused(self):
        for message, rule in (
            (tools_call("gke", "list"), schedule_tool.RULE_TOOL),
            ({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, schedule_tool.RULE_METHOD),
            ({"jsonrpc": "2.0", "method": "notifications/cancelled"}, schedule_tool.RULE_METHOD),
            (None, schedule_tool.RULE_UNREADABLE),
            ({"jsonrpc": "2.0", "id": 1}, schedule_tool.RULE_UNREADABLE),
        ):
            with self.subTest(message=message):
                got, reply = schedule_tool.reply(message)
                self.assertEqual(rule, got)
                self.assertNotIn(schedule_tool.SCHEDULE_NOT_AVAILABLE, json.dumps(reply))

    def test_only_true_arms_it(self):
        self.assertTrue(schedule_tool.enabled({"A2A_MINT_RUN_CLAIMS": "true"}))
        for value in ("", "True", "1", "yes", " true"):
            with self.subTest(value=value):
                self.assertFalse(schedule_tool.enabled({"A2A_MINT_RUN_CLAIMS": value}))
        self.assertFalse(schedule_tool.enabled({}))

    def test_the_route_is_matched_whole(self):
        self.assertTrue(schedule_tool.is_route("/v1/mcp/schedule"))
        for path in ("/v1/mcp/schedule/", "/v1/mcp/schedules", "/v1/mcp/schedule?x=1", "/v1/mcp/schedule/x"):
            with self.subTest(path=path):
                self.assertFalse(schedule_tool.is_route(path))

    def test_the_route_is_one_name_across_the_broker_the_client_and_the_relay(self):
        self.assertEqual(mcp_policy.MCP_RELAY_PREFIX + schedule_tool.SCHEDULE_SERVER, ROUTE)
        self.assertEqual(credential_proxy_client.SCHEDULE_ROUTE, ROUTE)
        self.assertIn(f'scheduleRelayServer = "{schedule_tool.SCHEDULE_SERVER}"', MCPRELAY_GO.read_text(encoding="utf-8"))
        # No relayed server can take the name.
        self.assertIsNone(mcp_policy.server(schedule_tool.SCHEDULE_SERVER))


class _ScheduleRouteBase(unittest.TestCase):
    """A real broker on a socket; every client a schedule call could use is a spy."""

    ATTRIBUTES = (
        "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate",
        "session_gate", "schedule_tool_enabled", "api_relay", "report_store",
    )

    def setUp(self):
        for attribute in self.ATTRIBUTES:
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.executor = _RecordingExecutor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.profile_gate = None
        CredentialProxyHandler.session_gate = None
        CredentialProxyHandler.schedule_tool_enabled = True
        # The clients a schedule verb could reach: the Cloud relay, the report
        # store's relay, any urllib or HTTPS call (a Kubernetes API read or
        # write among them), and the executor (kubectl).
        self.api_relay = mock.Mock(name="api_relay")
        self.report_store = mock.Mock(name="report_store")
        CredentialProxyHandler.api_relay = self.api_relay
        CredentialProxyHandler.report_store = self.report_store
        urlopen = mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("urlopen called"))
        https = mock.patch.object(http.client, "HTTPSConnection", side_effect=AssertionError("HTTPS called"))
        self.urlopen = urlopen.start()
        self.https = https.start()
        self.addCleanup(urlopen.stop)
        self.addCleanup(https.stop)
        # What the schedule route's handler saw.
        self.seen = []
        original = CredentialProxyHandler._handle_schedule_tool
        test = self

        def spy(handler):
            test.seen.append(handler.principal.schedule_claims if handler.principal else None)
            return original(handler)

        patcher = mock.patch.object(CredentialProxyHandler, "_handle_schedule_tool", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Which paths entered the MCP relay's handler.
        self.relayed = []
        relay = CredentialProxyHandler._handle_mcp_relay

        def relay_spy(handler):
            test.relayed.append(handler.path)
            return relay(handler)

        patcher = mock.patch.object(CredentialProxyHandler, "_handle_mcp_relay", relay_spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def call(self, message, token=None, path=ROUTE, method="POST"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        body = json.dumps(message).encode("utf-8") if message is not None else None
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else {}

    def assert_no_call_left_the_broker(self):
        self.assertEqual([], self.executor.calls)
        self.assertEqual([], self.api_relay.mock_calls)
        self.assertEqual([], self.report_store.mock_calls)
        self.urlopen.assert_not_called()
        self.https.assert_not_called()

    def assert_not_available(self, status, body, request_id=1):
        self.assertEqual(200, status, body)
        self.assertEqual(schedule_tool.not_available(request_id), body)

    def audited(self, send):
        """What ``send`` returns, and the message and the mapping of each tool-execution audit record it left.

        The route writes its line before its answer, so each is here when ``send`` returns.
        """
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            answer = send()
        pairs = [(record.getMessage(), getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None)) for record in logs.records]
        return answer, [
            (message, audit) for message, audit in pairs
            if audit and audit.get("event_type") == credential_proxy.TOOL_EXECUTION_AUDIT_EVENT
        ]


class ProfileScheduleRouteTest(_ScheduleRouteBase):
    """A profile worker on the schedule route, with each kind of credential."""

    def setUp(self):
        super().setUp()
        self.principal = credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        self.now = CLAIMS_ONLY["now"]
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(DOC["trusted"]),
            identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")},
            max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: self.now,
        )

    def verified(self, case):
        return task_credential.verify(
            case["token"], tuple(DOC["trusted"]), case["now"], DOC["max_lifetime_seconds"], DOC["skew_seconds"],
        )

    def test_every_verb_fails_closed_and_makes_no_call(self):
        for token in (CLAIMS_ONLY["token"], None):
            for tool in schedule_tool.TOOL_NAMES:
                for verb in schedule_tool.VERBS:
                    with self.subTest(token=token is not None, tool=tool, verb=verb):
                        self.assert_not_available(*self.call(tools_call(tool, verb, name="daily", schedule="0 6 * * *")))
        self.assert_no_call_left_the_broker()

    def test_the_handler_gets_the_claims_only_credentials_requester_and_interactive(self):
        claims = self.verified(CLAIMS_ONLY)
        self.assertTrue(claims.claims_only)
        self.assert_not_available(*self.call(tools_call("schedule", "create"), token=CLAIMS_ONLY["token"]))
        self.assertEqual([credential_proxy.ScheduleClaims(requester=claims.requester, interactive=True)], self.seen)
        self.assert_no_call_left_the_broker()

    def test_the_handler_gets_a_task_credentials_run_claims(self):
        for case, interactive in ((INTERACTIVE_TASK, True), (REQUESTER_ALONE, False)):
            with self.subTest(case=case["name"]):
                self.seen.clear()
                self.now = case["now"]
                claims = self.verified(case)
                status, body = self.call(tools_call("cronjob", "list"), token=case["token"])
                if interactive:
                    # A targeted credential (a turn that names a cluster) gets
                    # the broker's own refusal, never relayed.
                    self.assertEqual((200, schedule_tool.targeted(1)), (status, body))
                else:
                    self.assert_not_available(status, body)
                self.assertEqual(
                    [credential_proxy.ScheduleClaims(requester=claims.requester, interactive=interactive)], self.seen
                )
        self.assert_no_call_left_the_broker()

    def test_a_claimless_credential_or_none_gives_the_handler_none(self):
        for token in (None, VALID["token"]):
            with self.subTest(token=token is not None):
                self.seen.clear()
                self.now = VALID["now"]
                self.assert_not_available(*self.call(tools_call("schedule", "run"), token=token))
                self.assertEqual([None], self.seen)

    def test_a_forged_credential_is_refused_before_the_handler(self):
        for case in (TAMPERED, UNTRUSTED):
            with self.subTest(case=case["name"]):
                self.now = case["now"]
                status, body = self.call(tools_call("schedule", "create"), token=case["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertEqual([], self.seen)
        self.assert_no_call_left_the_broker()

    def test_a_report_credential_is_refused_on_the_schedule_route(self):
        # REPORT_CREDENTIAL_ROUTES holds a report credential to the audit-report
        # routes; the schedule route is not one of them.
        self.now = REPORT["now"]
        # Bound at the unattended tier it names, so only the route can refuse it.
        CredentialProxyHandler.profile_gate.identities = {
            PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended"),
        }
        self.assertTrue(CredentialProxyHandler.profile_gate.admit(self.principal, REPORT["token"]).task.report_only)
        self.assertFalse(credential_proxy.report_credential_permits("POST", ROUTE))
        status, body = self.call(tools_call("schedule", "list"), token=REPORT["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.seen)
        self.assert_no_call_left_the_broker()

    def test_no_other_route_admits_the_claims(self):
        # Every route the broker has, with the claims-only credential: the
        # admitted principal carries schedule_claims on the schedule route
        # alone, and is otherwise exactly what it was (no task, no caller).
        admitted = []
        original = CredentialProxyHandler._authenticated

        def spy(handler):
            principal = original(handler)
            admitted.append((handler.path, principal))
            return principal

        paths = sorted(set(broker_route_paths()) | {ROUTE, ROUTE + "/", ROUTE + "s", ROUTE + "?x=1"})
        self.assertIn(ROUTE, paths)
        with mock.patch.object(CredentialProxyHandler, "_authenticated", spy):
            for path in paths:
                self.call({}, token=CLAIMS_ONLY["token"], path=path)
        claims = self.verified(CLAIMS_ONLY)
        for path, principal in admitted:
            if principal is None:
                continue
            with self.subTest(path=path):
                want = (credential_proxy.ScheduleClaims(claims.requester, True) if path == ROUTE else None)
                self.assertEqual(want, principal.schedule_claims)
                self.assertIsNone(principal.task)
                self.assertIsNone(principal.caller)
        self.assertIn(ROUTE, [path for path, principal in admitted if principal is not None])

    def test_the_gate_carries_nothing_unless_asked(self):
        gate = CredentialProxyHandler.profile_gate
        self.assertEqual(self.principal, gate.admit(self.principal, CLAIMS_ONLY["token"]))
        self.now = INTERACTIVE_TASK["now"]
        self.assertIsNone(gate.admit(self.principal, INTERACTIVE_TASK["token"]).schedule_claims)

    def test_off_it_is_not_offered_and_answers_as_an_unknown_server(self):
        CredentialProxyHandler.schedule_tool_enabled = False
        for token in (None, CLAIMS_ONLY["token"]):
            for message in ({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                            tools_call("schedule", "list")):
                with self.subTest(token=token is not None, method=message["method"]):
                    got = self.call(message, token=token)
                    self.assertEqual(self.call(message, token=token, path=mcp_policy.MCP_RELAY_PREFIX + "nosuch"), got)
                    self.assertEqual(403, got[0], got)
                    # A profile worker reaches the relay only with a task; a
                    # claims-only credential is none.
                    self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, got[1].get("rule"), got)
                    self.assertNotIn("schedule", json.dumps(got[1].get("result", {})))
        self.assertNotIn(ROUTE, self.relayed, "the schedule route entered the relay")
        self.assert_no_call_left_the_broker()

    def test_an_older_worker_sends_no_credential_and_gets_the_same_contract(self):
        # A worker that predates the route withholds its claims-only credential
        # here, as everywhere. The broker then holds no claims and answers
        # exactly what it answers with them: SCHEDULE_NOT_AVAILABLE, a tool
        # result with isError on HTTP 200. The write change keeps that code
        # for every verb it doesn't serve.
        with_claims = self.call(tools_call("schedule", "create", request_id=9), token=CLAIMS_ONLY["token"])
        without = self.call(tools_call("schedule", "create", request_id=9), token=None)
        self.assertEqual(with_claims, without)
        self.assertEqual(
            (200, {"jsonrpc": "2.0", "id": 9, "result": {"isError": True, "content": [{
                "type": "text",
                "text": "SCHEDULE_NOT_AVAILABLE: The schedule tool is not available on this install right now, "
                        "and nothing was changed.",
            }]}}),
            without,
        )
        self.assertEqual([credential_proxy.ScheduleClaims(self.verified(CLAIMS_ONLY).requester, True), None], self.seen)

    def test_initialize_list_and_notification_answer_over_the_route(self):
        status, body = self.call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(200, status, body)
        self.assertEqual("schedule", body["result"]["serverInfo"]["name"])
        status, body = self.call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(["schedule", "cronjob"], [tool["name"] for tool in body["result"]["tools"]])
        status, body = self.call({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((202, {}), (status, body))
        status, body = self.call({"jsonrpc": "2.0", "method": "notifications/cancelled"})
        self.assertEqual(403, status, body)
        self.assertEqual(schedule_tool.RULE_METHOD, body.get("rule"))
        self.assert_no_call_left_the_broker()

    def test_a_fault_on_the_route_counts_as_an_mcp_relay_fault(self):
        self.assertEqual(credential_proxy.BROKER_FAILURE_API_RELAY_FAILED, credential_proxy._route_failure_kind(ROUTE))
        self.assertEqual(credential_proxy._route_failure_kind(mcp_policy.MCP_RELAY_PREFIX + "x"),
                         credential_proxy._route_failure_kind(ROUTE))

    def test_the_route_admits_the_profile_and_session_roles_alone(self):
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_SESSION, credential_proxy.CALLER_ROLE_PROFILE),
            credential_proxy.required_roles(ROUTE),
        )
        for path in (ROUTE + "s", ROUTE + "/x"):
            with self.subTest(path=path):
                self.assertEqual(credential_proxy.required_roles(mcp_policy.MCP_RELAY_PREFIX + "x"),
                                 credential_proxy.required_roles(path))

    # -- the audit record (#6674) ------------------------------------------------

    def raw(self, content_length):
        """A request whose Content-Length is the text given, with the body `{}`; the status."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.putrequest("POST", ROUTE)
        connection.putheader("Content-Length", content_length)
        connection.endheaders()
        connection.send(b"{}")
        response = connection.getresponse()
        response.read()
        return response.status

    def test_each_answer_writes_one_audit_record(self):
        for name, message, http_status, word, rule, subcommand in (
            ("a verb", tools_call("schedule", "create"), 200, "blocked", schedule_tool.RULE_NOT_AVAILABLE, "create"),
            ("the alias", tools_call("cronjob", "list"), 200, "blocked", schedule_tool.RULE_NOT_AVAILABLE, "list"),
            ("an action outside the verbs", tools_call("schedule", "a-forged-action"), 200, "blocked",
             schedule_tool.RULE_NOT_AVAILABLE, "other"),
            ("another tool", tools_call("a-forged-tool", "list"), 200, "blocked", schedule_tool.RULE_TOOL, "other"),
            ("another method", {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, 200, "blocked",
             schedule_tool.RULE_METHOD, "other"),
            ("a refused notification", {"jsonrpc": "2.0", "method": "notifications/cancelled"}, 403, "blocked",
             schedule_tool.RULE_METHOD, "other"),
            ("no message", [], 200, "blocked", schedule_tool.RULE_UNREADABLE, "other"),
            ("initialize", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, 200, "completed", None, "other"),
            ("ping", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, 200, "completed", None, "other"),
            ("tools/list", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, 200, "completed", None, "other"),
            ("the notification", {"jsonrpc": "2.0", "method": "notifications/initialized"}, 202, "completed", None, "other"),
        ):
            with self.subTest(name):
                (status, _), audits = self.audited(lambda: self.call(message))
                self.assertEqual(http_status, status)
                ((text, audit),) = audits
                self.assertEqual(
                    ("tool_execution_audit", "schedule", subcommand, word, rule),
                    (audit["event_type"], audit["tool"], audit["subcommand"], audit["status"], audit.get("rule")),
                )
                self.assertTrue(audit["request_id"])
                self.assertEqual(POD, audit["pod"])
                self.assertNotIn("forged", json.dumps(audit))
                # The line's text is as it was.
                self.assertTrue(text.startswith(f"schedule request_id={audit['request_id']} principal={PROFILE_SA} rule="), text)
        for name, content_length, http_status in (("no number", "abc", 400), ("over the cap", str(2 << 20), 413)):
            with self.subTest(name):
                status, audits = self.audited(lambda: self.raw(content_length))
                self.assertEqual(http_status, status)
                ((text, audit),) = audits
                self.assertEqual(("schedule", "other", "rejected"), (audit["tool"], audit["subcommand"], audit["status"]))
                self.assertEqual(f"schedule rejected request_id={audit['request_id']} reason=content-length", text)
        self.assert_no_call_left_the_broker()

    def test_the_refusal_rules_are_the_rules_of_the_tool(self):
        # Every rule of the tool is a refusal but the gateway's own relayed
        # answer, which is a completed call.
        rules = {value for name, value in vars(schedule_tool).items() if name.startswith("RULE_")}
        self.assertIn(schedule_tool.RULE_RELAYED, rules)
        self.assertEqual(rules - {schedule_tool.RULE_RELAYED}, set(credential_proxy.SCHEDULE_AUDIT_REFUSAL_RULES))
        self.assertEqual("schedule", credential_proxy.SCHEDULE_AUDIT_TOOL)

    def test_the_subcommand_is_a_verb_of_the_tool_or_the_fixed_word(self):
        for tool in schedule_tool.TOOL_NAMES:
            for verb in schedule_tool.VERBS:
                self.assertEqual(verb, credential_proxy.schedule_audit_subcommand(tools_call(tool, verb)))
        for message in (
            None, [], "text", {}, {"method": "tools/list"}, {"method": "tools/call"}, {"method": "tools/call", "params": []},
            {"method": "tools/call", "params": {"name": ["schedule"]}},
            {"method": "tools/call", "params": {"name": "schedule"}},
            {"method": "tools/call", "params": {"name": "schedule", "arguments": "list"}},
            {"method": "tools/call", "params": {"name": "schedule", "arguments": {"action": ["list"]}}},
            {"method": "tools/call", "params": {"name": "schedule", "arguments": {"action": "List"}}},
            {"method": "ping", "params": {"name": "schedule", "arguments": {"action": "list"}}},
            tools_call("a-forged-tool", "list"),
        ):
            with self.subTest(message=message):
                self.assertEqual(credential_proxy.LABEL_OTHER, credential_proxy.schedule_audit_subcommand(message))

    def test_the_record_has_the_task_keys_of_the_callers_credential(self):
        self.now = SCHEDULED["now"]
        for name, token, expected in (
            ("a builtin schedule trigger", SCHEDULED["token"], {
                "task": "task-1", "jti": expected_task_keys(SCHEDULED)["jti"], "profile": "auditor", "tier": "read",
                "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            }),
            ("no trigger", VALID["token"], {
                "task": "task-1", "jti": expected_task_keys(VALID)["jti"], "profile": "auditor", "tier": "read",
            }),
            ("no credential", None, {}),
            # The gate admits a claims-only credential as no task, so it gives no key.
            ("a claims-only credential", CLAIMS_ONLY["token"], {}),
        ):
            # On, the verb fails closed; off, the route answers the relay's refusal: a blocked record each.
            for enabled in (True, False):
                with self.subTest(name, enabled=enabled):
                    CredentialProxyHandler.schedule_tool_enabled = enabled
                    _, audits = self.audited(lambda: self.call(tools_call("schedule", "list"), token=token))
                    ((_, audit),) = audits
                    self.assertEqual(expected, task_keys_of(audit))
                    self.assertEqual(("schedule", "list", "blocked"), (audit["tool"], audit["subcommand"], audit["status"]))
                    self.assertTrue(audit["rule"])
        self.assertTrue(expected_task_keys(SCHEDULED)["jti"])

    def test_the_task_keys_never_come_from_the_request(self):
        self.now = SCHEDULED["now"]
        message = tools_call("schedule", "list", **FORGED_BODY_KEYS)
        for token, expected in ((SCHEDULED["token"], expected_task_keys(SCHEDULED)), (None, {})):
            with self.subTest(token=token is not None):
                status, audits = self.audited(
                    lambda: forged_request(self.server.server_port, "POST", ROUTE, token, message)
                )
                self.assertEqual(200, status)
                ((text, audit),) = audits
                self.assertEqual(expected, task_keys_of(audit))
                self.assertNotIn("forged", (text + json.dumps(audit)).lower())

    def test_a_credential_that_fails_its_checks_leaves_no_audit_record(self):
        for case in (TAMPERED, UNTRUSTED):
            with self.subTest(case=case["name"]):
                self.now = case["now"]
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, body = self.call(tools_call("schedule", "list", **FORGED_BODY_KEYS), token=case["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(1, sum(r.getMessage().startswith("refused a task credential ") for r in logs.records))
                self.assertEqual([], [r for r in logs.records if getattr(r, credential_proxy.AUDIT_EXTRA_KEY, None)])
                self.assertNotIn("forged", "\n".join(r.getMessage() for r in logs.records).lower())
        self.assertEqual([], self.seen)


class SessionScheduleRouteTest(_ScheduleRouteBase):
    """A session turn on the schedule route, with its session-key credential."""

    def setUp(self):
        super().setUp()
        self.now = session_fixtures.SESSION["now"]
        self.revocations = session_fixtures.FakeRevocations.start(self)
        self.principal = credential_proxy.Principal(
            workload=session_fixtures.SESSION_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SESSION,
            pod=session_fixtures.SESSION_POD, pod_uid=session_fixtures.POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        CredentialProxyHandler.session_gate = credential_proxy.SessionTurnGate(
            trusted=session_fixtures.SESSION_KEYS, max_lifetime_raw=f"{session_fixtures.DOC['max_lifetime_seconds']}s",
            clock=lambda: self.now, revocation_socket=self.revocations.server_address,
        )

    def test_the_handler_gets_the_session_credentials_requester_and_interactive(self):
        claims = task_credential.verify_session(
            session_fixtures.SESSION["token"], session_fixtures.SESSION_KEYS, self.now,
            session_fixtures.MAX_LIFETIME, session_fixtures.SKEW,
        )
        for tool in schedule_tool.TOOL_NAMES:
            for verb in schedule_tool.VERBS:
                with self.subTest(tool=tool, verb=verb):
                    self.assert_not_available(*self.call(tools_call(tool, verb), token=session_fixtures.SESSION["token"]))
        want = credential_proxy.ScheduleClaims(requester=claims.requester, interactive=True)
        self.assertEqual([want] * len(schedule_tool.TOOL_NAMES) * len(schedule_tool.VERBS), self.seen)
        self.assert_no_call_left_the_broker()

    def test_no_credential_gives_the_handler_none(self):
        self.assert_not_available(*self.call(tools_call("schedule", "list")))
        self.assertEqual([None], self.seen)

    def test_a_revoked_or_foreign_key_credential_is_refused_before_the_handler(self):
        self.revocations.answer = (200, b'{"ok":false,"reason":"its turn has ended"}')
        status, body = self.call(tools_call("schedule", "create"), token=session_fixtures.SESSION["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"))
        self.revocations.answer = (200, b'{"ok":true}')
        status, body = self.call(tools_call("schedule", "create"), token=session_fixtures.DISPATCHER["token"])
        self.assertEqual(403, status, body)
        self.assertEqual([], self.seen)
        self.assert_no_call_left_the_broker()

    def test_exec_never_sees_the_session_claims(self):
        admitted = []
        original = CredentialProxyHandler._authenticated

        def spy(handler):
            principal = original(handler)
            admitted.append(principal)
            return principal

        with mock.patch.object(CredentialProxyHandler, "_authenticated", spy):
            self.call({"argv": ["kubectl", "version", "--client"]}, token=session_fixtures.SESSION["token"], path="/v1/exec")
        self.assertEqual(1, len(admitted))
        self.assertIsNone(admitted[0].schedule_claims)
        self.assertEqual(self.principal, admitted[0])

    def test_off_a_session_caller_never_enters_the_relay(self):
        CredentialProxyHandler.schedule_tool_enabled = False
        for token in (None, session_fixtures.SESSION["token"]):
            with self.subTest(token=token is not None):
                status, body = self.call({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=token)
                self.assertEqual(403, status, body)
                self.assertEqual(mcp_policy.RULE_SERVER, body.get("rule"), body)
        self.assertEqual([], self.relayed)
        # The rest of the relay stays closed to the role, as before.
        status, body = self.call({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 path=mcp_policy.MCP_RELAY_PREFIX + "developer_knowledge")
        self.assertEqual((403, "CALLER_ROLE_FORBIDDEN"), (status, body.get("code")))
        self.assertEqual([], self.relayed)
        self.assert_no_call_left_the_broker()

    def test_the_session_gate_carries_nothing_unless_asked(self):
        gate = CredentialProxyHandler.session_gate
        self.assertIs(self.principal, gate.admit(self.principal, session_fixtures.SESSION["token"]))

    def test_a_session_callers_audit_record_has_no_task_key(self):
        # The session gate gives a caller no task, with its credential or with none.
        for token in (None, session_fixtures.SESSION["token"]):
            with self.subTest(token=token is not None):
                (status, _), audits = self.audited(lambda: self.call(tools_call("schedule", "list"), token=token))
                self.assertEqual(200, status)
                ((_, audit),) = audits
                self.assertEqual({}, task_keys_of(audit))
                # With its credential, a session caller's own turn is relayed,
                # and this fixture runs no relay, so the call goes unanswered;
                # with none, the tool refuses it. Both are refusals.
                rule = schedule_tool.RULE_UNANSWERED if token is not None else schedule_tool.RULE_NOT_AVAILABLE
                self.assertEqual(
                    ("schedule", "list", "blocked", rule, session_fixtures.SESSION_POD),
                    (audit["tool"], audit["subcommand"], audit["status"], audit["rule"], audit["pod"]),
                )


class RouteSourceTest(unittest.TestCase):
    def test_the_schedule_route_is_dispatched_before_the_mcp_relay(self):
        # The relay would answer it as an unknown server; the dispatch order is
        # what makes the route the tool's.
        source = Path(credential_proxy.__file__).read_text(encoding="utf-8")
        bodies = [part.split("\n    def ", 1)[0] for part in source.split("    def do_POST(self)")[1:]]
        (body,) = [part for part in bodies if "self._handle_mcp_relay()" in part]
        self.assertLess(body.index("schedule_tool.is_route(self.path)"), body.index("self._handle_mcp_relay()"))
        self.assertTrue(re.search(r"schedule_tool_enabled = schedule_tool\.enabled\(os\.environ\)", source))




class _StubRelay:
    """The revocation process's POST /schedule on a unix socket: records each request, answers as told."""

    def __init__(self, test, status=200, body=b'{"code":"ok","text":"done","result":{"name":"daily"}}'):
        import socketserver
        import tempfile
        from http.server import BaseHTTPRequestHandler

        import shutil

        directory = tempfile.mkdtemp(dir=__import__("os").environ.get("TMPDIR") or None)
        # Cleanups run last-added first, so the directory and its socket go
        # after the server has shut down and closed.
        test.addCleanup(shutil.rmtree, directory, True)
        self.path = directory + "/relay.sock"
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                stub.requests.append((self.path, json.loads(self.rfile.read(length))))
                self.send_response(stub.status)
                self.send_header("Content-Length", str(len(stub.body)))
                self.end_headers()
                self.wfile.write(stub.body)

            def log_message(self, *args):
                pass

            def address_string(self):
                return "relay"

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.status, self.body = status, body
        self.server = Server(self.path, Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)


class RelayedScheduleRouteTest(ProfileScheduleRouteTest):
    """A person's own turn's call is relayed to the gateway; anything else is not."""

    ATTRIBUTES = _ScheduleRouteBase.ATTRIBUTES + ("schedule_relay_socket",)

    def relay(self, **kwargs):
        stub = _StubRelay(self, **kwargs)
        CredentialProxyHandler.schedule_relay_socket = stub.path
        return stub

    def test_a_claims_only_call_is_relayed_with_the_pod_and_the_credential(self):
        stub = self.relay()
        status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "run", name="daily"), token=CLAIMS_ONLY["token"])
        self.assertEqual(200, status, body)
        self.assertFalse(body["result"]["isError"], body)
        self.assertEqual("done", body["result"]["content"][0]["text"])
        self.assertIn('"daily"', body["result"]["content"][1]["text"])
        self.assertEqual(1, len(stub.requests))
        path, request = stub.requests[0]
        self.assertEqual("/schedule", path)
        self.assertEqual(POD, request["pod"])
        self.assertEqual(CLAIMS_ONLY["token"], request["ask"]["credential"])
        self.assertEqual("run", request["ask"]["action"])
        self.assertEqual("daily", request["ask"]["arguments"]["name"])
        self.assert_no_call_left_the_broker()

    def test_a_refusal_is_an_error_result_naming_its_code(self):
        self.relay(body=b'{"code":"confirm_not_available","text":"needs your confirm"}')
        status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "create", name="daily"), token=CLAIMS_ONLY["token"])
        self.assertEqual(200, status, body)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual("confirm_not_available: needs your confirm", body["result"]["content"][0]["text"])

    def test_no_answer_from_the_relay_is_not_available(self):
        for kwargs in ({"status": 503, "body": b'{"ok":false}'}, {"body": b"not json"}, {"body": b'{"code":1}'}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                self.relay(**kwargs)
                self.assert_not_available(*self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "list"), token=CLAIMS_ONLY["token"]))

    def test_a_malformed_call_is_the_callers_input_not_the_tool_being_unavailable(self):
        # The relay's 400 (too large, or an ask it can't parse) is the
        # caller's malformed call, answered as such, never as the tool
        # being unavailable.
        self.relay(status=400, body=b'{"ok":false,"error":"the request is unreadable or too large"}')
        status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "list"), token=CLAIMS_ONLY["token"])
        self.assertEqual(200, status, body)
        self.assertEqual(schedule_tool.malformed(1), body)
        self.assertTrue(body["result"]["content"][0]["text"].startswith(schedule_tool.SCHEDULE_INVALID + ":"), body)
        # Arguments that aren't plain JSON are refused here, never sent.
        stub = self.relay()
        status, body = self.call(
            tools_call(schedule_tool.TOOL_SCHEDULE, "create", name="daily", parameters={"n": float("nan")}),
            token=CLAIMS_ONLY["token"],
        )
        self.assertEqual(200, status, body)
        self.assertEqual(schedule_tool.malformed(1), body)
        self.assertEqual([], stub.requests)

    def test_only_a_persons_own_turn_is_relayed(self):
        stub = self.relay()
        for token in (None, REQUESTER_ALONE["token"]):
            with self.subTest(token=token is not None):
                self.assert_not_available(*self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "run", name="daily"), token=token))
        # An action that isn't one of the verbs, or a call of another shape.
        self.assert_not_available(*self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "explode", name="daily"), token=CLAIMS_ONLY["token"]))
        self.assertEqual([], stub.requests)

    def test_a_targeted_credential_is_refused_here_and_never_relayed(self):
        # A person's turn that names a cluster carries a targeted, interactive
        # credential with a requester. The gateway serves claims-only ones
        # alone, so the broker says so itself and sends nothing over the bus.
        stub = self.relay()
        self.now = INTERACTIVE_TASK["now"]
        status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "pause", name="daily"), token=INTERACTIVE_TASK["token"])
        self.assertEqual(200, status, body)
        self.assertTrue(body["result"]["isError"])
        self.assertTrue(body["result"]["content"][0]["text"].startswith(schedule_tool.SCHEDULE_REFUSED + ":"), body)
        self.assertIn("names no cluster", body["result"]["content"][0]["text"])
        self.assertEqual([], stub.requests)


    def audit_rule(self, message, token):
        """The rule the broker's schedule audit line names for one call.

        Also holds the line to one tool-execution audit record whose status
        is blocked for a refusal and completed for the gateway's own answer.
        """
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            self.call(message, token=token)
        rules = [line.split("rule=", 1)[1] for line in logs.output if "schedule request_id=" in line]
        self.assertEqual(1, len(rules), logs.output)
        audits = [
            getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None) for record in logs.records
            if "schedule request_id=" in record.getMessage()
        ]
        self.assertEqual(1, len(audits), logs.output)
        expected = "completed" if rules[0] == schedule_tool.RULE_RELAYED else "blocked"
        self.assertEqual(expected, audits[0]["status"])
        if expected == "blocked":
            self.assertEqual(rules[0], audits[0]["rule"])
        return rules[0]

    def test_the_audit_line_says_who_answered(self):
        # The gateway's answer, a targeted credential refused here, and no
        # answer from the relay each get their own audit rule, so a relay
        # outage that failed closed never reads as a call the gateway answered.
        self.relay()
        self.assertEqual(
            schedule_tool.RULE_RELAYED,
            self.audit_rule(tools_call(schedule_tool.TOOL_SCHEDULE, "list"), CLAIMS_ONLY["token"]),
        )
        self.now = INTERACTIVE_TASK["now"]
        self.assertEqual(
            schedule_tool.RULE_TARGETED,
            self.audit_rule(tools_call(schedule_tool.TOOL_SCHEDULE, "pause", name="daily"), INTERACTIVE_TASK["token"]),
        )
        self.now = CLAIMS_ONLY["now"]
        self.relay(status=503, body=b'{"ok":false}')
        self.assertEqual(
            schedule_tool.RULE_UNANSWERED,
            self.audit_rule(tools_call(schedule_tool.TOOL_SCHEDULE, "list"), CLAIMS_ONLY["token"]),
        )
        self.relay(status=400, body=b'{"ok":false}')
        self.assertEqual(
            schedule_tool.RULE_MALFORMED,
            self.audit_rule(tools_call(schedule_tool.TOOL_SCHEDULE, "list"), CLAIMS_ONLY["token"]),
        )

    def test_the_audit_rules_are_distinct(self):
        rules = (
            schedule_tool.RULE_RELAYED, schedule_tool.RULE_TARGETED, schedule_tool.RULE_UNANSWERED,
            schedule_tool.RULE_MALFORMED,
        )
        self.assertEqual(len(rules), len(set(rules)))


class ScheduleAnswerShapeTest(unittest.TestCase):
    def test_call_arguments_reads_only_a_call_of_the_tool_with_a_verb(self):
        self.assertEqual(("run", {"action": "run", "name": "x"}), schedule_tool.call_arguments(tools_call("schedule", "run", name="x")))
        self.assertEqual("list", schedule_tool.call_arguments(tools_call("cronjob", "list"))[0])
        for message in (
            tools_call("schedule", "nope"),
            tools_call("other", "run"),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "schedule", "arguments": {"action": "run"}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "schedule", "arguments": "run"}},
            None,
        ):
            with self.subTest(message=message):
                self.assertIsNone(schedule_tool.call_arguments(message))

    def test_answer_is_an_error_unless_ok(self):
        ok = schedule_tool.answer(7, {"code": "ok", "text": "fine", "result": [1]})
        self.assertEqual(7, ok["id"])
        self.assertFalse(ok["result"]["isError"])
        refused = schedule_tool.answer(7, {"code": "refused", "text": "no", "result": [1]})
        self.assertTrue(refused["result"]["isError"])
        self.assertEqual([{"type": "text", "text": "refused: no"}], refused["result"]["content"])


class ScheduleSwitchDefaultTest(unittest.TestCase):
    """The tool is dark unless the operator renders the switch exactly "true"."""

    def test_a_fresh_broker_is_off(self):
        import subprocess
        import sys

        out = subprocess.run(
            [sys.executable, "-c", "import credential_proxy as c; print(c.CredentialProxyHandler.schedule_tool_enabled)"],
            cwd=str(Path(__file__).resolve().parent), capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual("False", out)

    def test_only_exactly_true_turns_it_on(self):
        for environ, want in (
            ({}, False),
            ({schedule_tool.SCHEDULE_TOOL_ENV: ""}, False),
            ({schedule_tool.SCHEDULE_TOOL_ENV: "TRUE"}, False),
            ({schedule_tool.SCHEDULE_TOOL_ENV: "1"}, False),
            ({schedule_tool.SCHEDULE_TOOL_ENV: "true"}, True),
        ):
            with self.subTest(environ=environ):
                self.assertIs(want, schedule_tool.enabled(environ))


class ProfileBindingRefusalTest(ProfileScheduleRouteTest):
    """A credential bound to another pod, UID, profile or tier is refused before any claim is returned."""

    def assert_refused_before_the_handler(self):
        status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "run", name="daily"), token=CLAIMS_ONLY["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertEqual([], self.seen, "the handler saw claims from a credential bound elsewhere")

    def test_another_pod_or_uid(self):
        for change in ({"pod": "another-pod"}, {"pod_uid": "another-uid"}):
            with self.subTest(**change):
                self.seen.clear()
                fields = {"workload": PROFILE_SA, "uid": "sa-uid", "role": credential_proxy.CALLER_ROLE_PROFILE,
                          "pod": POD, "pod_uid": POD_UID, **change}
                CredentialProxyHandler.authenticator = _StubAuthenticator(credential_proxy.Principal(**fields))
                self.assert_refused_before_the_handler()

    def test_another_profile_or_tier(self):
        for identity in (task_credential.ProfileIdentity("another-profile", "read"),
                         task_credential.ProfileIdentity("auditor", "unattended")):
            with self.subTest(identity=identity):
                self.seen.clear()
                CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
                    trusted=tuple(DOC["trusted"]), identities={PROFILE_SA: identity},
                    max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s", clock=lambda: self.now,
                )
                self.assert_refused_before_the_handler()


class SessionBindingRefusalTest(SessionScheduleRouteTest):
    """A session credential bound to another pod or UID is refused before any claim is returned."""

    def test_another_pod_or_uid(self):
        for change in ({"pod": "another-pod"}, {"pod_uid": "another-uid"}):
            with self.subTest(**change):
                self.seen.clear()
                fields = {"workload": session_fixtures.SESSION_SA, "uid": "sa-uid",
                          "role": credential_proxy.CALLER_ROLE_SESSION, "pod": session_fixtures.SESSION_POD,
                          "pod_uid": session_fixtures.POD_UID, **change}
                CredentialProxyHandler.authenticator = _StubAuthenticator(credential_proxy.Principal(**fields))
                status, body = self.call(tools_call(schedule_tool.TOOL_SCHEDULE, "run", name="daily"),
                                         token=session_fixtures.SESSION["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
                self.assertEqual([], self.seen)


if __name__ == "__main__":
    unittest.main()
