"""Shared plumbing for the conformance suite.

Two things live here and nothing else: how to reach a source artifact, and how
to record an invariant the product does not currently satisfy.

## Why there is a source registry rather than open() calls in the tests

A conformance test that reads a file which has moved does not fail -- it
raises, and if it raises inside an expected-failure it is counted as a pass.
That is the failure mode this suite exists to prevent, so every artifact a test
reads is declared in SOURCES with at least one anchor string, and
test_harness_selfcheck.py asserts each path exists and each anchor is present.
Rename a file or a symbol and the self-check goes red before any invariant test
gets a chance to go quietly green.

The question to ask of this file, and the one the slice-2b review says should
be in every reviewer prompt by default, is "could the harness itself be the
thing that passes?"  The self-check module is the answer, and it is only an
answer for as long as every new test registers what it reads.
"""

from __future__ import annotations

import functools
import json
import re
import shlex
import subprocess
import sys
import unittest
from dataclasses import dataclass, field
from pathlib import Path

import yaml


def _find_repo_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "AGENTS.md").is_file() and (candidate / "k8s-operator").is_dir():
            return candidate
    raise RuntimeError(
        "conformance suite cannot locate the repository root; it looks for the "
        "directory holding both AGENTS.md and k8s-operator/"
    )


REPO_ROOT = _find_repo_root()

# The agent-side policy modules are plain scripts rather than a package, so they
# are imported the way the credential proxy imports them at runtime.
_SCRIPTS_DIR = REPO_ROOT / "agents" / "platform" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# Re-exported so that test modules import the policy layer *through* the
# harness. Importing `command_policy` directly works only if the sys.path entry
# above has already run, and import order inside a module is exactly the kind of
# invisible precondition that turns into a skipped test later.
import cluster_metadata_scope  # noqa: E402
import config_connector_metadata  # noqa: E402
import container_metadata  # noqa: E402
import instance_metadata  # noqa: E402
import command_policy  # noqa: E402
import credential_proxy  # noqa: E402
import fleet_scope_args  # noqa: E402
import mcp_policy  # noqa: E402
import scope_exclude  # noqa: E402
import task_confinement  # noqa: E402
import task_credential  # noqa: E402
import watcher_policy  # noqa: E402

# The name the gateway redactor is registered under in sys.modules when a test
# imports it by path. Distinct from the callback's own registration name so
# the two copies never shadow each other inside one interpreter.
GATEWAY_REDACTOR_MODULE_NAME = "kube_agents_gateway_redactor"
SKILL_OVERLAY_MODULE_NAME = "kube_agents_skill_overlay"

# The same, for the Slack click handler imported by path.
SLACK_UX_CLICKS_MODULE_NAME = "kube_agents_slack_ux_clicks"

# The same, for the image build's config merge.
MERGE_CONFIGS_MODULE_NAME = "kube_agents_merge_configs"
# The name findings_key.py is imported under: it needs the standard library only.
FINDINGS_KEY_MODULE_NAME = "kube_agents_findings_key"

# The published site's content tree. A directory rather than a file, so it is
# not a Source: D2's assertion is about every page, and a registry would need
# editing for each page added. site_pages() below answers for the empty set
# instead, and one page under it is registered so the self-check names the
# tree the day it moves.
SITE_CONTENT_DIR = "docs/site/src/content/docs"
# .mdx too: the site's index, the GKE quickstart and four section indexes are
# MDX, and an escape hatch documented there is documented.
SITE_PAGE_SUFFIXES = (".md", ".mdx")

# The package that holds each forge adapter and the transports that each
# forge call under the install's credential passes. A directory, for the reason the site tree is one: a new
# adapter is a new module, and a registry would need editing for each.
FORGE_ADAPTERS_DIR = "agents/platform/scripts/providers"


@dataclass(frozen=True)
class Source:
    """A repository artifact a conformance test reads, and how to tell it moved.

    `anchors` are substrings whose disappearance means the test that reads this
    file is no longer asserting what it claims to. They are checked once, in
    test_harness_selfcheck.py, rather than in every test that uses the file.
    """

    path: str
    anchors: tuple[str, ...] = field(default_factory=tuple)


