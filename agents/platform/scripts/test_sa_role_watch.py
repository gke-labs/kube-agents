#!/usr/bin/env python3
"""Tests for sa_role_watch.py: the management cluster and the project policies
are faked at the sandbox hop, the scope at fleet_scope_targets, and the ledger
is a real file."""

import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import command_policy  # noqa: E402
import fleet_scope_targets  # noqa: E402
import sandbox_exec  # noqa: E402
import sa_role_watch  # noqa: E402

NAMESPACE = "kubeagents-system"
MANAGEMENT = "mgmt-proj"
SCOPED = "team-proj"
AGENT_GSA = "kubeagents-platform-gsa@mgmt-proj.iam.gserviceaccount.com"
FEDERATED_GSA = "kubeagents-broker@mgmt-proj.iam.gserviceaccount.com"
KSA = "kubeagents-platform-agent"


def completed(argv, stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def platform_agent(*, service_account=KSA, wif=None, declared=None, pool=None, chat=None):
    security = {"serviceAccountName": service_account} if service_account else {}
    if wif is not None:
        security["workloadIdentityFederation"] = wif
    if declared is not None:
        security["serviceAccountAnnotations"] = {"iam.gke.io/gcp-service-account": declared}
    if pool is not None:
        security["scopedServiceAccountPool"] = {"enabled": True, "serviceAccounts": [
            {"projectId": project, "serviceAccountEmail": email} for project, email in pool]}
    spec = {"security": security}
    if chat is not None:
        spec["integration"] = {"googleChat": chat}
    return {"metadata": {"name": "platformagent"}, "spec": spec}


def binding(role, *emails, condition=None):
    b = {"role": role, "members": [f"serviceAccount:{e}" for e in emails]}
    if condition:
        b["condition"] = {"title": condition, "expression": "true"}
    return b


def read_only_policy(email=AGENT_GSA):
    return {"bindings": [binding(role, email) for role in sa_role_watch.READ_ONLY_ROLES]}


class FakeSandbox:
    """Answers the watch's argvs; anything else is a test bug."""

    def __init__(self, *, agents=None, annotation=AGENT_GSA, policies=None, service_accounts=None):
        self.agents = [platform_agent()] if agents is None else agents
        self.annotation = annotation
        # Namespace -> {ServiceAccount name: annotation or (annotation, labels)};
        # the agent's own is
        # listed beside them as the live cluster lists it.
        self.service_accounts = service_accounts or {}
        self.policies = policies if policies is not None else {MANAGEMENT: read_only_policy()}
        self.calls = []

    def __call__(self, argv, *, timeout):
        self.calls.append(list(argv))
        if argv[:3] == ["kubectl", "get", sa_role_watch.PLATFORM_AGENT_RESOURCE]:
            return completed(argv, json.dumps({"items": self.agents}))
        if argv[:3] == ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNT_RESOURCE]:
            annotations = {sa_role_watch.WORKLOAD_IDENTITY_ANNOTATION: self.annotation} if self.annotation else {}
            return completed(argv, json.dumps({"metadata": {"name": argv[3], "annotations": annotations}}))
        if argv[:3] == ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE]:
            where = argv[argv.index("-n") + 1]
            named = dict(self.service_accounts.get(where, {}))
            if where == NAMESPACE:
                named.setdefault(KSA, self.annotation)
            items = []
            for name, value in named.items():
                # A value is the annotation, or (annotation, labels).
                value, labels = value if isinstance(value, tuple) else (value, {})
                annotations = {sa_role_watch.WORKLOAD_IDENTITY_ANNOTATION: value} if value else {}
                items.append({"metadata": {"name": name, "annotations": annotations, "labels": labels}})
            return completed(argv, json.dumps({"items": items}))
        if argv[:3] == ["gcloud", "projects", "get-iam-policy"]:
            policy = self.policies.get(argv[3])
            if isinstance(policy, Exception):
                raise policy
            if policy is None:
                return completed(argv, returncode=1, stderr=f"PERMISSION_DENIED on {argv[3]}")
            return completed(argv, json.dumps(policy))
        raise AssertionError(f"unexpected sandbox call: {argv}")


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "sa_role_watch.json"
        env = patch.dict(os.environ, {"GCP_PROJECT_ID": MANAGEMENT, "KUBE_DEFAULT_NAMESPACE": NAMESPACE})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SA_ROLE_WATCH_PROJECT", None)
        self.scope = None
        scope = patch.object(fleet_scope_targets, "declared_scope_targets", side_effect=lambda: self.scope)
        scope.start()
        self.addCleanup(scope.stop)
        # Before the reminder hour unless a test moves it, so a held role stays quiet.
        self.clock = datetime(2026, 10, 20, 9, 25, tzinfo=timezone.utc)
        clock = patch.object(sa_role_watch, "utc_now", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def tick(self, sandbox, *, dry_run=False):
        with patch.object(sa_role_watch, "run_sandbox", sandbox):
            return sa_role_watch.tick(self.state, dry_run=dry_run)

    def scoped(self, *projects, unread=(), management=MANAGEMENT):
        self.scope = fleet_scope_targets.ScopeTargets(
            projects=(management, *projects), unread=tuple(unread), resolved_at="2026-10-13T00:00:00Z",
            path="fleet_scope.json",
        )

    def checked(self, sandbox):
        return [c[3] for c in sandbox.calls if c[:3] == ["gcloud", "projects", "get-iam-policy"]]


class ReadOnlyIsQuiet(WatchTest):
    def test_an_account_holding_only_the_read_only_set_prints_nothing(self):
        self.assertEqual([], self.tick(FakeSandbox()))
        self.assertEqual([], self.tick(FakeSandbox()))

    def test_another_members_admin_role_is_not_this_accounts(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/owner", "someone-else@mgmt-proj.iam.gserviceaccount.com"))
        policy["bindings"].append({"role": "roles/editor", "members": [f"deleted:serviceAccount:{AGENT_GSA}?uid=1"]})
        self.assertEqual([], self.tick(FakeSandbox(policies={MANAGEMENT: policy})))


    def test_a_public_binding_is_held_by_this_account_too(self):
        for principal in ("allUsers", "allAuthenticatedUsers"):
            with self.subTest(principal=principal):
                policy = read_only_policy()
                policy["bindings"].append({"role": "roles/container.admin", "members": [principal]})
                lines = self.tick(FakeSandbox(policies={MANAGEMENT: policy}))
                self.assertEqual(1, len(lines), lines)
                self.assertIn("roles/container.admin (public)", lines[0])
                self.state.unlink(missing_ok=True)

class DriftIsReportedOnChange(WatchTest):
    def admin_policy(self, *roles):
        policy = read_only_policy()
        policy["bindings"] += [binding(role, AGENT_GSA) for role in roles]
        return policy

    def test_a_role_beyond_the_set_names_the_role_and_the_project(self):
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/container.admin")}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.DRIFT_PREFIX, lines[0])
        self.assertIn("`roles/container.admin`", lines[0])
        self.assertIn(f"project `{MANAGEMENT}`", lines[0])
        self.assertIn(AGENT_GSA, lines[0])
        self.assertIn("agent pod and credential broker", lines[0])

    def test_the_same_drift_is_said_once(self):
        sandbox = FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/container.admin")})
        self.assertEqual(1, len(self.tick(sandbox)))
        self.assertEqual([], self.tick(sandbox))

    def test_a_second_role_is_said_alone_and_a_removal_is_said(self):
        self.tick(FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/container.admin")}))
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/container.admin", "roles/owner")}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn("`roles/owner`", lines[0])
        self.assertNotIn("container.admin", lines[0])
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/owner")}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.CLEARED_PREFIX, lines[0])
        self.assertIn("no longer holds `roles/container.admin`", lines[0])

    def test_a_custom_role_and_a_conditional_grant_are_reported(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("projects/mgmt-proj/roles/clusterMaker", AGENT_GSA))
        policy["bindings"].append(binding("roles/container.clusterAdmin", AGENT_GSA, condition="weekdays"))
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: policy}))
        self.assertIn("`projects/mgmt-proj/roles/clusterMaker`", lines[0])
        self.assertIn("`roles/container.clusterAdmin (conditional)`", lines[0])
        # The condition's title is free text a policy author writes; it stays out of chat.
        self.assertNotIn("weekdays", lines[0])

    def billing_agent(self, job_project=MANAGEMENT):
        agent = platform_agent()
        agent["spec"]["integration"] = {"billingExport": {"jobProject": job_project}}
        return agent

    def test_the_billing_job_role_is_expected_on_the_job_project_of_an_install_that_sets_it(self):
        for role in (
            f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}",
            f"organizations/123456789/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}",
        ):
            with self.subTest(role=role):
                policy = read_only_policy()
                policy["bindings"].append(binding(role, AGENT_GSA))
                sandbox = FakeSandbox(agents=[self.billing_agent()], policies={MANAGEMENT: policy})
                self.assertEqual([], self.tick(sandbox, dry_run=True))

    def test_the_billing_job_role_is_reported_where_the_install_does_not_expect_it(self):
        role = f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}"
        policy = read_only_policy()
        policy["bindings"].append(binding(role, AGENT_GSA))
        cases = {
            "no billing setting": [platform_agent()],
            "another job project": [self.billing_agent("another-project")],
        }
        for name, agents in cases.items():
            with self.subTest(case=name):
                lines = self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: policy}), dry_run=True)
                self.assertIn(f"`{role}`", lines[0])

    def test_a_reported_job_role_that_becomes_expected_is_not_called_gone(self):
        role = f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}"
        policy = read_only_policy()
        policy["bindings"].append(binding(role, AGENT_GSA))
        reported = self.tick(FakeSandbox(agents=[platform_agent()], policies={MANAGEMENT: policy}))
        self.assertIn(f"`{role}`", reported[0])
        # The install then sets billingExport; the account still holds the role.
        self.assertEqual([], self.tick(FakeSandbox(agents=[self.billing_agent()], policies={MANAGEMENT: policy})))

    def test_only_the_job_role_by_its_exact_name_is_expected(self):
        for role, suffix in (
            (f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}Admin", ""),
            (f"projects/another-project/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}", ""),
            ("roles/bigquery.jobUser", ""),
            ("roles/bigquery.dataViewer", ""),
            (f"projects/{MANAGEMENT}/roles/kubeAgentsBillingExportRead", ""),
            (f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}", " (conditional)"),
        ):
            with self.subTest(role=role, suffix=suffix):
                policy = read_only_policy()
                policy["bindings"].append(binding(role, AGENT_GSA, condition="always" if suffix else None))
                sandbox = FakeSandbox(agents=[self.billing_agent()], policies={MANAGEMENT: policy})
                lines = self.tick(sandbox, dry_run=True)
                self.assertIn(f"`{role}{suffix}`", lines[0])

    def test_member_case_does_not_hide_a_grant(self):
        policy = read_only_policy()
        policy["bindings"].append({"role": "roles/editor", "members": [f"serviceAccount:{AGENT_GSA.upper()}"]})
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: policy}))
        self.assertIn("`roles/editor`", lines[0])

    def test_every_scoped_project_is_checked(self):
        self.scoped(SCOPED)
        sandbox = FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: self.admin_policy("roles/compute.admin")})
        lines = self.tick(sandbox)
        self.assertEqual(1, len(lines), lines)
        self.assertIn(f"project `{SCOPED}`", lines[0])
        checked = {c[3] for c in sandbox.calls if c[:3] == ["gcloud", "projects", "get-iam-policy"]}
        self.assertEqual({MANAGEMENT, SCOPED}, checked)

    def test_next_mode_reads_projects_from_the_scope_reader_and_never_walks_the_profiles(self):
        # #5621: the watch reads IAM per project and lists no cluster, so under
        # spec.mode: next it changes nothing; it must not walk the profiles.
        self.scoped(SCOPED)
        sandbox = FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: read_only_policy()})
        with patch.dict(os.environ, {fleet_scope_targets.RESOLVED_SCOPE_FILE_ENV: str(Path(self.tmp.name) / "resolved-scope.json")}), patch.object(
            fleet_scope_targets, "profile_identities", side_effect=AssertionError("walked the profiles")
        ):
            self.assertEqual([], self.tick(sandbox))
        self.assertEqual({MANAGEMENT, SCOPED}, set(self.checked(sandbox)))

    def test_a_scoped_project_the_reconcile_could_not_read_is_still_checked(self):
        self.scoped(unread=[(SCOPED, "denied"), (fleet_scope_targets.UNRESOLVED_SCOPE_ROW, "unresolved")])
        sandbox = FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: self.admin_policy("roles/owner")})
        lines = self.tick(sandbox)
        self.assertEqual(2, len(lines), lines)
        self.assertIn(f"project `{SCOPED}`", lines[0])
        # The unresolved row is the scope saying it is partial; that is said too.
        self.assertIn(sa_role_watch.UNRESOLVED_SCOPE_NOTE, lines[1])
        self.assertEqual({MANAGEMENT, SCOPED}, set(self.checked(sandbox)))

    def test_projects_past_max_projects_are_named_not_read(self):
        over = [f"over-{i}" for i in range(sa_role_watch.MAX_PROJECTS_IN_NOTE + 2)]
        self.scoped(unread=[(p, fleet_scope_targets.OUTCOME_OVER_CAP) for p in over])
        sandbox = FakeSandbox()
        lines = self.tick(sandbox)
        self.assertEqual([MANAGEMENT], self.checked(sandbox))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(f"{len(over)} project(s) past the scope's maxProjects", lines[0])
        self.assertIn("and 2 more", lines[0])
        # The note sits inside the failure line's code span, so it carries no backticks of its own.
        self.assertEqual(0, lines[0].count("`") % 2, lines[0])
        self.assertRegex(lines[0], r"`[^`]*over-0[^`]*and 2 more`")
        self.assertEqual([], self.tick(sandbox))

    def test_a_numeric_management_project_is_read_once(self):
        with patch.dict(os.environ, {"GCP_PROJECT_ID": "123456789"}):
            self.scoped(SCOPED)
            sandbox = FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/owner"), SCOPED: read_only_policy()})
            lines = self.tick(sandbox)
        self.assertEqual([MANAGEMENT, SCOPED], self.checked(sandbox))
        self.assertEqual(1, len(lines), lines)

    def test_a_project_leaving_the_scope_says_its_last_drift_once(self):
        self.scoped(SCOPED)
        self.tick(FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: self.admin_policy("roles/owner")}))
        self.scoped()
        lines = self.tick(FakeSandbox())
        self.assertEqual(1, len(lines), lines)
        self.assertIn(f"in project `{SCOPED}` is no longer checked", lines[0])
        self.assertIn("`roles/owner`", lines[0])
        self.assertEqual([], self.tick(FakeSandbox()))

    def test_a_partial_scope_holds_rows_instead_of_dropping_them(self):
        self.scoped(SCOPED)
        self.tick(FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: self.admin_policy("roles/owner")}))

        def unreadable():
            raise fleet_scope_targets.ScopeRenderUnreadable("KUBEAGENTS_SCOPE_FILE=/x cannot be read")

        with patch.object(fleet_scope_targets, "declared_scope_targets", side_effect=unreadable):
            lines = self.tick(FakeSandbox())
        self.assertEqual(1, len(lines), lines)
        self.assertIn("`spec.scope`", lines[0])
        # Back in full: the held drift is not re-announced, and the scope's return is said once.
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: self.admin_policy("roles/owner")}))
        self.assertEqual([sa_role_watch.SCOPE_RECOVERED_LINE], lines)

    def test_losing_the_sandbox_mid_tick_is_one_line(self):
        self.scoped(*[f"p{i}" for i in range(6)])
        gone = sandbox_exec.SandboxUnavailable("could not reach the shell sandbox: Connection refused")
        sandbox = FakeSandbox(policies={p: gone for p in [MANAGEMENT, *[f"p{i}" for i in range(6)]]})
        lines = self.tick(sandbox)
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.CHECK_FAILED_PREFIX, lines[0])

    def test_error_text_cannot_leave_its_code_span(self):
        sandbox = FakeSandbox(policies={})
        real = sandbox.__call__

        def noisy(argv, *, timeout):
            r = real(argv, timeout=timeout)
            if argv[:3] == ["gcloud", "projects", "get-iam-policy"]:
                r.stderr = "denied `\n` **now**\nsecond line"
            return r

        lines = self.tick(noisy)
        self.assertNotIn("`\\n`", lines[0])
        self.assertEqual(1, lines[0].count("\n") + 1)
        # The project's span and the error text's span: `**now**` stays inside one.
        self.assertEqual(4, lines[0].count("`"))
        self.assertRegex(lines[0], r"`[^`]*\*\*now\*\*[^`]*`")

    def test_dry_run_writes_no_ledger(self):
        self.tick(FakeSandbox(policies={MANAGEMENT: self.admin_policy("roles/owner")}), dry_run=True)
        self.assertFalse(self.state.exists())


