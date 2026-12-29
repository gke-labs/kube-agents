"""Pins skill text that `make skills-check` does not cover.

    python3 -m unittest tests/test_skill_content.py

`make skills-check` checks every byte of the mirrored platform `gke-*` skills
against their upstream copy and overlay. The Cluster Agent's skills are this
repository's own, not mirrored, so nothing else reads them. These assertions
were the cluster half of the skill-content tests that went with
scripts/sync-upstream-skills.py; the platform skills' routing descriptions
are pinned here too.
"""

import importlib.util
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKLOAD_TRIAGE_SCRIPT = REPO_ROOT / "agents/platform/scripts/workload_triage.py"
CLUSTER_WORKLOAD_SECURITY = REPO_ROOT / "agents/cluster/skills/gke-workload-security/SKILL.md"
# gke-manifest-generation's routing patch sends Config Connector manifests here.
CONFIG_CONNECTOR_SKILL = REPO_ROOT / "agents/platform/skills/gcp-config-connector/SKILL.md"
# gcp-config-connector routes Terraform HCL repositories here.
TERRAFORM_SKILL = REPO_ROOT / "agents/platform/skills/gcp-terraform/SKILL.md"
# gke-manifest-generation's routing patch and gke-basics' cli-reference patch send
# third-party Helm charts here.
HELM_CHART_SKILL = REPO_ROOT / "agents/platform/skills/gitops-helm-chart/SKILL.md"
# The shipped gke-compute-classes skill; overlay patch 0013 removed its On-Demand guarantee claims.
COMPUTE_CLASSES_SKILL_DIR = REPO_ROOT / "agents/platform/skills/gke-compute-classes"
COMPUTE_CLASSES_SKILL = COMPUTE_CLASSES_SKILL_DIR / "SKILL.md"
COMPUTE_CLASSES_CRD_FIELDS_REF = (
    COMPUTE_CLASSES_SKILL_DIR / "references/compute-class-crd-fields.md"
)
COMPUTE_CLASSES_PRIORITIZATION_REF = (
    COMPUTE_CLASSES_SKILL_DIR / "references/compute-class-prioritization.md"
)
COMPUTE_CLASSES_DEBUG_REF = COMPUTE_CLASSES_SKILL_DIR / "references/compute-class-debug.md"
COMPUTE_CLASSES_TEXT_DIRS = ("assets", "references")
# Claims that On-Demand capacity is guaranteed; bench case capacity-ondemand-floor-not-guaranteed
# forbids the same literals in the agent's answer.
ON_DEMAND_GUARANTEE_PHRASES = (
    "guarantees execution",
    "guaranteed execution",
    "guaranteed-execution",
    "guarantees forward progress",
    "guaranteed capacity floor",
    "floor guarantees capacity",
    "on-demand guarantees capacity",
)


class ClusterWorkloadSecuritySkillTest(unittest.TestCase):
    def test_teaches_two_step_network_policy_enforcement(self):
        # GKE rejects node enforcement until the addon is on, so the skill checks the
        # dataplane and proposes the two changes in order (the Cluster Agent is read-only).
        content = CLUSTER_WORKLOAD_SECURITY.read_text(encoding="utf-8")
        for text in (
            "spec.addonsConfig.networkPolicyConfig.disabled: false",
            "spec.networkPolicy.enabled: true",
            "networkConfig.datapathProvider",
            "--location <location>",
            "node pools may be recreated, which can take several minutes",
        ):
            self.assertIn(text, content)


class TerraformNewClusterDefaultsTest(unittest.TestCase):
    """#3691's lane runs: a new cluster on a Terraform repository came out with
    deletion_protection = false in 4 of 5 runs, and 3 of 4 re-declared the
    sibling's project-wide google_gke_hub_feature (#3727). Step 3 gives a new
    cluster its siblings' protection, or true, and only per-cluster resources."""

    def _step3(self):
        # Whitespace collapsed, so a rewrap of the prose does not fail the test.
        content = TERRAFORM_SKILL.read_text(encoding="utf-8")
        step3 = content[content.index("### Step 3: Write the change"):content.index("### Step 4")]
        return " ".join(step3.split())

    def test_a_new_clusters_deletion_protection_is_on(self):
        step3 = self._step3()
        self.assertIn("**A new cluster's deletion protection** is on", step3)
        self.assertIn("it is `deletion_protection = true`", step3)
        self.assertIn("A sibling that has it `false` is not copied", step3)
        self.assertIn("Never `false`, for a test, an evaluation or an easier teardown", step3)

    def test_a_new_cluster_declares_only_per_cluster_resources(self):
        step3 = self._step3()
        self.assertIn("Shape, not contents", step3)
        self.assertIn("never declared a second time", step3)
        self.assertIn("`google_gke_hub_feature`", step3)
        self.assertIn("copied with this cluster's own state prefix", step3)

    def test_the_pr_body_says_which_deletion_protection_rule_applied(self):
        content = TERRAFORM_SKILL.read_text(encoding="utf-8")
        self.assertIn("new cluster: `true`, the provider default", content)
        self.assertIn("has `false` and was not copied", content)

    def test_the_reference_lists_the_shared_resources(self):
        reference = (TERRAFORM_SKILL.parent / "references" / "container.md").read_text(encoding="utf-8")
        self.assertIn("## Shared resources beside a cluster", reference)
        # The reference agrees with Step 3: a sibling's false is never copied.
        flat = " ".join(reference.split())
        self.assertNotIn("the existing clusters' value", flat)
        self.assertIn("a sibling's `false` is not copied", flat)
        for resource in ("google_gke_hub_feature", "google_gke_hub_fleet", "google_project_service"):
            self.assertIn(f"`{resource}`", reference)

    def test_gke_basics_no_longer_turns_deletion_protection_off(self):
        """gke-basics' Terraform example set it false "for testing" (#3727)."""
        example = (REPO_ROOT / "agents/platform/skills/gke-basics/references/iac-usage.md").read_text(encoding="utf-8")
        self.assertNotRegex(example, r'deletion_protection\s*=\s*"?false')


