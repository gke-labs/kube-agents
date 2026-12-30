#!/usr/bin/env python3
"""The broker's upgrade-readiness watch routes (#5622): who reaches them, what they run, and what they answer.

The broker's commands are faked at CommandExecutor.execute_helper_read with
an argv table, so each test names the exact reads the broker may run.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import email.message
import json
import logging
import os
import tempfile
import types
import unittest
import sys
from pathlib import Path
from unittest import mock

import credential_proxy as cp
import credential_proxy_client as client
import scope_publisher
from test_credential_proxy_profile import audit_records, task_keys_of

NAMESPACE = "kubeagents-system"
AGENT_NAME = "platform-agent"
MANAGEMENT = "mgmt-proj"
PROJECTS = cp.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE
VERSIONS = cp.UPGRADE_READINESS_WATCH_VERSIONS_ROUTE

AGENT_ARGV = ("kubectl", "get", "platformagents.kubeagents.x-k8s.io", "-n", NAMESPACE, "-o", "json")
RESOLVED_ARGV = ("kubectl", "get", "configmap", AGENT_NAME + "-resolved-scope", "-n", NAMESPACE, "--ignore-not-found", "-o", "json")

_SWITCH = mock.patch.dict(os.environ, {cp.UPGRADE_READINESS_WATCH_ROUTES_ENV: cp.UPGRADE_READINESS_WATCH_ROUTES_ON})


def setUpModule():
    # The routes answer only with the broker's switch on; the tests that hold
    # the switch itself turn it off inside. No scope file unless a test sets one.
    _SWITCH.start()
    os.environ.pop(cp.scope_policy.SCOPE_FILE_ENV, None)


def tearDownModule():
    _SWITCH.stop()


def versions(project: str) -> str:
    return f"{VERSIONS}?project={project}"


def platform_agent(project=MANAGEMENT, name=AGENT_NAME) -> dict:
    return {"metadata": {"name": name}, "spec": {"harness": {"projectId": project, "location": "us-central1", "clusterName": "mgmt"}}}


def resolved(rows, *, state="ok", excluded=(), v=1, declared=None) -> dict:
    """A resolved-scope ConfigMap; ``declared`` is the scope.json it was built for (its memberHash)."""
    document = {"v": v, "state": state, "projects": [{"id": p} for p in rows], "excludedProjects": list(excluded)}
    if declared is not None:
        document["memberHash"] = scope_publisher.member_hash(declared)
    return {"data": {"resolved-scope.json": json.dumps(document)}}


def cluster(name="c1", location="us-east4", **extra) -> dict:
    value = {
        "name": name, "location": location, "status": "RUNNING",
        "currentMasterVersion": "1.31.1-gke.100", "currentNodeVersion": "1.30.5-gke.200",
        "releaseChannel": {"channel": "REGULAR"}, "autopilot": {"enabled": False},
        "nodePools": [{"name": "np-1", "version": "1.30.5-gke.200", "status": "RUNNING"}],
    }
    value.update(extra)
    return value


SERVER_CONFIG = {
    "defaultClusterVersion": "1.31.1-gke.100",
    "channels": [{"channel": "REGULAR", "defaultVersion": "1.31.1-gke.100", "validVersions": ["1.31.1-gke.100", "1.30.5-gke.200"]}],
}


def table(*, agent=None, resolved_scope=None, clusters=None, configs=None) -> dict:
    """The argv table: an exact argv to its JSON answer (None for no output)."""
    rows = {
        AGENT_ARGV: {"items": [agent or platform_agent()]},
        RESOLVED_ARGV: resolved_scope,
    }
    for project, listed in (clusters or {MANAGEMENT: [cluster()]}).items():
        rows[("gcloud", "container", "clusters", "list", f"--project={project}", "--format=json")] = listed
        for location in {c.get("location") for c in listed if isinstance(c, dict)}:
            rows[("gcloud", "container", "get-server-config", f"--location={location}", f"--project={project}", "--format=json")] = (
                (configs or {}).get((project, location), SERVER_CONFIG)
            )
    return rows


class FakeExecutor:
    """execute_helper_read on an argv table: records each argv and bound; an argv not in the table exits 1."""

    def __init__(self, rows: dict, *, stderr: str = "", timed_out: bool = False, truncated: bool = False, refusals: dict | None = None):
        self.rows = rows
        self.refusals = refusals or {}
        self.refusal_flags: dict = {}
        self.calls: list[tuple[list[str], int]] = []
        self.stderr = stderr
        self.timed_out = timed_out
        self.truncated = truncated

    def execute_helper_read(self, argv, bound, caller=None):
        self.calls.append((list(argv), bound))
        key = tuple(argv)
        if key in self.refusals:
            # The flags apply to the refused read alone, so a test reaches it.
            refused = dict(exit_code=1, stdout="", stderr=self.refusals[key], duration_ms=1, truncated=False, timed_out=False)
            refused.update(self.refusal_flags)
            return cp.ExecutionResult(**refused)
        if key not in self.rows:
            return cp.ExecutionResult(exit_code=1, stdout="", stderr="NotFound" + self.stderr, duration_ms=1, truncated=False, timed_out=False)
        answer = self.rows[key]
        return cp.ExecutionResult(
            exit_code=0, stdout="" if answer is None else json.dumps(answer), stderr=self.stderr, duration_ms=1,
            truncated=self.truncated, timed_out=self.timed_out,
        )


def tick(**over) -> types.SimpleNamespace:
    """A stand-in for a verified report credential of the watch's built-in run."""
    trigger = dict(name="schedule/upgrade-readiness-watch", origin="builtin", stream="upgrade-readiness-watch", script="upgrade-readiness-watch")
    changes = over.pop("trigger", {})
    trigger.update(changes or {})
    fields = dict(
        report_only=True, repo_read_only=False, claims_only=False, profile="helpers",
        trigger=None if changes is None else types.SimpleNamespace(**trigger), permits=frozenset(),
    )
    fields.update(over)
    return types.SimpleNamespace(**fields)


def handler_for(task, method: str, path: str, executor=None):
    principal = cp.Principal(workload="w", uid="u", role=cp.CALLER_ROLE_PROFILE, pod="p", pod_uid="u")
    handler = cp.CredentialProxyHandler.__new__(cp.CredentialProxyHandler)
    handler.principal = dataclasses.replace(principal, task=task)
    handler.command, handler.path = method, path
    handler.executor = executor
    handler._request_slot = lambda klass=None, charge=None: contextlib.nullcontext()
    handler.metrics = types.SimpleNamespace(record_failure=lambda *a, **k: None)
    replies: list = []
    handler._json = lambda status, body: replies.append((int(status), body))
    return handler, replies


def serve(task, method: str, path: str, executor) -> tuple[int, dict]:
    handler, replies = handler_for(task, method, path, executor)
    with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
        handler._handle_upgrade_readiness_watch()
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


