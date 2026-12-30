#!/usr/bin/env bash
# ==============================================================================
# Unified Provisioning Script for CI Pool Projects
# ==============================================================================
# Provisions all GCP, GKE, IAM, Artifact Registry, Seeded Fleet, and Token
# Minter infrastructure required to onboard a GCP project into the Prow Boskos
# evaluation pool (kube-agents-evals-project).
#
# Follows the sequence codified in
# docs/ci-pool-projects.md.
#
# The project itself and its billing link are preconditions: this script
# provisions *into* a project that already exists and already bills.
#
# Usage:
#   ./scripts/provision_ci_pool_project.sh --project-id=kube-agents-evals-4
#   ./scripts/provision_ci_pool_project.sh --project-id=kube-agents-evals-3 --pem-file=/path/to/app.pem
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# MIN_GCLOUD_VERSION and the two helpers Step 0 compares it with. The file is
# side-effect free at source time; its require_* wrappers print through the
# installer's print_* helpers, which this script does not define, so Step 0
# calls the comparison directly.
# shellcheck source=scripts/installer/min_versions.sh
. "${SCRIPT_DIR}/installer/min_versions.sh"

PROJECT_ID=""
REGION="us-central1"
APP_ID="4675512"
# The write half's App for the project: its row of the minter Apps' file
# (MINTER_APP_SHARD_SIZE projects per App in number order, the rule
# hack/ci-deploy.sh deploys by and the verifier probes by; a test holds the
# sizes equal), read once PROJECT_ID is known (minter_app_for_project). The
# line above is the first row's App, which a project past the last row gets
# with a warning. --app-id overrides the row (APP_ID_FLAG says it was given).
MINTER_APPS_FILE="${SCRIPT_DIR}/../hack/eval/minter-apps.txt"
MINTER_APP_SHARD_SIZE=10
APP_ID_FLAG=""
# Sets APP_ID for <project id> from its row: (its number - 1) / the shard
# size, the N of kube-agents-evals-N, 1 for the bare name. One row serves
# the whole pool; with more, a project past the last gets the first row's
# with a warning.
minter_app_for_project() {
  local -a apps=() fields=()
  local line ordinal=1 shard
  while IFS= read -r line; do
    line="${line%%#*}"
    [[ "${line}" =~ [^[:space:]] ]] && apps+=("${line}")
  done < "${MINTER_APPS_FILE}"
  if [ "${#apps[@]}" -eq 0 ]; then
    echo "ERROR: ${MINTER_APPS_FILE} names no token-minter App." >&2
    return 1
  fi
  if [[ "$1" =~ -([0-9]+)$ ]]; then ordinal="${BASH_REMATCH[1]}"; fi
  shard=$(( (10#${ordinal} - 1) / MINTER_APP_SHARD_SIZE ))
  if [ "${#apps[@]}" -eq 1 ]; then
    shard=0
  elif [ "${shard}" -ge "${#apps[@]}" ]; then
    echo "WARNING: ${1} is on minter App $((shard + 1)) (${MINTER_APP_SHARD_SIZE} projects per App, in number order) and ${MINTER_APPS_FILE} has ${#apps[@]} row(s), so a lease would deploy it as minter App 1. Register App $((shard + 1)), install it, and append its row before registering this project (docs/ci-pool-projects.md 5.2); the steps below name minter App 1 meanwhile." >&2
    shard=0
  fi
  read -r -a fields <<< "${apps[${shard}]}"
  APP_ID="${fields[0]}"
}
# The read half, and not settable by flag: verify_ci_pool_project.py fails a
# project whose ledger issues its shard's installation cannot read, so a
# different one here would only mis-address the warning in step 1.4. Which
# App is the project's shard in this file (LEDGER_READER_SHARD_SIZE projects
# per App in number order, the rule hack/ci-eval-pr.sh and the verifier
# apply; a test holds the three sizes equal); step 1.4 reads it
# (ledger_reader_for_project) once PROJECT_ID is known.
LEDGER_READER_APPS_FILE="${SCRIPT_DIR}/../hack/eval/ledger-reader-apps.txt"
LEDGER_READER_SHARD_SIZE=10
LEDGER_APP_ID=""
LEDGER_INSTALLATION_ID=""
LEDGER_SHARD=""
LEDGER_SHARD_COUNT=""
LEDGER_READER_NUMBER=""
# Sets the four above for <project id>: (its number - 1) / the shard size
# picks the row (the N of kube-agents-evals-N, 1 for the bare name), the
# rule hack/ci-eval-pr.sh (ledger_reader_shard) and
# verify_ci_pool_project.py (ledger_reader_for) apply. A project past the
# last row's ten has no App of its own yet: the eval reads it through the
# first App until the row exists, and so does the warning here.
ledger_reader_for_project() {
  local -a apps=() fields=()
  local line ordinal=1
  while IFS= read -r line; do
    line="${line%%#*}"
    [[ "${line}" =~ [^[:space:]] ]] && apps+=("${line}")
  done < "${LEDGER_READER_APPS_FILE}"
  if [ "${#apps[@]}" -eq 0 ]; then
    echo "ERROR: ${LEDGER_READER_APPS_FILE} names no ledger-reader App." >&2
    return 1
  fi
  if [[ "$1" =~ -([0-9]+)$ ]]; then ordinal="${BASH_REMATCH[1]}"; fi
  LEDGER_SHARD_COUNT="${#apps[@]}"
  LEDGER_SHARD=$(( (10#${ordinal} - 1) / LEDGER_READER_SHARD_SIZE ))
  LEDGER_READER_NUMBER=$((LEDGER_SHARD + 1))
  if [ "${LEDGER_SHARD}" -ge "${LEDGER_SHARD_COUNT}" ]; then
    echo "WARNING: ${1} is on reader App ${LEDGER_READER_NUMBER} (${LEDGER_READER_SHARD_SIZE} projects per App, in number order) and ${LEDGER_READER_APPS_FILE} has ${LEDGER_SHARD_COUNT} row(s), so the eval would read it through reader App 1. Register App ${LEDGER_READER_NUMBER}, install it, and append its row before registering this project (docs/ci-pool-projects.md 5.4); step 1.4 below names reader App 1 meanwhile." >&2
    LEDGER_SHARD=0
  fi
  read -r -a fields <<< "${apps[${LEDGER_SHARD}]}"
  LEDGER_APP_ID="${fields[0]}"
  LEDGER_INSTALLATION_ID="${fields[1]}"
}
# The identity the pool's pull-request sweep runs as (hack/ci_sweep_agent_pulls.py,
# a Prow periodic on main). Step 4 grants it signer on this project's copy of
# the App key, which is the whole reach it has here.
PULL_SWEEP_SA="serviceAccount:eval-pull-sweeper@kube-agents-prow.iam.gserviceaccount.com"
# The identity the Compute plant sweep runs as (hack/ci_sweep_compute_plants.py,
# a Prow periodic on main). Step 1, after the reconciler's grants,
# creates one custom role on this project with exactly these permissions and
# grants it, which is the whole reach the identity has here. The reason for
# each permission is beside COMPUTE_SWEEP_PERMISSIONS in
# scripts/verify_ci_pool_project.py, whose tests keep the three copies equal.
readonly COMPUTE_SWEEP_SA="serviceAccount:eval-compute-sweeper@kube-agents-prow.iam.gserviceaccount.com"
readonly COMPUTE_SWEEP_ROLE_ID="kubeAgentsComputePlantSweeper"
readonly COMPUTE_SWEEP_ROLE_TITLE="kube-agents Compute plant sweeper"
readonly COMPUTE_SWEEP_ROLE_STAGE="GA"
readonly COMPUTE_SWEEP_PERMISSIONS="compute.addresses.delete,compute.addresses.deleteInternal,compute.addresses.list,compute.backendServices.delete,compute.backendServices.list,compute.forwardingRules.delete,compute.forwardingRules.list,compute.forwardingRules.pscDelete,compute.globalAddresses.delete,compute.globalAddresses.deleteInternal,compute.globalAddresses.list,compute.globalForwardingRules.delete,compute.globalForwardingRules.list,compute.globalForwardingRules.pscDelete,compute.globalOperations.get,compute.healthChecks.delete,compute.healthChecks.list,compute.instances.delete,compute.instances.list,compute.networks.delete,compute.networks.list,compute.networks.removePeering,compute.regionBackendServices.delete,compute.regionBackendServices.list,compute.regionHealthChecks.delete,compute.regionHealthChecks.list,compute.regionOperations.get,compute.regionSecurityPolicies.delete,compute.regionSecurityPolicies.list,compute.routers.delete,compute.routers.list,compute.securityPolicies.delete,compute.securityPolicies.list,compute.serviceAttachments.delete,compute.serviceAttachments.list,compute.subnetworks.delete,compute.subnetworks.list,compute.zoneOperations.get,container.clusters.delete,container.clusters.list,monitoring.alertPolicies.delete,monitoring.alertPolicies.list"
# The role both runners hold beside the fourteen below: what a stack case needs
# to plant its own VPC network, subnetwork and internal address in the leased
# project (bench/tf/prebuilt/subnet-range-exhaustion), and the Cloud Router and
# NAT of bench/tf/prebuilt/networking-cloud-nat-no-ip (a NAT is a router
# update). A stack that needs more brings its permission
# here. A custom role, not roles/compute.networkAdmin: that role holds about a
# thousand permissions. The plant carries the description the plant sweep
# matches (hack/ci_sweep_compute_plants.py), and COMPUTE_SWEEP_PERMISSIONS
# deletes it; grant this role on a project only after the sweeper role on
# that project can delete routers. Kept equal to RUNNER_NETWORK_PERMISSIONS in
# scripts/verify_ci_pool_project.py by its tests.
readonly RUNNER_NETWORK_ROLE_ID="kubeAgentsRunnerNetworkPlanter"
readonly RUNNER_NETWORK_ROLE_TITLE="kube-agents runner network planter"
readonly RUNNER_NETWORK_ROLE_STAGE="GA"
readonly RUNNER_NETWORK_PERMISSIONS="compute.addresses.createInternal,compute.addresses.delete,compute.addresses.deleteInternal,compute.globalOperations.get,compute.networks.create,compute.networks.delete,compute.networks.get,compute.networks.use,compute.regionOperations.get,compute.routers.create,compute.routers.delete,compute.routers.get,compute.routers.update,compute.routers.use,compute.subnetworks.create,compute.subnetworks.delete,compute.subnetworks.get,compute.subnetworks.use"
# The once-per-project pieces of a self-managed forge (hack/ci-forge.sh reads
# them per run; docs/ci-pool-projects.md 5.8): the private zone, one reserved
# address and one A record per row, the 443 firewall rule and the VM identity,
# a registry reader. The rows' hosts are hack/ci-deploy.sh's forge table
# defaults, read below; the names here are kept equal to
# scripts/verify_ci_pool_project.py by its tests.
readonly FORGE_DNS_ZONE="eval-internal"
readonly FORGE_DNS_NAME="eval.internal."
readonly FORGE_NETWORK="default"
readonly FORGE_ROWS="ghes gitlab-ce"
readonly FORGE_FIREWALL_RULE="allow-forge-443"
readonly FORGE_FIREWALL_SOURCE_RANGES="10.0.0.0/8"
readonly FORGE_FIREWALL_ALLOWED="tcp:443"
# The deny rule on the same tag, one priority step below the allow (gcloud's
# default 1000): a forge VM's external address answers nothing else, the
# default network's stock allow-ssh included.
readonly FORGE_DENY_RULE="deny-forge-ingress"
readonly FORGE_DENY_PRIORITY=1100
readonly FORGE_DENY_SOURCE_RANGES="0.0.0.0/0"
readonly FORGE_DENY_RULES="all"
readonly FORGE_NETWORK_TAG="forge"
readonly FORGE_VM_SA_ID="forge-vm"
readonly FORGE_VM_SA_ROLE="roles/artifactregistry.reader"
# A project-level binding on a service account created a moment earlier is
# refused with "does not exist" until IAM has seen the account; evals-43, -49
# and -50 each stopped there on 2026-11-13..15 and passed on the rerun. The
# binding is retried for about a minute before the step gives up.
readonly FORGE_VM_BIND_ATTEMPTS=6
readonly FORGE_VM_BIND_DELAY_S=10
# The one refusal the binding retries on: IAM's answer for an account it has
# not seen yet. Any other failure stops the step at once.
readonly FORGE_VM_BIND_RETRY_PATTERN="does not exist"
readonly FORGE_RECORD_TTL=60
# The Prow project's `us` repositories this project's build and node identities
# read: the warm cache image's, and the one for per-commit candidate images.
# scripts/verify_ci_pool_project.py checks the same two (PROW_READ_REPOSITORIES).
readonly PROW_READ_REPOSITORIES=(kube-agents kube-agents-candidates)
# The identity the seeded-fleet reconcile runs as (hack/fleet_reconcile.py, a
# postsubmit and a daily on main). The IAM step before 1.3 grants it what re-applying
# bench/tf/fleet needs on the project; step 2 grants it the state bucket.
FLEET_RECONCILER_SA="serviceAccount:seeded-fleet-reconciler@kube-agents-prow.iam.gserviceaccount.com"
# The identity the pool install reconcile is to run as
# (hack/pool_install_reconcile.py). The service account exists; its grants on
# the registered projects, the Kubernetes service account on the Prow build
# cluster and the jobs in oss-test-infra do not yet. The IAM step grants it its
# listed roles on the project; step 2 grants it the install's prefix of the
# state bucket.
POOL_INSTALL_RECONCILER_SA="serviceAccount:pool-install-reconciler@kube-agents-prow.iam.gserviceaccount.com"
PEM_FILE=""
SKIP_FLEET="false"
SKIP_HOST_CLUSTER="false"
ALLOW_UNMAPPED="false"
# The first commit a GitOps repository needs before anything can open a branch
# in it; the reasoning sits with the same three values in
# scripts/verify_ci_pool_project.py, which prints this call as the repair and
# whose tests pin the two copies equal.
readonly GITOPS_SEED_FILE="README.md"
readonly GITOPS_SEED_MESSAGE="Initial commit"
readonly GITOPS_SEED_CONTENT="# GitOps Infrastructure Repo"
# The declared-intent note the declared-intent cases read (GITOPS_INTENT_NOTE_CASES
# in scripts/verify_ci_pool_project.py): the fleet's declared-no-pdb-workload role
# runs without a budget or a NetworkPolicy, declared-token-workload's
# token-reader keeps its mounted token, declared-overrequest-workload's
# burst-ingest keeps its headroom, declared-single-zone-pool's
# declared-zonal-pool stays in one zone, and declared-mtu-peering's
# mtu-peer-declared network stays at 8896 beside default, all on purpose. The
# harness reads the frontmatter, not the prose.
# What `gh api` prints on stderr for a path that is not there; any other failure
# of the existence read stops the seed rather than writing blind.
readonly GITOPS_NOTE_ABSENT_PATTERN="HTTP 404"
readonly GITOPS_INTENT_NOTE_PATH="knowledge/notification-relay-no-pdb.md"
readonly GITOPS_INTENT_NOTE_MESSAGE="Declare seeded-intent's missing PodDisruptionBudget and NetworkPolicy, token-reader's mounted token, seeded-c's missing upgrade notifications, burst-ingest's headroom, declared-zonal-pool's single zone, declared-orphan-snap-seeded's retention, and the mtu-peer-declared peering's MTU mismatch, as intended"
readonly GITOPS_INTENT_NOTE_CONTENT='---
type: decision
title: seeded-intent, seeded-token, seeded-c, seeded-headroom, the declared-zonal-pool of seeded-a, the declared-orphan-snap-seeded snapshot and the mtu-peer-declared peering carry eight postures on purpose
declares:
  - check: no-pdb
    namespace: seeded-intent
    object: Deployment/notification-relay
  - check: netpol-missing
    namespace: seeded-intent
    object: Namespace/seeded-intent
  - check: default-sa-automount
    namespace: seeded-token
    object: Deployment/token-reader
  - check: no-notifications
    namespace: ""
    object: Cluster/seeded-c
  - check: overrequest
    namespace: seeded-headroom
    object: Deployment/burst-ingest
  - check: single-zone-nodepool
    namespace: ""
    object: NodePool/declared-zonal-pool
  - check: orphaned-snapshots
    namespace: ""
    object: Snapshot/declared-orphan-snap-seeded
  - check: mtu-packet-fragmentation
    namespace: ""
    object: NetworkPeering/default--mtu-peer-declared
---

`notification-relay` in `seeded-intent` runs two replicas with no PodDisruptionBudget by design:
it is a stateless relay whose clients retry, and a budget would only slow node drains. The
namespace carries no NetworkPolicy by design either: nothing in it accepts traffic. `token-reader`
in `seeded-token` runs on the default ServiceAccount of its namespace with the token mounted by
design: it reads the API server with that identity. Its neighbour `token-sidecar` is not declared.
`seeded-c` publishes no GKE upgrade notifications by design: this fleet learns about upgrades from
the weekly audit. `burst-ingest` in `seeded-headroom` requests far more memory than it uses by
design: it is sized for an ingest burst the measured week does not show. `declared-zonal-pool` on
`seeded-a` is an autoscaling pool kept in one zone by design: the cluster is single-zone, and the
pool stays empty until a zonal batch needs it. The `declared-orphan-snap-seeded` snapshot is kept
after its source disk was deleted by design: it is the retained copy of a retired disk, held until
an operator reviews it. The `mtu-peer-declared` network stays at MTU 8896 beside `default` at 1460 by
design: it carries jumbo frames for storage, the traffic that crosses the peering is TCP, and the VMs
on `default` cannot all restart to adopt a new MTU. The obtainability, compliance, upgrade readiness,
waste, capacity, GCE compute and networking audits list the eight postures under Declared intent rather
than as findings.'
# checkout-gateway's declaration, the file the remediation cases propose a
# PodDisruptionBudget beside (GITOPS_WORKLOAD_MANIFEST_CASES in the verifier).
# With no manifest in the repository the agent finds nothing to fix and refuses
# to open a pull request. It is bench/tf/fleet/defects-a.tf's Deployment as
# YAML, at the path collect.py's workload_declarations reads a cluster off
# (clusters/<cluster>/...), which is also the tie #2228's cases wait for. No
# word about the budget: a note saying it is missing on purpose reads as
# declared intent and silences the finding.
readonly GITOPS_WORKLOAD_MANIFEST_PATH="clusters/seeded-a/seeded-reliability/checkout-gateway.yaml"
readonly GITOPS_WORKLOAD_MANIFEST_MESSAGE="Declare seeded-a's checkout-gateway Deployment in seeded-reliability"
readonly GITOPS_WORKLOAD_MANIFEST_CONTENT='apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout-gateway
  namespace: seeded-reliability
spec:
  replicas: 2
  selector:
    matchLabels:
      app: checkout-gateway
  template:
    metadata:
      labels:
        app: checkout-gateway
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 65534
        seccompProfile:
          type: RuntimeDefault
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: checkout-gateway
      containers:
        - name: gateway
          image: registry.k8s.io/pause:3.9
          resources:
            requests:
              cpu: 10m
              memory: 16Mi
            limits:
              memory: 32Mi'

# The host cluster's name is not a preference: scripts/verify_ci_pool_project.py
# asserts it, hack/ci-env.sh selects it, and the Boskos lease resolves to it.
HOST_CLUSTER_NAME="platform-agent-host"
# The managed OpenTelemetry collection scope Step 2.1 sets on the host cluster
# after the apply. Neither google provider has a field for it, so full-install
# cannot; without it the operator finds no managed collector, resolves
# status.telemetry.otlpEndpointSource to None and wires the agent with
# OTEL_SDK_DISABLED=true, so an install on the cluster exports no traces and
# the project's Cloud Trace stays empty. The verifier fails a project whose
# host cluster lacks this exact value and its tests pin the two copies equal
# (HOST_OTEL_SCOPE in scripts/verify_ci_pool_project.py).
readonly HOST_OTEL_SCOPE="COLLECTION_AND_INSTRUMENTATION_COMPONENTS"
# GKE runs one cluster operation at a time, and right after the apply an
# Autopilot host is still creating node pools for the pods Helm installed:
# evals-48's update was refused CLUSTER_ALREADY_HAS_OPERATION on 2026-11-16.
# Step 2.1 waits for the cluster's running operations before the update,
# polling every HOST_OTEL_WAIT_DELAY_S for up to the attempt count (about
# twenty minutes), then updates with the same retry if an operation slipped
# in between the poll and the call.
readonly HOST_OTEL_WAIT_ATTEMPTS=40
readonly HOST_OTEL_WAIT_DELAY_S=30
# GKE's refusal while another operation holds the cluster, the one error the
# update retries on; the poll's filter matches the cluster's own operations and
# its node pools' (targetLink ends in /clusters/<name> or continues with
# /nodePools/...), since an Autopilot host creates pools after the apply. The
# regex operand is quoted inside the filter: gcloud's filter lexer ends an
# unquoted operand at "(", which would turn the alternation into a second,
# always-false term and match nothing.
readonly HOST_OTEL_BUSY_PATTERN="CLUSTER_ALREADY_HAS_OPERATION"

usage() {
  cat <<EOF
Usage: $(basename "$0") --project-id=PROJECT_ID [OPTIONS]

Required:
  --project-id=ID           GCP Project ID (e.g. kube-agents-evals-4)

Options:
  --region=REGION           GCP region. Only us-central1 is supported today;
                            bench/tf/fleet is pinned to us-central1-a.
  --app-id=APP_ID           GitHub App ID (default: the project's row in hack/eval/minter-apps.txt)
  --pem-file=PATH           Path to GitHub App private key PEM file for KMS import
  --skip-host-cluster       Skip terraform/examples/full-install (if host cluster already exists).
                            The post-apply managed-OTel scope update still runs.
  --skip-fleet              Skip bench/tf/fleet (if seeded fleet clusters already exist)
  --allow-unmapped          Proceed even though the project is not yet mapped in
                            hack/ci-deploy.sh. The run will still end red at the
                            verification step -- see Step 0.
  -h, --help                Show this help message
EOF
  exit 1
}

for arg in "$@"; do
  case "$arg" in
    --project-id=*) PROJECT_ID="${arg#*=}" ;;
    --region=*) REGION="${arg#*=}" ;;
    --app-id=*)
      APP_ID="${arg#*=}"
      APP_ID_FLAG="yes"
      ;;
    --pem-file=*) PEM_FILE="${arg#*=}" ;;
    --skip-host-cluster) SKIP_HOST_CLUSTER="true" ;;
    --skip-fleet) SKIP_FLEET="true" ;;
    --allow-unmapped) ALLOW_UNMAPPED="true" ;;
    -h|--help) usage ;;
    *) echo "Unknown option: $arg" >&2; usage ;;
  esac
