#!/usr/bin/env python3
"""The broker's listing-none watch route (#5622, I-1030): who reaches it, and what it answers.

The route reads the broker's kept proposal listing from memory
(vcs_broker.VcsBroker.proposal_listing), so the broker is faked at that one
method and each test names the answer it gives.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import email.message
import json
import logging
import os
import random
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy as cp
import credential_proxy_client as client
import providers
import vcs_broker
from test_credential_proxy_profile import audit_records, task_keys_of

ROUTE = cp.LISTING_NONE_WATCH_LISTING_ROUTE

_SWITCH = mock.patch.dict(os.environ, {cp.LISTING_NONE_WATCH_ROUTES_ENV: cp.LISTING_NONE_WATCH_ROUTES_ON})


def setUpModule():
    # The route answers only with the broker's switch on; the tests that hold
    # the switch itself turn it off inside.
    _SWITCH.start()


def tearDownModule():
    _SWITCH.stop()


PROPOSAL = {"number": 7, "source": "kage/fix", "sourceRepo": "acme/a", "labels": ["kage"], "updated": "2026-12-20T00:00:00Z"}

# One repository in each state the listing answers (proposal_listing._answer),
# each with every field it can carry, and one counted-none entry.
LISTING = {
    "interval": 300,
    "repositories": [
        {"repository": "github:github.com/acme/a", "path": "acme/a", "state": "none", "reason": "unreachable",
         "since": "2026-12-20T00:00:00Z", "proposals": [PROPOSAL]},
        {"repository": "github:github.com/acme/b", "path": "acme/b", "state": "listed", "readAt": "2026-12-21T00:00:00Z",
         "age": 12, "login": "kage-bot", "proposals": [dict(PROPOSAL, number=9, sourceRepo="acme/b")], "failures": 1},
        {"repository": "github:github.com/acme/c", "path": "acme/c", "state": "listed", "readAt": "2026-12-21T00:00:00Z",
         "age": 3, "login": "kage-bot", "proposals": [], "reason": "too_many_open", "limit": 500, "detail": "more than 500 open"},
        {"repository": "gitlab:gitlab.example/team/d", "state": "unknown", "reason": "never_read", "failures": 2,
         "detail": "the forge said: secret-ish text", "limit": 10},
    ],
    "countedNone": [{"repository": "github:github.com/acme/a", "reason": "unreachable", "since": "2026-12-20T00:00:00Z",
                     "extra": "dropped"}],
    "noneBound": 3,
    "noneBoundExceeded": True,
}

# Only the repositories the broker can't list: a listed one is dropped whole.
VIEW = {
    "repositories": [
        {"repository": "github:github.com/acme/a", "state": "none", "path": "acme/a", "reason": "unreachable", "since": "2026-12-20T00:00:00Z"},
        {"repository": "gitlab:gitlab.example/team/d", "state": "unknown", "reason": "never_read"},
    ],
    "countedNone": [{"repository": "github:github.com/acme/a", "reason": "unreachable", "since": "2026-12-20T00:00:00Z"}],
    "noneBound": 3,
    "noneBoundExceeded": True,
}

# Every field of a listing answer the view must never pass on.
NEVER = ("proposals", "login", "readAt", "age", "failures", "detail", "limit", "interval", "number", "source", "sourceRepo", "labels")


def tick(**over):
    """A task as the gate sees it: a built-in run of listing-none-watch on helpers, unless changed."""
    trigger = dict(name="schedule/listing-none-watch", origin="builtin", stream="listing-none-watch", script="listing-none-watch")
    changes = over.pop("trigger", {})
    trigger.update(changes or {})
    fields = dict(
        report_only=True, repo_read_only=False, claims_only=False, profile="helpers",
        trigger=None if changes is None else types.SimpleNamespace(**trigger), permits=frozenset(),
    )
    fields.update(over)
    return types.SimpleNamespace(**fields)


PRINCIPAL = cp.Principal(workload="w", uid="u", role=cp.CALLER_ROLE_PROFILE, pod="p", pod_uid="u")

OTHERS = (
    ("the sa-role-watch script", tick(trigger=dict(script="sa-role-watch"))),
    ("the upgrade-readiness watch script", tick(trigger=dict(script="upgrade-readiness-watch"))),
    ("a padded script claim", tick(trigger=dict(script="listing-none-watch "))),
    ("an empty script claim", tick(trigger=dict(script=""))),
    ("another profile", tick(profile="helpers-cluster")),
    ("a padded profile", tick(profile=" helpers")),
    ("no profile", tick(profile=None)),
    ("a user schedule", tick(trigger=dict(origin="user"))),
    ("no origin", tick(trigger=dict(origin=""))),
    ("no trigger", tick(trigger=None)),
)


class FakeBroker:
    def __init__(self, answer=None, refusal=None, failure=None):
        self.answer, self.refusal, self.failure = answer, refusal, failure
        self.calls: list = []

    def proposal_listing(self, payload):
        self.calls.append(payload)
        if self.refusal is not None:
            raise self.refusal
        if self.failure is not None:
            raise self.failure
        return self.answer


def serve(task, broker, method="GET", path=ROUTE) -> tuple[int, dict]:
    handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
    handler.principal = dataclasses.replace(PRINCIPAL, task=task)
    handler.command, handler.path = method, path
    handler.vcs = broker
    handler._session_slot = lambda role: contextlib.nullcontext()
    handler._request_slot = lambda klass=None, charge=None: contextlib.nullcontext()
    replies: list = []
    handler._json = lambda status, body: replies.append((int(status), body))
    handler._handle_listing_none_watch()
    return replies[0]


def admit(task, method: str, path: str) -> tuple[bool, list]:
    """The task gate (_admit_task), as a request with a report credential reaches it."""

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
    return handler._admit_task(PRINCIPAL), replies


class RouteAndGate(unittest.TestCase):
    """Only a built-in run of listing-none-watch on helpers, by GET on the route matched whole."""

    def test_the_permit_needs_the_script_the_profile_and_a_builtin_run(self):
        self.assertTrue(cp.report_listing_none_watch_permits(tick(), "GET", ROUTE))
        for name, task in OTHERS:
            with self.subTest(refused=name):
                self.assertFalse(cp.report_listing_none_watch_permits(task, "GET", ROUTE))

    def test_the_permit_needs_a_get_of_the_route_whole(self):
        for method, path in (
            ("POST", ROUTE), ("PUT", ROUTE), ("DELETE", ROUTE), ("HEAD", ROUTE),
            ("GET", ROUTE + "/"), ("GET", ROUTE + "?repository=acme/a"), ("GET", ROUTE + "?"), ("GET", ROUTE + "/x"),
            ("GET", cp.LISTING_NONE_WATCH_PREFIX), ("GET", ROUTE.upper()), ("GET", "/v1/helpers/listing-none-watch/listing%2F"),
            ("GET", cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE), ("GET", cp.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(cp.report_listing_none_watch_permits(tick(), method, path))

    def test_the_scripts_do_not_reach_each_others_routes(self):
        listing_none = tick()
        self.assertFalse(cp.report_sa_role_watch_permits(listing_none, "GET", cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE))
        self.assertFalse(cp.report_upgrade_readiness_watch_permits(listing_none, "GET", cp.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE))
        for script in ("sa-role-watch", "upgrade-readiness-watch"):
            with self.subTest(script=script):
                self.assertFalse(cp.report_listing_none_watch_permits(tick(trigger=dict(script=script)), "GET", ROUTE))

    def test_the_task_gate_admits_the_route_for_this_script_alone(self):
        admitted, replies = admit(tick(), "GET", ROUTE)
        self.assertTrue(admitted, replies)
        for name, task in OTHERS:
            with self.subTest(refused=name):
                admitted, replies = admit(task, "GET", ROUTE)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_task_gate_still_refuses_this_script_elsewhere(self):
        for method, path in (("POST", "/v1/exec"), ("GET", cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE), ("POST", ROUTE)):
            with self.subTest(method=method, path=path):
                admitted, replies = admit(tick(), method, path)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_handler_refuses_every_other_caller_before_reading(self):
        broker = FakeBroker(answer=LISTING)
        for name, task in (("no task", None), ("a task with a target", tick(report_only=False)), *OTHERS):
            with self.subTest(refused=name):
                status, body = serve(task, broker)
                self.assertEqual(403, status)
                self.assertEqual(cp.RULE_LISTING_NONE_WATCH_ROUTE, body["rule"])
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                status, _ = serve(tick(), broker, method=method)
                self.assertEqual(403, status)
        self.assertEqual([], broker.calls, "a refused caller reached the listing")

    def test_the_role_table_gives_the_route_to_the_profile_role_alone(self):
        roles = [roles for prefix, roles in cp.ROUTE_ROLES if prefix == cp.LISTING_NONE_WATCH_PREFIX]
        self.assertEqual([(cp.CALLER_ROLE_PROFILE,)], roles)

    def test_the_do_get_dispatches_the_prefix(self):
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.path = ROUTE
        handler._authenticated = lambda: PRINCIPAL
        handler._refused_while_draining = lambda method: False
        handler._exec_pod_refuses = lambda method, body: False
        called: list = []
        handler._handle_listing_none_watch = lambda: called.append(True)
        with mock.patch.object(cp, "is_audit_report_path", return_value=False):
            handler.do_GET()
        self.assertEqual([True], called)

    def test_the_client_sends_a_report_credential_on_the_route_alone(self):
        def segment(value: dict) -> str:
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        nats = {
            "type": "task", "tier": "unattended",
            "trigger": {"name": "schedule/listing-none-watch", "origin": "builtin", "stream": "listing-none-watch", "script": "listing-none-watch"},
        }
        token = f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "task-token"
            token_file.write_text(token, encoding="utf-8")
            with mock.patch.dict(os.environ, {client.TASK_TOKEN_FILE_ENV: str(token_file)}):
                self.assertEqual({client.TASK_CREDENTIAL_HEADER: token}, client.task_credential_headers(ROUTE))
                for path in (cp.LISTING_NONE_WATCH_PREFIX, ROUTE + "/", ROUTE + "?", ROUTE + "?foo=1", "/v1/exec", "/v1/helpers/other/listing"):
                    with self.subTest(path=path):
                        self.assertEqual({}, client.task_credential_headers(path))


class TheRouteSwitch(unittest.TestCase):
    """The route answers only while CREDENTIAL_PROXY_LISTING_NONE_WATCH_ROUTES is "1"."""

    def test_off_refuses_a_valid_claim(self):
        for value in ("", "0", "true", "1 ", " 1", "yes"):
            with mock.patch.dict(os.environ, {cp.LISTING_NONE_WATCH_ROUTES_ENV: value}):
                with self.subTest(value=value):
                    self.assertFalse(cp.report_listing_none_watch_permits(tick(), "GET", ROUTE))
                    broker = FakeBroker(answer=LISTING)
                    status, _ = serve(tick(), broker)
                    self.assertEqual(403, status)
                    self.assertEqual([], broker.calls)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(cp.report_listing_none_watch_permits(tick(), "GET", ROUTE))

    def test_the_other_helper_switches_do_not_turn_it_on(self):
        others = {cp.SA_ROLE_WATCH_ROUTES_ENV: "1", cp.UPGRADE_READINESS_WATCH_ROUTES_ENV: "1", cp.LISTING_NONE_WATCH_ROUTES_ENV: ""}
        with mock.patch.dict(os.environ, others):
            self.assertFalse(cp.report_listing_none_watch_permits(tick(), "GET", ROUTE))

    def test_this_switch_does_not_turn_the_others_on(self):
        with mock.patch.dict(os.environ, {cp.SA_ROLE_WATCH_ROUTES_ENV: "", cp.UPGRADE_READINESS_WATCH_ROUTES_ENV: ""}):
            sa = tick(trigger=dict(script="sa-role-watch", name="schedule/sa-role-watch", stream="sa-role-watch"))
            self.assertFalse(cp.report_sa_role_watch_permits(sa, "GET", cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE))
            ur = tick(trigger=dict(script="upgrade-readiness-watch"))
            self.assertFalse(cp.report_upgrade_readiness_watch_permits(ur, "GET", cp.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE))


class TheAnswer(unittest.TestCase):
    """The listing cut to its none side: never a proposal row, a login or a failure's detail."""

    def test_the_route_answers_the_listing_cut(self):
        broker = FakeBroker(answer=LISTING)
        status, body = serve(tick(), broker)
        self.assertEqual(200, status, body)
        self.assertEqual(VIEW, body)
        self.assertEqual([{}], broker.calls, "the route asks for the whole listing, with no maxAge or repository")

    def test_no_answer_carries_a_proposal_row_or_a_login(self):
        rng = random.Random(10285)
        states = ("none", "listed", "unknown", "", None, 7)
        for _ in range(300):
            rows = []
            for i in range(rng.randint(0, 6)):
                row = {"repository": f"github:github.com/acme/r{i}", "state": rng.choice(states)}
                for field in NEVER + ("path", "reason", "since"):
                    if rng.random() < 0.5:
                        row[field] = rng.choice(["x", 1, [PROPOSAL], {"proposals": [PROPOSAL]}, None])
                rows.append(row)
            answer = {"repositories": rows, "countedNone": [dict(r, proposals=[PROPOSAL]) for r in rows[:2]],
                      "noneBound": rng.choice([0, 3, True, "3", None]), "noneBoundExceeded": rng.choice([True, False, "true", 1, None]),
                      "login": "kage-bot", "interval": 300, "proposals": [PROPOSAL]}
            view = cp.listing_none_watch_view(answer)
            text = json.dumps(view)
            for field in NEVER:
                self.assertNotIn(f'"{field}"', text, field)
            self.assertNotIn("kage/fix", text)
            kept_keys = {row.get("repository") for row in view["repositories"]}
            for row in rows:
                if row.get("state") not in ("none", "unknown"):
                    self.assertNotIn(row["repository"], kept_keys, "a repository the broker can list was passed on")
            for row in view["repositories"]:
                self.assertIn(row.get("state"), ("none", "unknown"))
                self.assertLessEqual(set(row), set(cp.LISTING_NONE_WATCH_REPOSITORY_FIELDS))
                self.assertTrue(all(isinstance(v, str) for v in row.values()))
            for row in view["countedNone"]:
                self.assertLessEqual(set(row), set(cp.LISTING_NONE_WATCH_COUNTED_FIELDS))
            self.assertIsInstance(view["noneBound"], int)
            self.assertNotIsInstance(view["noneBound"], bool)
            self.assertIsInstance(view["noneBoundExceeded"], bool)

    def test_a_malformed_answer_reads_as_empty(self):
        empty = {"repositories": [], "countedNone": [], "noneBound": 0, "noneBoundExceeded": False}
        for answer in (None, [], "text", 7, {"repositories": "x", "countedNone": {"a": 1}}, {"repositories": [1, "a", None]}):
            with self.subTest(answer=answer):
                view = cp.listing_none_watch_view(answer)
                self.assertEqual(empty, {**view, "repositories": [r for r in view["repositories"] if r]})

    def test_the_view_keeps_what_the_sweep_reads(self):
        # github_scan_gate.sweep_listing_none reads these fields and no others.
        import github_scan_gate as gate

        self.assertLessEqual({gate.LISTING_REPOSITORY_FIELD, gate.LISTING_STATE_FIELD, gate.LISTING_PATH_FIELD},
                             set(cp.LISTING_NONE_WATCH_REPOSITORY_FIELDS))
        self.assertEqual({gate.LISTING_REPOSITORY_FIELD, gate.LISTING_REASON_FIELD, gate.LISTING_SINCE_FIELD},
                         set(cp.LISTING_NONE_WATCH_COUNTED_FIELDS))
        view = cp.listing_none_watch_view(LISTING)
        self.assertIn(gate.LISTING_BOUND_FIELD, view)
        self.assertIn(gate.LISTING_BOUND_EXCEEDED_FIELD, view)
        self.assertIn(gate.LISTING_COUNTED_NONE_FIELD, view)
        self.assertIn(gate.LISTING_REPOSITORIES_FIELD, view)

    def test_the_none_side_alone_answers_what_the_sweep_decides(self):
        # The sweep keeps a notice only for a repository still on the answer
        # and not listed, and ends a hold once no repository answers unknown.
        # With listed repositories dropped, both read the same.
        full = LISTING["repositories"]
        cut = cp.listing_none_watch_view(LISTING)["repositories"]
        not_listed = {r["repository"] for r in full if r["state"] != "listed"}
        self.assertEqual(not_listed, {r["repository"] for r in cut})
        self.assertEqual(any(r["state"] == "unknown" for r in full), any(r["state"] == "unknown" for r in cut))
        for row in cut:
            original = next(r for r in full if r["repository"] == row["repository"])
            self.assertEqual(original.get("path"), row.get("path"))

    def test_the_listings_own_refusal_is_passed_on_so_off_reads_as_off(self):
        off = providers.WorkspaceError(
            vcs_broker.PROPOSAL_LISTING_OFF_MESSAGE.format(switch="VCS_PROPOSAL_LISTING"),
            status=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_STATUS,
            code=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE,
            detail=vcs_broker.PROPOSAL_LISTING_OFF_DETAIL.format(switch="VCS_PROPOSAL_LISTING"),
        )
        status, body = serve(tick(), FakeBroker(refusal=off))
        self.assertEqual(503, status)
        self.assertEqual(vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE, body["code"])
        self.assertTrue(body["detail"].startswith(vcs_broker.PROPOSAL_LISTING_OFF_DETAIL_PREFIX))
        not_kept = providers.WorkspaceError(
            vcs_broker.PROPOSAL_LISTING_NOT_KEPT_MESSAGE,
            status=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_STATUS,
            code=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE,
        )
        status, body = serve(tick(), FakeBroker(refusal=not_kept))
        self.assertEqual((503, vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE), (status, body["code"]))
        self.assertNotIn("detail", body)

    def test_a_refusal_passes_on_only_its_message_code_and_detail(self):
        refusal = providers.WorkspaceError("refused", status=503, code="X", detail="d", other={"secret": "s"}, rows=[PROPOSAL])
        status, body = serve(tick(), FakeBroker(refusal=refusal))
        self.assertEqual((503, {"error": "refused", "code": "X", "detail": "d"}), (status, body))

    def test_the_read_takes_the_profile_roles_slots_and_a_busy_one_is_busy(self):
        taken: list = []
        broker = FakeBroker(answer=LISTING)
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.principal = dataclasses.replace(PRINCIPAL, task=tick())
        handler.command, handler.path = "GET", ROUTE
        handler.vcs = broker

        @contextlib.contextmanager
        def slot(name, value):
            taken.append((name, value))
            yield

        handler._session_slot = lambda role: slot("session", role)
        handler._request_slot = lambda klass=None, charge=None: slot("request", klass)
        replies: list = []
        handler._json = lambda status, body: replies.append((int(status), body))
        handler._handle_listing_none_watch()
        self.assertEqual(200, replies[0][0])
        self.assertEqual([("session", cp.CALLER_ROLE_PROFILE), ("request", cp.admission_class(cp.CALLER_ROLE_PROFILE))], taken)

        busy = FakeBroker(answer=LISTING)
        handler.vcs = busy

        def full(role):
            raise cp.CommandSlotUnavailable("full")

        handler._session_slot = full
        answered: list = []
        handler._busy = lambda exc, before_admission=False: answered.append(exc)
        handler._handle_listing_none_watch()
        self.assertEqual(1, len(answered))
        self.assertEqual([], busy.calls, "a busy broker read the listing anyway")

    def test_a_caller_hanging_up_while_queued_is_answered_nothing(self):
        broker = FakeBroker(answer=LISTING)
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.principal = dataclasses.replace(PRINCIPAL, task=tick())
        handler.command, handler.path = "GET", ROUTE
        handler.vcs = broker

        def hung_up(klass=None, charge=None):
            raise cp.CallerHungUp("gone")

        handler._session_slot = lambda role: contextlib.nullcontext()
        handler._request_slot = hung_up
        replies: list = []
        handler._json = lambda status, body: replies.append((int(status), body))
        handler._handle_listing_none_watch()
        self.assertEqual([], replies, "a caller that hung up was answered, so a broker failure was counted")
        self.assertEqual([], broker.calls)

    def test_no_broker_is_a_503_and_a_failure_a_502_with_a_plain_text(self):
        status, body = serve(tick(), None)
        self.assertEqual((503, {"error": cp.LISTING_NONE_WATCH_NO_LISTING}), (status, body))
        status, body = serve(tick(), FakeBroker(failure=RuntimeError("internal detail with kage/fix")))
        self.assertEqual((502, {"error": cp.LISTING_NONE_WATCH_READ_FAILED}), (status, body))