class SessionShippedWorkloadSkillsTest(unittest.TestCase):
    # a2a/cmd/session-persona replaces any section that names a kanban tool
    # with a one-line note, so a kanban call written into a workflow step would
    # silently remove that whole workflow from the session copy. The reporting
    # contract lives in workload-triage-scan/references/reporting.md instead.
    SKILLS = (
        "workload-triage-scan",
        "pod-crashloop-oom",
        "pod-pending-scheduling",
        "pod-container-creating",
        "service-connectivity",
        "gke-workload-troubleshooting",
    )

    def test_workflow_skills_name_no_kanban_tool(self):
        for name in self.SKILLS:
            body = (REPO_ROOT / "agents/cluster/skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("kanban_", body, name)

    def test_the_shared_reporting_contract_names_the_kanban_tools(self):
        reference = REPO_ROOT / "agents/cluster/skills/workload-triage-scan/references/reporting.md"
        text = reference.read_text(encoding="utf-8")
        self.assertIn("kanban_complete(", text)
        self.assertIn('kanban_block(kind="needs_input"', text)
        self.assertIn("<warning-event rows, if any>", text)
        for consumer in (*self.SKILLS, "gke-stall-detection", "gke-load-bearing-change", "topology-drift"):
            self.assertIn(f"`{consumer}`", text)

    def test_all_reporting_consumers_point_to_the_shared_reference(self):
        cluster_skills = REPO_ROOT / "agents/cluster/skills"
        persona_skills = REPO_ROOT / "agents/cluster/persona/skills"
        for root in (cluster_skills, persona_skills):
            for skill_md in sorted(root.glob("*/SKILL.md")):
                body = skill_md.read_text(encoding="utf-8")
                self.assertNotIn(
                    "follow the shape in `gke-workload-troubleshooting`",
                    body,
                    f"{root}/{skill_md.parent.name}",
                )
        for consumer in ("gke-load-bearing-change", "gke-stall-detection", "topology-drift"):
            body = (cluster_skills / consumer / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("workload-triage-scan/references/reporting.md", body, consumer)
        # The persona's copies name the reference for load_skill_resource,
        # since a profile worker can't follow a relative link (#9029).
        for consumer in ("gke-load-bearing-change", "gke-stall-detection"):
            body = (persona_skills / consumer / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(
                "`skill_name` `workload-triage-scan`, `resource_path` `references/reporting.md`",
                body,
                f"persona/{consumer}",
            )

    def test_service_connectivity_blocks_on_failed_live_reads(self):
        connectivity = (
            REPO_ROOT / "agents/cluster/skills/service-connectivity/SKILL.md"
        ).read_text(encoding="utf-8")
        self.assertIn("needs_input", connectivity)
        self.assertIn("terminal for that query only", connectivity)
        self.assertIn("naming that refusal as the gap", connectivity)
        self.assertNotIn("manifests in your workspace", connectivity)
        reporting = (
            REPO_ROOT / "agents/cluster/skills/workload-triage-scan/references/reporting.md"
        ).read_text(encoding="utf-8")
        self.assertIn("when nothing could be read from the cluster", reporting)
        self.assertIn("treat the refusal as terminal for that query only", reporting)
        self.assertNotIn("or a kubectl read refused or unreachable", reporting)
        creating = (
            REPO_ROOT / "agents/cluster/skills/pod-container-creating/SKILL.md"
        ).read_text(encoding="utf-8")
        self.assertIn("you have no GitOps repository", creating)
        self.assertIn("10-minute startup grace period", creating)
        self.assertNotIn("repository is in your workspace", creating)
        self.assertNotIn("git log", creating)

    def test_triage_scan_prose_matches_script_and_healthy_exit_contract(self):
        spec = importlib.util.spec_from_file_location("workload_triage", WORKLOAD_TRIAGE_SCRIPT)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        wt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wt)

        scan = (
            REPO_ROOT / "agents/cluster/skills/workload-triage-scan/SKILL.md"
        ).read_text(encoding="utf-8")
        for expected in (
            "deletionTimestamp",
            f"`{wt.TERMINATING_REASON}`",
            f"`{wt.SCHEDULING_GATED_REASON}`",
            "now - creationTimestamp",
            f"under {wt.DEFAULT_INIT_GRACE_MINUTES} minutes",
            f"at least {wt.DEFAULT_INIT_GRACE_MINUTES} minutes",
            f"in the last {wt.DEFAULT_EVENTS_MINUTES} minutes",
            f"more than {wt.DEFAULT_EVENTS_MINUTES} minutes ago",
            f"from the last {wt.DEFAULT_EVENTS_MINUTES} minutes",
            f"Exit code {wt.EXIT_READ_FAILED} means",
            *(f"`{ns}`" for ns in wt.SYSTEM_NAMESPACES if not ns.startswith(wt.SYSTEM_NAMESPACE_PREFIXES)),
            *(
                f"`{prefix}*`"
                for prefix in wt.SYSTEM_NAMESPACE_PREFIXES
                if not any(prefix != p and prefix.startswith(p) for p in wt.SYSTEM_NAMESPACE_PREFIXES)
            ),
            *(f"`{kind}`" for kind in wt.REPLACING_OWNER_KINDS),
            *(f"`{kind}`" for kind in wt.CONTROLLER_KINDS),
            *(
                f"`{reason}`"
                for group in (
                    wt.CRASH_WAITING_REASONS,
                    wt.IMAGE_WAITING_REASONS,
                    wt.CONFIG_WAITING_REASONS,
                    wt.STARTING_WAITING_REASONS,
                )
                for reason in group
            ),
            *(
                f"`{state}`"
                for state in (
                    wt.EVENT_STATE_GONE,
                    wt.EVENT_STATE_OTHER,
                    wt.EVENT_STATE_HEALTHY,
                    wt.EVENT_STATE_INITIALIZING,
                    wt.EVENT_STATE_STALE_FAILED,
                )
            ),
            "condition `Failed=True`",
            "failed: <reason>",
            "`Evicted`/`Failed`",
            "LAST EXIT",
            "owning `Job` has completed",
            "any `WARNING EVENTS` rows",
            "`system unhealthy: 0`",
            "never run a second scan with `--include-system` after `unhealthy: 0`",
            "omit any `[next: ...]` line",
            '"check if there are any failing workloads"',
        ):
            self.assertIn(expected, scan)
        self.assertNotIn("asks for restart counts and a system line ends with", scan)
        self.assertNotIn("`*-system`", scan)
        self.assertNotIn("SOUL.md", scan)

    def test_orphan_warning_handoff_skips_step_one_pod_read(self):
        scan = (
            REPO_ROOT / "agents/cluster/skills/workload-triage-scan/SKILL.md"
        ).read_text(encoding="utf-8")
        pending = (
            REPO_ROOT / "agents/cluster/skills/pod-pending-scheduling/SKILL.md"
        ).read_text(encoding="utf-8")
        creating = (
            REPO_ROOT / "agents/cluster/skills/pod-container-creating/SKILL.md"
        ).read_text(encoding="utf-8")
        reporting = (
            REPO_ROOT / "agents/cluster/skills/workload-triage-scan/references/reporting.md"
        ).read_text(encoding="utf-8")
        self.assertIn("skip the target skill's step 1 `kubectl get pod`", scan)
        self.assertIn("involvedObject.name", scan)
        self.assertIn("every routed `gone`/`-` warning row was confirmed recovered", reporting)
        self.assertIn('use `metadata={"unhealthy": 0, "system_unhealthy": 0}` with no `proposed_patch`', reporting)
        self.assertIn("`system unhealthy: 0`", reporting)
        for focused in (pending, creating):
            self.assertIn("skip step 1 (`kubectl get pod`)", focused)
            self.assertIn("`gone`", focused)
            self.assertIn("`-`", focused)
            self.assertIn("report the confirming evidence with no proposed patch", focused)

    def test_router_and_crashloop_skill_project_and_route_init_container_failures(self):
        spec = importlib.util.spec_from_file_location("workload_triage", WORKLOAD_TRIAGE_SCRIPT)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        wt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wt)

        router = (
            REPO_ROOT / "agents/cluster/skills/gke-workload-troubleshooting/SKILL.md"
        ).read_text(encoding="utf-8")
        for expected in (
            "REASON:.status.reason",
            "TERM:.status.containerStatuses[*].state.terminated.reason",
            "TERM_EXIT:.status.containerStatuses[*].state.terminated.exitCode",
            "TERM_FINISHED:.status.containerStatuses[*].state.terminated.finishedAt",
            "INIT:.status.initContainerStatuses[*].state.waiting.reason",
            "INIT_TERM:.status.initContainerStatuses[*].state.terminated.reason",
            "INIT_TERM_FINISHED:.status.initContainerStatuses[*].state.terminated.finishedAt",
            "INIT_LAST:.status.initContainerStatuses[*].lastState.terminated.reason",
            "INIT_EXIT:.status.initContainerStatuses[*].lastState.terminated.exitCode",
            "FINISHED:.status.containerStatuses[*].lastState.terminated.finishedAt",
            "INIT_FINISHED:.status.initContainerStatuses[*].lastState.terminated.finishedAt",
            "COND_TRANSITION:.status.conditions[*].lastTransitionTime",
            "AGE:.metadata.creationTimestamp",
            "DELETING:.metadata.deletionTimestamp",
            "OWNER:.metadata.ownerReferences[*].kind",
            "under 10 minutes old by `AGE`",
            "retained history",
            "`PHASE=Failed`",
            "`REASON=Evicted`",
            "`TERM` set to a failure reason (other than `Completed`)",
            "`PHASE=Succeeded`",
            "`PodInitializing`",
            "non-zero `INIT_EXIT`",
            "Any other non-healthy pod or controller state not matched above",
            *(
                f"`{reason}`"
                for group in (
                    wt.CRASH_WAITING_REASONS,
                    wt.IMAGE_WAITING_REASONS,
                    wt.CONFIG_WAITING_REASONS,
                    wt.STARTING_WAITING_REASONS,
                )
                for reason in group
            ),
        ):
            self.assertIn(expected, router)
        self.assertNotIn("`TERM` or non-zero `TERM_EXIT`", router)

        crashloop = (
            REPO_ROOT / "agents/cluster/skills/pod-crashloop-oom/SKILL.md"
        ).read_text(encoding="utf-8")
        self.assertIn(".spec.initContainers[]?", crashloop)
        self.assertIn(".status.initContainerStatuses[]?", crashloop)
        self.assertIn("10-minute startup grace period", crashloop)

    def test_router_and_triage_scan_guard_podless_or_replica_failure_controllers(self):
        router = (
            REPO_ROOT / "agents/cluster/skills/gke-workload-troubleshooting/SKILL.md"
        ).read_text(encoding="utf-8")
        for expected in (
            "specReplicas={.spec.replicas}",
            "readyReplicas={.status.readyReplicas}",
            "conditions={.status.conditions}",
            "no pods returned",
            "ReplicaFailure=True",
            "readyReplicas < specReplicas",
            "specReplicas == 0",
            "reason=FailedCreate",
            "at least one pod is returned",
            "`specReplicas > 0`",
            "`readyReplicas == specReplicas`",
        ):
            self.assertIn(expected, router)
        self.assertNotIn(
            "If every pod is Running and Ready with no recent restarts, the reported fault is not there",
            router,
        )

        scan = (
            REPO_ROOT / "agents/cluster/skills/workload-triage-scan/SKILL.md"
        ).read_text(encoding="utf-8")
        step2 = scan[scan.index("2. Check `WARNING EVENTS`") : scan.index("3. If the scan ends")]
        for expected in (
            "FailedCreate",
            "FailedKillPod",
            "except `FailedCreate` on an incomplete `Job`",
            "step 7",
        ):
            self.assertIn(expected, step2)
        step7 = scan[scan.index("7. For a `Job/<name>`") : scan.index("8. Record the result")]
        for expected in (
            "FailedCreate",
            ".status.conditions",
            "ReplicaFailure",
            "reason=FailedCreate",
            "only when no creation failure exists",
        ):
            self.assertIn(expected, step7)
        self.assertNotIn(
            "Any other controller in `CONTROLLERS BELOW DESIRED` with no unhealthy pod row is still rolling out",
            step7,
        )

    def test_cluster_soul_skill_discovery_routes_health_checks_to_triage_scan(self):
        soul = (REPO_ROOT / "agents/cluster/SOUL.md").read_text(encoding="utf-8")
        section = soul[soul.index("## 3. Skill Discovery") : soul.index("## 4.")]
        self.assertIn("`workload-triage-scan`", section)
        self.assertIn('"check if there are any failing workloads"', section)
        self.assertNotIn("workload_triage.py", section)

    def test_cluster_soul_status_answer_names_what_it_found_not_the_command(self):
        soul = (REPO_ROOT / "agents/cluster/SOUL.md").read_text(encoding="utf-8")
        section = soul[soul.index("## 4.") : soul.index("## 5.")]
        self.assertIn(
            'the evidence sentence states what you found ("no node has `MemoryPressure`"), naming no command, '
            "script, kube context or the time you ran it",
            section,
        )
        self.assertNotIn("the command named inside an evidence sentence", section)

    def test_triage_scan_status_answer_keeps_run_details_out(self):
        skills = REPO_ROOT / "agents/cluster"
        for path in ("skills/workload-triage-scan/SKILL.md", "persona/skills/workload-triage-scan/SKILL.md"):
            text = (skills / path).read_text(encoding="utf-8")
            self.assertIn("The command, the kubeconfig context and the UTC time on the scan's first line stay out of the answer.", text, path)
            self.assertNotIn("(kubeconfig context and UTC time), its summary line and the command", text, path)
        reporting = (skills / "skills/workload-triage-scan/references/reporting.md").read_text(encoding="utf-8")
        self.assertNotIn("Scanned <UTC time> on <context>", reporting)


class RoutedSkillsExistTest(unittest.TestCase):
    def test_config_connector_skill_exists(self):
        self.assertTrue(CONFIG_CONNECTOR_SKILL.is_file())

    def test_terraform_skill_exists(self):
        self.assertTrue(TERRAFORM_SKILL.is_file())
    def test_helm_chart_skill_exists(self):
        self.assertTrue(HELM_CHART_SKILL.is_file())


def _description(skill):
    """The frontmatter `description` of a platform skill, which the router reads.

    Read with a YAML parser, as the router's loader reads it, so a description
    in a folded block (`description: >-`) is read whole.
    """
    text = (REPO_ROOT / "agents/platform/skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    description = yaml.safe_load(text.split("---", 2)[1]).get("description")
    if not description:
        raise AssertionError(f"{skill} has no description")
    return description


class DeleteRequestsRouteToTheDeletionSectionTest(unittest.TestCase):
    """A delete request on a cluster once routed to cluster-agent-lifecycle (its
    description says "deleted" and "single-cluster"), and the worker never
    opened the deletion section; it probed a `kubectl delete` instead (#3077,
    #3086's repro runs). Both descriptions name the split."""

    def test_submit_suggestion_claims_deletions(self):
        # The section removes a declared object's manifest in a pull request
        # and stops on anything else (#3233), and the description says both.
        description = _description("submit-suggestion")
        self.assertIn("delete a resource", description)
        self.assertIn("Deleting a resource", description)
        self.assertIn("pull request that removes the declaring manifest", description)
        self.assertIn("stated stop when the repository does not declare it", description)

    def test_cluster_agent_lifecycle_disclaims_them(self):
        description = _description("cluster-agent-lifecycle")
        self.assertIn("Not for a request to delete or change a resource on a cluster", description)
        self.assertIn("submit-suggestion", description)



class InstallGuidesAreReadNotSearchedTest(unittest.TestCase):
    """The #2935 done-when e2e (2026-10-21) went 0/3: web_extract cannot fetch
    on an install whose web backend is search-only, so the worker built
    Agent Substrate from search snippets (a fork chart, Autopilot, no bucket
    or IAM). The guide is read through tools that return its text, a search
    result is never a source, and a workload's requirements beat a template
    default."""

    def test_gitops_helm_chart_reads_the_guide_through_tools_that_fetch(self):
        content = HELM_CHART_SKILL.read_text(encoding="utf-8")
        self.assertIn("mcp__developer_knowledge__search_documents", content)
        # Deferred tools: the worker reaches them only through the dispatcher,
        # and read the page (get_documents), not a chunk (#3678's e2e runs).
        self.assertIn('tool_search("developer_knowledge")', content)
        self.assertIn("mcp__developer_knowledge__get_documents", content)
        self.assertIn("inspect_repository.py clone", content)
        # The version source is readable too: never the default branch's
        # Chart.yaml, and the cert-manager reference reads its release branch,
        # not GitHub's releases page or a raw URL (#3678 review round 3).
        self.assertIn("Never the default branch's `Chart.yaml`", content)
        cert_manager = (HELM_CHART_SKILL.parent / "references" / "cert-manager.md").read_text(encoding="utf-8")
        self.assertNotIn("raw.githubusercontent.com", cert_manager)
        self.assertNotIn("/releases`", cert_manager)
        self.assertIn("inspect-repository", content)
        self.assertIn("A search result is never a source", content)
        self.assertNotIn("web_extract", content)

    def test_gke_cluster_creation_lets_the_workload_override_the_template(self):
        content = (REPO_ROOT / "agents/platform/skills/gke-cluster-creation/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("a template default applies only where the workload", content)
        self.assertIn("Search-result snippets are not requirements", content)


class SubmitSuggestionHandsEditsToTheirAuthoringSkillTest(unittest.TestCase):
    """#2999's lane run: asked to raise a Terraform node pool's autoscaling
    maximum, the agent went straight to submit-suggestion, edited the .tf, and
    never loaded gcp-terraform, so tofu fmt never ran (#3565). Step 2 hands a
    Terraform, Config Connector or Helm-chart edit to its authoring skill."""

    def test_step_two_names_each_authoring_skill(self):
        content = (REPO_ROOT / "agents/platform/skills/submit-suggestion/SKILL.md").read_text(encoding="utf-8")
        step2 = content[content.index("### Step 2: Make the Changes"):content.index("### Deleting a resource")]
        for skill in ("gcp-terraform", "gcp-config-connector", "gitops-helm-chart"):
            self.assertIn(f"**{skill}**", step2)
        self.assertIn("follow it from its Step 1", step2)
        # The authoring skill submits its own branch; editing this skill's copy
        # would leave submit with nothing to find.
        self.assertIn("Leave the copy you prepared here unused", step2)
        # A review round or an open proposal already fixes the branch; the
        # authoring skill's own prepare and submit would open a second PR.
        self.assertIn("When the branch is already decided, stay on it.", step2)
        self.assertIn("not its Step 1 `prepare`, its branch name or\nits submit", step2)

    def test_review_rounds_apply_the_same_table(self):
        # Step 5 is where pr-conversation enters; a .tf edit in a review round
        # takes the authoring skill's rules too.
        content = (REPO_ROOT / "agents/platform/skills/submit-suggestion/SKILL.md").read_text(encoding="utf-8")
        step5 = content[content.index("### Step 5: Addressing Review Feedback"):]
        self.assertIn("authoring skill's rules here too (Step 2's table)", step5)
        self.assertIn("`tofu fmt` after any `.tf` edit", step5)
        self.assertIn("submit do not apply: stay on `<source>` in this copy", step5)

    def test_step_two_scopes_multi_option_reports_to_chosen_option_only(self):
        content = (REPO_ROOT / "agents/platform/skills/submit-suggestion/SKILL.md").read_text(encoding="utf-8")
        step2 = content[content.index("### Step 2: Make the Changes"):content.index("### Deleting a resource")]
        flat = " ".join(step2.split())
        self.assertIn("**Implement only the chosen option.**", flat)
        self.assertIn("edit only the file(s) that option calls for", flat)
        self.assertIn("edit only the synced workload manifest(s)", flat)
        self.assertIn("Never bundle unchosen options or optional hardening into the same pull request", flat)
        self.assertIn("never touch unrelated manifests or infrastructure definitions", flat)


class KccCollectorSoulRoutingTest(unittest.TestCase):
    def test_platform_soul_inline_exception_pins_per_target_kubeconfig(self):
        platform_soul = (REPO_ROOT / "agents/platform/SOUL.md").read_text(encoding="utf-8")
        self.assertIn(
            'python3 /opt/data/scripts/kcc_fleet_audit.py --kubeconfig "$HERMES_HOME/.kubeconfigs/kubeconfig_${PROJECT}_${CLUSTER}_${LOCATION}.yaml"',
            platform_soul,
        )
        cluster_soul = (REPO_ROOT / "agents/cluster/SOUL.md").read_text(encoding="utf-8")
        self.assertIn("could not be read or is unserved/unestablished", cluster_soul)


class KubeDnsAutoscalingDiagnosticsTest(unittest.TestCase):
    """Pins #5736 DNS autoscaling and NodeLocal DNSCache diagnostics across cluster and platform skills."""

    def test_service_connectivity_diagnoses_kube_dns_autoscaler_and_nodelocal(self):
        for rel in (
            "agents/cluster/skills/service-connectivity/SKILL.md",
            "agents/cluster/persona/skills/service-connectivity/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "lookup ... i/o timeout",
                "Temporary failure in name resolution",
                "SERVFAIL",
                "Deployment/kube-dns",
                "Deployment/kube-dns-autoscaler",
                "ConfigMap/kube-dns-autoscaler",
                "--ignore-not-found",
                "nodesPerReplica",
                "coresPerReplica",
                "preventSinglePointFailure",
                "includeUnschedulableNodes",
                "DaemonSet/node-local-dns",
                "kubectl top pods -n kube-system -l k8s-app=kube-dns",
                "autopilot,networkConfig.dnsConfig,addonsConfig.dnsCacheConfig",
                "GKE 1.36+",
                "capped at `500`",
                "NodeLocal DNSCache",
                "CLOUD_DNS",
                "do **not** propose `ConfigMap/kube-dns-autoscaler` edits",
                "169.254.20.10",
                "169.254.169.254",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")

    def test_triage_scan_soul_router_and_session_persona_do_not_skip_kube_system_for_dns(self):
        cluster_soul = (REPO_ROOT / "agents/cluster/SOUL.md").read_text(encoding="utf-8")
        section = cluster_soul[cluster_soul.index("## 3. Skill Discovery") : cluster_soul.index("## 4.")]
        self.assertIn("DNS resolution symptoms", section)
        self.assertIn("service-connectivity", section)

        session_persona = (REPO_ROOT / "a2a/persona/session/persona.md").read_text(encoding="utf-8")
        self.assertIn("DNS resolution timeouts", session_persona)
        self.assertIn("kube-dns", session_persona)

        for rel in (
            "agents/cluster/skills/workload-triage-scan/SKILL.md",
            "agents/cluster/persona/skills/workload-triage-scan/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("DNS resolution symptoms", content, rel)
            self.assertIn("kube-dns-autoscaler", content, rel)
            self.assertIn("service-connectivity", content, rel)
            step3 = content[content.index("3. If the scan ends") : content.index("4. Otherwise,")]
            self.assertIn("do not stop on a healthy pod scan", step3, rel)
            self.assertIn("system namespaces or DNS", step3, rel)
            # An unrelated unhealthy system pod must not end the triage of a failing call.
            system_exit = step3[step3.index("`system unhealthy: N`") :]
            self.assertIn("hand off to `service-connectivity`", system_exit, rel)

        for rel in (
            "agents/cluster/skills/gke-workload-troubleshooting/SKILL.md",
            "agents/cluster/persona/skills/gke-workload-troubleshooting/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("DNS resolution timeouts", content, rel)
            self.assertIn("kube-dns-autoscaler", content, rel)
            self.assertIn("node-local-dns", content, rel)

    def test_gke_networking_appends_kube_dns_autoscaler_and_nodelocal_guidance(self):
        for rel in (
            "agents/platform/skills/gke-networking/SKILL.md",
            "agents/platform/skill-overlays/gke-networking/append.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "autopilot,networkConfig.dnsConfig,addonsConfig.dnsCacheConfig",
                "ConfigMap/kube-dns-autoscaler",
                "nodesPerReplica",
                "coresPerReplica",
                "preventSinglePointFailure",
                "includeUnschedulableNodes",
                '"max":100',
                "capped at `500`",
                "NodeLocal DNSCache",
                "hostNetwork: false",
                "hostNetwork: true",
                "ClusterIP/32",
                "addonsConfig.dnsCacheConfig.enabled",
                "networkConfig.dnsConfig.clusterDns: CLOUD_DNS",
                "until manually scaled to 0",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")


    def test_cluster_skills_diagnose_boot_disk_log_rotation_stalls(self):
        for rel in (
            "agents/cluster/skills/workload-triage-scan/SKILL.md",
            "agents/cluster/persona/skills/workload-triage-scan/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "NodeHasDiskPressure",
                "EvictionThresholdMet",
                "FreeDiskSpaceFailed",
                "Failed to rotate log for container",
                "no space left on device",
                "pod-crashloop-oom",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")

        for rel in (
            "agents/cluster/skills/pod-crashloop-oom/SKILL.md",
            "agents/cluster/persona/skills/pod-crashloop-oom/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "Failed to rotate log for container",
                "no space left on device",
                "gcloud container node-pools describe",
                "pd-standard",
                "0.12 MB/s",
                "0.75",
                "pd-balanced",
                "hyperdisk-balanced",
                "containerLogMaxSize",
                "containerLogMaxFiles",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")


class WorkloadScalingVpaUnownedPodsAndSwapTest(unittest.TestCase):
    """Pins #5738 VPA targetRef unowned-Pod and GKE node swap (KEP-2400) guidance across platform and cluster skills."""

    def test_workload_scaling_skills_document_vpa_targetref_and_node_swap_constraints(self):
        for rel in (
            "agents/platform/skills/gke-workload-scaling/SKILL.md",
            "agents/platform/skill-overlays/gke-workload-scaling/append.md",
            "agents/cluster/skills/gke-workload-scaling/SKILL.md",
            "agents/cluster/persona/skills/gke-workload-scaling/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "VerticalPodAutoscaler",
                "targetRef",
                "metadata.ownerReferences",
                "InPlaceOrRecreate",
                "KEP-2400",
                "NodeSwap",
                "LimitedSwap",
                "swap disabled",
                "OOMKilled",
                "exitCode: 137",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")


class PlatformPluginSkillRoutingTest(unittest.TestCase):
    @staticmethod
    def _h2_section(markdown: str, heading: str) -> str:
        marker = f"\n## {heading}\n"
        start = markdown.index(marker) + 1
        next_heading = markdown.find("\n## ", start + len(marker))
        return markdown[start:] if next_heading == -1 else markdown[start:next_heading]

    def test_platform_soul_loads_plugin_skills_before_delegating(self):
        soul_text = (REPO_ROOT / "agents/platform/SOUL.md").read_text(encoding="utf-8")
        agents_text = (REPO_ROOT / "agents/platform/AGENTS.md").read_text(encoding="utf-8")
        chat_soul_text = (REPO_ROOT / "agents/chat/SOUL.md").read_text(encoding="utf-8")

        soul_delegation = self._h2_section(soul_text, "6. Delegation & Cluster-Agent Lifecycle")
        agents_delegation = self._h2_section(agents_text, "Delegation")
        chat_routing = self._h2_section(chat_soul_text, "3. What Lives Behind You")

        self.assertNotIn("the exception is a cluster that has no Cluster Agent", soul_delegation)
        self.assertNotIn("non-alert scheduling or autoscaling failures", soul_delegation)
        self.assertIn("observability gaps, scheduling or autoscaling failures", soul_delegation)
        for section in (soul_delegation, agents_delegation):
            self.assertIn("skill_view", section)
            self.assertIn("GKE Scale-up Failure Alert", section)
            self.assertIn("noScaleUp", section)
            self.assertIn("gkestockoutinvestigator:gke-stockout-investigator", section)
            self.assertIn("platform-scoped plugin skill", section)
            self.assertIn("Cluster Agents lack platform-scoped plugins", section)
        self.assertIn("gitops_preflight.py --list", agents_delegation)
        self.assertIn("No GitOps repository is configured, so no pull request was opened.", agents_delegation)
        self.assertIn(
            "No pull request was opened because this request asked for diagnosis only; <repo> is registered if you want a remediation PR.",
            agents_delegation,
        )
        self.assertIn("[next: open a remediation PR", agents_delegation)
        self.assertIn("MANAGED: none usable", agents_delegation)
        self.assertIn("GKE Scale-up Failure Alert", chat_routing)
        self.assertIn("installed plugins:", chat_routing)
        self.assertIn("gkestockoutinvestigator:gke-stockout-investigator", chat_routing)
        self.assertIn("skill's report format", chat_routing)
        self.assertIn("if `platform` does not list `gkestockoutinvestigator`", chat_routing)
        self.assertIn("Cluster Agents do not have platform-scoped plugins", chat_routing)


class PlatformWorkloadTroubleshootingBatchingTest(unittest.TestCase):
    """Pins #3226 batched kubectl + jq/custom-columns reads via kube-proxy --context."""

    def test_platform_gke_workload_troubleshooting_batches_kubectl_without_gke_mcp(self):
        skill = (
            REPO_ROOT / "agents/platform/skills/gke-workload-troubleshooting/SKILL.md"
        ).read_text(encoding="utf-8")
        flat = " ".join(skill.split())

        # Must not prefer or name in-cluster gke MCP tools (blocked on AgentProfile
        # workers and unredacted for Secrets; stock kubectl through kube-proxy is primary).
        for forbidden in (
            "> **MCP Tools:**",
            "get_k8s_resource",
            "describe_k8s_resource",
            "get_k8s_logs",
            "list_k8s_events",
        ):
            self.assertNotIn(forbidden, skill, f"unexpected gke MCP reference: {forbidden!r}")

        context_flag = "--context=gke_{project_id}_{cluster_location}_{cluster_name}"
        kubeconfig_export = (
            'export KUBECONFIG="$HERMES_HOME/.kubeconfigs/'
            'kubeconfig_{project_id}_{cluster_name}_{cluster_location}.yaml"'
        )
        for expected in (
            context_flag,
            "kube-proxy",
            "L7 `Secret` redaction",
            "without calling `gcloud container clusters get-credentials`",
            "one compound `terminal` call",
            "per-target `KUBECONFIG` under `$HERMES_HOME/.kubeconfigs/`",
            kubeconfig_export,
            f"kubectl {context_flag} logs {{pod_name}} -n {{workload_namespace}} --all-containers --tail=100 || true",
            f"kubectl {context_flag} logs {{pod_name}} -n {{workload_namespace}} --all-containers -p --tail=100 || true",
        ):
            self.assertIn(expected, flat)

        step0 = skill[skill.index("### Step 0:") : skill.index("### Step 1:")]
        step1 = skill[skill.index("### Step 1:") : skill.index("### Step 2:")]
        step2 = skill[skill.index("### Step 2:") : skill.index("### Step 3:")]
        step3 = skill[skill.index("### Step 3:") : skill.index("### Step 4:")]
        step4 = skill[skill.index("### Step 4:") : skill.index("### Step 5:")]

        for name, section in (
            ("Step 0", step0),
            ("Step 1", step1),
            ("Step 2", step2),
            ("Step 3", step3),
            ("Step 4", step4),
        ):
            self.assertIn(context_flag, section, f"{name} missing --context=gke_... flag")

        self.assertIn(kubeconfig_export, step0)
        self.assertIn(f"DEPLOY_JSON=$(kubectl {context_flag} get deploy/{{workload_name}}", step1)
        self.assertEqual(step1.count("get deploy"), 1)
        self.assertIn("| jq ", step1)
        for field in (
            "volumeMounts",
            "securityContext",
            "initContainers",
            "volumes",
            "tolerations",
            "nodeSelector",
            "affinity",
            "imagePullSecrets",
        ):
            self.assertIn(field, step1, f"Step 1 jq projection missing {field!r}")
        self.assertIn(f"kubectl {context_flag} get events -n {{workload_namespace}}", step1)
        for col in (
            "READY:.status.containerStatuses[*].ready",
            "WAITING:.status.containerStatuses[*].state.waiting.reason",
            "TERM:.status.containerStatuses[*].state.terminated.reason",
            "LAST_TERM:.status.containerStatuses[*].lastState.terminated.reason",
            "EXIT:.status.containerStatuses[*].lastState.terminated.exitCode",
            "INIT:.status.initContainerStatuses[*].state.waiting.reason",
        ):
            self.assertIn(col, step1)

        self.assertIn(f"kubectl {context_flag} get events -n {{workload_namespace}}", step2)
        self.assertIn(f"kubectl {context_flag} logs {{pod_name}}", step3)
        self.assertIn(
            f"kubectl {context_flag} get endpoints {{target_service_name}} -n {{target_namespace}}",
            step4,
        )
        self.assertIn(
            f"kubectl {context_flag} get networkpolicies -n {{workload_namespace}} -o yaml",
            step4,
        )


class DrRegionMachineFamilyCapacitySkillTest(unittest.TestCase):
    """Pins the DR regional machine-family availability & quota pre-check across
    capacity-obtainability/SKILL.md and stockout_prevention_sop.md."""

    def test_capacity_obtainability_documents_dr_regional_parity_workflow(self):
        skill = (
            REPO_ROOT / "agents/platform/skills/capacity-obtainability/SKILL.md"
        ).read_text(encoding="utf-8")
        for expected in (
            "## Disaster recovery (DR) regional parity pre-check",
            "--dr-region",
            "--primary-region",
            "--knowledge-dir",
            "--fixture-file",
            "Unattended daily stockout-prevention sweeps pass neither flag",
            "dr_pairs",
            "gcloud compute machine-types list",
            "zone ~ ^<dr-region>- AND deprecated.state!=OBSOLETE",
            "gcloud compute regions describe <dr-region>",
            "resourceLabels",
            "Quota is separate from live capacity.",
            "Matching regions produce no finding",
            "**`capacity`**",
            "**`quota`**",
            "**`capacity,quota`**",
            "**CPU platform**",
            "**Local SSD**",
            "**GPU or accelerator**",
            "**Node image**",
            "**Minimum CPU platform**",
            "staging",
        ):
            self.assertIn(expected, skill, f"capacity-obtainability/SKILL.md missing {expected!r}")

    def test_stockout_sop_documents_dr_regional_parity_under_section_3_7(self):
        sop = (
            REPO_ROOT / "agents/platform/governance/stockout_prevention_sop.md"
        ).read_text(encoding="utf-8")
        section = sop.split("#### 3.7 ")[1].split("#### 3.8 ")[0]
        for expected in (
            "DR regional parity pre-check",
            "activates in `fleet_stockout.py` only when an operator explicitly passes",
            "--dr-region",
            "--knowledge-dir",
            "unattended daily sweeps pass none of these flags",
            "dr_pairs",
            "gcloud compute machine-types list",
            "deprecated.state!=OBSOLETE",
            "manifest.dr_region_parity",
            "findings.json",
            "capacity,quota",
            "CPU platform, local SSD, GPU or accelerator, node image, and minimum CPU platform",
            "staging test",
            "matching DR regions",
        ):
            self.assertIn(expected, section, f"stockout_prevention_sop.md §3.7 missing {expected!r}")


class ServiceMeshSkewAndChannelPreflightTest(unittest.TestCase):
    """Pins Part of #2797 mesh version skew, Envoy xDS NACK, and release-channel pre-change checks."""

    def test_service_connectivity_and_pod_crashloop_cover_mesh_skew_and_envoy_nacks(self):
        for rel in (
            "agents/cluster/skills/service-connectivity/SKILL.md",
            "agents/cluster/persona/skills/service-connectivity/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "istio-system",
                "asm-system",
                "controlplanerevisions.mesh.cloud.google.com",
                "istio-proxy",
                "istio.io/rev",
                "proxy.istio.io/config",
                "istio_authn",
                "no_healthy_upstream",
                "gcloud container fleet mesh describe",
                "Do not recommend raising `istio-proxy` `resources.limits.memory`",
            ):
                self.assertIn(expected, content, f"{rel} missing {expected!r}")

        for rel in (
            "agents/cluster/skills/pod-crashloop-oom/SKILL.md",
            "agents/cluster/persona/skills/pod-crashloop-oom/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("istio_authn", content, rel)
            self.assertIn("service-connectivity", content, rel)

    def test_routing_exempts_mesh_nacks_from_system_namespace_folding(self):
        cluster_soul = (REPO_ROOT / "agents/cluster/SOUL.md").read_text(encoding="utf-8")
        section = cluster_soul[cluster_soul.index("## 3. Skill Discovery") : cluster_soul.index("## 4.")]
        self.assertIn("service-mesh / Envoy NACK symptoms", section)
        self.assertIn("istio_authn", section)

        session_persona = (REPO_ROOT / "a2a/persona/session/persona.md").read_text(encoding="utf-8")
        self.assertIn("Envoy xDS NACK loops", session_persona)

        for rel in (
            "agents/cluster/skills/workload-triage-scan/SKILL.md",
            "agents/cluster/persona/skills/workload-triage-scan/SKILL.md",
            "agents/cluster/skills/gke-workload-troubleshooting/SKILL.md",
            "agents/cluster/persona/skills/gke-workload-troubleshooting/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("istio_authn", content, rel)
            self.assertIn("asm-system", content, rel)

    def test_gke_upgrades_and_sops_warn_before_release_channel_change_on_managed_mesh(self):
        for rel in (
            "agents/platform/SOUL.md",
            "agents/platform/AGENTS.md",
            "agents/platform/skill-overlays/gke-upgrades/append.md",
            "agents/platform/skills/gke-upgrades/SKILL.md",
            "agents/platform/governance/fleet_consistency_drift_sop.md",
            "agents/platform/governance/security_patch_orchestrator_sop.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for expected in (
                "Managed Cloud Service Mesh",
                "## Release channel changes with managed Cloud Service Mesh",
                "mesh_skew_check.py",
                "--kubeconfig",
                "gcloud container fleet mesh describe",
                "istio-proxy",
            ):
                if (
                    expected == "## Release channel changes with managed Cloud Service Mesh"
                    and (rel.startswith("agents/platform/governance/") or rel == "agents/platform/SOUL.md")
                ):
                    continue
                self.assertIn(expected, content, f"{rel} missing {expected!r}")
            if rel not in ("agents/platform/AGENTS.md", "agents/platform/SOUL.md"):
                self.assertIn("no_healthy_upstream", content, f"{rel} missing 'no_healthy_upstream'")
            else:
                self.assertIn("gke-upgrades", content, f"{rel} missing 'gke-upgrades'")
                self.assertIn("Envoy xDS NACK", content, f"{rel} missing 'Envoy xDS NACK'")
            if rel.startswith("agents/platform/governance/"):
                self.assertIn(
                    "no extra kubeconfig or in-cluster read",
                    content,
                    f"{rel} must not contradict unattended audit read contract",
                )
            if rel != "agents/platform/SOUL.md":
                self.assertIn(
                    "does not support changing GKE release channels",
                    content,
                    f"{rel} must match Cloud Service Mesh channel-change documentation",
                )
                self.assertIn(
                    "new cluster on the target",
                    content.lower(),
                    f"{rel} must prescribe provisioning a new cluster on the target channel",
                )
            self.assertNotIn(
                "unless explicitly migrated via",
                content.lower(),
                f"{rel} must not cite unsupported in-place Fleet API / ControlPlaneRevision migration",
            )

        for rel in (
            "agents/cluster/skills/workload-triage-scan/SKILL.md",
            "agents/cluster/persona/skills/workload-triage-scan/SKILL.md",
        ):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            step3 = content[content.index("3. If the scan ends") : content.index("4. Otherwise,")]
            self.assertIn("service-mesh / Envoy NACK symptoms", step3, rel)


class ComputeClassesClaimNoOnDemandGuaranteeTest(unittest.TestCase):
    def test_assets_and_references_carry_no_on_demand_guarantee_phrase(self):
        # On-Demand can stock out; only a reservation holds capacity. An agent copies these
        # example comments and references into the classes it proposes.
        files = sorted(
            path
            for sub in COMPUTE_CLASSES_TEXT_DIRS
            for path in (COMPUTE_CLASSES_SKILL_DIR / sub).rglob("*")
            if path.is_file()
        )
        self.assertTrue(files, f"no files under {COMPUTE_CLASSES_SKILL_DIR}")
        for path in files:
            content = path.read_text(encoding="utf-8").lower()
            for phrase in ON_DEMAND_GUARANTEE_PHRASES:
                self.assertFalse(phrase in content, f"{path.relative_to(REPO_ROOT)} says {phrase!r}")


class ComputeClassGpuTimeSharingAndZonalSkewSkillTest(unittest.TestCase):
    """Pins #3007 GPU time-sharing cross-family fallback and gpu-zonal-capacity-skew
    guidance across gke-compute-classes SKILL.md and references."""

    def test_skill_and_references_document_gpu_timesharing_and_zonal_skew(self):
        skill_md = COMPUTE_CLASSES_SKILL.read_text(encoding="utf-8")
        crd_fields = COMPUTE_CLASSES_CRD_FIELDS_REF.read_text(encoding="utf-8")
        prioritization = COMPUTE_CLASSES_PRIORITIZATION_REF.read_text(encoding="utf-8")
        debug_md = COMPUTE_CLASSES_DEBUG_REF.read_text(encoding="utf-8")

        for expected in (
            "gpu-zonal-capacity-skew",
            "(largest_zone_gpu_nodes - smallest_zone_gpu_nodes) / largest_zone_gpu_nodes",
            "largest_zone_gpu_nodes - smallest_zone_gpu_nodes < 2",
            "smallest_zone_gpu_nodes = 0",
            "whenUnsatisfiable: ScheduleAnyway",
            "location.locationPolicy: ANY",
            "1.35.2-gke.1485000",
            "`g4-standard-48` and larger",
            "g4-standard-6",
            "24 GB",
            "4 GB",
            "priorities[].gpu.gpuSharing",
            "sharingStrategy: TIME_SHARING",
            "maxSharedClientsPerGPU",
            "gpuSharingConfig.gpuSharingStrategy",
            "maxSharedClientsPerGpu",
            "nvidia-rtx-pro-6000",
            "g4-standard-48",
            "nvidia-l4",
            "g2-standard-8",
            "nvidia-tesla-t4",
            "n1-standard-8",
            "cloud.google.com/gke-gpu-sharing-strategy",
            "cloud.google.com/gke-max-shared-clients-per-gpu",
            "CapacityBuffer",
        ):
            self.assertIn(expected, skill_md, f"gke-compute-classes/SKILL.md missing {expected!r}")
        self.assertNotIn("g4-standard-*", skill_md)

        for expected in (
            "gpu.gpuSharing",
            "1.35.2-gke.1485000",
            "`g4-standard-48` and larger",
            "g4-standard-6",
            "sharingStrategy: TIME_SHARING",
            "maxSharedClientsPerGPU: 4",
            "nvidia-rtx-pro-6000",
            "nvidia-l4",
            "nvidia-tesla-t4",
            "gpuSharingConfig.gpuSharingStrategy",
            "maxSharedClientsPerGpu",
        ):
            self.assertIn(expected, crd_fields, f"compute-class-crd-fields.md missing {expected!r}")
        self.assertNotIn("g4-standard-*", crd_fields)

        # Parse the ComputeClass YAML block in compute-class-prioritization.md to verify
        # its three priorities align gpu.gpuSharing across G4, L4, and T4.
        yaml_blocks = [
            block.split("```", 1)[0]
            for block in prioritization.split("```yaml\n")[1:]
        ]
        shared_cc = next(
            (doc for raw in yaml_blocks for doc in [yaml.safe_load(raw)] if isinstance(doc, dict) and doc.get("metadata", {}).get("name") == "shared-gpu-inference"),
            None,
        )
        self.assertIsNotNone(shared_cc, "shared-gpu-inference ComputeClass example missing from compute-class-prioritization.md")
        self.assertEqual(
            shared_cc["spec"]["priorityDefaults"]["location"]["locationPolicy"],
            "ANY",
        )
        priorities = shared_cc["spec"]["priorities"]
        self.assertEqual(
            [(p["machineType"], p["gpu"]["type"]) for p in priorities],
            [
                ("g4-standard-48", "nvidia-rtx-pro-6000"),
                ("g2-standard-8", "nvidia-l4"),
                ("n1-standard-8", "nvidia-tesla-t4"),
            ],
        )
        for p in priorities:
            self.assertEqual(
                p["gpu"]["gpuSharing"],
                {"sharingStrategy": "TIME_SHARING", "maxSharedClientsPerGPU": 4},
            )
            self.assertIs(type(p["gpu"]["gpuSharing"]["maxSharedClientsPerGPU"]), int)

        for expected in (
            "gpu-zonal-capacity-skew",
            "(largest_zone_gpu_nodes - smallest_zone_gpu_nodes) / largest_zone_gpu_nodes",
            "smallest_zone_gpu_nodes = 0",
            "whenUnsatisfiable: ScheduleAnyway",
            "location.locationPolicy: ANY",
            "1.35.2-gke.1485000",
            "`g4-standard-48` and larger",
            "24 GB",
            "4 GB",
        ):
            self.assertIn(expected, prioritization, f"compute-class-prioritization.md missing {expected!r}")
        self.assertNotIn("g4-standard-*", prioritization)

        for expected in (
            "cloud.google.com/gke-gpu-sharing-strategy: time-sharing",
            "cloud.google.com/gke-max-shared-clients-per-gpu",
            "gpu.gpuSharing.sharingStrategy",
            "gpu.gpuSharing.maxSharedClientsPerGPU",
            "`g4-standard-48` and larger",
            "gpuSharingConfig.gpuSharingStrategy: TIME_SHARING",
            "maxSharedClientsPerGpu: <N>",
            "`MPS` for `mps`",
        ):
            self.assertIn(expected, debug_md, f"compute-class-debug.md missing {expected!r}")
        self.assertNotIn("g4-standard-*", debug_md)


if __name__ == "__main__":
    unittest.main()