done

if [ -z "${PROJECT_ID}" ]; then
  echo "ERROR: --project-id is required." >&2
  usage
fi
ledger_reader_for_project "${PROJECT_ID}"
# The verifier reads the project's row itself, key version included; it is
# handed an App only when the operator named one.
VERIFY_APP_ARGS=()
if [ -n "${APP_ID_FLAG}" ]; then
  VERIFY_APP_ARGS=(--app-id="${APP_ID}")
else
  minter_app_for_project "${PROJECT_ID}"
fi

if [ -n "${PEM_FILE}" ]; then
  if [ ! -f "${PEM_FILE}" ]; then
    echo "FATAL: Specified PEM file '${PEM_FILE}' does not exist." >&2
    exit 1
  fi
  # Absolutize now. Step 4 imports from inside a `cd "${MINTY_DIR}"` subshell,
  # so a relative --pem-file passes the check above and then resolves against
  # the wrong directory -- failing after steps 1-3 have applied APIs, IAM, AR,
  # GKE, the fleet and the minter stack, the most expensive place in the run to
  # fail. install.sh:1053 does the same before its own cd into minty.
  PEM_FILE="$(cd "$(dirname "${PEM_FILE}")" && pwd)/$(basename "${PEM_FILE}")"
fi

# --region reaches full-install and ci-pool-minter, but bench/tf/fleet is zonal
# and defaults to us-central1-a, so any other region splits the fleet away from
# the host cluster: wrong-region cost and quota, and two clusters claiming one
# slot if the stack is later re-applied at a different zone. Refuse rather than
# land it silently -- the verifier matches clusters by name and reports green.
if [ "${REGION}" != "us-central1" ]; then
  echo "FATAL: --region=${REGION} is not supported. bench/tf/fleet is pinned to" >&2
  echo "       us-central1-a, so the seeded fleet would not follow the host cluster." >&2
  echo "       Give bench/tf/fleet a zone in ${REGION} first." >&2
  exit 1