class HeldDriftIsRepeatedDaily(WatchTest):
    def admin_sandbox(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/container.admin", AGENT_GSA))
        return FakeSandbox(policies={MANAGEMENT: policy})

    def at(self, day, hour):
        self.clock = datetime(2026, 10, day, hour, 25, tzinfo=timezone.utc)

    def test_a_held_role_is_said_again_once_a_day_from_the_reminder_hour(self):
        sandbox = self.admin_sandbox()
        self.at(20, 9)
        self.assertEqual(1, len(self.tick(sandbox)))
        self.at(20, 11)
        self.assertEqual([], self.tick(sandbox))
        self.at(20, 12)
        self.assertEqual([], self.tick(sandbox), "said at 09:25 today, so not repeated today")
        self.at(21, 11)
        self.assertEqual([], self.tick(sandbox))
        self.at(21, 12)
        lines = self.tick(sandbox)
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.DRIFT_PREFIX, lines[0])
        self.assertIn("still holds `roles/container.admin`", lines[0])
        self.assertIn(f"project `{MANAGEMENT}`", lines[0])
        self.at(21, 13)
        self.assertEqual([], self.tick(sandbox))
        self.at(22, 14)
        self.assertEqual(1, len(self.tick(sandbox)), "a missed reminder tick is made up later that day")

    def test_a_ledger_without_reminder_dates_reminds_at_the_hour(self):
        sandbox = self.admin_sandbox()
        self.tick(sandbox)
        state = json.loads(self.state.read_text())
        del state["said_on"]
        self.state.write_text(json.dumps(state))
        self.at(20, 12)
        self.assertEqual(1, len(self.tick(sandbox)))

    def test_a_cleared_role_is_not_repeated(self):
        self.tick(self.admin_sandbox())
        self.tick(FakeSandbox())
        self.at(21, 12)
        self.assertEqual([], self.tick(FakeSandbox()))
        self.assertEqual({}, json.loads(self.state.read_text())["said_on"])