@contextlib.contextmanager
def scope_file(document):
    """CREDENTIAL_PROXY_SCOPE_FILE pointing at ``document`` (raw text when a str)."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "scope.json"
        path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        with mock.patch.dict(os.environ, {cp.scope_policy.SCOPE_FILE_ENV: str(path)}):
            yield


class RoutesAndGate(unittest.TestCase):
    ROUTES = (PROJECTS, versions(MANAGEMENT))
    PATH_VARIANTS = (
        PROJECTS + "/",
        PROJECTS + "?",
        PROJECTS + "?project=mgmt-proj",
        VERSIONS,
        VERSIONS + "?",
        VERSIONS + "/?project=mgmt-proj",
        VERSIONS + "?project=",
        VERSIONS + "?project=123456789",
        VERSIONS + "?project=mgmt-proj&project=other",
        VERSIONS + "?project=mgmt-proj&x=1",
        VERSIONS + "?x=1&project=mgmt-proj",
        VERSIONS + "?project=Mgmt-Proj",
        VERSIONS + "?project=mgmt%2Dproj",
        VERSIONS + "?project=mgmt-proj#frag",
        VERSIONS + "?Project=mgmt-proj",
        cp.UPGRADE_READINESS_WATCH_PREFIX,
        cp.UPGRADE_READINESS_WATCH_PREFIX + "other",
        "/v1/helpers/sa-role-watch/projects",
        "/v1/helpers/upgrade-readiness-watch/%70rojects",
    )

    def test_the_route_constants_are_the_clients(self):
        self.assertEqual("/v1/helpers/upgrade-readiness-watch/", cp.UPGRADE_READINESS_WATCH_PREFIX)
        self.assertEqual({PROJECTS, VERSIONS}, set(client.UPGRADE_READINESS_WATCH_ROUTES))
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(PROJECTS))
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(versions(MANAGEMENT)))

    def test_the_routes_match_whole(self):
        self.assertEqual((PROJECTS, None), cp.upgrade_readiness_watch_route(PROJECTS))
        self.assertEqual((VERSIONS, MANAGEMENT), cp.upgrade_readiness_watch_route(versions(MANAGEMENT)))
        self.assertEqual((VERSIONS, "example.com:proj"), cp.upgrade_readiness_watch_route(versions("example.com:proj")))
        for path in self.PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertIsNone(cp.upgrade_readiness_watch_route(path))

    def test_the_permit_needs_the_script_the_profile_and_a_builtin_run(self):
        for path in self.ROUTES:
            with self.subTest(admitted=path):
                self.assertTrue(cp.report_upgrade_readiness_watch_permits(tick(), "GET", path))
        for name, task in (
            ("the sa-role-watch script", tick(trigger=dict(script="sa-role-watch"))),
            ("a script name with a suffix", tick(trigger=dict(script="upgrade-readiness-watch-x"))),
            ("an empty script claim", tick(trigger=dict(script=""))),
            ("no script claim", types.SimpleNamespace(
                report_only=True, profile="helpers",
                trigger=types.SimpleNamespace(name="schedule/upgrade-readiness-watch", origin="builtin", stream="upgrade-readiness-watch"),
            )),
            ("another profile", tick(profile="helpers-cluster")),
            ("a padded profile", tick(profile=" helpers")),
            ("no profile", tick(profile=None)),
            ("a user origin", tick(trigger=dict(origin="user"))),
            ("an empty origin", tick(trigger=dict(origin=""))),
            ("no trigger", tick(trigger=None)),
        ):
            with self.subTest(refused=name):
                self.assertFalse(cp.report_upgrade_readiness_watch_permits(task, "GET", PROJECTS))
        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "get"):
            with self.subTest(method=method):
                self.assertFalse(cp.report_upgrade_readiness_watch_permits(tick(), method, PROJECTS))
        for path in self.PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertFalse(cp.report_upgrade_readiness_watch_permits(tick(), "GET", path))

    def test_the_two_scripts_do_not_reach_each_others_routes(self):
        sa = tick(trigger=dict(name="schedule/sa-role-watch", stream="sa-role-watch", script="sa-role-watch"))
        with mock.patch.dict(os.environ, {cp.SA_ROLE_WATCH_ROUTES_ENV: cp.SA_ROLE_WATCH_ROUTES_ON}):
            for path in self.ROUTES:
                with self.subTest(path=path):
                    admitted, replies = admit(sa, "GET", path)
                    self.assertFalse(admitted)
                    self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
            for path in (cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE, f"{cp.SA_ROLE_WATCH_IAM_POLICY_ROUTE}?project={MANAGEMENT}"):
                with self.subTest(path=path):
                    admitted, replies = admit(tick(), "GET", path)
                    self.assertFalse(admitted)
                    self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_task_gate_admits_the_report_credential_on_the_two_routes_alone(self):
        for path in self.ROUTES:
            with self.subTest(admitted=path):
                admitted, replies = admit(tick(), "GET", path)
                self.assertTrue(admitted, replies)
        refused = [
            ("POST", "/v1/exec"),
            ("GET", "/v1/a-route-added-later"),
            ("POST", "/v1/vcs/clone"),
            ("POST", PROJECTS),
            ("PUT", PROJECTS),
            ("DELETE", versions(MANAGEMENT)),
        ] + [("GET", path) for path in self.PATH_VARIANTS]
        for method, path in refused:
            with self.subTest(refused=(method, path)):
                admitted, replies = admit(tick(), method, path)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_route_refuses_every_caller_but_the_scripts_report_credential(self):
        executor = FakeExecutor(table())
        for name, task in (
            ("no task credential", None),
            ("a profile task with a target", tick(report_only=False)),
            ("a repository-read credential", tick(report_only=False, repo_read_only=True)),
            ("another script's report credential", tick(trigger=dict(script="sa-role-watch"))),
            ("another profile's report credential", tick(profile="fleet-audit")),
            ("a non-builtin report credential", tick(trigger=dict(origin="user"))),
            ("no trigger", tick(trigger=None)),
        ):
            for path in self.ROUTES:
                with self.subTest(refused=name, path=path):
                    status, body = serve(task, "GET", path, executor)
                    self.assertEqual(403, status)
                    self.assertEqual(cp.RULE_UPGRADE_READINESS_WATCH_ROUTE, body["rule"])
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                status, _ = serve(tick(), method, PROJECTS, executor)
                self.assertEqual(403, status)
        self.assertEqual([], executor.calls, "a refused caller ran a read")

    def test_the_client_sends_a_report_credential_on_the_two_routes(self):
        def segment(value: dict) -> str:
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        nats = {
            "type": "task", "tier": "unattended",
            "trigger": {"name": "schedule/upgrade-readiness-watch", "origin": "builtin", "stream": "upgrade-readiness-watch", "script": "upgrade-readiness-watch"},
        }
        token = f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "task-token"
            token_file.write_text(token, encoding="utf-8")
            with mock.patch.dict(os.environ, {client.TASK_TOKEN_FILE_ENV: str(token_file)}):
                for path in self.ROUTES:
                    with self.subTest(path=path):
                        self.assertEqual({client.TASK_CREDENTIAL_HEADER: token}, client.task_credential_headers(path))
                for path in (cp.UPGRADE_READINESS_WATCH_PREFIX, PROJECTS + "/", "/v1/exec", "/v1/helpers/other/projects"):
                    with self.subTest(path=path):
                        self.assertEqual({}, client.task_credential_headers(path))


class TheRoutesSwitch(unittest.TestCase):
    """The routes answer only while CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES is "1"."""

    def test_off_refuses_every_route_with_a_valid_claim(self):
        for value in (None, "", "0", "true", "yes", " 1", "1 "):
            env = {k: v for k, v in os.environ.items() if k != cp.UPGRADE_READINESS_WATCH_ROUTES_ENV}
            if value is not None:
                env[cp.UPGRADE_READINESS_WATCH_ROUTES_ENV] = value
            with mock.patch.dict(os.environ, env, clear=True):
                for path in RoutesAndGate.ROUTES:
                    with self.subTest(value=value, path=path):
                        executor = FakeExecutor(table())
                        self.assertFalse(cp.report_upgrade_readiness_watch_permits(tick(), "GET", path))
                        admitted, replies = admit(tick(), "GET", path)
                        self.assertFalse(admitted)
                        self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
                        status, body = serve(tick(), "GET", path, executor)
                        self.assertEqual((403, cp.RULE_UPGRADE_READINESS_WATCH_ROUTE), (status, body.get("rule")))
                        self.assertEqual([], executor.calls)

    def test_the_sa_role_watch_switch_does_not_turn_these_on(self):
        env = {k: v for k, v in os.environ.items() if k != cp.UPGRADE_READINESS_WATCH_ROUTES_ENV}
        env[cp.SA_ROLE_WATCH_ROUTES_ENV] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(cp.report_upgrade_readiness_watch_permits(tick(), "GET", PROJECTS))

    def test_on_serves_a_valid_claim(self):
        for path in RoutesAndGate.ROUTES:
            with self.subTest(path=path):
                self.assertTrue(admit(tick(), "GET", path)[0])
                status, body = serve(tick(), "GET", path, FakeExecutor(table()))
                self.assertEqual(200, status, body)


class TheProjects(unittest.TestCase):
    """upgrade_readiness_watch_projects: the set the broker derives, as the watch's roster has it."""

    def projects(self, **rows) -> dict:
        status, body = serve(tick(), "GET", PROJECTS, FakeExecutor(table(**rows)))
        self.assertEqual(200, status, body)
        return body

    def test_no_scope_is_the_management_project_alone(self):
        self.assertEqual({"projects": [MANAGEMENT], "notChecked": [], "membersNotRead": None}, self.projects())

    def test_a_missing_resolved_scope_reads_as_no_members(self):
        # --ignore-not-found prints nothing for a ConfigMap that isn't there.
        executor = FakeExecutor(table(resolved_scope=None))
        status, body = serve(tick(), "GET", PROJECTS, executor)
        self.assertEqual((200, [MANAGEMENT]), (status, body["projects"]))
        self.assertIn(list(RESOLVED_ARGV), [argv for argv, _ in executor.calls])

    def test_declared_and_member_projects_join_minus_the_exclusions(self):
        declared = {"projects": ["dec-a", "dec-x"], "exclude": {"projects": ["dec-x", "mem-x*", MANAGEMENT]}}
        with scope_file(declared):
            body = self.projects(resolved_scope=resolved(["mem-a", "mem-x1", "dec-a"], declared=declared))
        # The management project is never excluded, even where a pattern matches it.
        self.assertEqual({"projects": ["dec-a", "mem-a", MANAGEMENT], "notChecked": [], "membersNotRead": None}, body)

    def test_the_documents_own_exclusions_hold_only_while_it_is_ok(self):
        body = self.projects(resolved_scope=resolved(["mem-a", "mem-b"], excluded=["mem-b"]))
        self.assertEqual((["mem-a", MANAGEMENT], None), (body["projects"], body["membersNotRead"]))
        # Not ok: the rows stand (an excluded cluster's project is still graded),
        # its exclusions don't, and the answer says the members may be incomplete.
        for state in ("partial", "error", "too-large", ""):
            with self.subTest(state=state):
                body = self.projects(resolved_scope=resolved(["mem-a", "mem-b"], state=state, excluded=["mem-b"]))
                self.assertEqual(["mem-a", "mem-b", MANAGEMENT], body["projects"])
                self.assertEqual(cp.UPGRADE_READINESS_WATCH_MEMBERS_NOT_OK, body["membersNotRead"])

    def test_a_document_of_another_version_or_shape_adds_nothing_and_says_so(self):
        for name, cm, gap in (
            ("version 2", resolved(["mem-a"], v=2), cp.UPGRADE_READINESS_WATCH_MEMBERS_UNREADABLE),
            ("not an object", {"data": {"resolved-scope.json": json.dumps(["mem-a"])}}, cp.UPGRADE_READINESS_WATCH_MEMBERS_UNREADABLE),
            ("projects not a list", {"data": {"resolved-scope.json": json.dumps({"v": 1, "state": "ok", "projects": {"id": "mem-a"}})}}, cp.UPGRADE_READINESS_WATCH_MEMBERS_UNREADABLE),
            ("a row with no id", {"data": {"resolved-scope.json": json.dumps({"v": 1, "state": "ok", "projects": [{"name": "mem-a"}, "mem-b", {"id": 7}]})}}, cp.UPGRADE_READINESS_WATCH_MEMBERS_ROW_WITHOUT_ID),
            ("no data", {"data": {}}, None),
        ):
            with self.subTest(document=name):
                body = self.projects(resolved_scope=cm)
                self.assertEqual(([MANAGEMENT], gap), (body["projects"], body["membersNotRead"]))

    def test_a_document_built_for_another_declaration_says_so(self):
        declared = {"folders": ["123"], "projects": ["dec-a"]}
        with scope_file(declared):
            fresh = self.projects(resolved_scope=resolved(["mem-a"], declared=declared))
            self.assertEqual((["dec-a", "mem-a", MANAGEMENT], None), (fresh["projects"], fresh["membersNotRead"]))
            for name, cm in (
                ("another declaration", resolved(["mem-a"], declared={"folders": ["999"], "projects": ["dec-a"]})),
                ("no memberHash", resolved(["mem-a"])),
            ):
                with self.subTest(document=name):
                    body = self.projects(resolved_scope=cm)
                    # The rows stand, as the watch keeps them; the gap is named.
                    self.assertEqual(["dec-a", "mem-a", MANAGEMENT], body["projects"])
                    self.assertEqual(cp.UPGRADE_READINESS_WATCH_MEMBERS_STALE, body["membersNotRead"])
        # A state that is not ok is named first: it is the larger gap.
        with scope_file(declared):
            body = self.projects(resolved_scope=resolved(["mem-a"], state="partial"))
            self.assertEqual(cp.UPGRADE_READINESS_WATCH_MEMBERS_NOT_OK, body["membersNotRead"])

    def test_scope_json_is_read_once_per_call(self):
        # The exclusions and the stale check come from one read of scope.json, so a
        # mount updated between them can't split the answer across revisions.
        declared = {"folders": ["123"], "projects": ["dec-a"]}
        reads = []
        real = Path.read_bytes

        def counting(path):
            if path.name == "scope.json":
                reads.append(str(path))
            return real(path)

        with scope_file(declared), mock.patch.object(Path, "read_bytes", counting):
            body = self.projects(resolved_scope=resolved(["mem-a"], declared=declared))
        self.assertEqual(1, len(reads), reads)
        self.assertIsNone(body["membersNotRead"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scope.json"
            path.write_text(json.dumps(declared), encoding="utf-8")
            self.assertEqual(scope_publisher.member_hash(declared), cp.scope_policy.load_declaration(str(path)).member_hash)

    def test_no_resolved_scope_where_the_scope_names_more_than_projects_says_so(self):
        for key, value in (("folders", ["123"]), ("organizations", ["456"])):
            with self.subTest(source=key), scope_file({key: value, "projects": ["dec-a"]}):
                body = self.projects(resolved_scope=None)
                self.assertEqual((["dec-a", MANAGEMENT], cp.UPGRADE_READINESS_WATCH_MEMBERS_MISSING), (body["projects"], body["membersNotRead"]))
        with scope_file({"projects": ["dec-a"]}):
            self.assertIsNone(self.projects(resolved_scope=None)["membersNotRead"])

    def test_a_number_is_listed_as_not_checked(self):
        with scope_file({"projects": ["123456789012"]}):
            body = self.projects(resolved_scope=resolved(["987654321"]))
        self.assertEqual([MANAGEMENT], body["projects"])
        self.assertEqual(
            [{"project": p, "reason": cp.UPGRADE_READINESS_WATCH_NUMBER_NOT_CHECKED} for p in ("123456789012", "987654321")],
            body["notChecked"],
        )

    def test_only_ascii_digits_are_a_project_number_and_a_number_is_bounded(self):
        body = self.projects(resolved_scope=resolved(["\u0661" * 5000, "\u00b2\u00b3", "9" * 200]))
        rows = {row["project"]: row["reason"] for row in body["notChecked"]}
        self.assertEqual("9" * cp.UPGRADE_READINESS_WATCH_ECHO_LENGTH in rows and rows["9" * cp.UPGRADE_READINESS_WATCH_ECHO_LENGTH], cp.UPGRADE_READINESS_WATCH_NUMBER_NOT_CHECKED)
        self.assertEqual({"?" * cp.UPGRADE_READINESS_WATCH_ECHO_LENGTH, "??"}, {p for p, r in rows.items() if r == cp.UPGRADE_READINESS_WATCH_ID_NOT_CHECKED})
        self.assertTrue(all(len(p) <= cp.UPGRADE_READINESS_WATCH_ECHO_LENGTH and p.isascii() for p in rows))

    def test_a_value_that_is_no_project_id_is_listed_as_not_checked_and_bounded(self):
        with scope_file({"projects": ["Declared Typo"]}):
            body = self.projects(resolved_scope=resolved(["Bad Project", "x" * 80, "--project=evil", "line\n@here <b>"]))
        self.assertEqual([MANAGEMENT], body["projects"])
        self.assertEqual(
            sorted(["--project?evil", "Bad?Project", "Declared?Typo", "line??here??b?", "x" * cp.UPGRADE_READINESS_WATCH_ECHO_LENGTH]),
            sorted(row["project"] for row in body["notChecked"]),
        )
        self.assertEqual({cp.UPGRADE_READINESS_WATCH_ID_NOT_CHECKED}, {row["reason"] for row in body["notChecked"]})

    def test_a_broken_scope_or_resolved_scope_is_a_plain_error(self):
        with scope_file("{not json"):
            status, body = serve(tick(), "GET", PROJECTS, FakeExecutor(table()))
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))
        status, body = serve(tick(), "GET", PROJECTS, FakeExecutor(table(resolved_scope={"data": {"resolved-scope.json": "{not json"}})))
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))

    def test_no_management_project_is_a_plain_error(self):
        for agent in (platform_agent(project=""), platform_agent(project="Not A Project"), {"metadata": {"name": AGENT_NAME}}):
            with self.subTest(agent=agent):
                status, body = serve(tick(), "GET", PROJECTS, FakeExecutor(table(agent=agent)))
                self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))

    def test_an_agent_name_that_is_no_object_name_reads_no_configmap(self):
        executor = FakeExecutor(table(agent=platform_agent(name="../evil")))
        status, _ = serve(tick(), "GET", PROJECTS, executor)
        self.assertEqual(502, status)
        self.assertEqual([list(AGENT_ARGV)], [argv for argv, _ in executor.calls])


