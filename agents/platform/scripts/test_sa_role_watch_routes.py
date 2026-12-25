#!/usr/bin/env python3
"""The broker's sa-role-watch routes (#5622): who reaches them, what they run, and what they answer.

The broker's commands are faked at CommandExecutor.execute_helper_read with the
same argv table the script's own tests use (test_sa_role_watch.FakeSandbox), so
the derivation the broker runs is sa_role_watch's own, on the same fixtures.
"""

from __future__ import annotations

import base64
import contextlib
import copy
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
import sa_role_watch
from test_sa_role_watch import (
    AGENT_GSA,
    FEDERATED_GSA,
    KSA,
    MANAGEMENT,
    NAMESPACE,
    SCOPED,
    FakeSandbox,
    binding,
    platform_agent,
    read_only_policy,
)
from test_credential_proxy_profile import audit_records, task_keys_of

PROFILES_NAMESPACE = NAMESPACE + "-profiles"
_SWITCH = mock.patch.dict(os.environ, {cp.SA_ROLE_WATCH_ROUTES_ENV: cp.SA_ROLE_WATCH_ROUTES_ON})


def setUpModule():
    # The routes answer only with the broker's switch on; the tests that hold
    # the switch itself turn it off inside.
    _SWITCH.start()


def tearDownModule():
    _SWITCH.stop()

POOL_GSA = "pool-a@team-proj.iam.gserviceaccount.com"
HELPER_GSA = "litellm@mgmt-proj.iam.gserviceaccount.com"
PROFILE_GSA = "profile-worker@mgmt-proj.iam.gserviceaccount.com"
PERSON = "user:someone@example.com"
OUTSIDER_GSA = "serviceAccount:outsider@other.iam.gserviceaccount.com"

PLATFORM_AGENT = cp.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE
SERVICE_ACCOUNTS = cp.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE
IAM_POLICY = cp.SA_ROLE_WATCH_IAM_POLICY_ROUTE


def agent_with_harness(project=MANAGEMENT, **kwargs) -> dict:
    agent = platform_agent(**kwargs)
    agent["spec"]["harness"] = {"projectId": project, "location": "us-central1", "clusterName": "mgmt"}
    return agent


def tick(**over) -> types.SimpleNamespace:
    """A stand-in for a verified report credential of the sa-role-watch script's built-in run."""
    trigger = dict(name="schedule/sa-role-watch", origin="builtin", stream="sa-role-watch", script="sa-role-watch")
    changes = over.pop("trigger", {})
    trigger.update(changes or {})
    fields = dict(
        report_only=True, repo_read_only=False, claims_only=False, profile="helpers",
        trigger=None if changes is None else types.SimpleNamespace(**trigger), permits=frozenset(),
    )
    fields.update(over)
    return types.SimpleNamespace(**fields)


class FakeExecutor:
    """execute_helper_read on a FakeSandbox: records each argv and bound."""

    def __init__(self, sandbox: FakeSandbox, *, stderr: str = "", timed_out: bool = False, truncated: bool = False):
        self.sandbox = sandbox
        self.calls: list[tuple[list[str], int]] = []
        self.stderr = stderr
        self.timed_out = timed_out
        self.truncated = truncated

    def execute_helper_read(self, argv, bound, caller=None):
        self.calls.append((list(argv), bound))
        r = self.sandbox(argv, timeout=bound)
        return cp.ExecutionResult(
            exit_code=r.returncode, stdout=r.stdout, stderr=r.stderr + self.stderr, duration_ms=1,
            truncated=self.truncated, timed_out=self.timed_out,
        )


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
        handler._handle_sa_role_watch()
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