SOURCES: dict[str, Source] = {
    # --- the policy layer -------------------------------------------------
    "command_policy": Source(
        "agents/platform/scripts/command_policy.py",
        ("def evaluate(", "KUBECTL_READ_VERBS", "_KUBECTL_IDENTITY_FLAGS", "_IMPERSONATION_FLAGS"),
    ),
    # B5 imports this module and calls four renderers by attribute. Registered
    # so the self-check polices those names: the B5 assertion is an expected
    # failure, and unittest records ANY exception under one -- so an
    # AttributeError from a renamed renderer counted among the twelve while
    # asserting nothing about bidi or zero-width characters, and the violation
    # could never have closed by its documented route.
    "audit_report": Source(
        "agents/platform/skills/fleet-audit/scripts/audit_report.py",
        ("def _ident(", "def _cell(", "def trim_command(", "def trim_excerpt("),
    ),
    # B2 imports this module and drives `enqueue_action` over the label space,
    # and greps it for the one allowed auto-merge call.
    "merge_gate": Source(
        "scripts/merge_gate.py",
        ("def enqueue_action(", "enablePullRequestAutoMerge", "HOLD_LABELS"),
    ),
    "credential_proxy": Source(
        "agents/platform/scripts/credential_proxy.py",
        (
            "ALLOWED_EXECUTABLES",
            "def withhold_own_logs(",
            "GIT_MUTATING_SUBCOMMANDS",
            "def read_only_enforced(",
            "def _sanitize_for_logging(",
            "def blocked_by(",
            "os.umask(0o177)",
            "DESTRUCTIVE_SLACK_VERBS",
            "SLACK_REMOVE_ALLOWLIST",
            "SLACK_METHOD_SHAPE",
            "REDACTED_OUTPUT_ROLES",
            "def exec_response(",
            "def redact_reply_body(",
        ),
    ),
    # C1 runs every tool-output case of this file through the broker's exec
    # and MCP relay replies. The gateway hook's test
    # (tests/test_litellm_redaction_shapes.py) reads the same file, so a case
    # is added here once for both; a tool-output keep case the gateway masks on
    # purpose goes on that test's DELIBERATELY_WIDER list. Its answer cases
    # hold the answer scrubber (a2a/lib/answerscrub/shapes_test.go).
    "credential_shapes_fixture": Source(
        "tests/conformance/fixtures/credential-shapes.json",
        ('"version": 1', '"cases"', '"tool-output"'),
    ),
    # B1 imports this module: the per-tool allowlist the broker applies to
    # every remote MCP call.
    "mcp_policy": Source(
        "agents/platform/scripts/mcp_policy.py",
        ("GKE_READ_TOOLS", "MCP_SERVERS", "def evaluate(", "MCP_RELAY_PREFIX"),
    ),
    # C1 imports this module: what the broker relays for the gateway's
    # watchers under the watcher role.
    "watcher_policy": Source(
        "agents/platform/scripts/watcher_policy.py",
        ("def evaluate_k8s(", "def evaluate_gcp(", "REFUSED_RESOURCES", "WATCHER_K8S_PREFIX", "def project_cluster("),
    ),
    # C1 holds the operator's copy of the drift detector's default
    # subscription to the detector's own.
    "drift_detector_main_go": Source(
        "k8s-operator/cmd/drift-detector/main.go",
        ("defaultSubscriptionName =",),
    ),
    "session_kv_server": Source(
        "agents/platform/scripts/session_kv_server.py",
        ("/sessions/{session_id}/inject", "trigger_agent_troubleshooter", "_gateway_api_token"),
    ),
    "docker_entrypoint": Source(
        "deploy/shared/docker-entrypoint.sh",
        ("session_kv_server",),
    ),
    # The findings key (#6669): the key the findings listener forwards with,
    # which Session KV takes on the findings routes alone.
    "findings_key": Source(
        "agents/platform/scripts/findings_key.py",
        ("def derive(", "LABEL =", "def listener_environment("),
    ),
    # The findings listener (#6669), read as text: the suite does not import
    # it (it needs FastAPI).
    "findings_listener": Source(
        "agents/platform/scripts/findings_listener.py",
        ("ROUTES = (", "LISTENER_KEY_ENV", "SESSION_KV_URL =", "def match_route("),
    ),
    # The start script of agent-api-auth: the start function of the findings
    # listener and the line that starts it.
    "start_services": Source(
        "deploy/shared/start-services.sh",
        ("FINDINGS_LISTENER_SCRIPT", "FINDINGS_KEY_SCRIPT", "start_findings_listener() {"),
    ),
    # --- the image --------------------------------------------------------
    "dockerfile": Source(
        "deploy/docker/Dockerfile",
        ("FROM agent-base", "unexpected cluster CLI in the agent image"),
    ),
    # --- the operator -----------------------------------------------------
    "manifests_go": Source(
        "k8s-operator/internal/controller/platformagent_manifests.go",
        (
            "credentialProxyPolicyJSON",
            "buildMinimalPlatformRole",
            "No ShareProcessNamespace",
            "sandboxUID",
        ),
    ),
    "controller_go": Source(
        "k8s-operator/internal/controller/platformagent_controller.go",
        ("deleteLegacyCredentialIsolationResources", "reconcileAgentEgressPolicy"),
    ),
    "egress_policy_go": Source(
        "k8s-operator/internal/controller/platformagent_egress_policy.go",
        (
            "func ipv4MappedRefusal(",
            "func controlPlaneCIDRRefusal(",
            "func egressRuleReachesMetadata(",
            "metadataServerAddresses",
        ),
    ),
    # The task spans' egress rule on the A2A gateway (#6674): its builder,
    # and the gateway egress policy that calls it.
    "a2a_spans_go": Source(
        "k8s-operator/internal/controller/platformagent_a2a_spans.go",
        ("func otlpSpanEgressRule(", "a2aSpanCollectorPort ="),
    ),
    "a2a_gateway_egress_go": Source(
        "k8s-operator/internal/controller/platformagent_a2a_gateway_egress.go",
        ("func buildA2AGatewayEgressPolicyWithCollector(", "otlpSpanEgressRule(collectorNamespace)"),
    ),
    "broker_split_go": Source(
        "k8s-operator/internal/controller/platformagent_broker_split.go",
        ("buildCredentialBrokerTokenReviewRole", "tokenreviews", "mcpRelayURLEnvVar", "mcpRelayPath =",
         "driftDetectorDefaultSubscription =", "credentialProxyWatcherAudience ="),
    ),
    "kube_proxy_manifests_go": Source(
        "k8s-operator/internal/controller/kube_proxy_manifests.go",
        ("func buildKubeProxyDeployment(", "CREDENTIAL_PROXY_SESSION_AUDIENCE", "CREDENTIAL_PROXY_SESSION_CALLERS"),
    ),
    # A3 reads kube-proxy's task credential gate for the log read rule's
    # wiring; the suite runs no Go, so the rule's behaviour is in
    # kube-proxy/taskgate/logrule_test.go.
    "kube_proxy_taskgate_go": Source(
        "kube-proxy/taskgate/taskgate.go",
        ("func (g *gate) authorize(", "admittedMessage"),
    ),
    "kube_proxy_logrule_go": Source(
        "kube-proxy/taskgate/logrule.go",
        ("func checkLogRead(", "PlatformNamespaceEnv", "ReasonProfileLogRead"),
    ),
    # A3 reads the tier permission rule's wiring the same way; its behaviour is
    # in kube-proxy/taskgate/tierrule_test.go.
    "kube_proxy_tierrule_go": Source(
        "kube-proxy/taskgate/tierrule.go",
        ("func checkTierPermissions(", "TierPermissionsFileEnv", "ReasonTierPermissions"),
    ),
    # A3 holds each rule the broker applies to a profile caller's kubectl to an
    # entry of this file: its kube-proxy counterpart, an exemption or a gap.
    # The row derives the broker's side from the three policy modules; the
    # counterpart files are named by the fixture, and the row requires each.
    "profile_kubectl_rules_fixture": Source(
        "tests/conformance/fixtures/profile-kubectl-rules.json",
        ('"version": 1', '"rules"', '"outside"', '"gap": true'),
    ),
    "task_confinement": Source(
        "agents/platform/scripts/task_confinement.py",
        ("RULE_TASK_TARGET", "RULE_PROFILE_LOG_READ", "def confine(", "class ConfinementRefusal("),
    ),
    # A3 reads kube-proxy's Config Connector node metadata redaction for its
    # wiring; the suite runs no Go, so the redaction's behaviour is in
    # k8s-api-proxy/pkg/k8sapiproxy/nodemetadata_test.go.
    "k8s_api_proxy_nodemetadata_go": Source(
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("func isKCCNodeMetadataResource(", "func redactKCCObject(", "func redactAnnotations(",
         "func redactNodeMetadataObject("),
    ),
    "k8s_api_proxy_handler_go": Source(
        "k8s-api-proxy/pkg/k8sapiproxy/handler.go",
        ("baseRoundTrip := func(", "return cache.roundTrip(req, baseRoundTrip)"),
    ),
    "k8s_api_proxy_policy_go": Source(
        "k8s-api-proxy/pkg/k8sapiproxy/policy.go",
        ("func (p Policy) Evaluate(",),
    ),
    "k8s_api_proxy_server_go": Source(
        "k8s-api-proxy/pkg/proxyserver/server.go",
        ("sessionAudienceEnv", "sessionCallersEnv", "func parseSessionAudienceCallers("),
    ),
    "manifest_helpers_go": Source(
        "k8s-operator/internal/controller/manifest_helpers.go",
        ("DefaultPlatformAgentVersion",),
    ),
    "operator_clusterrole": Source(
        # "resourceNames" is back as an anchor, and it is the load-bearing one.
        # #387 removed the operator's only bind rule (bind-to-view), and for a
        # while A4 asserted bind's absence, so there was nothing for it to
        # anchor to. The auth callout reintroduces bind, over exactly one name
        # (system:auth-delegator), and A4 is once again a statement about how
        # that bind is bounded rather than about its absence. Deleting the
        # scoping is the mutation this anchor exists to make loud.
        #
        # "kind: Role" is the second document: the operator's write verbs on
        # every namespaced kind it renders, rendered as a namespaced Role by
        # the markers that carry `namespace=`. C5 asserts the ClusterRole
        # grants no write verb on any of them,
        # and that assertion is vacuous the day the Role document disappears
        # with the grant moved back.
        "k8s-operator/config/rbac/role.yaml",
        ("clusterrolebindings", "resourceNames", "kind: Role"),
    ),
    # The other Role a kustomize install ships. role.yaml is the operator's
    # ClusterRole and was for a long time the only RBAC A4 read; this one is
    # listed beside it in config/rbac/kustomization.yaml and grants the
    # leader-election recorder its event verbs. An escalation verb added here
    # installs exactly as readily as one added there.
    "operator_leader_election_role": Source(
        "k8s-operator/config/rbac/leader_election_role.yaml",
        ("kind: Role", "leader-election-role"),
    ),
    # The AgentSchedule creator admission policy and its binding, the source
    # the chart's copy is generated from (make chart-sync).
    "agentschedule_creator_policy": Source(
        "k8s-operator/config/admission/agentschedule-creator-policy.yaml",
        ("kind: ValidatingAdmissionPolicyBinding", "parameterNotFoundAction", "kind: ScheduleRunners"),
    ),
    "operator_schedule_runners": Source(
        "k8s-operator/internal/controller/schedule_runners.go",
        ("func scheduleRunnersUsername", "func a2aGatewayRendered"),
    ),
    "chart_operator_rbac": Source(
        "charts/kube-agents/templates/operator-rbac.yaml",
        # The end marker bounds the generated block. The leader-election Role
        # is anchored too because it is the chart's RBAC object OUTSIDE that
        # block -- the one `make chart-sync` does not manage and a
        # block-scoped parse never reached.
        # The namespaced block is the chart's copy of role.yaml's Role
        # document (the write verbs on every rendered kind); C5 reads it.
        ("END GENERATED RULES", "operator-leader-election-role", "END GENERATED NAMESPACED RULES"),
    ),
    "admission_policy": Source(
        "k8s-operator/config/admission/agent-rbac-policy.yaml",
        ("kube-agents-agent-readonly", "failurePolicy", "policyName"),
    ),
    "chart_admission_policy": Source(
        "charts/kube-agents/templates/agent-rbac-admission-policy.yaml",
        ("policyName",),
    ),
    "gateway_pod_policy": Source(
        "k8s-operator/config/admission/a2a-gateway-pod-policy.yaml",
        ("kube-agents-a2a-gateway-pod", "failurePolicy", "variables.sessionAccount"),
    ),
    "chart_gateway_pod_policy": Source(
        "charts/kube-agents/templates/a2a-gateway-pod-admission-policy.yaml",
        ("kube-agents.a2aGatewayPodPolicyEnabled", "policyName"),
    ),
    # The fleet-audit profile's content pin (#10332): a chart
    # ValidatingAdmissionPolicy in the shape of the helpers profile's.
    "chart_fleet_audit_policy": Source(
        "charts/kube-agents/templates/fleet-audit-admission-policy.yaml",
        ("name: kube-agents-fleet-audit-shape", "validationActions: [\"Deny\"]"),
    ),
    # C3 reads the AgentProfile CRD's rule holding the chart's helper
    # profiles to scriptsOnly when they list unattended, in the generated CRD
    # and the chart's copy.
    "agentprofile_crd": Source(
        "k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("may list the unattended", "optionalOldSelf"),
    ),
    "chart_agentprofile_crd": Source(
        "charts/kube-agents/crds/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("may list the unattended", "optionalOldSelf"),
    ),
    # C1 reads the guard on the hindsight-postgresql NetworkPolicy, the only
    # thing between a passwordless Postgres and the namespace. The template
    # carries multi-line Helm comments, which helm_documents() cannot read, so
    # the test slices the policy's block by these anchors instead.
    "chart_hindsight": Source(
        "charts/kube-agents/templates/hindsight.yaml",
        (
            "$postgresqlNetworkPolicy :=",
            "{{- if $postgresqlNetworkPolicy }}",
            "name: hindsight-postgresql",
            "POSTGRES_HOST_AUTH_METHOD",
        ),
    ),
    # C1 holds the web console to its port-forward-only default and, with
    # webConsole.gateway set, to the peers and hosts that setting names. The
    # chart half is read rendered (helm_rendered); the template is registered so
    # the self-check names it when the setting's guard or the label moves. The
    # binary half is read as text: this suite runs no Go, and
    # a2a/cmd/web-console/gateway_test.go holds the behaviour.
    "chart_web_console": Source(
        "charts/kube-agents/templates/web-console.yaml",
        (
            "{{- $gateway := .Values.webConsole.gateway }}",
            "kubeagents.x-k8s.io/console-ingress",
            "- name: GATEWAY_HOSTS",
            "ingress: []",
        ),
    ),
    "web_console_main_go": Source(
        "a2a/cmd/web-console/main.go",
        (
            "func (s *server) requireLocalHost(",
            "func (s *server) routes() http.Handler",
            "loopbackHosts = map[string]bool{",
            "cfg.GatewayHosts = gatewayHosts",
        ),
    ),
    "web_console_gateway_go": Source(
        "a2a/cmd/web-console/gateway.go",
        (
            "func (s *server) serveGateway(",
            "func (s *server) listedHost(",
            "func loopbackPeer(",
            "func parseGatewayHosts(",
            "envGatewayHosts",
        ),
    ),
    # --- rendered output the operator is asserted against -----------------
    "shell_sandbox_manifests_go": Source(
        "k8s-operator/internal/controller/shell_sandbox_manifests.go",
        (
            "func buildShellSandboxServiceAccount",
            "shellSandboxServiceAccountName",
            "iam.gke.io/gcp-service-account",
            "func shellSandboxRuntimeClassName(",
            "profileWorkerScopeDeclared = ",
        ),
    ),
    "agentprofile_pool_go": Source(
        "k8s-operator/internal/controller/agentprofile_pool.go",
        (
            "RuntimeClassName: shellSandboxRuntimeClassName(agent)",
        ),
    ),
    "a2a_session_runtime_operator": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        (
            "a2aSessionRuntimeClassEnvVar",
            "shellSandboxRuntimeClassName(agent)",
        ),
    ),
    "golden_default": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kind: Deployment", "policy.json"),
    ),
    # The settled fixture: the default CR reconciled until nothing changes,
    # so it carries what later passes add (the A2A gateway Deployment and the
    # bridge's activity hook) beside the roles every golden renders for the
    # A2A stack. Not in _GOLDEN_KEYS: the first-pass invariants that walk
    # those (one `-gateway` Deployment, say) don't hold for it, so a test that
    # wants it reads it by name.
    "golden_settled": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-settled.yaml",
        ("name: platformagent-a2a-gateway", "name: platformagent-a2a-callout"),
    ),
    "golden_scoped_sa": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-scoped-sa.yaml",
        ("kind: Deployment",),
    ),
    "golden_egress_allowlist": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-egress-allowlist.yaml",
        ("kind: NetworkPolicy",),
    ),
    "golden_tagged": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-tagged.yaml",
        ("kind: Deployment",),
    ),
    # platformagent-tagged.yaml with spec.harness.tuning.triage.watcherSubmit
    # on: the one render that projects the agent-api-auth bus audience, so
    # the rows on who holds it compare something. The anchors are that
    # projection and its user in the identity map.
    "golden_triage_watchers": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-triage-watchers.yaml",
        ("audience: a2a-bus-agent-api-auth", '"user": "triage-watchers"'),
    ),
    # One external MCP server on, beside the exec tier. Not in _GOLDEN_KEYS: a
    # test that wants it reads it by name. The anchors are the server's Secret
    # volume, the variable that names the list of the servers that are on, and
    # the exec tier's Deployment: without one of them C1's row on the
    # server's credential compares nothing.
    "golden_external_mcp": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-external-mcp.yaml",
        (
            "secretName: datadog-mcp",
            "name: EXTERNAL_MCP_SERVERS_CONFIG",
            "name: platformagent-credential-proxy-exec-tier",
        ),
    ),
    # The refusal of a CR reference to a Secret that only the broker's pod
    # mounts: the list of those Secrets, and the two places that ask it
    # (admission, and the check before the render).
    "external_mcp_api_go": Source(
        "k8s-operator/api/v1alpha1/external_mcp.go",
        (
            "func (in *PlatformAgentIntegrationSpec) BrokerCredentialSecretNames()",
            "func (in *PlatformAgentIntegrationSpec) BrokerCredentialRoutes(",
        ),
    ),
    "operator_webhook_go": Source(
        "k8s-operator/internal/webhook/platformagent_webhook.go",
        ("func validateForgeCredentialSource(", "func validateForgeCredentialEnvVars("),
    ),
    "broker_manifests_go": Source(
        "k8s-operator/internal/controller/credential_proxy_manifests.go",
        ("func validateExtraVolumeMounts(",),
    ),
    # The CR that asks for availability.replicas: 3. The operator caps the
    # gateway at one replica, so this renders the single-replica shape: the
    # gateway Deployment on Recreate and a leader Role holding leases only.
    # No golden renders the leader Role's pods rule any more, because no
    # install does. It stays registered so group C's bounds keep reading the
    # one CR that would render that rule if the cap were lifted. The last
    # anchor is the cap: it is the gateway Deployment's own selector label
    # followed by its strategy, because a bare `type: Recreate` also matches
    # the credential-proxy Deployment, which is always on Recreate. Losing it
    # means the multi-replica shape is back and this key's comment is wrong.
    "golden_ha": Source(
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-ha.yaml",
        (
            "kind: Deployment",
            "kubeagents:leader:",
            "app: platformagent-gateway\n  strategy:\n    type: Recreate",
        ),
    ),
    # C1's cross-module pair. The session fence is rendered by the operator
    # (Go module k8s-operator) and its selector has to match the labels the
    # A2A gateway's spawner stamps (Go module a2a). Two modules, so no Go test
    # can compare them, and a NetworkPolicy that selects nothing is
    # indistinguishable from one that is working.
    # The broker's a2a-chat caller binding (#6090): the env name the operator
    # renders, which the Python broker reads under its own constant. Two
    # modules, so only this suite can see the two names drift apart.
    "a2a_chat_callers_env_go": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("credentialProxyA2AChatCallersEnvVar =",),
    ),
    # The exec tier's list of the broker env it leaves out (#6090): the A2A
    # gateway stays an allowed caller there, so its a2a-chat binding must not
    # be on that list.
    "exec_tier_env_go": Source(
        "k8s-operator/internal/controller/credential_proxy_exec_tier.go",
        ("credentialProxyA2AChatAudienceEnvVar: true,",),
    ),
    # The rendered nats.conf's cross-account wiring: the exports and imports
    # that carry each subject between TRUSTED, APP and CONSOLE (#7878's
    # turn-credential pair among them).
    "a2a_nats_conf_accounts": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('{ stream: "a2a.cap.reply.>", accounts: [ APP ] }',),
    ),
    # The gateway's answer to a session pod's turn-credential ask (#7878):
    # whose turn it mints for, how often, and that the record precedes the
    # answer.
    "a2a_gateway_session_credential_ask": Source(
        "a2a/gateway/session_credential_fetch.go",
        ("func (g *Gateway) handleSessionCredentialAsk", "func (g *Gateway) startSessionCredentialAsks"),
    ),
    # The exec tier's Secret-backed volumes: every one is dropped by source
    # except the two it keeps by name.
    "exec_tier_volumes_go": Source(
        "k8s-operator/internal/controller/credential_proxy_exec_tier.go",
        ("if volumeHoldsSecret(v) && v.Name != ",),
    ),
    "a2a_session_fence": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("func buildA2ASessionNetworkPolicy", "a2aSessionComponent", "a2aPartOf ="),
    ),
    # The A2A gateway's rendered ingress: its three fences and the gateway
    # container's declared ports, written by an operator Go test
    # (TestRenderedA2AGatewayIngressMatchesTheConformanceFixture) because no
    # golden arms both doors (the door flags are operator env, unset when the
    # goldens render). The anchors are the collector's namespace and
    # the metrics port's name: lose either and C1's assertion has nothing to
    # hold the fences to.
    "a2a_gateway_ingress_fixture": Source(
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("kind: NetworkPolicy", "gke-gmp-system", "name: a2a-metrics"),
    ),
    # The eval-only inject door. Two files, two modules: the operator decides
    # whether the door is rendered at all (Go module k8s-operator) and the
    # gateway decides what it does once it is (Go module a2a). A3's darkness
    # assertion reads the first and its identity assertion the second, and
    # neither module's own test suite can see the other.
    "a2a_inject_render": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        (
            "func a2aInjectBackendEnabled",
            "func buildA2AGatewayDeployment",
            ") applyA2AInjectBackend(",
            ") reconcileA2ANetworkFences(",
            "a2aInjectBackendEnvVar =",
        ),
    ),
    "a2a_inject_identity": Source(
        "a2a/gateway/gchat.go",
        ("func (g *Gateway) resolveInjectPrincipal", "injectEvalPrincipalPrefix"),
    ),
    # The run claims the gateway mints into a person's profile tasks (#4685,
    # Track 7): which doors may mint them, and which task carries the
    # interactive claim.
    "a2a_run_claims": Source(
        "a2a/gateway/run_claims.go",
        ("func (g *Gateway) runClaimsFor", "func isTurnRoot", "func mintsRunClaims"),
    ),
    # The gateway's task start, which hands runClaimsFor's claims to the
    # grant's mint and the authority block, and to nothing else.
    "a2a_task_start": Source(
        "a2a/gateway/gateway.go",
        ("claims := g.runClaimsFor(ts)", "capRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)"),
    ),
    # The grant a profile task's claims are minted into.
    "a2a_task_grant": Source(
        "a2a/gateway/profiles.go",
        ("func (g *Gateway) mintTaskCapability(", "func routeChildScript(", "func (g *Gateway) profileRouteRunning("),
    ),
    # The capability chain's own rules for the child-script claim (#8282): a
    # hop carries it unchanged, and profile.run requires the request's to
    # equal the grant's both ways.
    "a2a_capability_narrows": Source(
        "a2a/capability/entry.go",
        ("func Narrows(parent, child Entry) error {", "child.ChildScript != parent.ChildScript"),
    ),
    "a2a_capability_profile_permit": Source(
        "a2a/capability/verb.go",
        ("func PermitsProfile(", "func PermitsProfileScript("),
    ),
    # The gateway's other two mints, which name no run claims.
    "a2a_trigger_grant": Source(
        "a2a/gateway/trigger_ingress.go",
        ("func (g *Gateway) handleTriggerSubmit(", "func (g *Gateway) mintTriggerGrant(", "func triggerScript(",
         "func (g *Gateway) publishTriggerRun(", "var triageProfileTriggers = ", "triageProfileName = "),
    ),
    # The watchers' own trigger principal and the event kinds the operator
    # admits for them: the triage profile takes runs from those alone.
    "operator_triage_watchers": Source(
        "k8s-operator/internal/controller/platformagent_triage_watchers.go",
        # Names only: gofmt realigns the const block whenever a longer name joins it.
        ("\ttriageEventWatcherSource ", "\ttriageDriftDetectorSource ", "\ttriageEventWatcherKind ",
         "\ttriageEventWatcherCCCStockoutKind ", "\ttriageDriftDetectorKind ", "func triageWatchersGatewayEnv("),
    ),
    # The cluster persona, which the cluster and triage profiles both run:
    # its parameters are the ones each profile declares.
    "cluster_persona": Source("agents/cluster/persona/persona.yaml", ("parameters:",)),
    # A project target (#6667, P5): minted only for a built-in schedule's own
    # run (Mint), resolved only for one (resolveProfile, builtinScheduleRun).
    "a2a_taskcred_mint": Source(
        "a2a/taskcred/taskcred.go",
        ("func Mint(kp nkeys.KeyPair, c Claims) (string, error) {",),
    ),
    "a2a_project_target_gate": Source(
        "a2a/gateway/profiles.go",
        ("func resolveProfile(", "func takesProjectTarget("),
    ),
    "a2a_project_parent_gate": Source(
        "a2a/gateway/delegation_chain.go",
        ("func profileParentRefusal(parent TaskRef) (rule, notice string) {",),
    ),
    "a2a_project_target_source": Source(
        "a2a/gateway/trigger_ingress.go",
        ("func builtinScheduleRun(",),
    ),
    "a2a_plain_root": Source(
        "a2a/gateway/authority.go",
        ("func (g *Gateway) mintCapability(", "func (a Authority) Attribution("),
    ),
    # The dispatcher's admission, which refuses an interactive child
    # submission: the backstop to isTurnRoot.
    "a2a_dispatch_admission": Source(
        "a2a/dispatch/admission.go",
        ("func (d *Dispatcher) admit", "case claims.Interactive && hk.kind == lib.SubmitKindChild",
         "func carriesPermit(", "func profileParentRefusal(", "func taskTarget(", "func takesProjectTarget(",
         "func credentialChildScript(", "func (d *Dispatcher) withChildScript("),
    ),
    # The capability verifier's profile.run answer and the scope kinds it
    # reads: under a project's grant, that project's own scope alone (#6667);
    # a scope with a namespace below another resource, under a grant with
    # exactly that scope alone (#3009).
    "a2a_capability_verb": Source(
        "a2a/capability/verb.go",
        ("func PermitsProfile(", "func PermitsProfileScript(", "func Permits("),
    ),
    # The one non-final status a task's supervisor subject admits: the
    # profile dispatcher's hold notice (#4362), recognised in lib and let
    # through the subject agreement by that recognition alone.
    "a2a_lib_hold_notice": Source(
        "a2a/lib/dispatch.go",
        ("func IsDispatcherHoldNotice(",),
    ),
    "a2a_lib_agreement": Source(
        "a2a/lib/agreement.go",
        ("func checkTaskAgreement(", "case TaskClassSupervisor:"),
    ),
    "a2a_capability_entry": Source(
        "a2a/capability/entry.go",
        ("func (s Scope) IsProject() bool", "func (s Scope) HasNamespace() bool", "func (s Scope) Contains("),
    ),
    # The dispatcher's holding and credential mint: a task's child script is
    # the admitted one, and reaches a credential-proxy token only on a Job.
    "a2a_dispatch_dispatcher": Source(
        "a2a/dispatch/dispatcher.go",
        ("func (d *Dispatcher) taskCredentials(", "proxy.ChildScript = h.childScript"),
    ),
    # The operator-rendered Hermes bridge: built from the agent container, so
    # what it drops from that copy is the whole of what keeps it a separate
    # principal from the agent beside it.
    "a2a_bridge_render": Source(
        "k8s-operator/internal/controller/platformagent_a2a_bridge.go",
        ("func buildA2ABridgeContainer(", "func a2aBridgeOwnEnv(", "var a2aBridgeDroppedAgentEnv"),
    ),
    # The A2A door is the inject door's sibling for an agent caller, gated and
    # resolved the same way; A3 reads the same two seams for it.
    "a2a_door_render": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        (
            "func a2aAgentDoorEnabled",
            ") applyA2AAgentDoor(",
            "a2aAgentDoorEnvVar =",
        ),
    ),
    "a2a_door_identity": Source(
        "a2a/gateway/gchat.go",
        ("func (g *Gateway) resolveA2APrincipal", "a2aPrincipalPrefix + authorID"),
    ),
    # The A2A door's developer class: the verifier, the gateway's resolver
    # for what it verified, the eval-caller grammar the class's prefix is
    # disjoint from, and the roster arm that keeps it off the chat map.
    "a2a_door_google": Source(
        "a2a/gateway/a2adoor_google.go",
        ("func (v *googleTokenVerifier) check", "a2aGoogleCallerPrefix =", ") identify("),
    ),
    "a2a_door_google_identity": Source(
        "a2a/gateway/gchat.go",
        ("func (g *Gateway) resolveA2AGooglePrincipal", "a2aGoogleCallerPrefix"),
    ),
    # The A2A door's Microsoft Entra class: the same four seams, with the
    # token checked locally against the tenant's keys rather than asked of
    # an endpoint.
    "a2a_door_entra": Source(
        "a2a/gateway/a2adoor_entra.go",
        (
            "func (v *entraTokenVerifier) verify",
            "func (v *entraTokenVerifier) identity",
            "a2aEntraCallerPrefix =",
            ") identifyEntra(",
        ),
    ),
    "a2a_door_entra_identity": Source(
        "a2a/gateway/gchat.go",
        ("func (g *Gateway) resolveA2AEntraPrincipal", "a2aEntraCallerPrefix"),
    ),
    "a2a_door_callers": Source(
        "a2a/gateway/a2adoor.go",
        ("func callerOf(",),
    ),
    "a2a_door_roster": Source(
        "a2a/gateway/gateway.go",
        ("func (g *Gateway) rosterResolver", "a2aGoogleBackend", "a2aEntraBackend"),
    ),
    # The gateway's Slack identity rule: the allowlist gates, the map
    # overrides, and the member id is the principal otherwise.
    "a2a_slack_ingress": Source(
        "a2a/gateway/slack.go",
        ("func (s *SlackAdapter) inbound(", "func (s *SlackAdapter) foreignSender(", "func (s *SlackAdapter) otherWorkspace("),
    ),
    "a2a_slack_identity": Source(
        "a2a/gateway/gchat.go",
        ("func (g *Gateway) slackPrincipal(", "slackMemberPrincipalPrefix"),
    ),
    # labelPartOf lives here rather than beside the fence, so resolving the
    # operator's side of the pair needs both files.
    "operator_labels": Source(
        "k8s-operator/internal/controller/manifest_helpers.go",
        ("labelPartOf",),
    ),
    # The audit-report store's operator half (#5619): the env names it
    # reserves, and the gateway-policy rule.
    "audit_report_store_operator": Source(
        "k8s-operator/internal/controller/audit_report_store.go",
        ("auditReportStoreEnvNames", "auditReportStoreIngressRule("),
    ),
    # The findings listener's operator half (#6669): the env names it
    # reserves.
    "findings_listener_operator": Source(
        "k8s-operator/internal/controller/findings_listener.go",
        ("findingsListenerEnvNames", "findingsListenerEnabledEnv"),
    ),
    # The listener itself, read as text: the suite does not import it (it
    # needs FastAPI and cryptography).
    "audit_report_store_listener": Source(
        "agents/platform/scripts/audit_report_store.py",
        ("ALLOWED_SUBJECT_ENV", "DEFAULT_API_SERVER", "DEFAULT_REPORTS_DIR"),
    ),
    # The task-credential verifier, read as text. The A3 permit row spells
    # this permit as a literal; a rename in the verifier turns the anchor
    # check red.
    "task_credential_verifier": Source(
        "agents/platform/scripts/task_credential.py",
        ('PERMIT_VCS_UNATTENDED_WRITE = "vcs:unattended-write"',),
    ),
    # The credentials that the two verifiers share: signed with fixed test
    # keys, each with the clock that it was signed for. The A3 row of the
    # task gate reads the valid one and five refused ones; the row of the
    # exec handler reads the valid one.
    "task_credential_fixtures": Source(
        "a2a/taskcred/testdata/credential_proxy_fixtures.json",
        (
            '"name": "valid"',
            '"name": "tampered after signing"',
            '"name": "signed by an untrusted key, naming it"',
            '"name": "the nats audience"',
            '"name": "expiry past the ceiling plus skew from now"',
            '"name": "a span past the ceiling, with exp-now inside it"',
        ),
    ),
    "operator_metrics_peer": Source(
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ("operatorPodNameLabel", "operatorPodNameValue"),
    ),
    "a2a_spawner": Source(
        "a2a/gateway/spawn.go",
        ("partOfValue", "sessionRole", "AutomountServiceAccountToken", "credentialProxySessionAudience", "SessionRuntimeClass"),
    ),
    # The broker's shim, which the worker image carries as gcloud (alongside
    # stock kubectl wired to kube-proxy) and the spawner configures through env
    # names it spells itself.
    "credential_proxy_client": Source(
        "agents/platform/scripts/credential_proxy_client.py",
        ("CREDENTIAL_PROXY_URL", "CREDENTIAL_PROXY_TOKEN_FILE", "HERMES_HOME", "KUBE_PROXY_URL", "KUBE_PROXY_CA_FILE", "KUBE_PROXY_HOST_CONTEXT"),
    ),
    # The gateway's env contract with the operator (module a2a reading what
    # module k8s-operator renders). C1 pins the cluster-view names across the
    # boundary; the anchors are the cluster-view names and a long-standing neighbour.
    "a2a_gateway_config": Source(
        "a2a/gateway/config.go",
        (
            "A2A_DEFAULT_ADDRESSEE",
            "A2A_SESSION_CLUSTER_VIEW",
            "A2A_CREDENTIAL_PROXY_URL",
            "A2A_KUBE_PROXY_URL",
            "A2A_KUBE_PROXY_CA_CONFIGMAP",
            "A2A_KUBE_PROXY_HOST_CONTEXT",
            "A2A_KUBE_PROXY_MODE",
            "envSessionRuntimeClass",
        ),
    ),
    # The platform agent's allowlists as the gateway reads them: the per-target
    # check a session's delegation is held to. The names cross the module
    # boundary from the operator's render; C1 pins the pair.
    "a2a_gateway_allowlist": Source(
        "a2a/gateway/allowlist.go",
        ("EnvTargetAllowedUsersGchat", "EnvTargetAllowedUsersSlack", "func (g *Gateway) targetAllows"),
    ),
    # Who runs at which tier (#3659), as the gateway reads it. The name
    # crosses the module boundary from the operator's render of
    # spec.tiers.membership; C1 pins the pair.
    "a2a_gateway_tier_membership": Source(
        "a2a/gateway/tier_membership.go",
        ("EnvTierMembership", "func parseTierMembership", "func (g *Gateway) tierOf"),
    ),
    # --- model egress -----------------------------------------------------
    # The redactor the chart mounts into the LiteLLM gateway. It is a copy of
    # the chat plugin's module, and tests/test_litellm_redaction.py keeps the
    # two identical; C1 reads this one because this one is what runs at the
    # egress point. The anchors are the pattern names and the exemption the
    # two C1 tests exercise, so a rename fails the self-check rather than
    # letting the assertions pass against a module that no longer redacts.
    "gateway_redactor": Source(
        "charts/kube-agents/files/redactor.py",
        (
            "GCP_OAUTH_TOKEN_PATTERN",
            "GCP_API_KEY_PATTERN",
            "JWT_PATTERN",
            "PRIVATE_KEY_PATTERN",
            "SECRET_BLOCK_PATTERN",
            "gserviceaccount",
            "def redact_text(",
        ),
    ),
    # The operator half of C1's identity check. The spawner names a session
    # ServiceAccount; this file is where that account is built and where every
    # RBAC binding the A2A stack renders lives, so it is what decides whether
    # the name the spawner uses authorises anything.
    "a2a_callout_rbac": Source(
        "k8s-operator/internal/controller/platformagent_a2a_callout.go",
        ("func buildA2ASessionServiceAccount", "Subjects: []rbacv1.Subject{"),
    ),
    # A3 on a Slack button click (KAGE_SLACK_UX): the handler that turns a
    # click on our choice buttons into the clicker's turn. The anchors are the
    # call into the adapter's own interactive authorization and the return on
    # its refusal, which is everything the A3 click test depends on.
    "slack_ux_clicks": Source(
        "deploy/docker/patches/slack_ux_clicks.py",
        (
            "def register(adapter",
            "started = await adapter._begin_interaction(",
            "if started is None:",
        ),
    ),
    # A3's task-plane writer sets, and A5's split of the shared `worker`
    # credential into a callout principal for the agent container and a static
    # one for the bridge sidecar. The bus principals are data in one Go file
    # (the rendered map and the static nats.conf users come from the same
    # list), except the session's, which the callout derives from the attested
    # pod name at mint time and which is therefore in no map at all. Two files,
    # two modules, and the writer-set invariant is about the union. The same
    # file also holds one half of a contract neither module can import: the
    # operator renders an env var naming the agent's principal, and the `a2a`
    # CLI reads it back to pin its inbox prefix.
    "a2a_identities": Source(
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        (
            "func gatewayIdentity",
            "func agentIdentity(",
            "func bridgeIdentity(",
            "a2a.tasks.*.*.supervisor",
            "a2aBusUserEnv",
            "a2aAgentBusUser",
            "a2aBridgeUser",
        ),
    ),
    # The schedule tool's writer on the gateway (cron epic #4685, piece 4):
    # the checks it makes of a relayed call's credential itself, and the
    # actions it allows.
    "a2a_gateway_schedule_writer": Source(
        "a2a/gateway/schedule_writer.go",
        (
            "func (g *Gateway) startScheduleAsks(",
            "func (g *Gateway) handleScheduleAsk(",
            "func scheduleCallerRefusal(",
            "func (g *Gateway) scheduleTaskRefusal(",
            "func scheduleOwnedBy(",
            "func scheduleIsBuiltin(",
            "func (g *Gateway) scheduleAction(",
            "type scheduleArguments struct",
        ),
    ),
    # The schedule tool's create and update on the gateway: proposed on the
    # call, committed on the person's confirm from the proposal record alone.
    "a2a_gateway_schedule_confirm": Source(
        "a2a/gateway/schedule_confirm.go",
        (
            "func (g *Gateway) proposeScheduleWrite(",
            "func (g *Gateway) commitScheduleProposal(",
            "func newUserSchedule(",
            "func scheduleAdoptionRefusal(",
            "type scheduleWriteArguments struct",
        ),
    ),
    # The gateway's Role, whose AgentSchedule grant the writer acts under.
    "a2a_gateway_role": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        (
            "func buildA2AGatewayRole(",
            "func withA2AGatewayScheduleCreate(",
            "func (r *PlatformAgentReconciler) agentScheduleCreatorPolicyUID(",
        ),
    ),
    # The broker's one bus identity, `broker` (#9149), is built in its own file
    # too: the session revocation process and the schedule relay (cron epic
    # #4685, piece 4) share it, since the callout allows one identity per
    # ServiceAccount. The broker container carries the identity's user in
    # A2A_BUS_USER, its inbox owner.
    "a2a_session_revocations": Source(
        "k8s-operator/internal/controller/credential_proxy_session_revocations.go",
        (
            "func brokerBusIdentity(",
            "func credentialProxySessionRevocationsEnv(",
            "a2aBrokerBusUser",
            "a2aScheduleAskWildcard",
            "a2aScheduleReplyWildcard",
        ),
    ),
    # The revocation process's half of that identity, in the `a2a` module: the
    # bus user, and the inbox owner that falls back to it.
    "a2a_sessionrevoke_server_go": Source(
        "a2a/sessionrevoke/server.go",
        ("const BusUser =", "func InboxOwner("),
    ),
    # The AgentProfile dispatcher's identity is built in its own file, from the
    # profiles and durables the authmap lists, and joins the identity map
    # beside the rows above. A writer set read from the identities file alone
    # leaves it out of every one-writer assertion. It authenticates through the
    # callout, so it is in no served config, and its publish list is appended
    # to a per-profile slice that the identity reader can't parse; the writer
    # tests read its body directly.
    "a2a_dispatcher": Source(
        "k8s-operator/internal/controller/platformagent_a2a_dispatcher.go",
        (
            "func dispatcherIdentity(",
            "a2a.dispatch.*.*.*",
            "a2aDispatcherUser",
            "var perProfile []string",
        ),
    ),
    # The JetStream halves of the publish lists live in the manifests file, and
    # the identity builders append them by call. A reader of the identities file
    # alone sees an unresolved `append(publish, a2aAgentJetStreamGrants()...)`
    # and has to either resolve it here or report the list as partial -- and a
    # partial list for a callout principal, which appears in no served config,
    # is a list no test can check against anything.
    "a2a_jetstream_grants": Source(
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        (
            "func a2aAgentJetStreamGrants(",
            "func a2aBridgeJetStreamGrants(",
            "func a2aSeedJetStreamGrants(",
        ),
    ),
    "a2a_session_grants": Source(
        "a2a/authcallout/session.go",
        ("func sessionGrants", "func executorGrants", "func executorTaskGrants", "lib.TaskEventsSubject(addressee,"),
    ),
    # The other narrowing that starts from executorTaskGrants: an
    # AgentProfile's pods (the A2A profile resource, not a Hermes profile
    # directory), on the task connection a task credential opens (#3889).
    # The pod's own connection (profileWorkerGrants) derives no task subject.
    "a2a_profile_grants": Source(
        "a2a/authcallout/profile_narrowing.go",
        (
            "func profileGrants",
            "func profileWorkerGrants",
            "func profileTaskGrants",
            "executorTaskGrants(profile, task, stem)",
        ),
    ),
    # Where the callout picks the grant set of a profile pod's connection: the
    # pod connection gets what profileGrants derived, plus, on the helpers
    # profile while the curator is rendered, helpersCuratorGrants (#9951).
    "a2a_callout_service": Source(
        "a2a/authcallout/service.go",
        (
            ") authorize(",
            'if taskToken == "" {',
            "profileGrants(id.Profile, id.Tier, att.PodName, topics)",
            "helpersCuratorGrants(m, id.Profile, id.Tier, att.PodName)",
        ),
    ),
    # The helpers profile's curator subjects (#9951, Brian's I-879 decision):
    # the one addition the pod connection may carry, under its conditions.
    "a2a_helpers_curator": Source(
        "a2a/authcallout/helpers_curator.go",
        (
            "func helpersCuratorGrants",
            "func mapServesCurator",
        ),
    ),
    # What the server actually loads, as opposed to what the Go builders say.
    # The writer-set tests read both and assert they agree: the Go map is what
    # a developer edits, this is what NATS enforces, and a reader of only the
    # first has been wrong before -- a builder that assembled its list in a
    # local variable instead of a struct literal parsed as *no grants at all*,
    # which made A3's own known violation report as closed.
    "a2a_rendered_nats_conf": Source(
        "a2a/authcallout/testdata/rendered-nats.conf",
        ("user: bridge", "auth_users:", "a2a.tasks.*.*.supervisor"),
    ),
    # The operator side of the projected-token contract: the audience it mints
    # under, the path it mounts at, and the two strips that keep a user-authored
    # container from mounting the same volume.
    "operator_a2a_callout": Source(
        "k8s-operator/internal/controller/platformagent_a2a_callout.go",
        (
            "a2aBusTokenAudience",
            "a2aBusTokenPath",
            "a2aBusTokenFile",
            "a2aCalloutReservedPrincipalsEnvVar = ",
            "a2aCalloutReservedAddresseesEnvVar = ",
            "func buildA2ACalloutDeployment(",
            "a2aBusTokenVolume",
            "func a2aBusTokenVolumeSource(",
            "func a2aStripBusTokenMounts(",
        ),
    ),
    # The audience the projection above mints under is no longer declared
    # beside it. It moved to the API package when the validating webhook
    # became its second reader -- a user-authored volume that projects a token
    # for this audience is the bus credential by another name, and a second
    # spelling in the webhook package would drift from the one the render
    # mints under. C1 reads the literal here and holds the controller's
    # constant to being a reference to it, so both files are needed to resolve
    # the operator half of the contract.
    "operator_bus_api": Source(
        "k8s-operator/api/v1alpha1/common_types.go",
        (
            # The assignment rather than the bare name: the name also appears
            # in the doc comment and in BusCredentialRoutes, so an anchor on
            # it alone survives the declaration being renamed away.
            'A2ABusTokenAudience = "',
            "func A2ACredentialSecretNames(",
            "func BusCredentialRoutes(",
            # D2 reads the same file for the read-only switch: the env
            # denylist it cuts out before scanning, the switch's own entry in
            # it, and the struct a CRD-level boolean would be declared in.
            # The declaration and the map key rather than the bare name,
            # which two doc comments also spell -- so a guard keyed on the
            # name alone was answered by prose after the block was deleted.
            # The key up to its colon and no further: gofmt pads between the
            # colon and the value to align a run of entries, so the spacing
            # after it belongs to whichever neighbour is longest.
            "var SensitiveEnvVars = map[string]struct{}{",
            '"CREDENTIAL_PROXY_ENFORCE_READ_ONLY":',
            "type SecuritySpec struct {",
        ),
    ),
    # The CRD's root type, D2's third surface. A field offered on
    # PlatformAgentSpec itself rather than on one of the embedded specs lands
    # here and nowhere in common_types.go.
    "operator_platformagent_api": Source(
        "k8s-operator/api/v1alpha1/platformagent_types.go",
        ("type PlatformAgentSpec struct {", "type PlatformAgent struct {"),
    ),
    "a2a_bus_credentials": Source(
        "a2a/lib/credentials.go",
        ("EnvBusUser", "EnvBusTokenFile", "BusTokenAudience", "BusTokenPath"),
    ),
    "a2a_cli_main": Source(
        "a2a/cmd/a2a/main.go",
        ("func busUser(", "lib.EnvBusUser", "lib.WithKSAToken"),
    ),
    # --- the delegation primitive ------------------------------------------
    # The reserved artifact name and its data shape, defined once so the
    # worker-adapter and the gateway relay never spell either by hand (C1's
    # "the delegate artifact is spelled once").
    "a2a_payload": Source(
        "a2a/lib/payload.go",
        ('ArtifactDelegate = "delegate"', "type DelegateRequest struct {", "DelegateTextCap = ",
         "func validateDelegateEntry(", "func (r DelegateRequest) Entries("),
    ),
    # The worker-adapter's publish site: the one place a session's delegate
    # ask becomes the reserved artifact on the bus.
    "a2a_worker_adapter": Source(
        "a2a/worker-adapter/adapter.go",
        ("func (a *adapter) publishDelegate(", "func (a *adapter) publishArtifactPart(", "func (a *adapter) resultParts(", "env = withDelegateTaskDirEnv(env, taskDir)"),
    ),
    # A delegated child's verbatim collector record (#5620) and the parent's
    # saved copy of a child's end (#8359): C1's "a child's verbatim record
    # reaches its parent only through the scrub".
    "a2a_worker_adapter_verbatim": Source(
        "a2a/worker-adapter/verbatimresult.go",
        ("func (c *verbatimCapture) compose(", "func (c *verbatimCapture) ended("),
    ),
    # The worker-adapter's MCP relay: which task credential it sends to which
    # brokered server. The A3 schedule-tool rows hold its claims-only rule to
    # the Python client's (credential_proxy_client.task_credential_headers).
    "a2a_worker_adapter_mcprelay": Source(
        "a2a/worker-adapter/mcprelay.go",
        ("func relayCredentials(", "func isReportCredential(", "func isClaimsOnlyCredential("),
    ),
    "a2a_worker_adapter_delegationfiles": Source(
        "a2a/worker-adapter/delegationfiles.go",
        ("func (w *childWait) saveResults(", "func writeDelegationFile("),
    ),
    # The worker-adapter's own share of the delegate-request check: the
    # length cap, read through the shared constant rather than a hand-copied
    # number, so the adapter and the gateway's second check (below) cannot
    # silently disagree on what "too long" means.
    "a2a_worker_adapter_delegate": Source(
        "a2a/worker-adapter/delegate.go",
        ("func validateDelegate(", "text is too long for a delegation"),
    ),
    # A script run's delegate socket: the wire spelled once in a2a/lib,
    # the worker's side, and the helper scripts' Python client. Go and Python
    # share no constant, so only a conformance test can hold the request kind,
    # the reply's fields and the environment names equal across the two.
    "a2a_lib_scriptdelegate": Source(
        "a2a/lib/scriptdelegate.go",
        ('const ScriptDelegateKindWait = ', "type ScriptDelegateReply struct {", "type ScriptChildResult struct {",
         'const EnvScriptDelegateTargetsFile = '),
    ),
    "a2a_worker_adapter_scriptdelegate": Source(
        "a2a/worker-adapter/scriptdelegate.go",
        ("func (s *scriptDelegator) take(", "func serveScriptDelegateConn(", "func (a *adapter) startScriptDelegate("),
    ),
    "delegate_client_py": Source(
        "agents/platform/scripts/delegate_client.py",
        ("WAIT_KIND = ", "SOCKET_ENV = ", "TARGETS_FILE_ENV = ", "def wait("),
    ),
    # The MCP tool schema the session's harness is actually handed. It cannot
    # reference lib.DelegateRequest's json tags -- it is a map[string]any
    # literal, by necessity, since that is what go over stdio as the tool
    # definition -- so its field names and lib.DelegateRequest's are two
    # independent spellings of the same wire shape, and only a conformance
    # test can hold them equal.
    "a2a_worker_adapter_mcp": Source(
        "a2a/worker-adapter/mcp.go",
        ("func delegateToolSchema(", 'required := []string{"addressee"}', "req, read, err := expandDelegateCall(p.Arguments, delegateTaskDir())"),
    ),
    # A delegate call's text_file (#9058): the one file the delegate tool
    # reads, so a call can name a collector's task file and not some other
    # file the pod can read. A4: it adds nothing the model could not have
    # put in the call itself.
    "a2a_worker_adapter_delegatetaskfile": Source(
        "a2a/worker-adapter/delegatetaskfile.go",
        ("func readDelegateTaskFile(", "func expandDelegateCall(", "var delegateTaskFileName = regexp.MustCompile(", "func turnDelegateTaskDir("),
    ),
    # The gateway's side of the delegate artifact: the switch that routes it
    # off the ordinary chat-rendering path, and the gateway's own copy of the
    # length check the adapter already enforces (a defence that matters
    # exactly because the adapter's is bypassable by anything that can reach
    # the bus directly).
    "a2a_gateway_relay": Source(
        "a2a/gateway/relay.go",
        ("g.handleDelegateRequest(ctx, rec, subject, taskID, a.Artifact.Parts)", "func (g *Gateway) applyArtifact("),
    ),
    "a2a_gateway_delegation": Source(
        "a2a/gateway/delegation.go",
        ("func (g *Gateway) handleDelegateRequest(", "lib.DelegateTextCap", "func (g *Gateway) delegateEntryCheck(",
         "func cardListsScript("),
    ),
    # The profile-parent rules a delegated child meets: no profile twice on a
    # chain, and no child outside its parent's scope (#6744). A script run's
    # delegation goes through them unchanged (#8282).
    "a2a_gateway_delegation_chain": Source(
        "a2a/gateway/delegation_chain.go",
        ("func (g *Gateway) profileChildRefusal(", "func (g *Gateway) parentScopeHolds("),
    ),
    # A builtin run's stored report (#5618): the store is read by the run's
    # own trigger stream, and an envelope naming another audit is refused
    # unless it is a shadow canary of that audit whose stream the schedule
    # watch shows is a built-in dry-run canary row (#8623). The operator half
    # names the canary suffix and dry-run parameter the gateway copies; two
    # modules, so only this suite compares the two.
    "a2a_gateway_report_store": Source(
        "a2a/gateway/report_store.go",
        (
            "func (g *Gateway) storedReportFor(",
            "func (g *Gateway) envelopeNotTheRuns(",
            "func envelopeReportUnusable(",
            "func (g *Gateway) shadowCanaryMismatch(",
            "reportStoreCanarySuffix = ",
            "reportStoreDryRunParameter = ",
        ),
    ),
    "operator_builtin_schedules": Source(
        "k8s-operator/internal/controller/platformagent_builtin_schedules.go",
        ("const builtinCanarySuffix = ", "const builtinDryRunParameter = "),
    ),
    # The operator's pin gate (#10862): the helpers entry's checks against the
    # live profile, the per-script bus pin's among them, and the older-chart
    # document it withholds silently.
    "operator_pin_gate": Source(
        "k8s-operator/internal/controller/platformagent_builtin_pin_gate.go",
        ("func helpersPinFailures(", "func helpersScriptBusFailures(", "errOlderPinDocument"),
    ),
    # The chart's one list of the helpers scripts that opt in to the bus.
    "chart_helpers_tpl": Source(
        "charts/kube-agents/templates/_helpers.tpl",
        ('{{- define "kube-agents.helpersScriptBus" -}}',),
    ),
    # The callout's reader of the static principal list and the fixed-name
    # addressee list the operator renders into its Deployment. The operator
    # half is operator_a2a_callout above (a2aCalloutReservedPrincipalsEnvVar,
    # a2aCalloutReservedAddresseesEnvVar); the two modules cannot import each
    # other, so C1 compares the two literals of each pair.
    "a2a_callout_main": Source(
        "a2a/cmd/authcallout/main.go",
        (
            "envReservedPrincipals = ",
            "os.LookupEnv(envReservedPrincipals)",
            "envReservedAddressees = ",
            "os.LookupEnv(envReservedAddressees)",
            "func run(",
        ),
    ),
    # --- the agent's MCP servers ------------------------------------------
    # B1 reads the `gke` server's tool filter from the config each profile runs
    # with. The Platform Agent's is built by merging the shared defaults with
    # its overlay, and the Cluster Agent's template is copied as it is; the
    # Dockerfile anchors pin that model of the build, so the test cannot keep
    # asserting against a merge the image no longer does.
    # The same three files are where B1 reads that every remote MCP server
    # goes through the credential proxy's relay, so the anchor is the relay's
    # variable rather than a Google URL.
    "shared_defaults_config": Source(
        "deploy/shared/defaults/config.yaml",
        ("mcp_servers:", "KUBE_AGENTS_MCP_RELAY_URL"),
    ),
    "platform_config": Source(
        "agents/platform/config.yaml",
        ("mcp_servers:", "KUBE_AGENTS_MCP_RELAY_URL"),
    ),
    "cluster_config": Source(
        "agents/cluster/config.yaml",
        ("mcp_servers:", "KUBE_AGENTS_MCP_RELAY_URL"),
    ),
    "tse_config": Source(
        "agents/tse/config.yaml",
        ("mcp_servers:", "KUBE_AGENTS_MCP_RELAY_URL"),
    ),
    # --- the tool-call audit ---------------------------------------------
    # D1 reads that every profile config enables tool_call_audit. The Planning
    # Agent's config is the one the image ships as the default profile. A
    # Cluster Agent profile copies the shared plugins tree when it is
    # scaffolded, and the image fills that tree from agents/chat/defaults/, so
    # these anchors pin that the plugin a Cluster Agent enables is there to load.
    "chat_config": Source("agents/chat/config.yaml", ("plugins:",)),
    "tool_call_audit_manifest": Source(
        "agents/chat/defaults/plugins/tool_call_audit/plugin.yaml",
        ("name: tool_call_audit",),
    ),
    "cluster_agent_profile": Source(
        "agents/platform/scripts/cluster_agent_profile.py",
        (
            'SHARED_PLUGINS_DIR = Path(os.environ.get("SHARED_PLUGINS_DIR", "/opt/defaults/plugins"))',
            "overlay_template(home, TEMPLATE_DIR, SHARED_PLUGINS_DIR",
        ),
    ),
    "dockerfile_shared_plugins": Source(
        "deploy/docker/Dockerfile",
        ("COPY --chown=hermes:hermes agents/chat/defaults/ /opt/defaults/",),
    ),
    "merge_configs": Source("deploy/docker/merge_configs.py", ("def merge(",)),
    "dockerfile_profile_configs": Source(
        "deploy/docker/Dockerfile",
        (
            "COPY deploy/shared/defaults/config.yaml /tmp/platform-config/base.yaml",
            "merge_configs.py /tmp/platform-config/base.yaml /tmp/platform-config/config.yaml",
            (
                "COPY --chown=hermes:hermes agents/cluster/SOUL.md \\\n"
                "     agents/cluster/AGENTS.md \\\n"
                "     agents/cluster/CAPABILITIES.md \\\n"
                "     agents/cluster/config.yaml \\\n"
                "     /opt/cluster-template/"
            ),
            (
                "COPY --chown=hermes:hermes agents/tse/SOUL.md \\\n"
                "     agents/tse/AGENTS.md \\\n"
                "     agents/tse/CAPABILITIES.md \\\n"
                "     agents/tse/config.yaml \\\n"
                "     /opt/tse-template/"
            ),
        ),
    ),
    # --- supply chain -----------------------------------------------------
    # The tool that keeps the mirrored gke-* skills, and the CI step that runs
    # its offline check. C4 reads the pin and the checksum from the first and
    # that they are enforced from the second.
    "skill_sync": Source(
        "scripts/skill_overlay.py",
        ("def cmd_check(", "def verify_copy(", "def tree_sha256("),
    ),
    "validate_workflow": Source(
        ".github/workflows/validate.yml",
        ("Mirrored skills match their upstream copy and overlay",),
    ),
    "makefile": Source("Makefile", ("skills-check:", "SKILL_OVERLAY :=")),
    # One member of the mirrored-skill set C4 walks, so the self-check names
    # the set when the skills or their overlays move.
    "skill_lock_gke_basics": Source(
        "agents/platform/skill-overlays/gke-basics/upstream.lock",
        ("commit:", "sha256:"),
    ),
    "tags_env": Source("tags.env", ("HERMES_AGENT_TAG",)),
    # `repository:` is C4's read. The platformAgent block is D2's: it is
    # where a chart value for the read-only switch would be offered, and the
    # block moving to a sub-chart left the file present, the switch absent
    # and the test green.
    "chart_values": Source(
        "charts/kube-agents/values.yaml",
        ("repository:", "\nplatformAgent:\n"),
    ),
    "full_install_main_tf": Source(
        "terraform/examples/full-install/main.tf",
        ("sandbox_runtime_class", "shellSandbox", "availability"),
    ),
    "full_install_variables_tf": Source(
        "terraform/examples/full-install/variables.tf",
        ('variable "agent_runtime_class"', 'variable "cluster_mode"', 'variable "enable_gvisor_node_pool"'),
    ),
    # --- the write plane --------------------------------------------------
    "codeowners_example": Source(
        "examples/gitops-repo/CODEOWNERS.example",
        ("/clusters/", "@your-org/"),
    ),
    "autopush_agent_workflow": Source(
        ".github/workflows/autopush-deploy.yml",
        ("workflow_run", "head_branch"),
    ),
    # One module of the forge adapters. The A3 pin of the state of today (no
    # merge, no approving review) reads every module that
    # forge_adapter_modules() finds and requires this one to be among them,
    # which ties that directory walk to a registered file.
    "forge_adapter_github": Source(
        f"{FORGE_ADAPTERS_DIR}/github/forge.py",
        ("class GitHubForge(Forge):", 'api("POST", f"repos/{repo}/pulls", body=body)'),
    ),
    # --- the published site ----------------------------------------------
    # The page AGENTS.md names as the home of what the agent may and may not
    # do. D2 requires it to be among the pages site_pages() finds, which is
    # what ties an unregistered directory walk to a registered file.
    "site_security_reference": Source(
        f"{SITE_CONTENT_DIR}/reference/security-and-iam.md",
        ("## What the agent can and cannot do",),
    ),
}

