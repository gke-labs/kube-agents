#!/usr/bin/env bash
# ==============================================================================
# Prow CI Teardown Pipeline Script
# ==============================================================================
# Cleans up what a PR run leaves on the leased project's GKE cluster. Preserves
# static cluster & GCP IAM setup for fast re-use across PR runs. The agent's
# pull requests are swept elsewhere; see below.
#
# First a sweep of what a bench case's stack planted on the host and a killed
# run left behind (hack/ci_sweep_bench_plants.sh: the kinds a stack labels
# managed-by=kube-agents-bench, and the node pools whose resource labels
# carry the pair), which depends on nothing the release owns and runs ahead
# of the uninstall so a planted admission hook cannot refuse the steps after
# it. Then one `helm uninstall` (the release owns every Kubernetes object
# ci-deploy.sh created) plus a CRD delete, since the chart leaves CRDs behind
# by Helm's own design, plus an unconditional label sweep of every
# cluster-scoped and namespaced kind the chart or the operator can create
# *with either part-of label*
# — because a run killed mid-install leaves objects with no Helm release record
# for `helm uninstall` to act on, and Helm then refuses to adopt them on the
# project's next lease (#1006). Step 5 names the kinds the label cannot reach,
# Step 6 deletes the NATS claims among them by name, and Step 7 the shell
# sandbox's.
#
# Step 0 asks Boskos whether the project is still this run's before any of
# it: a run that outlived its lease finds its project free or leased to
# another run, and whatever is installed there is not its to remove (#3129).
#
# One step is conditional. The CRD delete runs when a release record outlives
# Step 2, which needs its CRDs or the next lease can neither uninstall nor
# upgrade over it (#1172). A CRD delete that times out is held by CRs whose
# finalizers no operator is left to clear; Step 3 releases them and deletes
# the CRDs again (#6458). The agent's leftover pull requests are not this
# script's to close: that takes a write credential, and a presubmit runs the
# pull request's own code, so the sweep runs from a periodic that executes only
# main (hack/ci_sweep_agent_pulls.py, #1755). Project-level plants of killed
# bench runs (clusters, instances, load-balancing objects, security policies,
# routers, network peerings, networks, subnets, addresses, alert policies) are swept
# out-of-band by hack/ci_sweep_compute_plants.py (#2552, #3797).
# ==============================================================================

set -uo pipefail

# The release ci-deploy.sh installs; Step 2 uninstalls it and, when that
# fails, falls back on deleting its record Secrets by the label pair Helm
# stamps on every record it writes (`owner=helm` plus `name=<release>`) —
# selecting every revision's record of this release and nothing else in the
# namespace (#1172).
readonly HELM_RELEASE_NAME="kube-agents"
readonly HELM_RELEASE_SECRET_SELECTOR="owner=helm,name=${HELM_RELEASE_NAME}"
# Bounds the uninstall's --wait; generous because the chart's pre-delete hook
# waits for the operator to clear the PlatformAgent finalizer.
readonly RELEASE_UNINSTALL_TIMEOUT="10m"
# What a healthy revision looks like in `helm history -o json` (the encoder
# emits compact `"status":"deployed"`; the pattern tolerates spacing so a
# Helm formatting change cannot silently blind the fallback's check), and the
# name prefix `kubectl delete -o name` prints per deleted Secret.
readonly HELM_DEPLOYED_STATUS_RE='"status"[[:space:]]*:[[:space:]]*"deployed"'
readonly SECRET_NAME_PREFIX_RE='^secret/'
# The chart's CRDs, and a bound on waiting for them to go. `kubectl delete`
# defaults to waiting forever, and deleting a CRD blocks on
# customresourcecleanup.apiextensions.k8s.io until every CR of that kind is
# gone — which a PlatformAgent finalizer no live operator can clear never is,
# until Step 3 releases it below.
# Unbounded, that hangs teardown until Prow's job timeout and Steps 4 to 6
# never run, leaving exactly the orphans they exist to sweep. Five minutes is
# well clear of the 206s a healthy-but-slow delete has been observed to take.
readonly CHART_CRD_DIR="charts/kube-agents/crds/"
readonly CRD_DELETE_TIMEOUT="5m"
# What Step 3 does when that delete times out (#6458, #3764). The CRs
# holding it carry finalizers only the operator clears, and the operator is
# gone by then: Step 2 removed it, after the chart's pre-delete hook gave up
# waiting on the same finalizers. Left so, the CRDs sat Terminating under the
# next lease's install, which the API server refuses to create CRs into. So
# Step 3 lists the CRs of every kind the chart's crds/ declare, releases
# their finalizers with this patch, deletes them, and deletes the CRDs again.
# The release skips the operator's own deletion cleanup, which Steps 4 to 6
# sweep by label and name (the A2A callout ClusterRoleBinding under its own
# label, below), bar the profile namespace's objects, which go with that
# chart-owned namespace on the uninstall path; it runs only after the
# timed-out delete gave a live operator its chance. The columns read each CR's namespace and name;
# every chart CRD is Namespaced (tests/test_ci_teardown_release_record.py
# pins it, so a cluster-scoped one fails there and not here).
readonly CR_FINALIZERS_RELEASE_PATCH='{"metadata":{"finalizers":null}}'
readonly CRD_RESOURCE_NAME_PREFIX='customresourcedefinition.apiextensions.k8s.io/'
readonly CR_NAMESPACE_NAME_COLUMNS='NS:.metadata.namespace,NAME:.metadata.name'
# The bench plant sweep Step 1 runs, relative to the checkout like
# CHART_CRD_DIR. The override exists for the lifted-step tests, which run the
# steps under stub kubectl and helm on the developer's PATH: pointed at a
# recording stub, the real script never reaches a real gcloud from a test.
readonly BENCH_PLANT_SWEEP_SCRIPT="${CI_TEARDOWN_BENCH_SWEEP_SCRIPT:-hack/ci_sweep_bench_plants.sh}"