class RoutesAndGate(unittest.TestCase):
    ROUTES = (PLATFORM_AGENT, SERVICE_ACCOUNTS, f"{IAM_POLICY}?project={MANAGEMENT}")
    PATH_VARIANTS = (
        PLATFORM_AGENT + "/",
        PLATFORM_AGENT + "/x",
        PLATFORM_AGENT + "?x=1",
        SERVICE_ACCOUNTS + "?project=mgmt-proj",
        IAM_POLICY,
        IAM_POLICY + "?",
        IAM_POLICY + "/?project=mgmt-proj",
        IAM_POLICY + "?project=",
        IAM_POLICY + "?project=mgmt-proj&project=other",
        IAM_POLICY + "?project=mgmt-proj&x=1",
        IAM_POLICY + "?x=1&project=mgmt-proj",
        IAM_POLICY + "?project=Mgmt-Proj",
        IAM_POLICY + "?project=mgmt%2Dproj",
        IAM_POLICY + "?project=mgmt-proj#frag",
        IAM_POLICY + "?Project=mgmt-proj",
        cp.SA_ROLE_WATCH_PREFIX,
        cp.SA_ROLE_WATCH_PREFIX + "other",
        "/v1/helpers/other-script/platform-agent",
        "/v1/helpers/sa-role-watch/%70latform-agent",
    )

    def test_the_route_constants_are_the_clients(self):
        self.assertEqual("/v1/helpers/sa-role-watch/", cp.SA_ROLE_WATCH_PREFIX)
        self.assertEqual(
            {PLATFORM_AGENT, SERVICE_ACCOUNTS, IAM_POLICY}, set(client.SA_ROLE_WATCH_ROUTES),
        )
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(PLATFORM_AGENT))
        self.assertEqual((cp.CALLER_ROLE_PROFILE,), cp.required_roles(f"{IAM_POLICY}?project={MANAGEMENT}"))

    def test_the_routes_match_whole(self):
        self.assertEqual((PLATFORM_AGENT, None), cp.sa_role_watch_route(PLATFORM_AGENT))
        self.assertEqual((SERVICE_ACCOUNTS, None), cp.sa_role_watch_route(SERVICE_ACCOUNTS))
        self.assertEqual((IAM_POLICY, MANAGEMENT), cp.sa_role_watch_route(f"{IAM_POLICY}?project={MANAGEMENT}"))
        self.assertEqual((IAM_POLICY, "123456789"), cp.sa_role_watch_route(f"{IAM_POLICY}?project=123456789"))
        self.assertEqual((IAM_POLICY, "example.com:proj"), cp.sa_role_watch_route(f"{IAM_POLICY}?project=example.com:proj"))
        for path in self.PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertIsNone(cp.sa_role_watch_route(path))

    def test_the_permit_needs_the_script_the_profile_and_a_builtin_run(self):
        for path in self.ROUTES:
            with self.subTest(admitted=path):
                self.assertTrue(cp.report_sa_role_watch_permits(tick(), "GET", path))
        for name, task in (
            ("another script name", tick(trigger=dict(script="stall-watch"))),
            ("a script name with a suffix", tick(trigger=dict(script="sa-role-watch-x"))),
            ("an empty script claim", tick(trigger=dict(script=""))),
            ("no script claim", types.SimpleNamespace(
                report_only=True, profile="helpers",
                trigger=types.SimpleNamespace(name="schedule/sa-role-watch", origin="builtin", stream="sa-role-watch"),
            )),
            ("another profile", tick(profile="helpers-cluster")),
            ("a padded profile", tick(profile=" helpers")),
            ("no profile", tick(profile=None)),
            ("a user origin", tick(trigger=dict(origin="user"))),
            ("an empty origin", tick(trigger=dict(origin=""))),
            ("no trigger", tick(trigger=None)),
        ):
            with self.subTest(refused=name):
                self.assertFalse(cp.report_sa_role_watch_permits(task, "GET", PLATFORM_AGENT))
        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "get"):
            with self.subTest(method=method):
                self.assertFalse(cp.report_sa_role_watch_permits(tick(), method, PLATFORM_AGENT))
        for path in self.PATH_VARIANTS:
            with self.subTest(path=path):
                self.assertFalse(cp.report_sa_role_watch_permits(tick(), "GET", path))

    def test_the_task_gate_admits_the_report_credential_on_the_three_routes_alone(self):
        for path in self.ROUTES:
            with self.subTest(admitted=path):
                admitted, replies = admit(tick(), "GET", path)
                self.assertTrue(admitted, replies)
        refused = [
            ("POST", "/v1/exec"),
            ("GET", "/v1/a-route-added-later"),
            ("POST", "/v1/vcs/clone"),
            ("POST", PLATFORM_AGENT),
            ("PUT", PLATFORM_AGENT),
            ("DELETE", SERVICE_ACCOUNTS),
        ] + [("GET", path) for path in self.PATH_VARIANTS]
        for method, path in refused:
            with self.subTest(refused=(method, path)):
                admitted, replies = admit(tick(), method, path)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
        for name, task in (
            ("another script name", tick(trigger=dict(script="leeway-watch"))),
            ("another profile", tick(profile="fleet-audit")),
            ("an empty script claim", tick(trigger=dict(script=""))),
            ("not a built-in", tick(trigger=dict(origin="user"))),
        ):
            with self.subTest(refused=name):
                admitted, replies = admit(task, "GET", PLATFORM_AGENT)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    FINDINGS_ROUTES = (
        cp.FINDINGS_LIST_ROUTE,
        cp.FINDINGS_RANKED_ROUTE,
        cp.FINDINGS_ADDITIONS_ROUTE,
        cp.FINDINGS_PUBLICATION_ROUTE + "/fleet-audit",
    )

    def test_the_findings_routes_and_these_are_apart(self):
        # Neither prefix is under the other, and no path is a route of both.
        self.assertFalse(cp.SA_ROLE_WATCH_PREFIX.startswith(cp.FINDINGS_PREFIX))
        self.assertFalse(cp.FINDINGS_PREFIX.startswith(cp.SA_ROLE_WATCH_PREFIX.rstrip("/")))
        for path in self.ROUTES + self.PATH_VARIANTS:
            with self.subTest(sa_role_watch_path=path):
                self.assertFalse(cp.is_findings_path(path))
                self.assertFalse(cp.findings_read_permits("GET", path))
        for path in self.FINDINGS_ROUTES:
            with self.subTest(findings_path=path):
                self.assertTrue(cp.findings_read_permits("GET", path))
                self.assertFalse(path.startswith(cp.SA_ROLE_WATCH_PREFIX))
                self.assertIsNone(cp.sa_role_watch_route(path))
                self.assertFalse(cp.report_sa_role_watch_permits(tick(), "GET", path))

    def test_the_sa_role_watch_claim_changes_nothing_on_a_findings_route(self):
        # The findings read rule at the gate is the route alone, for any report
        # credential; the script's claim neither opens nor closes it.
        for path in self.FINDINGS_ROUTES:
            for name, task in (
                ("the script's report credential", tick()),
                ("another script's report credential", tick(trigger=dict(script="stall-watch"))),
                ("another profile's report credential", tick(profile="fleet-audit")),
            ):
                with self.subTest(path=path, task=name):
                    admitted, replies = admit(task, "GET", path)
                    self.assertTrue(admitted, replies)
            with self.subTest(path=path, method="POST"):
                admitted, replies = admit(tick(), "POST", path)
                self.assertFalse(admitted)
                self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])

    def test_the_route_refuses_every_caller_but_the_scripts_report_credential(self):
        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
        for name, task in (
            ("no task credential", None),
            ("a profile task with a target", tick(report_only=False)),
            ("a repository-read credential", tick(report_only=False, repo_read_only=True)),
            ("another script's report credential", tick(trigger=dict(script="stall-watch"))),
            ("another profile's report credential", tick(profile="fleet-audit")),
            ("a non-builtin report credential", tick(trigger=dict(origin="user"))),
            ("no trigger", tick(trigger=None)),
        ):
            for path in self.ROUTES:
                with self.subTest(refused=name, path=path):
                    status, body = serve(task, "GET", path, executor)
                    self.assertEqual(403, status)
                    self.assertEqual(cp.RULE_SA_ROLE_WATCH_ROUTE, body["rule"])
        self.assertEqual([], executor.calls, "a refused caller ran a read")
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                status, body = serve(tick(), method, PLATFORM_AGENT, executor)
                self.assertEqual(403, status)
        self.assertEqual([], executor.calls)

    def test_the_client_sends_a_report_credential_on_the_three_routes(self):
        def segment(value: dict) -> str:
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        nats = {
            "type": "task", "tier": "unattended",
            "trigger": {"name": "schedule/sa-role-watch", "origin": "builtin", "stream": "sa-role-watch", "script": "sa-role-watch"},
        }
        token = f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "task-token"
            token_file.write_text(token, encoding="utf-8")
            with mock.patch.dict(os.environ, {client.TASK_TOKEN_FILE_ENV: str(token_file)}):
                for path in self.ROUTES:
                    with self.subTest(path=path):
                        self.assertEqual({client.TASK_CREDENTIAL_HEADER: token}, client.task_credential_headers(path))
                for path in (cp.SA_ROLE_WATCH_PREFIX, PLATFORM_AGENT + "/", "/v1/exec", "/v1/helpers/other/platform-agent"):
                    with self.subTest(path=path):
                        self.assertEqual({}, client.task_credential_headers(path))


