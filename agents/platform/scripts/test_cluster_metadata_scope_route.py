#!/usr/bin/env python3
"""The broker's /v1/exec route holds GCP metadata reads to the install's exclusions
for every caller: a describe of an excluded cluster never reaches the executor,
and a `logging read` reaches it with the exclusion clause on its filter. A log
read of the profile role also leaves out the container logs of the profile
namespace and of the platform namespace."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy
import instance_metadata
import scope_exclude
import task_confinement
from credential_proxy import CredentialProxyHandler
import test_credential_proxy_profile as profile_tests
from test_credential_proxy_profile import POD, POD_UID, TARGET, _StubAuthenticator

_Route = profile_tests.ProfileRouteTest


class _RouteHarness(unittest.TestCase):
    """ProfileRouteTest's live server, recording executor and helpers, without its
    test methods."""

    setUp = _Route.setUp
    _restore = staticmethod(_Route._restore)
    set_gate = _Route.set_gate
    post = _Route.post
    assert_refused = _Route.assert_refused


# Not left at module level, where the runner would collect it and its tests again.
del _Route

SHELL_SA = "system:serviceaccount:kubeagents-system:platform-agent"
OTHER = "other-cluster"
CLAUSE = (
    f'NOT resource.labels.cluster_name=~"^({OTHER})$"'
    f' AND NOT labels."compute.googleapis.com/resource_name"=~"^gk[e3]-({OTHER}-)"'
    f' AND NOT protoPayload.resourceName=~"/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-({OTHER}-)"'
)
# The namespace of the profile caller's ServiceAccount (profile_tests.PROFILE_SA)
# and the one the tests render as the platform namespace.
PROFILE_NAMESPACE = "kubeagents-profiles"
PLATFORM_NAMESPACE = "kubeagents-system"
NAMESPACE_CLAUSE = (
    'NOT (resource.type="k8s_container" AND '
    f'resource.labels.namespace_name=~"^({PROFILE_NAMESPACE}|{PLATFORM_NAMESPACE})$")'
)
# Every caller's logging read also leaves out Compute Engine audit entries
# other than the kept methods (instance_metadata), after the exclusion clause
# and before the namespace clause.
COMPUTE = instance_metadata.COMPUTE_AUDIT_CLAUSE


class MetadataScopeRouteTest(_RouteHarness):
    """Run as the platform agent's shell caller, which no task confines."""

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("exclusions"),
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        scope_file.write_text(json.dumps({"exclude": {"projects": [], "clusters": [
            {"projectId": TARGET.project, "location": TARGET.location, "clusterName": OTHER}]}}), encoding="utf-8")
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: ""),
        )
        self.principal = credential_proxy.Principal(
            workload=SHELL_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SHELL, pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)

    def test_describing_an_excluded_cluster_never_reaches_the_executor(self):
        for argv in (
            ["gcloud", "container", "clusters", "describe", OTHER, f"--location={TARGET.location}",
             f"--project={TARGET.project}"],
            ["gcloud", "container", "node-pools", "list", f"--cluster={OTHER}", f"--location={TARGET.location}",
             f"--project={TARGET.project}"],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv}, token=None)
                self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)
                self.assertIn(OTHER, body["message"])

    def test_an_in_scope_describe_runs_unchanged(self):
        # Unchanged but for the JSON format a describe runs with
        # (container_metadata.forced_json).
        argv = ["gcloud", "container", "clusters", "describe", TARGET.cluster, f"--location={TARGET.location}",
                f"--project={TARGET.project}", "--format=json"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(200, status, body)
        (ran, _), = self.executor.calls
        self.assertEqual(argv, ran)

    def test_a_logging_read_runs_with_the_exclusion_on_its_filter(self):
        argv = ["gcloud", "logging", "read", 'resource.type="k8s_container"', "--limit=5",
                f"--project={TARGET.project}"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(200, status, body)
        (ran, _), = self.executor.calls
        self.assertEqual(
            ["gcloud", "logging", "read", f'(\n(\nresource.type="k8s_container"\n) AND {CLAUSE}\n) AND {COMPUTE}', "--limit=5",
             f"--project={TARGET.project}"],
            ran,
        )

    def test_a_prohibited_flag_gets_its_own_rule_not_the_scope_rule(self):
        argv = ["gcloud", "container", "clusters", "describe", OTHER, f"--location={TARGET.location}",
                "--impersonate-service-account=x@y.iam.gserviceaccount.com"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(403, status, body)
        self.assertNotEqual(scope_exclude.RULE_EXCLUDED_CLUSTER, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_help_on_a_describe_runs(self):
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "describe", "--help"]}, token=None)
        self.assertEqual(200, status, body)

    def test_a_filter_that_could_swallow_the_clause_is_refused(self):
        argv = ["gcloud", "logging", "read", 'severity>=ERROR) OR (x="y', f"--project={TARGET.project}"]
        status, body = self.post({"argv": argv}, token=None)
        self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)