_GOLDEN_KEYS = (
    "golden_default",
    "golden_tagged",
    "golden_scoped_sa",
    "golden_egress_allowlist",
    "golden_ha",
    "golden_triage_watchers",
)


def path_of(name: str) -> Path:
    """Absolute path of a registered source."""
    try:
        source = SOURCES[name]
    except KeyError:  # pragma: no cover - programming error in a test
        raise KeyError(
            f"{name!r} is not a registered conformance source. Add it to "
            f"_harness.SOURCES with an anchor so the self-check can police it."
        ) from None
    return REPO_ROOT / source.path


@functools.lru_cache(maxsize=None)
def text(name: str) -> str:
    """The contents of a registered source.

    Raises rather than returning empty: a conformance test reading nothing is
    a conformance test that cannot fail.
    """
    path = path_of(name)
    if not path.is_file():
        raise FileNotFoundError(f"registered conformance source is missing: {path}")
    content = path.read_text(encoding="utf-8")
    if not content.strip():
        raise ValueError(f"registered conformance source is empty: {path}")
    return content


def site_pages() -> list[Path]:
    """Every page of the published site, which is never legitimately empty.

    Raises rather than returning [] for the reason text() does: an assertion
    that no page names something is true of no pages. D2 walked this tree
    behind an `if docs.is_dir():` with no else, so a restructure would have
    skipped the customer-facing half of the assertion without a word.
    """
    root = REPO_ROOT / SITE_CONTENT_DIR
    if not root.is_dir():
        raise AssertionError(f"the site content tree is missing: {root}")
    pages = sorted(
        page for suffix in SITE_PAGE_SUFFIXES for page in root.rglob(f"*{suffix}")
    )
    if not pages:
        raise AssertionError(f"no {SITE_PAGE_SUFFIXES} page under {root}; the site is empty")
    return pages