# Exit nonzero when any step failed; default off so the Prow wrapper still
# reaches its Boskos release — the honest signal is the ✗ lines and the final
# summary. `readonly VAR="${VAR:-default}"` throughout this block: env still
# overrides, and the step tests lift `readonly ` head lines along.
readonly CI_TEARDOWN_STRICT="${CI_TEARDOWN_STRICT:-0}"

# Bounds for the sweep deletes in Steps 4 to 6 (Steps 2 and 3 carry their
# own budgets above). --timeout bounds the wait-for-deletion phase; the
# request timeout bounds each API call, the phase an unreachable control
# plane hangs — where the 2026-09-01 incident spent 546s.
readonly SWEEP_DELETE_TIMEOUT="${CI_TEARDOWN_SWEEP_TIMEOUT:-60s}"
readonly KUBECTL_REQUEST_TIMEOUT="${CI_TEARDOWN_KUBECTL_REQUEST_TIMEOUT:-30s}"
# Step 6: the claims the NATS StatefulSet's volumeClaimTemplates materialise
# under mode: next, <template>-<statefulset>-<ordinal>. The template name is
# a2aNATSDataClaim and the StatefulSet's a2aNATSName in
# k8s-operator/internal/controller/platformagent_a2a_manifests.go, for the CR
# name ci-deploy.sh installs (PLATFORM_AGENT_CR_NAME). Matched whole with an
# ordinal, so no other claim can match; the same name handleDeletion reaps.
readonly NATS_CLAIM_NAME_RE='^persistentvolumeclaim/data-platform-agent-a2a-nats-[0-9]+$'
# Step 7: the shell sandbox StatefulSet's two claims, <template>-<statefulset>-<ordinal>
# with the templates shellSandboxDataVolume and shellSandboxSshdVolume and the
# StatefulSet shellSandboxName (k8s-operator/internal/controller/shell_sandbox_manifests.go),
# for the same CR name. Matched whole, so no other claim can match.
readonly SHELL_CLAIM_NAME_RE='^persistentvolumeclaim/(data|sshd)-platform-agent-shell-[0-9]+$'
# Step 4's second selector: the A2A stack's objects carry part-of=a2a-next
# (a2aLabels in platformagent_a2a_manifests.go), not the part-of the first
# sweep selects. Its namespaced objects in the agent's namespace go with the
# PlatformAgent through owner GC and Step 6, and the ones in the profile
# namespace with that chart-owned namespace; the one cluster-scoped object
# the operator builds under
# that label, the auth callout's ClusterRoleBinding
# (kubeagents:a2a-callout-tokenreview:<namespace>:<name>, a grant of
# tokenreviews/create and subjectaccessreviews/create to a ServiceAccount name),
# carries no owner reference and is reaped by handleDeletion alone, which a
# CR released in Step 3, or a run killed mid-install, never runs. Left, it is
# a standing grant on the pool project between leases (#6458).
readonly A2A_SWEEP_SELECTOR="app.kubernetes.io/part-of=a2a-next"