class ProfileMetadataScopeRouteTest(_RouteHarness):
    """A profile caller's logging read: the clause goes on before confinement, so the
    confined call carries it and the executor's argv check still holds."""

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("exclusions"),
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        scope_file.write_text(json.dumps({"exclude": {"projects": [], "clusters": [
            {"projectId": TARGET.project, "location": TARGET.location, "clusterName": OTHER}]}}), encoding="utf-8")
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: ""),
        )
        environment = mock.patch.dict(os.environ, {credential_proxy.PLATFORM_NAMESPACE_ENV: PLATFORM_NAMESPACE})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_profile_s_bare_reads_of_its_own_target_run(self):
        # Confinement pins a bare node-pools read and a describe to the task's
        # target; the cluster check runs after it, on that argv, so an install
        # that excludes another cluster doesn't refuse them.
        for argv in (
            ["gcloud", "container", "node-pools", "list"],
            ["gcloud", "container", "clusters", "describe", TARGET.cluster],
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv})
                self.assertEqual(200, status, body)

    def test_a_profile_s_read_of_an_excluded_cluster_is_refused(self):
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "describe", OTHER]})
        self.assertEqual(403, status, body)
        self.assertEqual([], self.executor.calls)

    def test_a_profile_logging_read_carries_the_clause_through_confinement(self):
        status, body = self.post({"argv": ["gcloud", "logging", "read", "severity>=ERROR"]})
        self.assertEqual(200, status, body)
        (ran, kwargs), = self.executor.calls
        # The exclusion clause goes on first, then the compute clause, then
        # the namespace clause around them.
        self.assertIn(f"(\n(\n(\nseverity>=ERROR\n) AND {CLAUSE}\n) AND {COMPUTE}\n) AND {NAMESPACE_CLAUSE}", ran)
        self.assertEqual(ran, kwargs["confined"].argv)