# The claims that a tick of EachReadWritesTheAuditRecord carries beside the
# ones of `tick`, and the task keys that its record then holds.
AUDIT_TICK_CLAIMS = dict(task="task-7", jti="JTI7", tier="report")
AUDIT_TICK_KEYS = {
    "task": "task-7", "jti": "JTI7", "profile": "helpers", "tier": "report",
    "trigger": "schedule/listing-none-watch", "triggerOrigin": "builtin",
}


class EachReadWritesTheAuditRecord(unittest.TestCase):
    """Each exit of the handler writes the broker's tool-execution audit record, with the task keys of its credential (#6674)."""

    def setUp(self):
        # The record of an answered read is an info line, and the broker logs at that level (DEFAULT_LOG_LEVEL).
        level = cp.LOGGER.level
        cp.LOGGER.setLevel(logging.INFO)
        self.addCleanup(cp.LOGGER.setLevel, level)
        self.audits = audit_records(self)

    def records(self, task, broker, path=ROUTE, prepare=None):
        """Serve one GET; its replies, and the message and the mapping of each audit record that it leaves."""
        handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
        handler.principal = dataclasses.replace(PRINCIPAL, task=task)
        handler.command, handler.path = "GET", path
        handler.vcs = broker
        handler._session_slot = lambda role: contextlib.nullcontext()
        handler._request_slot = lambda klass=None, charge=None: contextlib.nullcontext()
        replies: list = []
        handler._json = lambda status, body: replies.append((int(status), body))
        if prepare is not None:
            prepare(handler, replies)
        del self.audits.pairs[:]
        handler._handle_listing_none_watch()
        return replies, list(self.audits.pairs)

    def record(self, task, broker, path=ROUTE, prepare=None):
        """Serve one GET; its replies, and the message and the mapping of the one audit record that it leaves."""
        replies, pairs = self.records(task, broker, path, prepare)
        (message, audit), = pairs
        self.assertEqual("tool_execution_audit", audit["event_type"])
        self.assertEqual("listing-none-watch", audit["tool"])
        self.assertTrue(audit["request_id"])
        return replies, message, audit

    def test_the_subcommand_words_are_of_the_routes_of_the_client(self):
        # A read route with no word here would write `other` for an admitted read.
        self.assertEqual(set(client.LISTING_NONE_WATCH_ROUTES), set(cp.LISTING_NONE_WATCH_AUDIT_SUBCOMMANDS))

    def test_an_admitted_read_leaves_one_completed_record(self):
        broker = FakeBroker(answer=LISTING)
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), broker)
        self.assertEqual([(200, VIEW)], replies)
        self.assertEqual(("completed", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual("p", audit["pod"])
        self.assertNotIn("rule", audit)
        # The record holds labels and keys of the credential: no word of the answer.
        self.assertNotIn("acme", json.dumps(audit) + message)
        self.assertTrue(message.startswith("listing-none-watch read GET principal="), message)
        self.assertTrue(message.endswith(f" status=completed path={ROUTE}"), message)

    def test_the_gate_of_the_handler_leaves_a_blocked_record_with_its_rule(self):
        for name, task, keys in (
            ("the report credential of another script", tick(trigger={"script": "sa-role-watch"}, **AUDIT_TICK_CLAIMS), AUDIT_TICK_KEYS),
            ("a task with a target", types.SimpleNamespace(report_only=False, profile="auditor", trigger=None, **AUDIT_TICK_CLAIMS),
             {"task": "task-7", "jti": "JTI7", "profile": "auditor", "tier": "report"}),
            ("no task", None, {}),
        ):
            with self.subTest(caller=name):
                broker = FakeBroker(answer=LISTING)
                replies, _, audit = self.record(task, broker)
                self.assertEqual([403], [status for status, _ in replies])
                self.assertEqual(
                    ("blocked", "listing", cp.RULE_LISTING_NONE_WATCH_ROUTE),
                    (audit["status"], audit["subcommand"], audit["rule"]),
                )
                self.assertEqual(keys, task_keys_of(audit))
                self.assertEqual([], broker.calls)

    def test_a_path_that_is_no_route_has_the_label_other(self):
        # Each word of the path here has a letter that no request id holds.
        broker = FakeBroker(answer=LISTING)
        replies, _, audit = self.record(
            tick(**AUDIT_TICK_CLAIMS), broker, path=f"{cp.LISTING_NONE_WATCH_PREFIX}no-such-read?repository=zq-probe",
        )
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(("blocked", "other"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("no-such-read", json.dumps(audit))
        self.assertNotIn("zq-probe", json.dumps(audit))
        self.assertEqual([], broker.calls)

    def test_at_the_warning_level_a_refusal_and_a_failure_keep_the_record(self):
        cp.LOGGER.setLevel(logging.WARNING)
        _, _, audit = self.record(None, FakeBroker(answer=LISTING))
        self.assertEqual("blocked", audit["status"])
        _, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), None)
        self.assertEqual("failed", audit["status"])
        # An answered read is an info line.
        replies, pairs = self.records(tick(**AUDIT_TICK_CLAIMS), FakeBroker(answer=LISTING))
        self.assertEqual(([200], []), ([status for status, _ in replies], pairs))

    def test_no_broker_leaves_a_failed_record(self):
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), None)
        self.assertEqual([(503, {"error": cp.LISTING_NONE_WATCH_NO_LISTING})], replies)
        self.assertEqual(("failed", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("rule", audit)

    def test_the_listings_own_refusal_leaves_a_failed_record_with_no_text_of_the_refusal(self):
        refusal = providers.WorkspaceError(
            "zq-message", status=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_STATUS,
            code=vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE, detail="zq-detail",
        )
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), FakeBroker(refusal=refusal))
        self.assertEqual(
            [(503, {"error": "zq-message", "code": vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE, "detail": "zq-detail"})], replies,
        )
        self.assertEqual(("failed", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("rule", audit)
        self.assertNotIn("zq-", json.dumps(audit) + message)
        self.assertNotIn(vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE, json.dumps(audit) + message)

    def test_a_refusal_with_another_status_is_passed_on_and_its_record_is_failed(self):
        # The answer carries the status of the refusal; the record's word does
        # not follow it: a word taken from the status would be `rejected` here.
        refusal = providers.WorkspaceError("zq-message", status=400, code="ZQ_CODE")
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), FakeBroker(refusal=refusal))
        self.assertEqual([(400, {"error": "zq-message", "code": "ZQ_CODE"})], replies)
        self.assertEqual(("failed", "listing"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("rule", audit)

    def test_a_failed_read_leaves_a_failed_record_with_no_text_of_the_failure(self):
        leak = "token zq-leaked-from-the-forge"
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), FakeBroker(failure=RuntimeError("the listing said: " + leak)))
        self.assertEqual([(502, {"error": cp.LISTING_NONE_WATCH_READ_FAILED})], replies)
        self.assertEqual(("failed", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("zq-leaked", json.dumps(audit) + message)

    def test_a_refused_slot_leaves_a_busy_record(self):
        def refuse(handler, replies):
            handler.metrics = types.SimpleNamespace(record_refusal=lambda bound, klass: None)
            handler._json = lambda status, body, headers=None: replies.append((int(status), body))

            def refused(klass=cp.CLASS_INTERACTIVE, charge=None):
                raise cp.CommandSlotUnavailable("queued too long", bound=cp.ADMISSION_BOUND_OTHER, klass=cp.CLASS_BACKGROUND)

            handler._request_slot = refused

        broker = FakeBroker(answer=LISTING)
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), broker, prepare=refuse)
        self.assertEqual([503], [status for status, _ in replies])
        self.assertEqual(("busy", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual([], broker.calls)

    def test_a_caller_that_hung_up_leaves_an_abandoned_record_and_no_answer(self):
        def hangs_up_in_the_queue(handler, replies):
            def slot(klass=cp.CLASS_INTERACTIVE, charge=None):
                raise cp.CallerHungUp("the caller left the queue")

            handler._request_slot = slot

        broker = FakeBroker(answer=LISTING)
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), broker, prepare=hangs_up_in_the_queue)
        self.assertEqual([], replies)
        self.assertEqual(("abandoned", "listing"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual([], broker.calls)


if __name__ == "__main__":
    unittest.main()