# Endpoint and owner convention the Prow wrapper leases with
# (BOSKOS_OWNER="${JOB_NAME}-${BUILD_ID}", oss-test-infra
# prow/prowjobs/gke-labs/kube-agents/*.yaml), so the heartbeat below arms
# itself with no wrapper change. If the convention ever changes, every beat
# is a 401 and Step 0 refuses every teardown; the convention is what to fix.
readonly PROW_BOSKOS_DEFAULT_HOST="http://boskos.boskos.svc.cluster.local"
# Step 0: how long to wait for a definitive answer from the heartbeat, and the
# two answers that are one. A 200 proves the lease is still this run's; a 401
# is ranch's OwnerNotMatch, the lease is not. Anything else (000 when the curl
# times out, a 5xx while Boskos restarts) is asked again at the next beat.
# Without an answer a Prow teardown refuses, because a wrong proceed costs
# another run's install. The budget outlasts the wrapper's own heartbeat
# (`boskosctl heartbeat --period=30s --retries=8` exits after nine failed
# beats in a row, about 270 s, and the wrapper then stops the job), so on the
# opening sweep, where that heartbeat is running, Boskos either answers or the
# job is stopped: the sweep never skips silently and leaves a killed
# predecessor's objects for the deploy. At the ceiling the wrapper's heartbeat
# is already stopped and a refusal leaves this run's objects for the next
# job's opening sweep.
readonly LEASE_CHECK_WAIT_SECONDS="${CI_TEARDOWN_LEASE_CHECK_WAIT_SECONDS:-330}"
readonly BOSKOS_OWNED_HTTP="200"
readonly BOSKOS_OWNER_MISMATCH_HTTP="401"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}" || exit 1

# 1. Target Cluster Context
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/ci-env.sh"
ensure_helm

echo "=== Target Cluster Context ==="
echo "Project:   $PROJECT_ID"
echo "Cluster:   $CLUSTER_NAME"
echo "Location:  $REGION"
echo "Namespace: $NAMESPACE"

# Authenticates kubectl to target GKE cluster
get_cluster_credentials "$CLUSTER_NAME" "$REGION" "$PROJECT_ID" || {
  echo "ERROR: Failed to authenticate to GKE cluster ${CLUSTER_NAME} in project ${PROJECT_ID}! Aborting teardown for safety."
  exit 1
}

# Safety check: Verify active kubectl context matches target cluster and project before running teardown steps
CURRENT_CTX="$(kubectl config current-context 2>/dev/null || echo "")"
EXPECTED_CTX="gke_${PROJECT_ID}_${REGION}_${CLUSTER_NAME}"
if [[ "$CURRENT_CTX" != "$EXPECTED_CTX" ]]; then
  echo "ERROR: Active kubectl context ('${CURRENT_CTX}') does not match expected context ('${EXPECTED_CTX}')! Aborting teardown for safety."
  exit 1
fi

# The Prow wrapper kills its boskosctl heartbeat BEFORE invoking this script
# (so an orphaned heartbeat cannot 401-spam a released resource), which left
# every teardown lease-blind against Boskos's ~5m reaper: on 2026-09-01 a
# 546s CRD delete outlived the window, the pool re-leased the project
# mid-teardown, and the final release got 401 OwnerNotMatch. The daemon
# below heartbeats for exactly this script's lifetime; the EXIT trap kills
# it before the wrapper's release, so the orphan problem cannot come back.
# Outside Prow (no JOB_NAME/BUILD_ID) nothing is derived and the daemon
# disables itself with one line; explicit BOSKOS_* env overrides everything.
if [ -n "${JOB_NAME:-}" ] && [ -n "${BUILD_ID:-}" ]; then
  export BOSKOS_HOST="${BOSKOS_HOST:-${PROW_BOSKOS_DEFAULT_HOST}}"
  export BOSKOS_RESOURCE_NAME="${BOSKOS_RESOURCE_NAME:-${PROJECT_ID}}"
  export BOSKOS_OWNER_NAME="${BOSKOS_OWNER_NAME:-${JOB_NAME}-${BUILD_ID}}"
fi
BEAT_CODES_DIR="$(mktemp -d)"
export BOSKOS_HEARTBEAT_CODES_FILE="${BEAT_CODES_DIR}/beat-codes"
"${SCRIPT_DIR}/boskos_heartbeat.sh" &
HEARTBEAT_PID=$!
trap 'kill "${HEARTBEAT_PID}" 2>/dev/null || true; rm -rf "${BEAT_CODES_DIR}"' EXIT