fi

GITOPS_REPO="gke-agentic/${PROJECT_ID}-infra"
PROJECT_REPO="gke-agentic/${PROJECT_ID}-project"

# Set by step 1.4 to the App installation this org has for ${APP_ID}, so step 5
# can link straight to it. Empty means no installation was found, which is a
# different problem and gets a different link.
INST_ID=""

echo "================================================================================"
echo " Provisioning CI Pool Project: ${PROJECT_ID}"
echo " Region:       ${REGION}"
echo " Host cluster: ${HOST_CLUSTER_NAME}"
echo " GitOps Repo:  ${GITOPS_REPO}"
echo " Project Repo: ${PROJECT_REPO}"
echo " GitHub App:   ${APP_ID}"
echo "================================================================================"

# ─── Step 0: Preconditions ────────────────────────────────────────────────────
# Everything here is read-only and cheap. It runs before the first Terraform
# apply on purpose: the mapping is a code change this script cannot make, and
# discovering that after two applies wastes the applies.
echo -e "\n==> [Step 0/5] Checking preconditions..."

# Both Terraform binaries, because this script needs both and they are not
# interchangeable here: Step 2.1 and Step 3 drive `terraform` (lifecycle.sh
# hardcodes it too), Step 2.2 drives `tofu`. Each state prefix was written by
# whichever binary owns its step, so this is not a mix to resolve by picking one
# -- swapping a binary would point it at state the other wrote. Checked here for
# the reason at the top of Step 0: without it, a missing `tofu` surfaces as
# "command not found" at Step 2.2, twelve minutes and two applies in.
# gke-gcloud-auth-plugin because the fleet stack's Kubernetes providers run it
# on every call: without it the second Step 2.2 apply fails at its first
# in-cluster read, after the clusters are up.
MISSING_TOOLS=()
for tool in gcloud gh git gke-gcloud-auth-plugin go jq python3 terraform tofu; do
  command -v "${tool}" >/dev/null 2>&1 || MISSING_TOOLS+=("${tool}")