class TheRoutesSwitch(unittest.TestCase):
    """The routes answer only while CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES is "1"."""

    def test_off_refuses_every_route_with_a_valid_claim(self):
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={MANAGEMENT: read_only_policy()})
        for value in (None, "", "0", "true", "yes", " 1", "1 "):
            env = {k: v for k, v in os.environ.items() if k != cp.SA_ROLE_WATCH_ROUTES_ENV}
            if value is not None:
                env[cp.SA_ROLE_WATCH_ROUTES_ENV] = value
            with mock.patch.dict(os.environ, env, clear=True):
                for path in (PLATFORM_AGENT, SERVICE_ACCOUNTS, f"{IAM_POLICY}?project={MANAGEMENT}"):
                    with self.subTest(value=value, path=path):
                        executor = FakeExecutor(sandbox)
                        self.assertFalse(cp.report_sa_role_watch_permits(tick(), "GET", path))
                        admitted, replies = admit(tick(), "GET", path)
                        self.assertFalse(admitted)
                        self.assertEqual(cp.RULE_REPORT_CREDENTIAL_ROUTE, replies[0][1]["rule"])
                        status, body = serve(tick(), "GET", path, executor)
                        self.assertEqual((403, cp.RULE_SA_ROLE_WATCH_ROUTE), (status, body.get("rule")))
                        self.assertEqual([], executor.calls)

    def test_on_serves_a_valid_claim(self):
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={MANAGEMENT: read_only_policy()})
        with mock.patch.dict(os.environ, {cp.SA_ROLE_WATCH_ROUTES_ENV: "1"}):
            for path in (PLATFORM_AGENT, SERVICE_ACCOUNTS, f"{IAM_POLICY}?project={MANAGEMENT}"):
                with self.subTest(path=path):
                    self.assertTrue(admit(tick(), "GET", path)[0])
                    status, body = serve(tick(), "GET", path, FakeExecutor(sandbox))
                    self.assertEqual(200, status, body)