# Step 0: is the project still this run's? The daemon's beats say. On
# 2026-10-15 four runs held six hours in their image build outlived the
# wrapper heartbeat's default 5h timeout; Boskos's reaper freed their
# projects, other runs leased two of them and installed, and at the ceiling
# the dead runs' teardowns heartbeated 401, logged "continuing", and
# uninstalled the new tenants' releases, CRDs and volumes (#3129). A 401 here
# is that signal: the project is free or another run's now, and the next
# tenant's own opening sweep takes whatever this run left. Only the daemon's
# answers are read; nothing here is a second Boskos client.
LEASE_ANSWER=""
LEASE_CODES_SEEN=""
for ((tick = 0; tick < LEASE_CHECK_WAIT_SECONDS; tick++)); do
  LEASE_CODES_SEEN=""
  if [ -s "${BOSKOS_HEARTBEAT_CODES_FILE}" ]; then
    while read -r code; do
      LEASE_CODES_SEEN="${LEASE_CODES_SEEN}${LEASE_CODES_SEEN:+ }${code}"
      if [ "${code}" = "${BOSKOS_OWNED_HTTP}" ] || [ "${code}" = "${BOSKOS_OWNER_MISMATCH_HTTP}" ]; then
        LEASE_ANSWER="${code}"
        break
      fi
    done <"${BOSKOS_HEARTBEAT_CODES_FILE}"
  fi
  [ -n "${LEASE_ANSWER}" ] && break
  # A daemon that exited without a beat was disabled (outside Prow, where
  # there is no lease to check): run the teardown as before.
  if ! kill -0 "${HEARTBEAT_PID}" 2>/dev/null && [ -z "${LEASE_CODES_SEEN}" ]; then
    LEASE_ANSWER="disabled"
    break
  fi
  sleep 1