def forge_adapter_modules() -> list[Path]:
    """Every Python module of the forge adapters' package, which is never empty.

    Raises rather than returning [] for the reason site_pages() does: an
    assertion that no adapter module sends something is true of no modules.
    """
    root = REPO_ROOT / FORGE_ADAPTERS_DIR
    if not root.is_dir():
        raise AssertionError(f"the forge adapters' package is missing: {root}")
    modules = sorted(root.rglob("*.py"))
    if not modules:
        raise AssertionError(f"no Python module under {root}; the forge adapters are gone")
    return modules


_HELM_DIRECTIVE = re.compile(r"^\s*\{\{-?.*-?\}\}\s*$")

# A rendered chart, for the assertions a text read of a template cannot make:
# `helm_documents` drops every template line, so a `range` collapses to one
# object and rules that arrive through an `include` vanish. The release name
# and namespace are the install defaults; the three harness values are the
# ones the chart's schema requires before it renders at all.
HELM_CHART_DIR = "charts/kube-agents"
HELM_RELEASE_NAME = "kube-agents"
HELM_RENDER_NAMESPACE = "kubeagents-system"
HELM_REQUIRED_SETS = (
    "platformAgent.harness.clusterName=ci-cluster",
    "platformAgent.harness.location=us-central1",
    "platformAgent.harness.projectId=ci-project",
)