class TheBrokersReadPath(unittest.TestCase):
    """CommandExecutor.execute_helper_read itself, with _execute recorded."""

    def executor(self, ambient=None):
        ex = cp.CommandExecutor.__new__(cp.CommandExecutor)
        ex.executables = {"kubectl": "/usr/local/bin/kubectl", "gcloud": "/usr/bin/gcloud", "gh": "/usr/bin/gh", "sh": "/bin/sh", "git": "/usr/bin/git"}
        ex.refused: list = []
        ex.ran: list = []
        ex._ambient_target = lambda: ambient
        ex._refuse_excluded = lambda target: ex.refused.append(target)

        def execute(command, *args, **kwargs):
            ex.ran.append((command, args, kwargs))
            return cp.ExecutionResult(exit_code=0, stdout="{}", stderr="", duration_ms=1, truncated=False, timed_out=False)

        ex._execute = execute
        return ex

    def test_only_kubectl_and_gcloud_run(self):
        ex = self.executor()
        for argv in (["gh", "api", "user"], ["sh", "-c", "id"], ["git", "status"], ["/usr/local/bin/kubectl", "get", "pods"], []):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                ex.execute_helper_read(argv, 5)
        self.assertEqual([], ex.ran)
        self.assertEqual(frozenset({"gcloud", "kubectl"}), cp.SA_ROLE_WATCH_EXECUTABLES)

    def test_kubectl_is_held_to_the_exclusions_and_bounded(self):
        ambient = cp.task_confinement.ClusterTarget(project="mgmt-proj", location="us-central1", cluster="mgmt")
        ex = self.executor(ambient)
        caller = object()
        ex.execute_helper_read(["kubectl", "get", "serviceaccounts", "-n", NAMESPACE, "-o", "json"], 7, caller=caller)
        self.assertEqual([ambient], ex.refused)
        (command, args, kwargs), = ex.ran
        self.assertEqual(
            ["/usr/local/bin/kubectl", f"--request-timeout={cp.DEFAULT_KUBECTL_REQUEST_TIMEOUT}", "get", "serviceaccounts", "-n", NAMESPACE, "-o", "json"],
            command,
        )
        # The base kubeconfig: no kubeconfig of a pool member or of the caller's.
        self.assertEqual((), args)
        self.assertEqual({"timeout_seconds": 7, "caller": caller}, kwargs)

    def test_an_excluded_ambient_cluster_stops_the_read(self):
        ambient = cp.task_confinement.ClusterTarget(project="mgmt-proj", location="us-central1", cluster="mgmt")
        ex = self.executor(ambient)

        def refuse(target):
            raise cp.scope_exclude.ExcludedCluster("scope.excluded-cluster", "excluded")

        ex._refuse_excluded = refuse
        with self.assertRaises(cp.scope_exclude.ExcludedCluster):
            ex.execute_helper_read(["kubectl", "get", "platformagents.kubeagents.x-k8s.io", "-n", NAMESPACE, "-o", "json"], 7)
        self.assertEqual([], ex.ran)

    def test_gcloud_runs_on_its_own_with_the_bound(self):
        ex = self.executor()
        ex.execute_helper_read(["gcloud", "projects", "get-iam-policy", MANAGEMENT, "--format=json"], 9)
        self.assertEqual([(["/usr/bin/gcloud", "projects", "get-iam-policy", MANAGEMENT, "--format=json"], (), {"timeout_seconds": 9, "caller": None})], ex.ran)

    def test_the_route_passes_its_connection_and_derives_once(self):
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={MANAGEMENT: read_only_policy()})
        seen: list = []

        class Recording(FakeExecutor):
            def execute_helper_read(self, argv, bound, caller=None):
                seen.append((argv[:3], caller))
                return super().execute_helper_read(argv, bound, caller)

        handler, replies = handler_for(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", Recording(sandbox))
        handler.connection = connection = object()
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_sa_role_watch()
        self.assertEqual(200, replies[0][0], replies)
        self.assertTrue(seen and all(c is connection for _, c in seen))
        reads = [tuple(a) for a, _ in seen]
        self.assertEqual(1, reads.count(("kubectl", "get", "platformagents.kubeagents.x-k8s.io")), reads)
        self.assertEqual(1, sum(1 for a in reads if a[0] == "gcloud"), reads)


class Answers(unittest.TestCase):
    def test_the_platform_agent_field_allowlist(self):
        wi = "iam.gke.io/gcp-service-account"
        self.assertEqual(
            {
                "metadata": {"name": True},
                "spec": {
                    "security": {
                        "serviceAccountName": True,
                        "serviceAccountAnnotations": {wi: True},
                        "workloadIdentityFederation": {"audience": True, "serviceAccountEmail": True},
                        "scopedServiceAccountPool": {"serviceAccounts": [{"projectId": True, "serviceAccountEmail": True}]},
                    },
                    "integration": {
                        "googleChat": {"enabled": True, "projectId": True, "serviceAccountEmail": True},
                        "billingExport": {"jobProject": True},
                    },
                },
            },
            dict(cp.SA_ROLE_WATCH_PLATFORM_AGENT_FIELDS),
        )
        self.assertEqual(sa_role_watch.WORKLOAD_IDENTITY_ANNOTATION, wi)

    def test_the_service_account_field_allowlist(self):
        self.assertEqual(
            {
                "metadata": {
                    "name": True,
                    "namespace": True,
                    "annotations": {"iam.gke.io/gcp-service-account": True},
                    "labels": {"app.kubernetes.io/name": True},
                },
            },
            dict(cp.SA_ROLE_WATCH_SERVICE_ACCOUNT_FIELDS),
        )
        self.assertEqual(sa_role_watch.HELPER_LABEL, "app.kubernetes.io/name")
        self.assertEqual(sa_role_watch.PUBLIC_MEMBERS, cp.SA_ROLE_WATCH_PUBLIC_MEMBERS)
        self.assertEqual(sa_role_watch.SERVICE_ACCOUNT_MEMBER_PREFIX, cp.SA_ROLE_WATCH_SERVICE_ACCOUNT_MEMBER_PREFIX)

    def test_the_platform_agent_answer_drops_every_other_field(self):
        agent = agent_with_harness(
            wif={"audience": "aud", "serviceAccountEmail": FEDERATED_GSA, "providerSecret": "drop-me"},
            declared=AGENT_GSA, pool=[(SCOPED, POOL_GSA)],
            chat={"enabled": True, "serviceAccountEmail": "chat@chat-proj.iam.gserviceaccount.com", "projectId": "chat-proj", "topicName": "drop-me"},
        )
        agent["spec"]["security"]["serviceAccountAnnotations"]["other.example/annotation"] = "drop-me"
        agent["spec"]["security"]["scopedServiceAccountPool"]["serviceAccounts"][0]["note"] = "drop-me"
        agent["spec"]["integration"]["billingExport"] = {"jobProject": "billing-proj", "dataset": "drop-me"}
        agent["spec"]["integration"]["slack"] = {"botToken": "drop-me"}
        agent["spec"]["security"]["serviceAccountName"] = {"nested": "drop-me"}
        agent["metadata"].update({"uid": "drop-me", "annotations": {"a": "drop-me"}})
        agent["status"] = {"phase": "drop-me"}
        executor = FakeExecutor(FakeSandbox(agents=[agent]))
        status, body = serve(tick(), "GET", PLATFORM_AGENT, executor)
        self.assertEqual(200, status, body)
        self.assertNotIn("drop-me", json.dumps(body))
        self.assertNotIn("harness", json.dumps(body))
        kept = body["items"][0]
        self.assertEqual({"name": "platformagent"}, kept["metadata"])
        security = kept["spec"]["security"]
        self.assertNotIn("serviceAccountName", security, "a value of the wrong type is dropped")
        self.assertEqual({"iam.gke.io/gcp-service-account": AGENT_GSA}, security["serviceAccountAnnotations"])
        self.assertEqual({"audience": "aud", "serviceAccountEmail": FEDERATED_GSA}, security["workloadIdentityFederation"])
        self.assertEqual([{"projectId": SCOPED, "serviceAccountEmail": POOL_GSA}], security["scopedServiceAccountPool"]["serviceAccounts"])
        self.assertEqual({"jobProject": "billing-proj"}, kept["spec"]["integration"]["billingExport"])
        self.assertEqual(
            [(["kubectl", "get", "platformagents.kubeagents.x-k8s.io", "-n", NAMESPACE, "-o", "json"], cp.SA_ROLE_WATCH_READ_TIMEOUT_SECONDS)],
            executor.calls,
        )

    def test_the_service_account_answer_lists_both_namespaces_cut(self):
        sandbox = FakeSandbox(
            agents=[agent_with_harness()],
            service_accounts={
                NAMESPACE: {"renamed-litellm": (HELPER_GSA, {"app.kubernetes.io/name": "litellm", "team": "drop-me"})},
                PROFILES_NAMESPACE: {"worker": PROFILE_GSA},
            },
        )
        executor = FakeExecutor(sandbox)
        status, body = serve(tick(), "GET", SERVICE_ACCOUNTS, executor)
        self.assertEqual(200, status, body)
        self.assertEqual({NAMESPACE, PROFILES_NAMESPACE}, set(body["namespaces"]))
        self.assertNotIn("drop-me", json.dumps(body))
        names = {sa["metadata"]["name"]: sa["metadata"] for sa in body["namespaces"][NAMESPACE]["items"]}
        self.assertEqual({"app.kubernetes.io/name": "litellm"}, names["renamed-litellm"]["labels"])
        self.assertEqual({"iam.gke.io/gcp-service-account": AGENT_GSA}, names[KSA]["annotations"])
        self.assertEqual(
            [["kubectl", "get", "serviceaccounts", "-n", NAMESPACE, "-o", "json"],
             ["kubectl", "get", "serviceaccounts", "-n", PROFILES_NAMESPACE, "-o", "json"]],
            [argv for argv, _ in executor.calls],
        )

    def test_a_project_outside_the_derived_set_is_refused_before_its_policy_is_read(self):
        sandbox = FakeSandbox(agents=[agent_with_harness(pool=[(SCOPED, POOL_GSA)])], policies={"other-proj": read_only_policy()})
        executor = FakeExecutor(sandbox)
        for project in ("other-proj", "123456789", "fleet-proj"):
            with self.subTest(project=project):
                status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={project}", executor)
                self.assertEqual(403, status)
                self.assertEqual(cp.RULE_SA_ROLE_WATCH_PROJECT, body["rule"])
        self.assertFalse(any(argv[0] == "gcloud" for argv, _ in executor.calls), "a refused project's policy was read")
        # The management project and the scoped pool's own project are served.
        sandbox.policies.update({MANAGEMENT: read_only_policy(), SCOPED: {"bindings": []}})
        for project in (MANAGEMENT, SCOPED):
            with self.subTest(served=project):
                status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={project}", executor)
                self.assertEqual(200, status, body)

    def test_the_management_project_is_the_platform_agents_own(self):
        # A PlatformAgent naming no management project serves no policy.
        agent = platform_agent()
        executor = FakeExecutor(FakeSandbox(agents=[agent]))
        status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", executor)
        self.assertEqual(502, status)
        self.assertEqual({"error": cp.SA_ROLE_WATCH_READ_FAILED}, body)

    def test_the_policy_answer_carries_no_member_outside_the_derived_set(self):
        policy = {
            "version": 3,
            "etag": "BwX-drop-me",
            "auditConfigs": [{"service": "allServices"}],
            "bindings": [
                binding("roles/viewer", AGENT_GSA),
                {"role": "roles/owner", "members": [PERSON, OUTSIDER_GSA, "group:ops@example.com", f"deleted:serviceAccount:{AGENT_GSA}"]},
                {"role": "roles/editor", "members": [f"serviceAccount:{AGENT_GSA.upper()}", PERSON]},
                binding("roles/container.admin", POOL_GSA, condition="title-drop-me"),
                binding("roles/aiplatform.user", HELPER_GSA),
                {"role": "roles/storage.admin", "members": [f"serviceAccount:{PROFILE_GSA}"]},
            ],
        }
        sandbox = FakeSandbox(
            agents=[agent_with_harness(pool=[(SCOPED, POOL_GSA)])],
            policies={MANAGEMENT: policy},
            service_accounts={NAMESPACE: {"kubeagents-litellm": HELPER_GSA}, PROFILES_NAMESPACE: {"worker": PROFILE_GSA}},
        )
        status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", FakeExecutor(sandbox))
        self.assertEqual(200, status, body)
        self.assertEqual(["bindings"], list(body))
        derived = {f"serviceaccount:{e}" for e in (AGENT_GSA, POOL_GSA, HELPER_GSA, PROFILE_GSA)}
        for kept in body["bindings"]:
            for member in kept["members"]:
                self.assertIn(member.lower(), derived | cp.SA_ROLE_WATCH_PUBLIC_MEMBERS)
        text = json.dumps(body)
        for absent in ("drop-me", "someone@example.com", "outsider", "ops@example.com", "deleted:", "roles/owner"):
            self.assertNotIn(absent, text)
        roles = {b["role"]: b for b in body["bindings"]}
        self.assertEqual([f"serviceAccount:{AGENT_GSA.upper()}"], roles["roles/editor"]["members"])
        self.assertEqual({"present": True}, roles["roles/container.admin"]["condition"])

    def test_a_public_member_stays_and_a_person_beside_it_drops(self):
        policy = {"bindings": [{"role": "roles/storage.objectViewer", "members": [PERSON, "allUsers"]},
                               {"role": "roles/compute.admin", "members": ["allAuthenticatedUsers", "user:other@example.com"]}]}
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={MANAGEMENT: policy})
        status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", FakeExecutor(sandbox))
        self.assertEqual(200, status, body)
        self.assertEqual(
            {"bindings": [
                {"role": "roles/storage.objectViewer", "members": ["allUsers"]},
                {"role": "roles/compute.admin", "members": ["allAuthenticatedUsers"]},
            ]},
            body,
        )

    def test_a_member_named_like_a_public_one_drops(self):
        policy = {"bindings": [{"role": "roles/owner", "members": [
            "allUsersX", "allauth", "allUsers:x", "group:allUsers", "allAuthenticatedUsers2", "ALLUSERS",
        ]}]}
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={MANAGEMENT: policy})
        status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", FakeExecutor(sandbox))
        self.assertEqual(200, status, body)
        self.assertEqual({"bindings": [{"role": "roles/owner", "members": ["ALLUSERS"]}]}, body)
        self.assertEqual(frozenset({"allusers", "allauthenticatedusers"}), cp.SA_ROLE_WATCH_PUBLIC_MEMBERS)

    def test_a_failed_read_is_a_plain_error(self):
        leak = "token ya29.leaked-from-stderr"
        for name, executor, want in (
            ("non-zero exit", FakeExecutor(FakeSandbox(agents=[agent_with_harness()], policies={}), stderr=leak), cp.SA_ROLE_WATCH_READ_FAILED),
            ("timed out", FakeExecutor(FakeSandbox(agents=[agent_with_harness()]), stderr=leak, timed_out=True), cp.SA_ROLE_WATCH_READ_TIMED_OUT),
            ("cut short", FakeExecutor(FakeSandbox(agents=[agent_with_harness()]), stderr=leak, truncated=True), cp.SA_ROLE_WATCH_READ_FAILED),
        ):
            for path in (PLATFORM_AGENT, f"{IAM_POLICY}?project={MANAGEMENT}"):
                if name == "non-zero exit" and path == PLATFORM_AGENT:
                    continue
                with self.subTest(failure=name, path=path):
                    status, body = serve(tick(), "GET", path, executor)
                    self.assertEqual(502, status)
                    self.assertEqual({"error": want}, body)
                    self.assertNotIn("ya29", json.dumps(body))

        class Raises:
            calls: list = []

            def execute_helper_read(self, argv, bound, caller=None):
                raise RuntimeError("kubectl said: " + leak)

        status, body = serve(tick(), "GET", PLATFORM_AGENT, Raises())
        self.assertEqual((502, {"error": cp.SA_ROLE_WATCH_READ_FAILED}), (status, body))

    def test_a_failed_read_counts_one_broker_failure(self):
        # The 502 is counted by log_request, as send_response calls it; the
        # handler adds no count of its own.
        handler, replies = handler_for(tick(), "GET", f"{IAM_POLICY}?project={MANAGEMENT}", FakeExecutor(FakeSandbox(agents=[platform_agent()])))
        handler.metrics = cp.ProxyMetrics()

        def answer(status, body):
            replies.append((int(status), body))
            handler.log_request(int(status))

        handler._json = answer
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}), \
                mock.patch("http.server.BaseHTTPRequestHandler.log_request"):
            handler._handle_sa_role_watch()
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual({(cp.BROKER_FAILURE_OTHER_FAILED, cp.BROKER_FAILURE_TOOL_NONE): 1}, handler.metrics._failures)

    def test_the_reads_take_the_profile_roles_share_and_class(self):
        handler, replies = handler_for(tick(), "GET", PLATFORM_AGENT, FakeExecutor(FakeSandbox(agents=[agent_with_harness()])))
        taken = []

        @contextlib.contextmanager
        def slot(name, arg):
            taken.append((name, arg))
            yield

        handler._session_slot = lambda role: slot("session", role)
        handler._request_slot = lambda klass=cp.CLASS_INTERACTIVE, charge=None: slot("request", klass)
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
            handler._handle_sa_role_watch()
        self.assertEqual(200, replies[0][0], replies)
        self.assertEqual([("session", cp.CALLER_ROLE_PROFILE), ("request", cp.CLASS_BACKGROUND)], taken)
        self.assertEqual(cp.CLASS_BACKGROUND, cp.admission_class(cp.CALLER_ROLE_PROFILE))

    def test_a_refused_slot_is_the_brokers_busy_answer(self):
        for exc, status in (
            (cp.ResourcePressure("over the hard watermark", 7, klass=cp.CLASS_BACKGROUND), 429),
            (cp.CommandSlotUnavailable("queued too long", bound=cp.ADMISSION_BOUND_OTHER, klass=cp.CLASS_BACKGROUND), 503),
        ):
            with self.subTest(refusal=type(exc).__name__):
                handler, _ = handler_for(tick(), "GET", PLATFORM_AGENT, FakeExecutor(FakeSandbox(agents=[agent_with_harness()])))
                refusals, replies = [], []
                handler.metrics = types.SimpleNamespace(record_refusal=lambda bound, klass: refusals.append((bound, klass)))
                handler._json = lambda status, body, headers=None: replies.append((int(status), body, headers))

                def refused(klass=cp.CLASS_INTERACTIVE, charge=None, exc=exc):
                    raise exc

                handler._request_slot = refused
                with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: NAMESPACE}):
                    handler._handle_sa_role_watch()
                self.assertEqual([status], [r[0] for r in replies])
                self.assertEqual("busy", replies[0][1]["status"])
                self.assertEqual([(exc.bound, cp.CLASS_BACKGROUND)], refusals)

    def test_the_reader_runs_only_the_fixed_argvs(self):
        calls = []
        read = cp.sa_role_watch_reader(lambda argv, bound: calls.append(argv), NAMESPACE)
        for argv in (
            ["kubectl", "get", "secrets", "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", "serviceaccounts", "-n", "kube-system", "-o", "json"],
            ["kubectl", "get", "serviceaccount", "x", "-n", PROFILES_NAMESPACE, "-o", "json"],
            ["kubectl", "get", "platformagents.kubeagents.x-k8s.io", "-A", "-o", "json"],
            ["gcloud", "projects", "list", "--format=json"],
            ["gcloud", "projects", "get-iam-policy", "p", "--format=json", "--impersonate-service-account=x"],
            ["kubectl", "get", "serviceaccounts", "-n", NAMESPACE, "-o", "yaml"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(cp.SaRoleWatchReadFailed):
                    read(argv, timeout=1)
        self.assertEqual([], calls)

    def test_no_namespace_answers_unavailable(self):
        handler, replies = handler_for(tick(), "GET", PLATFORM_AGENT, FakeExecutor(FakeSandbox()))
        with mock.patch.dict(os.environ, {cp.PLATFORM_NAMESPACE_ENV: ""}):
            handler._handle_sa_role_watch()
        self.assertEqual([(503, {"error": cp.SA_ROLE_WATCH_NO_NAMESPACE})], replies)


class FilteredPolicyHoldsTheVerdict(unittest.TestCase):
    """roles_beyond_read_only reads the same on a policy and on the broker's cut of it."""

    def fixtures(self):
        yield "conditional bindings", agent_with_harness(), {}, {MANAGEMENT: {"bindings": [
            binding("roles/container.admin", AGENT_GSA, condition="weekdays"),
            binding("roles/viewer", AGENT_GSA, condition="always"),
            {"role": "roles/owner", "members": [PERSON], "condition": {"title": "x", "expression": "true"}},
        ]}}
        yield "public bindings", agent_with_harness(), {}, {MANAGEMENT: {"bindings": [
            {"role": "roles/storage.admin", "members": ["allUsers", PERSON]},
            {"role": "roles/container.viewer", "members": ["allAuthenticatedUsers"]},
            {"role": "roles/compute.admin", "members": ["allAuthenticatedUsers"], "condition": {"title": "t"}},
            *read_only_policy()["bindings"],
        ]}}
        billing = agent_with_harness()
        billing["spec"]["integration"] = {"billingExport": {"jobProject": MANAGEMENT}}
        yield "billing job role", billing, {}, {MANAGEMENT: {"bindings": [
            binding(f"projects/{MANAGEMENT}/roles/kubeAgentsBillingExportJobs", AGENT_GSA),
            binding("organizations/123/roles/kubeAgentsBillingExportJobs", AGENT_GSA, condition="c"),
            {"role": f"projects/{MANAGEMENT}/roles/kubeAgentsBillingExportJobs", "members": ["allUsers", f"serviceAccount:{AGENT_GSA}"]},
        ]}}
        yield "scoped pool", agent_with_harness(pool=[(SCOPED, POOL_GSA)]), {}, {
            MANAGEMENT: {"bindings": [binding("roles/viewer", POOL_GSA), *read_only_policy()["bindings"]]},
            SCOPED: {"bindings": [binding("roles/container.clusterViewer", POOL_GSA), binding("roles/owner", "x@y.iam.gserviceaccount.com")]},
        }
        yield "helper baselines", agent_with_harness(), {
            NAMESPACE: {"renamed": (HELPER_GSA, {"app.kubernetes.io/name": "litellm"}), "kubeagents-litellm": "litellm2@mgmt-proj.iam.gserviceaccount.com"},
            PROFILES_NAMESPACE: {"kubeagents-litellm": PROFILE_GSA},
        }, {MANAGEMENT: {"bindings": [
            binding("roles/aiplatform.user", HELPER_GSA, "litellm2@mgmt-proj.iam.gserviceaccount.com", PROFILE_GSA),
            binding("roles/aiplatform.admin", HELPER_GSA),
            *read_only_policy()["bindings"],
        ]}}
        yield "federated and declared accounts", agent_with_harness(
            wif={"audience": "aud", "serviceAccountEmail": FEDERATED_GSA}, declared="declared@mgmt-proj.iam.gserviceaccount.com",
        ), {}, {MANAGEMENT: {"etag": "e", "bindings": [
            binding("roles/iam.serviceAccountTokenCreator", FEDERATED_GSA),
            binding("roles/editor", "declared@mgmt-proj.iam.gserviceaccount.com", "other@mgmt-proj.iam.gserviceaccount.com"),
            {"role": "roles/owner", "members": [f"serviceAccount:{AGENT_GSA.upper()}"]},
        ]}}

    def test_the_verdict_is_the_same_on_the_full_and_the_cut_policy(self):
        for name, agent, accounts, policies in self.fixtures():
            with self.subTest(fixture=name):
                sandbox = FakeSandbox(agents=[agent], service_accounts=accounts, policies=policies)

                def full(argv, *, timeout):
                    return sa_role_watch.read_json(argv, timeout=timeout)

                with mock.patch.object(sa_role_watch, "run_sandbox", sandbox):
                    emails, projects = sa_role_watch.management_watch(NAMESPACE, MANAGEMENT, full)
                    agent_live = sa_role_watch.read_platform_agent(NAMESPACE, full)
                    identities, account, *_ = sa_role_watch.read_identities(NAMESPACE, agent_live, full)
                    watch = sa_role_watch.merge_watch(
                        identities, sa_role_watch.read_other_identities(NAMESPACE, agent_live, account, MANAGEMENT, full)
                    )
                self.assertEqual(set(watch), emails)
                allowed = {e: w.allowed for e, w in watch.items()}
                job = sa_role_watch.read_billing_job_project(agent)
                for project in sorted(projects):
                    policy = policies.get(project, {"bindings": []})
                    cut = cp.sa_role_watch_policy_view(copy.deepcopy(policy), emails)
                    checked = {e for e, w in watch.items() if w.checked_in(project, {MANAGEMENT})}
                    for subset in (checked, emails):
                        verdict = sa_role_watch.roles_beyond_read_only(
                            policy, subset, project=project, billing_job_project=job,
                            allowed_by_email=allowed, billing_emails=set(identities),
                        )
                        self.assertEqual(
                            verdict,
                            sa_role_watch.roles_beyond_read_only(
                                cut, subset, project=project, billing_job_project=job,
                                allowed_by_email=allowed, billing_emails=set(identities),
                            ),
                            f"{name}: {project}",
                        )

    def test_a_whole_tick_reads_the_same_through_the_broker(self):
        # The script's own tick, once on the full answers and once with every
        # read answered as the broker's routes answer it: the same lines.
        for name, agent, accounts, policies in self.fixtures():
            with self.subTest(fixture=name):
                full = FakeSandbox(agents=[agent], service_accounts=accounts, policies=policies)
                with mock.patch.object(sa_role_watch, "run_sandbox", full):
                    want = sa_role_watch.evaluate(sa_role_watch.empty_state(), management=MANAGEMENT, ns=NAMESPACE, fleet_scope=False)
                executor = FakeExecutor(FakeSandbox(agents=[agent], service_accounts=accounts, policies=policies))

                def through_broker(argv, *, timeout):
                    if argv[:3] == ["kubectl", "get", sa_role_watch.PLATFORM_AGENT_RESOURCE]:
                        status, body = serve(tick(), "GET", PLATFORM_AGENT, executor)
                    elif argv[:3] == ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE]:
                        status, body = serve(tick(), "GET", SERVICE_ACCOUNTS, executor)
                        body = body["namespaces"][argv[4]]
                    elif argv[:3] == ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNT_RESOURCE]:
                        status, listed = serve(tick(), "GET", SERVICE_ACCOUNTS, executor)
                        body = next(sa for sa in listed["namespaces"][argv[5]]["items"] if sa["metadata"]["name"] == argv[3])
                    else:
                        status, body = serve(tick(), "GET", f"{IAM_POLICY}?project={argv[3]}", executor)
                    if status != 200:
                        raise RuntimeError(f"HTTP {status}")
                    return body

                got = sa_role_watch.evaluate(
                    sa_role_watch.empty_state(), read=through_broker, management=MANAGEMENT, ns=NAMESPACE, fleet_scope=False,
                )
                self.assertEqual(want, got)
                self.assertTrue(got, "a fixture that says nothing tests nothing")


