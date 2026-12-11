#!/usr/bin/env python3
"""Tests for sa_role_watch.py: the management cluster and the project policies
are faked at the sandbox hop, the scope at fleet_scope_targets, and the ledger
is a real file."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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


if __name__ == "__main__":
    unittest.main()