class FailuresHoldTheirRows(WatchTest):
    def test_an_unreadable_project_keeps_its_drift_and_says_so_once(self):
        admin = read_only_policy()
        admin["bindings"].append(binding("roles/owner", AGENT_GSA))
        self.tick(FakeSandbox(policies={MANAGEMENT: admin}))
        lines = self.tick(FakeSandbox(policies={}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.PROJECT_UNREAD_PREFIX, lines[0])
        self.assertIn("PERMISSION_DENIED", lines[0])
        self.assertEqual([], self.tick(FakeSandbox(policies={})))
        # Back, with the role still there: recovery is said, the role is not repeated.
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: admin}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.PROJECT_RECOVERED_PREFIX, lines[0])

    def test_a_timeout_is_a_project_failure_not_a_crash(self):
        sandbox = FakeSandbox(policies={MANAGEMENT: subprocess.TimeoutExpired(["gcloud"], 60)})
        lines = self.tick(sandbox)
        self.assertIn("timed out after 60s", lines[0])

    def test_a_cluster_read_failure_is_said_once_and_recovers(self):
        broken = FakeSandbox(agents=[])
        lines = self.tick(broken)
        self.assertEqual(1, len(lines), lines)
        self.assertIn(sa_role_watch.CHECK_FAILED_PREFIX, lines[0])
        self.assertIn(f"no PlatformAgent in namespace {NAMESPACE}", lines[0])
        self.assertEqual([], self.tick(broken))
        self.assertEqual([sa_role_watch.CHECK_RECOVERED_LINE], self.tick(FakeSandbox()))

    def test_an_unreadable_scope_still_checks_the_management_project(self):
        def unreadable():
            raise fleet_scope_targets.ScopeRenderUnreadable("KUBEAGENTS_SCOPE_FILE=/x cannot be read")

        with patch.object(fleet_scope_targets, "declared_scope_targets", side_effect=unreadable):
            sandbox = FakeSandbox()
            lines = self.tick(sandbox)
        self.assertEqual(1, len(lines), lines)
        self.assertIn("`spec.scope`", lines[0])
        self.assertTrue(any(c[:3] == ["gcloud", "projects", "get-iam-policy"] for c in sandbox.calls))