done
if [ "${LEASE_ANSWER}" = "${BOSKOS_OWNER_MISMATCH_HTTP}" ]; then
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Teardown skipped: Boskos answered ${LEASE_ANSWER} (owner mismatch; beats: ${LEASE_CODES_SEEN}), so ${PROJECT_ID} is no longer this run's lease (free, or leased to another run) and whatever is installed there is not this run's to remove (#3129) ==="
  exit 0
fi
if [ -z "${LEASE_ANSWER}" ]; then
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Teardown skipped: Boskos gave no definitive answer on ${PROJECT_ID} within ${LEASE_CHECK_WAIT_SECONDS}s (beats: ${LEASE_CODES_SEEN:-none}); refusing rather than risk removing another run's install; what is left here waits for the next opening sweep (#3129) ==="
  exit 0
fi

START_TIME=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Cleaning Up GKE Resources ==="

# Truthful step accounting: every step still runs on every path (no step may
# stop the sweep of the ones after it), but a failed step now prints ✗ and is
# counted instead of being masked by an unconditional ✓. Defined below
# START_TIME on purpose: the step tests lift the file from that line, and the
# lifted steps call this function.
FAILED_STEPS=0
FAILED_STEP_NAMES=""
finish_step() { # <name> <exit-status>
  if [ "$2" -eq 0 ]; then
    echo "✓ $1 finished in $((SECONDS - STEP_START))s"
  else
    echo "✗ $1 FAILED (status $2) after $((SECONDS - STEP_START))s; continuing"
    FAILED_STEPS=$((FAILED_STEPS + 1))
    FAILED_STEP_NAMES="${FAILED_STEP_NAMES}${FAILED_STEP_NAMES:+, }$1"
  fi
}

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 1: Sweeping bench plants ==="
# What a bench case's stack planted on the host cluster and a killed run left
# behind: webhook configurations, node readiness rules, compute classes,
# custom resource definitions and node pools labelled
# managed-by=kube-agents-bench (bench/README.md,
# "Validated Capabilities suite", fixture rule 8). A run killed between its stack's
# apply and destroy runs no destroy; a leftover class or hook is read by the
# next lease's audits and a leftover pool bills. First, because nothing here
# belongs to the release and a planted admission hook must not refuse the
# deletes after it. The script is dry-run by default; --delete acts. Its exit
# is 1 when a leg failed after every leg ran, which finish_step counts. Not
# the namespaces a stack plants: each stack's own pre-clear removes its
# leftover by name, and a namespace leg would reach every nightly stack. A
# planted CRD's delete does remove the objects of its kind in those
# namespaces, which is what an audit of the next lease would read.
BENCH_SWEEP_STATUS=0
"${BENCH_PLANT_SWEEP_SCRIPT}" --project "${PROJECT_ID}" --cluster "${CLUSTER_NAME}" \
  --location "${REGION}" --delete || BENCH_SWEEP_STATUS=$?
finish_step "Bench plant sweep" "${BENCH_SWEEP_STATUS}"

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 2: Uninstalling the kube-agents release ==="
# The chart's pre-delete hook removes the PlatformAgent CR and waits for the
# operator to clear its finalizer, so one uninstall replaces the old
# per-step teardown scripts (09 LiteLLM, 08 CR, 07 secrets, 03 operator).
#
# When the uninstall fails and no revision is deployed, fall back to
# deleting the release-record Secrets directly (#1172). Teardown never
# deletes the namespace, so a no-deployed-revision record that survives here
# greets the project's next lease as `UPGRADE FAILED: "kube-agents" has no
# deployed releases` at ci-deploy.sh's `helm upgrade --install` — and the
# poisoned run's own teardown cannot remove it either, so the state is
# self-sustaining until something drops the record. The sweeps in Steps 4 and
# 5 already handle the objects the release owned, so this strands nothing a
# failed uninstall was not going to strand anyway.
#
# The deployed-revision gate is what makes the fallback safe on a *healthy*
# release whose uninstall failed transiently (pre-delete hook stuck, --wait
# past the timeout): its record is exactly what lets the next lease take the
# clean upgrade path over the surviving objects, so it stays. With no
# deployed revision the record is pure poison, and a probe that itself
# fails loses nothing — the delete is --ignore-not-found against a record
# that, if it exists at all, is already unusable. Same discipline as the
# rest of the file: nothing here may change the teardown's exit code, and
# the fallback logs what it deleted so a red run's artifacts show the heal
# happened.
#
# --debug because Helm hands deleteRelease's real errors to cfg.Log
# (pkg/action/uninstall.go), which drops them without it, and returns only
# `failed to delete release: <name>`. That line was all CI recorded for the
# 25 hours #1172 went unnoticed.
# --ignore-not-found: the wrapper also runs this script at job start to sweep
# a hard-killed predecessor, where no release exists and that is not a failure.
UNINSTALL_STATUS=0
if ! helm uninstall "${HELM_RELEASE_NAME}" -n "${NAMESPACE}" --wait --timeout "${RELEASE_UNINSTALL_TIMEOUT}" --debug --ignore-not-found; then
  UNINSTALL_STATUS=1
  if RELEASE_HISTORY_JSON="$(helm history "${HELM_RELEASE_NAME}" -n "${NAMESPACE}" -o json 2>/dev/null)" \
    && grep -Eq "${HELM_DEPLOYED_STATUS_RE}" <<<"${RELEASE_HISTORY_JSON}"; then
    echo "WARNING: helm uninstall failed with a deployed revision still recorded; leaving the release record for the next lease to upgrade over (#1172)"
  else
    echo "WARNING: helm uninstall failed with no deployed revision; removing any release record left behind so the next lease starts clean (#1172)"
    RECORD_SECRETS_DELETED="$(kubectl delete secret -n "${NAMESPACE}" \
      -l "${HELM_RELEASE_SECRET_SELECTOR}" --ignore-not-found -o name)" || true
    RECORD_SECRETS_COUNT="$(printf '%s\n' "${RECORD_SECRETS_DELETED}" | grep -c "${SECRET_NAME_PREFIX_RE}")" || true
    echo "${RECORD_SECRETS_DELETED}"
    echo "✓ Release-record fallback deleted ${RECORD_SECRETS_COUNT} Helm record Secret(s)"
  fi
fi
finish_step "Release uninstall" "${UNINSTALL_STATUS}"

# Step 3's orphan release (#6458): the CRs holding a timed-out CRD delete, of
# every kind the chart's crds/ declare, read from the files so a CRD added to
# the chart is covered with no list here to drift. Reads and patches are
# allowed on a Terminating CRD; only creates are refused. The patch first, so
# a CR the CRD's cleanup already marked for deletion goes at once; then a
# delete for one it has not reached (--wait=false: with no finalizers left it
# goes on its own). Counts the CRs released for the step's log line. kubectl
# reports its own failures and none is fatal, under the file's exit-code rule.
ORPHANED_CRS_RELEASED=0
release_orphaned_crs() {
  local crd resource ns name
  while IFS= read -r crd; do
    resource="${crd#"${CRD_RESOURCE_NAME_PREFIX}"}"
    while read -r ns name; do
      [ -n "${name}" ] || continue
      if kubectl patch "${resource}" -n "${ns}" "${name}" --type=merge \
        -p "${CR_FINALIZERS_RELEASE_PATCH}" --request-timeout="${KUBECTL_REQUEST_TIMEOUT}"; then
        ORPHANED_CRS_RELEASED=$((ORPHANED_CRS_RELEASED + 1))
      fi
      kubectl delete "${resource}" -n "${ns}" "${name}" --ignore-not-found --wait=false \
        --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" || true
    done < <(kubectl get "${resource}" --all-namespaces --no-headers \
      -o custom-columns="${CR_NAMESPACE_NAME_COLUMNS}" \
      --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" || true)
  done < <(kubectl get -f "${CHART_CRD_DIR}" --ignore-not-found -o name \
    --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" || true)
}

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 3: Deleting CRDs ==="
# Helm leaves crds/ objects behind by design; a PR evaluation cluster should
# not accumulate them. Only when no release record survived Step 2, though.
# Both of Helm's routes over a surviving record need the CRDs: `uninstall`
# resolves a REST mapping for every object in the stored manifest, which
# contains a PlatformAgent, and `upgrade` never reinstalls crds/. Delete them
# under a record and the next lease can do neither — #1172, where every re-run
# deleted the CRDs again and re-armed the trap. No record means the next lease
# is a fresh install, which reinstalls crds/ itself, so #1006's case (CRDs from
# a run killed mid-install) is still swept. Unreadable counts as "may survive":
# keeping a CRD costs one lease's tidiness, deleting one costs the project.
CRD_STEP_RESULT="deleted"
# 0 for the outcomes the design intends (deleted, deleted after releasing
# the CRs that held the first delete, or kept on purpose under a surviving
# record); 1 for the ones it does not (a delete that fails or times out even
# after the release, an unreadable record probe), so finish_step counts them into the
# summary. A release is traced by its WARNING line and the step's result
# text, not by the count: the CRDs are gone and the next lease installs, and
# a ✗ would read as a teardown that left them. What the operator's own
# deletion handler would have reaped, Steps 4 and 6 sweep.
CRD_STEP_STATUS=0
PROBE_ERROR_LOG="$(mktemp)"
if RELEASE_RECORD_NAMES="$(kubectl get secret -n "${NAMESPACE}" \
  -l "${HELM_RELEASE_SECRET_SELECTOR}" -o name 2>"${PROBE_ERROR_LOG}")"; then
  if [ -n "${RELEASE_RECORD_NAMES}" ]; then
    echo "WARNING: a ${HELM_RELEASE_NAME} release record survived Step 2; keeping the CRDs so the next lease's Helm can read its own manifest (#1172)"
    CRD_STEP_RESULT="skipped, release record survived Step 2"
  elif kubectl delete -f "${CHART_CRD_DIR}" --ignore-not-found --timeout "${CRD_DELETE_TIMEOUT}" \
    --request-timeout="${KUBECTL_REQUEST_TIMEOUT}"; then
    CRD_STEP_RESULT="deleted"
  else
    # A delete that does not finish is held by CRs whose finalizers nothing
    # will clear now the operator is gone (#6458, #3764): release them and
    # delete again. Bounded rather than hung either way: should the second
    # delete time out too, the CRDs are left Terminating, which the next
    # lease's deploy refuses to install into (hack/ci-deploy.sh 5b′), but
    # Steps 4 to 6 run and the log says which happened.
    echo "WARNING: the CRD delete did not finish within ${CRD_DELETE_TIMEOUT}; releasing the finalizers of the CRs holding it, which no operator is left to clear (#6458)"
    release_orphaned_crs
    echo "Released ${ORPHANED_CRS_RELEASED} orphaned CR(s); deleting the CRDs again"
    if kubectl delete -f "${CHART_CRD_DIR}" --ignore-not-found --timeout "${CRD_DELETE_TIMEOUT}" \
      --request-timeout="${KUBECTL_REQUEST_TIMEOUT}"; then
      CRD_STEP_RESULT="deleted after releasing ${ORPHANED_CRS_RELEASED} orphaned CR(s)"
    else
      echo "WARNING: the CRD delete did not finish within ${CRD_DELETE_TIMEOUT} after releasing ${ORPHANED_CRS_RELEASED} orphaned CR(s); continuing so the sweeps still run (#1172)"
      CRD_STEP_RESULT="delete timed out or failed after ${CRD_DELETE_TIMEOUT}, ${ORPHANED_CRS_RELEASED} orphaned CR(s) released"
      CRD_STEP_STATUS=1
    fi
  fi
else
  # The reason matters and used to go to /dev/null: a missing namespace is a
  # knowably-empty read, an RBAC or API-server failure is not, and the branch
  # below treats them alike.
  echo "WARNING: could not read the ${HELM_RELEASE_NAME} release records; keeping the CRDs (#1172). kubectl said: $(tr '\n' ' ' <"${PROBE_ERROR_LOG}")"
  CRD_STEP_RESULT="skipped, release records unreadable"
  CRD_STEP_STATUS=1
fi
rm -f "${PROBE_ERROR_LOG}"
finish_step "CRD step (${CRD_STEP_RESULT})" "${CRD_STEP_STATUS}"

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 4: Sweeping cluster-scoped kube-agents resources ==="
# Belt-and-braces sweep, independent of Helm release state (#1006). A run
# killed mid-install or mid-teardown can leave cluster-scoped objects behind
# with no release record for Step 2's `helm uninstall` to act on, and Helm
# then refuses to adopt them on the project's next lease ("invalid ownership
# metadata"), failing every subsequent PR that Boskos hands this project.
# Namespace deletion never catches these: they are cluster-scoped by
# construction.
#
# The kinds below are the full audit of what the chart renders
# (agent-rbac-admission-policy.yaml, operator-rbac.yaml, operator-webhooks.yaml)
# and what the operator applies at reconcile time (reconcileRBAC and the
# credential-broker TokenReview pair in platformagent_controller.go). All of
# them carry app.kubernetes.io/part-of=kube-agents — the label contract in
# docs/site/src/content/docs/reference/resource-labels.md — except the CRDs,
# which Step 3 already deletes by file because Helm's crds/ convention installs
# them unlabelled, and the A2A callout's ClusterRoleBinding, which carries
# part-of=a2a-next and gets its own sweep below.
#
# One kind per call, failures counted but never fatal: an API group missing
# from this cluster (ValidatingAdmissionPolicy needs 1.30+) or one flaky
# delete must not stop the sweep of the kinds that do exist. This block must
# stay reachable on every path through the script — steps before it end in
# `|| true`, run as `if` conditions, or feed finish_step, and there is no
# `set -e`; the only early exits are the two must-not-delete-the-wrong-cluster
# guards and Step 0's not-our-lease refusal above. A failed kind is real, though: on 2026-09-01 the VAP delete
# was skipped because API discovery failed against a down control plane, and
# the old unconditional ✓ hid it.
SWEEP_SELECTOR="app.kubernetes.io/part-of=kube-agents"
SWEEP_KINDS=(
  validatingadmissionpolicies.admissionregistration.k8s.io
  validatingadmissionpolicybindings.admissionregistration.k8s.io
  mutatingwebhookconfigurations.admissionregistration.k8s.io
  validatingwebhookconfigurations.admissionregistration.k8s.io
  clusterroles.rbac.authorization.k8s.io
  clusterrolebindings.rbac.authorization.k8s.io
)
# The kinds swept under A2A_SWEEP_SELECTOR: the callout ClusterRoleBinding is
# the only cluster-scoped object the operator builds with that label.
A2A_SWEEP_KINDS=(
  clusterrolebindings.rbac.authorization.k8s.io
)
# A kind whose API group this cluster does not serve ("doesn't have a
# resource type") is counted absent, not failed: VAP needs 1.30+, the
# cert-manager and managed-collection groups exist only where those are
# installed, and a permanent ✗ on healthy clusters would teach readers to
# ignore the one that matters. Any other error is a real failure.
sweep_kinds() { # <label> <namespace-or-""> <selector> <kind...>
  local label="$1" ns="$2" selector="$3" failed=0 absent=0 total=0 out
  shift 3
  for kind in "$@"; do
    total=$((total + 1))
    # shellcheck disable=SC2086
    if out="$(kubectl delete "${kind}" ${ns:+-n "${ns}"} -l "${selector}" \
      --ignore-not-found --timeout="${SWEEP_DELETE_TIMEOUT}" \
      --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" 2>&1)"; then
      echo "${out}"
    else
      echo "${out}"
      if grep -q "doesn't have a resource type" <<<"${out}"; then
        absent=$((absent + 1))
      else
        failed=$((failed + 1))
      fi
    fi
  done
  finish_step "${label} (${failed}/${total} kinds failed, ${absent} absent)" "${failed}"
}

sweep_kinds "Cluster-scoped sweep" "" "${SWEEP_SELECTOR}" "${SWEEP_KINDS[@]}"
# The same sweep under the A2A stack's label, for the callout
# ClusterRoleBinding (A2A_SWEEP_SELECTOR above); its own step line, so the
# first sweep's count still reads as the #1006 audit, and its own clock.
STEP_START=$SECONDS
sweep_kinds "Cluster-scoped A2A sweep" "" "${A2A_SWEEP_SELECTOR}" "${A2A_SWEEP_KINDS[@]}"

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 5: Sweeping namespaced kube-agents resources ==="
# The same sweep, one scope down, for the same reason: once the release stops
# accounting for a namespaced object, nothing else deletes it. Teardown never
# deletes the kubeagents-system namespace, and the operator's children are
# reaped by owner-reference GC, which stops resolving owners as soon as Step 3
# removes the PlatformAgent CRD.
#
# Same selector as Step 4's first sweep: every object the operator creates is stamped with
# app.kubernetes.io/part-of=kube-agents — through applyManaged, or, on the two
# paths that bypass it, through withCommonLabels on the PVC and commonLabels
# handed to ReconcileServiceAccount. Helm's release records are Secrets
# labelled owner=helm carrying none of the chart's labels, so this sweep cannot
# delete one; whether a record survives stays Step 2's decision. The chart's
# own CRs are absent for the same reason: on the delete path Step 3 takes them
# with their CRDs, and on the keep path they are what the next lease upgrades
# over.
#
# The claims the operator creates itself are labelled and swept; the ones it
# materialises from a StatefulSet's volumeClaimTemplates are not, because that
# ObjectMeta carries a name and nothing else. That is hindsight's claim and any
# RWO custom storage, and deleting the StatefulSet leaves them behind — no
# selector reaches either. The NATS bus (mode: next) is labelled, but with
# part-of=a2a-next, so this selector misses its StatefulSet and its claims;
# Step 6 deletes the claims.
# PVCs sweep last so the workloads releasing them are already deleted, or
# kubernetes.io/pvc-protection holds the delete open.
SWEEP_NAMESPACED_KINDS=(
  deployments.apps
  statefulsets.apps
  jobs.batch
  services
  configmaps
  secrets
  serviceaccounts
  roles.rbac.authorization.k8s.io
  rolebindings.rbac.authorization.k8s.io
  networkpolicies.networking.k8s.io
  poddisruptionbudgets.policy
  podmonitorings.monitoring.googleapis.com
  certificates.cert-manager.io
  issuers.cert-manager.io
  persistentvolumeclaims
)
sweep_kinds "Namespaced sweep" "${NAMESPACE}" "${SWEEP_SELECTOR}" "${SWEEP_NAMESPACED_KINDS[@]}"

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 6: Deleting the NATS JetStream claims ==="
# A leftover claim's zonal disk pins its NATS server to one zone, and the next
# mode: next install's topology spread can rule that zone out, so the server
# never schedules and the deploy fails before any case runs (#5658). The
# operator's handleDeletion reaps them with the CR, but only while the
# operator is alive to run it, and the StatefulSet keeps them on deletion
# (WhenDeleted: Retain). Matched by the exact names handleDeletion uses rather
# than by part-of=a2a-next, which also selects the bus's other objects. The
# StatefulSet is usually gone by now (owner GC after Step 2 or 3 removes the
# CR), but not when the CR is stuck on its finalizer; either way the delete
# does not wait: a claim its pod still holds (kubernetes.io/pvc-protection)
# goes once the pod does, and the install is being torn down regardless.
# Failures are counted like the sweeps' and never fatal.
nats_claims_failed=0
nats_claims_total=0
if nats_claims_out="$(kubectl get persistentvolumeclaims -n "${NAMESPACE}" -o name \
  --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" 2>&1)"; then
  while IFS= read -r claim; do
    nats_claims_total=$((nats_claims_total + 1))
    if ! kubectl delete -n "${NAMESPACE}" "${claim}" --ignore-not-found --wait=false \
      --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" 2>&1; then
      nats_claims_failed=$((nats_claims_failed + 1))
    fi
  done < <(grep -E "${NATS_CLAIM_NAME_RE}" <<<"${nats_claims_out}" || true)
else
  echo "${nats_claims_out}"
  nats_claims_failed=1
fi
finish_step "NATS claim delete (${nats_claims_failed} failed of ${nats_claims_total} found)" "${nats_claims_failed}"

STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Step 7: Deleting the shell sandbox claims ==="
# The shell sandbox's StatefulSet also keeps its claims on deletion
# (WhenDeleted: Retain), and nothing reaps them, not even handleDeletion. The
# data claim holds the sandbox's /opt/data (its scratch, mirrored state, and
# what the last lease's runs wrote there), and the sshd claim holds its host
# keys. Left, they hand the next lease's sandbox the last lease's files, so its
# runs are not independent of an earlier lease's (#1730). Deleted by name like
# Step 6's, for the same reasons: their templates carry no instance label, and
# the delete does not wait on a pod that still holds them. Failures are counted
# like the sweeps' and never fatal.
shell_claims_failed=0
shell_claims_total=0
if shell_claims_out="$(kubectl get persistentvolumeclaims -n "${NAMESPACE}" -o name \
  --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" 2>&1)"; then
  while IFS= read -r claim; do
    shell_claims_total=$((shell_claims_total + 1))
    if ! kubectl delete -n "${NAMESPACE}" "${claim}" --ignore-not-found --wait=false \
      --request-timeout="${KUBECTL_REQUEST_TIMEOUT}" 2>&1; then
      shell_claims_failed=$((shell_claims_failed + 1))
    fi
  done < <(grep -E "${SHELL_CLAIM_NAME_RE}" <<<"${shell_claims_out}" || true)
else
  echo "${shell_claims_out}"
  shell_claims_failed=1
fi
finish_step "Shell sandbox claim delete (${shell_claims_failed} failed of ${shell_claims_total} found)" "${shell_claims_failed}"

TOTAL_DURATION=$((SECONDS - START_TIME))
if [ "${FAILED_STEPS}" -eq 0 ]; then
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Cleanup Complete (Total Duration: ${TOTAL_DURATION}s) ==="
else
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Cleanup FINISHED WITH ${FAILED_STEPS} FAILED STEP(S): ${FAILED_STEP_NAMES} (Total Duration: ${TOTAL_DURATION}s) ==="
  if [ "${CI_TEARDOWN_STRICT}" = "1" ]; then
    exit 1
  fi
fi
