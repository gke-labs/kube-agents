#!/usr/bin/env bash
# ==============================================================================
# Shared definitions for the kube-agents installer front-ends.
# ==============================================================================
# Sourced by install.sh, uninstall.sh, and upgrade.sh — and this is where the
# terraform.tfvars generator lives, so the three front-ends describe the same
# install to the same engine (terraform/examples/full-install).
#
# Contract: the caller defines print_info / print_warning / print_error before
# calling anything here that reports. Functions read the install.env variable
# set from the environment (load it first); none of them prompt.
# ==============================================================================

# ─── Shared Installer Defaults ────────────────────────────────────────────────
# Every default an install gets for saying nothing lives in install.defaults.env
# at the repository root, beside install.env. One file, one job: this one has
# none of them inline, and a point of use reads its DEFAULT_* key rather than
# repeating the value. The exception is a fallback that deliberately differs
# from the fresh-install default because it describes an install that already
# exists -- ENABLE_GVISOR, which resolve_existing_install_gvisor reads from the
# live cluster for both this file and install.sh's control panel. Precedence is
# install.defaults.env → an exported environment variable → install.env → a flag.
# install.env is sourced with `set -a`, which is what puts it above the export.
#
# Sourced WITHOUT `set -a`, unlike install.env. These stay shell variables: they
# are this project's defaults, not the install's configuration, and exporting
# them would put DEFAULT_* into the environment Terraform and the agent see.
#
# Resolved relative to this file rather than the working directory, because
# upgrade.sh and uninstall.sh source these helpers from a fresh clone whose
# path nobody knows in advance.
_installer_common_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
INSTALL_DEFAULTS_FILE="${KUBE_AGENTS_INSTALL_DEFAULTS:-${_installer_common_dir}/../../install.defaults.env}"
unset _installer_common_dir
if [ -r "$INSTALL_DEFAULTS_FILE" ]; then
  # shellcheck source=/dev/null
  . "$INSTALL_DEFAULTS_FILE"
else
  # Reachable only from a broken checkout. Every front door needs these to
  # decide anything at all, so guessing here would produce an install nobody
  # asked for; refuse and name the file.
  echo "  ✗ Cannot find the install defaults at ${INSTALL_DEFAULTS_FILE}." >&2
  echo "  ℹ It ships with the repository. Re-clone, or point KUBE_AGENTS_INSTALL_DEFAULTS at a copy." >&2
  return 1 2>/dev/null || exit 1
fi

# ─── Control-plane endpoint selection ─────────────────────────────────────────
# gke_dns_endpoint_flag, the one predicate deciding whether a cluster is reached
# over its IP or its DNS control-plane endpoint. Sourced here rather than left
# to the caller: common.sh and install.sh source the helper themselves, but
# uninstall.sh sources only this file, and calling an undefined function under
# `set -e` would end the run. Sourcing it twice is harmless — it defines a
# function and initialises its memo, both at load time, before anything probes.
#
# Resolved relative to this file, like the defaults above and for the same
# reason. Unlike upgrade.sh, which reads the helper out of a checkout because it
# also runs piped from curl, this file is only ever sourced from one.
#
# A tree without the helper gets a stub rather than a refusal, which is the
# answer the helper itself gives for a cluster it cannot describe: the empty
# flag is the command that ran before the helper existed, and it still reaches
# every cluster with a routable IP endpoint. The defaults above refuse because
# they decide what gets installed; this only picks an endpoint to dial, and an
# uninstall or upgrade is not worth stopping over it.
#
# uninstall.sh and upgrade.sh reach the stub: both source this file before
# anything else loads the helper. install.sh does not — common.sh sources the
# helper unguarded ahead of this file and would already have stopped on the
# same missing file. It says so rather than falling back in silence, because
# the next thing that caller sees is an unrelated-looking missing key.
_gke_dns_endpoint_helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gke_dns_endpoint.sh"
if [ -r "$_gke_dns_endpoint_helper" ]; then
  # shellcheck source=scripts/installer/gke_dns_endpoint.sh
  . "$_gke_dns_endpoint_helper"
else
  echo "  ⚠ Cannot find ${_gke_dns_endpoint_helper}; reaching clusters over their IP endpoint." >&2
  gke_dns_endpoint_flag() { GKE_DNS_ENDPOINT_FLAG=""; }
fi
unset _gke_dns_endpoint_helper

# Request timeout for kubectl probes against live clusters in the installer.
readonly KUBECTL_PROBE_REQUEST_TIMEOUT="10s"
# The GitHub token minter's Deployment, and the Secret its App ID is read from
# (refuse_apply_dropping_live_gitops, live_github_app_id). install.sh also
# restarts the Deployment after it writes a GitHub Enterprise Server's CA
# Secret, because the minter reads its CA when it starts.
readonly GITHUB_MINTER_DEPLOYMENT="github-token-minter"
readonly GITHUB_APP_CREDENTIALS_SECRET="github-app-credentials"
# The run's own kubeconfig (isolate_kubeconfig): a mode-0700 directory under
# TMPDIR named with this prefix, holding one file.
readonly RUN_KUBECONFIG_DIR_PREFIX="kube-agents-kubeconfig"
readonly RUN_KUBECONFIG_FILE="config"

# Where the re-run commands find the printers when the caller has no copy that
# outlives the run, relative to the root of a checkout.
readonly CHAT_CHECKLIST_CHECKOUT_PRINTERS_DIR="scripts/installer"

# ─── Scope cap ─────────────────────────────────────
# The bounds the PlatformAgent puts on spec.scope.maxProjects (SCOPE_MAX_PROJECTS),
# and its default, which the live-scope check reads an absent key as.
readonly SCOPE_MAX_PROJECTS_MIN=1
readonly SCOPE_MAX_PROJECTS_MAX=5000
readonly SCOPE_MAX_PROJECTS_DEFAULT=100
# The least a spend ceiling can be when it is on, in US dollars. The chart
# splits the amount across the gateway replicas and renders each share with
# four decimals, refusing a share that rounds to 0; a cent keeps the share above
# that floor at up to 100 replicas, and the refusal happens here, before any
# apply, rather than in the Helm render. The chart's values.schema.json and the
# composition's litellm_budget validation carry the same floor.
readonly LITELLM_BUDGET_MIN_USD="0.01"

# ─── Data volume size ─────────────────────────────
# The largest PLATFORM_AGENT_STORAGE_SIZE, in Mi: 64Ti, the largest persistent
# disk, which the admission webhook and the chart also take as the limit.
readonly PLATFORM_AGENT_STORAGE_MI_PER_MI=1
readonly PLATFORM_AGENT_STORAGE_MI_PER_GI=1024
readonly PLATFORM_AGENT_STORAGE_MI_PER_TI=1048576
readonly PLATFORM_AGENT_STORAGE_SIZE_MAX_MI=67108864

# ─── Runtime & fleet sizing presets ───────────────
# spec.deployment.sizingProfile accepted values and the cluster-count
# thresholds where the operator's "auto" mode steps up to medium and fleet
# (held equal to sizingMediumClusterThreshold and sizingFleetClusterThreshold in
# k8s-operator/internal/controller/sizing_profile.go by
# tests/test_sizing_profile_parity.py).
readonly PLATFORM_AGENT_CRD_NAME="platformagents.kubeagents.x-k8s.io"
readonly PLATFORM_AGENT_SIZING_PROFILE_VALUES="small medium fleet auto"
readonly CAI_GKE_CLUSTER_ASSET_TYPE="container.googleapis.com/Cluster"
readonly SIZING_TIER_SMALL="small"
readonly SIZING_TIER_MEDIUM="medium"
readonly SIZING_TIER_FLEET="fleet"
readonly SIZING_PROFILE_AUTO="auto"
readonly GKE_CLUSTER_MODE_STANDARD="standard"
readonly SIZING_SCAN_CONTEXT_INSTALL="install"
readonly SIZING_SCAN_CONTEXT_UPGRADE="upgrade"
readonly SIZING_SCAN_SKIP_FLAG="skip_scan"
readonly SIZING_SCAN_PROJ_TMP_TEMPLATE="kube-agents-scan-proj.XXXXXX"
readonly SIZING_SCAN_ASSET_TMP_TEMPLATE="kube-agents-scan-asset.XXXXXX"
readonly SIZING_SCAN_CR_TMP_TEMPLATE="kube-agents-scan-cr.XXXXXX"
readonly CRD_SIZING_PROFILE_JQ='[.spec.versions[]? | select(.storage == true or .served == true) | .schema.openAPIV3Schema.properties.spec.properties.deployment.properties.sizingProfile] | map(select(. != null)) | length > 0'
readonly CRD_PROBE_SUPPORTED_RC=0
readonly CRD_PROBE_MISSING_FIELD_RC=1
readonly CRD_PROBE_UNREADABLE_RC=2
readonly SIZING_MEDIUM_CLUSTER_THRESHOLD=10
readonly SIZING_FLEET_CLUSTER_THRESHOLD=25
readonly SIZING_SCAN_MAX_PROJECT_PROBES=50
readonly SIZING_FLEET_STORAGE_SIZE_RECOMMENDATION="100Gi"
readonly SIZING_FLEET_STORAGE_RECOMMENDATION_MI=102400
readonly SIZING_AGENT_BASE_STORAGE_MI=8192
readonly SIZING_AGENT_PER_PROFILE_MI=400
readonly SIZING_SCAN_GCLOUD_CLUSTER_COLUMNS=3
readonly SIZING_SCAN_LOC_REGEX='^[a-z]+-[a-z0-9-]+$'
readonly SIZING_SCAN_ASSET_NAME_REGEX='^//container\.googleapis\.com/projects/([^/]+)/(?:locations|zones)/([^/]+)/clusters/([^/]+)$'
# A GSA account id is 6-30 characters. A cluster name too long for
# "<cluster>-minter" keeps this many of its characters, plus this many hex
# characters of its hash (minter_derived_names).
readonly MINTER_GSA_ID_MAX_LEN=30
readonly MINTER_GSA_CLUSTER_PREFIX_LEN=18
readonly MINTER_GSA_HASH_LEN=4
# The platform names the home-channel warning uses, as the operator's
# HomeChannelUnset condition spells them.
readonly GATEWAY_HOME_CHANNEL_GCHAT_PLATFORM="Google Chat"
readonly GATEWAY_HOME_CHANNEL_SLACK_PLATFORM="Slack"

# ─── Release footprint summary ────────────────────
# What install.sh's pre-flight summary prints about the cluster footprint and
# its modeled cost (print_footprint_summary). The chart owns the arithmetic
# (kube-agents.footprintSummary in charts/kube-agents/templates/_helpers.tpl);
# the installer renders that template through a throwaway chart holding only
# the chart's helpers, values and footprint file plus a one-template probe, so
# it prints the figures the chart's notes carry without crossing any other
# template's gates (a minter without an App ID, a console on a cluster without
# NetworkPolicy), told the cluster's shape the way the chart probes it, since
# the notes on an Autopilot cluster count the credential proxy at the
# operator's Autopilot requests. The apply goes through Terraform, which shows no notes, so
# this summary is the one place the front door prints them; after the apply,
# `helm get notes` is the command that does.
readonly FOOTPRINT_CHART_SUBDIR="charts/kube-agents"
readonly FOOTPRINT_HELPERS_TEMPLATE="templates/_helpers.tpl"
readonly FOOTPRINT_SCHEMA_FILE="values.schema.json"
readonly FOOTPRINT_PROBE_TEMPLATE="templates/footprint-summary.yaml"
readonly FOOTPRINT_PROBE_KEY="summary"
readonly FOOTPRINT_SUMMARY_TEMPLATE="kube-agents.footprintSummary"
readonly FOOTPRINT_PROBE_RELEASE="footprint-summary"
# The block scalar's indent in the probe: what the template indents the summary
# by, and what the extractor strips.
readonly FOOTPRINT_PROBE_INDENT=4
# The tfvars key the cluster shape is written under; the rates the summary
# applies are Autopilot's, which price pod requests, and a Standard cluster is
# billed for its node pools instead.
readonly FOOTPRINT_CLUSTER_MODE_KEY="cluster_mode"
readonly FOOTPRINT_STANDARD_CLUSTER_MODE="standard"
# The API the chart's kube-agents.gkeAutopilot probes to count the credential
# proxy at the operator's Autopilot requests. `helm template` sees no cluster,
# so the render is told the cluster serves it whenever the tfvars' cluster_mode
# is not standard; otherwise the installer's figure would carry the Standard
# pair footprint.yaml records while the notes on the cluster carry the
# Autopilot pair.
readonly FOOTPRINT_AUTOPILOT_API_VERSION="auto.gke.io/v1/AllowlistedWorkload"
# The tfvars key the release namespace is written under, for the `helm get
# notes` hint; the placeholder stands in when the file does not carry it.
readonly FOOTPRINT_NAMESPACE_KEY="namespace"
readonly FOOTPRINT_NAMESPACE_PLACEHOLDER="<namespace>"
# The variables files Terraform loads on its own from the directory holding the
# generated terraform.tfvars; an extra_helm_values carried in one reaches the
# apply but not the footprint render. Assigned, then marked readonly (bash 3.2).
FOOTPRINT_AUTOLOADED_TFVARS_GLOBS=("*.auto.tfvars" "*.auto.tfvars.json" "terraform.tfvars.json")
readonly FOOTPRINT_AUTOLOADED_TFVARS_GLOBS
# The variables Terraform reads extra command-line arguments from: a
# -var-file=<path> in one brings a file from anywhere on disk to the apply, and
# a -var can carry extra_helm_values itself. Either reaches the apply and not
# the footprint render; -auto-approve alone (the route lifecycle.sh reads from
# TF_CLI_ARGS_apply) carries no values and is not matched.
FOOTPRINT_TF_CLI_ARGS_VARS=("TF_CLI_ARGS" "TF_CLI_ARGS_plan" "TF_CLI_ARGS_apply")
readonly FOOTPRINT_TF_CLI_ARGS_VARS
readonly FOOTPRINT_TF_CLI_ARGS_EXTRA_VALUES_PATTERN='-var-file|-var[=[:space:]]+[[:punct:]]?extra_helm_values'
# The footprint-shaping settings, read from the terraform.tfvars the generator
# wrote (the composition's input) and passed to the chart under the key
# terraform/examples/full-install/main.tf maps each to: tfvars key=chart value,
# one pair per line.
readonly FOOTPRINT_TFVARS_VALUE_MAP="platform_agent_storage_size=platformAgent.storage.size
platform_agent_sizing_profile=platformAgent.deployment.sizingProfile
memory_provider=platformAgent.harness.memory.provider
hermes_dashboard_enabled=platformAgent.harness.hermes.dashboardEnabled
web_console_enabled=webConsole.enabled
enable_github_minter=githubMinter.enabled"

# ─── OpenAI-compatible model server ───────────────────────────────────────────
# The ports a base URL without one is dialled on, and the TCP port range.
readonly HTTP_DEFAULT_PORT=80
readonly HTTPS_DEFAULT_PORT=443
readonly TCP_PORT_MIN=1
readonly TCP_PORT_MAX=65535
# The bounds the operator holds the gateway's model-server egress rule to: at
# most this many CIDRs, none broader than these prefixes, none touching IPv4
# link-local space or the metadata server's addresses. An entry it refuses
# drops the whole rule, so the installer refuses it first.
readonly OPENAI_COMPATIBLE_MAX_EGRESS_CIDRS=50
readonly OPENAI_COMPATIBLE_MIN_IPV4_PREFIX=12
readonly OPENAI_COMPATIBLE_MIN_IPV6_PREFIX=48
readonly LINK_LOCAL_IPV4_NETWORK="169.254.0.0"
readonly LINK_LOCAL_IPV4_PREFIX=16
readonly LINK_LOCAL_IPV6_NETWORK="fe80::"
readonly LINK_LOCAL_IPV6_PREFIX=10
# The IPv6 metadata server address, the one metadata address outside 169.254/16.
readonly IPV6_METADATA_ADDRESS="fd20:ce::254"
# The /48 holding it, which the chart refuses whole, and the IPv4-mapped block
# (::ffff:0:0/96), which the operator reads as the IPv4 block it maps.
readonly IPV6_METADATA_NETWORK="fd20:ce::"
readonly IPV6_METADATA_PREFIX=48
readonly IPV4_MAPPED_IPV6_NETWORK="::ffff:0:0"
readonly IPV4_MAPPED_IPV6_PREFIX=96
# Address widths, an IPv4 octet's width and largest value, and the longest name
# Kubernetes takes for a Secret (a DNS subdomain).
readonly IPV4_ADDRESS_BITS=32
readonly IPV6_ADDRESS_BITS=128
readonly IPV6_GROUP_COUNT=8
readonly IPV6_GROUP_BITS=16
readonly IPV4_OCTET_BITS=8
readonly IPV4_OCTET_MAX=255
readonly K8S_SECRET_NAME_MAX_LENGTH=253
# A Kubernetes Secret name (a lowercase DNS subdomain), and a LiteLLM provider
# slug (azure, bedrock, ...): the chart checks both with the same patterns.
readonly K8S_SECRET_NAME_PATTERN='^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$'
readonly LITELLM_PROVIDER_SLUG_PATTERN='^[a-z][a-z0-9_]*$'
# A dotted-quad host, and one in the ranges the gateway's port-443 rule excepts
# (RFC 1918, link-local, CGNAT), the chart's own patterns: such a host needs
# CIDRs even on 443.
readonly IPV4_LITERAL_PATTERN='^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'
readonly PRIVATE_IPV4_LITERAL_PATTERN='^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.)'
# An in-cluster Service with its namespace (captured), <svc>.<ns>.svc or
# <svc>.<ns>.svc.cluster.local, and a two-label host, which is a hostname but
# may be a Service written without .svc. The chart's own patterns.
readonly SERVICE_HOST_PATTERN='^[^.]+\.([^.]+)\.svc(\.cluster\.local)?\.?$'
# A host that ends like a Service name; one not matching the pattern above is
# an in-cluster name with a part missing, refused as the chart refuses it.
readonly SERVICE_SUFFIX_PATTERN='\.(svc|cluster\.local)\.?$'
readonly TWO_LABEL_HOST_PATTERN='^[^.]*\.[^.]*$'

# ─── Scoped service account pool ──────────────────────────────────────────────
# SCOPED_SA_POOL_ENABLED arms the pool (the composition's scoped_pool_enabled,
# spec.security.scopedServiceAccountPool.enabled on the CR); off by default,
# because a pool member holds no IAM grant yet. SCOPED_SA_POOL_MAX_ACCOUNTS is
# the bound on the pool declared from the management project's free
# service-account quota (scoped_pool_max_accounts); the module's default of
# 100 is GCP's default quota, not the headroom, which the plan cannot read.
readonly SCOPED_SA_POOL_ENABLED_DEFAULT="false"
readonly SCOPED_SA_POOL_MAX_ACCOUNTS_MIN=1
readonly SCOPED_SA_POOL_MAX_ACCOUNTS_DEFAULT=100
# A pool member's account id starts with this prefix and its description
# carries the install's identity (the agent's service account id) as a marker.
# scoped_pool.tf writes the same two strings; check_service_account_ownership
# lists members by them, since the installer cannot enumerate members from its
# inputs (a selector's members are resolved inside the plan).
readonly SCOPED_SA_POOL_ACCOUNT_ID_PREFIX="ka-"
readonly SCOPED_SA_POOL_MEMBER_MARKER_FORMAT="Pool member of %s for "

# ─── Helm Release Management Defaults ─────────────────────────────────────────
# Operation timeout for an in-flight Helm install/upgrade across deploy workflows (10m).
readonly HELM_OPERATION_TIMEOUT_DEFAULT=600
# Polling interval while waiting for an in-flight Helm operation to finish.
readonly HELM_LOCK_POLL_INTERVAL_DEFAULT=10
# Timeout for rolling back a stuck pending release to the last healthy revision.
readonly HELM_ROLLBACK_TIMEOUT_DEFAULT="2m"

# ─── Cloud KMS Propagation Defaults ───────────────────────────────────────────
# Defaults for Cloud KMS resource creation retry across the first-enablement
# propagation window. Matching lifecycle.sh:203-204 without colliding with exported
# variables or lifecycle.sh re-declarations.
readonly KMS_API_PROPAGATION_DEFAULT_ATTEMPTS=5
readonly KMS_API_PROPAGATION_DEFAULT_WAIT_SECONDS=60
# Cloud KMS answers some requests with 403 for a few minutes after a project's
# first enablement. Declared without readonly so sourcing lifecycle.sh does not collide.
KMS_API_PROPAGATION_PATTERN='KMS\)? API has not been used in project'

# ─── Chart contract ───────────────────────────────────────────────────────────
# Names the kube-agents chart fixes and the front doors address by name: the
# Helm release, the operator and agent Deployments, and the Secret the agent's
# credentials live in. The chart does not take them as values, so they are not
# install configuration and do not belong in install.defaults.env; they are
# named here so that no front door spells one differently from the others.
readonly KUBE_AGENTS_HELM_RELEASE="kube-agents"
# The web console's Service (charts/kube-agents/templates/web-console.yaml
# names it <release>-web-console) and the port it listens on, which the chart
# fixes at 8080.
# shellcheck disable=SC2034  # read by install.sh
readonly WEB_CONSOLE_SERVICE="${KUBE_AGENTS_HELM_RELEASE}-web-console"
# shellcheck disable=SC2034  # read by install.sh
readonly WEB_CONSOLE_PORT="8080"
# shellcheck disable=SC2034  # read by install.sh and upgrade.sh
readonly KUBE_AGENTS_OPERATOR_DEPLOYMENT="kube-agents-controller-manager"
readonly PLATFORM_AGENT_DEPLOYMENT="platform-agent-gateway"
# The Hermes container in that Deployment's pod. The pod runs three and sets no
# default-container annotation, so `kubectl exec` without -c lands on whichever
# is first.
# shellcheck disable=SC2034  # read by install.sh
readonly PLATFORM_AGENT_CONTAINER="platform-agent"
# The Hermes profile the Platform Agent answers on. A bare `hermes` reaches the
# `default` profile instead -- the Planning Agent front door.
# shellcheck disable=SC2034  # read by install.sh
readonly PLATFORM_AGENT_HERMES_PROFILE="platform"
readonly PLATFORM_AGENT_SECRET="platform-agent-secrets"
# The chart's LiteLLM Deployment, and the objects the operator composes from
# the PlatformAgent's name (platform-agent, which the composition leaves at
# the chart's default): the shell sandbox StatefulSet, the credential proxy
# Deployment, and the sandbox's authorized-keys Secret.
# shellcheck disable=SC2034  # read by install.sh and upgrade.sh
readonly LITELLM_DEPLOYMENT="litellm"
# shellcheck disable=SC2034
readonly PLATFORM_AGENT_SHELL_STATEFULSET="platform-agent-shell"
# shellcheck disable=SC2034
readonly PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT="platform-agent-credential-proxy"
# The A2A gateway Deployment that holds Google Chat, and Slack when Google
# Chat is off, and its container.
# shellcheck disable=SC2034  # read by print_instructions_slack.sh
readonly PLATFORM_AGENT_A2A_GATEWAY_DEPLOYMENT="platform-agent-a2a-gateway"
# shellcheck disable=SC2034  # read by print_instructions_slack.sh
readonly PLATFORM_AGENT_A2A_GATEWAY_CONTAINER="gateway"
# PLATFORM_AGENT_MODE in install.env once chose the PlatformAgent's spec.mode,
# which picked between two component stacks. Every install runs the A2A stack
# now, so the loaders read the key, say so once, and ignore it. The notice.
readonly PLATFORM_AGENT_MODE_IGNORED_NOTICE="still sets PLATFORM_AGENT_MODE, which is no longer read: every install runs the A2A stack (the NATS bus and the A2A gateway in front of the agent). You may remove the key."
# Whether note_ignored_platform_agent_mode_key has spoken this run.
PLATFORM_AGENT_MODE_IGNORED_NOTED="false"
# The spec.mode an operator before 0.32.0 reads an absent field as, and the
# merge patch that stores it (pin_unset_platform_agent_mode).
readonly PLATFORM_AGENT_MODE_TODAY="today"
readonly PLATFORM_AGENT_MODE_TODAY_PATCH="{\"spec\":{\"mode\":\"${PLATFORM_AGENT_MODE_TODAY}\"}}"
# One "<namespace> <name> <spec.mode>" line per PlatformAgent; kubectl prints
# an absent field as nothing.
readonly PLATFORM_AGENT_MODE_LIST_JSONPATH='{range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{" "}{.spec.mode}{"\n"}{end}'
# Whether pin_unset_platform_agent_mode has finished this run. upgrade.sh runs
# it before its apply gate, and apply_crd_upgrades then does not read again.
PLATFORM_AGENT_MODE_PINNED="false"
# The chart value that chooses what serves Microsoft Teams, and the value of
# it that this chart's values schema refuses. upgrade.sh refuses a run whose
# chart values hold it before the run applies the new CRDs
# (refuse_teams_backend_hermes_in_recorded_values and
# refuse_teams_backend_hermes_in_terraform_values).
readonly TEAMS_BACKEND_VALUES_PATH="platformAgent.integration.teams.backend"
readonly TEAMS_BACKEND_REFUSED_VALUE="hermes"
# What the full upgrade's refusal says first. A plan or an apply of the
# composition says the same sentence first: it opens the error message of the
# precondition on the output kube_agents_helm_values in
# terraform/examples/full-install/outputs.tf (tests/test_installer_common.py
# holds the two equal).
readonly TEAMS_BACKEND_TERRAFORM_REFUSAL="The Terraform variable extra_helm_values sets platformAgent.integration.teams.backend to hermes, which this release refuses."
# The lifecycle.sh subcommand that prints the value the resolved
# extra_helm_values gives the key.
readonly TEAMS_BACKEND_LIFECYCLE_SUBCOMMAND="teams-backend"
# The Slack app setup page's allowlist section, which says how to find a
# member ID; refuse_slack_gateway_settings points at it.
readonly SLACK_ALLOWLIST_DOC="https://kubeagents.dev/install/slack-app/#allowed-users"
# The same page's home channel section, which gateway_home_channel_unset_remedy
# points at.
readonly SLACK_HOME_CHANNEL_DOC="https://kubeagents.dev/install/slack-app/#home-channel"
# A Slack home channel the A2A gateway arms its notify route on: a public
# (C...) or private (G...) channel id, the prefix letter then two or more of
# A-Z0-9. This mirrors the gateway's slackIsHomeChannelID, which is
# SlackIsHomeChannelID and slackMinChannelIDLen in
# a2a/lib/schedule_destinations.go. The operator's
# a2aSlackHomeChannel (k8s-operator platformagent_a2a_manifests.go) holds
# the same rule. Keep the three in step (docs/README.md lists them; a test
# checks all three agree).
readonly SLACK_HOME_CHANNEL_ID_RE='^[CG][A-Z0-9]{2,}$'
# spec.integration.slack.homeChannelPolicy on the PlatformAgent: "auto" (the
# default, also empty) or "manual". The CRD enum (HomeChannelPolicy in
# k8s-operator/api/v1alpha1/platformagent_types.go) is the source of the two
# values and is exact: the API server rejects any other spelling, so the
# installer matches exactly too, with no trim or case folding. Terraform's
# slack_home_channel_policy validation holds the same three values.
readonly SLACK_HOME_CHANNEL_POLICY_AUTO="auto"
readonly SLACK_HOME_CHANNEL_POLICY_MANUAL="manual"
# spec.integration.googleChat.homeChannelPolicy takes the same two values on
# the same terms; Terraform's google_chat_home_channel_policy validation holds
# the same three.
readonly GOOGLE_CHAT_HOME_CHANNEL_POLICY_AUTO="$SLACK_HOME_CHANNEL_POLICY_AUTO"
readonly GOOGLE_CHAT_HOME_CHANNEL_POLICY_MANUAL="$SLACK_HOME_CHANNEL_POLICY_MANUAL"
# The prefix of a Google Chat space's resource name, the only home channel
# form the A2A gateway arms its notify route on (gchat_home_channel_not_a_space_name).
# The gateway and the operator hold the same rule; keep the three in step
# (docs/README.md lists them; a test checks all three agree).
readonly GCHAT_SPACE_PREFIX="spaces/"
# What Go's strings.TrimSpace strips (unicode.IsSpace), as UTF-8: ASCII
# whitespace, U+0085, U+00A0, U+1680, U+2000-U+200A, U+2028, U+2029, U+202F,
# U+205F and U+3000. The operator and the gateway trim a home channel this
# way, so a value pasted with a no-break space is still the space they use.
# Assigned, then marked readonly: a `readonly -a` here is local to the
# function the front doors source this file from, on bash 3.2 (macOS).
GO_TRIMSPACE_CHARS=(
  $'\t' $'\n' $'\v' $'\f' $'\r' ' ' $'\xc2\x85' $'\xc2\xa0' $'\xe1\x9a\x80'
  $'\xe2\x80\x80' $'\xe2\x80\x81' $'\xe2\x80\x82' $'\xe2\x80\x83' $'\xe2\x80\x84' $'\xe2\x80\x85'
  $'\xe2\x80\x86' $'\xe2\x80\x87' $'\xe2\x80\x88' $'\xe2\x80\x89' $'\xe2\x80\x8a'
  $'\xe2\x80\xa8' $'\xe2\x80\xa9' $'\xe2\x80\xaf' $'\xe2\x81\x9f' $'\xe3\x80\x80'
)
readonly GO_TRIMSPACE_CHARS
# How each of read_platform_agent_install_state's reads came out.
readonly PLATFORM_AGENT_READ_OK="ok"
readonly PLATFORM_AGENT_READ_NONE="none"
readonly PLATFORM_AGENT_READ_FAILED="failed"
readonly PLATFORM_AGENT_READ_NO_CONTEXT="no-context"
# The composition's two Helm releases, by their Terraform type and name: the
# front doors ask the state whether it manages one before deciding what a
# cert-manager or kube-agents release already on the cluster means.
readonly TF_HELM_RELEASE_TYPE="helm_release"
readonly TF_CERT_MANAGER_RELEASE_NAME="cert_manager"
readonly TF_KUBE_AGENTS_RELEASE_NAME="kube_agents"
# The composition's Google Chat Pub/Sub subscription in Terraform state (#1397).
readonly TF_PUBSUB_SUBSCRIPTION_TYPE="google_pubsub_subscription"
readonly TF_CHAT_EVENTS_SUBSCRIPTION_NAME="chat_events"
readonly TF_RESOURCE_MODE_MANAGED="managed"
# The drift-pubsub module's sink in a source project, as the state records
# it, for the sink preflight's read of which projects already have one.
readonly TF_LOGGING_SINK_TYPE="google_logging_project_sink"
readonly TF_SOURCE_SINK_NAME="source_drift_audit"
# The Helm status of a release whose last operation failed, the one of a first
# install still in flight or interrupted, and the statuses `helm history`
# gives a revision that served at some point.
readonly HELM_STATUS_FAILED="failed"
readonly HELM_STATUS_PENDING_INSTALL="pending-install"
readonly HELM_SERVED_REVISION_STATUSES="deployed superseded"
# Timeout for uninstalling a failed release no revision of which ever served.
readonly HELM_FAILED_RELEASE_UNINSTALL_TIMEOUT="5m"
# shellcheck disable=SC2034
readonly PLATFORM_AGENT_SHELL_AUTHORIZED_KEYS_SECRET="platform-agent-shell-authorized-keys"

# The image tag the generator and the dev prompt fall back to when none was
# given. Not an install default: every front door rejects it through
# validate_immutable_ref, so only a direct caller of the generator or the
# interactive dev prompt ever reaches it.
readonly IMAGE_TAG_FALLBACK="latest"

# ─── Multi-project scope ──────────────────────────────────────────────────────
# One SCOPE_EXCLUDE_CLUSTERS entry names a cluster as project/location/cluster:
# the separator, and the shape an entry has to have to be rendered at all.
readonly SCOPE_CLUSTER_TRIPLE_SEPARATOR="/"
readonly SCOPE_CLUSTER_TRIPLE_PATTERN='^[^/]+/[^/]+/[^/]+$'
# A SCOPE_FOLDERS or SCOPE_ORGANIZATIONS entry is the bare numeric Resource
# Manager ID, the pattern the CRD accepts for the same fields.
readonly SCOPE_CONTAINER_ID_PATTERN='^[0-9]{1,20}$'
# What check_scope_container_access verifies before an apply that binds a
# container: the API the reconcile's container search calls, the permission
# the applying identity needs on each container kind, the permission and the
# role the same identity needs on every container while the pool lists its
# members at plan time, the constraints an organisation policy forbids an API
# through, and where the permission probe is asked.
readonly SCOPE_ASSET_API="cloudasset.googleapis.com"
readonly SCOPE_FOLDER_SET_IAM_PERMISSION="resourcemanager.folders.setIamPolicy"
readonly SCOPE_ORGANIZATION_SET_IAM_PERMISSION="resourcemanager.organizations.setIamPolicy"
readonly SCOPE_CONTAINER_ASSET_SEARCH_PERMISSION="cloudasset.assets.searchAllResources"
readonly SCOPE_CONTAINER_ASSET_SEARCH_ROLE="roles/cloudasset.viewer"
# What check_scope_export_sink_access verifies before an apply that creates
# a drift audit-log sink in each project the scope lists: the permission the
# applying identity needs there, and the role that carries it.
readonly SCOPE_SINK_CREATE_PERMISSION="logging.sinks.create"
readonly SCOPE_SINK_CREATE_ROLE="roles/logging.configWriter"
# And, for a sink the state already holds, what the plan's read of it needs
# and the role that carries that alone.
readonly SCOPE_SINK_GET_PERMISSION="logging.sinks.get"
readonly SCOPE_SINK_READ_ROLE="roles/logging.viewer"
readonly SCOPE_SERVICE_USAGE_CONSTRAINTS="gcp.restrictServiceUsage serviceuser.services"
readonly RESOURCE_MANAGER_API_URL="https://cloudresourcemanager.googleapis.com/v3"
readonly SCOPE_PREFLIGHT_HTTP_TIMEOUT_SECONDS=20
# gcloud's own credential overrides, cleared for every gcloud call the
# preflight makes, the property read included, because the google provider
# does not read them.
readonly SCOPE_GCLOUD_AUTH_OVERRIDES="CLOUDSDK_AUTH_ACCESS_TOKEN CLOUDSDK_AUTH_ACCESS_TOKEN_FILE CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"
# The same overrides as gcloud configuration properties, which live in the
# active configuration file where env -u cannot reach them; a mint under
# either would answer for an identity Terraform never uses, so a set one
# makes the probe undecided rather than wrong. Read with the variables above
# cleared, so only the configuration file's value is reported and the remedy
# (unset the property) is one that works.
readonly SCOPE_GCLOUD_AUTH_PROPERTIES="auth/impersonate_service_account auth/access_token_file"
# The reasons in a 403 from Resource Manager that are not a permission answer:
# the API not enabled in the credential's quota project, or no quota project
# at all. The apply enables cloudresourcemanager.googleapis.com before its
# own binding call, so these read as undecided, not denied.
readonly SCOPE_PROBE_NOT_A_PERMISSION_ANSWER_PATTERN="SERVICE_DISABLED|has not been used in project|quota project|USER_PROJECT_DENIED"
# And the 403 a token minted without the cloud-platform scope gets: the role
# may well be held, so it is not a permission answer either, and the remedy
# is the token's scope, not a grant.
readonly SCOPE_PROBE_TOKEN_SCOPE_PATTERN="insufficient authentication scopes|ACCESS_TOKEN_SCOPE_INSUFFICIENT"
# The undecided reasons a probe prints that hold for every resource it could
# be asked about, not the one it was: the request never completed (one
# endpoint answers every probe), the token lacks the scope, the API is off in
# the credentials' quota project, the token rejected outright. A caller with
# many probes to make stops at the first of these rather than repeat it once
# per resource.
readonly SCOPE_PROBE_TRANSPORT_FAILURE_REASON="the request to Resource Manager did not complete"
readonly SCOPE_PROBE_UNAUTHENTICATED_REASON="Resource Manager rejected the token (HTTP 401): it has expired or been revoked, so mint a fresh one"
readonly SCOPE_PROBE_TOKEN_SCOPE_REASON="the token lacks the cloud-platform scope; mint it with that scope, as gcloud does"
readonly SCOPE_PROBE_API_OFF_REASON="Resource Manager answered 403 for its API being off in the credentials' quota project, which the apply enables before it binds"
# The APIs the plan-time resolution of a selector reads
# (terraform/modules/kube-agents-scope-resolver), per selector kind, billed to
# the management project, which the resolver sends as the quota project: a
# Metrics Scope's reads use the Monitoring and Resource Manager APIs, a Shared
# VPC host's the Compute API, the same split the composition's API list makes
# (terraform/examples/full-install/main.tf). The reads run in the plan and the
# composition enables the APIs only in the apply that follows, so
# enable_scope_selector_apis enables the ones not yet on before an install.sh
# apply, and the dry-run skips its plan while one is off.
readonly SCOPE_METRICS_SCOPE_APIS="cloudresourcemanager.googleapis.com monitoring.googleapis.com"
readonly SCOPE_SHARED_VPC_HOST_APIS="compute.googleapis.com"
# The scoped service account pool, armed beside a folder or organisation,
# lists the container's members in the same plan through the Asset API
# (SCOPE_ASSET_API), which the composition otherwise enables for the
# reconcile in the apply; so enable_scope_selector_apis treats the pair as a
# third selector kind. The two clauses the enabling message names its reason
# with, one per kind of plan-time read.
readonly SCOPE_SELECTOR_READ_REASON="resolves the declared Shared VPC host or Metrics Scope"
readonly SCOPE_POOL_CONTAINER_READ_REASON="lists the declared folder's or organisation's members for the scoped service account pool"
# The three answers a container permission probe gives.
readonly SCOPE_PROBE_GRANTED=0
readonly SCOPE_PROBE_DENIED=1
readonly SCOPE_PROBE_UNDECIDED=2
# kubectl's answers for a cluster that serves no PlatformAgent type at all, and
# helm's for a release that does not exist: on a first adoption both mean there
# is nothing live to protect, not that the read failed. kubectl's are anchored
# to the start of its own failure line: when client-go's discovery meets
# another API group that answers 404, it logs "couldn't get resource list for
# <group>: the server could not find the requested resource" to the same
# stderr, whatever became of the read.
readonly KUBECTL_NO_RESOURCE_TYPE_PATTERN="^(error: the server doesn't have a resource type|Error from server \\(NotFound\\): .*the server could not find the requested resource)"
readonly HELM_RELEASE_NOT_FOUND_PATTERN="release: not found"
# gcloud's answer for a cluster that does not exist. Any other describe failure
# (auth expiry, a 403, a network blip) is a cluster that could not be read.
readonly GKE_CLUSTER_NOT_FOUND_PATTERN="not.?found|404"
# gcloud's answer when the Kubernetes Engine API is off in the project it
# names (reason SERVICE_DISABLED). A cluster cannot exist in such a project:
# disabling the API deletes every cluster in it, and creating one needs it on.
# So a refusal that names the target project is absence, which a fresh
# project reaches on its first install; one that names another project (the
# caller's quota project) says nothing about the target and stays unread.
# The same grammar scripts/verify_ci_pool_project.py reads for the Gemini key
# (GEMINI_KEY_SERVICE_DISABLED, GEMINI_KEY_DISABLED_IN); its tests pin the
# project-extraction pattern equal to this one.
readonly GKE_API_DISABLED_PATTERN="API has not been used in project [a-z0-9-]+ before or it is disabled|SERVICE_DISABLED"
readonly GKE_API_DISABLED_PROJECT_PATTERN="API has not been used in project ([a-z0-9-]+) before or it is disabled|consumer: projects/([a-z0-9-]+)"
# The two verdicts refuse_apply_over_undeclared_scope's python half prints
# on its first line.
readonly SCOPE_VERDICT_OK="ok"
readonly SCOPE_VERDICT_REFUSE="refuse"
# Its two modes: refuse (the default, every apply) or warn (upgrade.sh --plan,
# which applies nothing).
readonly SCOPE_CHECK_MODE_REFUSE="refuse"
readonly SCOPE_CHECK_MODE_WARN="warn"

# The target image check (check_target_images_exist): before an upgrade's first
# write, it asks the registry for each image this project builds, at the tag
# and under the prefix the run is about to render.
# The inventory of images an install pulls, and the origin of the ones that
# follow the registry prefix and the release tag.
readonly IMAGE_CHECK_INVENTORY="images.json"
readonly IMAGE_CHECK_ORIGIN="first-party"
# The release library, whose registry_image_status is the probe: it answers
# present, absent or error for GHCR and Artifact Registry with curl alone.
readonly IMAGE_CHECK_PROBE_LIBRARY="scripts/release/common.sh"
readonly IMAGE_CHECK_PRESENT="present"
readonly IMAGE_CHECK_ABSENT="absent"
# Its two modes, as the scope check has: refuse (an apply) or warn (--plan).
readonly IMAGE_CHECK_MODE_REFUSE="refuse"
readonly IMAGE_CHECK_MODE_WARN="warn"
# Where the install names the images it pulls: the workloads and pods of its
# namespace, and the kube-agents resources that carry an image reference.
readonly IMAGE_CHECK_WORKLOAD_KINDS="deployments,statefulsets,daemonsets,cronjobs,jobs,pods"
readonly IMAGE_CHECK_CUSTOM_KINDS="platformagents.kubeagents.x-k8s.io agentprofiles.kubeagents.x-k8s.io agentplugins.kubeagents.x-k8s.io"
readonly IMAGE_CHECK_KUBECTL_TIMEOUT="30s"
# upgrade.sh's flag that turns the check off, named in the refusal.
readonly IMAGE_CHECK_SKIP_FLAG="--skip-image-check"
# What surrounds an image name in a reference, which is one whole quoted
# value in kubectl's JSON. Before the name: a registry host, an optional port
# and any repository path. After it: a tag, a digest, or both. A URL (a
# scheme), a file path (a leading slash), a path list or a message (a slash
# or a space after the colon) does not fit, though it carries the name.
readonly IMAGE_CHECK_REFERENCE_START='"[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]+)?(/[A-Za-z0-9._-]+)*/'
readonly IMAGE_CHECK_DIGEST='@[A-Za-z0-9]+:[a-f0-9]+'
readonly IMAGE_CHECK_REFERENCE_END="(:[A-Za-z0-9_][A-Za-z0-9_.-]*(${IMAGE_CHECK_DIGEST})?|${IMAGE_CHECK_DIGEST})\""
# The indent of a reference in the lists the check prints.
readonly IMAGE_CHECK_LIST_INDENT="    "
# Bounds on each registry request, in seconds, so a registry that does not
# answer costs the run seconds and then reads as "could not ask".
readonly IMAGE_CHECK_CONNECT_TIMEOUT="10"
readonly IMAGE_CHECK_REQUEST_TIMEOUT="30"
# The image of one named container of a Deployment (running_deployment_image),
# and the operator Deployment's container it is read for beside the agent's
# (PLATFORM_AGENT_CONTAINER, above).
readonly RUNNING_IMAGE_JSONPATH_FORMAT='{.spec.template.spec.containers[?(@.name=="%s")].image}'
readonly KUBE_AGENTS_OPERATOR_CONTAINER="manager"
# The upgrade mode that moves the operator image and leaves the agent's.
readonly IMAGE_CHECK_OPERATOR_MODE="operator"
# Says the registry asked is the one the running install pulls from, which an
# operator or harness upgrade keeps whatever REGISTRY_PREFIX holds.
readonly IMAGE_CHECK_REGISTRY_SERVED="served"

# Suffix appended when deriving Google Chat Pub/Sub subscription name from a custom topic (#1397).
readonly CHAT_SUBSCRIPTION_SUFFIX="-sub"

# ─── Terraform state in GCS ───────────────────────────────────────────────────
# The object the gcs backend writes under the prefix, and how gcloud spells
# "there is no such object" -- as opposed to "I could not look", which
# tf_state_read reports separately with this return code.
readonly TF_STATE_OBJECT="default.tfstate"
# gcloud's own phrasings, and not a bare "404": the message echoes the object
# URL, and a project id containing those digits would read every transient
# error as absence.
readonly GCS_OBJECT_ABSENT_PATTERN='matched no objects|NotFoundException|HTTPError 404|not found|does not exist'
readonly TF_STATE_RC_UNREADABLE=2

# The Hindsight memory store: the provider that deploys it, and the two objects
# whose presence live_hindsight_state takes as proof that it is there.
readonly HINDSIGHT_MEMORY_PROVIDER="kube_agents_memory"
readonly HINDSIGHT_STATEFULSET="hindsight-postgresql"
readonly HINDSIGHT_API_DEPLOYMENT="hindsight-api"

# The daily alert ceilings in install.env. write_tfvars_from_state writes each
# key that is set into alert_daily_limits, with the part after the prefix in
# lower case as the bucket name. install.sh records all of them in a new
# install.env. uninstall.sh blanks all of them by name and not with a loop
# over this list, because it can source an older copy of this file that does
# not define the list. tests/test_uninstall_script.py compares the two lists.
readonly ALERT_DAILY_LIMIT_PREFIX="ALERT_DAILY_LIMIT_"
readonly ALERT_DAILY_LIMIT_KEYS="ALERT_DAILY_LIMIT_CRITICAL ALERT_DAILY_LIMIT_WARNING ALERT_DAILY_LIMIT_INFO ALERT_DAILY_LIMIT_DRIFT"

# Memory mode (the input spelling, recorded in install.env as MEMORY) → the
# provider name everything downstream reads. The inverse of install.sh's
# memory_mode_from_provider, and needed here because install.env records the
# mode while write_tfvars_from_state emits the provider: upgrade.sh and the
# Day-2 menu load the file and never pass through install.sh's parameter block,
# so without this they would generate memory_provider = "multiuser_memory" for
# a Hindsight install and the apply would delete it.
memory_provider_from_mode() {
  case "${1:-}" in
    hindsight) echo "$HINDSIGHT_MEMORY_PROVIDER" ;;
    off) echo "none" ;;
    file) echo "multiuser_memory" ;;
    *) echo "" ;;
  esac
}

# Translate install.env's MEMORY into MEMORY_PROVIDER for the front doors that
# load install.env and then generate tfvars directly (upgrade.sh, uninstall.sh,
# and install.sh's Day-2 menu).
#
# install.env and the tfvars generator spell the setting differently: the
# hand-authored input records MEMORY, while write_tfvars_from_state prefers
# MEMORY_PROVIDER (install.sh's own run exports the interview's answer there,
# and must keep winning). Without this step, an inherited MEMORY_PROVIDER in the
# shell environment (or both keys in install.env) would shadow MEMORY and
# regenerate the tfvars against the wrong store -- an apply then deleting the
# Hindsight API and its Postgres.
#
# Call after loading install.env and before anything reads the pair. Not called
# by install.sh's own run, which resolves the same precedence in its parameter
# block (PARAM_MEMORY) and exports MEMORY_PROVIDER from the interview later.
#
# Note: on these three front doors a recognised MEMORY in install.env beats
# `MEMORY_PROVIDER=… ./upgrade.sh`, and upgrade.sh has no --memory flag to
# override it with. MEMORY_PROVIDER is not a documented install.env or
# environment input (it appears nowhere in install.env.example, and
# docs/designs/memory.md names MEMORY as the recorded spelling). To force one
# for a single run, set MEMORY instead.
normalize_memory_vars() {
  local from_mode
  [ -n "${MEMORY:-}" ] || return 0
  from_mode="$(memory_provider_from_mode "${MEMORY}")"
  # An unrecognised MEMORY leaves whatever was already there rather than
  # blanking it: a typo in install.env must not silently retarget the store.
  [ -n "$from_mode" ] || return 0
  export MEMORY_PROVIDER="$from_mode"
}

# Model provider → the model the install defaults to for that provider. The
# names live in install.defaults.env; vertex_ai takes the Gemini one. No
# default for openai_compatible (the model is whatever the server serves) or
# for a LiteLLM provider slug outside the table (the install has to name it).
default_model_for_provider() {
  case "${1:-}" in
    gemini | vertex_ai) echo "$DEFAULT_MODEL_GEMINI" ;;
    openai) echo "$DEFAULT_MODEL_OPENAI" ;;
    anthropic) echo "$DEFAULT_MODEL_ANTHROPIC" ;;
    sap) echo "$DEFAULT_MODEL_SAP" ;;
    *) echo "" ;;
  esac
}

# The providers the installer and the chart know by name: a menu entry, a
# default model (openai_compatible excepted), and their own credential path.
is_table_model_provider() {
  [[ "${1:-}" =~ ^(gemini|vertex_ai|anthropic|openai|openai_compatible|sap)$ ]]
}

# Those, or any other LiteLLM provider slug (azure, bedrock, databricks, ...),
# which the chart accepts when MODEL_DEFAULT_NAME names the model and whose
# credentials arrive through LITELLM_ENV_SECRET_NAME. chatgpt is a slug the
# chart refuses by name (a subscription needs an OAuth token store it does
# not ship), so it is refused here too, before anything is built.
is_valid_model_provider() {
  [ "${1:-}" != "chatgpt" ] && { is_table_model_provider "${1:-}" || [[ "${1:-}" =~ $LITELLM_PROVIDER_SLUG_PATTERN ]]; }
}

# A provider outside the table has no default model, so the chart refuses to
# render it without one; refused here first, for the MODEL_MAX_TOKENS reason.
# $1 the provider, $2 the model.
validate_model_provider_inputs() {
  local provider="${1:-}" model="${2:-}"
  if ! is_table_model_provider "$provider" && [ -z "$model" ]; then
    print_error "MODEL_PROVIDER='${provider}' is a LiteLLM provider slug outside the installer's table, which has no default model: set --model-default-name (MODEL_DEFAULT_NAME in install.env) to the model it serves."
    return 1
  fi
}

# LITELLM_ENV_SECRET_NAME: the Secret the gateway reads as environment
# variables. Empty is allowed (nothing is mounted); anything else must be a
# name Kubernetes takes, as the chart checks. $1 the name.
validate_litellm_env_secret_name() {
  local name="${1:-}"
  if [ -n "$name" ] &&
    { [ "${#name}" -gt "$K8S_SECRET_NAME_MAX_LENGTH" ] || [[ ! "$name" =~ $K8S_SECRET_NAME_PATTERN ]]; }; then
    print_error "LITELLM_ENV_SECRET_NAME='${name}' is not a valid Kubernetes Secret name."
    return 1
  fi
}

# An OpenAI-compatible base URL → "<host> <port>", the host lowercased and an
# IPv6 literal's brackets kept, the port the scheme's default when the URL names
# none. Fails, as the chart's render does, for anything that is not http:// or
# https:// with a host and a port in range, and for userinfo, a query or a
# fragment before the path, which leave the host unreadable (and userinfo would
# put a credential in the gateway's ConfigMap). $1 the URL.
openai_compatible_url_host_port() {
  local url="${1:-}" rest authority host after_host port
  case "$url" in
    http://*) rest="${url#http://}"; port="$HTTP_DEFAULT_PORT" ;;
    https://*) rest="${url#https://}"; port="$HTTPS_DEFAULT_PORT" ;;
    *) return 1 ;;
  esac
  authority="${rest%%/*}"
  case "$authority" in *[?#@]*) return 1 ;; esac
  if [[ "$authority" =~ ^(\[[0-9A-Fa-f:.]+\])(.*)$ ]] || [[ "$authority" =~ ^([A-Za-z0-9._-]+)(.*)$ ]]; then
    host="${BASH_REMATCH[1]}"
    after_host="${BASH_REMATCH[2]}"
  else
    return 1
  fi
  if [ -n "$after_host" ]; then
    [[ "$after_host" =~ ^:([0-9]+)$ ]] || return 1
    port="${BASH_REMATCH[1]}"
    # The chart reads the port with atoi, so :0443 is 443 there; strip the
    # leading zeros here so the two agree on the port and on what it needs.
    port="${port#"${port%%[!0]*}"}"
    port="${port:-0}"
  fi
  is_tcp_port "$port" || return 1
  printf '%s %s\n' "$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')" "$port"
}

# A whole number in the TCP port range. $1 the value.
is_tcp_port() {
  [[ "${1:-}" =~ ^[0-9]{1,5}$ ]] && [ "$((10#$1))" -ge "$TCP_PORT_MIN" ] && [ "$((10#$1))" -le "$TCP_PORT_MAX" ]
}

# The namespace of the in-cluster Service a base URL's host names, or nothing
# when it names none. The chart's rule, so the two agree on which URLs need a
# target port and which need CIDRs: <svc> is a Service in the release's own
# namespace, <svc>.<ns>.svc and <svc>.<ns>.svc.cluster.local one in <ns>, and
# any other shape (a two-label host such as openrouter.ai, an IP literal) is
# not a Service. $1 the host.
openai_compatible_service_namespace() {
  local host="${1:-}"
  [[ "$host" == \[* ]] && return 0
  [[ "$host" =~ $IPV4_LITERAL_PATTERN ]] && return 0
  if [[ "$host" != *.* ]]; then
    printf '%s\n' "${NAMESPACE:-$DEFAULT_NAMESPACE}"
  elif [[ "$host" =~ $SERVICE_HOST_PATTERN ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
  fi
}

# Why the chart or the operator would refuse one egress CIDR for the gateway's
# model-server rule, or nothing when neither would: not in CIDR form, broader
# than the operator's floors, overlapping IPv4 or IPv6 link-local space, inside
# the IPv6 metadata server's /48, or IPv4-mapped. The chart fails the render
# after the cluster is built, and the operator drops the whole rule over one bad
# entry, leaving the server unreachable with no error. $1 the entry.
openai_compatible_cidr_refusal() {
  local cidr="${1:-}" address prefix
  address="${cidr%/*}"
  prefix="${cidr##*/}"
  if [ "$address" = "$cidr" ] || [[ ! "$prefix" =~ ^[0-9]{1,3}$ ]]; then
    printf "'%s' is not in CIDR form (address/prefix)" "$cidr"
    return 0
  fi
  prefix="$((10#$prefix))"
  # No leading zeros in an octet: the operator's parser refuses them.
  if [[ "$address" =~ ^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$ ]]; then
    local octet value=0 overlap_bits link_local_value=0
    for octet in "${BASH_REMATCH[@]:1}"; do
      if [ "$((10#$octet))" -gt "$IPV4_OCTET_MAX" ]; then
        printf "'%s' is not an IPv4 CIDR" "$cidr"
        return 0
      fi
      value=$(( (value << IPV4_OCTET_BITS) | 10#$octet ))
    done
    if [ "$prefix" -gt "$IPV4_ADDRESS_BITS" ]; then
      printf "'%s' is not an IPv4 CIDR" "$cidr"
      return 0
    fi
    if [ "$prefix" -lt "$OPENAI_COMPATIBLE_MIN_IPV4_PREFIX" ]; then
      printf "'%s' is broader than /%s" "$cidr" "$OPENAI_COMPATIBLE_MIN_IPV4_PREFIX"
      return 0
    fi
    for octet in ${LINK_LOCAL_IPV4_NETWORK//./ }; do
      link_local_value=$(( (link_local_value << IPV4_OCTET_BITS) | octet ))
    done
    overlap_bits="$prefix"
    [ "$overlap_bits" -le "$LINK_LOCAL_IPV4_PREFIX" ] || overlap_bits="$LINK_LOCAL_IPV4_PREFIX"
    if [ "$(( value >> (IPV4_ADDRESS_BITS - overlap_bits) ))" -eq "$(( link_local_value >> (IPV4_ADDRESS_BITS - overlap_bits) ))" ]; then
      printf "'%s' overlaps link-local %s/%s, where the metadata server answers" "$cidr" "$LINK_LOCAL_IPV4_NETWORK" "$LINK_LOCAL_IPV4_PREFIX"
    fi
    return 0
  fi
  if [[ "$address" == *:* ]]; then
    local groups
    if ! groups="$(trap - ERR; ipv6_groups "$address")" || [ "$prefix" -gt "$IPV6_ADDRESS_BITS" ]; then
      printf "'%s' is not an IPv6 CIDR" "$cidr"
      return 0
    fi
    if [ "$prefix" -lt "$OPENAI_COMPATIBLE_MIN_IPV6_PREFIX" ]; then
      printf "'%s' is broader than /%s" "$cidr" "$OPENAI_COMPATIBLE_MIN_IPV6_PREFIX"
      return 0
    fi
    # Past the /48 floor, overlapping the metadata /48 means lying inside it.
    # The IPv4-mapped test reads the address alone, as the chart does.
    if ipv6_prefixes_overlap "$groups" "$prefix" "$(ipv6_groups "$LINK_LOCAL_IPV6_NETWORK")" "$LINK_LOCAL_IPV6_PREFIX"; then
      printf "'%s' overlaps IPv6 link-local %s/%s" "$cidr" "$LINK_LOCAL_IPV6_NETWORK" "$LINK_LOCAL_IPV6_PREFIX"
    elif ipv6_prefixes_overlap "$groups" "$prefix" "$(ipv6_groups "$IPV6_METADATA_NETWORK")" "$IPV6_METADATA_PREFIX"; then
      printf "'%s' is inside %s/%s, which holds the IPv6 metadata server address %s" "$cidr" "$IPV6_METADATA_NETWORK" "$IPV6_METADATA_PREFIX" "$IPV6_METADATA_ADDRESS"
    elif ipv6_prefixes_overlap "$groups" "$IPV4_MAPPED_IPV6_PREFIX" "$(ipv6_groups "$IPV4_MAPPED_IPV6_NETWORK")" "$IPV4_MAPPED_IPV6_PREFIX"; then
      printf "'%s' is an IPv4-mapped IPv6 block, which the operator reads as the IPv4 block it maps; give that IPv4 CIDR instead" "$cidr"
    fi
    return 0
  fi
  printf "'%s' is not in CIDR form (address/prefix)" "$cidr"
}

# An IPv6 address → its eight groups as decimal numbers, space-separated, with
# "::" expanded. Fails for anything else, an embedded IPv4 tail included.
# $1 the address.
ipv6_groups() {
  local address="${1:-}" head tail group count=0 out="" missing
  [[ "$address" =~ ^[0-9A-Fa-f:]+$ ]] || return 1
  case "$address" in *::*::*) return 1 ;; esac
  # A colon at either end that is not part of "::" leaves an empty group, which
  # the chart and Go's parser refuse; bash's split would drop a trailing one.
  if [[ "$address" =~ ^:[^:] ]] || [[ "$address" =~ [^:]:$ ]]; then
    return 1
  fi
  head="$address" tail=""
  if [[ "$address" == *::* ]]; then
    head="${address%%::*}"
    tail="${address#*::}"
  fi
  local IFS=:
  # shellcheck disable=SC2206  # the split on colons is the point
  local head_groups=($head) tail_groups=($tail)
  count=$(( ${#head_groups[@]} + ${#tail_groups[@]} ))
  if [[ "$address" == *::* ]]; then
    [ "$count" -lt "$IPV6_GROUP_COUNT" ] || return 1
  else
    [ "$count" -eq "$IPV6_GROUP_COUNT" ] || return 1
  fi
  for group in ${head_groups[@]+"${head_groups[@]}"}; do
    [[ "$group" =~ ^[0-9A-Fa-f]{1,4}$ ]] || return 1
    out+="$((16#$group)) "
  done
  for ((missing = IPV6_GROUP_COUNT - count; missing > 0; missing--)); do
    out+="0 "
  done
  for group in ${tail_groups[@]+"${tail_groups[@]}"}; do
    [[ "$group" =~ ^[0-9A-Fa-f]{1,4}$ ]] || return 1
    out+="$((16#$group)) "
  done
  printf '%s\n' "${out% }"
}

# Whether two IPv6 prefixes overlap: they agree on the bits the shorter one
# fixes. $1 and $3 the groups (ipv6_groups), $2 and $4 the prefix lengths.
ipv6_prefixes_overlap() {
  local -a left_groups right_groups
  read -r -a left_groups <<< "$1"
  read -r -a right_groups <<< "$3"
  local bits="$2" index group_bits shift_by
  [ "$4" -ge "$bits" ] || bits="$4"
  for ((index = 0; index < IPV6_GROUP_COUNT && bits > 0; index++)); do
    group_bits="$bits"
    [ "$group_bits" -le "$IPV6_GROUP_BITS" ] || group_bits="$IPV6_GROUP_BITS"
    shift_by=$((IPV6_GROUP_BITS - group_bits))
    [ $(( left_groups[index] >> shift_by )) -eq $(( right_groups[index] >> shift_by )) ] || return 1
    bits=$((bits - group_bits))
  done
  return 0
}

# openai_compatible needs values the chart refuses to render without, and an
# egress shape the operator accepts, so check them before anything is built
# rather than at helm_release, after the cluster and IAM. The chart's rules:
# a model name and an http(s) base URL; an in-cluster Service needs the server
# pod's port (NetworkPolicy matches after Service translation); any other host
# needs the CIDRs it is reached at, unless it is a public endpoint on 443,
# which the gateway's existing egress rule reaches. Each CIDR is held to the
# operator's rules as well (openai_compatible_cidr_refusal). Quiet for any
# other provider. $1 provider, $2 model, $3 base URL, $4 target port,
# $5 egress CIDRs (comma- or space-separated), $6 CA bundle Secret name.
validate_openai_compatible_inputs() {
  local provider="${1:-}" model_name="${2:-}" api_base="${3:-}" target_port="${4:-}"
  local egress_cidrs="${5:-}" ca_bundle_name="${6:-}"
  [ "$provider" = "openai_compatible" ] || return 0
  if [ -z "$model_name" ]; then
    print_error "openai_compatible has no default model: set --model-default-name (MODEL_DEFAULT_NAME in install.env) to the model the server serves."
    return 1
  fi
  if [ -z "$api_base" ]; then
    print_error "openai_compatible needs the server's base URL including /v1: set --openai-compatible-api-base (OPENAI_COMPATIBLE_API_BASE in install.env)."
    return 1
  fi
  local host_port host port
  if ! host_port="$(trap - ERR; openai_compatible_url_host_port "$api_base")"; then
    # Not echoed: the userinfo this refuses may be the key itself.
    print_error "OPENAI_COMPATIBLE_API_BASE is not an http:// or https:// URL with a host, an optional port from ${TCP_PORT_MIN} to ${TCP_PORT_MAX}, and no userinfo, query or fragment before the path (a key belongs in OPENAI_COMPATIBLE_API_KEY)."
    return 1
  fi
  host="${host_port% *}"
  port="${host_port##* }"

  local cidr refusal cidr_count=0
  while IFS= read -r cidr; do
    [ -n "$cidr" ] || continue
    cidr_count=$((cidr_count + 1))
    refusal="$(openai_compatible_cidr_refusal "$cidr")"
    if [ -n "$refusal" ]; then
      print_error "OPENAI_COMPATIBLE_EGRESS_CIDRS: ${refusal}. The gateway's NetworkPolicy would drop the whole rule."
      return 1
    fi
  done <<< "$(csv_list_items "$egress_cidrs")"
  if [ "$cidr_count" -gt "$OPENAI_COMPATIBLE_MAX_EGRESS_CIDRS" ]; then
    print_error "OPENAI_COMPATIBLE_EGRESS_CIDRS lists ${cidr_count} CIDRs; the gateway's NetworkPolicy takes at most ${OPENAI_COMPATIBLE_MAX_EGRESS_CIDRS}."
    return 1
  fi

  # Checked whatever the host: only a Service reads it, but the generator
  # writes it as a bare number either way.
  if [ -n "$target_port" ] && ! is_tcp_port "$target_port"; then
    print_error "OPENAI_COMPATIBLE_TARGET_PORT='${target_port}' is not a port from ${TCP_PORT_MIN} to ${TCP_PORT_MAX}."
    return 1
  fi

  local service_namespace
  service_namespace="$(openai_compatible_service_namespace "$host")"
  if [ -z "$service_namespace" ] && [[ "$host" != \[* ]] && [[ "$host" =~ $SERVICE_SUFFIX_PATTERN ]]; then
    print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' ends like an in-cluster Service name but is not <svc>.<ns>.svc or <svc>.<ns>.svc.cluster.local, so the gateway could not be given an egress rule for it. Write the Service with both its name and its namespace."
    return 1
  fi
  if [ -n "$service_namespace" ]; then
    if [[ ! "$service_namespace" =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]]; then
      print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' names a Service in namespace '${service_namespace}', which is not a valid namespace name."
      return 1
    fi
    if [ -z "$target_port" ]; then
      print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' names an in-cluster Service: set --openai-compatible-target-port (OPENAI_COMPATIBLE_TARGET_PORT in install.env) to the server pod's port. The gateway's NetworkPolicy matches the pod's port, not the Service's."
      return 1
    fi
  elif [ "$cidr_count" -eq 0 ]; then
    # <a>.<b> is a hostname here, but it is also the short form of an
    # in-cluster Service, so a mistaken Service gets the hint -- not when <b>
    # is already "svc": that host is missing its namespace.
    local service_hint=""
    if [[ "$host" =~ $TWO_LABEL_HOST_PATTERN ]] && [[ "${host#*.}" != "svc" ]]; then
      service_hint=" If this is an in-cluster Service, write it as <svc>.<ns>.svc (${host}.svc)."
    fi
    # Any host that is not a Service ignores the port, so a set one means a
    # Service was meant (the chart refuses the same).
    if [ -n "$target_port" ]; then
      print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' is a hostname, not an in-cluster Service, so OPENAI_COMPATIBLE_TARGET_PORT is not used and no egress rule would reach the server.${service_hint}"
      return 1
    fi
    if [[ "$host" == \[* ]] || [[ "$host" =~ $PRIVATE_IPV4_LITERAL_PATTERN ]]; then
      print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' names a private or IPv6 address, which the gateway's port-${HTTPS_DEFAULT_PORT} rule does not reach: set --openai-compatible-egress-cidrs (OPENAI_COMPATIBLE_EGRESS_CIDRS in install.env) to the ranges the server is reached at."
      return 1
    fi
    if [ "$port" != "$HTTPS_DEFAULT_PORT" ]; then
      print_error "OPENAI_COMPATIBLE_API_BASE='${api_base}' is not an in-cluster Service and is reached on port ${port}: set --openai-compatible-egress-cidrs (OPENAI_COMPATIBLE_EGRESS_CIDRS in install.env) to the private ranges the server is reached at. NetworkPolicy cannot match a DNS name, and without them the gateway reaches only public addresses on ${HTTPS_DEFAULT_PORT}.${service_hint}"
      return 1
    fi
    # A two-label host on 443 may be a public endpoint or a short in-cluster
    # Service name; neither the chart nor this can tell, so it passes, as in
    # the chart's NOTES, with a warning.
    if [ -n "$service_hint" ]; then
      print_warning "OPENAI_COMPATIBLE_API_BASE='${api_base}' is read as a public hostname, so the gateway gets no egress rule for it.${service_hint}"
    fi
  fi

  # Allowed, as the chart allows it, but said: install.sh and Terraform never
  # show the chart's NOTES, where the same warning lives.
  if [ -z "$service_namespace" ] && [[ "$api_base" == http://* ]]; then
    print_warning "OPENAI_COMPATIBLE_API_BASE='${api_base}' is plain http to a server outside the cluster: prompts, which can carry cluster data, and OPENAI_COMPATIBLE_API_KEY cross the network unencrypted. Serve the endpoint over https."
  fi

  if [ -n "$ca_bundle_name" ] &&
    { [ "${#ca_bundle_name}" -gt "$K8S_SECRET_NAME_MAX_LENGTH" ] ||
      [[ ! "$ca_bundle_name" =~ $K8S_SECRET_NAME_PATTERN ]]; }; then
    print_error "OPENAI_COMPATIBLE_CA_SECRET_NAME='${ca_bundle_name}' is not a valid Kubernetes Secret name."
    return 1
  fi
}

# MODEL_MAX_TOKENS: a whole number of output tokens, 0 meaning none. Digits
# only, so a sign, a decimal point or a unit suffix is refused before it
# reaches terraform.tfvars as a bare word HCL cannot parse.
is_non_negative_integer() {
  [[ "${1:-}" =~ ^[0-9]+$ ]]
}

# LITELLM_BUDGET_USD: a non-negative amount in US dollars, digits with an
# optional decimal part, 0 meaning no ceiling. The same shape the chart's
# litellm.budget.usd schema (a number at or above 0) and the composition's
# litellm_budget validation take; refused here first, for the MODEL_MAX_TOKENS
# reason.
is_non_negative_decimal() {
  [[ "${1:-}" =~ ^[0-9]+(\.[0-9]+)?$ ]]
}

# LITELLM_BUDGET_PERIOD: a LiteLLM duration, a whole number above zero and a
# unit of s, m, h, d, w or mo, the chart's litellm.budget.period.
is_valid_litellm_budget_period() {
  [[ "${1:-}" =~ ^[1-9][0-9]*(s|m|h|d|w|mo)$ ]]
}

# LITELLM_REDACTION_IP_ACTION: what the gateway does with IP literals, the
# chart's litellm.redaction.ip.action.
is_valid_redaction_ip_action() {
  [[ "${1:-}" =~ ^(mask|pseudonym|off)$ ]]
}

# PLATFORM_AGENT_STORAGE_SIZE: a whole number of Mi, Gi or Ti above zero and at
# most 64Ti, what the composition's platform_agent_storage_size validation
# takes. The CRD's spec.storage.size takes any quantity; this is the narrower
# subset a disk is sized in. A number with more digits than the limit in Mi is
# over it in every unit, which keeps the multiply inside Bash's int64.
_platform_agent_storage_unit_mi() {
  case "${1:-}" in
    Mi) printf '%s' "$PLATFORM_AGENT_STORAGE_MI_PER_MI" ;;
    Gi) printf '%s' "$PLATFORM_AGENT_STORAGE_MI_PER_GI" ;;
    Ti) printf '%s' "$PLATFORM_AGENT_STORAGE_MI_PER_TI" ;;
    *) return 1 ;;
  esac
}

is_valid_platform_agent_storage_size() {
  [[ "${1:-}" =~ ^[1-9][0-9]*(Mi|Gi|Ti)$ ]] || return 1
  local unit="${BASH_REMATCH[1]}" number mi_per_unit
  number="${1%"$unit"}"
  [ "${#number}" -le "${#PLATFORM_AGENT_STORAGE_SIZE_MAX_MI}" ] || return 1
  mi_per_unit="$(_platform_agent_storage_unit_mi "$unit")" || return 1
  [ $((number * mi_per_unit)) -le "$PLATFORM_AGENT_STORAGE_SIZE_MAX_MI" ]
}

# PLATFORM_AGENT_SIZING_PROFILE: one of small, medium, fleet, or auto.
is_valid_platform_agent_sizing_profile() {
  local value="${1:-}" item
  for item in $PLATFORM_AGENT_SIZING_PROFILE_VALUES; do
    [ "$value" = "$item" ] && return 0
  done
  return 1
}

# Maps a visible or live cluster count to the operator's sizing tier.
sizing_tier_for_cluster_count() {
  local count="${1:-0}"
  [[ "$count" =~ ^[0-9]+$ ]] || count=0
  if [ "$count" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ]; then
    printf '%s' "$SIZING_TIER_FLEET"
  elif [ "$count" -ge "$SIZING_MEDIUM_CLUSTER_THRESHOLD" ]; then
    printf '%s' "$SIZING_TIER_MEDIUM"
  else
    printf '%s' "$SIZING_TIER_SMALL"
  fi
}

# Converts a whole Mi/Gi/Ti quantity to MiB (0 when empty or unparseable).
storage_quantity_to_mi() {
  local value="${1:-}" unit number mi_per_unit
  [[ "$value" =~ ^([1-9][0-9]*)(Mi|Gi|Ti)$ ]] || { printf '0'; return 0; }
  number="${BASH_REMATCH[1]}"
  unit="${BASH_REMATCH[2]}"
  mi_per_unit="$(_platform_agent_storage_unit_mi "$unit")" || { printf '0'; return 0; }
  printf '%s' "$((number * mi_per_unit))"
}

# Checks whether the cluster's PlatformAgent CRD declares
# spec.deployment.sizingProfile.
# Returns: 0 = supported, 1 = CRD present without field, 2 = unreadable/absent.
crd_supports_platform_agent_sizing_profile() {
  command -v kubectl >/dev/null 2>&1 || return "$CRD_PROBE_UNREADABLE_RC"
  command -v jq >/dev/null 2>&1 || return "$CRD_PROBE_UNREADABLE_RC"
  local ctx_args=() expected_ctx=""
  if [ -n "${PROJECT_ID:-}" ] && [ -n "${REGION:-}" ] && [ -n "${CLUSTER_NAME:-}" ]; then
    expected_ctx="$(gke_context_name)"
    kubectl config get-contexts "$expected_ctx" >/dev/null 2>&1 || return "$CRD_PROBE_UNREADABLE_RC"
    ctx_args=(--context "$expected_ctx")
  fi
  local crd_json
  crd_json="$(trap - ERR; kubectl ${ctx_args[@]+"${ctx_args[@]}"} get crd "$PLATFORM_AGENT_CRD_NAME" -o json --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" 2>/dev/null)" || return "$CRD_PROBE_UNREADABLE_RC"
  [ -n "$crd_json" ] || return "$CRD_PROBE_UNREADABLE_RC"
  if printf '%s' "$crd_json" | jq -e "$CRD_SIZING_PROFILE_JQ" >/dev/null 2>&1; then
    return "$CRD_PROBE_SUPPORTED_RC"
  fi
  return "$CRD_PROBE_MISSING_FIELD_RC"
}

# The value of a top-level `key = value` assignment in a terraform.tfvars file,
# unquoted, or nothing when the key is absent. Only the scalar shape the
# generator writes (write_tfvars_from_state): a quoted string or a bare
# boolean on one line, with an optional trailing comment.
tfvars_scalar() {
  local file="$1" key="$2"
  [ -r "$file" ] || return 0
  sed -n -E "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*\"?([^\"#]*[^\"# ])\"?.*$/\1/p" "$file" | head -n 1
}

# Renders the chart's footprint summary for the install terraform.tfvars
# describes, to stdout, as the chart's NOTES.txt prints it. $1 is the checkout,
# $2 the tfvars file. Fails, with the cause on stderr, when helm is missing,
# the chart is not in the checkout, a step of the probe chart's build fails
# (the probe directory is removed), or the render refuses; the caller decides
# whether that is worth more than a warning.
render_footprint_summary() {
  local repo_dir="$1" tfvars_file="$2" chart_dir probe_dir pair key value
  chart_dir="${repo_dir}/${FOOTPRINT_CHART_SUBDIR}"
  if ! command -v helm >/dev/null 2>&1; then
    echo "helm is not on PATH" >&2
    return 1
  fi
  if [ ! -f "${chart_dir}/${FOOTPRINT_HELPERS_TEMPLATE}" ] || [ ! -f "${chart_dir}/Chart.yaml" ]; then
    echo "the chart at ${chart_dir} has no Chart.yaml or ${FOOTPRINT_HELPERS_TEMPLATE}" >&2
    return 1
  fi
  probe_dir="$(trap - ERR; mktemp -d "${TMPDIR:-/tmp}/kube-agents-footprint.XXXXXX")" || return 1
  # Chart.yaml, values and files/footprint.yaml as they are; the helpers as the
  # only template beside the probe. values.schema.json comes too, so a value
  # the chart would refuse is refused here as well.
  cp "${chart_dir}/Chart.yaml" "${chart_dir}/values.yaml" "$probe_dir/" || { rm -rf "$probe_dir"; return 1; }
  [ ! -f "${chart_dir}/${FOOTPRINT_SCHEMA_FILE}" ] || cp "${chart_dir}/${FOOTPRINT_SCHEMA_FILE}" "$probe_dir/" || { rm -rf "$probe_dir"; return 1; }
  cp -R "${chart_dir}/files" "$probe_dir/files" || { rm -rf "$probe_dir"; return 1; }
  mkdir -p "$probe_dir/${FOOTPRINT_HELPERS_TEMPLATE%/*}" || { rm -rf "$probe_dir"; return 1; }
  cp "${chart_dir}/${FOOTPRINT_HELPERS_TEMPLATE}" "$probe_dir/${FOOTPRINT_HELPERS_TEMPLATE}" || { rm -rf "$probe_dir"; return 1; }
  # A ConfigMap, so the output is one YAML document helm's manifest sorter
  # reads; the block scalar keeps the summary's lines as they are.
  printf 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: %s\ndata:\n  %s: |\n{{ include "%s" . | indent %s }}\n' \
    "$FOOTPRINT_PROBE_RELEASE" "$FOOTPRINT_PROBE_KEY" "$FOOTPRINT_SUMMARY_TEMPLATE" "$FOOTPRINT_PROBE_INDENT" > "$probe_dir/${FOOTPRINT_PROBE_TEMPLATE}" \
    || { rm -rf "$probe_dir"; return 1; }
  local -a set_args=()
  while IFS= read -r pair; do
    [ -n "$pair" ] || continue
    key="${pair%%=*}"
    value="$(tfvars_scalar "$tfvars_file" "$key")"
    [ -n "$value" ] || continue
    set_args+=(--set "${pair#*=}=${value}")
  done <<< "$FOOTPRINT_TFVARS_VALUE_MAP"
  if [ "$(tfvars_scalar "$tfvars_file" "$FOOTPRINT_CLUSTER_MODE_KEY")" != "$FOOTPRINT_STANDARD_CLUSTER_MODE" ]; then
    set_args+=(--api-versions "$FOOTPRINT_AUTOPILOT_API_VERSION")
  fi
  local rendered rc=0
  rendered="$(trap - ERR; helm template "$FOOTPRINT_PROBE_RELEASE" "$probe_dir" ${set_args[@]+"${set_args[@]}"} 2>&1)" || rc=$?
  rm -rf "$probe_dir"
  if [ "$rc" -ne 0 ]; then
    printf '%s\n' "$rendered" >&2
    return "$rc"
  fi
  # The block scalar's lines, their indent removed.
  local pad
  printf -v pad '%*s' "$FOOTPRINT_PROBE_INDENT" ''
  printf '%s\n' "$rendered" | sed -n -E "/^  ${FOOTPRINT_PROBE_KEY}: \|\$/,\$ { /^  ${FOOTPRINT_PROBE_KEY}: \|\$/d; s/^${pad}//p; }"
}

# install.sh's step 11 entry for the footprint: the rendered summary, indented
# under the bullet the caller printed, or a warning naming why it could not be
# rendered. Never fails: the summary informs the confirmation and decides
# nothing, so a chart that cannot be rendered here is reported and the run goes
# on to the apply, where the same render failing is the error that stops it.
# Two things the render cannot see are said under it when they apply: a
# Standard cluster, whose bill is its node pools rather than the pod requests
# the Autopilot rates price, and chart values carried through the
# composition's extra_helm_values (TF_VAR_extra_helm_values, a -var or
# -var-file in a TF_CLI_ARGS* variable, or a variables file Terraform
# auto-loads beside the generated one), which reach the apply but not this
# render.
#
# True when extra_helm_values may reach the apply unseen: TF_VAR_extra_helm_values
# is set, a FOOTPRINT_TF_CLI_ARGS_VARS variable carries a -var-file or a -var
# naming it, or a file matching FOOTPRINT_AUTOLOADED_TFVARS_GLOBS sits beside $1.
footprint_extra_values_may_apply_unseen() {
  local tfvars_dir glob name
  [ -z "${TF_VAR_extra_helm_values:-}" ] || return 0
  for name in "${FOOTPRINT_TF_CLI_ARGS_VARS[@]}"; do
    if [[ "${!name:-}" =~ $FOOTPRINT_TF_CLI_ARGS_EXTRA_VALUES_PATTERN ]]; then
      return 0
    fi
  done
  tfvars_dir="$(dirname "$1")"
  for glob in "${FOOTPRINT_AUTOLOADED_TFVARS_GLOBS[@]}"; do
    if compgen -G "${tfvars_dir}/${glob}" >/dev/null; then
      return 0
    fi
  done
  return 1
}

# The apply goes through Terraform, which renders the chart's notes and shows
# none, so the hints name the one command that prints them afterwards.
print_footprint_summary() {
  local repo_dir="$1" tfvars_file="$2" summary err_file namespace notes_cmd
  namespace="$(tfvars_scalar "$tfvars_file" "$FOOTPRINT_NAMESPACE_KEY")"
  notes_cmd="helm get notes ${KUBE_AGENTS_HELM_RELEASE} -n ${namespace:-$FOOTPRINT_NAMESPACE_PLACEHOLDER}"
  err_file="$(trap - ERR; mktemp "${TMPDIR:-/tmp}/kube-agents-footprint-err.XXXXXX")" || return 0
  if summary="$(trap - ERR; render_footprint_summary "$repo_dir" "$tfvars_file" 2>"$err_file")"; then
    printf '%s\n' "$summary" | sed 's/^/      /'
    if [ "$(tfvars_scalar "$tfvars_file" "$FOOTPRINT_CLUSTER_MODE_KEY")" = "$FOOTPRINT_STANDARD_CLUSTER_MODE" ]; then
      print_info "This is a GKE Standard cluster: the modeled cost prices pod requests at Autopilot rates, and a Standard cluster is billed for its node pools whatever the pods request."
    fi
    if footprint_extra_values_may_apply_unseen "$tfvars_file"; then
      print_info "Chart values set through the composition's extra_helm_values are not in this figure; after the apply, '${notes_cmd}' prints it for the release as applied."
    fi
  else
    print_warning "Could not render the release footprint summary: $(tr '\n' ' ' < "$err_file" | sed 's/[[:space:]]*$//')"
    print_info "The chart's notes carry the same figures, and the apply shows none (Terraform discards them); after the apply, '${notes_cmd}' prints them."
  fi
  rm -f "$err_file"
}

# The PlatformAgent and its release, read for the scope check.
#
# Fills, for $1 namespace:
#   PLATFORM_AGENT_CR_READ      PLATFORM_AGENT_READ_OK, _NONE (no PlatformAgent
#                               type served: a cluster this chart never
#                               reached), _FAILED, or _NO_CONTEXT (the
#                               kubeconfig has no context for this cluster:
#                               nothing was asked)
#   PLATFORM_AGENT_CR_JSON      the `kubectl get platformagents -o json` list
#   PLATFORM_AGENT_RECORD_READ  _OK, _NONE (no release) or _FAILED; empty when
#                               the CR read did not answer
#   PLATFORM_AGENT_RECORD_JSON  the latest revision's values ({} with no release)
#   PLATFORM_AGENT_SERVED_JSON  the last served revision's values, only when
#                               the latest did not serve (a failed or pending
#                               upgrade); {} otherwise
#   PLATFORM_AGENT_READ_ERROR   the failed read's stderr, on one line
# A missing type and a missing release are answers, told apart from a read
# that failed by kubectl's and helm's exit status and their own error text,
# never by empty output. Caller has PROJECT_ID, REGION and CLUSTER_NAME set
# (gke_context_name).
read_platform_agent_install_state() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}" expected_ctx err_file served_rev history_json
  PLATFORM_AGENT_CR_READ="" PLATFORM_AGENT_CR_JSON="" PLATFORM_AGENT_RECORD_READ=""
  PLATFORM_AGENT_RECORD_JSON="{}" PLATFORM_AGENT_SERVED_JSON="{}"
  PLATFORM_AGENT_READ_ERROR=""
  expected_ctx="$(gke_context_name)"
  if ! kubectl config get-contexts "$expected_ctx" >/dev/null 2>&1; then
    PLATFORM_AGENT_CR_READ="$PLATFORM_AGENT_READ_NO_CONTEXT"
    return 0
  fi
  err_file="$(mktemp)"
  # `trap - ERR` for the bash 3.2 reason write_tfvars_from_state gives: the
  # misses classified below are ordinary answers, not aborts.
  if ! PLATFORM_AGENT_CR_JSON="$(trap - ERR; kubectl --context "$expected_ctx" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get platformagents.kubeagents.x-k8s.io -n "$namespace" -o json 2>"$err_file")"; then
    if grep -qiE "$KUBECTL_NO_RESOURCE_TYPE_PATTERN" "$err_file"; then
      PLATFORM_AGENT_CR_READ="$PLATFORM_AGENT_READ_NONE"
    else
      PLATFORM_AGENT_CR_READ="$PLATFORM_AGENT_READ_FAILED"
      PLATFORM_AGENT_READ_ERROR="$(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//')"
    fi
    rm -f "$err_file"
    return 0
  fi
  PLATFORM_AGENT_CR_READ="$PLATFORM_AGENT_READ_OK"
  if ! PLATFORM_AGENT_RECORD_JSON="$(trap - ERR; helm get values "$KUBE_AGENTS_HELM_RELEASE" -n "$namespace" --kube-context "$expected_ctx" -o json 2>"$err_file")"; then
    if grep -qiE "$HELM_RELEASE_NOT_FOUND_PATTERN" "$err_file"; then
      PLATFORM_AGENT_RECORD_READ="$PLATFORM_AGENT_READ_NONE"
    else
      PLATFORM_AGENT_RECORD_READ="$PLATFORM_AGENT_READ_FAILED"
      PLATFORM_AGENT_READ_ERROR="$(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//')"
    fi
    PLATFORM_AGENT_RECORD_JSON="{}"
    rm -f "$err_file"
    return 0
  fi
  PLATFORM_AGENT_RECORD_READ="$PLATFORM_AGENT_READ_OK"
  # The last revision that served, and only when the latest did not (a
  # failed or pending upgrade): its values are what the CR still holds, and
  # what Helm diffs the next render against. On a healthy release the latest
  # revision is the one record, so a hand edit that happens to restore an
  # earlier scope is still a hand edit. A history that cannot be read, or
  # parsed, names the failure in PLATFORM_AGENT_READ_ERROR: the scope check
  # compares against the latest revision alone.
  if ! history_json="$(trap - ERR; helm history "$KUBE_AGENTS_HELM_RELEASE" -n "$namespace" --kube-context "$expected_ctx" -o json 2>"$err_file")" \
    || ! served_rev="$(trap - ERR; printf '%s' "$history_json" | python3 -c '
import json, sys
statuses = sys.argv[1].split()
revisions = json.load(sys.stdin) or []
latest = max(revisions, key=lambda r: r["revision"], default=None)
served = [] if latest is None or latest.get("status") in statuses else [
    r["revision"] for r in revisions if r.get("status") in statuses
]
print(max(served) if served else "")
' "$HELM_SERVED_REVISION_STATUSES" 2>>"$err_file")"; then
    PLATFORM_AGENT_READ_ERROR="the release history did not answer: $(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//')"
    rm -f "$err_file"
    return 0
  fi
  rm -f "$err_file"
  if [ -n "$served_rev" ]; then
    if ! PLATFORM_AGENT_SERVED_JSON="$(trap - ERR; helm get values "$KUBE_AGENTS_HELM_RELEASE" -n "$namespace" --kube-context "$expected_ctx" --revision "$served_rev" -o json 2>/dev/null)"; then
      PLATFORM_AGENT_SERVED_JSON="{}"
      PLATFORM_AGENT_READ_ERROR="revision ${served_rev}, the last one that served, did not answer"
    fi
  fi
}

# Whether Slack is consumed by the A2A gateway after this apply: the
# operator's a2aSlackArmed (k8s-operator platformagent_a2a_manifests.go),
# which is Slack enabled. The gateway runs Google Chat beside it, so Chat
# does not change the answer. $1 SLACK_ENABLED.
slack_moves_to_a2a_gateway() {
  is_truthy "${1:-}"
}

# Whether Google Chat is consumed by the A2A gateway after this apply: the
# operator's a2aChatArmed (k8s-operator platformagent_a2a_manifests.go),
# Google Chat enabled. $1 GOOGLE_CHAT_ENABLED.
google_chat_moves_to_a2a_gateway() {
  is_truthy "${1:-}"
}

# The three checks behind refuse_slack_gateway_settings, one per
# setting, which the install.sh interview also uses to re-ask. Each prints
# nothing for a setting that passes.
#
# The entries of a Slack allowlist ($1) that look like emails (contain @),
# comma-joined. The list is split the way hcl_csv_list renders it.
slack_allowlist_emails() {
  local item emails=""
  while IFS= read -r item; do
    case "$item" in *@*) emails="${emails:+${emails}, }${item}" ;; esac
  done <<< "$(csv_list_items "${1:-}")"
  printf '%s' "$emails"
}

# A Slack home channel ($1), trimmed as the operator trims it (trim_go_space),
# when it is set and is not a channel id (SLACK_HOME_CHANNEL_ID_RE).
slack_home_channel_not_an_id() {
  # The C locale: under a legacy collation (glibc before 2.28) the range
  # A-Z also matches lowercase, which the gateway's rune comparison refuses.
  local LC_ALL=C
  local home
  home="$(trim_go_space "${1:-}")"
  if [ -n "$home" ] && ! [[ "$home" =~ $SLACK_HOME_CHANNEL_ID_RE ]]; then
    printf '%s' "$home"
  fi
}

# $1 with what Go's strings.TrimSpace strips (GO_TRIMSPACE_CHARS) removed
# from both ends. Byte-wise, so the result does not depend on the locale.
trim_go_space() {
  local LC_ALL=C value="${1:-}" sp trimmed=false
  until $trimmed; do
    trimmed=true
    for sp in "${GO_TRIMSPACE_CHARS[@]}"; do
      if [[ "$value" == "$sp"* ]]; then value="${value#"$sp"}"; trimmed=false; fi
      if [[ "$value" == *"$sp" ]]; then value="${value%"$sp"}"; trimmed=false; fi
    done
  done
  printf '%s' "$value"
}

# A Google Chat home channel ($1), trimmed, when it is set and is not a bare
# space name: "spaces/" and an id with no further "/". The gateway's
# gchatIsSpaceName (GchatIsSpaceName in a2a/lib/schedule_destinations.go)
# refuses anything else and leaves
# its notify route unarmed; the operator's a2aGchatHomeSpace holds the same
# rule.
gchat_home_channel_not_a_space_name() {
  local home id
  home="$(trim_go_space "${1:-}")"
  [ -n "$home" ] || return 0
  id="${home#"$GCHAT_SPACE_PREFIX"}"
  if [ "$id" = "$home" ] || [ -z "$id" ] || [[ "$id" == */* ]]; then
    printf '%s' "$home"
  fi
}

# Whether a Google Chat allowlist ($1) holds no address once split the way
# hcl_csv_list renders it, which drops blank items: the operator then renders
# allow-all for the gateway.
gchat_allowlist_is_empty() {
  [ -z "$(csv_list_items "${1:-}")" ]
}

# The number of tokens a Slack bot token ($1) holds, when it is more than
# one. The token itself is never printed.
slack_bot_token_list_count() {
  local item count=0
  while IFS= read -r item; do
    [ -n "$item" ] && count=$((count + 1))
  done <<< "$(csv_list_items "${1:-}")"
  if [ "$count" -gt 1 ]; then printf '%s' "$count"; fi
}

# True when a Slack bot token ($1), trimmed, still holds a separator: one
# token with a stray comma or space, as hand-trimming a list leaves it. The
# legacy broker drops the empty piece; the gateway takes the string whole.
slack_bot_token_has_separator() {
  local token="${1:-}"
  token="${token#"${token%%[![:space:]]*}"}"
  token="${token%"${token##*[![:space:]]}"}"
  case "$token" in *[,[:space:]]*) return 0 ;; esac
  return 1
}

# Three Slack settings that the Hermes Slack platform accepts and the A2A
# gateway does not. They are refused before the front door applies anything (#2812), and
# only when Slack moves to the gateway (slack_moves_to_a2a_gateway). Every
# failing setting is reported in one run. There is no email-to-ID lookup.
#
# - SLACK_ALLOWED_USERS is matched against member IDs (U.../W...) exactly.
#   The installer's prompt in 0.7 and 0.8 asked for "User IDs / Emails", and
#   an email matches nobody, so that person is refused after the switch. A
#   list of only emails is non-empty, so it does not fall back to allow-all.
#   The Hermes Slack platform never matched an email either.
# - SLACK_HOME_CHANNEL, when set, must be a channel id
#   (SLACK_HOME_CHANNEL_ID_RE). With anything else, a DM (D...) or a user
#   (U...), the gateway leaves its notify route unarmed, so proactive posts
#   and board-card reports stop.
# - SLACK_BOT_TOKEN must be one token. The legacy broker takes a
#   comma-separated list for several workspaces; the gateway takes the
#   string whole, Slack refuses it at auth.test, and the Slack backend
#   retries on a backoff without ever connecting. One token with a stray
#   comma or space left in it fails the same way. Only the
#   count is printed, never the value. An empty token is skipped: it is
#   recovered from the live Secret later, so the front doors call again
#   after recovery.
#
# $1 SLACK_ENABLED, $2 GOOGLE_CHAT_ENABLED (read by nothing here: the gateway
# holds Slack with Chat or without), $3 the allowlist, $4 the home channel,
# $5 the bot token. $6 is "flags" when install.sh's flags can set them too, so
# the remedy names each flag. $7 is SCOPE_CHECK_MODE_WARN for a run that
# applies nothing (upgrade.sh --plan, install.sh --dry-run): it warns, as the
# scope check does, and returns 0.
refuse_slack_gateway_settings() {
  local allowlist="${3:-}" home="${4:-}" token="${5:-}" flags="${6:-}" mode="${7:-}"
  local emails bad_home count refused=false via say=print_error lead=""
  slack_moves_to_a2a_gateway "${1:-}" || return 0
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    say=print_warning
    lead="An applying run would be refused: "
  fi
  emails="$(slack_allowlist_emails "$allowlist")"
  if [ -n "$emails" ]; then
    via="install.env"; [ "$flags" = "flags" ] && via="install.env or --slack-allowed-users"
    "$say" "${lead}SLACK_ALLOWED_USERS holds entries that look like emails: ${emails}. The A2A gateway matches this allowlist against Slack member IDs exactly (such as U0123ABCD), so an email matches nobody and the person it names would be locked out after this apply."
    print_info "Find each person's member ID in Slack: open their profile, choose ⋮ (More), then Copy member ID. Replace the emails with those IDs in ${via} and run again. Slack app setup for the A2A gateway: ${SLACK_ALLOWLIST_DOC}"
    refused=true
  fi
  bad_home="$(slack_home_channel_not_an_id "$home")"
  if [ -n "$bad_home" ]; then
    via="install.env"; [ "$flags" = "flags" ] && via="install.env or --slack-home-channel"
    "$say" "${lead}SLACK_HOME_CHANNEL is '${bad_home}', which is not a Slack channel id (C... or G...). The A2A gateway does not arm its notify route with it, so the agent's proactive posts and every board card's report back stop."
    print_info "Use the channel's id: in Slack, open the channel's details; the id is at the bottom of the About tab. Set it in ${via} and run again."
    refused=true
  fi
  count="$(slack_bot_token_list_count "$token")"
  if [ -n "$count" ]; then
    via="install.env"; [ "$flags" = "flags" ] && via="install.env or --slack-bot-token"
    "$say" "${lead}SLACK_BOT_TOKEN holds ${count} tokens, a list for several workspaces. The A2A gateway's Slack backend takes one workspace's bot token, and Slack refuses a list, so that backend retries without end and nothing answers on Slack."
    print_info "The gateway serves one Slack workspace: set SLACK_BOT_TOKEN to one workspace's bot token (xoxb-...) in ${via} and run again, or turn Slack off (SLACK_ENABLED=false)."
    refused=true
  elif slack_bot_token_has_separator "$token"; then
    via="install.env"; [ "$flags" = "flags" ] && via="install.env or --slack-bot-token"
    "$say" "${lead}SLACK_BOT_TOKEN holds one token with a comma or space left in it. The A2A gateway's Slack backend takes the value whole, and Slack refuses it, so that backend retries without end and nothing answers on Slack."
    print_info "Remove the comma or space from SLACK_BOT_TOKEN in ${via} and run again."
    refused=true
  fi
  if $refused && [ "$mode" != "$SCOPE_CHECK_MODE_WARN" ]; then return 1; fi
  return 0
}

# refuse_slack_gateway_settings on the exported keys: what install.env
# loaded, or what install.sh exported, plus a token the tfvars generator
# recovered from the live Secret. $1 and $2 are the other's $6 and $7.
refuse_slack_gateway_settings_from_env() {
  refuse_slack_gateway_settings \
    "${SLACK_ENABLED:-$DEFAULT_SLACK_ENABLED}" "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}" \
    "${SLACK_ALLOWED_USERS:-}" "${SLACK_HOME_CHANNEL:-}" "${SLACK_BOT_TOKEN:-}" "${1:-}" "${2:-}"
}

# The A2A gateway, not the agent, makes the agent's
# proactive posts (alerts, drift reports, scheduled reports), and it arms them
# only on a home channel. A reply in a conversation still arrives without one,
# so an install with none looks healthy while every unprompted post is refused
# by the gateway and kept for one digest (#3320). With two platforms on the
# gateway and one home set, the agent sends home posts to that home instead.
# The front doors warn rather than refuse: some installs want chat with no
# posts, and a CI install never posts. The operator reports the same
# state as the HomeChannelUnset condition.
#
# The install.env keys of the home channels the gateway's chat backends lack,
# one per line, Google Chat first as in the operator's condition, or nothing:
# $1 SLACK_ENABLED, $2 GOOGLE_CHAT_ENABLED, $3 SLACK_HOME_CHANNEL, $4
# GOOGLE_CHAT_HOME_CHANNEL. The backends follow the operator: the gateway
# holds each platform that is enabled (google_chat_moves_to_a2a_gateway,
# slack_moves_to_a2a_gateway).
gateway_home_channel_unset_key() {
  local home
  if google_chat_moves_to_a2a_gateway "${2:-}"; then
    home="${4:-}"
    home="$(trim_go_space "$home")"
    [ -n "$home" ] || printf '%s\n' GOOGLE_CHAT_HOME_CHANNEL
  fi
  if slack_moves_to_a2a_gateway "${1:-}"; then
    home="${3:-}"
    home="$(trim_go_space "$home")"
    [ -n "$home" ] || printf '%s\n' SLACK_HOME_CHANNEL
  fi
  return 0
}

# The gateway platform that has a home channel, as the operator names it in
# the HomeChannelUnset condition, or nothing: gateway_home_channel_unset_key's
# four arguments. Google Chat first, as the agent picks where home posts go
# (chat_notify.routed_platforms). A Chat home counts only as a space name, and
# a Slack home only as a channel id: the gateway arms no route for anything
# else (the operator's slackChannelID). It cannot see a Slack channel or a
# Chat space the gateway learned from a mention, which only the cluster
# records: with one learned, the warning for the other platform still says the
# gateway keeps its posts, while the agent sends them to the learned home.
# Called when a key is unset, so the platform it prints is the other one.
gateway_home_channel_set_platform() {
  local home
  if google_chat_moves_to_a2a_gateway "${2:-}"; then
    home="$(trim_go_space "${4:-}")"
    if [ -n "$home" ] && [ -z "$(gchat_home_channel_not_a_space_name "$home")" ]; then
      printf '%s' "$GATEWAY_HOME_CHANNEL_GCHAT_PLATFORM"
      return 0
    fi
  fi
  if slack_moves_to_a2a_gateway "${1:-}"; then
    home="$(trim_go_space "${3:-}")"
    if [ -n "$home" ] && [ -z "$(slack_home_channel_not_an_id "$home")" ]; then
      printf '%s' "$GATEWAY_HOME_CHANNEL_SLACK_PLATFORM"
    fi
  fi
  return 0
}

# The warning for one of those keys ($1), one line. $2 is
# gateway_home_channel_set_platform's answer: the agent sends home posts to every
# routed platform with a home channel, so with one set the posts go there, and
# the gateway keeps them only when no platform has one.
gateway_home_channel_unset_message() {
  if [ -n "${2:-}" ]; then
    printf '%s' "${1} is empty, and the A2A gateway posts the agent's alerts, drift reports and scheduled reports only to a home channel, so until one is set they go to ${2}'s home channel meanwhile; replies in a conversation still arrive. The PlatformAgent carries the HomeChannelUnset condition until it is set."
    return 0
  fi
  printf '%s' "${1} is empty, and the A2A gateway posts the agent's alerts, drift reports and scheduled reports only to a home channel, so until one is set it refuses them and keeps them for one digest; replies in a conversation still arrive. The PlatformAgent carries the HomeChannelUnset condition until it is set."
}

# What to set for that key ($1); $2 is "flags" when install.sh's flags can
# set it too.
gateway_home_channel_unset_remedy() {
  local via="install.env"
  case "${1:-}" in
    SLACK_HOME_CHANNEL)
      [ "${2:-}" = "flags" ] && via="install.env or --slack-home-channel"
      printf '%s' "Set SLACK_HOME_CHANNEL to a channel id (C... or G..., at the bottom of the channel details' About tab) in ${via} and run again, with the app invited to that channel; or, under homeChannelPolicy auto (the default), mention the agent once, top-level, in the channel you want. Slack app setup: ${SLACK_HOME_CHANNEL_DOC}"
      ;;
    GOOGLE_CHAT_HOME_CHANNEL)
      [ "${2:-}" = "flags" ] && via="install.env or --google-chat-home-channel"
      printf '%s' "Set GOOGLE_CHAT_HOME_CHANNEL to a space name (spaces/<id>, from the space's URL) in ${via} and run again, with the app added to that space; or, under homeChannelPolicy auto (the default), mention the agent once, top-level, in the named space you want."
      ;;
  esac
}

# Set by warn_gateway_home_channel_unset, and again by install.sh after the
# apply, so the front door's closing summary can say it again where the
# reader of a non-interactive run's log will see it. One key per line.
GATEWAY_HOME_CHANNEL_UNSET_KEY=""
# Set beside it: gateway_home_channel_set_platform's answer for the same apply.
GATEWAY_HOME_CHANNEL_SET_PLATFORM=""

# Warns for each of the gateway's chat backends the apply leaves without a
# home channel, and records the keys for the closing summary. Takes
# gateway_home_channel_unset_key's four arguments, then "flags" as $5. Never
# refuses.
warn_gateway_home_channel_unset() {
  local key
  GATEWAY_HOME_CHANNEL_UNSET_KEY="$(gateway_home_channel_unset_key "${1:-}" "${2:-}" "${3:-}" "${4:-}")"
  GATEWAY_HOME_CHANNEL_SET_PLATFORM="$(gateway_home_channel_set_platform "${1:-}" "${2:-}" "${3:-}" "${4:-}")"
  for key in $GATEWAY_HOME_CHANNEL_UNSET_KEY; do
    print_warning "$(gateway_home_channel_unset_message "$key" "$GATEWAY_HOME_CHANNEL_SET_PLATFORM")"
    print_info "$(gateway_home_channel_unset_remedy "$key" "${5:-}")"
  done
  return 0
}

# warn_gateway_home_channel_unset on the exported keys; $1 is its $5.
warn_gateway_home_channel_unset_from_env() {
  warn_gateway_home_channel_unset \
    "${SLACK_ENABLED:-$DEFAULT_SLACK_ENABLED}" "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}" \
    "${SLACK_HOME_CHANNEL:-}" "${GOOGLE_CHAT_HOME_CHANNEL:-}" "${1:-}"
}

# The closing summary's block, when warn_gateway_home_channel_unset found a key
# empty: printed last, so a non-interactive log ends on it. $1 "flags".
print_gateway_home_channel_unset_summary() {
  local key
  [ -n "$GATEWAY_HOME_CHANNEL_UNSET_KEY" ] || return 0
  echo ""
  for key in $GATEWAY_HOME_CHANNEL_UNSET_KEY; do
    print_warning "No home channel: proactive posts are not delivered there yet. $(gateway_home_channel_unset_message "$key" "$GATEWAY_HOME_CHANNEL_SET_PLATFORM")"
    print_info "$(gateway_home_channel_unset_remedy "$key" "${1:-}")"
  done
}

# Set by print_chat_setup_checklists: "true" when it printed a checklist.
CHAT_SETUP_CHECKLIST_PRINTED="false"

# The commands that print the chat setup checklist for each chat platform that
# is on, one per line, for a reader to paste later. They name the run's
# install.env, which need not be the checkout's; the front door has made
# INSTALL_ENV_FILE absolute. They name the printers beside this file, unless
# the caller's copy of it is removed when it exits (upgrade.sh on a temporary
# engine): that caller sets CHAT_CHECKLIST_TEMP_ENGINE_RELEASE to the release it
# applied, and the commands run from a checkout at that release instead.
print_chat_checklist_commands() {
  local printers
  if [ -n "${CHAT_CHECKLIST_TEMP_ENGINE_RELEASE:-}" ]; then
    printers="$CHAT_CHECKLIST_CHECKOUT_PRINTERS_DIR"
    echo "    From a kube-agents checkout at ${CHAT_CHECKLIST_TEMP_ENGINE_RELEASE} (this run's copy was temporary):"
  else
    printers="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi
  if is_truthy "${GOOGLE_CHAT_ENABLED:-}"; then
    printf '    KUBE_AGENTS_INSTALL_ENV=%q bash %q\n' "${INSTALL_ENV_FILE:-}" "${printers}/print_instructions_gchat.sh"
  fi
  if is_truthy "${SLACK_ENABLED:-}"; then
    printf '    KUBE_AGENTS_INSTALL_ENV=%q bash %q\n' "${INSTALL_ENV_FILE:-}" "${printers}/print_instructions_slack.sh"
  fi
  return 0
}

# The chat setup checklists after an apply, and the closing summary's key.
# The chat keys, NAMESPACE, PROJECT_NUMBER and INSTALL_ENV_FILE are read from
# the environment the apply rendered from, which every caller has exported by
# then; what the apply used wins over install.env in the printers. Returns 0
# whatever it printed, because the front doors call it bare under set -e.
# shellcheck disable=SC2034  # both globals are read by install.sh
print_chat_setup_checklists() {
  local printers failed="false"
  printers="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  CHAT_SETUP_CHECKLIST_PRINTED="false"
  GATEWAY_HOME_CHANNEL_UNSET_KEY="$(gateway_home_channel_unset_key "${SLACK_ENABLED:-}" \
    "${GOOGLE_CHAT_ENABLED:-}" "${SLACK_HOME_CHANNEL:-}" "${GOOGLE_CHAT_HOME_CHANNEL:-}")"
  GATEWAY_HOME_CHANNEL_SET_PLATFORM="$(gateway_home_channel_set_platform "${SLACK_ENABLED:-}" \
    "${GOOGLE_CHAT_ENABLED:-}" "${SLACK_HOME_CHANNEL:-}" "${GOOGLE_CHAT_HOME_CHANNEL:-}")"
  # --dry-run: a printer changes nothing, yet load_state would otherwise ask
  # for REGISTRY_PREFIX on a terminal when no file records it, and write it to
  # vars.sh, which no front door writes.
  if is_truthy "${GOOGLE_CHAT_ENABLED:-}"; then
    echo ""
    KUBE_AGENTS_INSTALL_ENV="${INSTALL_ENV_FILE:-}" \
      GCHAT_STEPS_GOOGLE_CHAT_ENABLED="${GOOGLE_CHAT_ENABLED:-}" \
      GCHAT_STEPS_CHAT_PROJECT_ID="${CHAT_PROJECT_ID:-}" \
      GCHAT_STEPS_CHAT_MANAGE_PROJECT="${CHAT_MANAGE_PROJECT:-}" \
      GCHAT_STEPS_CHAT_PROJECT_NUMBER="${CHAT_PROJECT_NUMBER:-}" \
      GCHAT_STEPS_CHAT_GSA_NAME="${CHAT_GSA_NAME:-}" \
      GCHAT_STEPS_HOME_CHANNEL="${GOOGLE_CHAT_HOME_CHANNEL:-}" \
      GCHAT_STEPS_ALLOWED_USERS="${ALLOWED_USERS:-}" \
      GCHAT_STEPS_TOPIC_NAME="${CHAT_TOPIC_NAME:-}" \
      GCHAT_STEPS_SUB_NAME="${CHAT_SUB_NAME:-}" \
      bash "${printers}/print_instructions_gchat.sh" --dry-run || failed="true"
    CHAT_SETUP_CHECKLIST_PRINTED="true"
  fi
  if is_truthy "${SLACK_ENABLED:-}"; then
    echo ""
    KUBE_AGENTS_INSTALL_ENV="${INSTALL_ENV_FILE:-}" \
      SLACK_STEPS_SLACK_ENABLED="${SLACK_ENABLED:-}" \
      SLACK_STEPS_HOME_CHANNEL="${SLACK_HOME_CHANNEL:-}" \
      SLACK_STEPS_NAMESPACE="${NAMESPACE:-}" \
      bash "${printers}/print_instructions_slack.sh" --dry-run || failed="true"
    CHAT_SETUP_CHECKLIST_PRINTED="true"
  fi
  if [ "$failed" = "true" ]; then
    print_warning "A chat setup checklist did not print in full. Show it again with:"
    print_chat_checklist_commands
  fi
  return 0
}

# The GCP IAM role bundles the install knows how to grant. Kubernetes RBAC is
# read-only in every one of them; see the site's reference/security-and-iam.
is_valid_permission_set() {
  [[ "${1:-}" =~ ^(read-only|custom)$ ]]
}

# Accept a permission set, or report why not and return non-zero. Every front
# door routes its check through here so the three of them cannot drift into
# accepting different vocabularies -- and so the one value that needs an
# explanation gets the same one everywhere.
#
# `gke-admin` was removed rather than deprecated because it did not merely widen
# the ceiling, it removed one. GKE authorizes an action if EITHER IAM or
# Kubernetes RBAC allows it, so a GSA holding roles/container.admin is authorized
# by IAM no matter how narrow the KSA's RBAC is -- and roles/container.admin is
# the one predefined GKE role carrying container.clusters.impersonate. GKE grants
# IAM roles at the project level (a cluster is not a resource an IAM policy can
# attach to), so that impersonation covers every cluster in the project and the
# grant cannot be narrowed to one. An operator who genuinely needs broad roles
# uses `custom` and lists them, which makes the grant explicit and reviewable
# instead of hiding it behind one word.
#
# The removed value is named separately from the generic error so that a cached
# vars.sh, a GitHub environment variable, or a --permission-set flag written
# before the removal fails with an explanation rather than a bare "invalid".
# Follows this file's contract: the caller defines print_error.
require_supported_permission_set() {
  # Normalised here rather than left to the caller. common.sh trims and
  # lowercases before calling; install.sh passes --permission-set through raw,
  # so without this `--permission-set=GKE-ADMIN` fell past the named arm and
  # got the generic "invalid" instead of the explanation this function exists
  # to give. The uppercase spelling is not hypothetical: it is what a GitHub
  # environment variable or a hand-edited vars.sh tends to carry.
  local value
  value=$(printf '%s' "${1:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
  if [ "$value" = "gke-admin" ]; then
    print_error "The 'gke-admin' permission set has been removed: roles/container.admin authorizes the agent through IAM regardless of its Kubernetes RBAC, and the container.clusters.impersonate it carries applies to every cluster in the project. Use 'read-only', or 'custom' with an explicit role list if you accept that risk."
    return 1
  fi
  if ! is_valid_permission_set "$value"; then
    print_error "Invalid Platform Agent Permission Set '$value'. Must be one of: read-only, custom."
    return 1
  fi
  return 0
}

# Roles that hand the agent the authority the removed `gke-admin` bundle did.
# Kept in step with FORBIDDEN_ROLES in tests/test_agent_iam_ceiling.py, which is
# what asserts no built-in set grants any of them.
OVERREACHING_AGENT_ROLES="roles/container.admin roles/container.clusterAdmin roles/container.developer roles/container.hostServiceAgentUser roles/monitoring.admin roles/logging.admin roles/owner roles/editor roles/iam.serviceAccountTokenCreator"

# Warn when a `custom` role list reaches the ceiling `gke-admin` was removed for.
#
# `custom` is the supported way to widen, and the argument for it is that naming
# each role puts the grant somewhere a reviewer sees it. That argument does not
# hold on the installer path: --custom-roles goes into a machine-generated
# terraform.tfvars nobody opens, so `--permission-set=custom
# --custom-roles="roles/container.admin"` reaches IAM-identical authority to the
# bundle that was removed, silently. This does not refuse it -- an operator who
# means it is entitled to it -- it just declines to let it happen quietly.
#
# Returns 0 always: this is a warning, not a gate. Caller defines print_warning.
warn_on_overreaching_custom_roles() {
  local roles="${1:-}"
  local found=""
  local role listed
  for role in $OVERREACHING_AGENT_ROLES; do
    for listed in ${roles//,/ }; do
      if [ "$listed" = "$role" ]; then
        found="${found}${found:+, }${role}"
      fi
    done
  done
  if [ -n "$found" ]; then
    print_warning "The custom role list grants ${found}. GKE authorizes on either IAM or Kubernetes RBAC, so a role like roles/container.admin authorizes the agent through IAM regardless of how narrow its Kubernetes RBAC is -- this is the authority the removed 'gke-admin' set granted, reached the long way round. Continuing; grant it only if you mean to."
  fi
  return 0
}

# The cluster shapes the gke-cluster module can build. Matches the module's own
# variable validation, so a bad value fails at the interview rather than at
# terraform validate with the cluster interview already paid for.
# True when a location names a region (us-central1) rather than a zone
# (us-central1-a). Autopilot clusters are regional, so this is what decides
# whether the default shape is creatable at a given location. One home for the
# pattern: install.sh both demotes the default and validates an explicit
# --gke-cluster-mode against it, and the two must agree.
location_is_region() {
  [[ "${1:-}" =~ ^[a-z]+-[a-z]+[0-9]+$ ]]
}

is_valid_cluster_mode() {
  [[ "${1:-}" =~ ^(autopilot|standard)$ ]]
}

# ─── Boolean Parsing ──────────────────────────────────────────────────────────
# Interpret a value as a boolean toggle. Returns 0 (success) for common
# affirmative spellings and 1 otherwise. Matching is case-insensitive and
# surrounding whitespace is ignored, so all of the following are truthy:
#   true, yes, y, 1, on  (in any letter case, e.g. "True", "YES", "On")
# Everything else — including false, no, n, 0, off, and empty/unset — is falsy.
is_truthy() {
  local val="${1:-}"
  val="${val//[[:space:]]/}"
  case "$val" in
    [Tt][Rr][Uu][Ee] | [Yy][Ee][Ss] | [Yy] | 1 | [Oo][Nn]) return 0 ;;
    *) return 1 ;;
  esac
}

# A spelling is_truthy reads as true, or one that plainly means false. For a
# security toggle whose off state must not be reachable by a typo.
is_bool_spelling() {
  is_truthy "${1:-}" && return 0
  local val="${1:-}"
  val="${val//[[:space:]]/}"
  case "$val" in
    [Ff][Aa][Ll][Ss][Ee] | [Nn][Oo] | [Nn] | 0 | [Oo][Ff][Ff]) return 0 ;;
    *) return 1 ;;
  esac
}

# Checks if GKE databaseEncryption.state is a valid CMEK-encrypted state.
#   - ENCRYPTED: Standard CMEK database encryption state in GKE
#   - ALL_OBJECTS_ENCRYPTION_ENABLED: GKE 1.35+ Application-layer Secrets Encryption
is_valid_cmek_encryption_state() {
  local state="${1:-}"
  local valid_states=(
    "ENCRYPTED"
    "ALL_OBJECTS_ENCRYPTION_ENABLED"
  )

  for valid in "${valid_states[@]}"; do
    if [ "$state" = "$valid" ]; then
      return 0
    fi
  done
  return 1
}

# ─── GKE Version Comparison ───────────────────────────────────────────────────
# The first GKE version whose Autopilot clusters ship the gvisor RuntimeClass:
# https://cloud.google.com/kubernetes-engine/docs/how-to/sandbox-pods
GVISOR_AUTOPILOT_MIN_VERSION="1.27.4-gke.800"

# True when GKE version $1 is at or above $2. `sort -V` reads both the dotted
# fields and the -gke.N suffix numerically, so it puts gke.800 below gke.1500
# where a lexical compare does the opposite. Callers check the version's shape
# themselves: an unparseable string here is "unknown", not "too old", and the
# two deserve different answers.
gke_version_at_least() {
  local have="${1:-}" want="${2:-}"
  [ "$have" = "$want" ] ||
    [ "$(printf '%s\n%s\n' "$have" "$want" | sort -V | head -n1)" = "$want" ]
}

retry() {
  local max_retries=$1
  local delay=$2
  shift 2
  local count=0

  while [ $count -lt $max_retries ]; do
    count=$((count + 1))
    if "$@"; then
      return 0
    fi
    if [ $count -lt $max_retries ]; then
      echo -e "  ⚠ [Retry $count/$max_retries] Waiting ${delay}s before next attempt..." >&2
      sleep "$delay"
    fi
  done

  return 1
}

# ─── install.env: the hand-authored install configuration ─────────────────────
# The input every front door reads. install.sh carries its own copy of this
# loader because it must run before its parameter block and has to work as a
# standalone curl | bash download with no checkout to source from; the two are
# kept in step by tests/test_install_script.py. upgrade.sh and uninstall.sh use
# these.
#
# Where the file is, given a repository directory. An explicit
# KUBE_AGENTS_INSTALL_ENV wins, which is how CI renders one from its own
# variables rather than keeping install state on an ephemeral runner.
default_install_env_file() {
  local repo_dir="${1:-.}"
  if [ -n "${KUBE_AGENTS_INSTALL_ENV:-}" ]; then
    echo "${KUBE_AGENTS_INSTALL_ENV}"
    return 0
  fi
  echo "${repo_dir}/install.env"
}

# Load it into the environment. `set -a` rather than a K=V parser because these
# values have to reach write_tfvars_from_state and the TF_VAR_* handoff at the
# end of it, both of which read the environment: a conventional dotenv without
# `export` would parse and then not travel.
#
# Returns 1 when there is no file, so a caller can tell "nothing to load" from
# "loaded". A file that exists but does not parse is fatal — continuing would
# provision from defaults, which is the failure this whole input model exists
# to remove.
load_install_env() {
  local file="${1:-}"
  # NAMESPACE reaches terraform.tfvars, and it is a name kubectl tooling
  # commonly exports. Only install.env may set it: a value inherited from the
  # shell would put a fresh release into a namespace the agent's fixed gateway
  # endpoint does not serve, and record nothing that says why. Cleared before
  # the file is read (and whether or not there is one), so the file's own key
  # is the only way in.
  unset NAMESPACE
  # The scope keys likewise: they render into the PlatformAgent, and only
  # install.sh's first install records them, so on upgrade.sh, uninstall.sh
  # and the Day-2 menu the file is the only way in. A value inherited from the
  # shell would declare a project the file does not record, and the next run
  # from a clean shell would drop it again and retire its profiles.
  unset SCOPE_PROJECTS SCOPE_FOLDERS SCOPE_ORGANIZATIONS SCOPE_SHARED_VPC_HOSTS SCOPE_METRICS_SCOPES SCOPE_MAX_PROJECTS SCOPE_EXCLUDE_PROJECTS SCOPE_EXCLUDE_CLUSTERS
  # The scoped service account pool's switch and cap for the same reason: an
  # inherited SCOPED_SA_POOL_ENABLED=true would arm the pool for one run, on
  # accounts the next run from a clean shell deletes again.
  unset SCOPED_SA_POOL_ENABLED SCOPED_SA_POOL_MAX_ACCOUNTS
  # The data volume size too: an inherited PLATFORM_AGENT_STORAGE_SIZE would
  # grow both data claims for one run, and the next run from a clean shell
  # would drop the field again, leaving claims larger than the CR says.
  unset PLATFORM_AGENT_STORAGE_SIZE
  # The runtime sizing profile too: once install.env exists, only install.env
  # (or an explicit front-door flag) sets it.
  unset PLATFORM_AGENT_SIZING_PROFILE
  # The GitOps forge keys too: an inherited GITOPS_FORGE=gitlab would render a
  # GitLab forge, and drop the GitHub alias and minter, for one run of an
  # install the file records as GitHub, and an inherited GITOPS_HOST would
  # move a GitHub install to a GitHub Enterprise Server. --gitops-forge and
  # --gitops-host are the per-run way in.
  unset GITOPS_FORGE GITOPS_HOST GITLAB_TOKEN_SECRET GITOPS_CA_SECRET GITOPS_IDENTITY \
    GITOPS_SWITCH_FROM_FORGE GITOPS_SWITCH_FROM_SECRET
  [ -n "$file" ] && [ -f "$file" ] || return 1
  # Checked before sourcing: a stray quote would otherwise abort the caller
  # through its ERR trap with a bash parse error naming no file.
  if ! bash -n "$file" 2>/dev/null; then
    print_error "Install configuration '$file' is not valid shell and could not be loaded."
    print_info "Each line is NAME=value; quote any value containing spaces."
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$file"
  set +a
  note_ignored_platform_agent_mode_key "$file"
  return 0
}

# PLATFORM_AGENT_MODE is read and ignored: a file from before every install
# ran the A2A stack still assigns it, and a loader says so once rather than
# refuse the file or apply anything from the key. Detected from the file, not
# the variable, so a shell export says nothing; the variable is unset either
# way, as the loaders do for every key only the file may set, so nothing
# downstream can read it. $1 the install.env just loaded. Caller defines
# print_info.
note_ignored_platform_agent_mode_key() {
  local file="${1:-}"
  unset PLATFORM_AGENT_MODE
  [ "$PLATFORM_AGENT_MODE_IGNORED_NOTED" != "true" ] || return 0
  [ -n "$file" ] && [ -f "$file" ] || return 0
  grep -Eq "^[[:space:]]*(export[[:space:]]+)?PLATFORM_AGENT_MODE=" "$file" 2>/dev/null || return 0
  PLATFORM_AGENT_MODE_IGNORED_NOTED="true"
  print_info "${file} ${PLATFORM_AGENT_MODE_IGNORED_NOTICE}"
}

# ─── install.env Persistence ──────────────────────────────────────────────────
# Rewrite ONE key in install.env, leaving every other line -- including the
# operator's comments and ordering -- exactly as it was. INSTALL_ENV_FILE must
# be set by the caller.
#
# The Day-2 control panel is the only caller, and the one place that may edit
# any key here: "Save & Apply Configuration Changes" is an explicit instruction
# to record a change, not the installer quietly overwriting an input. install.sh
# itself writes only as scripts/installer/README.md ("install.env") lists: the
# file on a first install, a chat key it lacks, and the GitOps keys a run
# applies differently.
#
# No `export` keyword in the output: install.env is a dotenv, loaded with
# `set -a`. The value is still %q-quoted, so spaces and quotes survive.
save_env_var() {
  local var_name=$1
  local var_val=$2
  export "${var_name}=${var_val}"

  local old_umask
  old_umask=$(umask)
  umask 077

  if [ -f "$INSTALL_ENV_FILE" ]; then
    chmod 600 "$INSTALL_ENV_FILE" 2>/dev/null || true
    # Drops the previous assignment whichever spelling it used, so a file
    # migrated from vars.sh does not end up carrying both.
    grep -E -v "^[[:space:]]*(export[[:space:]]+)?${var_name}=" "$INSTALL_ENV_FILE" \
      > "$INSTALL_ENV_FILE.tmp" 2>/dev/null || true
    chmod 600 "$INSTALL_ENV_FILE.tmp" 2>/dev/null || true
    mv "$INSTALL_ENV_FILE.tmp" "$INSTALL_ENV_FILE"
  fi
  printf "%s=%q\n" "$var_name" "$var_val" >> "$INSTALL_ENV_FILE"
  chmod 600 "$INSTALL_ENV_FILE" 2>/dev/null || true

  umask "$old_umask"
}

# The same, for a credential. PERSIST_SECRETS_ON_DISK=false keeps it out of the
# file and removes any copy already there, while still exporting it for this
# run -- the live Secret is its home, and write_tfvars_from_state recovers it.
save_secret_env_var() {
  local var_name=$1
  local var_val=$2
  export "${var_name}=${var_val}"
  if is_truthy "${PERSIST_SECRETS_ON_DISK:-$DEFAULT_PERSIST_SECRETS_ON_DISK}"; then
    save_env_var "$var_name" "$var_val"
  elif [ -f "$INSTALL_ENV_FILE" ]; then
    local old_umask
    old_umask=$(umask)
    umask 077
    chmod 600 "$INSTALL_ENV_FILE" 2>/dev/null || true
    grep -E -v "^[[:space:]]*(export[[:space:]]+)?${var_name}=" "$INSTALL_ENV_FILE" \
      > "$INSTALL_ENV_FILE.tmp" 2>/dev/null || true
    chmod 600 "$INSTALL_ENV_FILE.tmp" 2>/dev/null || true
    mv "$INSTALL_ENV_FILE.tmp" "$INSTALL_ENV_FILE"
    chmod 600 "$INSTALL_ENV_FILE" 2>/dev/null || true
    umask "$old_umask"
  fi
}

# ─── Operator-supplied paths ──────────────────────────────────────────────────
# Expands a leading ~ in an operator-supplied path.
#
# `${path/#\~/$HOME}` looks equivalent and is not: the replacement expands
# $HOME whether or not the pattern matched, so under `set -Eeuo pipefail` an
# ordinary absolute path aborted the caller with `HOME: unbound variable`
# whenever HOME happened to be unset. install.sh's kube_agents_clone_dir is a
# function rather than a constant for the same reason, and names the same
# environments: a systemd system unit, or a container with no passwd entry.
#
# So HOME is read only when there is a ~ to resolve, and when it is genuinely
# needed and missing the failure names the path that could not be expanded
# rather than the variable the operator never set.
#
# Per this file's contract the caller owns print_error, and because callers
# read this function's stdout the message is redirected to stderr; the failure
# travels by return code. Note that a ~ usually never reaches here at all --
# an unquoted one on the command line is expanded by the operator's own shell
# before the installer sees it. What does reach here is a quoted flag value or
# a path read out of install.env.
expand_tilde_path() {
  local path="$1"
  case "$path" in
    # The slash sits outside the quotes so shellcheck's SC2088 stays enforced in
    # this block rather than being suppressed across it. The tilde stays quoted
    # because the pattern has to match one the shell did not expand.
    "~" | "~"/*)
      if [ -z "${HOME:-}" ]; then
        print_error "Cannot expand '~' in '${path}': HOME is unset. Pass an absolute path instead." >&2
        return 1
      fi
      printf '%s' "${HOME}${path#\~}"
      ;;
    *)
      printf '%s' "$path"
      ;;
  esac
}

# ─── GitOps repository input names ────────────────────────────────────────────
# The installer's GitOps coordinates are GITOPS_ORG / GITOPS_REPO. They used to
# be GITHUB_ORG / GITHUB_REPO, which collided with two other things that mean
# something else:
#
#   - GH_ORG / GH_REPO on the rc and nightly environments name the RELEASE
#     repository (gke-labs/kube-agents), read by scripts/release/common.sh.
#     GITOPS_ORG / GITOPS_REPO there name the GitOps repository. A workflow
#     wiring the installer therefore had to write
#     `GITHUB_ORG: ${{ vars.GITOPS_ORG }}`, which reads like a mistake and
#     invites someone to "fix" it to vars.GH_ORG -- scoping a live GitHub App
#     token at the release repository.
#   - tests/e2e declares GITHUB_ORG / GITHUB_REPO for the repository a TEST
#     acts on. Those keep their names; only the installer's inputs move.
#
# Call this once, after the install configuration is loaded and before anything
# reads the coordinates. One home for the fallback, so no reader needs to know
# both spellings.
normalize_gitops_repo_vars() {
  if [ -z "${GITOPS_ORG:-}" ] && [ -n "${GITHUB_ORG:-}" ]; then
    export GITOPS_ORG="${GITHUB_ORG}"
    print_warning "GITHUB_ORG is deprecated as an installer input; rename it to GITOPS_ORG (it still works this release)."
  fi
  if [ -z "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_REPO:-}" ]; then
    export GITOPS_REPO="${GITHUB_REPO}"
    print_warning "GITHUB_REPO is deprecated as an installer input; rename it to GITOPS_REPO (it still works this release)."
  fi
  # Exported back under the old names too. The agent runtime, the chart values
  # and k8s-operator/config/integrations/github all still speak GITHUB_*, and
  # this is one release of overlap rather than a second source of truth: the
  # value always comes from GITOPS_*.
  export GITHUB_ORG="${GITOPS_ORG:-}"
  export GITHUB_REPO="${GITOPS_REPO:-}"
}

# ─── Identity input names ─────────────────────────────────────────────────────
# PLATFORM_AGENT_GSA_NAME is the install.env key for the agent's service
# account id. For the one release before it existed, the documented way to
# name a second install's account was TF_VAR_agent_service_account_id in
# install.env -- a Terraform variable rather than an installer input, which
# the generated terraform.tfvars now outranks. Honoured for one release, with
# a warning, the way GITHUB_ORG was; the generator calls this first so every
# front door agrees.
normalize_identity_vars() {
  if [ -z "${PLATFORM_AGENT_GSA_NAME:-}" ] && [ -n "${TF_VAR_agent_service_account_id:-}" ]; then
    export PLATFORM_AGENT_GSA_NAME="${TF_VAR_agent_service_account_id}"
    print_warning "TF_VAR_agent_service_account_id is deprecated as an installer input; rename it to PLATFORM_AGENT_GSA_NAME in install.env (it still works this release)."
  fi
}

# ─── Dev Scratch State Persistence (scripts/installer/vars.sh) ────────────────
# No installer front door reads or writes vars.sh any more (install.env is the
# sole install configuration). These helpers stay only for the dev scripts under
# scripts/dev/, which record throwaway scratch state (such as
# DEV_ARTIFACT_REGISTRY_CREATED) into scripts/installer/vars.sh through
# common.sh's init_var helpers. VARS_FILE must be set by the caller.
save_var() {
  local var_name=$1
  local var_val=$2
  export "${var_name}=${var_val}"
  if [ "${DRY_RUN:-0}" -eq 1 ]; then
    return 0
  fi

  local old_umask
  old_umask=$(umask)
  umask 077

  if [ -f "$VARS_FILE" ]; then
    chmod 600 "$VARS_FILE" 2>/dev/null || true
    grep -E -v "^[[:space:]]*export[[:space:]]+${var_name}=" "$VARS_FILE" > "$VARS_FILE.tmp" 2>/dev/null || true
    chmod 600 "$VARS_FILE.tmp" 2>/dev/null || true
    mv "$VARS_FILE.tmp" "$VARS_FILE"
  fi
  printf "export %s=%q\n" "$var_name" "$var_val" >> "$VARS_FILE"
  chmod 600 "$VARS_FILE" 2>/dev/null || true

  umask "$old_umask"
}

# ─── Locations ────────────────────────────────────────────────────────────────
# Cloud KMS has no zonal locations, so a zonal cluster's REGION (eg.
# "us-central1-c") is not a valid key location. Default to the enclosing region.
derive_kms_location() {
  local loc="${1:-}"
  if [[ "$loc" =~ ^(.+)-[a-z]$ ]]; then
    loc="${BASH_REMATCH[1]}"
  fi
  echo "$loc"
}

# ─── Pub/Sub Derivations ──────────────────────────────────────────────────────
# Derive the Google Chat Pub/Sub subscription name from the topic name.
# When CHAT_SUB_NAME is unset (empty), derive "${topic}${CHAT_SUBSCRIPTION_SUFFIX}"
# if CHAT_TOPIC_NAME is non-default, or DEFAULT_CHAT_SUB_NAME on the default topic (#1397).
# An explicit CHAT_SUB_NAME (even if set to the default subscription name) always wins
# to prevent destroying working subscriptions on existing installs during upgrade.
derive_chat_sub_name() {
  local topic="${1:-${CHAT_TOPIC_NAME:-$DEFAULT_CHAT_TOPIC_NAME}}"
  local sub="${2:-}"

  if [ -n "$sub" ]; then
    echo "$sub"
    return
  fi
  if [ -n "$topic" ] && [ "$topic" != "$DEFAULT_CHAT_TOPIC_NAME" ]; then
    echo "${topic}${CHAT_SUBSCRIPTION_SUFFIX}"
  else
    echo "$DEFAULT_CHAT_SUB_NAME"
  fi
}

# ─── GitHub Account Classification ────────────────────────────────────────────
# Classifies a GitHub account name against the public API, echoing exactly one
# of: organization | user | missing | unknown.
#
# With HOST, a GitHub Enterprise Server hostname, it asks that instance's REST
# API (https://HOST/api/v3) and not api.github.com, and with CA_FILE it trusts
# that PEM CA for the call. The request carries no credential, on either host,
# and does not follow a redirect. An instance in private mode answers 401 to an
# anonymous request, which reads as "unknown".
#
# "unknown" is the catch-all for every inconclusive answer — curl absent, the
# network down, rate limiting, an unexpected payload — so a caller can tell
# "GitHub says no" apart from "we could not ask". Never exits and never prints,
# so it is safe to call from an interactive prompt loop; callers decide whether
# an answer is fatal. install.sh uses it to validate before provisioning starts.
github_account_type() {
  local name="${1:-}" host="${2:-}" ca_file="${3:-}"
  if [ -z "$name" ] || ! command -v curl &>/dev/null; then
    echo "unknown"
    return 0
  fi
  local api="https://api.github.com"
  [ -n "$host" ] && api="https://${host}/api/v3"
  local ca_args=()
  [ -n "$host" ] && [ -n "$ca_file" ] && ca_args=(--cacert "$ca_file")

  # Status is appended on its own line so a transport failure (curl non-zero)
  # stays distinguishable from an HTTP error (curl zero, status in the body).
  local response status body
  if ! response=$(trap - ERR; curl -sS --max-time 10 --proto '=https' ${ca_args[@]+"${ca_args[@]}"} \
      -H "Accept: application/vnd.github+json" \
      -w '\n%{http_code}' "${api}/users/${name}" 2>/dev/null); then
    echo "unknown"
    return 0
  fi
  status="${response##*$'\n'}"
  body="${response%$'\n'*}"

  if [ "$status" = "404" ]; then
    echo "missing"
    return 0
  fi
  if [ "$status" != "200" ]; then
    echo "unknown"
    return 0
  fi

  # Organization is matched first so it wins even if the payload somehow carries
  # both spellings, and both spacings are covered because the API is not
  # guaranteed to keep pretty-printing its JSON.
  case "$body" in
    *'"type": "Organization"'*|*'"type":"Organization"'*) echo "organization" ;;
    *'"type": "User"'*|*'"type":"User"'*) echo "user" ;;
    *) echo "unknown" ;;
  esac
}

# Minty resolves App installations with GET /orgs/{org}/installation and has no
# fallback to the /users/{user}/installation endpoint that serves personal
# accounts, so a user-owned GitOps repo can never mint a token. Left unchecked
# that surfaces far downstream, as an HTTP 500 from a Minty that deployed and
# passed its readiness probes, so catch it while GITOPS_ORG is still being set.
#
# This exits, so it is the wrong entry point for anything that can still
# re-prompt: install.sh calls github_account_type directly and settles the value
# before provisioning starts. An inconclusive lookup is never fatal — an
# unreachable api.github.com (or instance) must not block a provision that is
# otherwise fine. HOST and CA_FILE are the GitHub Enterprise Server's, as for
# github_account_type: the organization is looked up on the install's GitHub
# host, never on github.com for an instance.
check_github_org_is_organization() {
  local org="${1:-}" host="${2:-}" ca_file="${3:-}"
  local where="GitHub"
  [ -n "$host" ] && where="$host"
  [ -z "$org" ] && return 0
  # A GitLab or Bitbucket install has no token minter, so no GitHub account to check.
  [ "${GITOPS_FORGE:-${DEFAULT_GITOPS_FORGE:-github}}" = "github" ] || return 0

  if is_truthy "${SKIP_GITHUB_ORG_CHECK:-false}"; then
    print_warning "SKIP_GITHUB_ORG_CHECK=true is set; not verifying that '${org}' is an organization."
    return 0
  fi

  case "$(github_account_type "$org" "$host" "$ca_file")" in
    organization) return 0 ;;
    user)
      print_error "GITOPS_ORG='${org}' is a user account on ${where}, not an organization."
      print_error "The GitHub Token Minter looks installations up at /orgs/${org}/installation,"
      print_error "which does not exist for personal accounts, so every token request would"
      print_error "fail with a 404 after deployment."
      print_error "Move the GitOps repository to an organization (a free one is enough) and set"
      print_error "GITOPS_ORG in install.env to it, or re-run with"
      print_error "SKIP_GITHUB_ORG_CHECK=true to bypass this check."
      print_error "See the chart's githubMinter values and terraform/modules/github-minter."
      exit 1
      ;;
    missing)
      print_error "GITOPS_ORG='${org}' does not exist on ${where}."
      print_error "Check the spelling. The Token Minter resolves installations at"
      print_error "/orgs/${org}/installation, so a name that does not exist fails every"
      print_error "token request after deployment."
      print_error "Edit GITOPS_ORG in install.env, or re-run with"
      print_error "SKIP_GITHUB_ORG_CHECK=true to bypass this check."
      exit 1
      ;;
    *)
      print_warning "Could not determine whether '${org}' is an organization on ${where}; continuing."
      return 0
      ;;
  esac
}

# ─── Terraform State Location ─────────────────────────────────────────────────
# The bucket and prefix are derivable from the install coordinates alone, so a
# fresh clone (uninstall.sh, upgrade.sh) can find the state without any file
# from the original install. lifecycle.sh's ensure_backend and state_prefix
# derive the same two answers from the same install.defaults.env values.
tf_state_bucket() {
  local project="${1:-${PROJECT_ID:-}}"
  local bucket="${KUBE_AGENTS_STATE_BUCKET:-$DEFAULT_KUBE_AGENTS_STATE_BUCKET}"
  [ "$bucket" = "$DEFAULT_KUBE_AGENTS_STATE_BUCKET" ] && bucket="${project}${DEFAULT_TF_STATE_BUCKET_SUFFIX}"
  echo "$bucket"
}

tf_state_prefix() {
  local cluster="${1:-${CLUSTER_NAME:-}}"
  echo "${KUBE_AGENTS_STATE_PREFIX:-${DEFAULT_TF_STATE_PREFIX_ROOT}/${cluster}}"
}

# ─── Cloud KMS ─────────────────────────────────────────────────────────────────
# Cloud KMS answers some requests with 403 "Google Cloud KMS API has not been
# used in project <n> before or it is disabled" for a few minutes after a
# project's FIRST enablement -- which is the enablement install.sh performs
# seconds before creating the key ring and key.

_sanitize_kms_int() {
  local val="$1" default_val="$2" min_val="${3:-0}" name="${4:-}"
  if [ -z "$val" ]; then
    echo "$default_val"
    return 0
  fi
  if [[ "$val" =~ ^[0-9]{1,9}$ ]] && [ "$val" -ge "$min_val" ]; then
    echo "$val"
  else
    if [ -n "$name" ]; then
      if type print_warning >/dev/null 2>&1; then
        print_warning "${name}='${val}' is not a whole number >= ${min_val}; using default ${default_val}." >&2
      else
        echo -e "  ⚠ ${name}='${val}' is not a whole number >= ${min_val}; using default ${default_val}." >&2
      fi
    fi
    echo "$default_val"
  fi
}

# Retries a Cloud KMS command on Cloud KMS's first-enablement 403
# (KMS_API_PROPAGATION_PATTERN). On a fresh GCP project, Cloud KMS can answer 403
# for a few minutes after being enabled. Output of the command is preserved and
# echoed on completion; retry warnings are printed to stderr.
retry_kms_create() {
  local max_attempts
  max_attempts="$(_sanitize_kms_int "${KMS_API_PROPAGATION_ATTEMPTS:-}" "$KMS_API_PROPAGATION_DEFAULT_ATTEMPTS" 0 "KMS_API_PROPAGATION_ATTEMPTS")"
  local wait_seconds
  wait_seconds="$(_sanitize_kms_int "${KMS_API_PROPAGATION_WAIT_SECONDS:-}" "$KMS_API_PROPAGATION_DEFAULT_WAIT_SECONDS" 0 "KMS_API_PROPAGATION_WAIT_SECONDS")"
  local attempt=1 status=0 output=""
  while :; do
    output="$(trap - ERR; "$@" 2>&1)" && status=0 || status=$?
    if [ "$status" -eq 0 ]; then
      [ -n "$output" ] && printf '%s\n' "$output"
      return 0
    fi
    if grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$output"; then
      if [ "$attempt" -ge "$max_attempts" ]; then
        if type print_warning >/dev/null 2>&1; then
          print_warning "Cloud KMS still rejects requests $attempt attempts after enabling it." >&2
        else
          echo -e "  ⚠ Cloud KMS still rejects requests $attempt attempts after enabling it." >&2
        fi
        [ -n "$output" ] && printf '%s\n' "$output"
        return "$status"
      fi
      attempt=$((attempt + 1))
      if type print_warning >/dev/null 2>&1; then
        print_warning "Cloud KMS was enabled minutes ago and has not finished propagating; it 403s some requests for a few minutes after a project's first enablement." >&2
        print_warning "Waiting ${wait_seconds}s, then retrying (attempt $attempt of $max_attempts)..." >&2
      else
        echo -e "  ⚠ Cloud KMS was enabled minutes ago and has not finished propagating; it 403s some requests for a few minutes after a project's first enablement." >&2
        echo -e "  ⚠ Waiting ${wait_seconds}s, then retrying (attempt $attempt of $max_attempts)..." >&2
      fi
      sleep "$wait_seconds"
      continue
    fi
    [ -n "$output" ] && printf '%s\n' "$output"
    return "$status"
  done
}

# The basename of the first ENABLED version of a Cloud KMS key, or nothing.
# The token minter cannot pass readiness without one, so the generator,
# install.sh and upgrade.sh all ask before enabling it; one pipeline here so
# the three cannot come to disagree. Every failure -- no key, no API, no
# permission -- reads as "none", which the callers treat as "do not enable".
kms_key_enabled_version() {
  local key="$1" keyring="$2" location="$3" project="$4"
  { gcloud kms keys versions list --key "$key" --keyring "$keyring" \
      --location "$location" --project "$project" \
      --filter='state=ENABLED' --format='value(name.basename())' 2>/dev/null || true; } | head -1
}

# The basename of the first DESTROY_SCHEDULED version of a Cloud KMS key, or
# nothing: what any destroy of the key leaves (a raw `terraform destroy`, or an
# apply with enable_github_minter = false), and what a restore can still undo
# until the destruction time. Every failure reads as "none".
kms_key_scheduled_version() {
  local key="$1" keyring="$2" location="$3" project="$4"
  { gcloud kms keys versions list --key "$key" --keyring "$keyring" \
      --location "$location" --project "$project" \
      --filter='state=DESTROY_SCHEDULED' --format='value(name.basename())' 2>/dev/null || true; } | head -1
}

# The basename of the first DISABLED version of a Cloud KMS key, or nothing:
# what a restore leaves until the version is enabled. Every failure reads as
# "none".
kms_key_disabled_version() {
  local key="$1" keyring="$2" location="$3" project="$4"
  { gcloud kms keys versions list --key "$key" --keyring "$keyring" \
      --location "$location" --project "$project" \
      --filter='state=DISABLED' --format='value(name.basename())' 2>/dev/null || true; } | head -1
}

# For a minter key with no ENABLED version: when its versions are scheduled for
# destruction, prints how to restore them and returns 0; when they are only
# disabled, prints how to enable them and returns 0; otherwise prints nothing
# and returns 1, so the caller's import advice stands. The advice is gcloud's
# restore and enable, which work whether or not the key is in Terraform state:
# the next apply's adopt_kms imports a key that is out of it. A lifecycle.sh
# adopt-kms run would need this install's checkout and state backend, which
# install.sh and upgrade.sh do not have in hand at this point.
print_minter_restore_advice() {
  local key="$1" keyring="$2" location="$3" project="$4"
  if [ -n "$(kms_key_scheduled_version "$key" "$keyring" "$location" "$project")" ]; then
    print_info "Its versions are scheduled for destruction, as a destroy of the key leaves them."
    print_info "Restore them rather than re-importing the key; a restore works only until their destruction time."
    print_info "Restore and enable each version with gcloud, then re-run:"
    print_info "  gcloud kms keys versions restore <version> --key $key --keyring $keyring --location $location --project $project"
    print_info "  gcloud kms keys versions enable <version> --key $key --keyring $keyring --location $location --project $project"
    return 0
  fi
  [ -n "$(kms_key_disabled_version "$key" "$keyring" "$location" "$project")" ] || return 1
  print_info "Its versions are disabled, as a restore leaves them."
  print_info "Enable each version with gcloud rather than re-importing the key, then re-run:"
  print_info "  gcloud kms keys versions enable <version> --key $key --keyring $keyring --location $location --project $project"
  print_info "If a version was disabled on purpose, for example a revoked App key, import the new App key into a new Cloud KMS key with install.sh --kms-key instead."
  return 0
}

# ─── terraform.tfvars Generation ──────────────────────────────────────────────
# HCL string literal with backslashes and double quotes escaped.
hcl_str() {
  local s="${1//\\/\\\\}"
  s="${s//\"/\\\"}"
  # HCL reads ${ and %{ in a quoted string as a template sequence; doubling
  # the first character writes them literally. Through variables, because
  # bash 3.2 and bash 5 read escapes in a replacement string differently.
  local tpl='${' tpl_lit='$${' dir='%{' dir_lit='%%{'
  s="${s//"$tpl"/$tpl_lit}"
  s="${s//"$dir"/$dir_lit}"
  printf '"%s"' "$s"
}

hcl_bool() {
  if is_truthy "${1:-}"; then printf 'true'; else printf 'false'; fi
}

# Comma- or space-separated string → its items, one per line, trimmed, empty
# items dropped. Both separators, because --custom-roles documents "space- or
# comma-separated". hcl_csv_list renders every list key through this, so a
# check that reads a list sees the items the tfvars carry.
csv_list_items() {
  local csv="${1:-}" item had_noglob=false
  local IFS=$', \t\n'
  # Globbing off around the unquoted split: an entry such as *-sandbox (a
  # scope exclusion) would otherwise be replaced by whatever files match it
  # in the working directory. Saved and restored by hand; bash 3.2 has no
  # `local -`.
  case "$-" in *f*) had_noglob=true ;; esac
  set -f
  for item in $csv; do
    item="${item#"${item%%[![:space:]]*}"}"
    item="${item%"${item##*[![:space:]]}"}"
    [ -n "$item" ] || continue
    printf '%s\n' "$item"
  done
  $had_noglob || set +f
}

# Comma- or space-separated string → HCL list of strings (csv_list_items).
hcl_csv_list() {
  local out="[" first=true item
  while IFS= read -r item; do
    [ -n "$item" ] || continue
    $first || out+=", "
    out+="$(hcl_str "$item")"
    first=false
  done <<< "$(csv_list_items "${1:-}")"
  printf '%s]' "$out"
}

# The eight SCOPE_* keys as the composition's `scope` object: `projects`,
# `folders`, `organizations`, `shared_vpc_hosts`, `metrics_scopes` and
# `exclude.projects` are lists like every other list key, `exclude.clusters`
# is one project/location/cluster triple per entry, `max_projects` is the cap,
# written only when SCOPE_MAX_PROJECTS is set. Always a full block, empty
# lists included -- the reconcile reads an emptied projects list as the
# declaration that drops projects, a container or selector leaving the list as
# the declaration that retires its members, and a missing block as no
# declaration (docs/designs/multi-project-scope.md §7). Shape only: the caller
# has already run require_scope_cluster_triples and
# require_scope_container_ids, and the patterns, caps and repeats the CRD
# enforces are the module variable's validations, which fail the plan before
# any binding.
# SCOPE_MAX_PROJECTS is empty (the default cap) or a whole number within the
# bounds the CRD puts on spec.scope.maxProjects, or the run stops before a
# file is written and names the key and the bounds: the module's validation
# would otherwise name neither. The digit count is checked before the
# arithmetic: bash's base#digits wraps at 2^64 without a word, so a twenty-digit
# value could otherwise read as one inside the bounds. $1 the value.
require_scope_max_projects() {
  local value="${1:-}" digits
  [ -n "$value" ] || return 0
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    digits="$(printf '%s' "$value" | sed 's/^0*//')"
    [ -n "$digits" ] || digits=0
    if [ "${#digits}" -le "${#SCOPE_MAX_PROJECTS_MAX}" ] && [ "$((10#$digits))" -ge "$SCOPE_MAX_PROJECTS_MIN" ] && [ "$((10#$digits))" -le "$SCOPE_MAX_PROJECTS_MAX" ]; then
      return 0
    fi
  fi
  print_error "SCOPE_MAX_PROJECTS='${value}' is not a whole number from ${SCOPE_MAX_PROJECTS_MIN} to ${SCOPE_MAX_PROJECTS_MAX}, the bounds the PlatformAgent puts on spec.scope.maxProjects. Set one, or leave it empty for the default (${SCOPE_MAX_PROJECTS_DEFAULT}), in install.env."
  return 1
}

# SLACK_HOME_CHANNEL_POLICY is empty, auto or manual, or the run stops before
# a file is written and names the key: it renders
# spec.integration.slack.homeChannelPolicy, whose CRD enum accepts only those
# two spellings (SLACK_HOME_CHANNEL_POLICY_AUTO, _MANUAL). $1 the value; $2 is
# "flags" when install.sh's flag can set it too, so the remedy names it.
require_slack_home_channel_policy() {
  local value="${1:-}" via="install.env"
  case "$value" in
    "" | "$SLACK_HOME_CHANNEL_POLICY_AUTO" | "$SLACK_HOME_CHANNEL_POLICY_MANUAL") return 0 ;;
  esac
  [ "${2:-}" = "flags" ] && via="install.env or --slack-home-channel-policy"
  print_error "SLACK_HOME_CHANNEL_POLICY is '${value}', which is not ${SLACK_HOME_CHANNEL_POLICY_AUTO} or ${SLACK_HOME_CHANNEL_POLICY_MANUAL} (empty means ${SLACK_HOME_CHANNEL_POLICY_AUTO}). It sets spec.integration.slack.homeChannelPolicy on the PlatformAgent, whose CRD accepts only those two spellings. Set it in ${via} and run again."
  return 1
}

# GOOGLE_CHAT_HOME_CHANNEL_POLICY, on require_slack_home_channel_policy's
# terms: it renders spec.integration.googleChat.homeChannelPolicy, whose CRD
# enum accepts the same two spellings. $1 the value; $2 is "flags" when
# install.sh's flag can set it too, so the remedy names it.
require_google_chat_home_channel_policy() {
  local value="${1:-}" via="install.env"
  case "$value" in
    "" | "$GOOGLE_CHAT_HOME_CHANNEL_POLICY_AUTO" | "$GOOGLE_CHAT_HOME_CHANNEL_POLICY_MANUAL") return 0 ;;
  esac
  [ "${2:-}" = "flags" ] && via="install.env or --google-chat-home-channel-policy"
  print_error "GOOGLE_CHAT_HOME_CHANNEL_POLICY is '${value}', which is not ${GOOGLE_CHAT_HOME_CHANNEL_POLICY_AUTO} or ${GOOGLE_CHAT_HOME_CHANNEL_POLICY_MANUAL} (empty means ${GOOGLE_CHAT_HOME_CHANNEL_POLICY_AUTO}). It sets spec.integration.googleChat.homeChannelPolicy on the PlatformAgent, whose CRD accepts only those two spellings. Set it in ${via} and run again."
  return 1
}

# SCOPED_SA_POOL_MAX_ACCOUNTS is empty (the module's default) or a whole number
# of at least one, or the run stops before a file is written and names the key:
# the module's validation would name neither. No arithmetic, so no width to
# overflow: the regex is the whole check. $1 the value.
require_scoped_sa_pool_max_accounts() {
  local value="${1:-}"
  [ -n "$value" ] || return 0
  [[ "$value" =~ ^0*[1-9][0-9]*$ ]] && return 0
  print_error "SCOPED_SA_POOL_MAX_ACCOUNTS='${value}' is not a whole number of at least ${SCOPED_SA_POOL_MAX_ACCOUNTS_MIN}, the number of service accounts the scoped pool may create in the management project. Set one, or leave it empty for the default (${SCOPED_SA_POOL_MAX_ACCOUNTS_DEFAULT}), in install.env."
  return 1
}

# $8, the cap, is written only when set: unset, the module's and the CRD's
# default (100) apply, and a tfvars that names no cap keeps reading the default
# an operator never chose.
hcl_scope_block() {
  local projects="${1:-}" folders="${2:-}" organizations="${3:-}" shared_vpc_hosts="${4:-}" metrics_scopes="${5:-}" exclude_projects="${6:-}" exclude_clusters="${7:-}" max_projects="${8:-}"
  local clusters="[" first=true entry project location cluster had_noglob=false
  local IFS=$', \t\n'
  case "$-" in *f*) had_noglob=true ;; esac
  set -f
  for entry in $exclude_clusters; do
    [ -n "$entry" ] || continue
    IFS="$SCOPE_CLUSTER_TRIPLE_SEPARATOR" read -r project location cluster <<<"$entry"
    $first || clusters+=", "
    clusters+="{ project_id = $(hcl_str "$project"), location = $(hcl_str "$location"), cluster_name = $(hcl_str "$cluster") }"
    first=false
  done
  $had_noglob || set +f
  clusters+="]"
  printf 'scope = {\n  projects         = %s\n  folders          = %s\n  organizations    = %s\n  shared_vpc_hosts = %s\n  metrics_scopes   = %s\n' \
    "$(hcl_csv_list "$projects")" "$(hcl_csv_list "$folders")" "$(hcl_csv_list "$organizations")" \
    "$(hcl_csv_list "$shared_vpc_hosts")" "$(hcl_csv_list "$metrics_scopes")"
  if [ -n "$max_projects" ]; then
    printf '  max_projects     = %s\n' "$max_projects"
  fi
  printf '  exclude = {\n    projects = %s\n    clusters = %s\n  }\n}\n' \
    "$(hcl_csv_list "$exclude_projects")" "$clusters"
}

# LITELLM_REDACTION_RULES, a JSON array of rule objects, as an HCL list for the
# composition's litellm_redaction.rules. Shape only -- a list of objects whose
# keys are name, pattern, literal and action, each a string; the name, the one
# source and the action are the variable's validations. Strings are re-escaped
# rather than copied: a regular expression may hold ${ or %{, which HCL would
# read as a template. Prints nothing and returns 1, naming the key, on a value
# it cannot use. Caller defines print_error.
hcl_redaction_rules() {
  local rules_json="${1:-}" out
  if ! out="$(trap - ERR; printf '%s' "$rules_json" | python3 -c '
import json, sys
try:
    rules = json.load(sys.stdin)
except ValueError as e:
    sys.exit(f"is not valid JSON ({e})")
if not isinstance(rules, list):
    sys.exit("must be a JSON array of rule objects")
def hcl(s):
    out = []
    for ch in s:
        if ch in "\\\"":
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7f:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return "\"" + "".join(out).replace("${", "$${").replace("%{", "%%{") + "\""
items = []
for i, rule in enumerate(rules):
    if not isinstance(rule, dict):
        sys.exit(f"entry {i} is not an object")
    if "name" not in rule:
        sys.exit(f"entry {i} has no name; every rule needs one")
    unknown = sorted(set(rule) - {"name", "pattern", "literal", "action"})
    if unknown:
        sys.exit(f"entry {i} has unknown key(s) {unknown}; a rule takes name, pattern or literal, and action")
    for key, value in rule.items():
        if not isinstance(value, str):
            sys.exit(f"entry {i}: {key} must be a string")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            sys.exit(f"entry {i}: {key} is not valid UTF-8 text (a lone \\u surrogate escape?)")
    items.append("{ " + ", ".join(f"{k} = {hcl(v)}" for k, v in rule.items()) + " }")
print("[" + ", ".join(items) + "]")
' 2>&1)"; then
    # To stderr: the caller runs this inside $(...), which would swallow it.
    print_error "LITELLM_REDACTION_RULES ${out}. Fix it in install.env; the site's inference-gateway page shows the rule format." >&2
    return 1
  fi
  printf '%s' "$out"
}

# Every SCOPE_FOLDERS and SCOPE_ORGANIZATIONS entry is a bare numeric ID, or
# the run stops before a file is written and names the entry and its key: a
# folders/<id> spelling would otherwise reach terraform's variable validation
# with a message naming neither. $1 the folders, $2 the organisations. Caller
# defines print_error.
require_scope_container_ids() {
  local folders="${1:-}" organizations="${2:-}" key entries entry had_noglob=false
  local IFS=$', \t\n'
  case "$-" in *f*) had_noglob=true ;; esac
  set -f
  for key in SCOPE_FOLDERS SCOPE_ORGANIZATIONS; do
    [ "$key" = SCOPE_FOLDERS ] && entries="$folders" || entries="$organizations"
    for entry in $entries; do
      [ -n "$entry" ] || continue
      if ! [[ "$entry" =~ $SCOPE_CONTAINER_ID_PATTERN ]]; then
        $had_noglob || set +f
        print_error "${key} entry '${entry}' is not a numeric Resource Manager ID. Name each folder or organisation by its bare number in install.env (123456789012, not folders/123456789012)."
        return 1
      fi
    done
  done
  $had_noglob || set +f
}

# Every SCOPE_EXCLUDE_CLUSTERS entry is project/location/cluster, or the run
# stops before a file is written and names the entry. Caller defines
# print_error.
require_scope_cluster_triples() {
  local entries="${1:-}" entry had_noglob=false
  local IFS=$', \t\n'
  case "$-" in *f*) had_noglob=true ;; esac
  set -f
  for entry in $entries; do
    [ -n "$entry" ] || continue
    if ! [[ "$entry" =~ $SCOPE_CLUSTER_TRIPLE_PATTERN ]]; then
      $had_noglob || set +f
      print_error "SCOPE_EXCLUDE_CLUSTERS entry '${entry}' is not project${SCOPE_CLUSTER_TRIPLE_SEPARATOR}location${SCOPE_CLUSTER_TRIPLE_SEPARATOR}cluster. Name each excluded cluster by its project ID, location and name in install.env."
      return 1
    fi
  done
  $had_noglob || set +f
}

# A GitHub App ID is the number on the App's settings page ("App ID" under
# General), not its name or slug. The token minter builds
# gha://<id>?kms_id=... from it and refuses anything else at startup, which
# surfaces only as a crash-looping minter behind Helm's rollout wait (#3076),
# so it is checked here, before anything is planned or applied. $1 the value,
# $2 where it came from (a flag or an install.env key).
validate_github_app_id() {
  local value="${1:-}" source="${2:-GITHUB_APP_ID}"
  [ -n "$value" ] || return 0
  [[ "$value" =~ ^[0-9]+$ ]] && return 0
  print_error "${source}: '${value}' is not a GitHub App ID. It must be the App's number, not its name or slug."
  print_info "Find it on GitHub: the App's settings, General, \"App ID\" (a number such as 1234567). Set it and re-run."
  return 1
}

# The GitHub App ID the live token minter runs with, or nothing. It sits in the
# github-app-credentials Secret under app-id; the ID is not a credential (it is
# printed on the App's public settings page), and only that key is read. $1
# namespace.
live_github_app_id() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}" value
  value="$( (trap - ERR; kubectl --context "$(gke_context_name)" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get secret "$GITHUB_APP_CREDENTIALS_SECRET" -n "$namespace" -o jsonpath='{.data.app-id}' 2>/dev/null | base64 --decode 2>/dev/null) || true)"
  [[ "$value" =~ ^[0-9]+$ ]] && printf '%s' "$value"
  return 0
}

# A live install whose PlatformAgent opens pull requests through the GitHub
# token minter (spec.integration.github) but whose configuration this run
# renders with GitOps off: the apply would destroy the minter -- its Cloud KMS
# key and key ring, its service account and their bindings -- and the agent
# would stop opening pull requests (#3075). The usual cause is an install whose
# GitOps came from install.sh's flags, which earlier releases did not record
# in install.env, so the next upgrade.sh rendered from the file alone. Run
# after the generator (TFVARS_ENABLE_GITHUB_MINTER). Prints the exact lines to
# set, with the live values filled in, so the fix needs no docs. A minter
# that this install did not make (see below) is not removed by the apply, so
# it asks for no GITHUB_APP_ID; there it refuses a run that would drop or
# change the PlatformAgent's GitOps repository (its owner, name or host), a
# PlatformAgent or repository it cannot read, and a run that would render the
# chart's own minter over the other one.
# $1 namespace, $2 the install.env path, $3 SCOPE_CHECK_MODE_WARN for a run
# that applies nothing (it warns and returns 0).
refuse_apply_dropping_live_gitops() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}" file="${2:-install.env}" mode="${3:-}"
  local ctx cr_json minter="" live_repo live_org repo_name app_id say=print_error lead="Refusing to apply: "
  local minter_stays_on="false"
  [ "${TFVARS_ENABLE_GITHUB_MINTER:-false}" = "true" ] && minter_stays_on="true"
  [ "${GITOPS_FORGE:-github}" = "github" ] || return 0
  # Removing GitOps on purpose is the one case this is not.
  is_truthy "${KUBE_AGENTS_REMOVE_GITOPS:-false}" && return 0
  # gke_context_name needs the coordinates; every real front door has them by
  # now, and a caller without them has no cluster to protect.
  [ -n "${PROJECT_ID:-}" ] && [ -n "${CLUSTER_NAME:-}" ] && [ -n "${REGION:-}" ] || return 0
  ctx="$(gke_context_name)"
  if ! kubectl config get-contexts "$ctx" >/dev/null 2>&1; then
    # With the minter rendered on there is nothing to destroy; the re-point
    # notice below is best-effort.
    [ "$minter_stays_on" = "true" ] && return 0
    # Like an unreadable Deployment below: a preview says the check did not
    # run; a run that applies or hands off (--generate-only, whose context
    # comes only from the generator's best-effort fetch) is refused.
    if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
      print_warning "The GitOps check did not run: the kubeconfig has no context '${ctx}'. An applying run refuses until it can check for a running GitHub token minter."
      return 0
    fi
    print_error "Refusing to apply: the kubeconfig has no context '${ctx}', so this run cannot tell whether the apply would destroy a running GitHub token minter."
    print_info "Fetch it (gcloud container clusters get-credentials ${CLUSTER_NAME} --location ${REGION} --project ${PROJECT_ID}) and re-run the same command."
    return 1
  fi
  # The minter's own Deployment is what the apply would destroy, whichever
  # spelling the PlatformAgent declares its repository in: the deprecated
  # spec.integration.github alias, or spec.integration.forges/repositories
  # (the chart renders the alias only for a plain single GitHub repository).
  # --ignore-not-found makes absence an empty answer with exit 0, so a read
  # that failed (a timeout, an expired token, no permission on apps/v1) is told
  # apart from "no minter" and is not read as a pass.
  local minter_out=""
  if ! minter_out="$( (trap - ERR; kubectl --context "$ctx" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get deployment "$GITHUB_MINTER_DEPLOYMENT" -n "$namespace" -o name --ignore-not-found 2>/dev/null) )"; then
    [ "$minter_stays_on" = "true" ] && return 0
    if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
      print_warning "The GitOps check did not run: the ${GITHUB_MINTER_DEPLOYMENT} Deployment in namespace '${namespace}' could not be read. An applying run refuses until it can be."
      return 0
    fi
    print_error "Refusing to apply: the ${GITHUB_MINTER_DEPLOYMENT} Deployment in namespace '${namespace}' could not be read, so this run cannot tell whether the apply would destroy a running GitHub token minter."
    print_info "Fix the read (kubectl get deployment ${GITHUB_MINTER_DEPLOYMENT} -n ${namespace} --context ${ctx}) and re-run the same command."
    return 1
  fi
  [ -z "$minter_out" ] || minter="present"
  local cr_read="true"
  cr_json="$( (trap - ERR; kubectl --context "$ctx" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get platformagents.kubeagents.x-k8s.io -n "$namespace" -o json 2>/dev/null) )" || cr_read="false"
  # "<org> <owner/repo or repo> <declared> <host>" of the GitOps repository,
  # from either spelling; declared is 1 when the CR names one, readable or not,
  # and host is its forge's host, "" for github.com in any spelling.
  local live_declared="" live_host=""
  IFS=$'\t' read -r live_org live_repo live_declared live_host <<<"$(printf '%s' "$cr_json" | (trap - ERR; python3 -c '
import json, sys
try:
    items = (json.load(sys.stdin) or {}).get("items") or []
except ValueError:
    items = []
integ = ((items[0].get("spec") or {}).get("integration") or {}) if items else {}
gh = integ.get("github") or {}
host = ""
repo, org = gh.get("gitRepo") or "", gh.get("org") or ""
ns = ""
if repo.strip() in ("None", "none"):
    # The sentinel the alias validator reads as "no repository".
    repo = ""
if not repo:
    forges = {f.get("name"): f for f in integ.get("forges") or []}
    for r in integ.get("repositories") or []:
        forge = forges.get(r.get("forge")) or {}
        if r.get("role") == "gitops" and (forge.get("provider") or "github") == "github":
            repo = r.get("repository") or ""
            # The namespace qualifies a bare name only; a path with an owner
            # names its own (as the operator resolves it).
            ns = r.get("namespace") or forge.get("namespace") or ""
            host = (forge.get("host") or "").strip().lower()
            if host in ("github.com", "www.github.com", "ssh.github.com"):
                host = ""
            break
def path_of(ref):
    # As the operator reads a reference (ParseRepoRef): a clone URL or an scp
    # remote reduced to its owner/name path, surrounding slashes and a .git
    # suffix trimmed.
    ref = ref.strip()
    if "://" in ref:
        ref = ref.split("://", 1)[1].split("/", 1)[1] if "/" in ref.split("://", 1)[1] else ""
    elif "@" in ref.split("/", 1)[0] and ":" in ref:
        ref = ref.split(":", 1)[1]
    ref = ref.strip("/")
    if ref.endswith(".git"):
        ref = ref[:-4]
    return ref.strip("/")
path = path_of(repo)
parts = [p for p in path.split("/") if p]
name = parts[-1] if parts else ""
if len(parts) >= 2:
    org = parts[-2]
elif not org:
    org = ns
# One field each, so a value with a space in it cannot split; a value the
# operator would refuse (anything but A-Za-z0-9_.-) is printed as unknown.
import re
ok = re.compile(r"^[A-Za-z0-9_.-]+$")
print((org if ok.match(org or "") else "-") + "\t" + (name if ok.match(name or "") else "-") + "\t" + ("1" if repo else "0")
      + "\t" + (host if re.match(r"^[a-z0-9.-]*$", host) else "-"))
' 2>/dev/null) || printf '%s\t%s\t%s\t%s' - - 1 -)"
  [ "$live_org" = "-" ] && live_org=""
  [ "$live_repo" = "-" ] && live_repo=""
  # Only an install where a minter runs is guarded here. A GitOps repository
  # with no minter (the App ID left blank, or the minter deferred) is out of
  # this check's scope.
  [ -n "$minter" ] || return 0
  repo_name="$live_repo"
  [ -z "$live_org" ] || [ -z "$live_repo" ] || live_repo="${live_org}/${live_repo}"
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    say=print_warning
    lead="An applying run would be refused: "
  fi
  # A minter that this install did not make. Three signals, and all must say
  # so: the release record (helm get values) has githubMinter.enabled false,
  # which the chart's minter and the composition's minter module (its service
  # account and Cloud KMS key) both follow, and the Deployment carries no
  # meta.helm.sh annotations that name this release, so Helm does not delete
  # it. That is a minter made by hand, by the kustomize dev path (make
  # deploy-github) or by another Helm release. The apply removes nothing of
  # it, so the run needs no GITHUB_APP_ID. A read that fails keeps the
  # refusals further down.
  local record_minter="" owner=""
  record_minter="$( (trap - ERR; helm get values "$KUBE_AGENTS_HELM_RELEASE" -n "$namespace" --kube-context "$ctx" -o json 2>/dev/null) |
    (trap - ERR; python3 -c '
import json, sys
try:
    values = json.load(sys.stdin) or {}
except ValueError:
    sys.exit(0)
print("true" if ((values.get("githubMinter") or {}).get("enabled") is True) else "false")
' 2>/dev/null) || true)"
  # A third signal for the composition's half: the minter module (its service
  # account, Cloud KMS key and their bindings) must not be in this install's
  # Terraform state. An apply that turned the minter off and stopped after
  # the Helm release, before the module's destroy, leaves the record false and
  # the module in state, and the next apply would destroy it under a minter
  # made by hand on the same names. A state that cannot be read keeps the
  # refusals further down.
  local state_rc=0
  if [ "$record_minter" = "false" ]; then
    tf_state_manages_module "module.github_minter" >/dev/null 2>&1 || state_rc=$?
  fi
  if [ "$record_minter" = "false" ] && [ "$state_rc" -eq 1 ] &&
    owner="$( (trap - ERR; kubectl --context "$ctx" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
      get deployment "$GITHUB_MINTER_DEPLOYMENT" -n "$namespace" \
      -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}/{.metadata.annotations.meta\.helm\.sh/release-namespace}' 2>/dev/null) )" &&
    [ "$owner" != "${KUBE_AGENTS_HELM_RELEASE}/${namespace}" ]; then
    if [ "$minter_stays_on" = "true" ]; then
      # The chart renders its own minter under the same names, and Helm does
      # not take over objects that another owner made: the apply would fail
      # on them, after the cluster work.
      "$say" "${lead}a GitHub token minter that this install did not make runs in namespace '${namespace}', and this run renders the chart's own minter under the same names. Helm does not take over objects it does not own, so the apply would fail on them."
      print_info "Remove the other minter first, all of its objects: make -C k8s-operator undeploy-github with the same GITHUB_MINTER_KSA_NAME exported if it came from the kustomize path, or turn it off in the Helm release that made it; and delete the github-app-credentials Secret if you made it by hand. Or keep the other minter: set GITHUB_APP_ID empty in ${file} (and, with install.sh, give no --github-app-id). Then re-run the same command."
      [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
      return 1
    fi
    # The apply removes no minter, but it renders the PlatformAgent's GitOps
    # repository from GITOPS_ORG and GITOPS_REPO, so a run that does not name
    # the live repository would take it out of the CR, or point the CR at
    # another one. A CR that cannot be read, or a repository that cannot be
    # named, is refused, as it cannot be compared.
    if [ "$cr_read" != "true" ]; then
      "$say" "${lead}the PlatformAgent in namespace '${namespace}' could not be read, so this run cannot tell whether the apply keeps its GitOps repository."
      print_info "Fix the read (kubectl get platformagents -n ${namespace} --context ${ctx}) and re-run the same command."
      [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
      return 1
    fi
    local remove_hint="KUBE_AGENTS_REMOVE_GITOPS=true in the environment skips this check: the apply then renders the repository that GITOPS_ORG and GITOPS_REPO name, or none when GITOPS_ORG is empty."
    if [ "$live_declared" = "1" ] && { [ -z "$live_org" ] || [ -z "$repo_name" ] || [ "$live_host" = "-" ]; }; then
      # A repository the CR names in a form this check cannot read: no keys
      # can be compared with it, so none are offered.
      "$say" "${lead}the PlatformAgent names a GitOps repository that this check cannot read, so this run cannot tell whether the apply keeps it. The ${GITHUB_MINTER_DEPLOYMENT} Deployment in namespace '${namespace}' is not this install's, and the apply leaves it as it is."
      print_info "See what it names: kubectl get platformagents -n ${namespace} --context ${ctx} -o jsonpath='{.items[0].spec.integration}'. To go on, remove the other minter (this check then does not run), or: ${remove_hint}"
      [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
      return 1
    fi
    local run_host=""
    [ "${GITOPS_FORGE:-github}" = "github" ] && run_host="${GITOPS_HOST:-}"
    if [ "$live_declared" = "1" ] &&
      { [ "${GITOPS_ORG:-}" != "$live_org" ] || [ "${GITOPS_REPO:-}" != "$repo_name" ] || [ "$run_host" != "$live_host" ]; }; then
      "$say" "${lead}the PlatformAgent opens pull requests on ${live_repo}${live_host:+ at ${live_host}}, but this run's GITOPS_ORG, GITOPS_REPO and GITOPS_HOST (from ${file}, or the installer's defaults where it sets none) do not name that repository, so the apply would take it out of the PlatformAgent or point the PlatformAgent at another one. The ${GITHUB_MINTER_DEPLOYMENT} Deployment in namespace '${namespace}' is not this install's, and the apply leaves it as it is."
      print_info "Set these lines in ${file} (add them, or replace the ones it has), then re-run the same command:"
      [ "${GITOPS_ORG:-}" = "$live_org" ] || print_info "  GITOPS_ORG=${live_org}"
      [ "${GITOPS_REPO:-}" = "$repo_name" ] || print_info "  GITOPS_REPO=${repo_name}"
      if [ "$run_host" != "$live_host" ]; then
        if [ -n "$live_host" ]; then
          print_info "  GITOPS_FORGE=github"
          print_info "  GITOPS_HOST=${live_host}"
        else
          print_info "  GITOPS_HOST= (empty: the repository is on github.com)"
        fi
      fi
      print_info "$remove_hint"
      [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
      return 1
    fi
    print_info "A ${GITHUB_MINTER_DEPLOYMENT} Deployment runs in namespace '${namespace}', but this install did not make it (the ${KUBE_AGENTS_HELM_RELEASE} release renders no minter, and does not own the Deployment), so the apply leaves it as it is${live_repo:+, and the PlatformAgent keeps its GitOps repository ${live_repo}}."
    return 0
  fi
  # The minter stays on, so nothing is destroyed; but a run that fell back to
  # an auto-selected organisation or the default repository name would point
  # the running minter at another repository, and record it. Said before the
  # confirmation, so an unintended re-point is caught there.
  if [ "$minter_stays_on" = "true" ]; then
    if [ -n "$live_org" ] && [ -n "$repo_name" ] &&
      { [ "${GITOPS_ORG:-}" != "$live_org" ] || [ "${GITOPS_REPO:-}" != "$repo_name" ]; }; then
      print_warning "This run points the GitHub token minter at ${GITOPS_ORG:-}/${GITOPS_REPO:-}, but it serves ${live_repo} now. If that is not intended, set GITOPS_ORG=${live_org} and GITOPS_REPO=${repo_name} in ${file} (or pass --gitops-org/--gitops-repo) before applying."
    fi
    return 0
  fi
  app_id="$(live_github_app_id "$namespace")"
  # All three keys set and matching what runs: the keys are right, and the
  # generator left the minter off because its Cloud KMS key check found no
  # ENABLED key version (or could not list them). Say that, not "set these".
  if [ -n "${GITOPS_ORG:-}" ] && [ -n "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_APP_ID:-}" ] &&
    { [ -z "$live_org" ] || [ "$GITOPS_ORG" = "$live_org" ]; } &&
    { [ -z "$repo_name" ] || [ "$GITOPS_REPO" = "$repo_name" ]; } &&
    { [ -z "$app_id" ] || [ "$GITHUB_APP_ID" = "$app_id" ]; }; then
    "$say" "${lead}the GitHub token minter is running, and ${file} names it correctly, but this run renders it off because the installer found no ENABLED version of its Cloud KMS key (or could not list the key's versions). The apply would destroy the minter (its Cloud KMS key, key ring and service account)."
    print_info "Check that this identity can list the key's versions (cloudkms.cryptoKeyVersions.list on ${KMS_KEYRING:-the minter key ring}/${KMS_KEY:-its key}) and that the Cloud KMS API answers, then re-run the same command. Nothing in ${file} needs to change."
    [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
    return 1
  fi
  "$say" "${lead}the PlatformAgent opens pull requests${live_repo:+ on ${live_repo}} through the GitHub token minter, but this run's GITOPS_ORG, GITOPS_REPO and GITHUB_APP_ID (from ${file}, or the installer's defaults where it sets none) do not carry it, so this run renders GitOps off. The apply would destroy the minter (its Cloud KMS key, key ring and service account) and the agent would stop opening pull requests."
  print_info "Set these lines in ${file} (add them, or replace the ones it has), then re-run the same command:"
  # Every key this run's value for does not match the live one: an empty key,
  # and a default the run fell back to, alike.
  if [ -z "$live_org" ]; then
    [ -n "${GITOPS_ORG:-}" ] || print_info "  GITOPS_ORG=<the GitHub organization that owns the GitOps repository>"
  elif [ "${GITOPS_ORG:-}" != "$live_org" ]; then
    print_info "  GITOPS_ORG=${live_org}"
  fi
  if [ -z "$repo_name" ]; then
    [ -n "${GITOPS_REPO:-}" ] || print_info "  GITOPS_REPO=<the GitOps repository's name>"
  elif [ "${GITOPS_REPO:-}" != "$repo_name" ]; then
    print_info "  GITOPS_REPO=${repo_name}"
  fi
  if [ -n "$app_id" ]; then
    [ "${GITHUB_APP_ID:-}" = "$app_id" ] || print_info "  GITHUB_APP_ID=${app_id}"
  elif [ -z "${GITHUB_APP_ID:-}" ]; then
    print_info "  GITHUB_APP_ID=<the number under \"App ID\" on the GitHub App's General settings page>"
  fi
  print_info "To remove GitOps from this install on purpose, re-run with KUBE_AGENTS_REMOVE_GITOPS=true in the environment instead."
  [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
  return 1
}

# Refuses a full apply that would replace a scope the live PlatformAgent
# carries and nothing this install wrote accounts for.
#
# The chart renders spec.scope from the keys on every full apply, and Helm
# patches a custom resource from the difference between its rendered
# manifests, so the first apply that renders the block replaces whatever the
# CR holds -- and the reconcile reads the emptied projects list as the
# declaration that retires those projects' profiles. Three values decide:
#
#   L  the live CR's spec.scope;
#   R  the release record's platformAgent.scope (helm get values): what the
#      installer last rendered, absent before the first apply that carried
#      the value, and never anything else, because the retag modes reuse the
#      record as it is. Read from the latest revision and from the last
#      revision that served (deployed or superseded), because a failed
#      upgrade leaves its values as the latest revision while the CR still
#      holds the served one, and the retry must not read that as a hand edit;
#   K  the scope the SCOPE_* keys declare now.
#
# Refused when L is present and non-empty (a list, an exclusion, or a cap off
# the CRD's default), L != R and L != K: the CR carries a
# declaration the installer did not write and the keys do not reproduce. Every
# other case passes -- nothing live to protect; L == R, the installer wrote it
# and the keys are the new declaration, emptying it included; L == K, the
# operator recorded it. No PlatformAgent type served, no CR, no release: pass.
# L, R and K are the projects, folders, organisations, Shared VPC hosts,
# Metrics Scopes and exclusions, every list the chart renders, since a list it
# renders is one the apply replaces, the cap, which the apply sets the same
# way (a CR at the CRD's default reads as the key unset), and the scoped
# pool's switch, spec.security.scopedServiceAccountPool.enabled, which the
# generator writes from SCOPED_SA_POOL_ENABLED alone (false when the key is
# absent): a live true the key does not record would be disarmed by the apply,
# its members destroyed and the broker put on the ambient credential, so it
# weighs like a cap off the default, an armed pool alone included. The members
# list is derived from the scope and is not compared. spec.hold, an operator's
# pause, sits outside spec.scope and is not read here: no install.env key
# carries it, the chart never renders it, and Helm's three-way patch leaves it
# on the CR.
# Anything that stops the read -- no context for this install in the
# kubeconfig, the CR or the record unreadable -- is a refusal, because the
# apply itself needs no kubeconfig (the helm provider authenticates with a
# token against the endpoint) and would go ahead over a scope nobody read.
# $1 namespace; $2 "warn" turns every refusal into a warning (upgrade.sh
# --plan applies nothing). Caller defines print_error / print_info /
# print_warning.
refuse_apply_over_undeclared_scope() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}" mode="${2:-$SCOPE_CHECK_MODE_REFUSE}"
  local expected_ctx cr_json record_json served_json err_file verdict first_line
  expected_ctx="$(gke_context_name)"
  read_platform_agent_install_state "$namespace"
  case "$PLATFORM_AGENT_CR_READ" in
    "$PLATFORM_AGENT_READ_NO_CONTEXT")
      _scope_check_failed "$mode" "the kubeconfig has no context '${expected_ctx}' to read the PlatformAgent through (run: gcloud container clusters get-credentials ${CLUSTER_NAME} --location ${REGION} --project ${PROJECT_ID})"
      return $?
      ;;
    "$PLATFORM_AGENT_READ_NONE") return 0 ;;
    "$PLATFORM_AGENT_READ_FAILED")
      _scope_check_failed "$mode" "the PlatformAgent in namespace '${namespace}' could not be read through context '${expected_ctx}': ${PLATFORM_AGENT_READ_ERROR}"
      return $?
      ;;
  esac
  if [ "$PLATFORM_AGENT_RECORD_READ" = "$PLATFORM_AGENT_READ_FAILED" ]; then
    _scope_check_failed "$mode" "the values of release '${KUBE_AGENTS_HELM_RELEASE}' in namespace '${namespace}' could not be read: ${PLATFORM_AGENT_READ_ERROR}"
    return $?
  fi
  cr_json="$PLATFORM_AGENT_CR_JSON"
  record_json="$PLATFORM_AGENT_RECORD_JSON"
  served_json="$PLATFORM_AGENT_SERVED_JSON"
  err_file="$(mktemp)"
  # Normalises L, R and K to sorted lists and rules. Values arrive as argv and
  # on stdin, never interpolated into the program text. stderr goes to the
  # file, not into the verdict: an interpreter that warns at startup and exits
  # 0 would otherwise put its warning where the first line is read.
  if ! verdict="$(trap - ERR; printf '%s\n\x1e\n%s\n\x1e\n%s\n' "$cr_json" "$record_json" "$served_json" | python3 -c '
import json, re, sys
cr_text, record_text, served_text = sys.stdin.read().split("\x1e\n", 2)
ok, refuse = sys.argv[1], sys.argv[2]
keys = sys.argv[3:11]
default_cap = int(sys.argv[11])
pool_key_armed = sys.argv[12] == "true"

def split(value):
    return [item for item in re.split(r"[,\s]+", value) if item]

def pool_armed(spec_or_values):
    # spec.security.scopedServiceAccountPool.enabled on the CR, and the same
    # path under platformAgent in the record; absent reads as false.
    security = (spec_or_values or {}).get("security") or {}
    return bool((security.get("scopedServiceAccountPool") or {}).get("enabled"))

def normalise(scope, armed):
    scope = scope or {}
    exclude = scope.get("exclude") or {}
    clusters = sorted(
        {(c["projectId"], c["location"], c["clusterName"]) for c in exclude.get("clusters") or []}
    )
    return {
        "projects": sorted(set(scope.get("projects") or [])),
        "folders": sorted(set(scope.get("folders") or [])),
        "organizations": sorted(set(scope.get("organizations") or [])),
        "sharedVpcHosts": sorted(set(scope.get("sharedVpcHosts") or [])),
        "metricsScopes": sorted(set(scope.get("metricsScopes") or [])),
        "maxProjects": int(scope.get("maxProjects") or default_cap),
        "exclude": {"projects": sorted(set(exclude.get("projects") or [])), "clusters": clusters},
        "scopedPoolEnabled": bool(armed),
    }

def is_empty(scope):
    # Nothing live to protect: no list, no exclusion, the cap at the default
    # the CRD sets, which is what the apply renders for a key left unset, and
    # the pool off, which is what it renders for SCOPED_SA_POOL_ENABLED absent.
    return not (scope["projects"] or scope["folders"] or scope["organizations"]
                or scope["sharedVpcHosts"] or scope["metricsScopes"]
                or scope["exclude"]["projects"] or scope["exclude"]["clusters"]
                or scope["maxProjects"] != default_cap
                or scope["scopedPoolEnabled"])

items = json.loads(cr_text).get("items") or []
if len(items) > 1:
    sys.exit("more than one PlatformAgent is served: " + ", ".join(i["metadata"]["name"] for i in items))
spec = items[0].get("spec") or {} if items else {}
# A CR with no scope block normalises to the empty declaration, so the switch
# is weighed whether or not a scope stands beside it.
live = normalise(spec.get("scope"), pool_armed(spec))
if is_empty(live):
    print(ok)
    sys.exit(0)
def recorded(text):
    values = (json.loads(text or "{}") or {}).get("platformAgent") or {}
    raw = values.get("scope")
    return normalise(raw, pool_armed(values)) if raw is not None else None

records = [r for r in (recorded(record_text), recorded(served_text)) if r is not None]
declared = normalise({
    "projects": split(keys[0]),
    "folders": split(keys[1]),
    "organizations": split(keys[2]),
    "sharedVpcHosts": split(keys[3]),
    "metricsScopes": split(keys[4]),
    "maxProjects": int(keys[7]) if keys[7].strip() else default_cap,
    "exclude": {
        "projects": split(keys[5]),
        "clusters": [dict(zip(("projectId", "location", "clusterName"), t.split("/"))) for t in split(keys[6])],
    },
}, pool_key_armed)
if live in records or live == declared:
    print(ok)
    sys.exit(0)
print(refuse)
print(items[0]["metadata"]["name"])
print("SCOPE_PROJECTS=" + json.dumps(" ".join(live["projects"])))
print("SCOPE_FOLDERS=" + json.dumps(" ".join(live["folders"])))
print("SCOPE_ORGANIZATIONS=" + json.dumps(" ".join(live["organizations"])))
print("SCOPE_SHARED_VPC_HOSTS=" + json.dumps(" ".join(live["sharedVpcHosts"])))
print("SCOPE_METRICS_SCOPES=" + json.dumps(" ".join(live["metricsScopes"])))
print("SCOPE_EXCLUDE_PROJECTS=" + json.dumps(" ".join(live["exclude"]["projects"])))
print("SCOPE_EXCLUDE_CLUSTERS=" + json.dumps(" ".join("/".join(c) for c in live["exclude"]["clusters"])))
# Always among the lines: when the cap is why the compare refused, the key the
# operator has to change may be one they must blank, not set.
print("SCOPE_MAX_PROJECTS=" + json.dumps(str(live["maxProjects"]) if live["maxProjects"] != default_cap else ""))
# The same for the pool switch: blank when the live pool is off, so the lines
# never reproduce a false, and the key an operator may have to blank is named.
print("SCOPED_SA_POOL_ENABLED=" + json.dumps("true" if live["scopedPoolEnabled"] else ""))
' "$SCOPE_VERDICT_OK" "$SCOPE_VERDICT_REFUSE" "${SCOPE_PROJECTS:-}" "${SCOPE_FOLDERS:-}" "${SCOPE_ORGANIZATIONS:-}" "${SCOPE_SHARED_VPC_HOSTS:-}" "${SCOPE_METRICS_SCOPES:-}" "${SCOPE_EXCLUDE_PROJECTS:-}" "${SCOPE_EXCLUDE_CLUSTERS:-}" "${SCOPE_MAX_PROJECTS:-}" "$SCOPE_MAX_PROJECTS_DEFAULT" "$(hcl_bool "${SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}")" 2>"$err_file")"; then
    _scope_check_failed "$mode" "the live and recorded scope could not be compared: $(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//')"
    local rc=$?
    rm -f "$err_file"
    return $rc
  fi
  rm -f "$err_file"
  first_line="${verdict%%$'\n'*}"
  [ "$first_line" != "$SCOPE_VERDICT_OK" ] || return 0
  local lines cr_name
  lines="${verdict#*$'\n'}"
  cr_name="${lines%%$'\n'*}"
  lines="${lines#*$'\n'}"
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    print_warning "The PlatformAgent '${cr_name}' in namespace '${namespace}' declares a scope this install did not write and install.env does not carry (the scoped service account pool's switch counts as part of it). A full upgrade would replace it, and the reconcile would retire the projects it drops, or disarm the pool; the plan below shows the change. Record the live declaration in install.env first:"
  else
    print_error "The PlatformAgent '${cr_name}' in namespace '${namespace}' declares a scope this install did not write and install.env does not carry (the scoped service account pool's switch counts as part of it). The first apply whose rendered scope differs from the recorded one replaces it, and the reconcile then retires the projects it drops, deleting their Cluster Agent profiles over its next two clean runs; a pool armed on the CR that SCOPED_SA_POOL_ENABLED does not record is disarmed the same way, its members destroyed and the credential broker put on the agent's own credential."
    print_info "Record the live declaration in install.env and re-run:"
  fi
  while IFS= read -r first_line; do
    print_info "  ${first_line}"
  done <<<"$lines"
  [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ] && return 0
  print_info "Or, if install.env is right and the PlatformAgent is not, edit the PlatformAgent's spec.scope (and spec.security.scopedServiceAccountPool.enabled) to what install.env declares and re-run; the apply then renders the same value it already holds."
  return 1
}

# Preflight for a declared folder or organisation, before the apply that
# would bind the agent's roles on the container. The IAM probe is made as the
# identity Terraform applies with, read the way the google provider reads its
# credentials (_scope_terraform_access_token), which need not be gcloud's
# active account; the API and policy reads go through gcloud's active
# account, whose answer does not depend on who asks: (1) the Cloud Asset API
# the reconcile's container search calls can be enabled in the host project,
# meaning it is enabled already or no effective organisation policy forbids
# it, (2) this identity can set IAM policy on every container named, so
# the apply does not stop partway with the API enabled and some containers
# bound, and (3) while the scoped service account pool is armed
# (scope_pool_lists_containers), this identity can search every container's
# members through that API, which the plan does for the pool after
# enable_scope_selector_apis has enabled it and refuses without. Every
# container is probed and every failure named before the run
# stops (docs/designs/multi-project-scope.md §6); a probe that cannot decide
# (no curl, no token, a transport error) warns and lets the apply speak,
# because an apply that fails to bind fails loudly, unlike the scope replace
# refuse_apply_over_undeclared_scope guards against. An install that declares
# no container returns silently and never touches the Asset API. $1 "warn"
# turns the refusal into a warning: upgrade.sh --plan applies nothing, and
# install.sh --generate-only hands the apply to an identity that may not be
# the one at the keyboard.
# Caller defines print_error / print_info / print_warning.
check_scope_container_access() {
  local mode="${1:-$SCOPE_CHECK_MODE_REFUSE}"
  local folders="${SCOPE_FOLDERS:-}" organizations="${SCOPE_ORGANIZATIONS:-}"
  [[ "${folders}${organizations}" == *[![:space:],]* ]] || return 0
  local project="${PROJECT_ID:-}" entry token="" constraint failures=() undecided=() rc had_noglob=false identity properties reason pool_lists=false
  identity="$(_scope_terraform_identity_label)"
  ! scope_pool_lists_containers || pool_lists=true
  if [[ "$organizations" == *[![:space:],]* ]]; then
    print_warning "SCOPE_ORGANIZATIONS binds the agent's read roles on the whole organisation, every project in it included. The design recommends folders until the scoped service account pool grants authority (docs/designs/multi-project-scope.md §9)."
  fi
  # Every probe below is called in a `||` list: the front doors run under
  # `set -eE` with an ERR trap, and a probe answering "denied" is an answer,
  # not an error, on the bare call upgrade.sh --plan makes as well as on the
  # `|| exit 1` call the applying modes make. Each clears the ERR trap inside
  # its substitution: bash 3.2 fires an inherited one there on the probe's
  # non-zero return, before the `||` is consulted.
  if ! _scope_asset_api_enabled "$project"; then
    rc=0
    constraint="$(trap - ERR; _scope_policy_denying_asset_api "$project")" || rc=$?
    if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
      failures+=("${SCOPE_ASSET_API} cannot be enabled in project '${project}': the effective organisation policy ${constraint} denies it, and the reconcile resolves a folder or organisation through that API. Ask the organisation's administrator for an exception, or declare explicit SCOPE_PROJECTS instead.")
    elif [ "$rc" -eq "$SCOPE_PROBE_UNDECIDED" ]; then
      undecided+=("whether ${SCOPE_ASSET_API} can be enabled in project '${project}' (the organisation policy could not be read)")
    fi
  fi
  if ! command -v curl >/dev/null 2>&1; then
    undecided+=("whether ${identity} can set IAM policy on the declared containers (curl is not installed)")
  elif properties="$(_scope_gcloud_auth_properties_in_the_way)" && [ -n "$properties" ]; then
    undecided+=("whether ${identity} can set IAM policy on the declared containers (gcloud's active configuration sets ${properties}, which its token mint honours and Terraform does not; run: gcloud config unset <property>, or set GOOGLE_IMPERSONATE_SERVICE_ACCOUNT to apply as that account)")
  elif ! token="$(trap - ERR; _scope_terraform_access_token)" || [ -z "$token" ]; then
    undecided+=("whether ${identity} can set IAM policy on the declared containers ($(_scope_terraform_token_remedy))")
  else
    local IFS=$', \t\n'
    case "$-" in *f*) had_noglob=true ;; esac
    set -f
    for entry in $folders; do
      [ -n "$entry" ] || continue
      rc=0
      reason="$(trap - ERR; _scope_container_can_set_iam "folders/${entry}" "$SCOPE_FOLDER_SET_IAM_PERMISSION" "$token")" || rc=$?
      if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
        failures+=("${identity} cannot set IAM policy on folders/${entry} (${SCOPE_FOLDER_SET_IAM_PERMISSION}), or the folder does not exist; the apply would fail binding the agent's roles there. Ask for roles/resourcemanager.folderIamAdmin on the folder for that identity, or drop it from SCOPE_FOLDERS.")
      elif [ "$rc" -ne "$SCOPE_PROBE_GRANTED" ]; then
        # Undecided, and any status the probe does not define: nothing but a
        # granted answer passes silently.
        undecided+=("whether ${identity} can set IAM policy on folders/${entry}${reason:+ ($reason)}")
      fi
      $pool_lists || continue
      rc=0
      reason="$(trap - ERR; _scope_container_can_set_iam "folders/${entry}" "$SCOPE_CONTAINER_ASSET_SEARCH_PERMISSION" "$token")" || rc=$?
      if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
        failures+=("${identity} cannot list the members of folders/${entry} (${SCOPE_CONTAINER_ASSET_SEARCH_PERMISSION}); the plan ${SCOPE_POOL_CONTAINER_READ_REASON} and would refuse. Ask for ${SCOPE_CONTAINER_ASSET_SEARCH_ROLE} on the folder for that identity, set SCOPED_SA_POOL_ENABLED=false, or drop it from SCOPE_FOLDERS.")
      elif [ "$rc" -ne "$SCOPE_PROBE_GRANTED" ]; then
        undecided+=("whether ${identity} can list the members of folders/${entry}${reason:+ ($reason)}")
      fi
    done
    for entry in $organizations; do
      [ -n "$entry" ] || continue
      rc=0
      reason="$(trap - ERR; _scope_container_can_set_iam "organizations/${entry}" "$SCOPE_ORGANIZATION_SET_IAM_PERMISSION" "$token")" || rc=$?
      if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
        failures+=("${identity} cannot set IAM policy on organizations/${entry} (${SCOPE_ORGANIZATION_SET_IAM_PERMISSION}), or the organisation is not visible to it; the apply would fail binding the agent's roles there. Ask for roles/resourcemanager.organizationAdmin for that identity, or drop it from SCOPE_ORGANIZATIONS.")
      elif [ "$rc" -ne "$SCOPE_PROBE_GRANTED" ]; then
        # Undecided, and any status the probe does not define: nothing but a
        # granted answer passes silently.
        undecided+=("whether ${identity} can set IAM policy on organizations/${entry}${reason:+ ($reason)}")
      fi
      $pool_lists || continue
      rc=0
      reason="$(trap - ERR; _scope_container_can_set_iam "organizations/${entry}" "$SCOPE_CONTAINER_ASSET_SEARCH_PERMISSION" "$token")" || rc=$?
      if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
        failures+=("${identity} cannot list the members of organizations/${entry} (${SCOPE_CONTAINER_ASSET_SEARCH_PERMISSION}); the plan ${SCOPE_POOL_CONTAINER_READ_REASON} and would refuse. Ask for ${SCOPE_CONTAINER_ASSET_SEARCH_ROLE} on the organisation for that identity, set SCOPED_SA_POOL_ENABLED=false, or drop it from SCOPE_ORGANIZATIONS.")
      elif [ "$rc" -ne "$SCOPE_PROBE_GRANTED" ]; then
        undecided+=("whether ${identity} can list the members of organizations/${entry}${reason:+ ($reason)}")
      fi
    done
    $had_noglob || set +f
  fi
  for entry in ${undecided[@]+"${undecided[@]}"}; do
    print_warning "The scope container preflight could not decide ${entry}; the apply will report it if it fails."
  done
  [ "${#failures[@]}" -eq 0 ] && return 0
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    # Route-neutral: the warn mode serves upgrade.sh --plan, install.sh
    # --generate-only and the interactive g answer alike, and only the last
    # two hand the apply to lifecycle.sh under credentials this run cannot see.
    for entry in "${failures[@]}"; do print_warning "An applying run would be refused: ${entry}"; done
    return 0
  fi
  for entry in "${failures[@]}"; do print_error "Refusing to apply: ${entry}"; done
  print_info "Nothing was changed. Fix what is named above, or edit SCOPE_FOLDERS and SCOPE_ORGANIZATIONS in install.env, and re-run."
  return 1
}

# True when the plan lists a container's members for the scoped service
# account pool: SCOPED_SA_POOL_ENABLED is a true spelling and a folder or
# organisation is declared. With the pool off no container is read at plan.
scope_pool_lists_containers() {
  is_truthy "${SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}" || return 1
  [[ "${SCOPE_FOLDERS:-}${SCOPE_ORGANIZATIONS:-}" == *[![:space:],]* ]]
}

# The projects beyond the host the apply creates a drift audit-log sink in,
# one per line, sorted, once each, as the composition lists them at plan time
# from the same keys (terraform/examples/full-install/main.tf,
# drift_pubsub_source_projects): SCOPE_PROJECTS less PROJECT_ID, less a
# project an exact SCOPE_EXCLUDE_PROJECTS entry names or a glob there matches
# (the reconcile's fnmatch, whose * ? [seq] and [!seq] a bash case pattern
# shares), less TF_VAR_drift_pubsub_source_exclude_projects. Nothing while the
# drift ingress is off: ENABLE_DRIFT_DETECTOR, or, with that off,
# TF_VAR_enable_drift_pubsub on its own, the two ways write_tfvars_from_state
# lets it reach the apply. A Shared VPC host's or Metrics Scope's members are
# resolved in the plan and are not here. Each list is read through
# csv_list_items, the grammar the tfvars carry.
scope_export_projects() {
  is_truthy "${ENABLE_DRIFT_DETECTOR:-$DEFAULT_ENABLE_DRIFT_DETECTOR}" || is_truthy "${TF_VAR_enable_drift_pubsub:-}" || return 0
  local project pattern excluded kept=() exclude_patterns=() lever_projects=()
  while IFS= read -r pattern; do exclude_patterns+=("$pattern"); done < <(csv_list_items "${SCOPE_EXCLUDE_PROJECTS:-}")
  while IFS= read -r pattern; do lever_projects+=("$pattern"); done < <(csv_list_items "${TF_VAR_drift_pubsub_source_exclude_projects:-}")
  while IFS= read -r project; do
    [ "$project" != "${PROJECT_ID:-}" ] || continue
    excluded=false
    for pattern in ${exclude_patterns[@]+"${exclude_patterns[@]}"}; do
      # The entry is the pattern: an exact ID matches itself. A case pattern
      # is never pathname-expanded, so no set -f is needed around it.
      # shellcheck disable=SC2254
      case "$project" in $pattern) excluded=true; break ;; esac
    done
    $excluded && continue
    for pattern in ${lever_projects[@]+"${lever_projects[@]}"}; do
      [ "$project" != "$pattern" ] || { excluded=true; break; }
    done
    $excluded && continue
    kept+=("$project")
  done < <(csv_list_items "${SCOPE_PROJECTS:-}")
  [ "${#kept[@]}" -gt 0 ] || return 0
  printf '%s\n' "${kept[@]}" | sort -u
}

# Preflight for the drift audit-log sinks the apply creates in the scope's
# other projects (the drift-pubsub module's source_projects), before the apply
# that would create them. For each project scope_export_projects lists, this
# asks Resource Manager whether the identity Terraform applies with holds
# logging.sinks.create there, through the same probe and the same credentials
# check_scope_container_access uses for a container's setIamPolicy, and
# refuses the apply with every project that lacks it named: a sink that
# cannot be created fails the apply at that project, after the host's
# resources and the other projects' sinks have changed (the module's README,
# "Exporting the scope's other projects"). A project the identity is denied
# in whose sink this install's Terraform state already holds
# (tf_state_has_source_sink, read once and only on a denial) is warned
# about, not refused, when the identity can read it (logging.sinks.get,
# asked second): an apply that leaves the sink as it is refreshes it with
# that read and goes ahead, which is how an install made by an owner is
# upgraded by a narrower Day-2 identity; one that changes the sink (its
# filter, which a release can move), recreates or removes it would fail
# there, since the roles that lack create lack update and delete too. The
# warning says so per route: under "warn" the plan that follows shows which
# this apply is; on an applying route the run goes ahead without a further
# prompt, and the way to see first is to stop and run upgrade.sh --plan. An
# identity that cannot read the sink either, or cannot see the project, is
# refused, since the plan's read of the sink fails. A state that cannot be
# read, or holds no such sink, or holds it tainted or deposed (the next
# apply replaces or deletes it), refuses as for a first apply. The
# project's number read and its Logging service agent's mint are left to
# the apply, as the container preflight leaves serviceusage.services.enable.
# A probe that cannot decide warns and lets the apply speak; one whose
# answer holds for every project (the request did not complete, the token
# lacks the scope or was rejected, the API is off in the quota project)
# stops the probing, since each further request would repeat it, or wait
# the full timeout to, and the projects not asked are named in one warning.
# An install that lists no such
# project returns silently and asks nothing. $1 "warn" turns the refusal into
# a warning, on the routes the container preflight warns on.
# Caller defines print_error / print_info / print_warning.
check_scope_export_sink_access() {
  local mode="${1:-$SCOPE_CHECK_MODE_REFUSE}"
  local projects entry token="" failures=() undecided=() unasked=() existing=() stop=false rc identity properties reason had_noglob=false
  local state="" state_read=false
  projects="$(scope_export_projects)"
  [ -n "$projects" ] || return 0
  identity="$(_scope_terraform_identity_label)"
  if ! command -v curl >/dev/null 2>&1; then
    undecided+=("whether ${identity} can create a Log Router sink in the scope's projects (curl is not installed)")
  elif properties="$(_scope_gcloud_auth_properties_in_the_way)" && [ -n "$properties" ]; then
    undecided+=("whether ${identity} can create a Log Router sink in the scope's projects (gcloud's active configuration sets ${properties}, which its token mint honours and Terraform does not; run: gcloud config unset <property>, or set GOOGLE_IMPERSONATE_SERVICE_ACCOUNT to apply as that account)")
  elif ! token="$(trap - ERR; _scope_terraform_access_token)" || [ -z "$token" ]; then
    undecided+=("whether ${identity} can create a Log Router sink in the scope's projects ($(_scope_terraform_token_remedy))")
  else
    # Each probe is called in a `||` list: a denied answer is an answer, not
    # an error, under the front doors' ERR trap, which each clears inside its
    # substitution as the container preflight does. Globbing off around the
    # unquoted split, as the container preflight has it: an entry carrying a
    # glob character would otherwise be replaced by the files it matches.
    case "$-" in *f*) had_noglob=true ;; esac
    set -f
    for entry in $projects; do
      if $stop; then
        unasked+=("$entry")
        continue
      fi
      rc=0
      reason="$(trap - ERR; _scope_container_can_set_iam "projects/${entry}" "$SCOPE_SINK_CREATE_PERMISSION" "$token")" || rc=$?
      if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
        # The state is read on the first denial alone: a run with every
        # project granted never reads it.
        if ! $state_read; then
          state="$(tf_state_read)" || state=""
          state_read=true
        fi
        if tf_state_has_source_sink "$state" "$entry"; then
          # The sink is there to be left alone only if this identity can read
          # it: the plan refreshes it, and a 403 or 404 above may mean the
          # project itself is not visible.
          rc=0
          reason="$(trap - ERR; _scope_container_can_set_iam "projects/${entry}" "$SCOPE_SINK_GET_PERMISSION" "$token")" || rc=$?
          if [ "$rc" -eq "$SCOPE_PROBE_DENIED" ]; then
            failures+=("${identity} cannot read this install's drift audit-log sink in project '${entry}' (${SCOPE_SINK_GET_PERMISSION}), or the project is not visible to it, and cannot create one (${SCOPE_SINK_CREATE_PERMISSION}); the plan reads the sink and would fail there, or the apply would at that project's read, after the host's resources and the other projects' sinks have changed. Ask for ${SCOPE_SINK_CREATE_ROLE} in project '${entry}' for that identity, or ${SCOPE_SINK_READ_ROLE} there for an apply that leaves the sink as it is.")
          else
            [ "$rc" -eq "$SCOPE_PROBE_GRANTED" ] || undecided+=("whether ${identity} can read this install's drift audit-log sink in project '${entry}'${reason:+ ($reason)}")
            if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
              existing+=("${identity} cannot create a Log Router sink in project '${entry}' (${SCOPE_SINK_CREATE_PERMISSION}), and this install's drift audit-log sink there is already in its Terraform state: an apply that leaves the sink as it is goes ahead, and one that changes it, which a release that moves the sink filter does, recreates it or removes it would fail there, after the host's resources and the other projects' sinks have changed. The plan below shows which this apply is; ask for ${SCOPE_SINK_CREATE_ROLE} in project '${entry}' for that identity before one that changes it.")
            else
              existing+=("${identity} cannot create a Log Router sink in project '${entry}' (${SCOPE_SINK_CREATE_PERMISSION}), and this install's drift audit-log sink there is already in its Terraform state: an apply that leaves the sink as it is goes ahead, and one that changes it, which a release that moves the sink filter does, recreates it or removes it would fail there, after the host's resources and the other projects' sinks have changed. This run applies without a further prompt; to see which this apply is first, stop it and run upgrade.sh --plan, and ask for ${SCOPE_SINK_CREATE_ROLE} in project '${entry}' for that identity before one that changes it.")
            fi
          fi
        else
          failures+=("${identity} cannot create a Log Router sink in project '${entry}' (${SCOPE_SINK_CREATE_PERMISSION}), or the project is not visible to it; an apply that creates the project's drift audit-log sink would fail there, after the host's resources and the other projects' sinks have changed. Ask for ${SCOPE_SINK_CREATE_ROLE} in project '${entry}' for that identity. A project that is to have no sink is added to TF_VAR_drift_pubsub_source_exclude_projects in install.env (it stays in the scope) or dropped from SCOPE_PROJECTS; removing a sink it already has needs the same role.")
        fi
      elif [ "$rc" -ne "$SCOPE_PROBE_GRANTED" ]; then
        undecided+=("whether ${identity} can create a Log Router sink in project '${entry}'${reason:+ ($reason)}")
        case "$reason" in
          "$SCOPE_PROBE_TRANSPORT_FAILURE_REASON" | "$SCOPE_PROBE_UNAUTHENTICATED_REASON" | "$SCOPE_PROBE_TOKEN_SCOPE_REASON" | "$SCOPE_PROBE_API_OFF_REASON") stop=true ;;
        esac
      fi
    done
    $had_noglob || set +f
    if [ "${#unasked[@]}" -gt 0 ]; then
      undecided+=("whether ${identity} can create a Log Router sink in ${unasked[*]} (not asked: the answer above holds for every project)")
    fi
  fi
  for entry in ${undecided[@]+"${undecided[@]}"}; do
    print_warning "The scope export preflight could not decide ${entry}; the apply will report it if it fails."
  done
  for entry in ${existing[@]+"${existing[@]}"}; do
    print_warning "An apply that changes an existing sink would fail: ${entry}"
  done
  [ "${#failures[@]}" -eq 0 ] && return 0
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    for entry in "${failures[@]}"; do print_warning "An applying run would be refused: ${entry}"; done
    return 0
  fi
  for entry in "${failures[@]}"; do print_error "Refusing to apply: ${entry}"; done
  print_info "Nothing was changed. Fix what is named above, or edit SCOPE_PROJECTS, SCOPE_EXCLUDE_PROJECTS or TF_VAR_drift_pubsub_source_exclude_projects in install.env, and re-run."
  return 1
}

# True when the Terraform state text in $1 holds this install's drift
# audit-log sink for the source project $2: a managed
# google_logging_project_sink named source_drift_audit (the drift-pubsub
# module's resource for a project in source_projects) with an instance keyed
# by that project, neither tainted nor deposed: the next apply replaces a
# tainted instance and deletes a deposed one, so neither is a sink an apply
# can leave as it is. Parsed, not grepped, for the reasons
# tf_state_has_cluster gives: an entry with no instance manages nothing, and
# the host's own sink (drift_audit) is not a source sink. An empty or
# unparseable state, and a state that holds no such instance, read as false,
# which the caller treats as a sink still to be created.
tf_state_has_source_sink() {
  local state="${1:-}" project="${2:-}"
  [ -n "$state" ] && [ -n "$project" ] || return 1
  (trap - ERR; printf '%s' "$state" | python3 -c '
import json, sys
project, mode, sink_type, sink_name = sys.argv[1:5]
try:
    doc = json.load(sys.stdin) or {}
except Exception:
    sys.exit(1)
for resource in (doc.get("resources") or []) if isinstance(doc, dict) else []:
    if not isinstance(resource, dict):
        continue
    if resource.get("mode") != mode or resource.get("type") != sink_type or resource.get("name") != sink_name:
        continue
    for instance in resource.get("instances") or []:
        if not isinstance(instance, dict) or instance.get("index_key") != project:
            continue
        if instance.get("status") == "tainted" or instance.get("deposed"):
            continue
        sys.exit(0)
sys.exit(1)
' "$project" "$TF_RESOURCE_MODE_MANAGED" "$TF_LOGGING_SINK_TYPE" "$TF_SOURCE_SINK_NAME" 2>/dev/null)
}

# Prints, space-separated, the APIs the plan reads for the selectors the
# environment declares (SCOPE_METRICS_SCOPE_APIS for SCOPE_METRICS_SCOPES,
# SCOPE_SHARED_VPC_HOST_APIS for SCOPE_SHARED_VPC_HOSTS, SCOPE_ASSET_API for
# the pool's listing of a declared folder's or organisation's members);
# nothing when none is declared.
scope_selector_apis() {
  local apis=""
  if [[ "${SCOPE_METRICS_SCOPES:-}" == *[![:space:],]* ]]; then
    apis="$SCOPE_METRICS_SCOPE_APIS"
  fi
  if [[ "${SCOPE_SHARED_VPC_HOSTS:-}" == *[![:space:],]* ]]; then
    apis+="${apis:+ }$SCOPE_SHARED_VPC_HOST_APIS"
  fi
  if scope_pool_lists_containers; then
    apis+="${apis:+ }$SCOPE_ASSET_API"
  fi
  printf '%s' "$apis"
}

# Prints what the plan does through the APIs scope_selector_apis names, as
# the clause(s) after "the plan": the selector read, the pool's container
# listing, or both joined; nothing when scope_selector_apis prints nothing.
scope_selector_apis_reason() {
  local reason=""
  if [[ "${SCOPE_SHARED_VPC_HOSTS:-}${SCOPE_METRICS_SCOPES:-}" == *[![:space:],]* ]]; then
    reason="$SCOPE_SELECTOR_READ_REASON"
  fi
  if scope_pool_lists_containers; then
    reason+="${reason:+ and }$SCOPE_POOL_CONTAINER_READ_REASON"
  fi
  printf '%s' "$reason"
}

# Prints the APIs of scope_selector_apis not enabled in project $1,
# space-separated (nothing when all are on); returns 1 when the listing
# failed, and the caller decides what that means. Read through gcloud's
# active account, whose answer does not depend on who asks.
scope_selector_apis_missing() {
  local project="$1" enabled api missing=""
  enabled="$(trap - ERR; gcloud services list --enabled --project "$project" --format='value(config.name)' 2>/dev/null)" || return 1
  for api in $(scope_selector_apis); do
    grep -qx "$api" <<<"$enabled" || missing+="${missing:+ }$api"
  done
  printf '%s' "$missing"
}

# Enables, in the management project, whichever of the APIs the plan-time
# resolution of the declared Shared VPC hosts or Metrics Scopes reads, or the
# scoped service account pool's listing of a declared folder's or
# organisation's members (scope_selector_apis), is not enabled yet. The reads
# run in the plan and are billed to that project, and the composition enables
# the APIs only in the apply that follows, so a first install that declared a
# selector, or armed the pool beside a container, would otherwise be refused
# at plan with the API reported disabled. Nothing is called when every API is
# on already, which is every re-run and every Day-2 apply of an existing
# install, and nothing when no selector is declared and no container is
# listed. The
# enable runs as gcloud's active account, like the KMS enablement beside it;
# a failure is a warning and the run goes on, because the plan reports a
# disabled API with the same command as the remedy, and an account that
# cannot enable services may still not be the one Terraform applies with.
# Runs where the apply is about to happen, never on a plan or a generate-only
# run, whose handoff names the command instead. $1 the project (PROJECT_ID by
# default). Caller defines print_info / print_warning.
enable_scope_selector_apis() {
  [ -n "$(scope_selector_apis)" ] || return 0
  local project="${1:-${PROJECT_ID:-}}" missing rc=0 reason
  reason="$(scope_selector_apis_reason)"
  missing="$(trap - ERR; scope_selector_apis_missing "$project")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    missing="$(scope_selector_apis)"
    print_info "The enabled APIs of project '${project}' could not be listed; enabling ${missing// /, }, which the plan reads when it ${reason}, and which is idempotent..."
  elif [ -z "$missing" ]; then
    return 0
  else
    print_info "Enabling ${missing// /, } in project '${project}': the plan ${reason} through it, before the apply that would otherwise enable it..."
  fi
  # shellcheck disable=SC2086
  if ! (trap - ERR; gcloud services enable $missing --project="$project"); then
    print_warning "Could not enable ${missing// /, } in project '${project}' as gcloud's active account. If the plan is refused with the API reported disabled, enable it with an account that can (gcloud services enable ${missing} --project=${project}) and re-run."
  fi
}

# The credentials the google provider will apply with, read in its own order
# of precedence: GOOGLE_OAUTH_ACCESS_TOKEN; else the key file or inline key
# JSON in GOOGLE_CREDENTIALS, GOOGLE_CLOUD_KEYFILE_JSON or GCLOUD_KEYFILE_JSON
# (an existing path is a file, anything else is the key's JSON, the provider's
# own rule); else the Application Default Credentials, which read
# GOOGLE_APPLICATION_CREDENTIALS first; each impersonating
# GOOGLE_IMPERSONATE_SERVICE_ACCOUNT when the operator set it, the token
# serving only as the source credential then. gcloud's own CLOUDSDK_AUTH_*
# variables are cleared for every mint, because the provider does not read
# them and a gcloud impersonation the operator configured for other work
# would otherwise answer for an identity Terraform never uses. The value of a
# credential variable is never printed: the variable's name is enough, and an
# inline key is a private key. Three readers of that one rule: the variable
# that holds the credentials, a label for messages, and the token itself.
_scope_terraform_credentials_var() {
  if [ -n "${GOOGLE_OAUTH_ACCESS_TOKEN:-}" ]; then printf 'GOOGLE_OAUTH_ACCESS_TOKEN'
  elif [ -n "${GOOGLE_CREDENTIALS:-}" ]; then printf 'GOOGLE_CREDENTIALS'
  elif [ -n "${GOOGLE_CLOUD_KEYFILE_JSON:-}" ]; then printf 'GOOGLE_CLOUD_KEYFILE_JSON'
  elif [ -n "${GCLOUD_KEYFILE_JSON:-}" ]; then printf 'GCLOUD_KEYFILE_JSON'
  fi
}

# Names the identity the probe is made as, so a refusal sends the operator to
# grant a role to the principal that will apply, not to whatever ADC the
# workstation holds.
_scope_terraform_identity_label() {
  local var base
  var="$(_scope_terraform_credentials_var)"
  case "$var" in
    GOOGLE_OAUTH_ACCESS_TOKEN) base="the identity behind GOOGLE_OAUTH_ACCESS_TOKEN" ;;
    "") base="the Application Default Credentials${GOOGLE_APPLICATION_CREDENTIALS:+ in GOOGLE_APPLICATION_CREDENTIALS}" ;;
    *) base="the credentials in ${var}" ;;
  esac
  if [ -n "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ]; then
    printf '%s impersonating %s (the identity Terraform applies with)' "$base" "$GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"
  else
    printf '%s (the identity Terraform applies with)' "$base"
  fi
}

# What to do when no token could be minted for those credentials, by source.
_scope_terraform_token_remedy() {
  local var creds
  var="$(_scope_terraform_credentials_var)"
  case "$var" in
    GOOGLE_OAUTH_ACCESS_TOKEN)
      printf 'gcloud could not mint an impersonated token from GOOGLE_OAUTH_ACCESS_TOKEN; check the token is current and may impersonate %s' "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ;;
    "")
      if [ -z "${GOOGLE_APPLICATION_CREDENTIALS:-}" ]; then
        printf 'gcloud could not mint an access token for them; run: gcloud auth application-default login'
      elif [ -f "$GOOGLE_APPLICATION_CREDENTIALS" ]; then
        printf 'the key file GOOGLE_APPLICATION_CREDENTIALS names could not mint a token; check it is a valid service-account key%s, or unset the variable to use the login credentials' "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:+ that may impersonate $GOOGLE_IMPERSONATE_SERVICE_ACCOUNT}"
      else
        printf 'GOOGLE_APPLICATION_CREDENTIALS names a file that does not exist; the apply would fail the same way'
      fi ;;
    *)
      creds="$(_scope_expand_home "${!var}")"
      if [ -f "$creds" ]; then
        printf 'the key file %s names could not mint a token; check it is a valid service-account key%s' "$var" "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:+ that may impersonate $GOOGLE_IMPERSONATE_SERVICE_ACCOUNT}"
      else
        # Not an existing file, and gcloud refused it as key JSON. Which of
        # the two the operator meant is not decidable here and the value is
        # never printed, so the remedy names both readings.
        printf '%s is neither a file that exists nor key JSON gcloud accepts; check the path, or that the value is the key'"'"'s JSON itself (not base64)%s' "$var" "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:+, and that it may impersonate $GOOGLE_IMPERSONATE_SERVICE_ACCOUNT}"
      fi ;;
  esac
}

# Prints, space-separated, the gcloud auth properties set in the active
# configuration that a gcloud mint would honour and the google provider would
# not: auth/access_token_file always, auth/impersonate_service_account unless
# GOOGLE_IMPERSONATE_SERVICE_ACCOUNT names the account explicitly (the flag
# the mint passes then overrides the property). Empty when none is in the
# way, and when no gcloud mint will be made at all (a raw token with no
# impersonation). A property gcloud cannot report reads as unset.
_scope_gcloud_auth_properties_in_the_way() {
  local property value out=""
  local -a clear=()
  if [ -n "${GOOGLE_OAUTH_ACCESS_TOKEN:-}" ] && [ -z "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ]; then
    return 0
  fi
  # shellcheck disable=SC2207
  clear=($(_scope_gcloud_env_clear_args))
  for property in $SCOPE_GCLOUD_AUTH_PROPERTIES; do
    if [ "$property" = "auth/impersonate_service_account" ] && [ -n "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ]; then
      continue
    fi
    # Under the same cleared environment as the mint: `config get-value`
    # reports the effective value, and a CLOUDSDK_AUTH_* variable would
    # otherwise read as a property the operator never set.
    value="$(trap - ERR; env "${clear[@]}" gcloud config get-value "$property" 2>/dev/null || true)"
    case "$value" in ""|"(unset)") continue ;; esac
    out="${out:+$out }${property}"
  done
  printf '%s' "$out"
}

# Prints the `-u VAR` pairs that clear gcloud's own credential overrides for
# one `env` call. Word-split by the caller into an array (the values are
# variable names, so splitting is safe); no nameref, because the front doors
# run on bash 3.2 as well.
_scope_gcloud_env_clear_args() {
  local keep="${1:-}" var
  for var in $SCOPE_GCLOUD_AUTH_OVERRIDES; do
    [ "$var" = "$keep" ] || printf -- '-u %s ' "$var"
  done
}

# A credential path as the google provider reads it: a leading ~ is the
# home directory (its pathOrContents expands it), which a quoted install.env
# line or a CI environment block hands over unexpanded.
_scope_expand_home() {
  # The literal tilde is the point: shellcheck reads the pattern as a path.
  # shellcheck disable=SC2088
  case "$1" in
    "~") printf '%s' "$HOME" ;;
    "~/"*) printf '%s%s' "$HOME" "${1#\~}" ;;
    *) printf '%s' "$1" ;;
  esac
}

# Prints the access token for those credentials; fails when none can be
# minted. Inline key JSON reaches gcloud through a file that lives only inside
# the subshell that mints the token and is removed on that subshell's exit,
# a signal included, so an interrupted run leaves no private key at rest.
_scope_terraform_access_token() {
  local var creds
  local -a impersonate=() clear=()
  [ -z "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ] || impersonate=("--impersonate-service-account=${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT}")
  # shellcheck disable=SC2207
  clear=($(_scope_gcloud_env_clear_args))
  var="$(_scope_terraform_credentials_var)"
  case "$var" in
    GOOGLE_OAUTH_ACCESS_TOKEN)
      if [ "${#impersonate[@]}" -eq 0 ]; then
        printf '%s' "$GOOGLE_OAUTH_ACCESS_TOKEN"
        return 0
      fi
      # gcloud takes a raw token as its credential through this variable and
      # impersonates on top of it, as the provider does with access_token. The
      # variable is set in the shell's environment for the call, never as an
      # argument to env, whose argv any local user can read; env therefore
      # clears every override but this one.
      # shellcheck disable=SC2207
      clear=($(_scope_gcloud_env_clear_args CLOUDSDK_AUTH_ACCESS_TOKEN))
      (trap - ERR; CLOUDSDK_AUTH_ACCESS_TOKEN="$GOOGLE_OAUTH_ACCESS_TOKEN" env "${clear[@]}" gcloud auth print-access-token "${impersonate[@]}" 2>/dev/null)
      return ;;
    "")
      (trap - ERR; env "${clear[@]}" gcloud auth application-default print-access-token ${impersonate[@]+"${impersonate[@]}"} 2>/dev/null)
      return ;;
  esac
  creds="$(_scope_expand_home "${!var}")"
  if [ -f "$creds" ]; then
    (trap - ERR; env "${clear[@]}" GOOGLE_APPLICATION_CREDENTIALS="$creds" gcloud auth application-default print-access-token ${impersonate[@]+"${impersonate[@]}"} 2>/dev/null)
    return
  fi
  # Not an existing file, so the key's JSON, whatever byte it starts with
  # (a leading newline or space from a heredoc or a secret store is JSON to
  # the provider too). gcloud validates it; the preflight never parses or
  # prints it.
  (
    trap - ERR
    key_file="$(mktemp)"
    trap 'rm -f "$key_file"' EXIT
    trap 'rm -f "$key_file"; exit 130' INT TERM HUP
    (umask 077; printf '%s' "$creds" >"$key_file")
    env "${clear[@]}" GOOGLE_APPLICATION_CREDENTIALS="$key_file" gcloud auth application-default print-access-token ${impersonate[@]+"${impersonate[@]}"} 2>/dev/null
  )
}

# True when the Asset API is already enabled in the host project. A listing
# that fails reads as not enabled, which sends the caller to the policy read.
_scope_asset_api_enabled() {
  local project="$1" enabled
  enabled="$(trap - ERR; gcloud services list --enabled --project "$project" \
    --filter="config.name=${SCOPE_ASSET_API}" --format="value(config.name)" 2>/dev/null)" || return 1
  [ "$enabled" = "$SCOPE_ASSET_API" ]
}

# Prints the constraint whose effective policy on the host project denies the
# Asset API and returns SCOPE_PROBE_DENIED; returns SCOPE_PROBE_GRANTED with
# nothing printed when both policies were read and neither denies it,
# SCOPE_PROBE_UNDECIDED when either could not be fetched or, fetched, could
# not be parsed (a constraint that has no policy set reads as not denying). Both service-usage constraints are read, because an
# organisation may still carry the legacy one. Only the enforced `spec` is
# read: a `dryRunSpec` enforces nothing, and an organisation trialling a
# constraint in dry run must not be refused for it. A parse failure is its
# own answer, never "not denied": the reader exits with the probe's three
# statuses, as the IAM probe's does.
_scope_policy_denying_asset_api() {
  local project="$1" constraint policy unread=false rc
  for constraint in $SCOPE_SERVICE_USAGE_CONSTRAINTS; do
    if ! policy="$(trap - ERR; gcloud org-policies describe "$constraint" --project="$project" --effective --format=json 2>/dev/null)"; then
      unread=true
      continue
    fi
    rc=0
    (trap - ERR; printf '%s' "$policy" | python3 -c '
import json, sys
api = sys.argv[1]
denied, not_denied, undecided = (int(a) for a in sys.argv[2:5])
try:
    doc = json.load(sys.stdin) or {}
except Exception:
    sys.exit(undecided)
if not isinstance(doc, dict):
    sys.exit(undecided)
rules = ((doc.get("spec") or {}).get("rules")) or []
for rule in rules:
    if rule.get("denyAll"):
        sys.exit(denied)
    values = rule.get("values") or {}
    if api in (values.get("deniedValues") or []):
        sys.exit(denied)
    allowed = values.get("allowedValues") or []
    if allowed and api not in allowed:
        sys.exit(denied)
sys.exit(not_denied)
' "$SCOPE_ASSET_API" "$SCOPE_PROBE_DENIED" "$SCOPE_PROBE_GRANTED" "$SCOPE_PROBE_UNDECIDED" 2>/dev/null) || rc=$?
    case "$rc" in
      "$SCOPE_PROBE_DENIED")
        printf '%s' "constraints/${constraint}"
        return "$SCOPE_PROBE_DENIED" ;;
      "$SCOPE_PROBE_GRANTED") ;;
      *) unread=true ;;
    esac
  done
  # A constraint that could not be read may still deny: only a full read
  # that found no denial passes.
  $unread && return "$SCOPE_PROBE_UNDECIDED"
  return "$SCOPE_PROBE_GRANTED"
}

# Asks Resource Manager whether the token's identity holds one permission on a
# resource, through testIamPermissions, which never mutates and answers for
# the caller alone. $1 folders/<id>, organizations/<id> or projects/<id>; $2
# the permission (any the resource carries, not only an IAM one: the sink
# preflight asks a project for logging.sinks.create); $3 the access token.
# Returns SCOPE_PROBE_GRANTED, _DENIED (a 200 without the permission, a 404,
# or a 403 that is a permission answer: a resource the caller cannot see
# cannot be bound or written to) or _UNDECIDED (transport failure, a 403
# for the API being off in the quota project or for a token minted without
# the cloud-platform scope, any other status, an unreadable body), printing
# for an undecided answer the reason, which the caller's warning carries so
# the remedy names the cause rather than a grant.
_scope_container_can_set_iam() {
  local resource="$1" permission="$2" token="$3" response status body rc=0
  # The bearer token goes to curl on its stdin (-H @-), never argv, where any
  # local user could read it from the process table for the request's
  # duration, and never a file, which an interrupted run would leave behind.
  # -g: curl's own URL globbing off, so a resource name carrying [ or { (a
  # mistyped project ID) is sent as is and answered, rather than refused by
  # curl before any request, which would read as the endpoint being down.
  if ! response="$(trap - ERR; printf 'Authorization: Bearer %s\n' "$token" | curl -sSg --max-time "$SCOPE_PREFLIGHT_HTTP_TIMEOUT_SECONDS" -X POST \
    -H @- -H "Content-Type: application/json" \
    -d "{\"permissions\":[\"${permission}\"]}" \
    -w $'\n%{http_code}' "${RESOURCE_MANAGER_API_URL}/${resource}:testIamPermissions" 2>/dev/null)"; then
    printf '%s' "$SCOPE_PROBE_TRANSPORT_FAILURE_REASON"
    return "$SCOPE_PROBE_UNDECIDED"
  fi
  status="${response##*$'\n'}"
  body="${response%$'\n'*}"
  case "$status" in
    200)
      # The parser exits with the probe's own answer: granted, denied, or
      # undecided for a body that is not the JSON the API documents.
      (trap - ERR; printf '%s' "$body" | python3 -c '
import json, sys
granted, denied, undecided = (int(a) for a in sys.argv[2:5])
try:
    held = (json.load(sys.stdin) or {}).get("permissions") or []
except Exception:
    sys.exit(undecided)
sys.exit(granted if sys.argv[1] in held else denied)
' "$permission" "$SCOPE_PROBE_GRANTED" "$SCOPE_PROBE_DENIED" "$SCOPE_PROBE_UNDECIDED" 2>/dev/null) || rc=$?
      [ "$rc" -ne "$SCOPE_PROBE_UNDECIDED" ] || printf 'Resource Manager answered 200 with a body that is not the JSON it documents'
      return "$rc" ;;
    403)
      # Two 403s are not permission answers: a token minted without the
      # cloud-platform scope (the remedy is the token's scope, not a grant),
      # and the Resource Manager API being off in the credential's quota
      # project (the apply enables that API before it binds).
      if grep -qE "$SCOPE_PROBE_TOKEN_SCOPE_PATTERN" <<<"$body"; then
        printf '%s' "$SCOPE_PROBE_TOKEN_SCOPE_REASON"
        return "$SCOPE_PROBE_UNDECIDED"
      fi
      if grep -qE "$SCOPE_PROBE_NOT_A_PERMISSION_ANSWER_PATTERN" <<<"$body"; then
        printf '%s' "$SCOPE_PROBE_API_OFF_REASON"
        return "$SCOPE_PROBE_UNDECIDED"
      fi
      return "$SCOPE_PROBE_DENIED" ;;
    404) return "$SCOPE_PROBE_DENIED" ;;
    401)
      # Not a permission answer either: a raw GOOGLE_OAUTH_ACCESS_TOKEN that
      # has expired reaches here unminted, and the answer is the same for
      # every resource.
      printf '%s' "$SCOPE_PROBE_UNAUTHENTICATED_REASON"
      return "$SCOPE_PROBE_UNDECIDED" ;;
    *)
      printf 'Resource Manager answered HTTP %s' "$status"
      return "$SCOPE_PROBE_UNDECIDED" ;;
  esac
}

# The check above could not decide. A refusal, except under "warn" (a plan
# applies nothing), where it is a warning and the run goes on.
_scope_check_failed() {
  local mode="$1" reason="$2"
  if [ "$mode" = "$SCOPE_CHECK_MODE_WARN" ]; then
    print_warning "The scope check did not run: ${reason}. The full upgrade runs it and refuses if it cannot."
    return 0
  fi
  print_error "Refusing to apply: ${reason}."
  print_info "The apply would render spec.scope from install.env over whatever the PlatformAgent holds, and a scope it holds that install.env does not declare would be replaced. Fix the read, or record the live declaration in install.env, and re-run."
  return 1
}

# The chart in this file's tree refuses platformAgent.integration.teams.backend:
# hermes, and upgrade.sh's operator and harness modes send the release's
# recorded values back to it. In operator mode the chart step would refuse the
# value only after the new CRDs were applied, so upgrade.sh refuses it here
# first, in both modes, before its apply gate. $1 the Helm release, $2 the
# values the chart step sends, as JSON (upgrade.sh's RETAG_VALUES_JSON);
# nothing else is read. Only the answer hermes refuses: retag_values parsed the
# same text just before, so a read that fails here has no cause of its own to
# report. Caller defines print_error / print_info.
refuse_teams_backend_hermes_in_recorded_values() {
  local release="${1:-}" values="${2:-}" backend
  backend="$(trap - ERR; printf '%s' "$values" | python3 -c '
import json
import sys

PATH_SEPARATOR = "."

node = json.loads(sys.stdin.buffer.read())
for key in sys.argv[1].split(PATH_SEPARATOR):
    node = node.get(key) if isinstance(node, dict) else None
print(node if isinstance(node, str) else "")
' "$TEAMS_BACKEND_VALUES_PATH" 2>/dev/null)" || backend=""
  [ "$backend" = "$TEAMS_BACKEND_REFUSED_VALUE" ] || return 0
  print_error "The recorded values of Helm release '${release}' set platformAgent.integration.teams.backend to hermes, which this release refuses."
  print_info "The recorded values change in two ways: your own helm upgrade of the installed chart version that sets the key to gateway or removes it; or a run with --upgrade-mode=full, which applies the Terraform values in the place of the record (if the Terraform variable extra_helm_values sets the key, remove it there first). Then run this upgrade again. No CRD and no chart value of the new release was applied."
  return 1
}

# A full upgrade renders the chart values from Terraform, where only the
# variable extra_helm_values can carry platformAgent.integration.teams.backend
# to the release. A precondition of the composition (outputs.tf beside
# lifecycle.sh) refuses hermes at the plan, but upgrade.sh's Terraform apply
# comes after its CRD step. So upgrade.sh asks Terraform for the resolved
# variable first, before its apply gate, through lifecycle.sh's teams-backend
# subcommand: Terraform's own precedence over install.env, the shell,
# TF_CLI_ARGS and the tfvars files, with no parser of the value here. "$@" is
# the command that runs lifecycle.sh in the composition (upgrade.sh's
# run_lifecycle and the composition directory); the subcommand is appended.
#
# `terraform console` does not read TF_CLI_ARGS_apply, which the apply does.
# So the -var and -var-file words of that variable (-var=..., -var <value>,
# -var-file=..., -var-file <path>, with one dash or two) go to the read in
# TF_CLI_ARGS_console, in their order, behind any text that variable already
# holds. Terraform puts the words of TF_CLI_ARGS behind a command's own, for
# console as for the apply, so a -var in TF_CLI_ARGS wins in both. In
# the environment and not on a command line, because a -var value can hold a
# credential. Each word is written in single quotes, which Terraform's word
# splitter reads back as it stands. No other word of TF_CLI_ARGS_apply goes
# along: console refuses a flag it does not know.
#
# Terraform splits TF_CLI_ARGS_apply with its own word splitter and this
# splits it with Python's shlex, which gives the same words for plain words,
# single quotes, double quotes and \" inside double quotes. It differs for a
# backslash in front of another character inside double quotes (Terraform
# drops the backslash, shlex keeps it) and for an unquoted backtick, (, ), ;,
# &, |, < or >: such a text can make this read fail, or answer for another
# value than the apply gets.
#
# The subcommand prints hermes: refused. A read that fails, for any cause, is
# a refusal with Terraform's error shown, since the apply this run goes on to
# needs the same init and variables; so is a TF_CLI_ARGS_apply that does not
# split (an open quote), which the apply refuses too. Any other answer passes.
# Caller defines print_error / print_info.
refuse_teams_backend_hermes_in_terraform_values() {
  local err_file console_args backend read_rc=0
  err_file="$(trap - ERR; mktemp)" || return 1
  if ! console_args="$(trap - ERR; printf '%s' "${TF_CLI_ARGS_apply:-}" | python3 -c '
import shlex
import sys

VARIABLE_FLAGS = ("var", "var-file")
FLAG_DASHES = ("--", "-")
FLAG_VALUE_SEPARATOR = "="
SINGLE_QUOTE = "\x27"
# A single quote inside single quotes: close them, an escaped quote, open them.
QUOTE_INSIDE_QUOTES = SINGLE_QUOTE + "\\" + SINGLE_QUOTE + SINGLE_QUOTE
WORD_SEPARATOR = " "


def flag_of(word):
    """The name of the flag a word sets, and whether the word holds its value."""
    for dashes in FLAG_DASHES:
        if word.startswith(dashes):
            name, separator, _ = word[len(dashes):].partition(FLAG_VALUE_SEPARATOR)
            return name, bool(separator)
    return None, False


def quoted(word):
    return SINGLE_QUOTE + word.replace(SINGLE_QUOTE, QUOTE_INSIDE_QUOTES) + SINGLE_QUOTE


try:
    words = shlex.split(sys.stdin.read())
except ValueError as error:
    sys.exit(str(error))
kept = []
value_follows = False
for word in words:
    if value_follows:
        kept.append(word)
        value_follows = False
        continue
    name, has_value = flag_of(word)
    if name in VARIABLE_FLAGS:
        kept.append(word)
        value_follows = not has_value
sys.stdout.write(WORD_SEPARATOR.join(quoted(word) for word in kept))
' 2>"$err_file")"; then
    print_error "Could not read the Terraform variable extra_helm_values, so no CRD was applied: TF_CLI_ARGS_apply does not split into shell words ($(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//'))."
    print_info "Fix the quotes or the last backslash in TF_CLI_ARGS_apply and run again."
    rm -f "$err_file"
    return 1
  fi
  print_info "Reading the Terraform variable extra_helm_values (a terraform init, then one evaluation)..."
  backend="$(
    trap - ERR
    if [ -n "$console_args" ]; then
      export TF_CLI_ARGS_console="${TF_CLI_ARGS_console:+${TF_CLI_ARGS_console} }${console_args}"
    fi
    "$@" "$TEAMS_BACKEND_LIFECYCLE_SUBCOMMAND" 2>"$err_file"
  )" || read_rc=$?
  cat "$err_file" >&2
  rm -f "$err_file"
  if [ "$read_rc" -ne 0 ]; then
    print_error "Could not read the Terraform variable extra_helm_values, so no CRD was applied: see the Terraform error above."
    print_info "Fix what Terraform names (its init, its credentials, a state lock, the text of the variable) and run again."
    return 1
  fi
  [ "$backend" = "$TEAMS_BACKEND_REFUSED_VALUE" ] || return 0
  print_error "$TEAMS_BACKEND_TERRAFORM_REFUSAL"
  print_info "Remove the key, or set it to gateway, where you set the variable: install.env, the shell, a -var or -var-file argument, or a tfvars file beside the generated one. Then run again. No CRD and no chart value of the new release was applied."
  return 1
}

# Stores spec.mode "today" on each PlatformAgent that has no spec.mode, before
# apply_crd_upgrades applies the chart's CRDs. An operator before 0.32.0 reads
# an absent spec.mode as "today"; the CRD from 0.32.0 on defaults it to "next",
# and the API server applies a default on every read of a stored object. The
# new CRD would therefore move that operator onto the A2A stack at its own
# image tag before this run replaces it, and keep it there if a step after the
# CRDs fails. The operator from 0.32.0 on moves a stored "today" to "next" on
# its first pass (k8s-operator mode_migration.go), so a run that completes ends
# as before. Every namespace, because the CRD is cluster-wide. A stored value is
# left alone, and under a CRD that defaults the field none reads as empty. No
# PlatformAgent type served is a first install: nothing to store. A read or a
# patch that fails returns 1, and apply_crd_upgrades then applies no CRD. Once
# per run: upgrade.sh calls it before its apply gate, because a failure here
# has applied none of the new release, and the call in apply_crd_upgrades then
# returns at once. It answers the chart CRD's default on spec.mode, and goes
# when that default goes (CrdApplyPinsAnUnsetModeTest checks the pair).
pin_unset_platform_agent_mode() {
  local ctx err_file agent_modes namespace name mode
  [ "$PLATFORM_AGENT_MODE_PINNED" != "true" ] || return 0
  ctx="$(gke_context_name)"
  err_file="$(trap - ERR; mktemp)" || return 1
  # `trap - ERR` for the bash 3.2 reason write_tfvars_from_state gives: a type
  # that is not served is an answer, not an abort.
  if ! agent_modes="$(trap - ERR; kubectl --context "$ctx" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get "$PLATFORM_AGENT_CRD_NAME" --all-namespaces -o "jsonpath=${PLATFORM_AGENT_MODE_LIST_JSONPATH}" 2>"$err_file")"; then
    if grep -qiE "$KUBECTL_NO_RESOURCE_TYPE_PATTERN" "$err_file"; then
      rm -f "$err_file"
      PLATFORM_AGENT_MODE_PINNED="true"
      return 0
    fi
    print_error "Could not read spec.mode from the cluster's PlatformAgents, so no CRD was applied: $(tr '\n' ' ' <"$err_file" | sed 's/[[:space:]]*$//')"
    print_info "Fix the read (kubectl --context ${ctx} get ${PLATFORM_AGENT_CRD_NAME} --all-namespaces) and re-run the same command."
    rm -f "$err_file"
    return 1
  fi
  rm -f "$err_file"
  while read -r namespace name mode; do
    if [ -z "$name" ] || [ -n "$mode" ]; then
      continue
    fi
    if ! kubectl --context "$ctx" patch "$PLATFORM_AGENT_CRD_NAME" "$name" -n "$namespace" \
      --type=merge -p "$PLATFORM_AGENT_MODE_TODAY_PATCH" >/dev/null </dev/null; then
      print_error "Could not set spec.mode to ${PLATFORM_AGENT_MODE_TODAY} on PlatformAgent ${namespace}/${name}, so no CRD was applied: the new CRD would default the absent field to next, which the operator running now would act on."
      print_info "Set it, then re-run the same command: kubectl --context ${ctx} patch ${PLATFORM_AGENT_CRD_NAME} ${name} -n ${namespace} --type=merge -p '${PLATFORM_AGENT_MODE_TODAY_PATCH}'"
      return 1
    fi
    print_info "Set spec.mode to ${PLATFORM_AGENT_MODE_TODAY} on PlatformAgent ${namespace}/${name}: it had none, which the operator running now reads as ${PLATFORM_AGENT_MODE_TODAY} and the new CRD would default to next. The operator this run installs moves it to next."
  done <<<"$agent_modes"
  PLATFORM_AGENT_MODE_PINNED="true"
}

# Helm never touches the crds/ directory on upgrade -- that is Helm's own
# documented behaviour, and the Terraform helm provider inherits it -- so CRD
# schema changes are applied here first, by every front door that re-applies
# the chart to a cluster that already runs it: upgrade.sh's full and operator
# modes, an install.sh re-run and the Day-2 menu (INSTALL.md names the last
# two as the way to change configuration). A field the served CRD lacks is
# pruned from the CR on write, and pruned for good on this path: the release
# record then carries the value, the next render equals the record, and Helm
# sends only the difference between its rendered manifests. Server-side apply,
# because these objects are large and have had several owners; through the
# install's own context by name, never the current one. $1 is the checkout.
apply_crd_upgrades() {
  local repo_dir="${1:?repository directory}"
  pin_unset_platform_agent_mode || return 1
  print_info "Applying CRD updates from charts/kube-agents/crds..."
  kubectl --context "$(gke_context_name)" apply --server-side --force-conflicts \
    -f "${repo_dir}/charts/kube-agents/crds/" >/dev/null
}

# The raw state object, as this install keeps it in GCS. Read straight from
# the bucket rather than through terraform: it is cheaper and earlier than an
# init, it works from a fresh clone, and it runs BEFORE terraform.tfvars exists
# -- the answers it gives are inputs to that file. Returns 1 with no output
# when there is no state, and TF_STATE_RC_UNREADABLE (with a warning) when it
# could not look: a transient GCS error read as "no state" is how an install
# gets retargeted, or told to delete its own service account.
tf_state_read() {
  # Always called as `$(tf_state_read)`, so this runs in a subshell that
  # inherits the front doors' ERR trap (set -E). The `return 1` below for a
  # missing object -- the ordinary fresh-install answer -- would fire that
  # trap in here, printing an abort banner and writing a FAILED report from a
  # probe whose miss is expected, while the caller's `|| return` carries on
  # regardless. Dropping the trap affects this subshell only.
  trap - ERR
  local project="${1:-${PROJECT_ID:-}}"
  local cluster="${2:-${CLUSTER_NAME:-}}"
  if [ -z "$project" ] || [ -z "$cluster" ]; then
    return 1
  fi
  local object state err_file err
  object="gs://$(tf_state_bucket "$project")/$(tf_state_prefix "$cluster")/${TF_STATE_OBJECT}"
  err_file="$(mktemp)"
  if ! state="$(gcloud storage cat "$object" 2>"$err_file")"; then
    err="$(cat "$err_file" 2>/dev/null)"
    rm -f "$err_file"
    if grep -qiE "$GCS_OBJECT_ABSENT_PATTERN" <<<"$err"; then
      return 1
    fi
    # >&2 because the front doors' print_warning writes to stdout, and this
    # function's stdout is the state the caller is capturing.
    print_warning "Could not read the Terraform state at ${object}: ${err:-unknown gcloud failure}. Proceeding as though this install has none; lifecycle.sh refuses the apply if that turns out to be wrong." >&2
    return "$TF_STATE_RC_UNREADABLE"
  fi
  rm -f "$err_file"
  printf '%s' "$state"
}

# Whether this install's Terraform state already MANAGES this cluster, which
# is what decides create_cluster. Three things have to hold, and each one has
# misled the installer on its own:
#
#   - the entry is managed, not a data source. An existing-cluster install
#     records a data-mode "google_container_cluster" in the same state, and
#     matching on type alone flipped such an install's create_cluster back to
#     true on every re-run -- planning a second cluster over the real one;
#   - it has an instance. An apply that died before the create finished leaves
#     a managed entry with an empty instances list, which manages nothing;
#   - the instance IS this cluster: project, location and name all match. State
#     accretes across runs that computed different answers (#1296), and an
#     entry that names some other cluster is not ownership of this one.
#
# Parsed, not grepped, for the reasons above and one more: a `gcloud | grep -q`
# pipeline under pipefail can report a cluster that IS in state as absent when
# grep exits before gcloud finishes writing (the same trap lifecycle.sh
# documents for its own state reads).
tf_state_has_cluster() {
  local state
  state=$(tf_state_read) || return 1
  printf '%s' "$state" | python3 -c '
import json, sys
project, location, name = sys.argv[1:4]
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(1)
wanted_id = f"projects/{project}/locations/{location}/clusters/{name}"
def is_this_cluster(attrs):
    if not isinstance(attrs, dict):
        return False
    if attrs.get("id") == wanted_id:
        return True
    return (attrs.get("project"), attrs.get("location"), attrs.get("name")) == (project, location, name)
managed = any(
    r.get("type") == "google_container_cluster"
    and r.get("mode") == "managed"
    and any(is_this_cluster(i.get("attributes")) for i in r.get("instances", []))
    for r in doc.get("resources", [])
)
sys.exit(0 if managed else 1)
' "${PROJECT_ID}" "${REGION}" "${CLUSTER_NAME}"
}

# Whether this install's Terraform state manages a root-module resource of
# type $1 and name $2 -- managed mode, with at least one instance, for the
# reasons tf_state_has_cluster gives. Returns 1 when it does not, and
# TF_STATE_RC_UNREADABLE when the state could not be read or parsed: for both
# callers "not ours" is the direction that destroys something (the
# composition's cert-manager, a Helm release), so an unreadable state must
# not read as it.
tf_state_manages_resource() {
  local state
  state=$(tf_state_read) || return $?
  printf '%s' "$state" | python3 -c '
import json, sys
rtype, rname, unreadable = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(unreadable)
managed = any(
    r.get("type") == rtype
    and r.get("name") == rname
    and r.get("mode") == "managed"
    and not r.get("module")
    and len(r.get("instances", [])) > 0
    for r in doc.get("resources", [])
)
sys.exit(0 if managed else 1)
' "$1" "$2" "$TF_STATE_RC_UNREADABLE"
}

# Whether this install's Terraform state manages any resource in module $1
# (for example module.github_minter, which the state records as
# module.github_minter[0]): managed mode, with at least one instance. Returns
# 1 when it does not or there is no state, and TF_STATE_RC_UNREADABLE when the
# state could not be read or parsed, which a caller must not read as "no".
tf_state_manages_module() {
  local state
  state=$(tf_state_read) || return $?
  printf '%s' "$state" | python3 -c '
import json, sys
module, unreadable = sys.argv[1], int(sys.argv[2])
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(unreadable)
def in_module(address):
    address = address or ""
    return address == module or address.startswith(module + "[") or address.startswith(module + ".")
managed = any(
    in_module(r.get("module"))
    and r.get("mode") == "managed"
    and len(r.get("instances", [])) > 0
    for r in doc.get("resources", [])
)
sys.exit(0 if managed else 1)
' "$1" "$TF_STATE_RC_UNREADABLE"
}

# The account ids of every google_service_account this install's state
# manages, one per line. Empty when there is no state; tf_state_read's return
# code when there is none or it could not be read, so a caller can tell
# "manages no accounts" from "could not look". A state that downloaded but
# does not parse is the second kind, not the first.
tf_state_service_account_ids() {
  # Called as `$(tf_state_service_account_ids)`, so the same subshell/ERR-trap
  # argument as tf_state_read applies to the non-zero return below.
  trap - ERR
  local state
  state=$(tf_state_read) || return $?
  printf '%s' "$state" | python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(int(sys.argv[1]))
for r in doc.get("resources", []):
    if r.get("type") != "google_service_account" or r.get("mode") != "managed":
        continue
    for i in r.get("instances", []):
        account_id = (i.get("attributes") or {}).get("account_id")
        if account_id:
            print(account_id)
' "$TF_STATE_RC_UNREADABLE"
}

# The name of the Google Chat Pub/Sub subscription this install's state
# manages. Empty when there is no state or the subscription is not in state;
# tf_state_read's return code when the state could not be read or parsed.
# shellcheck disable=SC2120
tf_state_chat_subscription_name() {
  trap - ERR
  local state
  state=$(tf_state_read "$@") || return $?
  printf '%s' "$state" | python3 -c '
import json, sys
rtype, rname, rmode, unreadable = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(unreadable)
for r in doc.get("resources", []):
    if r.get("type") == rtype and r.get("name") == rname and r.get("mode") == rmode:
        for i in r.get("instances", []):
            name = (i.get("attributes") or {}).get("name")
            if name:
                print(name)
                sys.exit(0)
sys.exit(0)
' "$TF_PUBSUB_SUBSCRIPTION_TYPE" "$TF_CHAT_EVENTS_SUBSCRIPTION_NAME" "$TF_RESOURCE_MODE_MANAGED" "$TF_STATE_RC_UNREADABLE"
}

# ─── The minter's per-install names (#3504) ──────────────────────────────────
# The token minter's key ring, key and GSA used to default to one fixed name
# per project, so a second install that took the defaults adopted the first
# install's App key. A new install now derives them from its cluster, and its
# KSA too (#5282): Workload Identity's member names the project, namespace and
# KSA but no cluster, so with one KSA name every install in a project could act
# as every install's minter GSA. An install whose state already holds a
# minter keeps the names in its state: a KMS key ring or key cannot be deleted,
# and renaming one plans a replacement that would leave the old key and its
# versions behind.

# The names a new install derives from its cluster, separated by |: key ring,
# key, GSA, KSA. A GSA id is 6-30 characters, so a cluster name too long for
# "<cluster>-minter" keeps its first 18 characters and gains four hex
# characters of its hash, which keeps two long names that share a prefix apart.
# The KSA needs no such cut: a GKE cluster name is at most 40 characters, so
# "<cluster>-github-minter" fits a 63-character DNS label.
minter_derived_names() {
  local cluster=$1 gsa prefix hash
  gsa="${cluster}-minter"
  if [ "${#gsa}" -gt "$MINTER_GSA_ID_MAX_LEN" ]; then
    # python3 rather than shasum, which needs perl: slim images lack it.
    hash="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:int(sys.argv[2])])' \
      "$cluster" "$MINTER_GSA_HASH_LEN")"
    prefix="${cluster:0:$MINTER_GSA_CLUSTER_PREFIX_LEN}"
    prefix="${prefix%-}"
    gsa="${prefix}-${hash}-minter"
  fi
  printf '%s|%s|%s|%s\n' "${cluster}-minter-keyring" "${cluster}-minter-key" "$gsa" "${cluster}-github-minter"
}

# The minter's key ring, key, GSA and KSA names as this install's state
# records them (module.github_minter[0]; the KSA is the one its Workload
# Identity member names), separated by |; a field the state doesn't hold is
# empty, and all four are when there is no minter in state or no state.
# tf_state_read's return code when the state could not be read.
# shellcheck disable=SC2120
tf_state_minter_names() {
  trap - ERR
  local state
  state=$(tf_state_read "$@") || return $?
  printf '%s' "$state" | python3 -c '
import json, re, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(int(sys.argv[1]))
want = {"google_kms_key_ring": "name", "google_kms_crypto_key": "name", "google_service_account": "account_id"}
found = {}
ksa = ""
for r in doc.get("resources", []):
    if r.get("module") != "module.github_minter[0]" or r.get("mode") != "managed":
        continue
    if r.get("type") == "google_service_account_iam_member" and r.get("name") == "workload_identity":
        for i in r.get("instances", []):
            # serviceAccount:<project>.svc.id.goog[<namespace>/<ksa>]
            m = re.search(r"\[[^/\]]+/([^\]]+)\]$", (i.get("attributes") or {}).get("member") or "")
            if m:
                ksa = m.group(1)
        continue
    attr = want.get(r.get("type"))
    if not attr or r.get("name") != "minter":
        continue
    for i in r.get("instances", []):
        value = (i.get("attributes") or {}).get(attr)
        if value:
            found[r["type"]] = value
print("|".join([found.get(t, "") for t in want] + [ksa]))
' "$TF_STATE_RC_UNREADABLE"
}

# The install a minter key's owner labels name, as <cluster>/<namespace>
# (lifecycle.sh's MINTER_OWNER_*_LABEL; set by the composition's owner_labels),
# or nothing for a key with no owner labels. Returns 1 when the key can't be
# described (absent, or not readable by this identity: lifecycle.sh's own check
# decides then), 2 when it exists and its labels can't be read.
minter_key_owner() {
  local ring=$1 key=$2 location=$3 project=$4 labels pair cluster="" namespace=""
  (trap - ERR; gcloud kms keys describe "$key" --keyring "$ring" --location "$location" \
    --project "$project" --format='value(name)' >/dev/null 2>&1) || return 1
  labels="$(trap - ERR; gcloud kms keys describe "$key" --keyring "$ring" --location "$location" \
    --project "$project" --format='value(labels)' 2>/dev/null)" || return 2
  local IFS=';'
  for pair in $labels; do
    case "$pair" in
      kube-agents-cluster=*)   cluster="${pair#*=}" ;;
      kube-agents-namespace=*) namespace="${pair#*=}" ;;
    esac
  done
  unset IFS
  if [ -n "${cluster}${namespace}" ]; then
    printf '%s/%s\n' "${cluster:-?}" "${namespace:-?}"
  fi
}

# This install's default minter names, separated by |: key ring, key, GSA,
# KSA. An install with a minter in its state gets the names it holds (a field
# the state lacks falls back to the project-wide default it was created under). An
# install with none gets the names derived from its cluster. When the state
# can't be read, nothing can be said about which install this is, so it gets
# the project-wide defaults an existing install was created with, and says so:
# a new install there should set its names.
minter_name_defaults() {
  local project=$1 cluster=$2 names rc=0 ring="" key="" gsa="" ksa=""
  names="$(tf_state_minter_names "$project" "$cluster")" || rc=$?
  if [ "$rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
    print_warning "Could not read this install's Terraform state, so the token minter keeps the project-wide default names (${DEFAULT_KMS_KEYRING}/${DEFAULT_KMS_KEY}, ${DEFAULT_GITHUB_MINTER_GSA_NAME}, KSA ${DEFAULT_GITHUB_MINTER_KSA_NAME}). On a new install, set KMS_KEYRING, KMS_KEY, GITHUB_MINTER_GSA_NAME and GITHUB_MINTER_KSA_NAME to names of its own." >&2
    printf '%s|%s|%s|%s\n' "$DEFAULT_KMS_KEYRING" "$DEFAULT_KMS_KEY" "$DEFAULT_GITHUB_MINTER_GSA_NAME" "$DEFAULT_GITHUB_MINTER_KSA_NAME"
    return 0
  fi
  IFS='|' read -r ring key gsa ksa <<<"$names"
  if [ -n "${ring}${key}${gsa}${ksa}" ]; then
    # A state with no binding yet is an apply that stopped partway. Its KSA is
    # the derived one when its GSA is, since both came from one run's names:
    # the shared default here would hand a new install the name #5282 exists
    # to retire.
    if [ -z "$ksa" ]; then
      local derived_gsa derived_ksa
      IFS='|' read -r _ _ derived_gsa derived_ksa <<<"$(minter_derived_names "$cluster")"
      if [ -n "$gsa" ] && [ "$gsa" = "$derived_gsa" ]; then
        ksa="$derived_ksa"
      fi
    fi
    printf '%s|%s|%s|%s\n' "${ring:-$DEFAULT_KMS_KEYRING}" "${key:-$DEFAULT_KMS_KEY}" \
      "${gsa:-$DEFAULT_GITHUB_MINTER_GSA_NAME}" "${ksa:-$DEFAULT_GITHUB_MINTER_KSA_NAME}"
    return 0
  fi
  minter_derived_names "$cluster"
}

# Refuse an apply that would stop on a service account this install does not
# own. Every GSA the composition creates has ONE fixed name per project while
# state is kept per cluster, so the second install in a project -- or a
# re-install after a teardown that never ran uninstall.sh -- reaches the apply
# with an account that exists in GCP and not in its state, and Terraform 409s
# on it halfway through (#1294). Caught here, before anything is applied, the
# failure names the key that un-collides it.
#
# Refused rather than adopted, deliberately. An import cannot tell a leftover
# from another live install's identity, and adopting the second puts that
# account into THIS install's state -- where this install's uninstall then
# deletes it out from under the other one, with no message on that side. A
# 409 is loud; that is silent. Hence the message, and the key to set.
#
# Reads the generator's answers (TFVARS_ENABLE_GITHUB_MINTER) and the install
# coordinates from the environment, so call it after write_tfvars_from_state,
# and from every door that applies -- install.sh, its Day-2 menu, and
# upgrade.sh, since a minter or Vertex GSA is first planned on whichever of
# them enables the feature. A describe that fails for any reason other than
# absence -- no permission to read IAM, say -- counts as absent here and lets
# the apply report it, which is no worse than today. State that cannot be READ
# is different: "not in state" then means nothing, and the remedy below would
# tell a healthy install to delete its own account, so the check stands down
# and says so. Caller defines print_error / print_info / print_warning.
check_service_account_ownership() {
  local in_state line label key account_id target_project email state_rc=0 agent_id marker members
  local -a candidates=() foreign=()
  agent_id="${PLATFORM_AGENT_GSA_NAME:-$DEFAULT_PLATFORM_AGENT_GSA_NAME}"
  candidates+=("the agent	PLATFORM_AGENT_GSA_NAME	${agent_id}	${PROJECT_ID}")
  if [ "${TFVARS_ENABLE_GITHUB_MINTER:-false}" = "true" ]; then
    candidates+=("the GitHub token minter	GITHUB_MINTER_GSA_NAME	${GITHUB_MINTER_GSA_NAME:-$DEFAULT_GITHUB_MINTER_GSA_NAME}	${PROJECT_ID}")
  fi
  if [ "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}" = "vertex_ai" ]; then
    candidates+=("the LiteLLM gateway	LITELLM_GSA_NAME	${LITELLM_GSA_NAME:-$DEFAULT_LITELLM_GSA_NAME}	${PROJECT_ID}")
  fi
  if is_truthy "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}" \
     && is_truthy "${CHAT_MANAGE_PROJECT:-$DEFAULT_CHAT_MANAGE_PROJECT}" \
     && [ -n "${CHAT_PROJECT_ID:-}" ] \
     && [ "$CHAT_PROJECT_ID" != "$PROJECT_ID" ]; then
    candidates+=("the Google Chat integration	CHAT_GSA_NAME	${CHAT_GSA_NAME:-$DEFAULT_CHAT_GSA_NAME}	${CHAT_PROJECT_ID}")
  fi
  in_state="$(tf_state_service_account_ids)" || state_rc=$?
  if [ "$state_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
    print_warning "Skipping the service-account ownership check: this install's Terraform state could not be read (see above), so nothing can be said about which accounts it owns. If the apply stops on a 409 creating a service account, re-run once the state is readable."
    return 0
  fi
  for line in "${candidates[@]}"; do
    IFS=$'\t' read -r label key account_id target_project <<<"$line"
    if grep -Fxq "$account_id" <<<"$in_state"; then
      continue
    fi
    email="${account_id}@${target_project}.iam.gserviceaccount.com"
    # `trap - ERR` for the bash 3.2 reason write_tfvars_from_state gives: the
    # miss is the ordinary fresh-install answer, not an abort.
    if (trap - ERR; gcloud iam service-accounts describe "$email" --project "${target_project}" >/dev/null 2>&1); then
      foreign+=("${label}	${key}	${account_id}	${email}	${target_project}")
    fi
  done
  # The scoped pool's members (scoped_pool.tf) are derived from the agent's id
  # and cannot be enumerated from the installer's inputs, so they are discovered
  # from GCP by the marker their description carries. Checked whether or not
  # the pool is armed: a leftover member with this install's marker is the same
  # lost-state case as a leftover agent account and 409s the moment the pool is
  # armed, so it is listed in the same refusal. A list that fails (no
  # permission, API off) counts as no members, as the describe's miss does.
  # shellcheck disable=SC2059 # the format is the named constant
  marker="$(printf "$SCOPED_SA_POOL_MEMBER_MARKER_FORMAT" "$agent_id")"
  members="$(trap - ERR; gcloud iam service-accounts list --project "${PROJECT_ID}" \
    --filter="email:${SCOPED_SA_POOL_ACCOUNT_ID_PREFIX}* AND description:\"${marker}\"" \
    --format="value(email)" 2>/dev/null)" || members=""
  while IFS= read -r email; do
    [ -n "$email" ] || continue
    account_id="${email%%@*}"
    if grep -Fxq "$account_id" <<<"$in_state"; then
      continue
    fi
    # Keyed on PLATFORM_AGENT_GSA_NAME: members derive their ids from the
    # agent's, so renaming the agent is what un-collides them.
    foreign+=("a scoped pool member	PLATFORM_AGENT_GSA_NAME	${account_id}	${email}	${PROJECT_ID}")
  done <<<"$members"
  [ "${#foreign[@]}" -eq 0 ] && return 0

  for line in ${foreign[@]+"${foreign[@]}"}; do
    IFS=$'\t' read -r label key account_id email target_project <<<"$line"
    print_error "Service account '${account_id}' (${label}) already exists in project '${target_project}' and is not managed by this install's Terraform state (gs://$(tf_state_bucket)/$(tf_state_prefix))."
    # A minter GSA names the install that owns it in its description (#3504);
    # say whose it is when it does. A describe that fails says nothing extra.
    if [ "$key" = "GITHUB_MINTER_GSA_NAME" ]; then
      local owner
      owner="$(trap - ERR; gcloud iam service-accounts describe "$email" --project "${target_project}" \
        --format='value(description)' 2>/dev/null)" || owner=""
      if [[ "$owner" == *"for install "* ]]; then
        print_info "Its description names its owner: ${owner}."
      fi
    fi
    print_info "Applying would stop on a 409 creating it. If another kube-agents install in this project owns it, give this install its own name: set ${key}=<a-different-name> in install.env, or on a first install, which has no install.env yet, run ${key}=<a-different-name> ./install.sh ... and the name is recorded in the install.env it creates. If it is left over from an install removed without uninstall.sh, delete it first: gcloud iam service-accounts delete ${email} --project ${target_project}"
  done
  return 1
}

# Whether the install this state records runs the agent sandboxed, for
# resolve_existing_install_gvisor when install.env is silent. Prints true when
# the state holds the gVisor node pool (Standard) or the agent release renders
# runtimeClassName gvisor (Autopilot's sandbox, which has no pool), false when
# it holds the release without either, and nothing when there is no state to
# read or no release in it: the caller decides what an unknown means.
tf_state_runs_gvisor() {
  local state
  state=$(tf_state_read "$@") || return 0
  printf '%s' "$state" | python3 -c '
import json, re, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(0)
release = None
for res in doc.get("resources", []):
    if res.get("mode") != "managed" or not res.get("instances"):
        continue
    if res.get("type") == "google_container_node_pool" and res.get("name") == "gvisor":
        print("true")
        sys.exit(0)
    if res.get("type") == "helm_release" and res.get("name") == "kube_agents":
        release = res
if release is None:
    sys.exit(0)
values = (release["instances"][0].get("attributes") or {}).get("values") or []
# The composition\x27s own document is the first; a later one is
# extra_helm_values, which is intentionally ignored here. Within values[0],
# accept runtimeClassName: gvisor under shellSandbox (current layout) or under
# availability (pre-fix Autopilot states upgrading to the new layout), strictly
# scoped by YAML indentation so keys cannot bleed across sibling blocks.
GVISOR_RUNTIME_CLASS = "gvisor"
SANDBOX_BLOCK_KEYS = ("shellSandbox", "availability")
RUNTIME_CLASS_RE = re.compile(
    r"^\s*[\"\x27]?runtimeClassName[\"\x27]?\s*:\s*([\"\x27]?)"
    + re.escape(GVISOR_RUNTIME_CLASS)
    + r"\1(?:\s*(?:#.*)?)?$"
)

def block_has_gvisor(text, block_key):
    lines = text.splitlines()
    block_re = re.compile(r"^(\s*)[\"\x27]?" + re.escape(block_key) + r"[\"\x27]?\s*:")
    for idx, line in enumerate(lines):
        m = block_re.match(line)
        if not m:
            continue
        indent = len(m.group(1))
        for child in lines[idx + 1:]:
            stripped = child.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if len(child) - len(child.lstrip()) <= indent:
                break
            if RUNTIME_CLASS_RE.match(child):
                return True
    return False

first = values[0] if values and isinstance(values[0], str) else ""
print("true" if any(block_has_gvisor(first, key) for key in SANDBOX_BLOCK_KEYS) else "false")
'
}

# The image tag this install's Terraform state RECORDS, which is not the tag
# the cluster is serving: the redeploy workflows move the running tag with
# `helm upgrade` and never run Terraform. A drift plan needs this one, or every
# out-of-band redeploy reads as a pending change to helm_release.kube_agents.
#
# Read from the state object in GCS rather than through `terraform output`,
# for the reason tf_state_has_cluster gives and one more: this runs BEFORE
# terraform.tfvars is generated -- the tag is an input to that file -- and
# lifecycle.sh's backend setup needs tfvars to resolve the bucket. The
# coordinates here come from the environment instead, so there is no such loop.
#
# Empty on every failure, including the ordinary one: state written before the
# composition had this output carries no value for it. Callers fall back.
tf_state_image_tag() {
  local state
  state=$(tf_state_read) || return 0
  printf '%s' "$state" | python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(0)
value = (doc.get("outputs", {}).get("image_tag") or {}).get("value")
if isinstance(value, str) and value:
    sys.stdout.write(value)
'
}

# The Standard node-pool sizing_profile recorded in Terraform state (empty when
# unset or unavailable).
tf_state_sizing_profile() {
  local state
  state=$(tf_state_read) || return 0
  printf '%s' "$state" | python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(0)
value = (doc.get("outputs", {}).get("sizing_profile") or {}).get("value")
if isinstance(value, str) and value:
    sys.stdout.write(value)
'
}

# Scans GKE clusters visible to this shell across PROJECT_ID, SCOPE_PROJECTS,
# SCOPE_FOLDERS and SCOPE_ORGANIZATIONS (honoring SCOPE_EXCLUDE_PROJECTS and
# SCOPE_EXCLUDE_CLUSTERS), and optionally folds in the live PlatformAgent's
# status.usage cluster counters when $2 is "true". Best-effort: fails open if
# gcloud or Cloud Asset API cannot be read so installs/upgrades never abort on
# advisory telemetry.
# Sets SIZING_SCAN_* and LIVE_CR_* globals.
SIZING_SCAN_CLUSTER_COUNT=""
SIZING_SCAN_GCLOUD_COUNT=""
SIZING_SCAN_LIVE_CR_COUNT=""
SIZING_SCAN_TIER=""
SIZING_SCAN_SOURCE=""
SIZING_SCAN_INCOMPLETE="false"
LIVE_CR_SIZING_PROFILE=""
LIVE_CR_EFFECTIVE_TIER=""
LIVE_CR_STORAGE_SIZE=""
LIVE_CR_EXPECTED_CLUSTER_PROFILES=""
# shellcheck disable=SC2034  # read by upgrade.sh (--upgrade-mode=operator notice)
LIVE_CR_PRESENT="false"

scan_visible_clusters_in_scope() {
  local project_id="${1:-${PROJECT_ID:-}}" include_host_cr="${2:-false}"
  SIZING_SCAN_CLUSTER_COUNT=""
  SIZING_SCAN_GCLOUD_COUNT=""
  SIZING_SCAN_LIVE_CR_COUNT=""
  SIZING_SCAN_TIER=""
  SIZING_SCAN_SOURCE=""
  SIZING_SCAN_INCOMPLETE="false"
  SIZING_SCAN_INCOMPLETE_DETAIL=""
  LIVE_CR_SIZING_PROFILE=""
  LIVE_CR_EFFECTIVE_TIER=""
  LIVE_CR_STORAGE_SIZE=""
  LIVE_CR_EXPECTED_CLUSTER_PROFILES=""
  # shellcheck disable=SC2034  # read by upgrade.sh (--upgrade-mode=operator notice)
  LIVE_CR_PRESENT="false"

  local probe_ok="0" probe_failed="0" scan_incomplete="false" projects_incomplete="false" scope_incomplete="false"
  local gcloud_proj_file gcloud_asset_file cr_json_file parsed
  gcloud_proj_file="$(trap - ERR; mktemp "${TMPDIR:-/tmp}/${SIZING_SCAN_PROJ_TMP_TEMPLATE}")" || return 0
  gcloud_asset_file="$(trap - ERR; mktemp "${TMPDIR:-/tmp}/${SIZING_SCAN_ASSET_TMP_TEMPLATE}")" || { rm -f "$gcloud_proj_file"; return 0; }
  cr_json_file="$(trap - ERR; mktemp "${TMPDIR:-/tmp}/${SIZING_SCAN_CR_TMP_TEMPLATE}")" || { rm -f "$gcloud_proj_file" "$gcloud_asset_file"; return 0; }

  if command -v gcloud >/dev/null 2>&1; then
    local -a projects=()
    local item seen_projects=""
    for item in "$project_id" $(csv_list_items "${SCOPE_PROJECTS:-}"); do
      [ -n "$item" ] || continue
      case " ${seen_projects} " in
        *" ${item} "*) continue ;;
      esac
      seen_projects="${seen_projects:+${seen_projects} }${item}"
      projects+=("$item")
    done

    local probed=0 proj out loc c_name
    for proj in "${projects[@]}"; do
      if [ "$probed" -ge "$SIZING_SCAN_MAX_PROJECT_PROBES" ]; then
        scan_incomplete="true"
        projects_incomplete="true"
        break
      fi
      probed=$((probed + 1))
      if out="$(trap - ERR; gcloud container clusters list --project="$proj" --format="value(name,location)" 2>/dev/null)"; then
        probe_ok=1
        while IFS=$'\t' read -r c_name loc _; do
          [ -n "$c_name" ] && [ -n "$loc" ] || continue
          printf '%s\t%s\t%s\n' "$proj" "$loc" "$c_name" >> "$gcloud_proj_file"
        done <<< "$out"
      else
        probe_failed=1
        projects_incomplete="true"
      fi
    done

    local folder org
    for folder in $(csv_list_items "${SCOPE_FOLDERS:-}"); do
      [ -n "$folder" ] || continue
      if out="$(trap - ERR; gcloud asset search-all-resources --scope="folders/${folder}" --asset-types="$CAI_GKE_CLUSTER_ASSET_TYPE" --format="value(name)" 2>/dev/null)"; then
        probe_ok=1
        [ -z "$out" ] || printf '%s\n' "$out" >> "$gcloud_asset_file"
      else
        probe_failed=1
        scan_incomplete="true"
        scope_incomplete="true"
      fi
    done
    for org in $(csv_list_items "${SCOPE_ORGANIZATIONS:-}"); do
      [ -n "$org" ] || continue
      if out="$(trap - ERR; gcloud asset search-all-resources --scope="organizations/${org}" --asset-types="$CAI_GKE_CLUSTER_ASSET_TYPE" --format="value(name)" 2>/dev/null)"; then
        probe_ok=1
        [ -z "$out" ] || printf '%s\n' "$out" >> "$gcloud_asset_file"
      else
        probe_failed=1
        scan_incomplete="true"
        scope_incomplete="true"
      fi
    done
  fi

  if [ -n "${SCOPE_SHARED_VPC_HOSTS:-}" ] || [ -n "${SCOPE_METRICS_SCOPES:-}" ]; then
    scan_incomplete="true"
    scope_incomplete="true"
  fi

  local has_cr_json="false"
  if [ "$include_host_cr" = "true" ] && command -v kubectl >/dev/null 2>&1; then
    local cr_ctx_ok="true" cr_ctx_args=() cr_ctx=""
    if [ -n "${PROJECT_ID:-}" ] && [ -n "${REGION:-}" ] && [ -n "${CLUSTER_NAME:-}" ]; then
      cr_ctx="$(gke_context_name)"
      if kubectl config get-contexts "$cr_ctx" >/dev/null 2>&1; then
        cr_ctx_args=(--context "$cr_ctx")
      else
        cr_ctx_ok="false"
      fi
    fi
    if [ "$cr_ctx_ok" = "true" ] && \
       kubectl ${cr_ctx_args[@]+"${cr_ctx_args[@]}"} get crd "$PLATFORM_AGENT_CRD_NAME" --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" >/dev/null 2>&1 && \
       kubectl ${cr_ctx_args[@]+"${cr_ctx_args[@]}"} get platformagents -n "${NAMESPACE:-$DEFAULT_NAMESPACE}" -o json --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" > "$cr_json_file" 2>/dev/null; then
      has_cr_json="true"
    fi
  fi

  parsed="$(python3 -c '
import fnmatch, json, pathlib, re, sys

proj_file, asset_file, cr_file = sys.argv[1:4]
has_cr_json = sys.argv[4] == "true"
probe_ok = sys.argv[5] == "1"
host_project_id, host_project_number = sys.argv[6], sys.argv[7]
excl_projects_raw, excl_clusters_raw = sys.argv[8], sys.argv[9]
gcloud_cluster_col_count = int(sys.argv[10])
loc_re = re.compile(sys.argv[11])
asset_re = re.compile(sys.argv[12])

def csv_tokens(raw):
    return [t for t in re.split(r"[\s,]+", raw.strip()) if t]

excl_projects = csv_tokens(excl_projects_raw)
excl_clusters = set(csv_tokens(excl_clusters_raw))

def canonical_project(tok):
    if host_project_number and host_project_id and tok == host_project_number:
        return host_project_id
    return tok

def is_excluded(proj, loc, name):
    if any(fnmatch.fnmatchcase(proj, pat) for pat in excl_projects):
        return True
    return f"{proj}/{loc}/{name}" in excl_clusters

clusters = set()
for line in pathlib.Path(proj_file).read_text(encoding="utf-8").splitlines():
    parts = line.split("\t")
    if len(parts) != gcloud_cluster_col_count:
        continue
    proj, loc, name = (p.strip() for p in parts)
    if not (proj and name and loc_re.match(loc)):
        continue
    proj = canonical_project(proj)
    if not is_excluded(proj, loc, name):
        clusters.add((proj, loc, name))

for line in pathlib.Path(asset_file).read_text(encoding="utf-8").splitlines():
    m = asset_re.match(line.strip())
    if not m:
        continue
    proj, loc, name = m.group(1), m.group(2), m.group(3)
    proj = canonical_project(proj)
    if not is_excluded(proj, loc, name):
        clusters.add((proj, loc, name))

live_cr_count = ""
cr_sizing = ""
cr_tier = ""
cr_storage = ""
cr_expected = ""
cr_present = "false"
if has_cr_json:
    try:
        data = json.loads(pathlib.Path(cr_file).read_text(encoding="utf-8"))
        items = data.get("items") or []
        if items:
            cr_present = "true"
            item = items[0]
            spec = item.get("spec") or {}
            status = item.get("status") or {}
            dep = spec.get("deployment") or {}
            storage = spec.get("storage") or {}
            usage = status.get("usage") or {}
            if isinstance(dep.get("sizingProfile"), str):
                cr_sizing = dep["sizingProfile"]
            if isinstance(status.get("effectiveSizingTier"), str):
                cr_tier = status["effectiveSizingTier"]
            if isinstance(storage.get("size"), str):
                cr_storage = storage["size"]
            if isinstance(storage.get("expectedClusterProfiles"), int):
                cr_expected = str(storage["expectedClusterProfiles"])
            counts = []
            for key in ("clustersRegistered", "clustersMonitored"):
                val = usage.get(key)
                if isinstance(val, int) and val >= 0:
                    counts.append(val)
            if counts:
                live_cr_count = str(max(counts))
    except Exception:
        pass

gcloud_count = str(len(clusters)) if probe_ok else ""
best = ""
if gcloud_count and live_cr_count:
    best = str(max(int(gcloud_count), int(live_cr_count)))
elif gcloud_count:
    best = gcloud_count
elif live_cr_count:
    best = live_cr_count

print(f"{best}|{gcloud_count}|{live_cr_count}|{cr_sizing}|{cr_tier}|{cr_storage}|{cr_expected}|{cr_present}")
' "$gcloud_proj_file" "$gcloud_asset_file" "$cr_json_file" "$has_cr_json" "$probe_ok" "$project_id" "${PROJECT_NUMBER:-}" "${SCOPE_EXCLUDE_PROJECTS:-}" "${SCOPE_EXCLUDE_CLUSTERS:-}" "$SIZING_SCAN_GCLOUD_CLUSTER_COLUMNS" "$SIZING_SCAN_LOC_REGEX" "$SIZING_SCAN_ASSET_NAME_REGEX" 2>/dev/null)" || parsed=""

  rm -f "$gcloud_proj_file" "$gcloud_asset_file" "$cr_json_file"
  [ -n "$parsed" ] || return 0

  # shellcheck disable=SC2034  # LIVE_CR_PRESENT is read by upgrade.sh (--upgrade-mode=operator notice)
  IFS='|' read -r SIZING_SCAN_CLUSTER_COUNT SIZING_SCAN_GCLOUD_COUNT SIZING_SCAN_LIVE_CR_COUNT \
    LIVE_CR_SIZING_PROFILE LIVE_CR_EFFECTIVE_TIER LIVE_CR_STORAGE_SIZE LIVE_CR_EXPECTED_CLUSTER_PROFILES LIVE_CR_PRESENT <<< "$parsed"

  if [ -n "$SIZING_SCAN_CLUSTER_COUNT" ]; then
    SIZING_SCAN_TIER="$(sizing_tier_for_cluster_count "$SIZING_SCAN_CLUSTER_COUNT")"
    if [ -n "$SIZING_SCAN_GCLOUD_COUNT" ] && [ -n "$SIZING_SCAN_LIVE_CR_COUNT" ]; then
      SIZING_SCAN_SOURCE="${SIZING_SCAN_GCLOUD_COUNT} visible via gcloud, ${SIZING_SCAN_LIVE_CR_COUNT} in live PlatformAgent status.usage"
    elif [ -n "$SIZING_SCAN_GCLOUD_COUNT" ]; then
      SIZING_SCAN_SOURCE="discovered across configured GCP scope"
    else
      SIZING_SCAN_SOURCE="live PlatformAgent status.usage"
    fi
  fi
  if [ "$scan_incomplete" = "true" ] || [ "$probe_failed" -gt 0 ]; then
    SIZING_SCAN_INCOMPLETE="true"
    if [ "$projects_incomplete" = "true" ] && [ "$scope_incomplete" = "true" ]; then
      SIZING_SCAN_INCOMPLETE_DETAIL="listed SCOPE_PROJECTS targets or folder, organization, Shared VPC, or Metrics Scope targets"
    elif [ "$projects_incomplete" = "true" ]; then
      SIZING_SCAN_INCOMPLETE_DETAIL="listed SCOPE_PROJECTS targets (probe failure or >${SIZING_SCAN_MAX_PROJECT_PROBES} project cap)"
    else
      SIZING_SCAN_INCOMPLETE_DETAIL="some folder, organization, Shared VPC, or Metrics Scope targets"
    fi
  fi
}

# Prints cluster-count scan findings and actionable runtime / Standard node-pool /
# storage recommendations across install.sh and upgrade.sh.
# Args: <context: install|upgrade> <project_id> <cluster_mode> [create_cluster] [skip_scan]
report_cluster_sizing_guidance() {
  local context="${1:-$SIZING_SCAN_CONTEXT_INSTALL}" project_id="${2:-${PROJECT_ID:-}}" cluster_mode="${3:-}" create_cluster="${4:-false}" skip_scan="${5:-false}"
  local include_cr="false"
  if [ "$context" = "$SIZING_SCAN_CONTEXT_UPGRADE" ] || [ "$create_cluster" = "false" ]; then
    include_cr="true"
  fi

  if [ "$skip_scan" != "$SIZING_SCAN_SKIP_FLAG" ]; then
    scan_visible_clusters_in_scope "$project_id" "$include_cr"
  fi
  local configured_profile="${PLATFORM_AGENT_SIZING_PROFILE:-$DEFAULT_PLATFORM_AGENT_SIZING_PROFILE}"
  local effective_storage="${PLATFORM_AGENT_STORAGE_SIZE:-${LIVE_CR_STORAGE_SIZE:-$DEFAULT_PLATFORM_AGENT_STORAGE_SIZE}}"

  if [ -n "$SIZING_SCAN_CLUSTER_COUNT" ]; then
    local live_note=""
    if [ -n "$LIVE_CR_SIZING_PROFILE" ] && [ "$LIVE_CR_SIZING_PROFILE" != "$configured_profile" ]; then
      live_note="; live CR currently sets '${LIVE_CR_SIZING_PROFILE}'"
    fi
    print_info "Cluster sizing scan: ${SIZING_SCAN_CLUSTER_COUNT} cluster(s) in scope (${SIZING_SCAN_SOURCE}) -> recommended runtime tier '${SIZING_SCAN_TIER}' (spec.deployment.sizingProfile='${configured_profile}'${live_note})."
    if [ "$SIZING_SCAN_INCOMPLETE" = "true" ]; then
      local incomplete_detail="${SIZING_SCAN_INCOMPLETE_DETAIL:-some folder, organization, Shared VPC, or Metrics Scope targets}"
      if [ "$configured_profile" = "$SIZING_PROFILE_AUTO" ]; then
        print_info "Note: ${incomplete_detail} could not be enumerated yet; once registered, spec.deployment.sizingProfile='${SIZING_PROFILE_AUTO}' adjusts upward automatically where quota allows."
      else
        print_info "Note: ${incomplete_detail} could not be enumerated yet; visible count excludes unprobed targets (runtime profile is pinned at '${configured_profile}')."
      fi
    fi

    if { [ "$configured_profile" = "$SIZING_TIER_SMALL" ] && [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_MEDIUM_CLUSTER_THRESHOLD" ]; } || \
       { [ "$configured_profile" = "$SIZING_TIER_MEDIUM" ] && [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ]; }; then
      print_warning "Configured PLATFORM_AGENT_SIZING_PROFILE='${configured_profile}' pins runtime pods below the '${SIZING_SCAN_TIER}' tier recommended for ${SIZING_SCAN_CLUSTER_COUNT} cluster(s)."
      print_info "Omit PLATFORM_AGENT_SIZING_PROFILE (defaults to '${SIZING_PROFILE_AUTO}') or set PLATFORM_AGENT_SIZING_PROFILE='${SIZING_SCAN_TIER}' in install.env."
    fi

    local runtime_is_fleet="false"
    if [ "$configured_profile" = "$SIZING_TIER_FLEET" ] || \
       { [ "$configured_profile" = "$SIZING_PROFILE_AUTO" ] && [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ]; } || \
       [ "$LIVE_CR_EFFECTIVE_TIER" = "$SIZING_TIER_FLEET" ]; then
      runtime_is_fleet="true"
    fi

    if [ "$cluster_mode" = "$GKE_CLUSTER_MODE_STANDARD" ] && \
       { [ "$runtime_is_fleet" = "true" ] || [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ]; }; then
      local tf_node_profile="${TF_VAR_sizing_profile:-}"
      if [ -z "$tf_node_profile" ] && [ "$create_cluster" != "true" ]; then
        tf_node_profile="$(tf_state_sizing_profile 2>/dev/null || true)"
      fi
      if [ -z "${TF_VAR_standard_machine_type:-}" ] && [ "$tf_node_profile" != "$SIZING_TIER_FLEET" ]; then
        if [ "$runtime_is_fleet" = "true" ]; then
          local fleet_trigger="configured/live '${SIZING_TIER_FLEET}' runtime profile"
          if [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ] && [ "$configured_profile" = "$SIZING_PROFILE_AUTO" ]; then
            fleet_trigger="${SIZING_SCAN_CLUSTER_COUNT} cluster(s) trigger the '${SIZING_TIER_FLEET}' runtime tier"
          fi
          if [ "$create_cluster" = "true" ]; then
            print_info "GKE Standard host recommendation: ${fleet_trigger}; set TF_VAR_sizing_profile=${SIZING_TIER_FLEET} (or >= 8 vCPU nodes such as e2-standard-8) so the credential proxy's 4 vCPU request schedules."
          else
            print_warning "GKE Standard fleet host note: ${fleet_trigger} (credential-proxy requests 4 vCPU), which does not fit on default '${SIZING_TIER_SMALL}' e2-standard-4 nodes."
            print_info "Ensure a Standard node pool has >= 8 vCPU nodes (for example, set TF_VAR_sizing_profile=${SIZING_TIER_FLEET} in install.env alongside any explicit standard_*/gvisor_* inputs kept by guard_node_pool_shape; changing a pool's machine type replaces its nodes)."
          fi
        else
          print_info "GKE Standard host note: ${SIZING_SCAN_CLUSTER_COUNT} cluster(s) sit in the '${SIZING_TIER_FLEET}' range (>= ${SIZING_FLEET_CLUSTER_THRESHOLD}), but runtime is pinned to '${configured_profile}'; raising to '${SIZING_PROFILE_AUTO}' or '${SIZING_TIER_FLEET}' later will require >= 8 vCPU Standard nodes (TF_VAR_sizing_profile=${SIZING_TIER_FLEET})."
        fi
      fi
    fi

    local storage_mi
    storage_mi="$(storage_quantity_to_mi "$effective_storage")"
    if [ "$SIZING_SCAN_CLUSTER_COUNT" -ge "$SIZING_FLEET_CLUSTER_THRESHOLD" ] && [ "$storage_mi" -gt 0 ] && [ "$storage_mi" -lt "$SIZING_FLEET_STORAGE_RECOMMENDATION_MI" ]; then
      print_info "Storage sizing recommendation: at ${SIZING_SCAN_CLUSTER_COUNT} cluster(s), set PLATFORM_AGENT_STORAGE_SIZE=${SIZING_FLEET_STORAGE_SIZE_RECOMMENDATION} in install.env (current effective size: ${effective_storage})."
    fi

    local formula_mi crossover_profiles cr_expected="${LIVE_CR_EXPECTED_CLUSTER_PROFILES:-0}"
    [[ "$cr_expected" =~ ^[0-9]+$ ]] || cr_expected=0
    formula_mi=$((SIZING_AGENT_BASE_STORAGE_MI + SIZING_SCAN_CLUSTER_COUNT * SIZING_AGENT_PER_PROFILE_MI))
    if [ "$storage_mi" -gt 0 ] && [ "$formula_mi" -gt "$storage_mi" ] && [ "$cr_expected" -lt "$SIZING_SCAN_CLUSTER_COUNT" ]; then
      crossover_profiles=0
      if [ "$storage_mi" -gt "$SIZING_AGENT_BASE_STORAGE_MI" ]; then
        crossover_profiles=$(( (storage_mi - SIZING_AGENT_BASE_STORAGE_MI) / SIZING_AGENT_PER_PROFILE_MI ))
      fi
      print_info "Large-fleet storage recommendation: at ${SIZING_SCAN_CLUSTER_COUNT} cluster(s), the 8Gi + N x 400Mi provisioning formula passes ${effective_storage} (~${crossover_profiles} profiles); set spec.storage.expectedClusterProfiles=${SIZING_SCAN_CLUSTER_COUNT} on the PlatformAgent CR (or platformAgent.storage.expectedClusterProfiles=${SIZING_SCAN_CLUSTER_COUNT} via TF_VAR_extra_helm_values) to size the agent volume to 8Gi + N x 400Mi."
    fi
  fi
}

# The image tag an install is currently serving, read off the agent Deployment.
#
# The Deployment rather than the Helm release: `helm get values` reports what
# the last upgrade was ASKED for, and on these environments the last upgrade was
# a `--reset-then-reuse-values` re-tag whose recorded values are the install-day
# blob. The Deployment reports what is running.
#
# Selected by name, not by index. The operator builds this list and appends
# the dashboard and fluent-bit after the agent, so a positional read is one
# reordering away from pinning the composition's image_tag to a sidecar's
# version — on a scheduled apply, silently.
running_image_tag() {
  local image=""
  image="$(running_deployment_image "${1:-$DEFAULT_NAMESPACE}" "${PLATFORM_AGENT_DEPLOYMENT}" "${PLATFORM_AGENT_CONTAINER}")"
  [ -n "${image}" ] || return 0
  # Everything after the last colon, unless that colon belongs to a registry
  # port (no slash may follow it).
  case "${image##*:}" in
    */*) return 0 ;;
    *) printf '%s\n' "${image##*:}" ;;
  esac
}

# The image of container $3 on Deployment $2 in namespace $1; empty when it
# cannot be read.
running_deployment_image() {
  local namespace="$1" deployment="$2" container="$3" image="" jsonpath=""
  command -v kubectl >/dev/null 2>&1 || return 0
  # The format is the constant's: the container name is its one argument.
  # shellcheck disable=SC2059
  jsonpath="$(printf "${RUNNING_IMAGE_JSONPATH_FORMAT}" "${container}")"
  if ! image="$(trap - ERR; kubectl get deployment "${deployment}" -n "${namespace}" \
    -o jsonpath="${jsonpath}" 2>/dev/null)"; then
    return 0
  fi
  printf '%s\n' "${image}"
}

# The registry prefix an install is currently serving for the images upgrade
# mode $2 moves: the image without its last path segment, read off the operator
# Deployment in operator mode and off the agent Deployment otherwise. The chart
# takes the two repositories as separate values, so they can differ. Empty when
# it cannot be read.
running_image_registry() {
  local namespace="${1:-$DEFAULT_NAMESPACE}" image=""
  if [ "${2:-}" = "$IMAGE_CHECK_OPERATOR_MODE" ]; then
    image="$(running_deployment_image "$namespace" "${KUBE_AGENTS_OPERATOR_DEPLOYMENT}" "${KUBE_AGENTS_OPERATOR_CONTAINER}")"
  else
    image="$(running_deployment_image "$namespace" "${PLATFORM_AGENT_DEPLOYMENT}" "${PLATFORM_AGENT_CONTAINER}")"
  fi
  case "${image}" in
    */*) printf '%s\n' "${image%/*}" ;;
  esac
}

# The names of the images that follow the registry prefix and the release tag,
# one per line, from the inventory of the tree at $1. Every one: the installer
# takes no per-image override, so each renders as <prefix>/<name>:<tag>.
target_image_names() {
  local inventory="${1}/${IMAGE_CHECK_INVENTORY}"
  [ -f "$inventory" ] || return 0
  (trap - ERR; python3 - "$inventory" "$IMAGE_CHECK_ORIGIN" <<'PY' 2>/dev/null || true
import json, sys

with open(sys.argv[1], encoding="utf-8") as handle:
    images = json.load(handle).get("images", [])
for image in images:
    if image.get("origin") == sys.argv[2]:
        print(image["name"])
PY
  )
}

# Asks the registry for each image: prints "<name> <status>" per line, the
# status being the release library's (present, absent, error). Run in a shell
# of its own, because that library declares its own constants and options, and
# in parallel, because each question is one or two HTTP requests. The library's
# curl calls set no timeout, so that shell bounds each one. Prints nothing when
# the tree at $1 has no probe library.
# Arguments: $1 = tree, $2 = registry prefix, $3 = tag, $4... = image names
target_image_statuses() {
  local library="${1}/${IMAGE_CHECK_PROBE_LIBRARY}"
  [ -f "$library" ] || return 0
  (trap - ERR; bash -c '
    library="$1"; connect_timeout="$2"; request_timeout="$3"; prefix="$4"; tag="$5"; shift 5
    # shellcheck disable=SC1090
    source "$library" >/dev/null 2>&1 || exit 0
    declare -F registry_image_status >/dev/null || exit 0
    set +e
    curl() { command curl --connect-timeout "$connect_timeout" --max-time "$request_timeout" "$@"; }
    for name in "$@"; do
      (printf "%s %s\n" "$name" "$(registry_image_status "${prefix}/${name}:${tag}" 2>/dev/null)") &
    done
    wait
  ' _ "$library" "$IMAGE_CHECK_CONNECT_TIMEOUT" "$IMAGE_CHECK_REQUEST_TIMEOUT" "${@:2}" 2>/dev/null || true)
}

# Everything the install's namespace says about the images it pulls, as text:
# the workloads and pods, then each kube-agents kind the cluster serves. Fails
# when the workloads cannot be listed; a kind that is not served is skipped.
live_image_references() {
  local namespace="$1" kind
  command -v kubectl >/dev/null 2>&1 || return 1
  (trap - ERR; kubectl get "$IMAGE_CHECK_WORKLOAD_KINDS" -n "$namespace" -o json \
    --request-timeout="$IMAGE_CHECK_KUBECTL_TIMEOUT" 2>/dev/null) || return 1
  for kind in $IMAGE_CHECK_CUSTOM_KINDS; do
    (trap - ERR; kubectl get "$kind" -n "$namespace" -o json \
      --request-timeout="$IMAGE_CHECK_KUBECTL_TIMEOUT" 2>/dev/null) || true
  done
}

# Set by check_target_images_exist when it found something to say, for the
# line a plan ends on (print_target_image_check_summary).
TARGET_IMAGE_CHECK_SUMMARY=""

# Checks, before an upgrade writes anything, that the registry holds the images
# the run is about to render: each name of target_image_names at
# <prefix>/<name>:<tag>.
#
# Only a definite answer stops a run. An image the registry says it does not
# have, and that this install names today, refuses the upgrade (or, in warn
# mode, is reported): the new pods could not pull it. An image the registry
# does not have and the install does not name is a warning, since an install
# pulls only the images of the features it turns on, and a registry filled by
# hand may hold only those. When an image is missing and the install's
# workloads cannot be read, the run cannot tell the two apart and refuses. A
# registry that cannot be asked (another registry than GHCR or Artifact
# Registry, no login, no network, no probe library in the tree) is a warning:
# a check that cannot see must not stop a good upgrade.
# Every name is asked for in every upgrade mode, though operator and harness
# move only some images: which ones follow which tag is the operator's rule,
# and a copy of it here could pass an image the run does move.
# Arguments: $1 = target tree, $2 = registry prefix, $3 = tag,
#            $4 = the install's namespace, $5 = mode (refuse, the default, or warn),
#            $6 = "served" when $2 was read off the running install
check_target_images_exist() {
  local repo_dir="$1" prefix="${2%/}" tag="$3" namespace="$4" mode="${5:-$IMAGE_CHECK_MODE_REFUSE}"
  local other_registry_advice="set REGISTRY_PREFIX to the registry that holds them"
  if [ "${6:-}" = "$IMAGE_CHECK_REGISTRY_SERVED" ]; then
    other_registry_advice="to move the install to a registry that holds them, upgrade with --upgrade-mode=full and REGISTRY_PREFIX set to it"
  fi
  local names="" statuses="" references="" name status
  local absent="" absent_used="" absent_unused="" no_reply="" no_reply_used="" asked="false" references_read="true"
  TARGET_IMAGE_CHECK_SUMMARY=""

  names="$(target_image_names "$repo_dir")"
  if [ -z "$names" ] || [ -z "$prefix" ] || [ -z "$tag" ]; then
    return 0
  fi
  print_info "Asking ${prefix} for the images at ${tag}..."
  # Unquoted on purpose: one argument per name.
  # shellcheck disable=SC2086
  statuses="$(target_image_statuses "$repo_dir" "$prefix" "$tag" $names)"

  for name in $names; do
    status="$(awk -v n="$name" '$1 == n { print $2; exit }' <<<"$statuses")"
    case "$status" in
      "$IMAGE_CHECK_PRESENT") asked="true" ;;
      "$IMAGE_CHECK_ABSENT")
        asked="true"
        absent="${absent} ${name}"
        ;;
      *) no_reply="${no_reply} ${name}" ;;
    esac
  done

  if [ "$asked" = "false" ]; then
    print_warning "Could not ask ${prefix} whether it holds the images at ${tag}; the upgrade goes on without that check."
    print_info "The check reads GHCR, and Artifact Registry with your gcloud login. Make sure ${prefix} holds every image at ${tag} before an apply."
    return 0
  fi
  if [ -z "${absent}${no_reply}" ]; then
    print_success "${prefix} holds every image at ${tag}."
    return 0
  fi

  # Read only now: a registry that holds every image needs no second question.
  if ! references="$(live_image_references "$namespace")"; then
    references_read="false"
  fi

  # An image the registry would not answer for is named only when the install
  # uses it, or when that cannot be told.
  for name in $no_reply; do
    if [ "$references_read" = "false" ] || target_image_is_referenced "$name" "$references"; then
      no_reply_used="${no_reply_used} ${name}"
    fi
  done
  if [ -n "$no_reply_used" ] && [ "$references_read" = "false" ]; then
    print_warning "${prefix} did not answer for these images at ${tag}, and the workloads in namespace ${namespace} could not be read to tell which of them this install uses. The upgrade goes on; make sure the registry holds the ones it uses:"
    target_image_lines "$prefix" "$tag" "$no_reply_used"
  elif [ -n "$no_reply_used" ]; then
    print_warning "${prefix} did not answer for these images at ${tag}, which this install uses. The upgrade goes on; make sure the registry holds them:"
    target_image_lines "$prefix" "$tag" "$no_reply_used"
  fi
  if [ -z "$absent" ]; then
    [ -n "$no_reply_used" ] || print_success "${prefix} holds every image this install uses at ${tag}."
    return 0
  fi

  if [ "$references_read" = "false" ]; then
    TARGET_IMAGE_CHECK_SUMMARY="${prefix} does not hold these images at ${tag}, and the workloads in namespace ${namespace} could not be read to tell which of them this install uses:${absent}"
  else
    for name in $absent; do
      if target_image_is_referenced "$name" "$references"; then
        absent_used="${absent_used} ${name}"
      else
        absent_unused="${absent_unused} ${name}"
      fi
    done
    if [ -n "$absent_unused" ]; then
      print_warning "${prefix} does not hold these images at ${tag}, which this install does not use today:"
      target_image_lines "$prefix" "$tag" "$absent_unused"
      print_info "A feature that uses one of them cannot start until the registry holds it."
    fi
    if [ -z "$absent_used" ]; then
      [ -n "$no_reply_used" ] || print_success "${prefix} holds every image this install uses at ${tag}."
      return 0
    fi
    absent="$absent_used"
    TARGET_IMAGE_CHECK_SUMMARY="${prefix} does not hold these images at ${tag}, which this install uses:${absent}"
  fi

  if [ "$mode" = "$IMAGE_CHECK_MODE_WARN" ]; then
    print_warning "${TARGET_IMAGE_CHECK_SUMMARY%:*}:"
    target_image_lines "$prefix" "$tag" "$absent"
    print_info "An upgrade to ${tag} from ${prefix} will stop before it changes anything. Build or copy the images there first, or set REGISTRY_PREFIX to the registry that holds them."
    return 0
  fi
  print_error "Refusing to upgrade: ${TARGET_IMAGE_CHECK_SUMMARY%:*}:"
  target_image_lines "$prefix" "$tag" "$absent"
  print_info "Nothing was changed. Build or copy the images to ${prefix} at ${tag} (make mirror-images copies a release), or ${other_registry_advice}. To upgrade without this check, pass ${IMAGE_CHECK_SKIP_FLAG}."
  return 1
}

# Whether the install's references ($2, live_image_references) name the image
# $1: a quoted value that is an image reference and nothing else, with the
# name as its last path segment, so a2a-worker is not read into
# a2a-worker-next, nor proxy into kube-proxy, and a URL, a file path or a
# message that carries the name is not a reference.
target_image_is_referenced() {
  grep -Eq "${IMAGE_CHECK_REFERENCE_START}${1}${IMAGE_CHECK_REFERENCE_END}" <<<"$2"
}

# One full image reference per line, for a reader to copy.
# Arguments: $1 = registry prefix, $2 = tag, $3 = image names, space-separated
target_image_lines() {
  local name
  for name in $3; do
    echo "${IMAGE_CHECK_LIST_INDENT}${1}/${name}:${2}"
  done
}

# A plan's last word on the image check, so the log of a plan that reads as
# one clean change ends on the images its apply would stop for.
print_target_image_check_summary() {
  [ -n "$TARGET_IMAGE_CHECK_SUMMARY" ] || return 0
  echo ""
  print_warning "$TARGET_IMAGE_CHECK_SUMMARY"
  print_info "An apply of this plan will stop before it changes anything, until the registry holds them or the workloads can be read."
}

# Returns the status of a Helm release (e.g., 'deployed', 'pending-upgrade', etc.),
# or empty string if the release does not exist or helm is not installed.
helm_release_status() {
  local release_name="${1:-$KUBE_AGENTS_HELM_RELEASE}"
  local namespace="${2:-$DEFAULT_NAMESPACE}"

  command -v helm >/dev/null 2>&1 || return 0

  local status_json
  # `trap - ERR` inside the substitution: the front doors run `set -E`, so
  # this subshell inherits their ERR trap, and in here `helm status` is a
  # bare failing command the outer `if !` cannot shield. On bash 3.2 (macOS's
  # default) the trap fires in the subshell: abort banner, FAILED report,
  # then the caller carries on. A missing release is the ordinary
  # first-install answer, not an abort. The front doors' own handlers exit
  # a subshell silently, so a probe there needs no guard; this library
  # cannot know its caller's trap, so its tolerated probes guard themselves.
  # scripts/installer/README.md states the rule.
  if ! status_json="$(trap - ERR; helm status "${release_name}" -n "${namespace}" -o json 2>/dev/null)"; then
    return 0
  fi

  if command -v jq >/dev/null 2>&1; then
    printf '%s' "${status_json}" | jq -r '.info.status // empty'
  else
    printf '%s' "${status_json}" | sed -n 's/.*"status": *"\([^"]*\)".*/\1/p' | head -n 1
  fi
}

# Parses an RFC3339 / ISO-8601 UTC timestamp (e.g. 2026-09-04T12:00:00Z) into
# Unix epoch seconds portably across GNU date (Linux) and BSD date (macOS).
parse_rfc3339_epoch() {
  local ts="${1:-}"
  [ -n "${ts}" ] || return 1

  # 1. GNU date (-d) on Linux
  date -d "${ts}" +%s 2>/dev/null && return 0

  # 2. BSD date (-j -f) on macOS
  date -u -j -f "%Y-%m-%dT%H:%M:%SZ" "${ts}" +%s 2>/dev/null && return 0
  date -u -j -f "%Y-%m-%dT%H:%M:%S" "${ts%Z}" +%s 2>/dev/null && return 0

  return 1
}

# Checks whether a Helm release is stuck in a pending-* state (pending-install,
# pending-upgrade, pending-rollback), waits out live in-flight operations, and
# recovers from wedged releases by rolling back to the last successfully
# deployed revision. Never automatically uninstalls an existing release unless
# explicitly permitted via ALLOW_UNINSTALL_PENDING_RELEASE=true, protecting
# credentials and secrets (such as platform-agent-secrets).
ensure_clean_helm_release() {
  local release_name="${1:-$KUBE_AGENTS_HELM_RELEASE}"
  local namespace="${2:-$DEFAULT_NAMESPACE}"

  command -v helm >/dev/null 2>&1 || return 0

  local release_status
  release_status="$(helm_release_status "${release_name}" "${namespace}")"
  [ -n "${release_status}" ] || return 0

  # Only pending-* states represent locks or in-flight operations
  case "${release_status}" in
    pending-install|pending-upgrade|pending-rollback)
      ;;
    *)
      return 0
      ;;
  esac

  # Determine if this operation was started recently and could be an active,
  # in-flight deployment rather than a wedged zombie lock.
  # Helm's standard release timeout across deploy workflows is 10m (600s).
  local operation_timeout="${HELM_OPERATION_TIMEOUT:-$HELM_OPERATION_TIMEOUT_DEFAULT}"
  local pending_age=""
  local created_epoch=""
  if command -v kubectl >/dev/null 2>&1; then
    local creation_ts
    creation_ts="$(kubectl get secret -n "${namespace}" -l "owner=helm,name=${release_name},status=${release_status}" --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1].metadata.creationTimestamp}' 2>/dev/null || true)"
    if [ -n "${creation_ts}" ]; then
      created_epoch="$(parse_rfc3339_epoch "${creation_ts}" 2>/dev/null || echo "")"
      if [ -n "${created_epoch}" ] && [ "${created_epoch}" -gt 0 ]; then
        local now_epoch
        now_epoch="$(date +%s)"
        pending_age=$(( now_epoch - created_epoch ))
      else
        if type print_error >/dev/null 2>&1; then
          print_error "Failed to parse creation timestamp '${creation_ts}' for Helm release '${release_name}' in namespace '${namespace}'"
        else
          echo "❌ ERROR: Failed to parse creation timestamp '${creation_ts}' for Helm release '${release_name}' in namespace '${namespace}'" >&2
        fi
        return 1
      fi
    fi
  fi

  # Calculate wait budget if an in-flight operation might still be running
  local wait_budget=0
  if [ -n "${HELM_LOCK_WAIT_TIMEOUT:-}" ]; then
    wait_budget="${HELM_LOCK_WAIT_TIMEOUT}"
  elif [ -n "${pending_age}" ] && [ "${pending_age}" -ge 0 ] && [ "${pending_age}" -lt "${operation_timeout}" ]; then
    wait_budget=$(( operation_timeout - pending_age ))
    if [ -n "${HELM_PENDING_WAIT_MAX:-}" ] && [ "${wait_budget}" -gt "${HELM_PENDING_WAIT_MAX}" ]; then
      wait_budget="${HELM_PENDING_WAIT_MAX}"
    fi
  fi

  if [ "${wait_budget}" -gt 0 ]; then
    local age_msg=""
    if [ -n "${pending_age}" ]; then
      age_msg=" (started ${pending_age}s ago)"
    fi
    if type print_warning >/dev/null 2>&1; then
      print_warning "Helm release '${release_name}' in namespace '${namespace}' is in '${release_status}'${age_msg}. Waiting up to ${wait_budget}s for in-flight operation to complete..."
    else
      echo "⚠️ WARNING: Helm release '${release_name}' in namespace '${namespace}' is in '${release_status}'${age_msg}. Waiting up to ${wait_budget}s for in-flight operation to complete..." >&2
    fi

    local deadline=$(( SECONDS + wait_budget ))
    local poll_interval="${HELM_LOCK_POLL_INTERVAL:-$HELM_LOCK_POLL_INTERVAL_DEFAULT}"
    while [ "${SECONDS}" -lt "${deadline}" ]; do
      sleep "${poll_interval}"
      release_status="$(helm_release_status "${release_name}" "${namespace}")"
      if [ "${release_status}" = "deployed" ]; then
        if type print_success >/dev/null 2>&1; then
          print_success "In-flight Helm operation completed successfully (status: deployed)."
        else
          echo "✅ In-flight Helm operation completed successfully (status: deployed)." >&2
        fi
        return 0
      elif [ "${release_status}" = "failed" ] || [ -z "${release_status}" ]; then
        if type print_info >/dev/null 2>&1; then
          print_info "In-flight Helm operation finished (status: ${release_status:-cleared}). Lock released."
        else
          echo "ℹ️ In-flight Helm operation finished (status: ${release_status:-cleared}). Lock released." >&2
        fi
        return 0
      fi
    done

    # If the wait timed out and the operation is still in a pending state:
    # verify whether the full operation_timeout has actually elapsed.
    # Never attempt recovery (rollback or uninstall) on an operation that is
    # still within its legitimate operation_timeout budget!
    now_epoch="$(date +%s)"
    if [ -n "${created_epoch:-}" ] && [ $(( now_epoch - created_epoch )) -lt "${operation_timeout}" ]; then
      if type print_error >/dev/null 2>&1; then
        print_error "Timed out waiting for in-flight Helm operation (${wait_budget}s), but release '${release_name}' is still within its ${operation_timeout}s timeout window. Refusing to recover active operation."
      else
        echo "❌ ERROR: Timed out waiting for in-flight Helm operation (${wait_budget}s), but release '${release_name}' is still within its ${operation_timeout}s timeout window. Refusing to recover active operation." >&2
      fi
      return 1
    fi

    if type print_warning >/dev/null 2>&1; then
      print_warning "Timed out waiting for in-flight Helm operation. Release '${release_name}' exceeded ${operation_timeout}s operation timeout and remains in '${release_status}'."
    else
      echo "⚠️ WARNING: Timed out waiting for in-flight Helm operation. Release '${release_name}' exceeded ${operation_timeout}s operation timeout and remains in '${release_status}'." >&2
    fi
  fi

  case "${release_status}" in
    pending-install)
      if [ "${ALLOW_UNINSTALL_PENDING_RELEASE:-false}" = "true" ]; then
        if type print_warning >/dev/null 2>&1; then
          print_warning "Helm release '${release_name}' in namespace '${namespace}' is stuck in 'pending-install'. ALLOW_UNINSTALL_PENDING_RELEASE=true: clearing failed initial release..."
        else
          echo "⚠️ WARNING: Helm release '${release_name}' in namespace '${namespace}' is stuck in 'pending-install'. ALLOW_UNINSTALL_PENDING_RELEASE=true: clearing failed initial release..." >&2
        fi

        if helm uninstall "${release_name}" -n "${namespace}" --wait; then
          HELM_RELEASE_REPAIRED="true"
          if type print_success >/dev/null 2>&1; then
            print_success "Successfully cleaned up stuck pending-install release '${release_name}'."
          else
            echo "✅ Successfully cleaned up stuck pending-install release '${release_name}'." >&2
          fi
          return 0
        else
          if type print_error >/dev/null 2>&1; then
            print_error "Failed to uninstall stuck pending-install release '${release_name}'."
          else
            echo "❌ ERROR: Failed to uninstall stuck pending-install release '${release_name}'." >&2
          fi
          return 1
        fi
      else
        if type print_error >/dev/null 2>&1; then
          print_error "Helm release '${release_name}' in namespace '${namespace}' is stuck in 'pending-install'. Automatic uninstall is blocked to prevent data and secret loss. Set ALLOW_UNINSTALL_PENDING_RELEASE=true to permit uninstall."
        else
          echo "❌ ERROR: Helm release '${release_name}' in namespace '${namespace}' is stuck in 'pending-install'. Automatic uninstall is blocked to prevent data and secret loss. Set ALLOW_UNINSTALL_PENDING_RELEASE=true to permit uninstall." >&2
        fi
        return 1
      fi
      ;;
    pending-upgrade|pending-rollback)
      if type print_warning >/dev/null 2>&1; then
        print_warning "Helm release '${release_name}' in namespace '${namespace}' is stuck in '${release_status}'. Attempting automatic rollback..."
      else
        echo "⚠️ WARNING: Helm release '${release_name}' in namespace '${namespace}' is stuck in '${release_status}'. Attempting automatic rollback..." >&2
      fi

      local history_json
      if ! history_json="$(trap - ERR; helm history "${release_name}" -n "${namespace}" -o json 2>/dev/null)"; then
        if type print_error >/dev/null 2>&1; then
          print_error "Failed to retrieve Helm history for release '${release_name}' in namespace '${namespace}'."
        else
          echo "❌ ERROR: Failed to retrieve Helm history for release '${release_name}' in namespace '${namespace}'." >&2
        fi
        return 1
      fi

      local last_good_rev=""
      if command -v jq >/dev/null 2>&1; then
        last_good_rev="$(trap - ERR; printf '%s' "${history_json}" | jq -r '[.[] | select(.status == "deployed" or .status == "superseded") | .revision] | max // empty' 2>/dev/null)" || last_good_rev=""
      fi

      if [ -n "${last_good_rev}" ]; then
        echo "==> Rolling back '${release_name}' to revision ${last_good_rev}..." >&2
        if helm rollback "${release_name}" "${last_good_rev}" -n "${namespace}" --wait --timeout "${HELM_ROLLBACK_TIMEOUT:-$HELM_ROLLBACK_TIMEOUT_DEFAULT}"; then
          HELM_RELEASE_REPAIRED="true"
          if type print_success >/dev/null 2>&1; then
            print_success "Successfully rolled back Helm release '${release_name}' to revision ${last_good_rev}."
          else
            echo "✅ Successfully rolled back Helm release '${release_name}' to revision ${last_good_rev}." >&2
          fi
          return 0
        else
          if type print_error >/dev/null 2>&1; then
            print_error "Failed to roll back Helm release '${release_name}' to revision ${last_good_rev}."
          else
            echo "❌ ERROR: Failed to roll back Helm release '${release_name}' to revision ${last_good_rev}." >&2
          fi
          return 1
        fi
      else
        if [ "${ALLOW_UNINSTALL_PENDING_RELEASE:-false}" = "true" ]; then
          if type print_warning >/dev/null 2>&1; then
            print_warning "Helm release '${release_name}' is in '${release_status}', but no previous deployed revision exists in history. ALLOW_UNINSTALL_PENDING_RELEASE=true: uninstalling to recover..."
          else
            echo "⚠️ WARNING: Helm release '${release_name}' is in '${release_status}', but no previous deployed revision exists in history. ALLOW_UNINSTALL_PENDING_RELEASE=true: uninstalling to recover..." >&2
          fi
          helm uninstall "${release_name}" -n "${namespace}" --wait
          # shellcheck disable=SC2034 # Read by upgrade.sh's restore_moved_checkout.
          HELM_RELEASE_REPAIRED="true"
          return 0
        else
          if type print_error >/dev/null 2>&1; then
            print_error "Helm release '${release_name}' is in '${release_status}', but no previous deployed revision exists in history. Automatic uninstall is blocked to prevent credential and secret destruction (${PLATFORM_AGENT_SECRET}). Set ALLOW_UNINSTALL_PENDING_RELEASE=true to permit uninstall."
          else
            echo "❌ ERROR: Helm release '${release_name}' is in '${release_status}', but no previous deployed revision exists in history. Automatic uninstall is blocked to prevent credential and secret destruction (${PLATFORM_AGENT_SECRET}). Set ALLOW_UNINSTALL_PENDING_RELEASE=true to permit uninstall." >&2
          fi
          return 1
        fi
      fi
      ;;
    *)
      return 0
      ;;
  esac
}

# The kubeconfig context name `gcloud container clusters get-credentials`
# writes for this install's cluster. Every kubectl read in this file that
# could touch another cluster checks the current context against it first.
gke_context_name() { printf 'gke_%s_%s_%s' "$PROJECT_ID" "$REGION" "$CLUSTER_NAME"; }

# Pin every later kubectl and helm call in this run, and in every process it
# starts, to this install's cluster. Call it right after each
# `gcloud container clusters get-credentials`. It copies that one context, as
# the current one, into a private file (mode 0600, in a mode-0700 mktemp
# directory) and exports KUBECONFIG to it. Without it, a run follows the
# kubeconfig's current context, which another shell or session may switch to
# another cluster mid-run: the run then reads that cluster, and its writes
# (Secret patches, restarts, `helm upgrade`, `helm uninstall`, `helm rollback`)
# land there. The copy carries whatever credential the context does (GKE's
# entry calls gke-gcloud-auth-plugin and holds none). The user's own
# kubeconfig is only read. Returns non-zero, leaving KUBECONFIG as it was,
# when the context is not there to copy. remove_run_kubeconfig deletes the
# copy; install.sh, upgrade.sh and uninstall.sh call it on exit.
# Set only by isolate_kubeconfig in this process, never from the environment,
# so cleanup removes nothing this run did not make.
KUBE_AGENTS_RUN_KUBECONFIG_DIR=""
isolate_kubeconfig() {
  local ctx file created=""
  ctx="$(gke_context_name)"
  command -v kubectl >/dev/null 2>&1 || return 1
  kubectl config get-contexts "$ctx" >/dev/null 2>&1 || return 1
  if [ -z "$KUBE_AGENTS_RUN_KUBECONFIG_DIR" ] || [ ! -d "$KUBE_AGENTS_RUN_KUBECONFIG_DIR" ]; then
    KUBE_AGENTS_RUN_KUBECONFIG_DIR="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/${RUN_KUBECONFIG_DIR_PREFIX}.XXXXXX")" || return 1
    created=true
  fi
  file="${KUBE_AGENTS_RUN_KUBECONFIG_DIR}/${RUN_KUBECONFIG_FILE}"
  # An empty copy would point every later call at no cluster at all.
  if ! (umask 077; kubectl config view --raw --minify --flatten --context "$ctx" >"${file}.tmp" 2>/dev/null) \
    || [ ! -s "${file}.tmp" ]; then
    rm -f -- "${file}.tmp"
    if [ -n "$created" ]; then
      rmdir -- "$KUBE_AGENTS_RUN_KUBECONFIG_DIR" 2>/dev/null || true
      KUBE_AGENTS_RUN_KUBECONFIG_DIR=""
    fi
    return 1
  fi
  mv -f -- "${file}.tmp" "$file"
  export KUBECONFIG="$file"
}

remove_run_kubeconfig() {
  if [ -n "$KUBE_AGENTS_RUN_KUBECONFIG_DIR" ] && [ -d "$KUBE_AGENTS_RUN_KUBECONFIG_DIR" ]; then
    rm -rf -- "$KUBE_AGENTS_RUN_KUBECONFIG_DIR"
  fi
  return 0
}

# Whether this install's cluster is running the Hindsight memory store.
#
# Sets LIVE_HINDSIGHT_STATE to one of:
#   present  -- one of the two objects is there, so the store is deployed
#   absent   -- the API server answered NotFound for BOTH, so it is not
#   unknown  -- nobody could be asked, and LIVE_HINDSIGHT_REASON says why
#
# The third answer is the point. `kubectl get … || true` collapses a timeout, a
# 403, a missing auth plugin and a stale context into the same verdict as a
# genuine NotFound -- and the caller turns that verdict into
# `memory_provider = "multiuser_memory"`, which plans the destruction of the
# hindsight-api Deployment and the hindsight-postgresql StatefulSet holding the
# database. The cluster-existence probe in write_tfvars_from_state already
# refuses to guess for exactly this reason ("a wrong guess can plan a live
# cluster's replacement"); this probe decides the same kind of question and
# answers it the same way.
#
# Assigns rather than echoes, as gke_dns_endpoint_flag and
# recorded_plugin_image_tag_keys do: the reason has to reach the caller
# alongside the verdict, and a command substitution would run this in a
# subshell that discards it.
LIVE_HINDSIGHT_STATE=""
LIVE_HINDSIGHT_REASON=""
live_hindsight_state() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}"
  LIVE_HINDSIGHT_STATE="unknown"
  LIVE_HINDSIGHT_REASON=""

  if ! command -v kubectl >/dev/null 2>&1; then
    LIVE_HINDSIGHT_REASON="kubectl is not installed"
    return 0
  fi
  # The same context gate the credential recovery uses. A stale context would
  # answer about somebody else's cluster, and "Hindsight is not deployed over
  # there" is not an answer about this install.
  local expected_ctx current_ctx
  expected_ctx="$(gke_context_name)"
  current_ctx="$(kubectl config current-context 2>/dev/null || true)"
  if [ "$current_ctx" != "$expected_ctx" ]; then
    LIVE_HINDSIGHT_REASON="kubectl's current context is '${current_ctx:-none}', not this cluster's ('${expected_ctx}')"
    return 0
  fi

  # Either object proves the store is there; it takes a definite "no" on both to
  # prove it is not. `${spec%% *}` / `${spec#* }` rather than `set --`, which
  # would clobber this function's own positional parameters.
  local spec kind name out rc absent=0
  for spec in "statefulset ${HINDSIGHT_STATEFULSET}" "deployment ${HINDSIGHT_API_DEPLOYMENT}"; do
    kind="${spec%% *}"
    name="${spec#* }"
    rc=0
    # --ignore-not-found is what makes the answer readable without guessing at
    # prose: the API server having answered "no such object" becomes exit 0 with
    # no output, which nothing else produces. Scoring absence by grepping stderr
    # for "not found" instead is what this function was written to avoid and
    # still got wrong once: kubectl reports a missing exec-credential plugin as
    # `exec: executable gke-gcloud-auth-plugin not found`, which matched, and a
    # host that cannot authenticate to the cluster at all was read as a cluster
    # with no Hindsight on it -- silently, in the arm that takes the default.
    #
    # stdout and stderr are merged because only one of them can matter per
    # outcome, and the present/absent split is decided by looking for the
    # object's own name in `-o name` output rather than by the string being
    # non-empty, so a server-sent `Warning:` line cannot read as an object.
    #
    # `trap - ERR` inside the substitution for the bash 3.2 reason the probes
    # above give -- a non-zero exit here is the tested condition, not an abort.
    out="$({ trap - ERR; kubectl get "$kind" "$name" -n "$namespace" --context "$expected_ctx" \
      --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" --ignore-not-found -o name; } 2>&1)" || rc=$?
    if [ "$rc" -eq 0 ]; then
      if grep -qE "(^|/)${name}\$" <<<"$out"; then
        LIVE_HINDSIGHT_STATE="present"
        return 0
      fi
      absent=$((absent + 1))
      continue
    fi
    # The API server's own phrasing, and only that. It is the one NotFound this
    # function is entitled to believe -- it can only come from a server that
    # answered -- and it still arrives on older kubectl builds, and for a
    # namespace that does not exist, where --ignore-not-found does not apply.
    if grep -qF 'Error from server (NotFound)' <<<"$out"; then
      absent=$((absent + 1))
      continue
    fi
    LIVE_HINDSIGHT_REASON="kubectl could not read ${kind}/${name} in namespace '${namespace}': ${out:-unknown kubectl failure}"
    return 0
  done
  if [ "$absent" -eq 2 ]; then
    LIVE_HINDSIGHT_STATE="absent"
  fi
  return 0
}

# Clears the one Helm leftover a first apply's failure leaves that no retry
# can get past: the kube-agents release in `failed`, with no revision that
# ever served, and absent from Terraform state because the provider never
# recorded the create it lost (a webhook the fresh cluster could not reach
# yet, a pod that never came up). Helm then answers the retry's create with
# "cannot re-use a name that is still in use", and the identical command
# that #1296 says must work fails for a new reason.
#
# Narrower than ensure_clean_helm_release on purpose. That function protects a
# release that once served -- its Secret may be the only copy of the
# credentials -- and asks for ALLOW_UNINSTALL_PENDING_RELEASE. Nothing here
# served: a release with a deployed or superseded revision in its history is
# left alone, and so is one the state manages, which Terraform will upgrade or
# replace itself. On install.sh's path the credentials the release's Secret
# would hold are already in terraform.tfvars (the generator recovered them
# before this runs), so the re-create writes the same values back.
clear_failed_initial_helm_release() {
  local release_name="${1:-$KUBE_AGENTS_HELM_RELEASE}"
  local namespace="${2:-$DEFAULT_NAMESPACE}"
  command -v helm >/dev/null 2>&1 || return 0

  # Only when kubectl's current context is this install's cluster, the same
  # gate the generator's credential recovery uses: an uninstall is the one
  # destructive step here, and a stale context would point it at whatever
  # cluster the operator last looked at.
  local expected_ctx
  expected_ctx="$(gke_context_name)"
  if ! command -v kubectl >/dev/null 2>&1 ||
    [ "$(kubectl config current-context 2>/dev/null || true)" != "$expected_ctx" ]; then
    print_info "Skipping the failed-release check: kubectl's current context is not this cluster's (${expected_ctx})."
    return 0
  fi

  local release_status
  release_status="$(helm_release_status "${release_name}" "${namespace}")"
  case "${release_status}" in
    "$HELM_STATUS_FAILED") ;;
    "$HELM_STATUS_PENDING_INSTALL")
      # Helm refuses the name in this state too, but an install running
      # right now looks the same from here as one that was interrupted, so
      # the operator decides.
      print_warning "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}': a first install of it is either still running or was interrupted, and Helm refuses the name either way. Leaving it. If no other install is running, clear it and re-run: helm uninstall ${release_name} -n ${namespace}"
      return 0
      ;;
    *) return 0 ;;
  esac

  local state_rc=0
  tf_state_manages_resource "$TF_HELM_RELEASE_TYPE" "$TF_KUBE_AGENTS_RELEASE_NAME" || state_rc=$?
  if [ "$state_rc" -eq 0 ]; then
    print_info "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}' and in this install's Terraform state; the apply reconciles it."
    return 0
  fi
  if [ "$state_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
    print_warning "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}', and whether this install's Terraform state owns it could not be decided because the state could not be read (see above); leaving it. If the apply stops on 'cannot re-use a name that is still in use', re-run once the state is readable."
    return 0
  fi

  local history_json
  if ! history_json="$(trap - ERR; helm history "${release_name}" -n "${namespace}" -o json 2>/dev/null)"; then
    print_warning "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}' and its history could not be read; leaving it. If the apply stops on 'cannot re-use a name that is still in use', inspect it with: helm history ${release_name} -n ${namespace}"
    return 0
  fi
  if printf '%s' "${history_json}" | python3 -c '
import json, sys
served = set(sys.argv[1].split())
try:
    revisions = json.load(sys.stdin)
except Exception:
    sys.exit(0)
sys.exit(0 if any(r.get("status") in served for r in revisions) else 1)
' "$HELM_SERVED_REVISION_STATUSES"; then
    print_warning "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}' but a revision of it served before; leaving it. Roll it back or uninstall it yourself before re-running: helm history ${release_name} -n ${namespace}"
    return 0
  fi

  print_warning "Helm release '${release_name}' in namespace '${namespace}' is '${release_status}' and no revision of it ever deployed: an earlier apply died inside it. Uninstalling it so the apply can create it again (Helm refuses to reuse the name otherwise); its ${PLATFORM_AGENT_SECRET} is written back from terraform.tfvars."
  if helm uninstall "${release_name}" -n "${namespace}" --wait --timeout "$HELM_FAILED_RELEASE_UNINSTALL_TIMEOUT"; then
    print_success "Cleared the failed initial release '${release_name}'."
    return 0
  fi
  print_error "Could not uninstall the failed release '${release_name}' in namespace '${namespace}'. Inspect it with: helm status ${release_name} -n ${namespace}"
  return 1
}

# Whether $1, the stderr of a failed `gcloud container clusters describe`,
# says the cluster does not exist. The tfvars generator and install.sh's mode
# settle both ask this, so they cannot disagree about what absence is.
gke_describe_error_is_not_found() {
  grep -qiE "$GKE_CLUSTER_NOT_FOUND_PATTERN" <<<"${1:-}"
}

# Whether $1, the stderr of a failed `gcloud container clusters describe`,
# says the Kubernetes Engine API is disabled in the target project ($2, by id;
# $3 its number when known), and in no other. Read as the cluster being
# absent: nothing can exist there until the apply's google_project_service
# turns the API on. A refusal that names only another project, or none, is
# not this answer.
gke_describe_error_is_api_disabled_for() {
  local err="${1:-}" project_id="${2:-}" project_number="${3:-}"
  grep -qiE "$GKE_API_DISABLED_PATTERN" <<<"$err" || return 1
  local named
  named="$(grep -oE "$GKE_API_DISABLED_PROJECT_PATTERN" <<<"$err" \
    | sed -E 's/^API has not been used in project ([a-z0-9-]+) .*$/\1/; s#^consumer: projects/##' | sort -u)"
  [ -n "$named" ] || return 1
  local name
  while IFS= read -r name; do
    [ "$name" = "$project_id" ] && continue
    [ -n "$project_number" ] && [ "$name" = "$project_number" ] && continue
    return 1
  done <<<"$named"
  return 0
}

is_existing_cluster_network_policy_satisfied() {
  local project_id="$1" cluster_name="$2" region="$3"
  local create_cluster_flag="${4:-${TFVARS_CREATE_CLUSTER:-true}}"
  [ "$create_cluster_flag" = "false" ] || return 0

  local cluster_info
  cluster_info=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="csv[no-heading](status,networkConfig.datapathProvider,networkPolicy.enabled)" 2>/dev/null || echo "")
  local status="" dp_provider="" legacy_np=""
  if [ -n "$cluster_info" ]; then
    IFS=',' read -r status dp_provider legacy_np <<< "$cluster_info" || true
  fi
  if [ -z "$status" ]; then
    return 2
  fi
  [ "$dp_provider" != "ADVANCED_DATAPATH" ] || return 0
  [ "$legacy_np" = "True" ] || [ "$legacy_np" = "true" ] || return 1
  return 0
}


# How much of kubectl's stderr a refused Secret read quotes back.
readonly SECRET_READ_ERR_MAX_BYTES=400
# The credentials install.env may not carry (PERSIST_SECRETS_ON_DISK=false),
# which write_tfvars_from_state recovers from the live Secret.
readonly RECOVERED_SECRET_KEYS="API_SERVER_KEY GEMINI_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY OPENAI_COMPATIBLE_API_KEY SLACK_BOT_TOKEN SLACK_APP_TOKEN SESSION_KV_API_KEY SESSION_KV_SALT"

# recover_secret_keys_from_live_secret CONTEXT exports each RECOVERED_SECRET_KEYS
# key the environment leaves empty from the live platform agent Secret, and
# refuses to let a key the live Secret holds be written empty (#6126).
#
# One read of the whole Secret, not one per key: a per-key read that failed
# (a timeout, a dropped connection, an RBAC denial) looked exactly like an
# absent key, and Terraform then rendered that key empty over the live value.
# Here only a key missing from a Secret that was read is absent. A Secret that
# doesn't exist (NotFound: a first install onto an existing cluster) has
# nothing to recover. Any other failure stops the run, naming the keys it
# couldn't recover, unless each of them is set in the environment or named in
# ALLOW_EMPTY_SECRET_KEYS (comma- or space-separated), the one way to accept
# writing a key empty on purpose.
#
# Stopping is for the callers that APPLY, which opt in with
# KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true beside KUBE_AGENTS_REQUIRE_MEMORY_ANSWER
# (install.sh and upgrade.sh). A caller that doesn't, uninstall.sh, gets a
# warning and goes on: a destroy has no use for the keys, and an install has
# to keep a working way to remove itself.
#
# Returns 1 to stop the run; prints why on stderr.
recover_secret_keys_from_live_secret() {
  local ctx="$1"
  local ns="${NAMESPACE:-$DEFAULT_NAMESPACE}"
  # Through :- first: bash 4+ under set -u rejects ${unset//,/ }.
  local allow_raw="${ALLOW_EMPTY_SECRET_KEYS:-}"
  local key missing=() allow=" ${allow_raw//[,$'\t']/ } "
  LIVE_SECRET_NONEMPTY_KEYS=""
  for key in $RECOVERED_SECRET_KEYS; do
    [ -n "${!key:-}" ] || missing+=("$key")
  done
  # Every key already in the environment: nothing to read, so an operator
  # whose RBAC can't read Secrets can still run by exporting the keys.
  [ "${#missing[@]}" -gt 0 ] || return 0

  local err_file secret_json read_rc=0
  err_file="$(mktemp)"
  # trap - ERR: install.sh runs an inherited ERR trap (set -E); a failed read
  # is handled below, not by the trap. --request-timeout bounds a context
  # whose cluster black-holes TCP.
  secret_json="$(trap - ERR; kubectl get secret "${PLATFORM_AGENT_SECRET}" -n "$ns" \
    --context "$ctx" --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" \
    -o json 2>"$err_file")" || read_rc=$?
  local read_err
  read_err="$(head -c "$SECRET_READ_ERR_MAX_BYTES" "$err_file" | tr '\n' ' ')"
  rm -f "$err_file"

  if [ "$read_rc" -ne 0 ]; then
    # This Secret's own 404 only: kubectl prints (NotFound) for any 404,
    # including a proxy or gateway in front of the API server.
    if [[ "$read_err" == *"secrets \"${PLATFORM_AGENT_SECRET}\" not found"* ]]; then
      return 0
    fi
    if ! is_truthy "${KUBE_AGENTS_REQUIRE_SECRET_ANSWER:-false}"; then
      print_warning "Could not read the live '${PLATFORM_AGENT_SECRET}' Secret (${read_err:-exit ${read_rc}}); going on without its keys." >&2
      return 0
    fi
    local unknown=()
    for key in ${missing[@]+"${missing[@]}"}; do
      [[ "$allow" == *" ${key} "* ]] || unknown+=("$key")
    done
    [ "${#unknown[@]}" -gt 0 ] || return 0
    print_error "Could not read the live '${PLATFORM_AGENT_SECRET}' Secret in '${ns}' to recover ${unknown[*]-}: ${read_err:-kubectl exited ${read_rc}}" >&2
    print_error "Going on would write those keys empty over their live values. Re-run once the cluster answers, export the keys yourself, or name the ones to leave empty in ALLOW_EMPTY_SECRET_KEYS." >&2
    return 1
  fi

  # KEY<TAB>value lines for the listed keys the Secret holds, decoded here so
  # a value that isn't base64 fails the read rather than recovering garbage.
  local decoded
  if ! decoded="$(trap - ERR; printf '%s' "$secret_json" | python3 -c '
import base64, json, sys
keys = sys.argv[1].split()
data = (json.load(sys.stdin).get("data") or {})
for k in keys:
    if k in data:
        v = base64.b64decode(data[k], validate=True).decode()
        if "\n" in v or "\t" in v:
            sys.exit("value of %s holds a tab or newline" % k)
        print(k + "\t" + v)
' "${missing[*]-}")"; then
    if ! is_truthy "${KUBE_AGENTS_REQUIRE_SECRET_ANSWER:-false}"; then
      print_warning "Could not decode the live '${PLATFORM_AGENT_SECRET}' Secret's keys; going on without them." >&2
      return 0
    fi
    print_error "Could not decode the live '${PLATFORM_AGENT_SECRET}' Secret's keys; going on would write them empty." >&2
    return 1
  fi

  local val
  while IFS=$'\t' read -r key val; do
    [ -n "$key" ] || continue
    if [ -n "$val" ]; then
      export "${key}=${val}"
      LIVE_SECRET_NONEMPTY_KEYS="${LIVE_SECRET_NONEMPTY_KEYS} ${key}"
      print_info "Recovered ${key} from the live '${PLATFORM_AGENT_SECRET}' Secret (install.env does not persist it)."
    fi
  done <<<"$decoded"

  return 0
}

# The guard, run just before the generator renders: a key the live Secret held
# non-empty (LIVE_SECRET_NONEMPTY_KEYS, set by the recovery above) may only be
# replaced by a non-empty value, unless ALLOW_EMPTY_SECRET_KEYS names it. It
# checks the values as they will be rendered, so a later change between the
# recovery and the render can't reopen #6126 without failing here.
refuse_blanking_live_secret_keys() {
  local allow_raw="${ALLOW_EMPTY_SECRET_KEYS:-}"
  local key allow=" ${allow_raw//[,$'\t']/ } "
  for key in ${LIVE_SECRET_NONEMPTY_KEYS:-}; do
    if [ -z "${!key:-}" ] && [[ "$allow" != *" ${key} "* ]]; then
      print_error "${key} is set in the live '${PLATFORM_AGENT_SECRET}' Secret but would be written empty; refusing. Name it in ALLOW_EMPTY_SECRET_KEYS to empty it on purpose." >&2
      return 1
    fi
  done
  return 0
}

# What ENABLE_GVISOR means for an install that already exists, read the same
# way by every caller that re-renders one: the Terraform variables below and
# install.sh's control panel. A set, non-empty ENABLE_GVISOR wins, from
# install.env, the environment or a flag. With no key, the answer is what the
# cluster runs, not a default: install.sh defaults a fresh install ON, and a
# fallback of false here planned the destruction of a Standard install's
# gVisor pool on the next upgrade whenever its install.env lacked the line.
# The Terraform state answers first, for both shapes: the gVisor pool on
# Standard, the agent release's runtimeClassName on Autopilot. With no state,
# Standard lists its node pools; Autopilot has none to list and keeps the
# sandbox, since a fresh install defaults it on and only an explicit
# ENABLE_GVISOR="false" may turn it off. A cluster that does not exist yet has nothing
# to read; install.sh exports its own default before reaching here, and
# uninstall.sh exports false, so neither falls through to the probe.
# Prints true or false on stdout; everything it says goes to stderr.
resolve_existing_install_gvisor() { # <project> <cluster> <location> [cluster_mode]
  local project="$1" cluster="$2" location="$3" mode="${4:-}"
  if [ -n "${ENABLE_GVISOR:-}" ]; then
    printf '%s' "$ENABLE_GVISOR"
    return 0
  fi
  # The Terraform state first: it is what the apply will diff against, and it
  # answers for both shapes (the pool on Standard, the release's
  # runtimeClassName on Autopilot).
  local recorded
  recorded="$(tf_state_runs_gvisor "$project" "$cluster")"
  if [ "$recorded" = "true" ]; then
    print_info "install.env has no ENABLE_GVISOR; this install's Terraform state runs the agent sandboxed (gVisor), so this run keeps it. Add ENABLE_GVISOR=\"true\" to install.env to say so." >&2
    printf 'true'
    return 0
  fi
  # A state that holds the release and no sandbox answers for either shape: a
  # live pool it does not record is not this install's to plan around.
  if [ "$recorded" = "false" ]; then
    printf 'false'
    return 0
  fi
  if [ -z "$mode" ]; then
    local autopilot
    autopilot="$(trap - ERR; gcloud container clusters describe "$cluster" --location "$location" \
      --project "$project" --format="value(autopilot.enabled)" 2>/dev/null || true)"
    case "${autopilot//[[:space:]]/}" in
      True|true) mode="autopilot" ;;
      *) mode="standard" ;;
    esac
  fi
  if [ "$mode" = "autopilot" ]; then
    # No state to read. Autopilot has no pool to list, and a fresh install
    # defaults the sandbox on (install.defaults.env DEFAULT_ENABLE_GVISOR), so
    # the sandbox stays on: only an explicit ENABLE_GVISOR="false" turns it off.
    print_warning "install.env has no ENABLE_GVISOR and this install's Terraform state could not be read or records no release, so this run keeps the agent sandboxed on Autopilot cluster '${cluster}'. If it runs on the standard runtime on purpose, add ENABLE_GVISOR=\"false\" to install.env." >&2
    printf 'true'
    return 0
  fi
  local pool="${GVISOR_POOL_NAME:-$DEFAULT_GVISOR_POOL_NAME}" pools rc=0
  pools="$(trap - ERR; gcloud container node-pools list --cluster "$cluster" --location "$location" \
    --project "$project" --format="value(name)" 2>/dev/null)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    print_warning "install.env has no ENABLE_GVISOR, and the node pools of '${cluster}' could not be listed to tell whether it runs the gVisor pool '${pool}'. Reading it as off; the apply refuses to destroy a gVisor pool it finds in state. Add ENABLE_GVISOR=\"true\" or \"false\" to install.env to say which." >&2
    printf 'false'
    return 0
  fi
  if grep -Fxq "$pool" <<<"$pools"; then
    print_info "install.env has no ENABLE_GVISOR; cluster '${cluster}' runs the gVisor pool '${pool}', so this run keeps it. Add ENABLE_GVISOR=\"true\" to install.env to say so." >&2
    printf 'true'
  else
    printf 'false'
  fi
}

# Writes the terraform.tfvars the full-install composition consumes, from the
# install.env variable set in the environment (load it first). The same
# generator runs from install.sh, upgrade.sh, and uninstall.sh, so the three
# front-ends can never describe different installs.
#
# create_cluster comes from a liveness probe, not from the interview, so
# "use an existing cluster" against a name that does not exist still creates
# it. A cluster that exists but is already in OUR state stays
# create_cluster = true — flipping it off would remove the resource from
# configuration and plan the cluster's destruction (lifecycle.sh guards this
# too).
write_tfvars_from_state() {
  local dest="$1"
  local image_tag="${2:-${IMAGE_TAG:-$IMAGE_TAG_FALLBACK}}"
  normalize_identity_vars

  # MEMORY_PROVIDER when the caller set it (install.sh's own run exports it),
  # otherwise translated from the MEMORY mode install.env records, and only
  # then the project default. Taking the default when a Hindsight install said
  # nothing is what reverted it to the file store.
  #
  # The two branches below are reached by different callers. install.sh's own
  # run arrives with MEMORY_PROVIDER exported from the interview and takes the
  # first. upgrade.sh, uninstall.sh and the Day-2 menu call
  # normalize_memory_vars beforehand, which sets MEMORY_PROVIDER from their
  # MEMORY, so they take the first too and the fallback beneath it is dead for
  # them -- it still covers a caller that sources these helpers directly.
  local memory_provider="${MEMORY_PROVIDER:-}"
  if [ -z "$memory_provider" ]; then
    memory_provider="$(memory_provider_from_mode "${MEMORY:-}")"
  fi
  local memory_provider_explicit="false"
  if [ -n "$memory_provider" ]; then
    memory_provider_explicit="true"
  fi
  : "${memory_provider:=${DEFAULT_MEMORY_PROVIDER}}"

  # cluster_mode follows the LIVE cluster when there is one. Hardcoding
  # "standard" here planned the destruction of every existing Autopilot
  # install the moment a front door regenerated tfvars against it — the
  # autopilot resource's count went to 0, so uninstall's targeted
  # deletion-protection apply and upgrade's full apply both became cluster
  # replacements.
  #
  # CLUSTER_MODE (install.sh --gke-cluster-mode, recorded in install.env) therefore
  # decides ONE case: the fresh create, where the probe found no cluster and
  # the interview is the only information there is. Every branch on which a
  # cluster exists assigns cluster_mode from the probe, so a stale or
  # hand-edited CLUSTER_MODE cannot reach a live cluster's tfvars — which
  # matters because uninstall.sh and upgrade.sh also regenerate through here
  # and have no flag to correct a wrong value with.
  # The initialiser is never the answer: both probe branches below assign, and
  # the fresh-create branch assigns from CLUSTER_MODE. It tracks
  # DEFAULT_CLUSTER_MODE only so the default has one spelling.
  local create_cluster="true" cluster_mode="${DEFAULT_CLUSTER_MODE}" autopilot_enabled=""
  local cluster_exists="false"
  # `trap - ERR` inside the substitution: under bash 3.2 (macOS's default)
  # the caller's inherited ERR trap fires in this subshell even though the
  # failure is the tested condition, printing an abort banner and writing a
  # FAILED report for a probe whose miss is the normal fresh-install path.
  if autopilot_enabled=$(trap - ERR; gcloud container clusters describe "${CLUSTER_NAME}" \
      --location "${REGION}" --project "${PROJECT_ID}" \
      --format="value(autopilot.enabled)" 2>/dev/null); then
    cluster_exists="true"
    # Both branches assign: the probe is the answer, not a chance to override
    # the initialiser.
    if [ "$autopilot_enabled" = "True" ]; then
      cluster_mode="autopilot"
      print_info "Cluster '${CLUSTER_NAME}' is an Autopilot cluster; generating cluster_mode = \"autopilot\"."
    else
      cluster_mode="standard"
    fi
    if tf_state_has_cluster; then
      print_info "Cluster '${CLUSTER_NAME}' exists and is managed by this install's Terraform state."
    else
      create_cluster="false"
      print_info "Cluster '${CLUSTER_NAME}' already exists and is not in Terraform state; installing onto it (create_cluster = false)."
    fi
  else
    # Only a genuine NOT_FOUND means "create it". Reading any other failure —
    # auth expiry, a network blip — as absence would regenerate the configured
    # shape with create_cluster=true against a live cluster of the OTHER shape
    # and plan its replacement under -auto-approve. That is a risk in both
    # directions and does not depend on which mode is the default. Refuse to
    # guess.
    local describe_err
    describe_err="$({ gcloud container clusters describe "${CLUSTER_NAME}" \
      --location "${REGION}" --project "${PROJECT_ID}" \
      --format="value(name)" 2>&1 >/dev/null || true; })"
    # The refusal may name the project by number; the front doors that reach
    # this generator before main() exports PROJECT_NUMBER (the menu, upgrade,
    # uninstall) resolve it here, and only for a refusal of that shape.
    local probe_number="${PROJECT_NUMBER:-}"
    if [ -z "$probe_number" ] && grep -qiE "$GKE_API_DISABLED_PATTERN" <<<"$describe_err"; then
      probe_number="$(trap - ERR; gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' 2>/dev/null || true)"
    fi
    if gke_describe_error_is_api_disabled_for "$describe_err" "${PROJECT_ID}" "${probe_number}"; then
      # A fresh project: the Kubernetes Engine API is off, so no cluster can
      # be there, and the apply enables the API before it creates one.
      print_info "The Kubernetes Engine API is not enabled in project '${PROJECT_ID}' yet, so no cluster exists there; the apply enables it."
    elif ! gke_describe_error_is_not_found "$describe_err"; then
      print_error "Could not probe cluster '${CLUSTER_NAME}': ${describe_err:-unknown gcloud failure}"
      print_info "Refusing to guess between creating and adopting — a wrong guess can plan a live cluster's replacement. Fix the gcloud error and re-run."
      return 1
    fi
    # Confirmed absent, so nothing live can be reshaped by getting this wrong:
    # the interview's choice is the only shape on offer.
    cluster_mode="${CLUSTER_MODE:-$DEFAULT_CLUSTER_MODE}"
    if ! is_valid_cluster_mode "$cluster_mode"; then
      print_error "CLUSTER_MODE='${cluster_mode}' is not a cluster shape this install can create. Use autopilot or standard."
      return 1
    fi
    # Not "creating a cluster": uninstall.sh reaches this branch too, on an
    # install whose cluster is already gone.
    print_info "Cluster '${CLUSTER_NAME}' does not exist; generating cluster_mode = \"${cluster_mode}\" from the configured shape."
  fi

  # The generator's create/adopt decision, exported for the callers that need
  # it after the apply: install.sh sets the managed-OTel scope only on a
  # cluster this install created, never on an adopted one it does not own.
  TFVARS_CREATE_CLUSTER="$create_cluster"
  export TFVARS_CREATE_CLUSTER
  # Whether a cluster is there at all, which is not the same question: a
  # cluster this state created and still manages exists with
  # create_cluster = true. install.sh's pre-apply Helm check needs the first.
  TFVARS_CLUSTER_EXISTS="$cluster_exists"
  export TFVARS_CLUSTER_EXISTS
  # The shape the apply will actually use — probed when a cluster exists, the
  # requested one only on a fresh create. install.sh reports this rather than
  # the flag, so an adoption never claims to have built what it did not.
  TFVARS_CLUSTER_MODE="$cluster_mode"
  export TFVARS_CLUSTER_MODE

  # Installing onto a cluster that already exists (whether adopted or managed
  # by this install's Terraform state): fetch its credentials now, before the
  # recovery loop below — adoption is exactly the case where the credentials
  # live only in that cluster's Secret (a fresh clone has no install.env values),
  # and recovery and the live Hindsight probe are both gated on the kubectl
  # context actually being this cluster.
  if [ "$cluster_exists" = "true" ] && command -v kubectl >/dev/null 2>&1; then
    # Through the helper, as the front doors' other credential fetches are.
    # Without the flag a cluster whose IP endpoint this host cannot route to
    # gets that IP written into the kubeconfig anyway, and the recovery loop
    # below then reaches nothing. It cannot tell that from "no secret to
    # recover" — both leave the keys empty — so the install would go on to
    # generate a fresh SESSION_KV_SALT over the live one, re-anonymising every
    # chat user, and report success.
    GKE_DNS_ENDPOINT_FLAG=""
    gke_dns_endpoint_flag "${CLUSTER_NAME}" "${REGION}" "${PROJECT_ID}" || true
    # Unquoted on purpose: empty must contribute no argument. See gke_dns_endpoint.sh.
    # shellcheck disable=SC2086
    gcloud container clusters get-credentials "${CLUSTER_NAME}" --location "${REGION}" \
      --project "${PROJECT_ID}" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || true
    isolate_kubeconfig || true
  fi

  # install.env does not always carry the credentials: PERSIST_SECRETS_ON_DISK=false
  # keeps them out of it. Their home is the live Secret, so recover any
  # missing key from it — best-effort, since on a fresh install there is
  # no cluster to ask yet and the keys are still in the environment.
  # SESSION_KV_API_KEY and SESSION_KV_SALT are in the list because an adoption
  # re-install must keep the live salt: regenerating it re-anonymises every
  # chat user, severing their past sessions from their future ones.
  #
  # Only when the probe above found the cluster: a confirmed-absent cluster
  # has no Secret, and a kubeconfig context left behind by an uninstall would
  # otherwise send the read to an endpoint that is gone and stop a fresh
  # install. The read names this install's context, so it can only reach this
  # cluster, whatever current-context says (get-credentials above is
  # best-effort, and a shared kubeconfig can be switched underneath). A
  # context that is missing then fails the read, which stops an applying run.
  LIVE_SECRET_NONEMPTY_KEYS=""
  if [ "$cluster_exists" = "true" ] && command -v kubectl >/dev/null 2>&1; then
    recover_secret_keys_from_live_secret "$(gke_context_name)" || return 1
  fi

  # MEMORY is the one key whose absence from install.env costs DATA rather than
  # re-creatable infrastructure. Every other key the generator defaults --
  # ENABLE_GKE_BACKUP_PLAN, ENABLE_STOCKOUT_INVESTIGATOR and the rest -- names
  # something Terraform can build again (ENABLE_GVISOR, also read from the live
  # install, does so for the sandbox rather than for data:
  # resolve_existing_install_gvisor); this one names the
  # hindsight-postgresql StatefulSet and the volume holding the database. So it
  # is the one the generator goes and asks the cluster about when nobody told
  # it, rather than taking the project default.
  #
  # Outside the context gate above, because the probe does its own: it has to
  # be able to report "I could not ask", and a block that is skipped reports
  # nothing at all.
  if [ "$cluster_exists" = "true" ] && [ "$memory_provider_explicit" = "false" ]; then
    live_hindsight_state "${NAMESPACE:-$DEFAULT_NAMESPACE}"
    case "$LIVE_HINDSIGHT_STATE" in
      present)
        memory_provider="$HINDSIGHT_MEMORY_PROVIDER"
        export MEMORY_PROVIDER="$HINDSIGHT_MEMORY_PROVIDER"
        # Said per caller, as the unknown arm below is and on the same signal:
        # "preserved" and "to replace it" are true only for a caller that
        # applies next. uninstall.sh generates through here too, immediately
        # before lifecycle.sh destroy removes the store, and telling it the
        # database is being kept would be false at exactly the wrong moment.
        if is_truthy "${KUBE_AGENTS_REQUIRE_MEMORY_ANSWER:-false}"; then
          print_info "This cluster runs the Hindsight memory store and no memory mode was given, so it is preserved (memory_provider = \"${HINDSIGHT_MEMORY_PROVIDER}\"). Record MEMORY=file or MEMORY=off in install.env (install.sh also takes --memory=file or --memory=off) to replace it."
        else
          print_info "This cluster runs the Hindsight memory store and no memory mode was given; generating memory_provider = \"${HINDSIGHT_MEMORY_PROVIDER}\" to match the live install."
        fi
        ;;
      absent)
        # The API server answered, and answered NotFound for both objects. The
        # project default stands, and it plans nothing away.
        :
        ;;
      *)
        # Could not ask. Refuse for the callers that APPLY, because continuing
        # writes multiuser_memory into terraform.tfvars and the apply then
        # deletes a database this run never managed to look at. uninstall.sh
        # does not opt in: a destroy removes the store either way, and an
        # install has to keep a working way to remove itself.
        if is_truthy "${KUBE_AGENTS_REQUIRE_MEMORY_ANSWER:-false}"; then
          print_error "Cannot tell whether this cluster runs the Hindsight memory store, and no memory mode was given: ${LIVE_HINDSIGHT_REASON:-the cluster could not be reached}."
          print_info "Continuing would generate memory_provider = \"${DEFAULT_MEMORY_PROVIDER}\" and the apply would delete ${HINDSIGHT_API_DEPLOYMENT} and ${HINDSIGHT_STATEFULSET}, including its database."
          # Named per caller, as the Autopilot floor refusal below is and for
          # the same reason: upgrade.sh's parse_args has no --memory and answers
          # "Unknown parameter: --memory=file" with exit 2, so sending every
          # caller to the flag sends half of them to a second, worse error.
          # Recording MEMORY works everywhere and is named first for that
          # reason; MEMORY=… in the environment is the single-run form.
          print_info "State the answer instead: record MEMORY=hindsight|file|off in the install's install.env (install.sh also takes --memory=, and MEMORY=… in the environment answers for one run). Or restore access to the cluster (gcloud container clusters get-credentials ${CLUSTER_NAME} --location ${REGION} --project ${PROJECT_ID}${GKE_DNS_ENDPOINT_FLAG:+ $GKE_DNS_ENDPOINT_FLAG}) and re-run."
          return 1
        fi

        print_warning "Could not tell whether this cluster runs the Hindsight memory store (${LIVE_HINDSIGHT_REASON:-the cluster could not be reached}); generating memory_provider = \"${memory_provider}\"."
        ;;
    esac
  fi

  # Minting the key happens HERE, after the recovery loop above, and only for a
  # caller that opted in — install.sh, which is the one front door entitled to
  # create an install that did not exist. Order matters: the loop above skips
  # any key already set, so a key minted before it would shadow the live Secret
  # and every run would replace it and restart the pods holding it.
  # upgrade.sh and uninstall.sh deliberately do not set this: for them an
  # unfindable key means something is wrong, not that a new install is starting.
  if [ -z "${API_SERVER_KEY:-}" ] && is_truthy "${KUBE_AGENTS_GENERATE_API_SERVER_KEY:-false}"; then
    local generated
    generated="$(openssl rand -hex 16 2>/dev/null \
      || python3 -c "import secrets; print(secrets.token_hex(16))" 2>/dev/null \
      || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    if [ -z "$generated" ]; then
      print_error "Unable to generate API_SERVER_KEY from a secure random source."
      return 1
    fi
    export API_SERVER_KEY="$generated"
    print_info "Generated a new API_SERVER_KEY: this install had none and none could be recovered from a live cluster."
  fi

  # The composition requires api_server_key non-empty, so fail here with the
  # recovery path spelled out rather than aborting the caller on an opaque
  # unbound-variable error under set -u.
  if [ -z "${API_SERVER_KEY:-}" ]; then
    print_error "API_SERVER_KEY is not set, the install configuration does not carry it (PERSIST_SECRETS_ON_DISK=false keeps it out), and it could not be recovered from the live Secret."
    print_info "Recover it and re-run: export API_SERVER_KEY=\"\$(kubectl get secret ${PLATFORM_AGENT_SECRET} -n ${NAMESPACE:-$DEFAULT_NAMESPACE} -o jsonpath='{.data.API_SERVER_KEY}' | base64 --decode)\""
    return 1
  fi

  # A pre-existing cert-manager makes the composition's own cert-manager
  # release fail on the existing CRDs, so probe for one on the existing-cluster
  # path. Best-effort: an unreachable cluster leaves the default in place.
  # SKIP_CERT_MANAGER=true is the explicit opt-out — for the cluster whose
  # cert-manager comes from somewhere else, or the air-gapped runner that
  # cannot fetch the Jetstack chart from charts.jetstack.io.
  local enable_cert_manager="true"
  if is_truthy "${SKIP_CERT_MANAGER:-false}"; then
    enable_cert_manager="false"
    print_info "SKIP_CERT_MANAGER=true: the composition will not install cert-manager. The operator webhooks need one serving before the apply."
  elif [ "$create_cluster" = "false" ] && command -v kubectl >/dev/null 2>&1; then
    # Credentials were fetched above, on the same adoption branch.
    # Check that current-context actually points to this cluster; a stale context
    # must not probe another cluster and wrongly disable cert-manager on this one.
    local cert_expected_ctx
    cert_expected_ctx="$(gke_context_name)"
    if [ "$(kubectl config current-context 2>/dev/null || true)" = "$cert_expected_ctx" ] &&
      kubectl get deployment cert-manager -n cert-manager --context "$cert_expected_ctx" \
        --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT}" >/dev/null 2>&1; then
      # The Deployment alone cannot say whose it is. On a retry after an
      # apply that died past the cert-manager release, and on every
      # upgrade.sh regeneration of an existing-cluster install, the
      # cert-manager it finds is the composition's own; turning the flag
      # off then has Terraform destroy that release and the operator's
      # webhooks with it. The state settles it: a managed entry means ours.
      # A state that could not be read settles nothing, and the two wrong
      # answers are not symmetric -- a wrong "true" fails the apply on the
      # existing CRDs, a wrong "false" destroys silently -- so it keeps true.
      local cert_manager_rc=0
      tf_state_manages_resource "$TF_HELM_RELEASE_TYPE" "$TF_CERT_MANAGER_RELEASE_NAME" || cert_manager_rc=$?
      if [ "$cert_manager_rc" -eq 0 ]; then
        print_info "cert-manager on '${CLUSTER_NAME}' is this install's own release (it is in the Terraform state); keeping it."
      elif [ "$cert_manager_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
        print_warning "cert-manager runs on '${CLUSTER_NAME}', and whether it is this install's own could not be decided because the Terraform state could not be read (see above). Keeping enable_cert_manager = true: if it is somebody else's, the apply fails on its CRDs and can be re-run with SKIP_CERT_MANAGER=true; turning it off wrongly would destroy this install's own."
      else
        enable_cert_manager="false"
        print_info "cert-manager already runs on '${CLUSTER_NAME}'; the composition will not install its own."
      fi
    fi
  fi

  # Only a mirrored install sets image_registry; the default prefix means
  # "the public registries", which the composition spells as empty.
  local image_registry=""
  if [ -n "${REGISTRY_PREFIX:-}" ] && [ "${REGISTRY_PREFIX%/}" != "$DEFAULT_REGISTRY_PREFIX" ]; then
    image_registry="${REGISTRY_PREFIX%/}"
  fi

  # The minter also needs its App key in KMS: the chart's minter Deployment
  # cannot pass readiness until the key is imported, and the composition's
  # helm release waits on every Deployment — enabling the minter with no
  # ENABLED key version would stall the apply and fail it with the cluster
  # already built. A readable PEM counts too: install.sh imports it after
  # the operator confirms and refuses the apply if that import fails, so a
  # fresh install with a PEM deploys the minter in one pass without the
  # import mutating anything before the confirmation (or on a dry run).
  # With no key and no PEM, defer the minter loudly rather than wedge.
  local enable_github_minter="false"
  # A GitLab or Bitbucket install has no GitHub App: the GitOps repository is
  # on that forge and the composition refuses the minter beside it.
  if [ "${GITOPS_FORGE:-${DEFAULT_GITOPS_FORGE:-github}}" != "github" ]; then
    :
  elif [ -n "${GITOPS_ORG:-}" ] && [ -n "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_APP_ID:-}" ]; then
    local minter_key_version=""
    minter_key_version="$(kms_key_enabled_version "${KMS_KEY:-$DEFAULT_KMS_KEY}" \
      "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" "$(derive_kms_location "${REGION}")" "${PROJECT_ID}")"
    if [ -n "$minter_key_version" ] || [ -f "${GITHUB_PEM_PATH:-}" ]; then
      enable_github_minter="true"
    else
      print_warning "GitHub minter deferred: its KMS signing key has no ENABLED version, no App private key PEM is at hand (GITHUB_PEM_PATH), and a minter deployed without the key never passes readiness."
      print_minter_restore_advice "${KMS_KEY:-$DEFAULT_KMS_KEY}" "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" \
        "$(derive_kms_location "${REGION}")" "${PROJECT_ID}" ||
        print_info "Provide the PEM via --github-pem-path (or pre-import the key into Cloud KMS: https://github.com/abcxyz/github-token-minter) and re-run — the next run adds the minter to the existing install."
    fi
  fi

  # Exported like TFVARS_CREATE_CLUSTER, for check_service_account_ownership:
  # the minter's GSA is only planned when the minter is.
  TFVARS_ENABLE_GITHUB_MINTER="$enable_github_minter"
  export TFVARS_ENABLE_GITHUB_MINTER

  # ENABLE_GVISOR is one intent — run the agent sandboxed — and the two things
  # that satisfy it differ by cluster shape. Standard needs the sandbox node
  # pool AND the RuntimeClass on the pod; Autopilot ships the gvisor
  # RuntimeClass natively and has no pool to manage, so asking the gke-cluster
  # module for one there fails the plan. Deriving both from the probed
  # cluster_mode keeps --enable-gvisor=true meaning the same thing on either shape.
  #
  # With no ENABLE_GVISOR, an existing cluster's own state decides
  # (resolve_existing_install_gvisor, above), never a default in either
  # direction. A cluster this run creates has none to read: install.sh exports
  # its default before calling this, so the false below decides only a caller
  # that brings neither, and uninstall.sh exports false itself so the
  # Autopilot version-floor check below can never abort a teardown.
  local gvisor_node_pool="false" agent_runtime_class="" gvisor_intent="false"
  if [ "$cluster_exists" = "true" ]; then
    gvisor_intent="$(resolve_existing_install_gvisor "${PROJECT_ID}" "${CLUSTER_NAME}" "${REGION}" "$cluster_mode")"
  elif [ -n "${ENABLE_GVISOR:-}" ]; then
    gvisor_intent="$ENABLE_GVISOR"
  fi
  if is_truthy "$gvisor_intent"; then
    agent_runtime_class="gvisor"
    if [ "$cluster_mode" = "standard" ]; then
      gvisor_node_pool="true"
    elif [ "$cluster_exists" = "false" ]; then
      # An Autopilot cluster this run is about to create comes up on its
      # release channel's current version, which has been past the floor since
      # 2023. There is nothing to describe yet, so checking would only produce
      # the "could not read the version" warning below on every fresh
      # --gke-cluster-mode=autopilot --enable-gvisor=true install.
      print_info "Creating Autopilot cluster '${CLUSTER_NAME}': using its built-in gvisor RuntimeClass, with no sandbox node pool to provision."
    else
      # Autopilot's gvisor RuntimeClass arrived in a specific GKE version, and
      # asking an older cluster for it fails late: the operator stops at its
      # RuntimeClass check before writing the agent Deployment, the Helm
      # release still reports success because that Deployment is
      # operator-created rather than chart-rendered, and install.sh's
      # post-apply gate waits out its budget on a Deployment that is never
      # coming and exits 1 — after the cluster, IAM, KMS, cert-manager and the
      # release have all been applied. That gate does name the RuntimeClass,
      # but it names it having already spent the apply. Refuse here instead,
      # which is where the gke-cluster module's precondition refuses the
      # equivalent Standard mistake. This branch is reached only when the
      # describe above found a live Autopilot cluster, so there is always one
      # to ask.
      #
      # `trap - ERR` as well as `|| true`, for the bash 3.2 reason the probe
      # above gives: a gcloud failure here is a best-effort miss, not an abort.
      local master_version
      master_version="$(trap - ERR; gcloud container clusters describe "${CLUSTER_NAME}" \
        --location "${REGION}" --project "${PROJECT_ID}" \
        --format="value(currentMasterVersion)" 2>/dev/null || true)"
      master_version="${master_version//[[:space:]]/}"
      if [[ ! "$master_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+-gke\.[0-9]+$ ]]; then
        print_warning "Could not read the GKE version of Autopilot cluster '${CLUSTER_NAME}'; proceeding as though it supports GKE Sandbox. Below ${GVISOR_AUTOPILOT_MIN_VERSION} the agent Deployment is never created and this run fails at its final check."
      elif ! gke_version_at_least "$master_version" "$GVISOR_AUTOPILOT_MIN_VERSION"; then
        print_error "Autopilot cluster '${CLUSTER_NAME}' runs GKE ${master_version}, and its gvisor RuntimeClass needs ${GVISOR_AUTOPILOT_MIN_VERSION} or later."
        print_info "Upgrade the cluster, or run the agent on the standard runtime: install.sh takes --enable-gvisor=false, and upgrade.sh reads the choice from ENABLE_GVISOR in install.env. Continuing would apply every GCP and Helm resource and then fail on a missing agent Deployment."
        print_info "Tearing down instead? uninstall.sh forces ENABLE_GVISOR=false and is never blocked by this check; if you reach it from some other caller, export ENABLE_GVISOR=false first."
        return 1
      fi
      print_info "Cluster '${CLUSTER_NAME}' is Autopilot: using its built-in gvisor RuntimeClass, with no sandbox node pool to provision."
    fi
  fi

  # Empty takes the default, 0, and both render nothing in the chart. Checked
  # here as well as in install.sh's interview because upgrade.sh and
  # uninstall.sh regenerate from install.env without it, and a bare word in
  # HCL would otherwise fail at terraform's parser with a message naming
  # neither the key nor the file to fix.
  local model_max_tokens="${MODEL_MAX_TOKENS:-$DEFAULT_MODEL_MAX_TOKENS}"
  if ! is_non_negative_integer "$model_max_tokens"; then
    print_error "MODEL_MAX_TOKENS='${model_max_tokens}' is not a whole number of tokens. Set a non-negative integer, or leave it empty, in install.env."
    return 1
  fi
  # The gateway's spend ceiling, checked for the MODEL_MAX_TOKENS reason. Empty
  # takes the defaults (0, no ceiling), and the period is read only beside an
  # amount above zero, as it is in the chart. The amount is compared as text:
  # 0 and 0.0 both mean off, and the variable reaches terraform.tfvars only
  # when it is on, so an install without a ceiling keeps the file it had.
  local litellm_budget_usd="${LITELLM_BUDGET_USD:-$DEFAULT_LITELLM_BUDGET_USD}"
  local litellm_budget_period="${LITELLM_BUDGET_PERIOD:-$DEFAULT_LITELLM_BUDGET_PERIOD}"
  if ! is_non_negative_decimal "$litellm_budget_usd"; then
    print_error "LITELLM_BUDGET_USD='${litellm_budget_usd}' is not an amount in US dollars. Set a number at or above 0, such as 25 or 2.50, or leave it empty, in install.env."
    return 1
  fi
  local litellm_budget_on="false"
  if [[ ! "$litellm_budget_usd" =~ ^0+(\.0+)?$ ]]; then
    litellm_budget_on="true"
    # Below the floor the chart's per-replica share rounds to nothing and its
    # render refuses the value at helm_release apply; refused here instead.
    if awk -v amount="$litellm_budget_usd" -v floor="$LITELLM_BUDGET_MIN_USD" 'BEGIN { exit !(amount + 0 < floor + 0) }'; then
      print_error "LITELLM_BUDGET_USD='${litellm_budget_usd}' is under ${LITELLM_BUDGET_MIN_USD} USD, the least a ceiling can be when it is on (the chart splits it across the gateway replicas and renders each share with four decimals). Set 0 for no ceiling, or at least ${LITELLM_BUDGET_MIN_USD}, in install.env."
      return 1
    fi
    if ! is_valid_litellm_budget_period "$litellm_budget_period"; then
      print_error "LITELLM_BUDGET_PERIOD='${litellm_budget_period}' is not a LiteLLM duration. Set a whole number and s, m, h, d, w or mo, such as 1d, or leave it empty, in install.env."
      return 1
    fi
  fi
  # The daily alert ceilings, checked for the MODEL_MAX_TOKENS reason. An
  # empty key is not written, so the agent image keeps its default for that
  # bucket. No install.defaults.env entry exists for these keys, because
  # session_kv_server.py is the one home of the defaults.
  local alert_daily_limits="" alert_key alert_value alert_bucket
  for alert_key in $ALERT_DAILY_LIMIT_KEYS; do
    alert_value="${!alert_key:-}"
    [ -n "$alert_value" ] || continue
    if ! is_non_negative_integer "$alert_value"; then
      print_error "${alert_key}='${alert_value}' is not a whole number of alerts. Set a non-negative integer, or leave it empty for the default, in install.env."
      return 1
    fi
    alert_bucket="$(printf '%s' "${alert_key#"$ALERT_DAILY_LIMIT_PREFIX"}" | tr '[:upper:]' '[:lower:]')"
    alert_daily_limits="${alert_daily_limits}  ${alert_bucket} = ${alert_value}"$'\n'
  done
  # A triple the block cannot render, or a container ID that is not a bare
  # number, stops the run here, with the file untouched, rather than at
  # terraform with a message naming neither the key nor the entry.
  require_scope_cluster_triples "${SCOPE_EXCLUDE_CLUSTERS:-}" || return 1
  require_scope_container_ids "${SCOPE_FOLDERS:-}" "${SCOPE_ORGANIZATIONS:-}" || return 1
  require_scope_max_projects "${SCOPE_MAX_PROJECTS:-}" || return 1
  # Same reason: the CRD accepts two spellings, and Terraform's validation
  # would name the variable after the interview, or after the Day-2 menu has
  # rewritten install.env. Every route to Terraform passes here.
  require_slack_home_channel_policy "${SLACK_HOME_CHANNEL_POLICY:-}" || return 1
  require_google_chat_home_channel_policy "${GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}" || return 1
  # Checked here for the MODEL_MAX_TOKENS reason: the chart refuses to render
  # openai_compatible without these, and upgrade.sh regenerates without
  # install.sh's interview.
  validate_openai_compatible_inputs "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}" "${MODEL_DEFAULT_NAME:-}" \
    "${OPENAI_COMPATIBLE_API_BASE:-}" "${OPENAI_COMPATIBLE_TARGET_PORT:-}" \
    "${OPENAI_COMPATIBLE_EGRESS_CIDRS:-}" "${OPENAI_COMPATIBLE_CA_SECRET_NAME:-}" || return 1
  # Same reason: a provider slug with no model, or a Secret name the chart
  # refuses, stops here with the file untouched.
  validate_model_provider_inputs "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}" "${MODEL_DEFAULT_NAME:-}" || return 1
  validate_litellm_env_secret_name "${LITELLM_ENV_SECRET_NAME:-}" || return 1
  # Checked here for the MODEL_MAX_TOKENS reason: upgrade.sh and uninstall.sh
  # regenerate from install.env without install.sh's checks. A misspelt toggle
  # is refused rather than read as off, which would forward requests
  # unredacted while the file says otherwise. While it is off the other three
  # keys are inert, as they are in the chart, and are neither read nor checked.
  # Empty is unset, the chart's default (on), and is rendered as no enabled
  # key at all: the chart reads an explicit true as an opt-in that keeps IP
  # pseudonymisation when no IP action is set, and the default as IP off.
  local redaction_enabled="${LITELLM_REDACTION_ENABLED:-$DEFAULT_LITELLM_REDACTION_ENABLED}"
  if [ -n "$redaction_enabled" ] && ! is_bool_spelling "$redaction_enabled"; then
    print_error "LITELLM_REDACTION_ENABLED='${redaction_enabled}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  local redaction_on="false"
  if [ -z "$redaction_enabled" ] || is_truthy "$redaction_enabled"; then
    redaction_on="true"
  fi
  local redaction_ip_action="" redaction_rules="[]"
  if [ "$redaction_on" = "true" ]; then
    redaction_ip_action="${LITELLM_REDACTION_IP_ACTION:-$DEFAULT_LITELLM_REDACTION_IP_ACTION}"
    # Empty is unset, the chart's default: "off" at the gateway while enabled
    # is unset, "pseudonym" while it is true.
    if [ -n "$redaction_ip_action" ] && ! is_valid_redaction_ip_action "$redaction_ip_action"; then
      print_error "LITELLM_REDACTION_IP_ACTION='${redaction_ip_action}' is not one of mask, pseudonym, off. Fix it in install.env."
      return 1
    fi
    if [ -n "${LITELLM_REDACTION_RULES:-}" ]; then
      redaction_rules="$(trap - ERR; hcl_redaction_rules "$LITELLM_REDACTION_RULES")" || return 1
    fi
  fi
  # The scoped service account pool, for the same reason: a misspelt switch
  # is refused rather than read as off, and a cap the module would refuse is
  # named here with its key. The cap is checked whether or not the pool is
  # armed, so turning the pool on later does not surface a line written long
  # before.
  local scoped_pool_enabled="${SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}"
  if ! is_bool_spelling "$scoped_pool_enabled"; then
    print_error "SCOPED_SA_POOL_ENABLED='${scoped_pool_enabled}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  if [ -n "${DISALLOW_SECRETS_READ:-}" ] && ! is_bool_spelling "$DISALLOW_SECRETS_READ"; then
    print_error "DISALLOW_SECRETS_READ='${DISALLOW_SECRETS_READ}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  require_scoped_sa_pool_max_accounts "${SCOPED_SA_POOL_MAX_ACCOUNTS:-}" || return 1
  # The same reason, with a sharper edge: read as off, a misspelt value
  # revokes the gateway's role on the serving project at the next apply, and
  # a long-lived environment's reconcile renders this key from a GitHub
  # variable a human typed.
  local vertex_manage_serving_project="${VERTEX_MANAGE_SERVING_PROJECT:-$DEFAULT_VERTEX_MANAGE_SERVING_PROJECT}"
  if ! is_bool_spelling "$vertex_manage_serving_project"; then
    print_error "VERTEX_MANAGE_SERVING_PROJECT='${vertex_manage_serving_project}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  local chat_manage_project="${CHAT_MANAGE_PROJECT:-$DEFAULT_CHAT_MANAGE_PROJECT}"
  if ! is_bool_spelling "$chat_manage_project"; then
    print_error "CHAT_MANAGE_PROJECT='${chat_manage_project}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  # The same again: read as off, a misspelt value leaves the release's
  # upgrade_install off, and the apply it was set to rescue fails with the
  # "cannot re-use a name" it was set to prevent, naming nothing (#4108).
  local helm_upgrade_install="${HELM_UPGRADE_INSTALL:-$DEFAULT_HELM_UPGRADE_INSTALL}"
  if ! is_bool_spelling "$helm_upgrade_install"; then
    print_error "HELM_UPGRADE_INSTALL='${helm_upgrade_install}' is neither true nor false. Fix it in install.env."
    return 1
  fi
  # The data volume size, for the MODEL_MAX_TOKENS reason: upgrade.sh and the
  # Day-2 menu regenerate from install.env without install.sh's check, and
  # the variable's validation would otherwise refuse it at plan, naming
  # neither the key nor the file.
  local platform_agent_storage_size="${PLATFORM_AGENT_STORAGE_SIZE:-$DEFAULT_PLATFORM_AGENT_STORAGE_SIZE}"
  if ! is_valid_platform_agent_storage_size "$platform_agent_storage_size"; then
    print_error "PLATFORM_AGENT_STORAGE_SIZE='${platform_agent_storage_size}' is not a whole number of Mi, Gi or Ti above zero and at most 64Ti, for example 80Gi. Fix it in install.env, or on a first install, in the value this shell exports."
    return 1
  fi
  local platform_agent_sizing_profile="${PLATFORM_AGENT_SIZING_PROFILE:-$DEFAULT_PLATFORM_AGENT_SIZING_PROFILE}"
  if ! is_valid_platform_agent_sizing_profile "$platform_agent_sizing_profile"; then
    print_error "PLATFORM_AGENT_SIZING_PROFILE='${platform_agent_sizing_profile}' must be one of small, medium, fleet, or auto (empty defaults to '${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE}'). Fix it in install.env, or on a first install, in the value this shell exports."
    return 1
  fi
  # Refused when the web console is on and the operator has accepted an
  # unconfined cluster: the web console holds the Platform Agent's API key with
  # no login of its own, and its deny-all-ingress NetworkPolicy is the only
  # thing keeping other pods in the cluster from reaching it. Checked here so
  # upgrade.sh and `install.sh --menu` cannot write a tfvars that enables the
  # console when both keys are set in install.env without install.sh's
  # preflight, when the cluster still enforces no NetworkPolicy. install.sh
  # (which passes KUBE_AGENTS_GENERATE_API_SERVER_KEY=true) defers this check to
  # check_existing_cluster_network_policy_preflight. On an adopted cluster that
  # enforces NetworkPolicy (Autopilot, or a Standard cluster that has since
  # enabled Dataplane V2 or Calico on the "confine it later" route), the live
  # probe below finds enforcement active and lets upgrade.sh and --menu proceed
  # despite a stale ACCEPT_NO_NETWORK_POLICY=true.
  if ! is_truthy "${KUBE_AGENTS_GENERATE_API_SERVER_KEY:-false}" && \
     is_truthy "${ACCEPT_NO_NETWORK_POLICY:-false}" && \
     is_truthy "${WEB_CONSOLE_ENABLED:-$DEFAULT_ENABLE_WEB_CONSOLE}"; then
    local np_rc=0
    is_existing_cluster_network_policy_satisfied "${PROJECT_ID}" "${CLUSTER_NAME}" "${REGION}" "$create_cluster" || np_rc=$?
    if [ "$np_rc" -eq 2 ]; then
      print_error "Could not query NetworkPolicy configuration for existing cluster '${CLUSTER_NAME}'."
      print_info "Failed to read cluster details from GCP while validating WEB_CONSOLE_ENABLED=true with ACCEPT_NO_NETWORK_POLICY=true. Check cluster name, region, permissions, and network connectivity."
      return 1
    elif [ "$np_rc" -ne 0 ]; then
      print_error "WEB_CONSOLE_ENABLED=true cannot be combined with ACCEPT_NO_NETWORK_POLICY=true."
      print_info "The web console holds the Platform Agent's API key with no login of its own, and its NetworkPolicy is what keeps other pods in the cluster from reaching it. Enable NetworkPolicy enforcement on the cluster (and remove any stale ACCEPT_NO_NETWORK_POLICY=true from install.env if the cluster already enforces it), or set WEB_CONSOLE_ENABLED=false in install.env."
      return 1
    fi
  fi

  local old_umask
  old_umask="$(umask)"
  umask 077
  # Published for the front doors' ERR traps: the partial file below is mode
  # 600 and holds every secret this run was given, and it sits one character
  # from the real terraform.tfvars. Cleared after the mv succeeds.
  refuse_blanking_live_secret_keys || { umask "$old_umask"; return 1; }
  TFVARS_TMP_FILE="${dest}.tmp"
  {
    echo "# Generated by the kube-agents installer from install.env — regenerated on every"
    echo "# run. Change settings through install.sh (or its --menu) rather than here."
    echo "project_id   = $(hcl_str "${PROJECT_ID}")"
    echo "cluster_name = $(hcl_str "${CLUSTER_NAME}")"
    echo "location     = $(hcl_str "${REGION}")"
    echo "namespace    = $(hcl_str "${NAMESPACE:-$DEFAULT_NAMESPACE}")"
    echo ""
    echo "# One fixed name per project each, while this state is per cluster: a"
    echo "# second install in the project names its own in install.env."
    echo "agent_service_account_id         = $(hcl_str "${PLATFORM_AGENT_GSA_NAME:-$DEFAULT_PLATFORM_AGENT_GSA_NAME}")"
    echo "github_minter_service_account_id = $(hcl_str "${GITHUB_MINTER_GSA_NAME:-$DEFAULT_GITHUB_MINTER_GSA_NAME}")"
    echo "litellm_service_account_id       = $(hcl_str "${LITELLM_GSA_NAME:-$DEFAULT_LITELLM_GSA_NAME}")"
    if [ -n "${CHAT_GSA_NAME:-}" ]; then
      echo "chat_service_account_id          = $(hcl_str "$CHAT_GSA_NAME")"
    fi
    echo "# The minter's KSA, the other half of its Workload Identity binding."
    echo "github_minter_ksa_name           = $(hcl_str "${GITHUB_MINTER_KSA_NAME:-$DEFAULT_GITHUB_MINTER_KSA_NAME}")"
    echo ""
    echo "# GKE database encryption. install.sh's existing-cluster step reads the"
    echo "# same two keys, so a create and an adoption encrypt with one key."
    echo "kms_keyring_name = $(hcl_str "${GKE_DB_KMS_KEYRING:-$DEFAULT_GKE_DB_KMS_KEYRING}")"
    echo "kms_key_name     = $(hcl_str "${GKE_DB_KMS_KEY:-$DEFAULT_GKE_DB_KMS_KEY}")"
    echo ""
    echo "# The DNS endpoint is open and deletion protection is off. cluster_mode is"
    echo "# the live cluster's own shape whenever there is one to probe, and the"
    echo "# --gke-cluster-mode the install asked for only on a create."
    echo "cluster_mode               = $(hcl_str "${cluster_mode}")"
    echo "create_cluster             = ${create_cluster}"
    echo "# An adoption that chose to install without NetworkPolicy enforcement."
    echo "# Inert on a created cluster and on one that already enforces."
    echo "accept_no_network_policy   = $(hcl_bool "${ACCEPT_NO_NETWORK_POLICY:-false}")"
    echo "allow_external_dns_traffic = true"
    echo "deletion_protection        = false"
    echo "enable_gvisor_node_pool    = ${gvisor_node_pool}"
    echo "gvisor_pool_name           = $(hcl_str "${GVISOR_POOL_NAME:-$DEFAULT_GVISOR_POOL_NAME}")"
    echo "agent_runtime_class        = $(hcl_str "${agent_runtime_class}")"
    echo "enable_cert_manager        = ${enable_cert_manager}"
    echo ""
    echo "image_tag                  = $(hcl_str "${image_tag}")"
    echo "image_registry             = $(hcl_str "${image_registry}")"
    echo "third_party_image_registry = $(hcl_str "${THIRD_PARTY_REGISTRY_PREFIX:-}")"
    echo ""
    echo "model_provider     = $(hcl_str "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}")"
    echo "model_default_name = $(hcl_str "${MODEL_DEFAULT_NAME:-}")"
    echo "model_max_tokens   = ${model_max_tokens}"
    echo "vertex_project_id  = $(hcl_str "${VERTEX_PROJECT_ID:-}")"
    echo "vertex_location    = $(hcl_str "${VERTEX_LOCATION:-}")"
    echo "vertex_manage_serving_project = $(hcl_bool "${VERTEX_MANAGE_SERVING_PROJECT:-$DEFAULT_VERTEX_MANAGE_SERVING_PROJECT}")"
    # Only when set, so an install without one keeps the file it had.
    if [ -n "${LITELLM_ENV_SECRET_NAME:-}" ]; then
      echo "litellm_env_secret_name = $(hcl_str "${LITELLM_ENV_SECRET_NAME}")"
    fi
    # Only for this provider, so every other install's file stays as it was.
    # The target port is 0, the variable's "unset", when empty.
    if [ "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}" = "openai_compatible" ]; then
      echo "openai_compatible_api_base       = $(hcl_str "${OPENAI_COMPATIBLE_API_BASE:-}")"
      echo "openai_compatible_target_port    = $((10#${OPENAI_COMPATIBLE_TARGET_PORT:-0}))"
      echo "openai_compatible_egress_cidrs   = $(hcl_csv_list "${OPENAI_COMPATIBLE_EGRESS_CIDRS:-}")"
      echo "openai_compatible_ca_secret_name = $(hcl_str "${OPENAI_COMPATIBLE_CA_SECRET_NAME:-}")"
    fi
    echo ""
    echo "# The daily alert ceilings (ALERT_DAILY_LIMIT_* in install.env), only the"
    echo "# keys that are set. A bucket that is not here keeps the image default."
    if [ -n "$alert_daily_limits" ]; then
      echo "alert_daily_limits = {"
      printf '%s' "$alert_daily_limits"
      echo "}"
    else
      echo "alert_daily_limits = {}"
    fi
    echo ""
    echo "# The PlatformAgent's spec.storage.size (PLATFORM_AGENT_STORAGE_SIZE in"
    echo "# install.env). The composition passes the chart nothing for the default."
    echo "platform_agent_storage_size = $(hcl_str "$platform_agent_storage_size")"
    echo ""
    echo "# The PlatformAgent's spec.deployment.sizingProfile"
    echo "# (PLATFORM_AGENT_SIZING_PROFILE in install.env, default auto)."
    echo "platform_agent_sizing_profile = $(hcl_str "$platform_agent_sizing_profile")"
    echo ""
    echo "# Gateway redaction (LITELLM_REDACTION_* in install.env), on by default."
    echo "# An unset ip_action leaves IP literals alone at the gateway, unless"
    echo "# enabled is set true, which keeps pseudonymising them."
    if [ "$redaction_on" = "true" ]; then
      echo "litellm_redaction = {"
      if [ -n "$redaction_enabled" ]; then
        echo "  enabled     = true"
      fi
      if [ -n "$redaction_ip_action" ]; then
        echo "  ip_action   = $(hcl_str "$redaction_ip_action")"
      fi
      echo "  allow_cidrs = $(hcl_csv_list "${LITELLM_REDACTION_IP_ALLOW_CIDRS:-}")"
      echo "  rules       = ${redaction_rules}"
      echo "}"
    else
      echo "litellm_redaction = { enabled = false }"
    fi
    # Only while on, so an install without a ceiling keeps the file it had.
    if [ "$litellm_budget_on" = "true" ]; then
      echo ""
      echo "# The gateway's spend ceiling (LITELLM_BUDGET_USD, LITELLM_BUDGET_PERIOD in"
      echo "# install.env), split across the gateway's replicas by the chart."
      echo "litellm_budget = { usd = ${litellm_budget_usd}, period = $(hcl_str "$litellm_budget_period") }"
    fi
    echo ""
    echo "# The scoped service account pool (SCOPED_SA_POOL_ENABLED,"
    echo "# SCOPED_SA_POOL_MAX_ACCOUNTS in install.env): one reader service account per"
    echo "# project the plan lists in the scope block above, armed by this switch alone."
    echo "scoped_pool_enabled      = $(hcl_bool "$scoped_pool_enabled")"
    if [ -n "${SCOPED_SA_POOL_MAX_ACCOUNTS:-}" ]; then
      echo "scoped_pool_max_accounts = ${SCOPED_SA_POOL_MAX_ACCOUNTS}"
    fi
    if [ -n "${DISALLOW_SECRETS_READ:-}" ]; then
      echo "disallow_secrets_read    = $(hcl_bool "$DISALLOW_SECRETS_READ")"
    fi
    echo ""
    if is_truthy "${PERSIST_SECRETS_ON_DISK:-$DEFAULT_PERSIST_SECRETS_ON_DISK}"; then
      echo "api_server_key    = $(hcl_str "${API_SERVER_KEY:-}")"
      echo "gemini_api_key    = $(hcl_str "${GEMINI_API_KEY:-}")"
      echo "openai_api_key    = $(hcl_str "${OPENAI_API_KEY:-}")"
      echo "anthropic_api_key = $(hcl_str "${ANTHROPIC_API_KEY:-}")"
      if [ "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}" = "openai_compatible" ]; then
        echo "openai_compatible_api_key = $(hcl_str "${OPENAI_COMPATIBLE_API_KEY:-}")"
      fi
      if [ -n "${SESSION_KV_API_KEY:-}" ] || [ -n "${SESSION_KV_SALT:-}" ]; then
        echo "# Recovered from the live Secret: an adoption re-install must keep the"
        echo "# salt, or every chat identity re-pseudonymises."
        echo "session_kv_api_key = $(hcl_str "${SESSION_KV_API_KEY:-}")"
        echo "session_kv_salt    = $(hcl_str "${SESSION_KV_SALT:-}")"
      fi
    else
      echo "# Credentials omitted: PERSIST_SECRETS_ON_DISK=false keeps them out of"
      echo "# every file the installer writes. The front doors hand them to"
      echo "# terraform as TF_VAR_* environment variables instead."
    fi
    echo ""
    echo "permission_set = $(hcl_str "${PLATFORM_AGENT_PERMISSION_SET:-$DEFAULT_PERMISSION_SET}")"
    if [ "${PLATFORM_AGENT_PERMISSION_SET:-}" = "custom" ]; then
      echo "project_roles  = $(hcl_csv_list "${PLATFORM_AGENT_CUSTOM_ROLES:-}")"
    fi
    # Beside the set, not in it: the one-permission compute.advice.calendarMode
    # custom role (ENABLE_CALENDAR_MODE_ADVICE in install.env). Always written,
    # like enable_gke_backup_plan, so the key absent destroys the role.
    echo "enable_calendar_mode_advice = $(hcl_bool "${ENABLE_CALENDAR_MODE_ADVICE:-$DEFAULT_ENABLE_CALENDAR_MODE_ADVICE}")"
    echo ""
    echo "# The projects, folders, organisations, Shared VPC hosts and Metrics Scopes"
    echo "# beyond project_id whose GKE clusters get a Cluster Agent, and what to leave"
    echo "# unmanaged (SCOPE_PROJECTS, SCOPE_FOLDERS, SCOPE_ORGANIZATIONS,"
    echo "# SCOPE_SHARED_VPC_HOSTS, SCOPE_METRICS_SCOPES, SCOPE_MAX_PROJECTS, SCOPE_EXCLUDE_PROJECTS,"
    echo "# SCOPE_EXCLUDE_CLUSTERS in install.env). Always written, so this file states"
    echo "# the declaration the composition renders either way, empty lists included; an"
    echo "# emptied list is the declaration that drops what it named."
    hcl_scope_block "${SCOPE_PROJECTS:-}" "${SCOPE_FOLDERS:-}" "${SCOPE_ORGANIZATIONS:-}" \
      "${SCOPE_SHARED_VPC_HOSTS:-}" "${SCOPE_METRICS_SCOPES:-}" \
      "${SCOPE_EXCLUDE_PROJECTS:-}" "${SCOPE_EXCLUDE_CLUSTERS:-}" "${SCOPE_MAX_PROJECTS:-}"
    echo ""
    local chat_topic="${CHAT_TOPIC_NAME:-$DEFAULT_CHAT_TOPIC_NAME}"
    local chat_sub="${CHAT_SUB_NAME:-$DEFAULT_CHAT_SUB_NAME}"
    if [ "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}" = "true" ]; then
      local state_sub="" state_rc=0
      state_sub="$(tf_state_chat_subscription_name)" || state_rc=$?
      if [ "$state_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
        print_warning "Could not determine if Google Chat Pub/Sub subscription is in Terraform state (see above); proceeding with configuration." >&2
      fi

      if [ -n "$state_sub" ]; then
        chat_sub="$state_sub"
      elif [ -z "${CHAT_SUB_NAME:-}" ] || [ "$CHAT_SUB_NAME" = "$DEFAULT_CHAT_SUB_NAME" ]; then
        chat_sub="$(derive_chat_sub_name "$chat_topic")"
      fi
    fi
    echo "enable_google_chat        = $(hcl_bool "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}")"
    echo "chat_project_id           = $(hcl_str "${CHAT_PROJECT_ID:-}")"
    echo "chat_manage_project       = $(hcl_bool "$chat_manage_project")"
    echo "chat_topic_name           = $(hcl_str "$chat_topic")"
    echo "chat_subscription_name    = $(hcl_str "$chat_sub")"
    echo "google_chat_allowed_users = $(hcl_csv_list "${ALLOWED_USERS:-}")"
    echo "google_chat_home_channel  = $(hcl_str "${GOOGLE_CHAT_HOME_CHANNEL:-}")"
    echo "google_chat_home_channel_policy = $(hcl_str "${GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}")"
    echo "google_chat_mode          = $(hcl_str "${GOOGLE_CHAT_MODE:-$DEFAULT_GOOGLE_CHAT_MODE}")"
    echo ""
    echo "enable_slack            = $(hcl_bool "${SLACK_ENABLED:-$DEFAULT_SLACK_ENABLED}")"
    if is_truthy "${PERSIST_SECRETS_ON_DISK:-$DEFAULT_PERSIST_SECRETS_ON_DISK}"; then
      echo "slack_bot_token         = $(hcl_str "${SLACK_BOT_TOKEN:-}")"
      echo "slack_app_token         = $(hcl_str "${SLACK_APP_TOKEN:-}")"
    fi
    echo "slack_allowed_users     = $(hcl_csv_list "${SLACK_ALLOWED_USERS:-}")"
    echo "slack_home_channel      = $(hcl_str "${SLACK_HOME_CHANNEL:-}")"
    echo "slack_home_channel_name = $(hcl_str "${SLACK_HOME_CHANNEL_NAME:-}")"
    echo "slack_home_channel_policy = $(hcl_str "${SLACK_HOME_CHANNEL_POLICY:-}")"
    echo ""
    # Written only for a GitLab install, so a GitHub one renders the exact
    # lines it always has. GITOPS_REPO is the project's full path there.
    if [ "${GITOPS_FORGE:-${DEFAULT_GITOPS_FORGE:-github}}" = "gitlab" ]; then
      echo "gitops_forge              = \"gitlab\""
      echo "gitops_host               = $(hcl_str "${GITOPS_HOST:-}")"
      echo "gitlab_repo               = $(hcl_str "${GITOPS_REPO:-}")"
      echo "gitlab_token_secret_name  = $(hcl_str "${GITLAB_TOKEN_SECRET:-${DEFAULT_GITLAB_TOKEN_SECRET:-gitlab-forge-token}}")"
      # Only when a CA was given, so an install without one renders the lines
      # it always has.
      if [ -n "${GITOPS_CA_SECRET:-}" ]; then
        echo "gitlab_ca_secret_name     = $(hcl_str "${GITOPS_CA_SECRET}")"
      fi
    elif [ "${GITOPS_FORGE:-}" = "bitbucket" ] || [ "${GITOPS_FORGE:-}" = "bitbucket-datacenter" ]; then
      # A Bitbucket install, Cloud or Data Center: the neutral variables.
      # GITOPS_REPO is workspace/slug on Cloud and KEY/slug on Data Center.
      echo "gitops_forge              = $(hcl_str "${GITOPS_FORGE}")"
      echo "gitops_host               = $(hcl_str "${GITOPS_HOST:-}")"
      echo "gitops_repo_path          = $(hcl_str "${GITOPS_REPO:-}")"
      echo "gitops_token_secret_name  = $(hcl_str "${GITLAB_TOKEN_SECRET:-${DEFAULT_BITBUCKET_TOKEN_SECRET:-bitbucket-forge-token}}")"
      if [ -n "${GITOPS_CA_SECRET:-}" ]; then
        echo "gitops_ca_secret_name     = $(hcl_str "${GITOPS_CA_SECRET}")"
      fi
      if [ -n "${GITOPS_IDENTITY:-}" ]; then
        echo "gitops_identity           = $(hcl_str "${GITOPS_IDENTITY}")"
      fi
    elif [ -n "${GITOPS_ORG:-}" ] && [ -n "${GITOPS_REPO:-}" ]; then
      echo "github_repo = $(hcl_str "${GITOPS_ORG}/${GITOPS_REPO}")"
      # A GitHub Enterprise Server: the composition declares the github forge
      # at this host, with the CA Secret, in place of the github.com alias.
      # Only then, so a github.com install renders the lines it always has.
      if [ -n "${GITOPS_HOST:-}" ]; then
        echo "gitops_host = $(hcl_str "${GITOPS_HOST}")"
        if [ -n "${GITOPS_CA_SECRET:-}" ]; then
          echo "github_ca_secret_name = $(hcl_str "${GITOPS_CA_SECRET}")"
        fi
      fi
    fi
    echo "enable_github_minter = ${enable_github_minter}"
    echo "github_app_id        = $(hcl_str "${GITHUB_APP_ID:-}")"
    if [ -n "${KMS_KEYRING:-}" ]; then
      echo "github_minter_kms_keyring = $(hcl_str "${KMS_KEYRING}")"
    fi
    if [ -n "${KMS_KEY:-}" ]; then
      echo "github_minter_kms_key = $(hcl_str "${KMS_KEY}")"
    fi
    # An unlabelled minter key this run named explicitly, which lifecycle.sh
    # adopts as this install's own and the apply labels (confirm_minter_key_owner).
    if [ -n "${MINTER_ADOPT_KEY:-}" ]; then
      echo "github_minter_adopt_unlabelled_kms_key = $(hcl_str "${MINTER_ADOPT_KEY}")"
    fi
    # The one minter key lifecycle.sh may adopt from another install, or from
    # outside any install, as <keyring>/<key> (#3504). Unset adopts only this
    # install's own.
    if [ -n "${MINTER_SHARED_KEY:-}" ]; then
      echo "github_minter_shared_kms_key = $(hcl_str "${MINTER_SHARED_KEY}")"
    fi
    echo ""
    echo "enable_gke_backup_plan = $(hcl_bool "${ENABLE_GKE_BACKUP_PLAN:-$DEFAULT_ENABLE_GKE_BACKUP_PLAN}")"
    echo ""
    # Read from install.env (or the environment) only: no flag or interview
    # question sets it, so install.sh exports nothing over it. See the variable.
    echo "helm_upgrade_install = $(hcl_bool "$helm_upgrade_install")"
    echo ""
    # The same: install.env (or the environment) only. Unset, or any spelling
    # is_truthy does not take, renders false, the stop's default.
    echo "card_stop_enabled = $(hcl_bool "${CARD_STOP_ENABLED:-}")"
    echo ""
    echo "# The CRD defaults dashboardEnabled to true; the installer has always"
    echo "# defaulted it to false and asks. Memory settings mirror --memory."
    echo "hermes_dashboard_enabled = $(hcl_bool "${HERMES_DASHBOARD_ENABLED:-$DEFAULT_ENABLE_WEBUI}")"
    echo "web_console_enabled      = $(hcl_bool "${WEB_CONSOLE_ENABLED:-$DEFAULT_ENABLE_WEB_CONSOLE}")"
    echo "memory_enabled           = $(hcl_bool "${MEMORY_ENABLED:-$DEFAULT_MEMORY_ENABLED}")"
    echo "memory_provider          = $(hcl_str "$memory_provider")"
    echo "user_profile_enabled     = $(hcl_bool "${USER_PROFILE_ENABLED:-$DEFAULT_USER_PROFILE_ENABLED}")"
    echo ""
    echo "# Optional AgentPlugins"
    echo "enable_pubsub_platform       = $(hcl_bool "${ENABLE_PUBSUB_PLATFORM:-$DEFAULT_ENABLE_PUBSUB_PLATFORM}")"
    echo "enable_stockout_investigator = $(hcl_bool "${ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}")"
    # Written only when on, and both keys together, which is the one place in
    # this file that omits a key rather than writing false.
    #
    # enable_drift_pubsub is also reachable on its own as a TF_VAR_ line in
    # install.env, and a tfvars key beats TF_VAR_. Writing "false" here
    # unconditionally would therefore override an install already running the
    # ingress that way and destroy its sink, topic and subscription on the next
    # upgrade -- from a release note nobody read. Omitted, that install is
    # untouched; the front doors turn drift detection off again by dropping
    # both keys, which is the ordinary teardown the other flags get from
    # writing false.
    # is_truthy, not a compare against the lowercase literal: every other
    # boolean here reaches hcl_bool -> is_truthy, which takes True/yes/y/1/on,
    # and install.env is hand-written. A string compare would read
    # ENABLE_DRIFT_DETECTOR=True as off and silently provision nothing
    # (install.sh says the same about GOOGLE_CHAT_ENABLED, for the same
    # reason).
    if is_truthy "${ENABLE_DRIFT_DETECTOR:-$DEFAULT_ENABLE_DRIFT_DETECTOR}"; then
      echo ""
      echo "# Out-of-band change detection: the audit-log ingress and the consumer"
      echo "# that reads it. Both, because the detector reads the subscription the"
      echo "# first one provisions and the composition refuses the apply otherwise."
      echo "enable_drift_pubsub   = true"
      echo "enable_drift_detector = true"
    fi
  } > "${dest}.tmp"
  chmod 600 "${dest}.tmp"
  mv -f -- "${dest}.tmp" "$dest"
  # In flight no longer: the front doors' ERR traps read this to remove the
  # partial file. It is mode 600 and carries every secret the run was given, so
  # a failure between the redirect above and this line must not leave it in
  # terraform/examples/full-install/ under a name one letter from the real one.
  # shellcheck disable=SC2034  # read by install/upgrade/uninstall's ERR traps
  TFVARS_TMP_FILE=""
  umask "$old_umask"

  # Terraform reads TF_VAR_* only where terraform.tfvars is silent, so with
  # PERSIST_SECRETS_ON_DISK=true (the default) the file above wins and these
  # are inert; with it false they are the only channel the credentials travel.
  # Exported here, at the one place every front door already passes through,
  # so no terraform invocation downstream can miss them.
  export TF_VAR_api_server_key="${API_SERVER_KEY:-}"
  export TF_VAR_gemini_api_key="${GEMINI_API_KEY:-}"
  export TF_VAR_openai_api_key="${OPENAI_API_KEY:-}"
  export TF_VAR_anthropic_api_key="${ANTHROPIC_API_KEY:-}"
  export TF_VAR_openai_compatible_api_key="${OPENAI_COMPATIBLE_API_KEY:-}"
  export TF_VAR_slack_bot_token="${SLACK_BOT_TOKEN:-}"
  export TF_VAR_slack_app_token="${SLACK_APP_TOKEN:-}"
  export TF_VAR_session_kv_api_key="${SESSION_KV_API_KEY:-}"
  export TF_VAR_session_kv_salt="${SESSION_KV_SALT:-}"
}