class Identities(WatchTest):
    def test_without_federation_one_account_is_both_pods(self):
        identities, account, annotated = self.read(FakeSandbox())
        self.assertEqual({AGENT_GSA: [sa_role_watch.AGENT_POD_SOURCE, sa_role_watch.BROKER_SOURCE]}, identities)
        self.assertEqual(f"{NAMESPACE}/{KSA}", account)

    def test_federation_adds_the_brokers_own_account(self):
        wif = {"audience": "//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/p/providers/q",
               "serviceAccountEmail": FEDERATED_GSA}
        sandbox = FakeSandbox(agents=[platform_agent(wif=wif)])
        identities, _, _ = self.read(sandbox)
        self.assertEqual({AGENT_GSA: [sa_role_watch.AGENT_POD_SOURCE], FEDERATED_GSA: [sa_role_watch.BROKER_SOURCE]}, identities)

    def test_a_half_filled_federation_block_is_not_armed(self):
        sandbox = FakeSandbox(agents=[platform_agent(wif={"serviceAccountEmail": FEDERATED_GSA})])
        identities, _, _ = self.read(sandbox)
        self.assertEqual([AGENT_GSA], list(identities))

    def test_the_cr_name_is_the_default_service_account(self):
        sandbox = FakeSandbox(agents=[platform_agent(service_account="")])
        _, account, _ = self.read(sandbox)
        self.assertEqual(f"{NAMESPACE}/platformagent", account)

    def test_a_federated_drift_names_the_broker(self):
        wif = {"audience": "//iam.googleapis.com/projects/1/x", "serviceAccountEmail": FEDERATED_GSA}
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/container.admin", FEDERATED_GSA))
        lines = self.tick(FakeSandbox(agents=[platform_agent(wif=wif)], annotation=None, policies={MANAGEMENT: policy}))
        drift = [line for line in lines if line.startswith(sa_role_watch.DRIFT_PREFIX)]
        self.assertEqual(1, len(drift), lines)
        self.assertIn(f"`{FEDERATED_GSA}` (credential broker)", drift[0])

    def test_a_repointed_annotation_says_the_old_accounts_drift_once(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/owner", AGENT_GSA))
        self.tick(FakeSandbox(policies={MANAGEMENT: policy}))
        other = "other-gsa@mgmt-proj.iam.gserviceaccount.com"
        lines = self.tick(FakeSandbox(annotation=other, policies={MANAGEMENT: policy}))
        self.assertEqual(1, len(lines), lines)
        self.assertIn(f"`{AGENT_GSA}` in project `{MANAGEMENT}` is no longer checked", lines[0])

    def test_an_absent_annotation_is_said_once_and_its_return_is_said(self):
        wif = {"audience": "//iam.googleapis.com/projects/1/x", "serviceAccountEmail": FEDERATED_GSA}
        absent = FakeSandbox(agents=[platform_agent(wif=wif)], annotation=None,
                             policies={MANAGEMENT: read_only_policy(FEDERATED_GSA)})
        lines = self.tick(absent)
        self.assertEqual([sa_role_watch.NO_ANNOTATION_NOTE.format(account=f"{NAMESPACE}/{KSA}")], lines)
        self.assertEqual([], self.tick(absent))
        back = FakeSandbox(agents=[platform_agent(wif=wif)], policies={MANAGEMENT: read_only_policy(FEDERATED_GSA)})
        lines = self.tick(back)
        self.assertIn(sa_role_watch.ANNOTATION_RESTORED_NOTE.format(account=f"{NAMESPACE}/{KSA}", email=AGENT_GSA), lines)

    def test_an_annotation_that_is_not_an_email_is_refused_not_quoted(self):
        lines = self.tick(FakeSandbox(annotation="x`\n**pwned**"))
        self.assertEqual(1, len(lines), lines)
        self.assertIn("is not a service account email", lines[0])
        self.assertNotIn("pwned", lines[0])

    def test_no_account_anywhere_fails_the_check(self):
        lines = self.tick(FakeSandbox(annotation=None))
        self.assertEqual(1, len(lines), lines)
        self.assertIn("names a Google service account", lines[0])

    def read(self, sandbox):
        with patch.object(sa_role_watch, "run_sandbox", sandbox):
            agent = sa_role_watch.read_platform_agent(NAMESPACE)
            return sa_role_watch.read_identities(NAMESPACE, agent)[:3]


LITELLM_GSA = "kubeagents-litellm@mgmt-proj.iam.gserviceaccount.com"
POOL_GSA = "scoped-team@mgmt-proj.iam.gserviceaccount.com"
CHAT_GSA = "chat-app@chat-proj.iam.gserviceaccount.com"
OTHER_GSA = "other-gsa@mgmt-proj.iam.gserviceaccount.com"


class EveryAgentIdentity(WatchTest):
    """Beyond the agent's own two accounts: the one the PlatformAgent declares
    (a floor the live ServiceAccount cannot remove), each scoped pool account in
    its own project, the Chat account, and every Workload Identity annotation in
    the agent's two namespaces."""

    def drift(self, lines):
        return [line for line in lines if line.startswith(sa_role_watch.DRIFT_PREFIX)]

    def test_a_removed_live_annotation_keeps_the_declared_account_checked(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/owner", AGENT_GSA))
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], annotation=None,
                                      policies={MANAGEMENT: policy}))
        self.assertIn(sa_role_watch.ANNOTATION_MISMATCH_NOTE.format(
            account=f"{NAMESPACE}/{KSA}", live="no account", cr=AGENT_GSA.lower()), lines)
        self.assertEqual(1, len(self.drift(lines)), lines)
        self.assertIn(f"`{AGENT_GSA.lower()}` ({sa_role_watch.CR_ANNOTATION_SOURCE})", self.drift(lines)[0])
        # Said once, and the drift stays recorded rather than "no longer checked".
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], annotation=None,
                                      policies={MANAGEMENT: policy}))
        self.assertEqual([], lines)
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], policies={MANAGEMENT: policy}))
        self.assertIn(sa_role_watch.ANNOTATION_AGREES_NOTE.format(account=f"{NAMESPACE}/{KSA}", cr=AGENT_GSA.lower()), lines)
        self.assertEqual([], self.drift(lines), lines)

    def test_a_repointed_live_annotation_checks_both_accounts(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/editor", AGENT_GSA, OTHER_GSA))
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], annotation=OTHER_GSA,
                                      policies={MANAGEMENT: policy}))
        drifted = " ".join(self.drift(lines))
        self.assertIn(f"`{AGENT_GSA.lower()}`", drifted)
        self.assertIn(f"`{OTHER_GSA.lower()}`", drifted)
        self.assertTrue(any(f"names `{OTHER_GSA}`" in line for line in lines), lines)

    def test_a_helper_is_allowed_its_baseline_and_reported_beyond_it(self):
        policy = read_only_policy()
        policy["bindings"] += [binding("roles/aiplatform.user", LITELLM_GSA), binding("roles/container.admin", LITELLM_GSA)]
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {sa_role_watch.LITELLM_SERVICE_ACCOUNT: LITELLM_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn(f"`{LITELLM_GSA}` (ServiceAccount {NAMESPACE}/{sa_role_watch.LITELLM_SERVICE_ACCOUNT})", drift[0])
        self.assertIn("`roles/container.admin`", drift[0])
        self.assertNotIn("aiplatform", drift[0])

    def test_a_renamed_litellm_account_keeps_its_baseline_by_the_charts_label(self):
        # litellm.vertex.serviceAccountName set: the chart labels the account
        # it creates under that name as LiteLLM's.
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/aiplatform.user", LITELLM_GSA))
        labels = {sa_role_watch.HELPER_LABEL: "litellm"}
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {"team-litellm": (LITELLM_GSA, labels)}})
        self.assertEqual([], self.drift(self.tick(sandbox)))

    def test_an_unlabelled_account_under_another_name_gets_no_helper_baseline(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/aiplatform.user", OTHER_GSA))
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {"team-litellm": (OTHER_GSA, {sa_role_watch.HELPER_LABEL: "other"})}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn("`roles/aiplatform.user`", drift[0])

    def test_an_annotated_account_in_the_profiles_namespace_is_checked(self):
        profiles = NAMESPACE + sa_role_watch.PROFILES_NAMESPACE_SUFFIX
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/aiplatform.user", OTHER_GSA))
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={profiles: {"p-read": OTHER_GSA, "p-write": None}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn(f"(ServiceAccount {profiles}/p-read)", drift[0])
        self.assertIn(["kubectl", "get", "serviceaccounts", "-n", profiles, "-o", "json"], sandbox.calls)

    def test_unannotated_accounts_add_nothing(self):
        sandbox = FakeSandbox(service_accounts={NAMESPACE + sa_role_watch.PROFILES_NAMESPACE_SUFFIX: {"p-read": None}})
        self.assertEqual([], self.tick(sandbox))

    def test_a_pool_account_is_checked_in_its_own_project_and_the_base_ones_and_allowed_no_role(self):
        # The agent can mint the pool account's token, so a role on it in the
        # management project is as reachable as one in its own project.
        mgmt = read_only_policy()
        mgmt["bindings"].append(binding("roles/owner", POOL_GSA))
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        sandbox = FakeSandbox(agents=[platform_agent(pool=[(SCOPED, POOL_GSA)])],
                              policies={MANAGEMENT: mgmt, SCOPED: team})
        drift = self.drift(self.tick(sandbox))
        self.assertIn(SCOPED, self.checked(sandbox))
        self.assertEqual(2, len(drift), drift)
        joined = " ".join(drift)
        self.assertIn(f"`{POOL_GSA}` ({sa_role_watch.SCOPED_POOL_SOURCE}) holds `roles/owner` in project `{MANAGEMENT}`", joined)
        self.assertIn(f"`{POOL_GSA}` ({sa_role_watch.SCOPED_POOL_SOURCE}) holds `roles/container.viewer` in project `{SCOPED}`", joined)

    def test_a_pool_project_past_the_cap_is_not_read_for_the_pool_account(self):
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        self.scoped(unread=[(SCOPED, fleet_scope_targets.OUTCOME_OVER_CAP)])
        sandbox = FakeSandbox(agents=[platform_agent(pool=[(SCOPED, POOL_GSA)])],
                              policies={MANAGEMENT: read_only_policy(), SCOPED: team})
        self.tick(sandbox)
        self.assertNotIn(SCOPED, self.checked(sandbox))

    def test_the_chat_account_is_checked_in_the_base_projects_and_its_own_is_named_once(self):
        # The agent has no role on a Chat project of its own, so its policy is
        # never read; that is said once, not as a failure every tick.
        mgmt = read_only_policy()
        mgmt["bindings"].append(binding("roles/pubsub.admin", CHAT_GSA))
        agents = [platform_agent(chat={"enabled": True, "projectId": "chat-proj", "serviceAccountEmail": CHAT_GSA})]
        sandbox = FakeSandbox(agents=agents, policies={MANAGEMENT: mgmt})
        lines = self.tick(sandbox)
        self.assertNotIn("chat-proj", self.checked(sandbox))
        drift = self.drift(lines)
        self.assertEqual(1, len(drift), drift)
        self.assertIn(f"`{CHAT_GSA}` ({sa_role_watch.CHAT_SOURCE}) holds `roles/pubsub.admin` in project `{MANAGEMENT}`", drift[0])
        note = sa_role_watch.CHAT_PROJECT_NOTE.format(email=CHAT_GSA, project="chat-proj")
        self.assertIn(note, lines)
        self.assertNotIn(note, self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: mgmt})))

    def test_a_chat_account_in_a_checked_project_gets_no_note(self):
        self.scoped("chat-proj")
        agents = [platform_agent(chat={"enabled": True, "projectId": "chat-proj", "serviceAccountEmail": CHAT_GSA})]
        lines = self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: read_only_policy(), "chat-proj": {"bindings": []}}))
        self.assertFalse(any("Google Chat account" in line for line in lines), lines)

    def test_a_chat_account_that_is_not_an_email_is_neither_checked_nor_named(self):
        # The CRD takes any string there; a backtick would leave the note's code span.
        bad = "chat`\nbot@example.iam.gserviceaccount.com"
        agents = [platform_agent(chat={"enabled": True, "projectId": "chat-proj", "serviceAccountEmail": bad})]
        lines = self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: read_only_policy()}))
        self.assertFalse(any("Google Chat account" in line or "chat`" in line for line in lines), lines)
        self.assertEqual(("", ""), sa_role_watch.chat_account(agents[0]))

    def test_a_switched_off_chat_account_is_not_checked(self):
        mgmt = read_only_policy()
        mgmt["bindings"].append(binding("roles/pubsub.admin", CHAT_GSA))
        agents = [platform_agent(chat={"enabled": False, "projectId": "chat-proj", "serviceAccountEmail": CHAT_GSA})]
        self.assertEqual([], self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: mgmt})))

    def test_an_account_named_twice_takes_the_stricter_rule(self):
        # The agent's own account annotated on the LiteLLM ServiceAccount too:
        # the helper's baseline does not widen what the agent may hold.
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/aiplatform.user", AGENT_GSA))
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {sa_role_watch.LITELLM_SERVICE_ACCOUNT: AGENT_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn("`roles/aiplatform.user`", drift[0])

    def test_an_account_named_by_chat_and_an_annotation_is_checked_once_under_both_names(self):
        # The Chat account annotated on a helper too: one account, checked in
        # the management project, named by both.
        mgmt = read_only_policy()
        mgmt["bindings"].append(binding("roles/storage.admin", CHAT_GSA))
        sandbox = FakeSandbox(agents=[platform_agent(chat={"enabled": True, "projectId": "chat-proj", "serviceAccountEmail": CHAT_GSA})],
                              policies={MANAGEMENT: mgmt},
                              service_accounts={NAMESPACE: {"helper": CHAT_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn("`roles/storage.admin` in project `mgmt-proj`", drift[0])
        self.assertIn(sa_role_watch.CHAT_SOURCE, drift[0])
        self.assertIn(f"ServiceAccount {NAMESPACE}/helper", drift[0])

    def test_a_live_annotation_that_is_not_an_email_is_a_mismatch_not_a_failed_check(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/owner", AGENT_GSA))
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], annotation="pwned`\nx",
                                      policies={MANAGEMENT: policy}))
        self.assertIn(sa_role_watch.ANNOTATION_MISMATCH_NOTE.format(
            account=f"{NAMESPACE}/{KSA}", live=sa_role_watch.ANNOTATION_INVALID_SHOWN, cr=AGENT_GSA.lower()), lines)
        self.assertNotIn("pwned", " ".join(lines))
        self.assertEqual(1, len(self.drift(lines)), lines)
        self.assertIn(f"`{AGENT_GSA.lower()}` ({sa_role_watch.CR_ANNOTATION_SOURCE})", self.drift(lines)[0])

    def test_a_withdrawn_declaration_with_no_live_annotation_says_so_once(self):
        # Federated, so the broker's account is left to check once the
        # declaration goes.
        wif = {"audience": "aud", "serviceAccountEmail": FEDERATED_GSA}
        policies = {MANAGEMENT: {"bindings": [*read_only_policy()["bindings"], *read_only_policy(FEDERATED_GSA)["bindings"]]}}
        self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA, wif=wif)], annotation=None, policies=policies))
        note = sa_role_watch.NO_ANNOTATION_NOTE.format(account=f"{NAMESPACE}/{KSA}")
        self.assertEqual([note], self.tick(FakeSandbox(agents=[platform_agent(wif=wif)], annotation=None, policies=policies)))
        self.assertEqual([], self.tick(FakeSandbox(agents=[platform_agent(wif=wif)], annotation=None, policies=policies)))

    def test_the_billing_job_role_is_expected_of_the_agents_accounts_only(self):
        role = f"projects/{MANAGEMENT}/roles/{sa_role_watch.BILLING_JOBS_ROLE_ID}"
        agent = platform_agent()
        agent["spec"]["integration"] = {"billingExport": {"jobProject": MANAGEMENT}}
        policy = read_only_policy()
        policy["bindings"].append(binding(role, AGENT_GSA, LITELLM_GSA))
        sandbox = FakeSandbox(agents=[agent], policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {sa_role_watch.LITELLM_SERVICE_ACCOUNT: LITELLM_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn(f"`{LITELLM_GSA}`", drift[0])

    def test_an_unreadable_pool_project_holds_the_pool_accounts_rows(self):
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        agents = [platform_agent(pool=[(SCOPED, POOL_GSA)])]
        self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: read_only_policy(), SCOPED: team}))
        lines = self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: read_only_policy()}))
        self.assertFalse(any(line.startswith(sa_role_watch.UNWATCHED_PREFIX) for line in lines), lines)
        self.assertFalse(any(line.startswith(sa_role_watch.CLEARED_PREFIX) for line in lines), lines)
        # Back, still held: nothing is said again as new.
        self.assertEqual([f"{sa_role_watch.PROJECT_RECOVERED_PREFIX} `{SCOPED}`."],
                         self.tick(FakeSandbox(agents=agents, policies={MANAGEMENT: read_only_policy(), SCOPED: team})))

    def test_a_pool_account_dropped_from_the_install_is_said_once_as_no_longer_checked(self):
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        self.tick(FakeSandbox(agents=[platform_agent(pool=[(SCOPED, POOL_GSA)])],
                              policies={MANAGEMENT: read_only_policy(), SCOPED: team}))
        lines = self.tick(FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: team}))
        self.assertEqual(1, len(lines), lines)
        self.assertTrue(lines[0].startswith(sa_role_watch.UNWATCHED_PREFIX), lines)
        self.assertIn(f"`{POOL_GSA}` in project `{SCOPED}`", lines[0])
        self.assertEqual([], self.tick(FakeSandbox(policies={MANAGEMENT: read_only_policy(), SCOPED: team})))

    def test_the_agents_own_service_account_is_not_listed_again_as_a_helper(self):
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/owner", AGENT_GSA))
        drift = self.drift(self.tick(FakeSandbox(policies={MANAGEMENT: policy})))
        self.assertEqual(1, len(drift), drift)
        self.assertNotIn(f"ServiceAccount {NAMESPACE}/{KSA}", drift[0])

    def test_a_public_binding_is_named_only_for_accounts_not_allowed_the_role(self):
        policy = read_only_policy()
        policy["bindings"].append({"role": "roles/aiplatform.user", "members": ["allAuthenticatedUsers"]})
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={NAMESPACE: {sa_role_watch.LITELLM_SERVICE_ACCOUNT: LITELLM_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn(f"`{AGENT_GSA}`", drift[0])
        self.assertIn(f"`roles/aiplatform.user{sa_role_watch.PUBLIC_SUFFIX}`", drift[0])

    def test_a_helper_baseline_holds_only_in_the_agents_own_namespace(self):
        profiles = NAMESPACE + sa_role_watch.PROFILES_NAMESPACE_SUFFIX
        policy = read_only_policy()
        policy["bindings"].append(binding("roles/aiplatform.user", OTHER_GSA))
        sandbox = FakeSandbox(policies={MANAGEMENT: policy},
                              service_accounts={profiles: {sa_role_watch.LITELLM_SERVICE_ACCOUNT: OTHER_GSA}})
        drift = self.drift(self.tick(sandbox))
        self.assertEqual(1, len(drift), drift)
        self.assertIn("`roles/aiplatform.user`", drift[0])

    def test_a_declaration_repointed_while_the_live_annotation_disagrees_is_said(self):
        policies = {MANAGEMENT: {"bindings": [*read_only_policy()["bindings"], *read_only_policy(OTHER_GSA)["bindings"]]}}
        self.tick(FakeSandbox(agents=[platform_agent(declared=AGENT_GSA)], annotation=None, policies=policies))
        lines = self.tick(FakeSandbox(agents=[platform_agent(declared=OTHER_GSA)], annotation=None, policies=policies))
        self.assertIn(sa_role_watch.ANNOTATION_MISMATCH_NOTE.format(
            account=f"{NAMESPACE}/{KSA}", live="no account", cr=OTHER_GSA.lower()), lines)

    def test_an_annotation_restored_by_way_of_the_platform_agent_is_said(self):
        wif = {"audience": "aud", "serviceAccountEmail": FEDERATED_GSA}
        policies = {MANAGEMENT: {"bindings": [*read_only_policy()["bindings"], *read_only_policy(FEDERATED_GSA)["bindings"]]}}
        self.tick(FakeSandbox(agents=[platform_agent(wif=wif)], annotation=None, policies=policies))
        lines = self.tick(FakeSandbox(agents=[platform_agent(wif=wif, declared=AGENT_GSA)], policies=policies))
        self.assertEqual([sa_role_watch.ANNOTATION_RESTORED_NOTE.format(account=f"{NAMESPACE}/{KSA}", email=AGENT_GSA)], lines)

    def test_a_moved_pool_project_is_said_even_while_the_scope_is_read_in_part(self):
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        self.scoped(unread=[(fleet_scope_targets.UNRESOLVED_SCOPE_ROW, "unresolved")])
        self.tick(FakeSandbox(agents=[platform_agent(pool=[(SCOPED, POOL_GSA)])],
                              policies={MANAGEMENT: read_only_policy(), SCOPED: team, "other-team": {"bindings": []}}))
        lines = self.tick(FakeSandbox(agents=[platform_agent(pool=[("other-team", POOL_GSA)])],
                                      policies={MANAGEMENT: read_only_policy(), SCOPED: team, "other-team": {"bindings": []}}))
        unwatched = [line for line in lines if line.startswith(sa_role_watch.UNWATCHED_PREFIX)]
        self.assertEqual(1, len(unwatched), lines)
        self.assertIn(f"`{POOL_GSA}` in project `{SCOPED}`", unwatched[0])

    def test_a_pool_accounts_drift_line_says_it_should_hold_no_role(self):
        mgmt = read_only_policy()
        mgmt["bindings"].append(binding("roles/owner", AGENT_GSA))
        team = {"bindings": [binding("roles/container.viewer", POOL_GSA)]}
        drift = self.drift(self.tick(FakeSandbox(agents=[platform_agent(pool=[(SCOPED, POOL_GSA)])],
                                                 policies={MANAGEMENT: mgmt, SCOPED: team})))
        pool = [line for line in drift if POOL_GSA in line]
        agent = [line for line in drift if AGENT_GSA in line]
        self.assertEqual(1, len(pool), drift)
        self.assertTrue(pool[0].endswith(sa_role_watch.NO_ROLE_DRIFT_ADVICE), pool[0])
        self.assertNotIn("read-only set", pool[0])
        self.assertTrue(agent[0].endswith(sa_role_watch.DRIFT_ADVICE), agent[0])


class TheBrokerAllowsWhatTheWatchRuns(unittest.TestCase):
    """Every argv the watch sends, put through the broker's own policy: a
    refused verb would turn every tick into a "check failed" line."""

    def test_each_argv_is_allowed(self):
        argvs = [
            ["kubectl", "get", sa_role_watch.PLATFORM_AGENT_RESOURCE, "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNT_RESOURCE, KSA, "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE, "-n", NAMESPACE, "-o", "json"],
            ["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE, "-n",
             NAMESPACE + sa_role_watch.PROFILES_NAMESPACE_SUFFIX, "-o", "json"],
            ["gcloud", "projects", "get-iam-policy", MANAGEMENT, "--format=json"],
            list(sa_role_watch.CONFIG_PROJECT_ARGV),
        ]
        for argv in argvs:
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertTrue(decision.allowed, f"{argv}: {decision.rule_id} {decision.message}")

    def test_the_policy_write_beside_the_read_stays_refused(self):
        decision = command_policy.evaluate(["gcloud", "projects", "set-iam-policy", MANAGEMENT, "policy.json"])
        self.assertFalse(decision.allowed)



# Script mode reads its run state with the fleet-audit store client, which
# the worker image ships beside it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
import report_status  # noqa: E402

STREAM = "sa-role-watch"
REPO = "acme/gitops"
DRIFT_POLICY = {"bindings": [*read_only_policy()["bindings"], binding("roles/container.admin", AGENT_GSA)]}


#: The real resolver: ScriptMode stubs sa_role_watch.publish_repo.
PUBLISH_REPO = sa_role_watch.publish_repo


class FakeStore:
    """The audit-report store as BrokerReportStore answers it, in memory: a
    state record is written once (the same bytes again is a retry, other bytes
    a 409), and the broker stamps each ring entry and `latest` with the run."""

    def __init__(self):
        self.records: dict[str, bytes] = {}
        self.ring: dict[str, bytes] = {}
        self.writers: dict[str, str] = {}
        self.latest: bytes | None = None
        self.latest_by: str | None = None
        self.task = ""
        self.writes: list[tuple] = []

    def stamp(self, audit_id):
        return f"{report_status.REPORT_WRITER_BUILTIN}:{audit_id}:{self.task}"

    def latest_writer(self, audit_id, repo):
        return self.latest_by

    def list_runs(self, audit_id, repo):
        return sorted(self.ring)

    def run_writer(self, audit_id, repo, name):
        return self.writers.get(name)

    def read_run_record(self, prefix, audit_id, repo, run):
        return self.records.get(prefix + run)

    def write_run_record(self, prefix, audit_id, repo, run, data):
        key = prefix + run
        self.writes.append(("record", audit_id, repo, key))
        if key in self.records and self.records[key] != data:
            raise report_status.ReportStoreError("this run's state record is written already", 409)
        self.records[key] = data

    def write_run(self, audit_id, repo, name, data):
        self.writes.append(("run", audit_id, repo, name))
        self.ring[name] = data
        self.writers[name] = self.stamp(audit_id)

    def write_latest(self, audit_id, repo, data):
        self.writes.append(("latest", audit_id, repo))
        assert data in self.ring.values(), "latest is not a copy of a ring entry"
        self.latest, self.latest_by = data, self.stamp(audit_id)


class ScriptMode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {
            sa_role_watch.SCRIPT_MODE_ENV: str(Path(self.tmp.name) / "task-token"),
            sa_role_watch.BROKER_URL_ENV: "http://broker.invalid:8080",
            sa_role_watch.PARAM_MANAGEMENT_PROJECT_ENV: MANAGEMENT,
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = FakeStore()
        self.task = "task-1"
        self.sandbox = FakeSandbox()
        for target, name, value in (
            (report_status, "BrokerReportStore", lambda url, log=None: self.store),
            (report_status, "task_trigger_stream", lambda: STREAM),
            (report_status, "task_id_from_credential", lambda: self.task),
            (sa_role_watch, "publish_repo", lambda: REPO),
            (sa_role_watch, "BrokerReads", lambda url: (lambda argv, *, timeout: sa_role_watch.read_json(argv, timeout=timeout))),
            (sa_role_watch, "run_sandbox", lambda argv, *, timeout: self.sandbox(argv, timeout=timeout)),
            (fleet_scope_targets, "declared_scope_targets", mock_scope_never_read),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clock = datetime(2026, 10, 20, 9, 25, tzinfo=timezone.utc)
        clock = patch.object(sa_role_watch, "utc_now", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def run_once(self, task=None):
        self.task = self.store.task = task or self.task
        out, err = io.StringIO(), io.StringIO()
        code = sa_role_watch.run_script(out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def test_a_quiet_run_prints_silent_after_claiming_the_run(self):
        code, out, _ = self.run_once()
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual(["record", "run", "latest"], [w[0] for w in self.store.writes])
        self.assertEqual(("record", STREAM, REPO, "state-task-1"), self.store.writes[0])
        record = json.loads(self.store.records["state-task-1"])
        self.assertEqual("task-1", record["run_id"])
        self.assertEqual(sa_role_watch.STATE_SCHEMA_VERSION, record["version"])
        envelope = json.loads(self.store.latest)
        self.assertEqual({"audit_id": STREAM, "repo": REPO, "outcome": "ok", "silent_ok": True}, {
            k: envelope[k] for k in ("audit_id", "repo", "outcome", "silent_ok")})
        name = next(iter(self.store.ring))
        self.assertRegex(name, report_status.RUN_NAME_RE)

    def test_the_ring_entry_is_named_for_the_runs_finished_at(self):
        # A status view reads a ring entry named later than latest's
        # finished_at as a run whose latest write did not land
        # (report_status._newer_ring_entry): one clock reading names both.
        ticks = iter(range(1, 1000))
        self.clock_at = lambda: self.clock.replace(microsecond=0) + timedelta(microseconds=123457 * next(ticks))
        with patch.object(sa_role_watch, "utc_now", side_effect=lambda: self.clock_at()):
            code, _, _ = self.run_once()
        self.assertEqual(0, code)
        finished = datetime.fromisoformat(json.loads(self.store.latest)["finished_at"])
        self.assertNotEqual(0, finished.microsecond)
        self.assertEqual([finished.strftime(report_status.RUN_STAMP_FORMAT) + ".json"], list(self.store.ring))

    def test_the_store_key_is_read_fail_closed(self):
        import gitops_workspace

        for answer, want in ((None, sa_role_watch.NO_FORGE_REPO), ("acme/infra", "acme/infra")):
            with self.subTest(answer=answer), patch.object(gitops_workspace, "report_publish_repository", return_value=answer):
                self.assertEqual(want, PUBLISH_REPO())

        def unusable():
            raise RuntimeError("managed_repos holds a value this image cannot use")

        with patch.object(gitops_workspace, "report_publish_repository", unusable), \
                patch.object(sa_role_watch, "publish_repo", PUBLISH_REPO):
            code, out, err = self.run_once()
        self.assertEqual((1, ""), (code, out))
        self.assertIn("could not be read", err)
        self.assertEqual([], self.store.writes)
        self.assertEqual([], self.sandbox.calls)

    def test_an_unread_management_project_is_a_failed_run_every_tick(self):
        # Chat says the unread project once; the store records every run that
        # checked nothing as failed, never as a clean or silent one.
        self.sandbox.policies = {}
        for task in ("task-1", "task-2"):
            with self.subTest(task=task):
                code, _, _ = self.run_once(task)
                self.assertEqual(0, code)
                envelope = json.loads(self.store.latest)
                self.assertEqual("failed", envelope["outcome"])
                self.assertEqual("check", envelope["failure"]["stage"])
                self.assertIn("management project", envelope["failure"]["detail"])
                self.assertFalse(envelope["silent_ok"])

    def test_an_unread_pool_project_makes_the_run_partial(self):
        self.sandbox.agents = [platform_agent(pool=[(SCOPED, POOL_GSA)])]
        self.sandbox.policies = {MANAGEMENT: read_only_policy()}
        for task in ("task-1", "task-2"):
            with self.subTest(task=task):
                self.run_once(task)
                envelope = json.loads(self.store.latest)
                self.assertEqual("ok", envelope["outcome"])
                self.assertTrue(envelope["partial"])
                self.assertEqual([SCOPED], [gap.split(":")[0] for gap in envelope["coverage_gaps"]])
                self.assertFalse(envelope["silent_ok"])
        self.sandbox.policies[SCOPED] = {"bindings": []}
        self.run_once("task-3")
        envelope = json.loads(self.store.latest)
        self.assertEqual((False, []), (envelope["partial"], envelope["coverage_gaps"]))

    def test_the_next_run_starts_from_the_last_runs_state(self):
        self.sandbox.policies = {MANAGEMENT: DRIFT_POLICY}
        code, out, _ = self.run_once("task-1")
        self.assertEqual(0, code)
        self.assertIn("roles/container.admin", out)
        code, out, _ = self.run_once("task-2")
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.sandbox.policies = {MANAGEMENT: read_only_policy()}
        code, out, _ = self.run_once("task-3")
        self.assertIn("no longer holds", out)

    def test_the_seed_is_the_first_runs_state_in_the_ledgers_format(self):
        seeded = sa_role_watch.empty_state()
        seeded["roles"] = {sa_role_watch.ledger_key(AGENT_GSA, MANAGEMENT): ["roles/container.admin"]}
        seeded["said_on"] = {sa_role_watch.ledger_key(AGENT_GSA, MANAGEMENT): "2026-10-20"}
        self.store.records["state-seed"] = (json.dumps({**seeded, "run_id": "seed"}) + "\n").encode()
        self.sandbox.policies = {MANAGEMENT: DRIFT_POLICY}
        code, out, _ = self.run_once("task-1")
        self.assertEqual((0, "[SILENT]\n"), (code, out), "a role the seed already held is said again")
        # Once a run has published, the seed is no longer read.
        self.store.records["state-seed"] = (json.dumps({**sa_role_watch.empty_state(), "run_id": "seed"}) + "\n").encode()
        code, out, _ = self.run_once("task-2")
        self.assertEqual((0, "[SILENT]\n"), (code, out))

    def test_a_retried_run_whose_record_differs_says_nothing(self):
        self.sandbox.policies = {MANAGEMENT: DRIFT_POLICY}
        self.store.records["state-task-1"] = b'{"run_id":"task-1","version":1}\n'
        code, out, _ = self.run_once("task-1")
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual(["record"], [w[0] for w in self.store.writes])
        self.assertIsNone(self.store.latest)

    def test_a_dry_run_writes_nothing_and_prints_what_it_found(self):
        os.environ[sa_role_watch.PARAM_DRY_RUN_ENV] = "true"
        self.sandbox.policies = {MANAGEMENT: DRIFT_POLICY}
        code, out, _ = self.run_once()
        self.assertEqual(0, code)
        self.assertIn("roles/container.admin", out)
        self.assertEqual([], self.store.writes)

    def test_a_malformed_parameter_starts_no_run(self):
        for name, value in (
            (sa_role_watch.PARAM_MANAGEMENT_PROJECT_ENV, ""),
            (sa_role_watch.PARAM_MANAGEMENT_PROJECT_ENV, "Mgmt Proj"),
            (sa_role_watch.PARAM_MANAGEMENT_PROJECT_ENV, "proj;rm"),
            (sa_role_watch.PARAM_DRY_RUN_ENV, "maybe"),
            (sa_role_watch.PARAM_NAMESPACE_ENV, "Not_A_Namespace"),
        ):
            with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                code, out, err = self.run_once()
                self.assertEqual((2, ""), (code, out))
                self.assertIn(name, err)
        self.assertEqual([], self.store.writes)
        self.assertEqual([], self.sandbox.calls)

    def test_a_store_that_cant_be_read_runs_no_check(self):
        def unavailable(*args, **kwargs):
            raise report_status.ReportStoreUnavailable("the report store is unavailable: HTTP 503", 503)

        with patch.object(self.store, "latest_writer", unavailable):
            code, out, err = self.run_once()
        self.assertEqual((1, ""), (code, out))
        self.assertIn("could not be read", err)
        self.assertEqual([], self.sandbox.calls)

    def test_a_failed_check_is_stored_as_a_failed_run(self):
        self.sandbox.agents = []
        code, out, _ = self.run_once()
        self.assertEqual(0, code)
        self.assertIn(sa_role_watch.CHECK_FAILED_PREFIX, out)
        envelope = json.loads(self.store.latest)
        self.assertEqual("failed", envelope["outcome"])
        self.assertEqual("check", envelope["failure"]["stage"])

    def test_only_the_management_project_is_checked(self):
        self.sandbox.policies = {MANAGEMENT: read_only_policy(), "fleet-proj": DRIFT_POLICY}
        self.run_once()
        self.assertEqual([MANAGEMENT], [c[3] for c in self.sandbox.calls if c[:3] == ["gcloud", "projects", "get-iam-policy"]])
        self.assertIn("no fleet scope", sa_role_watch.__doc__)

    def test_main_with_no_arguments_runs_script_mode(self):
        with patch.object(sa_role_watch, "run_script", return_value=0) as run, patch.object(sys, "argv", ["sa_role_watch.py"]):
            self.assertEqual(0, sa_role_watch.main())
        run.assert_called_once()
        os.environ.pop(sa_role_watch.SCRIPT_MODE_ENV)
        with patch.object(sa_role_watch, "run_script") as run, patch.object(sys, "argv", ["sa_role_watch.py", "--dry-run", "--state", str(Path(self.tmp.name) / "s.json")]), \
                patch.object(sa_role_watch, "tick", return_value=[]):
            self.assertEqual(0, sa_role_watch.main())
        run.assert_not_called()


def mock_scope_never_read():
    raise AssertionError("script mode read the fleet scope")


class BrokerReadsAnswerFromTheRoutes(unittest.TestCase):
    """BrokerReads turns each of the watch's argvs into one of the three routes."""

    def setUp(self):
        import credential_proxy_client as client

        self.client = client
        self.asked: list[str] = []
        self.answers = {
            client.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE: {"items": [platform_agent()]},
            client.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE: {"namespaces": {
                NAMESPACE: {"items": [{"metadata": {"name": KSA, "annotations": {sa_role_watch.WORKLOAD_IDENTITY_ANNOTATION: AGENT_GSA}}}]},
                NAMESPACE + "-profiles": {"items": []},
            }},
            f"{client.SA_ROLE_WATCH_IAM_POLICY_ROUTE}?project={MANAGEMENT}": read_only_policy(),
        }
        self.reads = sa_role_watch.BrokerReads("http://broker.invalid:8080/")

        def get(path, timeout):
            self.asked.append(path)
            self.timeouts.append(timeout)
            return self.answers[path]

        self.timeouts: list[float] = []

        patcher = patch.object(self.reads, "_get", side_effect=get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_read_is_one_route(self):
        agent = sa_role_watch.read_platform_agent(NAMESPACE, self.reads)
        identities, account, *_ = sa_role_watch.read_identities(NAMESPACE, agent, self.reads)
        self.assertEqual({AGENT_GSA: ["agent pod", "credential broker"]}, identities)
        sa_role_watch.read_other_identities(NAMESPACE, agent, account, MANAGEMENT, self.reads)
        self.assertEqual({}, sa_role_watch.read_project(MANAGEMENT, {AGENT_GSA}, read=self.reads))
        self.assertEqual([
            self.client.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE,
            self.client.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE,
            f"{self.client.SA_ROLE_WATCH_IAM_POLICY_ROUTE}?project={MANAGEMENT}",
        ], self.asked, "the ServiceAccount list is read once and serves the single read too")
        # Each read is bounded by the watch's own budget for it, not left to the broker.
        self.assertEqual([
            sa_role_watch.KUBECTL_TIMEOUT_SECONDS, sa_role_watch.KUBECTL_TIMEOUT_SECONDS, sa_role_watch.POLICY_TIMEOUT_SECONDS,
        ], self.timeouts)

    def test_a_namespace_or_account_the_broker_doesnt_list_is_a_failed_read(self):
        with self.assertRaisesRegex(RuntimeError, "no ServiceAccounts in namespace other"):
            self.reads(["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE, "-n", "other", "-o", "json"], timeout=1)
        with self.assertRaisesRegex(RuntimeError, "no ServiceAccount"):
            self.reads(["kubectl", "get", sa_role_watch.SERVICE_ACCOUNT_RESOURCE, "missing", "-n", NAMESPACE, "-o", "json"], timeout=1)
        with self.assertRaisesRegex(RuntimeError, "no broker route"):
            self.reads(list(sa_role_watch.CONFIG_PROJECT_ARGV), timeout=1)

    def test_a_refusal_is_a_short_line(self):
        reads = sa_role_watch.BrokerReads("http://broker.invalid:8080")
        error = urllib.error.HTTPError(
            "http://broker.invalid:8080/x", 403, "Forbidden", {},
            io.BytesIO(json.dumps({"rule": "sa-role-watch.project", "message": "the project is not one the watch checks"}).encode()),
        )
        with patch.object(self.client, "open_broker_request", side_effect=error), \
                patch.object(self.client, "authorization_headers", return_value={}), \
                patch.object(self.client, "task_credential_headers", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403 for /v1/helpers/sa-role-watch/iam-policy: the project is not one"):
                reads(["gcloud", "projects", "get-iam-policy", "other", "--format=json"], timeout=1)


class StallingBroker:
    """A broker on 127.0.0.1 that answers the paths in ``answers`` with their
    JSON and, for any other path, accepts the request and never answers. Each
    held connection is closed at close() or after HOLD_SECONDS, so a read with
    no bound ends in a closed connection, which the tests tell apart from a
    timeout by its message, instead of hanging the suite."""

    HOLD_SECONDS = 10

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.released = threading.Event()
        self.paths: list[str] = []
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode("latin-1")
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                path = line.split(" ")[1] if line.count(" ") >= 2 else ""
                broker.paths.append(path)
                if path not in broker.answers:
                    broker.released.wait(broker.HOLD_SECONDS)
                    return
                body = json.dumps(broker.answers[path]).encode()
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.released.set()
        self.server.shutdown()
        self.server.server_close()


#: Short enough that a stall fails fast, long enough for a loopback answer.
STALL_TIMEOUT = 0.3


def broker_answers(client):
    """The three routes' answers for a clean run, keyed by the path the broker sees."""
    return {
        client.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE: {"items": [platform_agent()]},
        client.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE: {"namespaces": {
            NAMESPACE: {"items": [{"metadata": {"name": KSA, "annotations": {sa_role_watch.WORKLOAD_IDENTITY_ANNOTATION: AGENT_GSA}}}]},
            NAMESPACE + "-profiles": {"items": []},
        }},
        f"{client.SA_ROLE_WATCH_IAM_POLICY_ROUTE}?project={MANAGEMENT}": read_only_policy(),
    }


class ABrokerThatStopsAnsweringFailsTheRead(unittest.TestCase):
    """BrokerReads against a broker that accepts and never answers (#11079):
    each read gives up after its own timeout with a line naming the route,
    never a value, so the check reports it rather than the run hanging."""

    def setUp(self):
        import credential_proxy_client as client

        self.client = client
        for name in ("authorization_headers", "task_credential_headers"):
            patcher = patch.object(client, name, return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

    def broker(self, answers=None):
        broker = StallingBroker(answers)
        self.addCleanup(broker.close)
        return broker

    def test_each_route_times_out_naming_the_route_and_nothing_else(self):
        reads = sa_role_watch.BrokerReads(self.broker().url)
        for argv, route in (
            (["kubectl", "get", sa_role_watch.PLATFORM_AGENT_RESOURCE, "-n", NAMESPACE, "-o", "json"], self.client.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE),
            (["kubectl", "get", sa_role_watch.SERVICE_ACCOUNTS_RESOURCE, "-n", NAMESPACE, "-o", "json"], self.client.SA_ROLE_WATCH_SERVICE_ACCOUNTS_ROUTE),
            (["gcloud", "projects", "get-iam-policy", MANAGEMENT, "--format=json"], self.client.SA_ROLE_WATCH_IAM_POLICY_ROUTE),
        ):
            with self.subTest(route=route):
                with self.assertRaises(RuntimeError) as raised:
                    reads(argv, timeout=STALL_TIMEOUT)
                self.assertEqual(f"the broker did not answer {route} within {STALL_TIMEOUT:g}s", str(raised.exception))
                self.assertNotIn(MANAGEMENT, str(raised.exception))

    def test_a_stalled_broker_is_a_failed_check_not_a_quiet_one(self):
        state = sa_role_watch.empty_state()
        with patch.multiple(sa_role_watch, KUBECTL_TIMEOUT_SECONDS=STALL_TIMEOUT, POLICY_TIMEOUT_SECONDS=STALL_TIMEOUT):
            lines = sa_role_watch.evaluate(state, read=sa_role_watch.BrokerReads(self.broker().url), management=MANAGEMENT, ns=NAMESPACE, fleet_scope=False)
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[0].startswith(sa_role_watch.CHECK_FAILED_PREFIX), lines)
        self.assertIn("did not answer", lines[0])
        self.assertIn("did not answer", state["check_error"])

    def test_a_broker_that_answers_reads_as_before(self):
        state = sa_role_watch.empty_state()
        broker = self.broker(broker_answers(self.client))
        with patch.multiple(sa_role_watch, KUBECTL_TIMEOUT_SECONDS=5, POLICY_TIMEOUT_SECONDS=5):
            lines = sa_role_watch.evaluate(state, read=sa_role_watch.BrokerReads(broker.url), management=MANAGEMENT, ns=NAMESPACE, fleet_scope=False)
        self.assertEqual([], lines)
        self.assertIsNone(state.get("check_error"))


#: The real class: ScriptMode stubs sa_role_watch.BrokerReads with the sandbox.
REAL_BROKER_READS = sa_role_watch.BrokerReads


class AStalledBrokerInScriptMode(ScriptMode):
    """run_script end to end with the real BrokerReads aimed at a stalling
    broker: the run says the check failed and the store records it failed."""

    def setUp(self):
        super().setUp()
        import credential_proxy_client as client

        self.client = client
        for target, name, value in (
            (client, "authorization_headers", lambda: {}),
            (client, "task_credential_headers", lambda path: {}),
            # The reads a test answers get a bound only a hang reaches; the
            # policy read, which a test may stall, gets the short one. A
            # stalled first read is bounded by the kubectl budget, so that
            # test shortens it itself.
            (sa_role_watch, "KUBECTL_TIMEOUT_SECONDS", 30),
            (sa_role_watch, "POLICY_TIMEOUT_SECONDS", STALL_TIMEOUT),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_against(self, answers):
        broker = StallingBroker(answers)
        self.addCleanup(broker.close)
        with patch.object(sa_role_watch, "BrokerReads", lambda url: REAL_BROKER_READS(broker.url)):
            return self.run_once()

    def test_a_stalled_first_read_is_said_and_recorded_as_failed(self):
        with patch.object(sa_role_watch, "KUBECTL_TIMEOUT_SECONDS", STALL_TIMEOUT):
            code, out, _ = self.run_against({})
        self.assertEqual(0, code)
        self.assertIn(sa_role_watch.CHECK_FAILED_PREFIX, out)
        self.assertIn("did not answer", out)
        self.assertNotIn(sa_role_watch.SILENT_MARKER, out)
        envelope = json.loads(self.store.latest)
        self.assertEqual("failed", envelope["outcome"])
        self.assertFalse(envelope["silent_ok"])

    def test_a_stalled_policy_read_leaves_the_management_project_unread(self):
        answers = broker_answers(self.client)
        del answers[f"{self.client.SA_ROLE_WATCH_IAM_POLICY_ROUTE}?project={MANAGEMENT}"]
        code, _, _ = self.run_against(answers)
        self.assertEqual(0, code)
        envelope = json.loads(self.store.latest)
        self.assertEqual("failed", envelope["outcome"])
        self.assertIn("management project", envelope["failure"]["detail"])
        record = json.loads(self.store.records["state-" + self.task])
        self.assertIn("did not answer", record["project_errors"][MANAGEMENT])


if __name__ == "__main__":
    unittest.main()