class TheVersions(unittest.TestCase):
    def test_the_answer_is_the_cut_cluster_list_and_each_locations_channels(self):
        listed = [
            cluster("c1", "us-east4", masterAuth={"clusterCaCertificate": "CA"}, endpoint="10.0.0.1", resourceLabels={"team": "x"},
                    nodePools=[{"name": "np-1", "version": "1.30.5-gke.200", "status": "RUNNING", "config": {"serviceAccount": "sa@x"}}]),
            cluster("c2", "us-east4-a"),
            cluster("c3", "us-east4"),
        ]
        config = dict(SERVER_CONFIG, validMasterVersions=["1.31.1-gke.100"], validImageTypes=["COS"],
                      channels=[dict(SERVER_CONFIG["channels"][0], upgradeTargetVersion="1.31.2")])
        executor = FakeExecutor(table(clusters={MANAGEMENT: listed}, configs={(MANAGEMENT, "us-east4"): config}))
        status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
        self.assertEqual(200, status, body)
        self.assertEqual(MANAGEMENT, body["project"])
        self.assertEqual(["c1", "c2", "c3"], [c["name"] for c in body["clusters"]])
        self.assertEqual(
            {"name", "location", "status", "currentMasterVersion", "currentNodeVersion", "releaseChannel", "autopilot", "nodePools"},
            set(body["clusters"][0]),
        )
        self.assertEqual([{"name": "np-1", "version": "1.30.5-gke.200", "status": "RUNNING"}], body["clusters"][0]["nodePools"])
        self.assertEqual({"us-east4", "us-east4-a"}, set(body["locations"]))
        self.assertEqual(dict(SERVER_CONFIG, validMasterVersions=["1.31.1-gke.100"]), body["locations"]["us-east4"])
        for leaked in ("masterAuth", "CA", "10.0.0.1", "team", "sa@x", "validImageTypes", "upgradeTargetVersion"):
            self.assertNotIn(leaked, json.dumps(body))
        # One server config per location, however many clusters share it.
        config_reads = [argv for argv, _ in executor.calls if argv[2] == "get-server-config"]
        self.assertEqual(2, len(config_reads))

    def test_a_project_outside_the_derived_set_is_refused_before_any_cloud_read(self):
        executor = FakeExecutor(table(clusters={MANAGEMENT: [cluster()], "other-proj": [cluster()]}))
        with scope_file({"projects": ["dec-x"], "exclude": {"projects": ["dec-x"]}}):
            for project in ("other-proj", "dec-x"):
                with self.subTest(project=project):
                    status, body = serve(tick(), "GET", versions(project), executor)
                    self.assertEqual(403, status)
                    self.assertEqual(cp.RULE_UPGRADE_READINESS_WATCH_PROJECT, body["rule"])
        self.assertEqual([], [argv for argv, _ in executor.calls if argv[0] == "gcloud"])

    def test_a_cluster_list_that_is_no_list_is_a_failed_read(self):
        listing = ("gcloud", "container", "clusters", "list", f"--project={MANAGEMENT}", "--format=json")
        for answer in (None, {}, {"clusters": []}, "x"):
            with self.subTest(answer=answer):
                rows = table()
                rows[listing] = answer
                executor = FakeExecutor(rows)
                status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
                self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))
                self.assertEqual([], [argv for argv, _ in executor.calls if argv[2] == "get-server-config"])
        # An empty list is a project with no clusters, and reads as one.
        status, body = serve(tick(), "GET", versions(MANAGEMENT), FakeExecutor(table(clusters={MANAGEMENT: []})))
        self.assertEqual((200, [], {}), (status, body["clusters"], body["locations"]))

    def test_an_ai_zone_is_read(self):
        executor = FakeExecutor(table(clusters={MANAGEMENT: [cluster("tpu-1", "us-central1-ai1a")]}))
        status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
        self.assertEqual(200, status, body)
        self.assertEqual(SERVER_CONFIG, body["locations"]["us-central1-ai1a"])

    def test_a_member_project_is_read(self):
        executor = FakeExecutor(table(resolved_scope=resolved(["mem-a"]), clusters={MANAGEMENT: [], "mem-a": [cluster("m1", "europe-west1")]}))
        status, body = serve(tick(), "GET", versions("mem-a"), executor)
        self.assertEqual(200, status, body)
        self.assertEqual(["m1"], [c["name"] for c in body["clusters"]])
        self.assertEqual(["europe-west1"], list(body["locations"]))

    def test_a_cluster_with_no_location_reads_no_config_and_a_bad_one_is_that_locations_alone(self):
        executor = FakeExecutor(table(clusters={MANAGEMENT: [{"name": "c0"}]}))
        status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
        self.assertEqual((200, {}), (status, body["locations"]))
        listed = [cluster("c1", location="us-east4 --project=evil"), cluster("c2", "us-east4")]
        rows = table(clusters={MANAGEMENT: [cluster("c2", "us-east4")]})
        rows[("gcloud", "container", "clusters", "list", f"--project={MANAGEMENT}", "--format=json")] = listed
        executor = FakeExecutor(rows)
        status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
        self.assertEqual(200, status, body)
        self.assertEqual(["c1", "c2"], [c["name"] for c in body["clusters"]])
        self.assertEqual({"error": cp.UPGRADE_READINESS_WATCH_LOCATION_NOT_READ}, body["locations"]["us-east4 --project=evil"])
        self.assertEqual(SERVER_CONFIG, body["locations"]["us-east4"])
        self.assertEqual(
            [["gcloud", "container", "get-server-config", "--location=us-east4", f"--project={MANAGEMENT}", "--format=json"]],
            [argv for argv, _ in executor.calls if argv[2] == "get-server-config"],
        )

    def test_a_timed_out_location_is_that_locations_alone(self):
        listed = [cluster("c1", "us-east4"), cluster("c2", "europe-west1"), cluster("c3", "asia-east1")]
        rows = table(clusters={MANAGEMENT: listed})

        class TimesOutInEurope(FakeExecutor):
            def execute_helper_read(self, argv, bound, caller=None):
                result = super().execute_helper_read(argv, bound, caller)
                return dataclasses.replace(result, timed_out=True) if "--location=europe-west1" in argv else result

        executor = TimesOutInEurope(rows)
        status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
        self.assertEqual(200, status, body)
        self.assertEqual(3, len([argv for argv, _ in executor.calls if argv[2] == "get-server-config"]))
        self.assertEqual({"error": cp.SA_ROLE_WATCH_READ_TIMED_OUT}, body["locations"]["europe-west1"])
        self.assertEqual(SERVER_CONFIG, body["locations"]["asia-east1"])

    def test_a_caller_that_hung_up_stops_the_reads(self):
        listed = [cluster("c1", "us-east4"), cluster("c2", "europe-west1"), cluster("c3", "asia-east1")]
        rows = table(clusters={MANAGEMENT: listed})

        class HangsUpOnConfigs(FakeExecutor):
            def execute_helper_read(self, argv, bound, caller=None):
                result = super().execute_helper_read(argv, bound, caller)
                if argv[2] == "get-server-config":
                    return cp.ExecutionResult(exit_code=-9, stdout="", stderr="", duration_ms=1, truncated=False, timed_out=False, abandoned=True)
                return result

        executor = HangsUpOnConfigs(rows)
        handler, replies = handler_for(tick(), "GET", versions(MANAGEMENT), executor)
        failures = []
        handler.metrics = types.SimpleNamespace(record_failure=lambda *a, **k: failures.append(a))
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_upgrade_readiness_watch()
        # No answer to a caller that's gone, and no broker failure counted.
        self.assertEqual(([], []), (replies, failures))
        self.assertEqual(1, len([argv for argv, _ in executor.calls if argv[2] == "get-server-config"]))

    def test_a_config_that_is_no_table_is_a_failed_read(self):
        for config in (None, [], {"validImageTypes": ["COS"]}):
            with self.subTest(config=config):
                rows = table(configs={(MANAGEMENT, "us-east4"): config})
                status, body = serve(tick(), "GET", versions(MANAGEMENT), FakeExecutor(rows))
                self.assertEqual((200, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body["locations"]["us-east4"]))

    def test_a_failed_server_config_is_that_locations_alone(self):
        rows = table(clusters={MANAGEMENT: [cluster("c1", "us-east4"), cluster("c2", "europe-west1")]})
        del rows[("gcloud", "container", "get-server-config", "--location=europe-west1", f"--project={MANAGEMENT}", "--format=json")]
        status, body = serve(tick(), "GET", versions(MANAGEMENT), FakeExecutor(rows, stderr="token ya29.leak"))
        self.assertEqual(200, status, body)
        self.assertEqual(["c1", "c2"], [c["name"] for c in body["clusters"]])
        self.assertEqual(SERVER_CONFIG, body["locations"]["us-east4"])
        self.assertEqual({"error": cp.SA_ROLE_WATCH_READ_FAILED}, body["locations"]["europe-west1"])
        self.assertNotIn("ya29", json.dumps(body))

    def test_a_failed_read_is_a_plain_error(self):
        leak = "token ya29.leaked-from-stderr"
        for name, executor, want in (
            ("non-zero exit", FakeExecutor({AGENT_ARGV: {"items": [platform_agent()]}, RESOLVED_ARGV: None}, stderr=leak), cp.SA_ROLE_WATCH_READ_FAILED),
            ("timed out", FakeExecutor(table(), stderr=leak, timed_out=True), cp.SA_ROLE_WATCH_READ_TIMED_OUT),
            ("cut short", FakeExecutor(table(), stderr=leak, truncated=True), cp.SA_ROLE_WATCH_READ_FAILED),
        ):
            with self.subTest(failure=name):
                status, body = serve(tick(), "GET", versions(MANAGEMENT), executor)
                self.assertEqual((502, {"error": want}), (status, body))
                self.assertNotIn("ya29", json.dumps(body))

        class Raises:
            def execute_helper_read(self, argv, bound, caller=None):
                raise RuntimeError("kubectl said: " + leak)

        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), serve(tick(), "GET", PROJECTS, Raises()))