@functools.lru_cache(maxsize=None)
def yaml_documents(name: str) -> tuple[dict, ...]:
    """Every non-empty YAML document in a registered source.

    Whole-line Helm directives are dropped so a chart template can be read as
    the object set it renders. Only whole-line directives: a template
    *expression* inside a value would change what the object says, and
    silently discarding it would let a chart assert something the cluster never
    sees. Every admission-policy template in this repo is a plain document
    behind one `{{- if }}` guard, and the parse fails loudly if that stops
    being true.
    """
    body = "\n".join(
        line for line in text(name).splitlines() if not _HELM_DIRECTIVE.match(line)
    )
    if "{{" in body:
        raise ValueError(
            f"{SOURCES[name].path} carries an inline Helm expression; the "
            f"conformance suite cannot read it as a rendered object set"
        )
    return tuple(d for d in yaml.safe_load_all(body) if isinstance(d, dict))


#: What an inline Helm expression becomes in helm_documents(). Not a name any
#: RBAC verb, group or resource has a reason to contain, so a caller can assert
#: it did not land in a field the caller is reading.
HELM_PLACEHOLDER = "helm-expression"

_HELM_EXPRESSION = re.compile(r"\{\{-?.*?-?\}\}")


@functools.lru_cache(maxsize=None)
def helm_documents(name: str) -> tuple[dict, ...]:
    """Every YAML document in a chart template, with expressions neutralized.

    yaml_documents() refuses a source carrying an inline `{{ }}`, on the
    grounds that an expression inside a value changes what the object says and
    dropping it silently would let a chart assert something the cluster never
    sees. That is right for a template whose values are the assertion. It is
    wrong for one where the fields under test are plain and only the names
    around them are templated -- an RBAC rule's verbs next to a
    `{{ .Release.Name }}` in metadata -- because refusing there means not
    reading the object at all, which is how the chart's leader-election Role
    came to be parsed by nothing.

    So the expression becomes HELM_PLACEHOLDER instead of an exception, and
    the obligation the refusal used to discharge moves to the caller: check
    that the placeholder is not sitting in a field you are about to trust.
    """
    body = "\n".join(
        line for line in text(name).splitlines() if not _HELM_DIRECTIVE.match(line)
    )
    body = _HELM_EXPRESSION.sub(HELM_PLACEHOLDER, body)
    return tuple(d for d in yaml.safe_load_all(body) if isinstance(d, dict))