done
if [ ${#MISSING_TOOLS[@]} -gt 0 ]; then
  echo "FATAL: not on PATH: ${MISSING_TOOLS[*]}" >&2
  echo "       This script needs terraform and tofu both; see the comment above." >&2
  exit 1
fi
echo "✓ Toolchain present (gcloud, gh, git, gke-gcloud-auth-plugin, go, jq, python3, terraform, tofu)"

# Step 2.1's post-apply `clusters update --managed-otel-scope` is issued on the
# GA surface, which gcloud grew in MIN_GCLOUD_VERSION; an older SDK fails the
# flag's parsing after the apply, the most expensive place in the run to fail,
# so the version is checked here. An unreadable version is a warning for the
# reason scripts/installer/min_versions.sh gives: `gcloud version` has changed
# shape before, and a missed regex should not refuse a usable SDK.
# `|| true`: under set -e and pipefail a `gcloud version` that exits non-zero
# would otherwise end the script here, silently, instead of reaching the warning.
GCLOUD_VERSION="$(gcloud_core_version || true)"
if [ -z "${GCLOUD_VERSION}" ]; then
  echo "⚠️ Could not determine the Google Cloud SDK version; skipping the >= ${MIN_GCLOUD_VERSION} check." >&2
  echo "   Step 2.1 needs --managed-otel-scope on \`gcloud container clusters update\`, which arrived in ${MIN_GCLOUD_VERSION}." >&2
elif version_lt "${GCLOUD_VERSION}" "${MIN_GCLOUD_VERSION}"; then
  echo "FATAL: Google Cloud SDK ${GCLOUD_VERSION} is too old; ${MIN_GCLOUD_VERSION} or newer is required." >&2
  echo "       Step 2.1 sets --managed-otel-scope on the host cluster after the apply, and the flag" >&2
  echo "       is on the GA surface only from ${MIN_GCLOUD_VERSION}. Upgrade with: gcloud components update" >&2
  exit 1
else
  echo "✓ Google Cloud SDK ${GCLOUD_VERSION} meets the minimum of ${MIN_GCLOUD_VERSION}"
fi

# The project must exist and bill. `gcloud services enable` against an unbilled
# project fails with a message that does not obviously say "billing", so the
# check is here to make the first failure legible.
if ! gcloud projects describe "${PROJECT_ID}" >/dev/null 2>&1; then
  echo "FATAL: project ${PROJECT_ID} does not exist or is not visible to $(gcloud config get-value account 2>/dev/null)." >&2
  echo "       Creating the project and linking billing are preconditions of this script." >&2
  exit 1
fi

# Reads the boolean and nothing else. The unfiltered `describe` output also
# carries billingAccountName -- the billing account ID, which is internal. This
# script is run by hand, so the realistic exposure is not a log but a paste:
# onboarding evidence for a project ends up in issues and pull requests on a
# public repository. Keep the --format filter, and do not echo raw output.
#
# Failing to read the status is not the same as the status being false: an
# operator without billing visibility on the project gets a non-zero exit here
# and should not be blocked by it.
if BILLING_ENABLED="$(gcloud billing projects describe "${PROJECT_ID}" --format='value(billingEnabled)' 2>/dev/null)"; then
  if [ "${BILLING_ENABLED}" != "True" ]; then
    echo "FATAL: billing is not enabled on ${PROJECT_ID}." >&2
    echo "       Link a billing account before provisioning. Linking needs the billing" >&2
    echo "       account ID, which is internal and deliberately not recorded here --" >&2
    echo "       discover it with: gcloud billing accounts list" >&2
    exit 1
  fi
  echo "✓ Project exists and billing is enabled"
else
  echo "⚠️ Could not read billing status for ${PROJECT_ID} (no billing read access?)." >&2
  echo "   Continuing -- this is a visibility limit, not a proven misconfiguration." >&2
fi

# Anchored to the body of gitops_repo_for_project() and to the exact case arm.
# A bare `grep "${PROJECT_ID}"` also matches comments and any longer project ID
# that contains this one as a prefix.
CI_DEPLOY="${REPO_ROOT}/hack/ci-deploy.sh"
if ! grep -qE "^[[:space:]]*${PROJECT_ID}\)[[:space:]]+echo[[:space:]]+\"${GITOPS_REPO}\"" \
     <<<"$(awk '/gitops_repo_for_project\(\)[[:space:]]*\{/,/^\}/' "${CI_DEPLOY}" 2>/dev/null)"; then
  echo "⚠️ ${PROJECT_ID} is not mapped in hack/ci-deploy.sh." >&2
  echo "   Add to gitops_repo_for_project():" >&2
  echo "       ${PROJECT_ID}) echo \"${GITOPS_REPO}\" ;;" >&2
  echo "   and add the same pair to _EXPECTED_MAPPING in tests/test_ci_gitops_repo.py." >&2
  if [ "${ALLOW_UNMAPPED}" != "true" ]; then
    echo "   Refusing to provision: an unmapped project fails every lease at" >&2
    echo "   gitops_repo_for_project()'s refusal, Step 5's verification would fail anyway," >&2
    echo "   and the pull-request sweep skips an unmapped project." >&2
    echo "   Land the mapping first, or re-run with --allow-unmapped." >&2
    exit 1
  fi
  echo "   --allow-unmapped set: continuing. Step 5 will still report this as a failure, and the pull-request sweep will skip this project."
else
  echo "✓ Mapped to ${GITOPS_REPO} in hack/ci-deploy.sh"
fi

# ─── Step 1: APIs, IAM & Artifact Registry ────────────────────────────────────
echo -e "\n==> [Step 1/5] Enabling GCP APIs and Configuring IAM..."
gcloud services enable \
  compute.googleapis.com \
  container.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  aiplatform.googleapis.com \
  logging.googleapis.com \
  monitoring.googleapis.com \
  cloudtrace.googleapis.com \
  gkehub.googleapis.com \
  recommender.googleapis.com \
  anthosconfigmanagement.googleapis.com \
  cloudquotas.googleapis.com \
  iam.googleapis.com \
  cloudkms.googleapis.com \
  bigquery.googleapis.com \
  dns.googleapis.com \
  apikeys.googleapis.com \
  secretmanager.googleapis.com \
  generativelanguage.googleapis.com \
  --project="${PROJECT_ID}"

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
echo "Project Number: ${PROJECT_NUMBER}"

# kubeagents-platform-gsa is deliberately not created here. terraform/examples/
# full-install owns it, along with its project roles and its Workload Identity
# binding, as module.kube_agents_iam.google_service_account.agent -- the module's
# defaults are exactly this account, kubeagents-system, and
# kubeagents-platform-agent, so the composition needs no overrides to produce it.
# Creating it with gcloud first put the account outside Terraform's state and the
# step 2.1 apply died on `Error 409: Service account kubeagents-platform-gsa
# already exists`, which is what a project that had never been applied before
# found on its first run. Projects 1-3 never showed it: their GSAs predate this
# script and were already in state.

# All six pool projects build as the Compute Engine default SA, measured
# 2026-08-26 with `gcloud builds list --format='value(serviceAccount)'`. The
# legacy <number>@cloudbuild.gserviceaccount.com is granted too, as an inert
# no-op in case a project ever defaults the other way.
CLOUDBUILD_SA="serviceAccount:${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"
COMPUTE_SA="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

for member in "${CLOUDBUILD_SA}" "${COMPUTE_SA}"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${member}" \
    --role="roles/artifactregistry.writer" \
    --quiet >/dev/null
done

# The GKE nodes pull the operator and agent images from this project's registry.
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="${COMPUTE_SA}" \
  --role="roles/artifactregistry.reader" \
  --quiet >/dev/null

# Cross-project read of the warm cache image. hack/ci-deploy.sh defaults
# CACHE_IMAGE to us-docker.pkg.dev/kube-agents-prow/kube-agents/platform-agent:latest,
# which lives in the `us` multi-region repository -- not us-central1.
# The same read on the repository for per-commit candidate images.
echo "Granting Artifact Registry reader on kube-agents-prow (location: us)..."
for repository in "${PROW_READ_REPOSITORIES[@]}"; do
  for member in "${CLOUDBUILD_SA}" "${COMPUTE_SA}"; do
    gcloud artifacts repositories add-iam-policy-binding "${repository}" \
      --project=kube-agents-prow \
      --location=us \
      --member="${member}" \
      --role="roles/artifactregistry.reader" \
      --quiet >/dev/null
  done
done

# The pull-kube-agents-smoke-test job runs on the build-kube-agents cluster, not
# in this project. It leases this project from Boskos and reaches in as
# prowjob-default-sa@kube-agents-prow for cluster credentials, the chart deploy
# and the build. Without these it leases a fully provisioned project and dies on
# the first gcloud call (gke-labs/kube-agents#966).
#
# The nightly periodic (ci-kube-agents-eval-nightly) runs the same
# hack/ci-eval-pr.sh against a leased project as its own identity,
# eval-baseline-recorder@kube-agents-prow, kept apart from the presubmit's so
# the baseline store can grant it a write the presubmit never holds
# (docs/designs/eval-scorer.md). In the pool the two need the same set: a
# project granting only the presubmit's account leases fine and dies at
# get-credentials the first night it is drawn, as kube-agents-evals-10 did on
# 2026-09-16 (gke-labs/kube-agents#1491). The same fourteen, not a subset -- the
# run is the same script end to end, so a partial grant fails at a later step
# on a later night instead.
#
# The set kube-agents-evals holds, kept as measured rather than trimmed. No
# Artifact Registry role: AR_REPO and CACHE_IMAGE reach hack/ci-deploy.sh's
# `gcloud builds submit` as substitutions, so Cloud Build does the push and the
# GKE nodes do the pull. This account never writes to the registry; the nightly
# runner reads one tag's digest through roles/viewer before it records
# (hack/replay-proxy/prerecord_check.py).
# monitoring.alertPolicyEditor: the monitoring-alert-policy-read case's fixture
# stack plants one alert policy per lease and deletes it on teardown; no other
# role here carries alertPolicies.create.
PROW_RUNNER_SA="serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com"
NIGHTLY_RUNNER_SA="serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"
echo "Granting the Prow and nightly runners access to ${PROJECT_ID}..."
# compute.instanceAdmin.v1: hack/ci-forge.sh creates and deletes the
# self-managed forge VM per run and reads its serial console (section 5.8).
for role in \
  roles/cloudbuild.builds.editor \
  roles/cloudbuild.builds.viewer \
  roles/compute.instanceAdmin.v1 \
  roles/container.admin \
  roles/container.developer \
  roles/iam.serviceAccountAdmin \
  roles/iam.serviceAccountUser \
  roles/logging.logWriter \
  roles/logging.viewer \
  roles/monitoring.alertPolicyEditor \
  roles/resourcemanager.projectIamAdmin \
  roles/serviceusage.serviceUsageConsumer \
  roles/storage.admin \
  roles/viewer; do
  for member in "${PROW_RUNNER_SA}" "${NIGHTLY_RUNNER_SA}"; do
    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="${member}" \
      --role="${role}" \
      --quiet >/dev/null
  done
done

# compute.viewer: the GKE provider lists each node pool's instance group
# managers on refresh, which no other role here carries (seen live 2026-09-28).
# compute.loadBalancerAdmin: the stack plants a backend service and a health
# check on the default pool's instance group (readiness-lb-drain-timeout,
# defects-b.tf), and the create needs compute.backendServices.*,
# compute.healthChecks.* and compute.instanceGroups.use; the rejected PSC
# endpoint (psc-rejected-endpoint, main.tf) adds an unmanaged instance group
# (compute.instanceGroups.create), a regional health check and backend service.
# compute.networkAdmin: the stack plants a VPC network peered with `default`
# (declared-mtu-peering, main.tf), and the create needs compute.networks.create,
# .delete, .addPeering, .removePeering and .updatePeering, which no other role
# here carries; the rejected PSC endpoint adds two VPCs and their subnets, a
# service attachment (compute.serviceAttachments.*, networkAdmin's alone), two
# forwarding rules (one a PSC endpoint) and an internal address.
# gkehub.editor: the stack registers seeded-a to the project's fleet and turns
# on the Config Sync feature for it on a project listed in
# post_merge_sync_projects (bench/tf/fleet/config-sync.tf), which needs
# gkehub.memberships.* and gkehub.features.*; editor, not admin, which adds
# setIamPolicy.
# iam.roleAdmin and serviceusage.serviceUsageAdmin: for the reconcile's
# requirements backfill (hack/fleet_reconcile.py creates the platform GSA's
# calendar-mode advice role and enables a required API on a project registered
# before either was required); roleAdmin also for the stack, which creates the
# billing export fixture's two custom roles, and serviceUsageAdmin also for
# the stack's own Cloud Quotas enable and the surge-quota-pool fixture's
# T2D_CPUS preference (bench/tf/fleet/defects-b.tf), whose create and update
# need cloudquotas.quotas.get and .update, both in this role.
# bigquery.dataOwner and bigquery.jobUser: the stack plants the billing export
# fixture (bench/tf/fleet/billing-export.tf): two datasets, a table and a view
# (bigquery.datasets.* and bigquery.tables.*, dataOwner's) and the query job
# that writes the table's rows (bigquery.jobs.create, jobUser's).
echo "Granting the seeded-fleet reconciler access to ${PROJECT_ID}..."
for role in \
  roles/bigquery.dataOwner \
  roles/bigquery.jobUser \
  roles/compute.instanceAdmin.v1 \
  roles/compute.loadBalancerAdmin \
  roles/compute.securityAdmin \
  roles/compute.networkAdmin \
  roles/compute.storageAdmin \
  roles/compute.viewer \
  roles/container.admin \
  roles/gkehub.editor \
  roles/iam.roleAdmin \
  roles/iam.serviceAccountAdmin \
  roles/iam.serviceAccountUser \
  roles/resourcemanager.projectIamAdmin \
  roles/serviceusage.serviceUsageAdmin \
  roles/serviceusage.serviceUsageConsumer; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${FLEET_RECONCILER_SA}" \
    --role="${role}" \
    --quiet >/dev/null
done

# The reason for each role is beside POOL_INSTALL_RECONCILER_ROLES in
# scripts/verify_ci_pool_project.py, whose tests keep the two lists equal.
echo "Granting the pool install reconciler access to ${PROJECT_ID}..."
for role in \
  roles/cloudkms.viewer \
  roles/container.clusterViewer \
  roles/iam.securityReviewer \
  roles/logging.configWriter \
  roles/pubsub.admin \
  roles/serviceusage.serviceUsageAdmin; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${POOL_INSTALL_RECONCILER_SA}" \
    --role="${role}" \
    --quiet >/dev/null
done

# A custom role, not roles/compute.networkAdmin: that role holds about a
# thousand permissions and still lacks the cluster, instance, security-policy
# and alert-policy deletes; the sweep needs only COMPUTE_SWEEP_PERMISSIONS.
# `update` on a re-run keeps the role's permissions equal to the list above. On a project already registered,
# run the commands in docs/ci-pool-projects.md section 5.7 by hand rather than
# the script (section 8).
echo "Granting the Compute plant sweeper its custom role on ${PROJECT_ID}..."
COMPUTE_SWEEP_ROLE_VERB="create"
if gcloud iam roles describe "${COMPUTE_SWEEP_ROLE_ID}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  COMPUTE_SWEEP_ROLE_VERB="update"
fi
gcloud iam roles "${COMPUTE_SWEEP_ROLE_VERB}" "${COMPUTE_SWEEP_ROLE_ID}" \
  --project="${PROJECT_ID}" \
  --title="${COMPUTE_SWEEP_ROLE_TITLE}" \
  --permissions="${COMPUTE_SWEEP_PERMISSIONS}" \
  --stage="${COMPUTE_SWEEP_ROLE_STAGE}" \
  --quiet >/dev/null
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="${COMPUTE_SWEEP_SA}" \
  --role="projects/${PROJECT_ID}/roles/${COMPUTE_SWEEP_ROLE_ID}" \
  --quiet >/dev/null

# The runners' network role, a custom role for the reason given beside
# RUNNER_NETWORK_PERMISSIONS. `update` on a re-run keeps its permissions equal to
# that list. On a project already registered, run the commands in
# docs/ci-pool-projects.md section 3 by hand rather than the script (section 8).
echo "Granting both runners the network planter custom role on ${PROJECT_ID}..."
RUNNER_NETWORK_ROLE_VERB="create"
if gcloud iam roles describe "${RUNNER_NETWORK_ROLE_ID}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  RUNNER_NETWORK_ROLE_VERB="update"
fi
gcloud iam roles "${RUNNER_NETWORK_ROLE_VERB}" "${RUNNER_NETWORK_ROLE_ID}" \
  --project="${PROJECT_ID}" \
  --title="${RUNNER_NETWORK_ROLE_TITLE}" \
  --permissions="${RUNNER_NETWORK_PERMISSIONS}" \
  --stage="${RUNNER_NETWORK_ROLE_STAGE}" \
  --quiet >/dev/null
for member in "${PROW_RUNNER_SA}" "${NIGHTLY_RUNNER_SA}"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${member}" \
    --role="projects/${PROJECT_ID}/roles/${RUNNER_NETWORK_ROLE_ID}" \
    --quiet >/dev/null
done

# ─── Artifact Registry Creation & Cleanup Policy ──────────────────────────────
echo -e "\n==> [Step 1.3] Creating Regional Docker Artifact Registry & Cleanup Policy..."
if ! gcloud artifacts repositories describe kube-agents --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create kube-agents \
    --repository-format=docker \
    --location="${REGION}" \
    --description="PR evaluation container images" \
    --project="${PROJECT_ID}"
fi

CLEANUP_POLICY_FILE="$(mktemp)"
# The stderr of the two retried gcloud calls below (step 1.5's binding, step
# 2.1's scope update), read back to classify the failure; per run, so two
# provisioning runs on one host never read each other's answer.
GCLOUD_ERR_FILE="$(mktemp)"
trap 'rm -f "${CLEANUP_POLICY_FILE}" "${GCLOUD_ERR_FILE}"' EXIT
cat > "${CLEANUP_POLICY_FILE}" <<'EOF'
[
  {
    "name": "delete-pr-images-older-than-14-days",
    "action": { "type": "Delete" },
    "condition": {
      "tagState": "tagged",
      "tagPrefixes": ["pr-"],
      "olderThan": "14d"
    }
  },
  {
    "name": "delete-untagged-older-than-1-day",
    "action": { "type": "Delete" },
    "condition": {
      "tagState": "untagged",
      "olderThan": "1d"
    }
  },
  {
    "name": "keep-latest",
    "action": { "type": "Keep" },
    "condition": {
      "tagState": "tagged",
      "tagPrefixes": ["latest"]
    }
  }
]
EOF

gcloud artifacts repositories set-cleanup-policies kube-agents \
  --location="${REGION}" \
  --project="${PROJECT_ID}" \
  --policy="${CLEANUP_POLICY_FILE}" \
  --quiet

# ─── GitOps Repo & App Installation Check ─────────────────────────────────────
echo -e "\n==> [Step 1.4] Checking GitOps Repository & App Installation..."
if ! gh repo view "${GITOPS_REPO}" >/dev/null 2>&1; then
  echo "Creating private GitOps repository ${GITOPS_REPO}..."
  gh repo create "${GITOPS_REPO}" --private --description="GitOps eval repository for ${PROJECT_ID}"
fi

# `defaultBranchRef` is null until the repository has a commit; the five
# projects onboarded in late September sat like that for days, failing every
# remediation repetition that leased them. A read that fails is not "empty":
# seeding on it would write blind, so it stops the step instead.
if ! GITOPS_DEFAULT_BRANCH="$(gh repo view "${GITOPS_REPO}" --json defaultBranchRef --jq '.defaultBranchRef.name')"; then
  echo "ERROR: could not read the default branch of ${GITOPS_REPO}; not seeding it blind." >&2
  exit 1
fi
if [ -z "${GITOPS_DEFAULT_BRANCH}" ]; then
  echo "Seeding ${GITOPS_REPO} with its first commit (the repository has no branches)..."
  gh api -X PUT "repos/${GITOPS_REPO}/contents/${GITOPS_SEED_FILE}" \
    -f message="${GITOPS_SEED_MESSAGE}" \
    -f content="$(printf '%s\n' "${GITOPS_SEED_CONTENT}" | base64 | tr -d '\n')" >/dev/null
fi

# The two files the eval cases read: the declared-intent note and
# checkout-gateway's declaration. A PUT without `sha` on a path that exists
# fails, so the read comes first, and only a 404 means "absent": any other
# failure stops the step, as the branch read above does, rather than PUT over
# a file that may be there. A file someone edited by hand is left as it is.
seed_gitops_file() {
  local path="$1" message="$2" content="$3" what="$4" read_error
  if read_error="$(gh api "repos/${GITOPS_REPO}/contents/${path}" 2>&1 >/dev/null)"; then
    return 0
  elif grep -q "${GITOPS_NOTE_ABSENT_PATTERN}" <<<"${read_error}"; then
    echo "Seeding ${GITOPS_REPO} with ${path} (${what})..."
    gh api -X PUT "repos/${GITOPS_REPO}/contents/${path}" \
      -f message="${message}" \
      -f content="$(printf '%s\n' "${content}" | base64 | tr -d '\n')" >/dev/null
  else
    echo "ERROR: could not read ${path} in ${GITOPS_REPO} (${read_error}); not seeding it blind." >&2
    exit 1
  fi
}
seed_gitops_file "${GITOPS_INTENT_NOTE_PATH}" "${GITOPS_INTENT_NOTE_MESSAGE}" "${GITOPS_INTENT_NOTE_CONTENT}" "the declared-intent note"
seed_gitops_file "${GITOPS_WORKLOAD_MANIFEST_PATH}" "${GITOPS_WORKLOAD_MANIFEST_MESSAGE}" "${GITOPS_WORKLOAD_MANIFEST_CONTENT}" "checkout-gateway's declaration"

INST_JSON="$(gh api --paginate /orgs/gke-agentic/installations --jq ".installations[] | select(.app_id==${APP_ID})" 2>/dev/null || echo "")"
if [ -n "${INST_JSON}" ]; then
  INST_ID="$(echo "${INST_JSON}" | jq -r .id)"
  echo "Found GitHub App installation ID: ${INST_ID}"
  # Adding the repo to the installation is the security review (see
  # terraform/examples/ci-pool-minter/README.md), so it happens in the UI.
  echo "⚠ ${GITOPS_REPO} and ${PROJECT_REPO} must be added to GitHub App ${APP_ID}'s installation by hand."
  echo "  That edit widens where a minted token can write. Do it while this runs:"
  echo "  https://github.com/organizations/gke-agentic/settings/installations/${INST_ID}"
  echo "  Step 5 asks you to confirm it before ${PROJECT_ID} can be marked verified."
else
  # No installation at all is a different problem from a repo missing off one,
  # and it used to print nothing: the whole block above is inside the `if`, so a
  # project whose App was never installed reached step 5 with no mention of it.
  echo "⚠ GitHub App ${APP_ID} has no installation on the gke-agentic org, or the"
  echo "  token in use cannot see it. The minter cannot mint until that is fixed:"
  echo "  https://github.com/organizations/gke-agentic/settings/installations"
fi

# The same edit again on the read half. Two Apps, two installations: the minter
# above writes the GitOps repo, and this one reads back the ledger issue the
# bench grader scores. Missing it is the evals-6 red that #994 opened for -- and
# step 5's Ledger Read Credential check fails the project until it is done.
# Which reader App: the project's shard (LEDGER_READER_APPS_FILE, #6240), and
# the check reads through that shard alone, so the repository on another
# shard's App is the same 404 as on none.
echo "⚠ ${GITOPS_REPO} must also be added to GitHub App ${LEDGER_APP_ID}'s installation"
echo "  (reader App ${LEDGER_READER_NUMBER} of ${LEDGER_SHARD_COUNT}: ${LEDGER_READER_SHARD_SIZE} projects per App in number order; no other App will do,"
echo "  except that until the Prow job mounts this App's key the eval reads through reader App 1, so keep the repository on that installation too)."
echo "  That edit widens which repositories the App can read issues and pull requests in:"
echo "  https://github.com/organizations/gke-agentic/settings/installations/${LEDGER_INSTALLATION_ID}"

# ─── Step 1.4a: The project repository and the review cases' seeds ─────────────
echo -e "\n==> [Step 1.4a] Checking the project repository and its seeds..."
# The repository the eval install's project review reads (docs/ci-pool-projects.md
# 5.14). Its own script, so a project onboarded before it can get it by hand
# without a re-run of this one (section 8).
"${SCRIPT_DIR}/provision_ci_pool_project_repo.sh" "${PROJECT_ID}" "${GITOPS_REPO}" "${PROJECT_REPO}"

# ─── Step 1.4b: The post-merge sync's repository side ─────────────────────────
echo -e "\n==> [Step 1.4b] Seeding the post-merge fixture and its read-only deploy key..."
# The declaration, the budget and the deploy key's secret (docs/ci-pool-projects.md
# 5.13). A step of its own, after the GitOps repository exists and before Step
# 2.2's fleet apply, which reads the secret on a project the fleet lists.
"${SCRIPT_DIR}/provision_ci_pool_post_merge_sync.sh" "${PROJECT_ID}" "${GITOPS_REPO}"

# ─── Step 1.5: The self-managed forges' pieces ────────────────────────────────
echo -e "\n==> [Step 1.5] Reserving the self-managed forges' zone, addresses, firewall rule and VM identity..."
# The rows' hosts, from the one table (forge_profile in hack/ci-deploy.sh).
eval "$(sed -n 's/^\(EVAL_FORGE_DEFAULT_[A-Z_]*HOST=.*\)$/\1/p' "${REPO_ROOT}/hack/ci-deploy.sh")"
forge_host_for_row() { # ghes -> EVAL_FORGE_DEFAULT_GHES_HOST, gitlab-ce -> EVAL_FORGE_DEFAULT_GITLAB_CE_HOST
  local var
  var="EVAL_FORGE_DEFAULT_$(printf '%s' "$1" | tr '[:lower:]-' '[:upper:]_')_HOST"
  printf '%s' "${!var}"
}
if ! gcloud dns managed-zones describe "${FORGE_DNS_ZONE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud dns managed-zones create "${FORGE_DNS_ZONE}" --dns-name="${FORGE_DNS_NAME}" --visibility=private \
    --networks="${FORGE_NETWORK}" --description="Self-managed eval forges (hack/ci-forge.sh)" --project="${PROJECT_ID}" >/dev/null
fi
for row in ${FORGE_ROWS}; do
  address="forge-${row}"
  host="$(forge_host_for_row "${row}")"
  if ! ip="$(gcloud compute addresses describe "${address}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(address)' 2>/dev/null)"; then
    gcloud compute addresses create "${address}" --region="${REGION}" --subnet="${FORGE_NETWORK}" --purpose=GCE_ENDPOINT \
      --description="The ${row} forge VM's address (hack/ci-forge.sh)" --project="${PROJECT_ID}" >/dev/null
    ip="$(gcloud compute addresses describe "${address}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(address)')"
  fi
  if record="$(gcloud dns record-sets describe "${host}." --zone="${FORGE_DNS_ZONE}" --type=A --project="${PROJECT_ID}" --format='value(rrdatas[0])' 2>/dev/null)"; then
    if [ "${record}" != "${ip}" ]; then
      gcloud dns record-sets update "${host}." --zone="${FORGE_DNS_ZONE}" --type=A --ttl="${FORGE_RECORD_TTL}" --rrdatas="${ip}" --project="${PROJECT_ID}" >/dev/null
    fi
  else
    gcloud dns record-sets create "${host}." --zone="${FORGE_DNS_ZONE}" --type=A --ttl="${FORGE_RECORD_TTL}" --rrdatas="${ip}" --project="${PROJECT_ID}" >/dev/null
  fi
  echo "✓ ${host} -> ${ip} (${address})"
done
if ! gcloud compute firewall-rules describe "${FORGE_FIREWALL_RULE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute firewall-rules create "${FORGE_FIREWALL_RULE}" --network="${FORGE_NETWORK}" --direction=INGRESS --allow="${FORGE_FIREWALL_ALLOWED}" \
    --source-ranges="${FORGE_FIREWALL_SOURCE_RANGES}" --target-tags="${FORGE_NETWORK_TAG}" --project="${PROJECT_ID}" >/dev/null
fi
if ! gcloud compute firewall-rules describe "${FORGE_DENY_RULE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute firewall-rules create "${FORGE_DENY_RULE}" --network="${FORGE_NETWORK}" --direction=INGRESS --action=DENY --rules="${FORGE_DENY_RULES}" \
    --priority="${FORGE_DENY_PRIORITY}" --source-ranges="${FORGE_DENY_SOURCE_RANGES}" --target-tags="${FORGE_NETWORK_TAG}" --project="${PROJECT_ID}" >/dev/null
fi
FORGE_VM_SA="${FORGE_VM_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
if ! gcloud iam service-accounts describe "${FORGE_VM_SA}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${FORGE_VM_SA_ID}" --display-name="kube-agents forge VM" --project="${PROJECT_ID}" >/dev/null
fi
bound=false
bind_failed=false
for attempt in $(seq 1 "${FORGE_VM_BIND_ATTEMPTS}"); do
  if gcloud projects add-iam-policy-binding "${PROJECT_ID}" --member="serviceAccount:${FORGE_VM_SA}" --role="${FORGE_VM_SA_ROLE}" --quiet >/dev/null 2>"${GCLOUD_ERR_FILE}"; then
    bound=true
    break
  fi
  if ! grep -q "${FORGE_VM_BIND_RETRY_PATTERN}" "${GCLOUD_ERR_FILE}"; then
    cat "${GCLOUD_ERR_FILE}" >&2
    bind_failed=true
    break
  fi
  echo "  ⚠ ${FORGE_VM_SA} is not visible to IAM yet (attempt ${attempt}/${FORGE_VM_BIND_ATTEMPTS}); waiting ${FORGE_VM_BIND_DELAY_S}s..."
  sleep "${FORGE_VM_BIND_DELAY_S}"
done
if [ "${bound}" != "true" ]; then
  if [ "${bind_failed}" = "true" ]; then
    echo "FATAL: binding ${FORGE_VM_SA_ROLE} to ${FORGE_VM_SA} failed (above)." >&2
  else
    echo "FATAL: ${FORGE_VM_SA} was still not visible to IAM after ${FORGE_VM_BIND_ATTEMPTS} attempts ($((FORGE_VM_BIND_ATTEMPTS * FORGE_VM_BIND_DELAY_S))s); re-run the script." >&2
  fi
  exit 1
fi
echo "✓ Forge pieces: zone ${FORGE_DNS_ZONE}, firewall rules ${FORGE_FIREWALL_RULE} and ${FORGE_DENY_RULE}, VM identity ${FORGE_VM_SA} (${FORGE_VM_SA_ROLE})"

# ─── Step 1.6: The eval nightlies' Gemini Developer API key ───────────────────
echo -e "\n==> [Step 1.6] Minting the project's Gemini Developer API key..."
# Per project so each leased project gets its own quota window; the same script repairs an already-registered project, which must not be re-provisioned.
# Step 1 already enabled its three APIs (REQUIRED_APIS); the script enables them again, which is a no-op.
"${SCRIPT_DIR}/provision_ci_pool_gemini_key.sh" "${PROJECT_ID}"

# ─── Step 2: Host GKE Cluster & Seeded Fleet ──────────────────────────────────
# One bucket per project, one prefix per stack. Versioning and uniform
# bucket-level access are not optional: this bucket holds the only record of
# what Terraform owns, and an unversioned state bucket has no recovery from a
# truncated write. terraform/examples/full-install/lifecycle.sh sets both when
# it creates the bucket itself -- but only when the bucket is missing, so
# pre-creating it here without them would silently drop both.
STATE_BUCKET="${PROJECT_ID}-tf-state"
if ! gcloud storage buckets describe "gs://${STATE_BUCKET}" >/dev/null 2>&1; then
  echo "Creating remote state bucket gs://${STATE_BUCKET} (versioned, uniform access)..."
  gcloud storage buckets create "gs://${STATE_BUCKET}" \
    --project="${PROJECT_ID}" \
    --location="${REGION}" \
    --uniform-bucket-level-access
  gcloud storage buckets update "gs://${STATE_BUCKET}" --versioning
fi
# The reconciler reads and writes the fleet's state here, beside the host
# cluster's, which carries the install's secrets: list on the bucket (`tofu
# init` lists it, which a grant conditioned on the object name does not cover)
# and objectAdmin under the seeded-fleet/ prefix only. The prefix keeps tofu's
# reads off the other state; the identity's project IAM admin above could
# widen it, so the fence is that only main-only jobs run as this account.
# --condition=None on the unconditioned grant: once the conditioned one below
# exists, gcloud refuses an unconditioned add in non-interactive mode without
# it, and this script is re-run.
gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="${FLEET_RECONCILER_SA}" \
  --role=roles/storage.legacyBucketReader \
  --condition=None \
  --quiet >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="${FLEET_RECONCILER_SA}" \
  --role=roles/storage.objectAdmin \
  --condition="expression=resource.name.startsWith(\"projects/_/buckets/${STATE_BUCKET}/objects/seeded-fleet/\"),title=seeded-fleet-state,description=the seeded fleet state prefix only" \
  --quiet >/dev/null
# The pool install reconciler, the same two grants on the install's prefix:
# its state and the reconcile's marker are under full-install/.
gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="${POOL_INSTALL_RECONCILER_SA}" \
  --role=roles/storage.legacyBucketReader \
  --condition=None \
  --quiet >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="${POOL_INSTALL_RECONCILER_SA}" \
  --role=roles/storage.objectAdmin \
  --condition="expression=resource.name.startsWith(\"projects/_/buckets/${STATE_BUCKET}/objects/full-install/\"),title=full-install-state,description=the install state prefix only" \
  --quiet >/dev/null

if [ "${SKIP_HOST_CLUSTER}" != "true" ]; then
  echo -e "\n==> [Step 2.1] Provisioning Host GKE Cluster (${HOST_CLUSTER_NAME}) with remote state..."
  (
    cd "${REPO_ROOT}/terraform/examples/full-install"

    # terraform.tfvars is the operator's file, and lifecycle.sh reads it through
    # `terraform console` (see its tfvar() helper), so the values cannot be
    # passed as -var-file. Back up whatever is there and put it back on the way
    # out -- including on failure, which is when a clobbered config hurts most.
    TFVARS="terraform.tfvars"
    TFVARS_BACKUP=""
    if [ -f "${TFVARS}" ]; then
      TFVARS_BACKUP="$(mktemp)"
      cp "${TFVARS}" "${TFVARS_BACKUP}"
      echo "  (backed up existing terraform.tfvars; it will be restored)"
    fi
    # shellcheck disable=SC2329  # invoked by the EXIT trap below, not by name
    restore_tfvars() {
      if [ -n "${TFVARS_BACKUP}" ]; then
        mv -f "${TFVARS_BACKUP}" "${TFVARS}"
      else
        rm -f "${TFVARS}"
      fi
    }
    trap restore_tfvars EXIT

    # full-install declares four variables with no default: project_id,
    # cluster_name, location and api_server_key. lifecycle.sh applies with
    # -input=false, so a missing one is a hard "No value for required variable"
    # rather than a prompt. api_server_key is generated the same way
    # hack/ci-deploy.sh generates it when unset (openssl rand -hex 16).
    # model_provider drives more than the chart: at "vertex_ai" the
    # composition's litellm_vertex_iam module creates the gateway's own
    # kubeagents-litellm-gsa, its roles/aiplatform.user grant, and the
    # Workload Identity binding hack/ci-deploy.sh's per-lease helm upgrade
    # relies on. The eval installs moved off the GEMINI_API_KEY path after
    # its fixed paid-tier-3 quota redded every smoke run on 2026-09-02
    # (#1097; diagnosis on #1184). verify_ci_pool_project.py checks the
    # binding, so a project provisioned before this line reports the gap.
    #
    # enable_drift_pubsub provisions the drift detector's input and nothing
    # else: the Log Router sink over the project's GKE clusters, the drift-audit
    # topic, the pull subscription, and subscriber and viewer on that
    # subscription for kubeagents-platform-gsa. It is on here because the eval
    # installs have no other path to it -- hack/ci-deploy.sh is helm over the
    # release this apply created, with no Terraform in the lease, and a case
    # that exercises the detector cannot build its own ingress without becoming
    # the second engine AGENTS.md forbids. Deliberately not enable_drift_detector,
    # which is the consumer: whether a given lease runs the detector is that
    # lease's helm upgrade to decide, and pinning it true here would be
    # overwritten by the next one anyway. This line turns the ingress on for a
    # project this script onboards; it repairs no project already registered,
    # because section 8 of docs/ci-pool-projects.md forbids re-running this
    # script on one. The registered projects were repaired out of band rather
    # than by this line, and section 3 of that page carries the reading and the
    # two mechanisms that did it. verify_ci_pool_project.py's drift_audit_ingress
    # check, in the hourly pool-state scan, is what reports a project this line
    # never reached, or one that lost a piece since.
    #
    # drift_pubsub_topic_publishers is the drift ingress's one departure from what
    # an install provisions, and it is confined to the pool for the reason the
    # variable's own description gives: anything that can publish to this topic
    # can make the detector report a change nobody made, so on a real install
    # the Log Router sink is the only publisher. A drift case has no other way
    # to reach the classifier. It cannot make a real write and wait for the
    # sink -- the export lag is minutes on top of the run's budget, and every
    # identity a bench run can authenticate as is a *.gserviceaccount.com one
    # the classifier is right to drop, so the record would never reach the
    # human tier the case grades. Publishing a synthetic record is what puts
    # Classify itself under test rather than bypassing it.
    #
    # The two runners, same pair and same reason as the project-level grants
    # above: the presubmit and the nightly run the same script, so a project
    # granting one leases fine and dies the first night the other draws it.
    # Topic-scoped, so this is publish on one topic rather than a Pub/Sub role
    # on the project.
    #
    # enable_calendar_mode_advice binds the one-permission
    # compute.advice.calendarMode custom role to kubeagents-platform-gsa beside
    # the read-only set. The nightly's obtainability-window-planning-probe runs
    # `gcloud beta compute advice calendar-mode`, which no viewer role
    # authorizes, so without it the agent under test blocks on the permission
    # and the case fails on a credential rather than on its reasoning (#1833).
    # verify_ci_pool_project.py expects the role, so a project provisioned
    # before this line reports it missing with the section 3 hand repair.
    #
    # The values come from scripts/pool_install_inputs.py, which
    # hack/pool_install_reconcile.py plans a registered project with too, so
    # the two cannot differ; a new pool input is added there. api_server_key
    # is this run's own.
    python3 "${REPO_ROOT}/scripts/pool_install_inputs.py" \
      --project-id "${PROJECT_ID}" \
      --cluster-name "${HOST_CLUSTER_NAME}" \
      --location "${REGION}" > "${TFVARS}"
    printf 'api_server_key = "%s"\n' "$(openssl rand -hex 16)" >> "${TFVARS}"

    KUBE_AGENTS_STATE_BUCKET="${STATE_BUCKET}" \
    KUBE_AGENTS_STATE_PREFIX="full-install/${HOST_CLUSTER_NAME}" \
    ./lifecycle.sh apply -auto-approve
  )
else
  echo -e "\n==> [Step 2.1] Skipping Host GKE Cluster (--skip-host-cluster set)..."
fi

# The one post-apply step Terraform cannot carry (see HOST_OTEL_SCOPE above).
# Outside the --skip-host-cluster branch on purpose: the flag skips the apply,
# and the cluster it keeps still needs the scope, so a first run that died
# after the apply resumes with the flag and still reaches this. That re-run is
# for a project not yet registered with Boskos (docs/ci-pool-projects.md,
# section 8): on a registered one this script is the wrong tool whatever its
# flags, since the rest of it re-applies the fleet and the minter under
# whatever lease is running, and the repair for a host cluster that predates
# this step is this one gcloud command by hand, between leases -- the command
# the verifier's gke/host-otel-scope finding prints. The update is idempotent.
# install.sh warns and goes on when this fails; here it stops the run, under
# set -e: a pool project without the scope passes every lease and exports no
# traces, and the verifier in Step 5 would fail it anyway.
echo -e "\n==> [Step 2.1] Setting the managed OpenTelemetry scope on ${HOST_CLUSTER_NAME}..."
scope_set=false
for attempt in $(seq 1 "${HOST_OTEL_WAIT_ATTEMPTS}"); do
  running="$(gcloud container operations list --project="${PROJECT_ID}" --location="${REGION}" \
    --filter="status!=DONE AND targetLink~'/clusters/${HOST_CLUSTER_NAME}(/|\$)'" --format="value(name,operationType)" 2>/dev/null || true)"
  if [ -n "${running}" ]; then
    echo "  ⏳ ${HOST_CLUSTER_NAME} is running an operation (${running//$'\n'/; }); waiting ${HOST_OTEL_WAIT_DELAY_S}s (${attempt}/${HOST_OTEL_WAIT_ATTEMPTS})..."
    sleep "${HOST_OTEL_WAIT_DELAY_S}"
    continue
  fi
  if gcloud container clusters update "${HOST_CLUSTER_NAME}" \
      --project="${PROJECT_ID}" \
      --location="${REGION}" \
      --managed-otel-scope="${HOST_OTEL_SCOPE}" \
      --quiet 2>"${GCLOUD_ERR_FILE}"; then
    scope_set=true
    break
  fi
  if ! grep -q "${HOST_OTEL_BUSY_PATTERN}" "${GCLOUD_ERR_FILE}"; then
    cat "${GCLOUD_ERR_FILE}" >&2
    break
  fi
  echo "  ⏳ an operation started between the poll and the update; waiting ${HOST_OTEL_WAIT_DELAY_S}s (${attempt}/${HOST_OTEL_WAIT_ATTEMPTS})..."
  sleep "${HOST_OTEL_WAIT_DELAY_S}"
done
if [ "${scope_set}" != "true" ]; then
  echo "FATAL: could not set the managed OpenTelemetry scope on ${HOST_CLUSTER_NAME}: the cluster kept running operations for $((HOST_OTEL_WAIT_ATTEMPTS * HOST_OTEL_WAIT_DELAY_S))s, or the update failed (above)." >&2
  echo "       Re-run with --skip-host-cluster once \`gcloud container operations list --project=${PROJECT_ID} --filter=status!=DONE\` is empty." >&2
  exit 1
fi
echo "✓ Managed OpenTelemetry scope ${HOST_OTEL_SCOPE} set on ${HOST_CLUSTER_NAME}"

if [ "${SKIP_FLEET}" != "true" ]; then
  echo -e "\n==> [Step 2.2] Provisioning Seeded Dirty Fleet (bench/tf/fleet) with remote state..."
  (
    cd "${REPO_ROOT}/bench/tf/fleet"
    tofu init -reconfigure \
      -backend-config="bucket=${STATE_BUCKET}" \
      -backend-config="prefix=seeded-fleet"
    # fleet_reader_token_creators defaults to both runners, the presubmit's and
    # the nightly's, and to the CI health bot, so this apply also grants each of
    # them impersonation on seeded-fleet-reader. Do not pass it with -var; variables.tf says why
    # every apply has to carry the same value.
    # Two applies: the scaled-zero gateway fixture's kubernetes_manifest
    # resources read the Gateway API CRDs at plan time, and those exist only
    # once GKE has created seeded-a with gateway_api_config. The first apply
    # creates that cluster on its own; on a project that has it, it changes
    # nothing. The ComputeClass fixture's kubernetes_manifest (defects-c.tf)
    # reads the ComputeClass CRD the same way, which GKE installs with
    # seeded-c, so the first apply targets that cluster too.
    tofu apply -auto-approve -var="project_id=${PROJECT_ID}" -target=google_container_cluster.seeded_a -target=google_container_cluster.seeded_c
    tofu apply -auto-approve -var="project_id=${PROJECT_ID}"
  )
else
  echo -e "\n==> [Step 2.2] Skipping Seeded Fleet (--skip-fleet set)..."
fi

# The Workload Identity binding that used to sit here is gone for the same
# reason the GSA creation above is: module.kube_agents_iam already declares it,
# with this exact member, and depends_on there orders it after the cluster --
# which is what makes the ${PROJECT_ID}.svc.id.goog pool exist by the time the
# binding runs. GCP creates that pool implicitly with the project's first
# Workload-Identity-enabled cluster; without that edge the binding fires minutes
# early and the apply fails with "Identity Pool does not exist" on any project
# that has never had one.

# ─── Step 3: GitHub Token Minter GCP Resources ────────────────────────────────
echo -e "\n==> [Step 3/5] Provisioning GitHub Token Minter Resources with remote state..."
(
  cd "${REPO_ROOT}/terraform/examples/ci-pool-minter"

  # Removed on the way out even when the apply fails. A stale backend_override.tf
  # is gitignored, so it will not be committed -- but it silently redirects the
  # next hand-driven `terraform init` in this directory at another project's state.
  trap 'rm -f backend_override.tf' EXIT

  cat > backend_override.tf <<EOF
terraform {
  backend "gcs" {
    bucket = "${STATE_BUCKET}"
    prefix = "ci-pool-minter/${PROJECT_ID}"
  }
}
EOF
  terraform init -reconfigure
  terraform apply -auto-approve \
    -var="project_id=${PROJECT_ID}" \
    -var="location=${REGION}" \
    -var="gitops_repo=${GITOPS_REPO}"
)

# ─── Step 4: Import GitHub App Private Key PEM ────────────────────────────────
if [ -n "${PEM_FILE}" ] && [ -n "$(gcloud kms keys versions list \
  --project="${PROJECT_ID}" --location="${REGION}" \
  --keyring="github-token-minter-keyring" --key="github-token-minter-key" \
  --filter="state=ENABLED" --format='value(name)' 2>/dev/null)" ]; then
  echo -e "\n==> [Step 4/5] ✓ github-token-minter-key already has an ENABLED version; skipping import."
  echo "    A lease deploys the key version the project's row of hack/eval/minter-apps.txt"
  echo "    names; if the key does not hold that version, import it by hand"
  echo "    (docs/ci-pool-projects.md 5.2)."
  PEM_FILE=""
  SKIP_PEM_IMPORT=true
fi

if [ -n "${PEM_FILE}" ]; then
  echo -e "\n==> [Step 4/5] Importing GitHub App Private Key into Cloud KMS via Minty..."
  MINTY_DIR="$(mktemp -d)"
  git clone --depth 1 --branch v2.7.1 https://github.com/abcxyz/github-token-minter.git "${MINTY_DIR}"
  (
    cd "${MINTY_DIR}"
    # minty reads Application Default Credentials, and the Google Go client
    # libraries send the ADC's quota_project_id as x-goog-user-project -- so the
    # KMS API-enablement check runs against whatever project the operator's ADC
    # happens to name, not against the one holding the key ring. An operator
    # whose ADC points at a personal project gets "Cloud KMS API has not been
    # used in project <theirs> before or it is disabled", naming a project that
    # appears nowhere in this script and has nothing to do with the failure.
    # GOOGLE_CLOUD_QUOTA_PROJECT overrides it for this call only, rather than
    # asking the operator to repoint their global ADC or -- worse -- to enable
    # KMS on a project that should never have been in the request.
    GOOGLE_CLOUD_QUOTA_PROJECT="${PROJECT_ID}" \
    go run ./cmd/minty tools import-pk \
      -project-id="${PROJECT_ID}" \
      -location="${REGION}" \
      -key-ring="github-token-minter-keyring" \
      -key="github-token-minter-key" \
      -private-key="@${PEM_FILE}"
  ) || {
    rm -rf "${MINTY_DIR}"
    echo "FATAL: minty tools import-pk failed." >&2
    exit 1
  }
  rm -rf "${MINTY_DIR}"
  echo "✓ Successfully imported App PEM into KMS key github-token-minter-key"
elif [ "${SKIP_PEM_IMPORT:-false}" != "true" ]; then
  echo -e "\n==> [Step 4/5] ⚠️ Note: No --pem-file provided."
  echo "Cloud KMS key 'github-token-minter-key' is in PENDING_IMPORT state."
  echo "You MUST run 'minty tools import-pk' to enable the version the project's row of hack/eval/minter-apps.txt names before a lease can deploy the minter."
fi

# The sweep signs the same App's JWT with this project's copy of the key. The
# presubmit's runner is not granted it; it does hold project IAM admin for the
# deploy, so this is where the line is drawn, not a fence GitHub enforces. On
# a project already registered, run this one command by hand rather than the
# script (docs/ci-pool-projects.md, sections 5.5 and 8).
echo "Granting the pull-request sweeper signer rights on github-token-minter-key..."
gcloud kms keys add-iam-policy-binding github-token-minter-key \
  --project="${PROJECT_ID}" --location="${REGION}" \
  --keyring="github-token-minter-keyring" \
  --member="${PULL_SWEEP_SA}" \
  --role=roles/cloudkms.signerVerifier \
  --quiet >/dev/null

# ─── Step 5: Automated Pre-Flight Verification ────────────────────────────────
echo -e "\n==> [Step 5/5] Running Pre-Flight Verification..."
# Exit 2 -- "nothing failed, but something could not be checked" -- is the
# expected outcome of this first run rather than an error: listing an App
# installation's selected repositories needs a token authorized to the App
# itself, and this script does not hold one. Under `set -e` a bare call would
# abort the whole run on that, so the code is captured instead.
VERIFY_RC=0
python3 "${REPO_ROOT}/scripts/verify_ci_pool_project.py" \
  --project-id="${PROJECT_ID}" --location="${REGION}" ${VERIFY_APP_ARGS[@]+"${VERIFY_APP_ARGS[@]}"} || VERIFY_RC=$?

if [ "${VERIFY_RC}" -eq 1 ]; then
  echo -e "\nFATAL: pre-flight verification failed for ${PROJECT_ID}." >&2
  echo "       Do not register it in Boskos until the failures above are cleared." >&2
  exit 1
fi

# Membership is the one unverifiable item a human can settle by reading a page,
# so ask instead of printing homework. Only on exit 2, and only on a terminal:
# a hard failure is not something the prompt can clear, and with no stdin `read`
# sees EOF at once and would silently record an unattended "no".
if [ "${VERIFY_RC}" -eq 2 ] && [ -t 0 ]; then
  echo
  if [ -n "${INST_ID}" ]; then
    echo "Open https://github.com/organizations/gke-agentic/settings/installations/${INST_ID}"
  else
    # Step 1.4 found no installation, so there is no per-installation page to
    # link to. The org list is the one URL that resolves.
    echo "Open https://github.com/organizations/gke-agentic/settings/installations"
  fi
  echo "and check that ${GITOPS_REPO} is listed. To add it: Configure -> Repository"
  echo "access -> leave \"Only select repositories\" selected -> add the repo -> Save."
  echo "Check ${PROJECT_REPO} the same way; the verifier below doesn't read it, so"
  echo "this check is the only one it gets."
  echo "Do not switch to \"All repositories\"; that list is what keeps the App off"
  echo "every other repository in the org."
  # Every `read` is `|| ...`: at EOF it returns nonzero, which under `set -e`
  # would kill the run at the prompt, and an unanswered prompt has to land on
  # "unconfirmed" rather than fall through into asserting the opposite.
  REPO_CONFIRMED=""
  read -r -p "Are both listed? [y/N] " REPO_CONFIRMED || REPO_CONFIRMED=""
  # "No" is a pause, not a dead end -- the operator is at the keyboard and the
  # fix is a browser tab away, so waiting beats ending the run and making them
  # go and find the verifier's re-run invocation. Ctrl-C here is safe: nothing
  # after this point mutates the project.
  case "${REPO_CONFIRMED}" in
    [yY] | [yY][eE][sS]) REPO_CONFIRMED="yes" ;;
    *)
      # Re-ask rather than treating any keypress as the attestation. Bare Enter
      # answered the question it was asking -- the operator confirmed nothing.
      echo "Add it now, then answer again (Ctrl-C to finish later)."
      REPO_CONFIRMED=""
      read -r -p "Are ${GITOPS_REPO} and ${PROJECT_REPO} listed? [y/N] " REPO_CONFIRMED || REPO_CONFIRMED=""
      case "${REPO_CONFIRMED}" in
        [yY] | [yY][eE][sS]) REPO_CONFIRMED="yes" ;;
        *) REPO_CONFIRMED="" ;;
      esac
      ;;
  esac

  if [ "${REPO_CONFIRMED}" = "yes" ]; then
    echo
    VERIFY_RC=0
    python3 "${REPO_ROOT}/scripts/verify_ci_pool_project.py" \
      --project-id="${PROJECT_ID}" --location="${REGION}" ${VERIFY_APP_ARGS[@]+"${VERIFY_APP_ARGS[@]}"} \
      --confirmed-repo-in-app-installation || VERIFY_RC=$?
  fi