class TheReader(unittest.TestCase):
    PINNED = (
        list(AGENT_ARGV),
        list(RESOLVED_ARGV),
        ["gcloud", "container", "clusters", "list", "--project=mgmt-proj", "--format=json"],
        ["gcloud", "container", "clusters", "list", "--project=example.com:proj", "--format=json"],
        ["gcloud", "container", "get-server-config", "--location=us-east4", "--project=mgmt-proj", "--format=json"],
        ["gcloud", "container", "get-server-config", "--location=us-east4-a", "--project=mgmt-proj", "--format=json"],
        ["gcloud", "container", "get-server-config", "--location=us-central1-ai1a", "--project=mgmt-proj", "--format=json"],
    )

    def test_the_reader_runs_the_pinned_argvs(self):
        calls = []

        def run(argv, bound):
            calls.append((argv, bound))
            return cp.ExecutionResult(exit_code=0, stdout="{}", stderr="", duration_ms=1, truncated=False, timed_out=False)

        read = cp.upgrade_readiness_watch_reader(run, NAMESPACE)
        for argv in self.PINNED:
            with self.subTest(argv=argv):
                self.assertEqual({}, read(argv, timeout=1))
        self.assertEqual([(argv, cp.SA_ROLE_WATCH_READ_TIMEOUT_SECONDS) for argv in self.PINNED], calls)

    def test_the_reader_runs_no_other_argv(self):
        calls = []
        read = cp.upgrade_readiness_watch_reader(lambda argv, bound: calls.append(argv), NAMESPACE)
        for argv in (
            ["kubectl", "get", "secrets", "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", "configmap", AGENT_NAME + "-resolved-scope", "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", "configmap", "other-config", "-n", NAMESPACE, "--ignore-not-found", "-o", "json"],
            ["kubectl", "get", "configmap", AGENT_NAME + "-resolved-scope", "-n", "kube-system", "--ignore-not-found", "-o", "json"],
            ["kubectl", "get", "configmap", AGENT_NAME + "-resolved-scope", "-n", NAMESPACE, "--ignore-not-found", "-o", "yaml"],
            ["kubectl", "get", "configmap", "-A", "-resolved-scope", "-n", NAMESPACE, "--ignore-not-found", "-o", "json"],
            ["kubectl", "get", "platformagents.kubeagents.x-k8s.io", "-A", "-o", "json"],
            ["gcloud", "container", "clusters", "list", "--format=json"],
            ["gcloud", "container", "clusters", "list", "--project=123456789", "--format=json"],
            ["gcloud", "container", "clusters", "list", "--project=mgmt-proj", "--format=json", "--impersonate-service-account=x"],
            ["gcloud", "container", "clusters", "describe", "c1", "--project=mgmt-proj", "--format=json"],
            ["gcloud", "container", "clusters", "get-credentials", "c1", "--project=mgmt-proj", "--format=json"],
            ["gcloud", "container", "get-server-config", "--location=US-EAST4", "--project=mgmt-proj", "--format=json"],
            ["gcloud", "container", "get-server-config", "--location=us-east4-a-b", "--project=mgmt-proj", "--format=json"],
            ["gcloud", "container", "get-server-config", "--location=us-east4--project=x", "--project=mgmt-proj", "--format=json"],
            ["gcloud", "container", "get-server-config", "--project=mgmt-proj", "--location=us-east4", "--format=json"],
            ["gcloud", "projects", "get-iam-policy", "mgmt-proj", "--format=json"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(cp.HelperReadFailed):
                    read(argv, timeout=1)
        self.assertEqual([], calls)

    def test_the_route_passes_its_connection(self):
        seen = []

        class Recording(FakeExecutor):
            def execute_helper_read(self, argv, bound, caller=None):
                seen.append(caller)
                return super().execute_helper_read(argv, bound, caller)

        handler, replies = handler_for(tick(), "GET", PROJECTS, Recording(table()))
        handler.connection = "the-connection"
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_upgrade_readiness_watch()
        self.assertEqual(200, replies[0][0], replies)
        self.assertEqual({"the-connection"}, set(seen))


class TheHandler(unittest.TestCase):
    def test_the_reads_take_the_profile_roles_share_and_class(self):
        handler, replies = handler_for(tick(), "GET", PROJECTS, FakeExecutor(table()))
        taken = []

        @contextlib.contextmanager
        def slot(name, arg):
            taken.append((name, arg))
            yield

        handler._session_slot = lambda role: slot("session", role)
        handler._request_slot = lambda klass=cp.CLASS_INTERACTIVE, charge=None: slot("request", klass)
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_upgrade_readiness_watch()
        self.assertEqual(200, replies[0][0], replies)
        self.assertEqual([("session", cp.CALLER_ROLE_PROFILE), ("request", cp.CLASS_BACKGROUND)], taken)

    def test_a_refused_slot_is_the_brokers_busy_answer(self):
        for exc, status in (
            (cp.ResourcePressure("over the hard watermark", 7, klass=cp.CLASS_BACKGROUND), 429),
            (cp.CommandSlotUnavailable("queued too long", bound=cp.ADMISSION_BOUND_OTHER, klass=cp.CLASS_BACKGROUND), 503),
        ):
            with self.subTest(refusal=type(exc).__name__):
                handler, _ = handler_for(tick(), "GET", PROJECTS, FakeExecutor(table()))
                refusals, replies = [], []
                handler.metrics = types.SimpleNamespace(record_refusal=lambda bound, klass: refusals.append((bound, klass)))
                handler._json = lambda status, body, headers=None: replies.append((int(status), body, headers))

                def refused(klass=cp.CLASS_INTERACTIVE, charge=None, exc=exc):
                    raise exc

                handler._request_slot = refused
                with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
                    handler._handle_upgrade_readiness_watch()
                self.assertEqual([status], [r[0] for r in replies])
                self.assertEqual("busy", replies[0][1]["status"])

    def test_a_failed_read_counts_one_broker_failure(self):
        handler, replies = handler_for(tick(), "GET", PROJECTS, FakeExecutor({}))
        handler.metrics = cp.ProxyMetrics()

        def answer(status, body):
            replies.append((int(status), body))
            handler.log_request(int(status))

        handler._json = answer
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}), \
                mock.patch("http.server.BaseHTTPRequestHandler.log_request"):
            handler._handle_upgrade_readiness_watch()
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual({(cp.BROKER_FAILURE_OTHER_FAILED, cp.BROKER_FAILURE_TOOL_NONE): 1}, handler.metrics._failures)

    def test_no_namespace_answers_unavailable(self):
        handler, replies = handler_for(tick(), "GET", PROJECTS, FakeExecutor(table()))
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: ""}):
            handler._handle_upgrade_readiness_watch()
        self.assertEqual([(503, {"error": cp.SA_ROLE_WATCH_NO_NAMESPACE})], replies)

    def test_do_get_dispatches_the_prefix(self):
        # A source check: do_GET hands the prefix to the watch's handler, which the
        # tests above drive directly.
        source = Path(cp.__file__).read_text(encoding="utf-8")
        self.assertIn(
            "        if self.path.startswith(UPGRADE_READINESS_WATCH_PREFIX):\n            self._handle_upgrade_readiness_watch()\n            return\n",
            source,
        )