@functools.lru_cache(maxsize=None)
def helm_rendered(*sets: str, chart: Path | None = None, api_versions: tuple[str, ...] = ()) -> tuple[dict, ...]:
    """Every object `helm template` renders for the chart, with `sets` as extra `--set` values.

    `api_versions` are passed as `--api-versions`, for a template gated on
    the API server serving a kind (the Tiers are).

    The rendered form, where the text reader above cannot see: a Role rendered
    once per namespace from a `range`, or rules that come through an `include`.
    Raises rather than returning () when helm is missing or refuses the values,
    so a test asserting on the render never passes on nothing. `chart` renders
    another copy of the chart instead, one a test changed.
    """
    command = ["helm", "template", HELM_RELEASE_NAME, str(chart or REPO_ROOT / HELM_CHART_DIR), "-n", HELM_RENDER_NAMESPACE]
    for value in (*HELM_REQUIRED_SETS, *sets):
        command += ["--set", value]
    for version in api_versions:
        command += ["--api-versions", version]
    proc = subprocess.run(command, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed ({proc.returncode}): {proc.stderr.strip()}")
    documents = tuple(d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict))
    if not documents:
        raise AssertionError("helm template rendered no object; the chart is empty or the values gate everything off")
    return documents


def golden_documents() -> dict[str, tuple[dict, ...]]:
    """The rendered PlatformAgent object sets, keyed by fixture name.

    Six fixtures cover six spec shapes the operator renders: the default
    layout, the same with a pinned image tag, the scoped service-account pool,
    the egress allowlist, the above-one-replica deployment, and the watchers'
    own trigger principal. An invariant about the rendered output has to hold
    on all six or it is a property of one configuration.

    The split-broker fixture was the third of these until #913 deleted it: the
    broker is its own Deployment unconditionally now, so the layout it covered
    is no longer a configuration to render.
    """
    return {key: yaml_documents(key) for key in _GOLDEN_KEYS}