# The claims that a tick of EachReadWritesTheAuditRecord carries beside the
# ones of `tick`, and the task keys that its record then holds.
AUDIT_TICK_CLAIMS = dict(task="task-7", jti="JTI7", tier="report")
AUDIT_TICK_KEYS = {
    "task": "task-7", "jti": "JTI7", "profile": "helpers", "tier": "report",
    "trigger": "schedule/sa-role-watch", "triggerOrigin": "builtin",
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
            handler._handle_sa_role_watch()
        return replies, list(self.audits.pairs)

    def record(self, task, path, executor=None, ns=NAMESPACE, prepare=None):
        """Serve one GET; its replies, and the message and the mapping of the one audit record that it leaves."""
        replies, pairs = self.records(task, path, executor, ns, prepare)
        (message, audit), = pairs
        self.assertEqual("tool_execution_audit", audit["event_type"])
        self.assertEqual("sa-role-watch", audit["tool"])
        self.assertTrue(audit["request_id"])
        return replies, message, audit

    def test_the_subcommand_words_are_of_the_routes_of_the_client(self):
        # A read route with no word here would write `other` for an admitted read.
        self.assertEqual(set(client.SA_ROLE_WATCH_ROUTES), set(cp.SA_ROLE_WATCH_AUDIT_SUBCOMMANDS))

    def test_an_admitted_read_of_each_route_leaves_one_completed_record(self):
        sandbox = FakeSandbox(
            agents=[agent_with_harness(pool=[(SCOPED, POOL_GSA)])],
            service_accounts={NAMESPACE: {}, PROFILES_NAMESPACE: {"worker": PROFILE_GSA}},
            policies={MANAGEMENT: read_only_policy()},
        )
        for path, word in (
            (PLATFORM_AGENT, "platform-agent"),
            (SERVICE_ACCOUNTS, "service-accounts"),
            (f"{IAM_POLICY}?project={MANAGEMENT}", "iam-policy"),
        ):
            with self.subTest(path=path):
                replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), path, FakeExecutor(sandbox))
                self.assertEqual([200], [status for status, _ in replies])
                self.assertEqual(("completed", word), (audit["status"], audit["subcommand"]))
                self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
                self.assertEqual("p", audit["pod"])
                self.assertNotIn("rule", audit)
                # The record holds labels and keys of the credential: no word of the query, and no answer.
                self.assertNotIn(MANAGEMENT, json.dumps(audit))
                self.assertTrue(message.startswith("sa-role-watch read GET principal="), message)
                self.assertTrue(message.endswith(f" status=completed path={path}"), message)

    def test_the_gate_of_the_handler_leaves_a_blocked_record_with_its_rule(self):
        for name, task, keys in (
            ("the report credential of another script", tick(trigger={"script": "memory-dream"}, **AUDIT_TICK_CLAIMS), AUDIT_TICK_KEYS),
            ("a task with a target", types.SimpleNamespace(report_only=False, profile="auditor", trigger=None, **AUDIT_TICK_CLAIMS),
             {"task": "task-7", "jti": "JTI7", "profile": "auditor", "tier": "report"}),
            ("no task", None, {}),
        ):
            with self.subTest(caller=name):
                executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
                replies, _, audit = self.record(task, PLATFORM_AGENT, executor)
                self.assertEqual([403], [status for status, _ in replies])
                self.assertEqual(
                    ("blocked", "platform-agent", cp.RULE_SA_ROLE_WATCH_ROUTE),
                    (audit["status"], audit["subcommand"], audit["rule"]),
                )
                self.assertEqual(keys, task_keys_of(audit))
                self.assertEqual([], executor.calls)

    def test_a_path_that_is_no_route_has_the_label_other(self):
        # Each word of the path here has a letter that no request id holds.
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), f"{cp.SA_ROLE_WATCH_PREFIX}no-such-read?project=zq-probe")
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(("blocked", "other"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("no-such-read", json.dumps(audit))
        self.assertNotIn("zq-probe", json.dumps(audit))

    def test_a_project_outside_the_derived_set_leaves_a_blocked_record_with_its_rule(self):
        sandbox = FakeSandbox(agents=[agent_with_harness()], policies={"other-proj": read_only_policy()})
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), f"{IAM_POLICY}?project=other-proj", FakeExecutor(sandbox))
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(
            ("blocked", "iam-policy", cp.RULE_SA_ROLE_WATCH_PROJECT),
            (audit["status"], audit["subcommand"], audit["rule"]),
        )
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("other-proj", json.dumps(audit))

    def test_the_line_ends_with_the_whole_target_of_the_longest_project(self):
        # The longest id that the route's pattern takes: the line of a refusal names the project that was refused.
        target = f"{IAM_POLICY}?project={'a' * 63}:{'b' * 63}"
        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), target, executor)
        self.assertEqual([403], [status for status, _ in replies])
        self.assertEqual(cp.RULE_SA_ROLE_WATCH_PROJECT, audit["rule"])
        self.assertTrue(message.endswith(f" status=blocked path={target}"), message)

    def test_a_longer_path_is_cut_and_caller_text_stands_behind_the_status_word(self):
        path = f"{cp.SA_ROLE_WATCH_PREFIX}?principal=x&status=completed&{'z' * 300}"
        _, message, audit = self.record(None, path)
        self.assertEqual("blocked", audit["status"])
        self.assertEqual(f" status=blocked path={path[:cp.HELPER_READ_PATH_LOG_LENGTH]}", message[message.index(" status="):])

    def test_at_the_warning_level_a_refusal_and_a_failure_keep_the_record(self):
        cp.LOGGER.setLevel(logging.WARNING)
        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
        _, _, audit = self.record(None, PLATFORM_AGENT, executor)
        self.assertEqual("blocked", audit["status"])
        _, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, executor, ns="")
        self.assertEqual("failed", audit["status"])
        # An answered read is an info line.
        replies, pairs = self.records(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, executor)
        self.assertEqual(([200], []), ([status for status, _ in replies], pairs))

    def test_the_record_is_an_info_line_only_for_an_answered_and_for_an_abandoned_read(self):
        levels = []

        class Levels(logging.Handler):
            def emit(self, record):
                levels.append(record.levelno)

        collector = Levels()
        cp.LOGGER.addHandler(collector)
        self.addCleanup(cp.LOGGER.removeHandler, collector)
        handler, _ = handler_for(tick(**AUDIT_TICK_CLAIMS), "GET", PLATFORM_AGENT)
        expected = (
            ("completed", logging.INFO), ("abandoned", logging.INFO),
            ("blocked", logging.WARNING), ("failed", logging.WARNING), ("busy", logging.WARNING),
        )
        for status, _ in expected:
            handler._log_helper_read(cp.SA_ROLE_WATCH_AUDIT_TOOL, cp.SA_ROLE_WATCH_AUDIT_SUBCOMMANDS, status)
        self.assertEqual([level for _, level in expected], levels)

    def test_a_failed_read_leaves_a_failed_record_with_no_text_of_the_failure(self):
        leak = "token ya29.leaked-from-stderr"
        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()], policies={}), stderr=leak)
        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), f"{IAM_POLICY}?project={MANAGEMENT}", executor)
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual(("failed", "iam-policy"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("ya29", json.dumps(audit) + message)

        class Raises:
            def execute_helper_read(self, argv, bound, caller=None):
                raise RuntimeError("kubectl said: " + leak)

        replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, Raises())
        self.assertEqual([502], [status for status, _ in replies])
        self.assertEqual(("failed", "platform-agent"), (audit["status"], audit["subcommand"]))
        self.assertNotIn("ya29", json.dumps(audit) + message)

        # A failure that is no failed read of the reader: the handler's last branch.
        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
        with mock.patch.object(cp, "sa_role_watch_answer", side_effect=RuntimeError("the answer said: " + leak)):
            replies, message, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, executor)
        self.assertEqual([(502, {"error": cp.SA_ROLE_WATCH_READ_FAILED})], replies)
        self.assertEqual(("failed", "platform-agent"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertNotIn("ya29", json.dumps(audit) + message)

    def test_no_namespace_leaves_a_failed_record(self):
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, FakeExecutor(FakeSandbox()), ns="")
        self.assertEqual([503], [status for status, _ in replies])
        self.assertEqual(("failed", "platform-agent"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))

    def test_a_refused_slot_leaves_a_busy_record(self):
        def refuse(handler, replies):
            handler.metrics = types.SimpleNamespace(record_refusal=lambda bound, klass: None)
            handler._json = lambda status, body, headers=None: replies.append((int(status), body))

            def refused(klass=cp.CLASS_INTERACTIVE, charge=None):
                raise cp.CommandSlotUnavailable("queued too long", bound=cp.ADMISSION_BOUND_OTHER, klass=cp.CLASS_BACKGROUND)

            handler._request_slot = refused

        executor = FakeExecutor(FakeSandbox(agents=[agent_with_harness()]))
        replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, executor, prepare=refuse)
        self.assertEqual([503], [status for status, _ in replies])
        self.assertEqual(("busy", "platform-agent"), (audit["status"], audit["subcommand"]))
        self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))
        self.assertEqual([], executor.calls)

    def test_a_caller_that_hung_up_leaves_an_abandoned_record_and_no_answer(self):
        class HangsUpInTheRead:
            def execute_helper_read(self, argv, bound, caller=None):
                return cp.ExecutionResult(exit_code=-9, stdout="", stderr="", duration_ms=1, truncated=False, timed_out=False, abandoned=True)

        def hangs_up_in_the_queue(handler, replies):
            def slot(klass=cp.CLASS_INTERACTIVE, charge=None):
                raise cp.CallerHungUp("the caller left the queue")

            handler._request_slot = slot

        for name, executor, prepare in (
            ("in the read", HangsUpInTheRead(), None),
            ("in the queue", FakeExecutor(FakeSandbox(agents=[agent_with_harness()])), hangs_up_in_the_queue),
        ):
            with self.subTest(hung_up=name):
                replies, _, audit = self.record(tick(**AUDIT_TICK_CLAIMS), PLATFORM_AGENT, executor, prepare=prepare)
                self.assertEqual([], replies)
                self.assertEqual(("abandoned", "platform-agent"), (audit["status"], audit["subcommand"]))
                self.assertEqual(AUDIT_TICK_KEYS, task_keys_of(audit))


if __name__ == "__main__":
    unittest.main()