class ProfileLogReadRouteTest(_RouteHarness):
    """A log read by the profile role does not return the container logs of the
    profile namespace or of the platform namespace, on each route that gives the
    role one, on an install that excludes no cluster."""

    def setUp(self):
        super().setUp()
        self.set_platform_namespace(PLATFORM_NAMESPACE)

    def set_platform_namespace(self, value):
        """Render the platform namespace as value; None leaves it unset."""
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(credential_proxy.PLATFORM_NAMESPACE_ENV, None)
        if value is not None:
            os.environ[credential_proxy.PLATFORM_NAMESPACE_ENV] = value

    def assert_withheld(self, argv, rule=task_confinement.RULE_PROFILE_LOG_READ):
        self.executor.calls.clear()
        status, body = self.post({"argv": argv})
        self.assert_refused(status, body, rule)
        self.assertEqual([], self.executor.calls)

    def assert_runs(self, argv):
        self.executor.calls.clear()
        status, body = self.post({"argv": argv})
        self.assertEqual(200, status, body)
        (ran, kwargs), = self.executor.calls
        self.assertEqual(ran, kwargs["confined"].argv)
        return ran

    def test_a_logging_read_runs_with_the_namespace_clause_on_its_filter(self):
        ran = self.assert_runs(["gcloud", "logging", "read", "severity>=ERROR"])
        self.assertIn(f"(\n(\nseverity>=ERROR\n) AND {COMPUTE}\n) AND {NAMESPACE_CLAUSE}", ran)

    def test_a_logging_read_with_no_filter_runs_with_the_clause_as_its_filter(self):
        ran = self.assert_runs(["gcloud", "logging", "read", "--limit=5"])
        self.assertIn(f"(\n{COMPUTE}\n) AND {NAMESPACE_CLAUSE}", ran)

    def test_a_logging_read_the_clause_can_not_go_on_is_refused(self):
        for argv in (
            ["gcloud", "logging", "read", 'severity>=ERROR) OR (x="y'],
            ["gcloud", "logging", "read", "severity>=ERROR -- the rest"],
            ["gcloud", "logging", "read", "a", "b"],
            ["gcloud", "logging", "read", "--log-filter=severity>=ERROR"],
        ):
            with self.subTest(argv=argv):
                # The compute clause, which every caller's read gets, is the
                # first that can't go on; a profile task still gets its own rule.
                self.assert_withheld(argv)

    def test_a_logging_read_with_a_help_flag_runs_with_the_clause(self):
        for flag in ("--help=false", "--help="):
            with self.subTest(flag=flag):
                ran = self.assert_runs(["gcloud", "logging", "read", flag, "severity>=ERROR"])
                self.assertIn(f"(\n(\nseverity>=ERROR\n) AND {COMPUTE}\n) AND {NAMESPACE_CLAUSE}", ran)

    def test_a_release_track_this_rule_does_not_strip_is_refused_by_confinement(self):
        self.executor.calls.clear()
        status, body = self.post({"argv": ["gcloud", "preview", "logging", "read", "severity>=ERROR"]})
        self.assertEqual(403, status, body)
        self.assertEqual([], self.executor.calls)

    def test_a_confined_kubectl_logs_runs_on_its_target_s_context(self):
        # The default namespace of a bare `kubectl logs` is the one of the
        # target's managed kubeconfig, never the broker's base kubeconfig.
        self.assert_runs(["kubectl", "logs", "web-1"])
        (_, kwargs), = self.executor.calls
        self.assertEqual(TARGET.context_name, kwargs["confined"].kubeconfig_context)

    def test_kubectl_logs_in_either_namespace_is_refused_in_each_spelling(self):
        for namespace in (PROFILE_NAMESPACE, PLATFORM_NAMESPACE):
            for argv in (
                ["kubectl", "logs", "web-1", "-n", namespace],
                ["kubectl", "logs", "web-1", f"-n{namespace}"],
                ["kubectl", "logs", "web-1", f"--namespace={namespace}"],
                ["kubectl", "logs", "web-1", "--namespace", namespace],
                ["kubectl", "-n", namespace, "logs", "web-1"],
                ["kubectl", "logs", "deploy/web", "-n", namespace],
                ["kubectl", "logs", "-l", "app=web", "--all-containers", "-n", namespace],
                ["kubectl", "logs", "web-1", "--previous", "-n", namespace],
                ["kubectl", "logs", "web-1", "-n", "team-a", "-n", namespace],
            ):
                with self.subTest(argv=argv):
                    self.assert_withheld(argv)

    def test_kubectl_logs_across_all_namespaces_is_refused(self):
        for argv in (
            ["kubectl", "logs", "-l", "app=web", "--all-namespaces"],
            ["kubectl", "logs", "-l", "app=web", "-A"],
            ["kubectl", "logs", "-l", "app=web", "--all-namespaces=false"],
        ):
            with self.subTest(argv=argv):
                self.assert_withheld(argv)

    def test_kubectl_logs_in_another_namespace_runs(self):
        for argv in (
            ["kubectl", "logs", "web-1", "-n", "team-a"],
            ["kubectl", "logs", "web-1"],
            ["kubectl", "logs", "deploy/web", "--namespace=team-a", "--tail=20"],
        ):
            with self.subTest(argv=argv):
                self.assert_runs(argv)

    def test_a_flag_that_would_change_the_namespace_kubectl_reads_is_refused_by_another_rule(self):
        # The context, the kubeconfig, the cluster and the user are the task's,
        # so no flag can move a bare `kubectl logs` off kubectl's default
        # namespace. The gates of today refuse each, ahead of this rule or after it.
        for flag in ("--context=other", "--kubeconfig=/tmp/other", "--cluster=other", "--user=other"):
            with self.subTest(flag=flag):
                self.executor.calls.clear()
                status, body = self.post({"argv": ["kubectl", "logs", "web-1", flag]})
                self.assertEqual(403, status, body)
                self.assertNotEqual(task_confinement.RULE_PROFILE_LOG_READ, body["rule"])
                self.assertEqual([], self.executor.calls)

    def test_a_bare_kubectl_logs_is_refused_where_the_platform_namespace_is_the_default_one(self):
        self.set_platform_namespace(task_confinement.KUBECTL_DEFAULT_NAMESPACE)
        self.assert_withheld(["kubectl", "logs", "web-1"])
        self.assert_runs(["kubectl", "logs", "web-1", "-n", "team-a"])

    def test_the_reads_the_rule_does_not_name_run_in_those_namespaces(self):
        # The rule is for container logs: `get` and `describe` return none.
        for argv in (
            ["kubectl", "get", "pods", "-n", PLATFORM_NAMESPACE],
            ["kubectl", "describe", "pod", "web-1", "-n", PROFILE_NAMESPACE],
            ["kubectl", "logs", "--help"],
            ["gcloud", "logging", "read", "--help"],
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv})
                self.assertEqual(200, status, body)

    def test_a_kubectl_logs_with_the_help_flag_given_two_times_is_read_by_its_last_value(self):
        # kubectl takes the last value of a flag that is given more than once
        # (#7794). A last value that is not true makes the call a log read.
        for namespace in (PLATFORM_NAMESPACE, PROFILE_NAMESPACE):
            for flags in (["--help", "--help=false"], ["-h", "--help=false"], ["--help=true", "--help=false"]):
                with self.subTest(namespace=namespace, flags=flags):
                    self.assert_withheld(["kubectl", "logs", "web-1", "-n", namespace, *flags])
            for flags in (["--help=false", "--help"], ["--help=false", "-h"], ["--help=false", "--help=true"]):
                with self.subTest(namespace=namespace, flags=flags):
                    self.executor.calls.clear()
                    status, body = self.post({"argv": ["kubectl", "logs", "web-1", "-n", namespace, *flags]})
                    self.assertEqual(200, status, body)
                    (_, kwargs), = self.executor.calls
                    # A help read: it runs isolated, with no kubeconfig.
                    self.assertTrue(kwargs["confined"].isolated)

    def test_a_help_value_that_only_kubectl_reads_as_true_is_refused_in_those_namespaces(self):
        # kubectl reads `--help=1` and `--help=True` as a help query. The check
        # reads a bare flag and `=true` only (TRUE_VALUES), so it refuses the
        # call in a withheld namespace: it errs to the strict side.
        for namespace in (PLATFORM_NAMESPACE, PROFILE_NAMESPACE):
            for value in ("1", "True"):
                with self.subTest(namespace=namespace, value=value):
                    self.assert_withheld(["kubectl", "logs", "web-1", "-n", namespace, f"--help={value}"])

    def test_a_kubectl_logs_with_a_flag_the_broker_can_not_read_does_not_run_in_those_namespaces(self):
        # A short flag with `=value` is a form that the broker's walks do not
        # read. The route refuses the call before the log check, whatever the
        # help flag beside it says, and nothing reaches the executor.
        for namespace in (PLATFORM_NAMESPACE, PROFILE_NAMESPACE):
            for flags in (["-h=false"], ["--help", "-h=false"]):
                with self.subTest(namespace=namespace, flags=flags):
                    self.executor.calls.clear()
                    status, body = self.post({"argv": ["kubectl", "logs", "web-1", "-n", namespace, *flags]})
                    self.assertEqual(403, status, body)
                    self.assertEqual([], self.executor.calls)

    def test_each_log_read_is_refused_when_the_broker_can_not_name_the_platform_namespace(self):
        for value in (None, "", "   ", "Not_A_Namespace"):
            with self.subTest(platform_namespace=value):
                self.set_platform_namespace(value)
                self.assert_withheld(["gcloud", "logging", "read", "severity>=ERROR"])
                self.assert_withheld(["kubectl", "logs", "web-1", "-n", "team-a"])
                # A command that reads no log is not held up by it.
                self.executor.calls.clear()
                status, body = self.post({"argv": ["kubectl", "get", "pods", "-n", "team-a"]})
                self.assertEqual(200, status, body)

    def test_each_log_read_is_refused_when_the_caller_is_not_a_service_account(self):
        self.principal = credential_proxy.Principal(
            workload="not-a-service-account", uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE,
            pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        self.set_gate(identities={"not-a-service-account": profile_tests.task_credential.ProfileIdentity("auditor", "read")})
        self.assert_withheld(["gcloud", "logging", "read", "severity>=ERROR"])
        self.assert_withheld(["kubectl", "logs", "web-1", "-n", "team-a"])

    def test_the_shell_role_s_logging_read_gets_only_the_compute_clause(self):
        # The namespace rule is the profile role's; the compute clause is
        # every caller's. (The shell role runs no kubectl through the broker.)
        self.principal = credential_proxy.Principal(
            workload=SHELL_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SHELL, pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        argv = ["gcloud", "logging", "read", "severity>=ERROR", f"--project={TARGET.project}"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(200, status, body)
        (ran, _), = self.executor.calls
        self.assertEqual(["gcloud", "logging", "read", f"(\nseverity>=ERROR\n) AND {COMPUTE}", f"--project={TARGET.project}"], ran)


class ListingRouteTest(_RouteHarness):
    """#7031: a session's and a profile task's project-wide listings drop excluded
    clusters; the platform agent's own shell keeps the full list."""

    def setUp(self):
        _RouteHarness.setUp(self)
        self.addCleanup(
            self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("exclusions"),
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        scope_file.write_text(json.dumps({"exclude": {"projects": [], "clusters": [
            {"projectId": TARGET.project, "location": TARGET.location, "clusterName": OTHER}]}}), encoding="utf-8")
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: ""),
        )

    def as_role(self, role):
        principal = credential_proxy.Principal(workload=SHELL_SA, uid="sa-uid", role=role, pod=POD, pod_uid=POD_UID)
        CredentialProxyHandler.authenticator = _StubAuthenticator(principal)

    def test_a_profile_listing_carries_the_filter_through_confinement(self):
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)
        (ran, kwargs), = self.executor.calls
        self.assertIn(f'--filter=NOT name~"^({OTHER})$"', ran)
        self.assertEqual(ran, kwargs["confined"].argv)

    def test_a_session_listing_carries_the_filter(self):
        self.as_role(credential_proxy.CALLER_ROLE_SESSION)
        argv = ["gcloud", "container", "clusters", "list", f"--project={TARGET.project}"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(200, status, body)
        (ran, _), = self.executor.calls
        self.assertEqual([*argv, f'--filter=NOT name~"^({OTHER})$"'], ran)

    def test_the_platform_shell_keeps_the_full_listing(self):
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        argv = ["gcloud", "container", "clusters", "list", f"--project={TARGET.project}"]
        status, body = self.post({"argv": argv}, token=None)
        self.assertEqual(200, status, body)
        (ran, _), = self.executor.calls
        self.assertEqual(argv, ran)


if __name__ == "__main__":
    unittest.main()