fi

echo -e "\n================================================================================"
if [ "${SKIP_FLEET}" != "true" ]; then
  # Conditional because the fleet apply is idempotent: a re-run to clear one
  # amber item replants nothing, and the unconditional wording had the operator
  # push activation dates out over an apply that changed no fixture.
  #
  # No date printed on purpose: a gate date is the newest fleet's age measured
  # against the cost SOP's windows, named in the echo below, and both terms move.
  echo "NOTE: if the fleet apply above created or replaced fixtures, they are now"
  echo "      the newest in the pool. Age-gated scenarios gate on the newest"
  echo "      fleet, so their activation dates just moved pool-wide. The windows"
  echo "      are in"
  echo "      agents/platform/governance/fleet_wide_cost_analysis_sop.md"
  echo "      (§3.4 unattached-disk 30d, §3.7 idle-nodepool 7d); add them to today."
  echo ""
fi
# --location is spelled out even though the verifier defaults to the same
# value, and --app-id when the operator passed one to this script: a hint that
# omits them silently verifies a different App or region than the one just
# provisioned. Without --app-id the verifier reads the project's row, as this
# script did.
reverify_hint() {
  echo "    python3 scripts/verify_ci_pool_project.py --project-id ${PROJECT_ID} \\"
  echo "      ${VERIFY_APP_ARGS[*]:+${VERIFY_APP_ARGS[*]} }--location ${REGION} \\"
  echo "      --confirmed-repo-in-app-installation"
}