class AProjectWithItsApiDisabled(unittest.TestCase):
    """#10654: the versions route answers a project whose own GKE API is off as a
    project with no clusters, as the report script reads that refusal; any other
    failure stays the 502 it was."""

    LISTING = ("gcloud", "container", "clusters", "list", f"--project={MANAGEMENT}", "--format=json")
    BY_ID = (
        "ERROR: (gcloud.container.clusters.list) PERMISSION_DENIED: Kubernetes Engine API has not been used "
        f"in project {MANAGEMENT} before or it is disabled. reason: SERVICE_DISABLED"
    )

    def by_number(self, number):
        return (
            "ERROR: (gcloud.container.clusters.list) PERMISSION_DENIED: Kubernetes Engine API has not been used "
            f"in project {number} before or it is disabled. reason: SERVICE_DISABLED"
        )

    def versions(self, refusal, resolved_scope=None, project=MANAGEMENT, **flags):
        rows = table(resolved_scope=resolved_scope, clusters={project: [cluster()]})
        listing = ("gcloud", "container", "clusters", "list", f"--project={project}", "--format=json")
        del rows[listing]
        executor = FakeExecutor(rows, refusals={listing: refusal})
        executor.refusal_flags = flags
        status, body = serve(tick(), "GET", versions(project), executor)
        return status, body, executor

    def test_the_markers_and_pattern_are_the_report_scripts(self):
        sys.path.insert(0, str(Path(cp.__file__).resolve().parents[1] / "skills" / "fleet-upgrade-verification" / "scripts"))
        import fleet_upgrade_report as fur

        self.assertEqual(tuple(fur.API_DISABLED_MARKERS), cp.UPGRADE_READINESS_WATCH_API_DISABLED_MARKERS)
        self.assertEqual(fur.REFUSED_PROJECT_NUMBER_RE.pattern, cp.UPGRADE_READINESS_WATCH_REFUSED_NUMBER_RE.pattern)
        self.assertEqual(fur.REFUSED_PROJECT_ID_PATTERN, cp.UPGRADE_READINESS_WATCH_REFUSED_ID_PATTERN)
        self.assertEqual(scope_publisher.DOC_NUMBERS, cp.UPGRADE_READINESS_WATCH_DOC_NUMBERS_KEY)

    def test_a_refusal_naming_the_project_by_id_is_no_clusters(self):
        status, body, executor = self.versions(self.BY_ID)
        self.assertEqual((200, {"project": MANAGEMENT, "clusters": [], "locations": {}, "apiDisabled": True}), (status, body))
        self.assertEqual([], [argv for argv, _ in executor.calls if argv[2] == "get-server-config"])
        self.assertNotIn("PERMISSION_DENIED", json.dumps(body), "the refusal's text is never answered")

    def member_scope(self, number="123456789012", project="member-proj", numbers=None):
        # The publisher's shape: rows carry no number; the document's numbers map
        # gives number -> project id.
        rows = [{"id": project, "via": ["metricsScopes/scope-project"], "outcome": "ok"}]
        document = {"v": 1, "state": "ok", "projects": rows, "excludedProjects": [],
                    "numbers": {number: project} if numbers is None else numbers}
        return {"data": {"resolved-scope.json": json.dumps(document)}}

    def test_a_refusal_naming_a_members_resolved_number_is_no_clusters(self):
        status, body, _ = self.versions(self.by_number("123456789012"), resolved_scope=self.member_scope(), project="member-proj")
        self.assertEqual((200, True), (status, body.get("apiDisabled")))

    def test_the_number_comes_from_a_document_the_publisher_built(self):
        # The scope publisher's own build of a member reached by number (a metrics
        # scope naming 123456789012, which resolves to foo-project): the route reads
        # its number from that document as written, not from a hand-built shape.
        import test_scope_publisher as tsp

        broker = tsp.FakeBroker(assets={}, scopes={"scope-project": ["123456789012"]}, names={"123456789012": "foo-project"})
        with mock.patch.object(tsp.rec, "COMMAND_RUNNER", broker):
            document = scope_publisher.build_document(tsp._scope(metricsScopes=["scope-project"]), tsp.MANAGEMENT, None)
        self.assertEqual({"123456789012": "foo-project"}, document.get(scope_publisher.DOC_NUMBERS), "setup: the publisher records the number")
        self.assertNotIn(scope_publisher.ROW_NUMBER, document["projects"][0], "setup: the publisher's rows carry no number")
        scope = {"data": {"resolved-scope.json": json.dumps(document)}}
        status, body, _ = self.versions(self.by_number("123456789012"), resolved_scope=scope, project="foo-project")
        self.assertEqual((200, True), (status, body.get("apiDisabled")))

    def test_a_project_the_numbers_map_gives_two_numbers_is_not_matched(self):
        scope = self.member_scope(numbers={"123456789012": "member-proj", "210987654321": "member-proj"})
        for number in ("123456789012", "210987654321"):
            with self.subTest(number=number):
                status, _, _ = self.versions(self.by_number(number), resolved_scope=scope, project="member-proj")
                self.assertEqual(502, status)

    def test_the_numbers_map_inverts_to_one_number_per_project(self):
        self.assertEqual({"a-proj": "1"}, cp.upgrade_readiness_watch_numbers({"1": "a-proj", "2": "b-proj", "3": "b-proj"}))
        self.assertEqual({}, cp.upgrade_readiness_watch_numbers({"12x": "a-proj", "4": "", "5": 7}))
        for raw in (None, [], "numbers"):
            with self.subTest(raw=raw):
                self.assertEqual({}, cp.upgrade_readiness_watch_numbers(raw))

    def test_a_number_the_scope_gives_the_management_project_is_not_used(self):
        # The publisher writes no row for the management project, so a number there
        # is not one it vouches for: the refusal stays unread.
        scope = self.member_scope(project=MANAGEMENT)
        status, _, _ = self.versions(self.by_number("123456789012"), resolved_scope=scope)
        self.assertEqual(502, status)

    def test_every_other_failure_stays_unread(self):
        document = {"v": 1, "state": "ok", "projects": [{"id": MANAGEMENT}], "excludedProjects": [], "numbers": {"123456789012": MANAGEMENT}}
        scope = {"data": {"resolved-scope.json": json.dumps(document)}}
        for name, refusal, resolved_scope in (
            ("a number the broker doesn't hold", self.by_number("123456789012"), None),
            ("another project's number (a quota project)", self.by_number("999999999999"), scope),
            ("another project by id", self.BY_ID.replace(MANAGEMENT, "quota-proj"), None),
            ("no disabled-API marker", f"ERROR: PERMISSION_DENIED: caller lacks container.clusters.list on project {MANAGEMENT}", None),
            ("no output", "", None),
            ("an id that has this one as a prefix", self.BY_ID.replace(f"project {MANAGEMENT} ", f"project {MANAGEMENT}-2 "), None),
        ):
            with self.subTest(case=name):
                status, body, _ = self.versions(refusal, resolved_scope=resolved_scope)
                self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))
        both = self.by_number("123456789012") + " also project 999999999999"
        status, _, _ = self.versions(both, resolved_scope=self.member_scope(), project="member-proj")
        self.assertEqual(502, status, "a refusal naming another number too isn't this project's alone")
        status, body, executor = self.versions(self.BY_ID, timed_out=True)
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_TIMED_OUT}), (status, body), "a timeout is a timeout")
        self.assertIn(list(self.LISTING), [argv for argv, _ in executor.calls], "the timeout was the cluster list's")
        status, body, _ = self.versions(self.BY_ID, truncated=True)
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body), "a cut answer's refusal isn't read")
        status, body, _ = self.versions(self.BY_ID, exit_code=cp.DRAINED_COMMAND_EXIT_CODE)
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body), "a drained command's stderr is cut")

    def test_a_hang_up_on_the_list_gets_no_answer(self):
        rows = table()
        del rows[self.LISTING]
        executor = FakeExecutor(rows, refusals={self.LISTING: self.BY_ID})
        executor.refusal_flags = {"abandoned": True}
        handler, replies = handler_for(tick(), "GET", versions(MANAGEMENT), executor)
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_upgrade_readiness_watch()
        self.assertEqual([], replies)

    def test_the_reader_carries_the_refusal_and_never_answers_it(self):
        def run(argv, bound):
            return cp.ExecutionResult(exit_code=1, stdout="", stderr="the refusal", duration_ms=1, truncated=False, timed_out=False)

        read = cp.helper_reader(run, lambda argv: True)
        with self.assertRaises(cp.HelperReadFailed) as caught:
            read(["gcloud", "x"])
        self.assertEqual(("the refusal", cp.SA_ROLE_WATCH_READ_FAILED), (caught.exception.refusal, str(caught.exception)))