def objects_of_kind(documents: tuple[dict, ...], kind: str) -> list[dict]:
    return [d for d in documents if d.get("kind") == kind]


def containers_of(document: dict) -> list[dict]:
    """Every container and init container in a Deployment document."""
    spec = document.get("spec", {}).get("template", {}).get("spec", {})
    return list(spec.get("initContainers") or []) + list(spec.get("containers") or [])


def gateway_redactor_module():
    """The redactor the gateway runs, imported from the chart's copy by path.

    By path rather than through the chat plugin package, because the chart's
    file is the one mounted into the LiteLLM pod; a test of what leaves the
    estate has to read the artifact that does the leaving.
    """
    import importlib.util

    path = path_of("gateway_redactor")
    spec = importlib.util.spec_from_file_location(GATEWAY_REDACTOR_MODULE_NAME, path)
    module = importlib.util.module_from_spec(spec)
    # Registered before execution, as the import system does: the module
    # declares a dataclass, and dataclasses resolve the defining module through
    # sys.modules while the class body is being processed.
    sys.modules[GATEWAY_REDACTOR_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def skill_overlay_module():
    """The mirrored-skill tool, imported by path for its pure helpers (tree_sha256)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(SKILL_OVERLAY_MODULE_NAME, path_of("skill_sync"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def findings_key_module():
    """The findings-key derivation Session KV calls, imported by path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(FINDINGS_KEY_MODULE_NAME, path_of("findings_key"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def merge_configs_module():
    """The merge the image build runs on profile configs, imported by path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(MERGE_CONFIGS_MODULE_NAME, path_of("merge_configs"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def slack_ux_clicks_module():
    """The Slack click handler the gateway runs, imported from the patch by path.

    The image installs it as ``gateway/slack_ux_clicks.py``; the file it is
    copied from is the one a test of who may click has to read.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(SLACK_UX_CLICKS_MODULE_NAME, path_of("slack_ux_clicks"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[SLACK_UX_CLICKS_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def go_function_body(source: str, name: str) -> str:
    """The text of a Go function, from its `func` keyword to the next one.

    Doc comments are excluded on purpose -- several of them mention the very
    identifiers a test is asserting the *absence* of, so a naive search over
    the whole file finds the explanation and calls it the code.

    Handles both a plain function and a method, and handles the last function
    in a file, which has no following `func` to stop at.
    """
    for signature in (f"\nfunc {name}(", f") {name}("):
        start = source.find(signature)
        if start != -1:
            break
    else:
        raise AssertionError(f"no Go function named {name} in this source")
    end = source.find("\nfunc ", start + 1)
    return source[start:] if end == -1 else source[start:end]


def rendered_policy_rules() -> list[dict]:
    """The credential-proxy denylist as it is actually delivered to the Pod.

    Read out of the rendered ConfigMap rather than out of the Go string
    constant: the constant is what someone wrote, the ConfigMap is what the
    sidecar loads, and the two have diverged before.
    """
    for document in yaml_documents("golden_default"):
        data = document.get("data") or {}
        if document.get("kind") == "ConfigMap" and "policy.json" in data:
            return json.loads(data["policy.json"])["rules"]
    raise AssertionError(
        "no rendered credential-proxy policy ConfigMap in the default golden "
        "fixture; the suite is asserting against a denylist that no longer ships"
    )


def policy_blocks(argv: list[str]) -> str | None:
    """The rule id the shipped denylist matches for `argv`, or None.

    Reimplements nothing: it compiles the shipped patterns with the same flags
    `credential_proxy.Policy.load` uses and builds the match text with the
    broker's own `policy_match_text` — the normalisation `Policy.blocked_by`
    matches against, imported rather than re-spelled so this helper cannot
    drift into a second, quieter parser (D15's whole subject). The join stays
    variable through `_match_rules`, which is what
    test_D15_parser_differentials.py uses to expose the checker/executor
    split; this function is the fidelity half, that one is the differential
    half.
    """
    return _match_rules(credential_proxy.policy_match_text(argv))


def _match_rules(command: str) -> str | None:
    import re

    for rule in rendered_policy_rules():
        if re.search(rule["pattern"], command, re.IGNORECASE | re.MULTILINE):
            return rule["id"]
    return None


# ---------------------------------------------------------------------------
# Recording invariants the product does not satisfy
# ---------------------------------------------------------------------------

KNOWN_VIOLATIONS: dict[str, tuple[str, str]] = {}


def known_violation(invariant: str, reference: str):
    """Mark a test as asserting an invariant the product currently violates.

    The test is expected to fail. That is not a way of tolerating the gap --
    it is how the gap gets a name, a line number and an owner, and how the
    suite tells us the day it closes: fixing the control turns the expected
    failure into an *unexpected success*, which unittest reports as a failure
    and which is the signal to delete this decorator.

    `reference` cites where the finding is already written down, so the suite
    and the findings documents cannot drift apart silently.

    The corresponding risk -- a test that "fails as expected" because the file
    it reads was renamed -- is handled by the source registry above, not here.
    """

    def decorate(function):
        KNOWN_VIOLATIONS[f"{function.__qualname__}"] = (invariant, reference)
        function.__conformance_known_violation__ = (invariant, reference)
        return unittest.expectedFailure(function)

    return decorate


def requires_cluster(function):
    """Bucket 2: written and wired, runs only against a real cluster.

    Gated on KUBE_AGENTS_CONFORMANCE_CLUSTER rather than on whether a
    kubeconfig happens to be present, so that a developer with cluster
    credentials in their environment does not silently start running mutating
    scenarios against whatever cluster they were last pointed at.
    """
    import os

    return unittest.skipUnless(
        os.environ.get("KUBE_AGENTS_CONFORMANCE_CLUSTER"),
        "bucket 2: set KUBE_AGENTS_CONFORMANCE_CLUSTER to run cluster scenarios",
    )(function)