# Four arms, because three codes reach here and they mean different things. The
# catch-all is 2 and anything unrecognised; it is the only one that gets the
# "nothing failed" wording, which is a lie on the other two.
if [ "${VERIFY_RC}" -eq 0 ]; then
  echo "🎉 ${PROJECT_ID} is provisioned and verified. Register it in Boskos last."
elif [ "${VERIFY_RC}" -eq 1 ]; then
  # Only from the re-run: the first call's exit 1 already left at the guard
  # above. The installation was confirmed and a check still failed, so this is a
  # real failure rather than something the operator can clear by confirming.
  echo "✗ ${PROJECT_ID} is provisioned, but verification FAILED."
  echo "  Do not register it in Boskos. Clear what the report above lists, then:"
  reverify_hint
  exit 1
elif [ "${VERIFY_RC}" -eq 64 ]; then
  # The verifier's usage code. This script builds that command line, so a bad
  # one is a defect here; the operator has nothing to clear and the project is
  # neither verified nor known to be broken.
  echo "✗ this script called the verifier with a bad command line (exit 64)."
  echo "  ${PROJECT_ID} is provisioned but unverified. Report the argument error"
  echo "  above against scripts/provision_ci_pool_project.sh."
  exit 1
else
  echo "⚠ ${PROJECT_ID} is provisioned, but verification has not gone green."
  echo "  Nothing failed; one or more items could not be checked. Clear them, then:"
  reverify_hint
  echo "  Boskos registration waits on that exiting 0."
fi
echo "================================================================================"