# The claims that a tick of EachReadWritesTheAuditRecord carries beside the
# ones of `tick`, and the task keys that its record then holds.
AUDIT_TICK_CLAIMS = dict(task="task-7", jti="JTI7", tier="report")
AUDIT_TICK_KEYS = {
    "task": "task-7", "jti": "JTI7", "profile": "helpers", "tier": "report",
    "trigger": "schedule/upgrade-readiness-watch", "triggerOrigin": "builtin",
}


class EachReadWritesTheAuditRecord(unittest.TestCase):
    """Each exit of the handler writes the broker's tool-execution audit record, with the task keys of its credential (#6674)."""

    def setUp(self):
        # The record of an answered read is an info line, and the broker logs at that level (DEFAULT_LOG_LEVEL).
        level = cp.LOGGER.level
        cp.LOGGER.setLevel(logging.INFO)
        self.addCleanup(cp.LOGGER.setLevel, level)
        self.audits = audit_records(self)

    def records(self, task, path, executor=None, ns=NAMESPACE, prepare=None):
        """Serve one GET; its replies, and the message and the mapping of each audit record that it leaves."""
        handler, replies = handler_for(task, "GET", path, executor)
        if prepare is not None:
            prepare(handler, replies)
        del self.audits.pairs[:]
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: ns}):
            handler._handle_upgrade_readiness_watch()
        return replies, list(self.audits.pairs)

    def record(self, task, path, executor=None, ns=NAMESPACE, prepare=None):
        """Serve one GET; its replies, and the message and the mapping of the one audit record that it leaves."""
        replies, pairs = self.records(task, path, executor, ns, prepare)
        (message, audit), = pairs
        self.assertEqual("tool_execution_audit", audit["event_type"])
        self.assertEqual("upgrade-readiness-watch", audit["tool"])
        self.assertTrue(audit["request_id"])
        return replies, message, audit

    def test_the_subcommand_words_are_of_the_routes_of_the_client(self):
        # A read route with no word here would write `other` for an admitted read.
        self.assertEqual(set(client.UPGRADE_READINESS_WATCH_ROUTES), set(cp.UPGRADE_READINESS_WATCH_AUDIT_SUBCOMMANDS))

    def test_an_admitted_read_of_each_route_leaves_one_completed_record(self):
        for path, word in ((PROJECTS, "projects"), (versions(MANAGEMENT), "versions")):
            with self.subTest(path=path):
                replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), path, FakeExecutor(table()))
                self.assertEqual([200], [status for status, _ in replies])
                self.assertEqual(("completed", word), (audit["status"], audit["subcommand"]))
                self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
                self.assertEqual("p", audit["pod"])
                self.assertNotIn("rule", audit)
                # The record holds labels and keys of the credential: no word of the query, and no answer.
                self.assertNotIn(MANAGEMENT, json.dumps(audit))
                self.assertTrue(message.startswith("upgrade-readiness-watch read GET principal="), message)
                self.assertTrue(message.endswith(f" status=completed path={path}"), message)

    def test_the_gate_of_the_handler_leaves_a_blocked_record_with_its_rule(self):
        for name, task, keys in (
            ("the report credential of another script", tick(trigger={"script": "sa-role-watch"}, **AUDIT_TICK_CLAIMS), AUDIT_TICK_KEYS),
            ("a task with a target", types.SimpleNamespace(report_only=False, profile="auditor", trigger=None, **AUDIT_TICK_CLAIMS),
             {"task": "task-7", "jti": "JTI7", "profile": "auditor", "tier": "report"}),
            ("no task", None, {}),
        ):
            with self.subTest(caller=name):
                executor = FakeExecutor(table())
                replies, _, audit = self.record(task, PROJECTS, executor)
                self.assertEqual([403], [status for status, _ in replies])
                self.assertEqual(
                    ("blocked", "projects", cp.RULE_UPGRADE_READINESS_WATCH_ROUTE),
                    (audit["status"], audit["subcommand"], audit["rule"]),
                )
                self.assertEqual(keys, task_keys_of(audit))
                self.assertEqual([], executor.calls)

    def test_a_path_that_is_no_route_has_the_label_other(self):
        # Each word of the path here has a letter that no request id holds.
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), f"{cp.UPGRADE_READINESS_WATCH_PREFIX}no-such-read?project=zq-probe")
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(("blocked", "other"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("no-such-read", json.dumps(audit))
        self.assertNotIn("zq-probe", json.dumps(audit))

    def test_a_project_outside_the_derived_set_leaves_a_blocked_record_with_its_rule(self):
        executor = FakeExecutor(table(clusters={MANAGEMENT: [cluster()], "other-proj": [cluster()]}))
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), versions("other-proj"), executor)
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(
            ("blocked", "versions", cp.RULE_UPGRADE_READINESS_WATCH_PROJECT),
            (audit["status"], audit["subcommand"], audit["rule"]),
        )
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("other-proj", json.dumps(audit))

    def test_the_line_ends_with_the_whole_target_of_the_longest_project(self):
        # The longest id that the route's pattern takes: the line of a refusal names the project that was refused.
        target = versions(f"{'a' * 63}:{'b' * 63}")
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), target, FakeExecutor(table()))
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(cp.RULE_UPGRADE_READINESS_WATCH_PROJECT, audit["rule"])
        self.assertTrue(message.endswith(f" status=blocked path={target}"), message)

    def test_at_the_warning_level_a_refusal_and_a_failure_keep_the_record(self):
        cp.LOGGER.setLevel(logging.WARNING)
        _, _, audit = self.record(None, PROJECTS, FakeExecutor(table()))
        self.assertEqual("blocked", audit["status"])
        _, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PROJECTS, FakeExecutor(table()), ns="")
        self.assertEqual("failed", audit["status"])
        # An answered read is an info line.
        replies, pairs = self.records(tick(**AUDIT_TICK_CLAIMS), PROJECTS, FakeExecutor(table()))
        self.assertEqual(([200], []), ([status for status, _ in replies], pairs))

    def test_a_failed_read_leaves_a_failed_record_with_no_text_of_the_failure(self):
        leak = "token ya29.leaked-from-stderr"
        executor = FakeExecutor({AGENT_ARGV: {"items": [platform_agent()]}, RESOLVED_ARGV: None}, stderr=leak)
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), versions(MANAGEMENT), executor)
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual(("failed", "versions"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("ya29", json.dumps(audit) + message)

        class Raises:
            def execute_helper_read(self, argv, bound, caller=None):
                raise RuntimeError("kubectl said: " + leak)

        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PROJECTS, Raises())
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual(("failed", "projects"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("ya29", json.dumps(audit) + message)

        # A failure that is no failed read of the reader: the handler's last branch.
        with mock.patch.object(cp, "upgrade_readiness_watch_answer", side_effect=RuntimeError("the answer said: " + leak)):
            replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PROJECTS, FakeExecutor(table()))
        self.assertEqual([(502, {"error": cp.SA_ROLE_WATCH_READ_FAILED})], replies)
        self.assertEqual(("failed", "projects"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("ya29", json.dumps(audit) + message)

    def test_no_namespace_leaves_a_failed_record(self):
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PROJECTS, FakeExecutor(table()), ns="")
        self.assertEqual([503], [status for status, _ in replies])
        self.assertEqual(("failed", "projects"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))

    def test_a_refused_slot_leaves_a_busy_record(self):
        def refuse(handler, replies):
            handler.metrics = types.SimpleNamespace(record_refusal=lambda bound, klass: None)
            handler._json = lambda status, body, headers=None: replies.append((int(status), body))

            def refused(klass=cp.CLASS_INTERACTIVE, charge=None):
                raise cp.CommandSlotUnavailable("queued too long", bound=cp.ADMISSION_BOUND_OTHER, klass=cp.CLASS_BACKGROUND)

            handler._request_slot = refused

        executor = FakeExecutor(table())
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PROJECTS, executor, prepare=refuse)
        self.assertEqual([503], [status for status, _ in replies])
        self.assertEqual(("busy", "projects"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual([], executor.calls)

    def test_a_caller_that_hung_up_leaves_an_abandoned_record_and_no_answer(self):
        class HangsUpOnConfigs(FakeExecutor):
            def execute_helper_read(self, argv, bound, caller=None):
                result = super().execute_helper_read(argv, bound, caller)
                if argv[2] == "get-server-config":
                    return cp.ExecutionResult(exit_code=-9, stdout="", stderr="", duration_ms=1, truncated=False, timed_out=False, abandoned=True)
                return result

        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), versions(MANAGEMENT), HangsUpOnConfigs(table()))
        self.assertEqual([], replies)
        self.assertEqual(("abandoned", "versions"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))


if __name__ == "__main__":
    unittest.main()
