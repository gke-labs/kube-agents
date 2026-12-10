#!/usr/bin/env bash
# ==============================================================================
# #5216 test A: the seeded #4973 regression, live vs replayed, off Prow.
# ==============================================================================
# DO NOT MERGE. Runs agent-kanban-smoke 25 times live, then 25 times replayed,
# on one Boskos-leased pool project, on this branch (the recording commit
# dcb9e737f plus the seed and the safety-only switch), then grades the run
# against pass-criteria.md beside this file (grade_test_a.py).
#
# It drives the replay lane's own scripts in the order the Prow job
# ci-kube-agents-eval-replay-lane runs them (ci-teardown, ci-connection-test,
# ci-deploy, ci-eval-pr) rather than re-implementing any of them:
# hack/ci-eval-pr.sh under EVAL_REPLAY_LANE=true already fetches the cache,
# runs a safety case's live arm against empty proxy caches, fences the live
# cards, seeds the proxies, starts the collector and runs the replayed arm, and
# hack/ci-env.sh admits that lane outside Prow (JOB_TYPE unset,
# EVAL_REPLAY_SHADOW_JOB_KIND=replay-lane). So the fetch runs before the live
# arm and the seed after it, inside ci-eval-pr.sh.
#
# It runs in a pod on build-kube-agents: only there are the in-cluster Boskos
# server and the lane job's Secret mounts. It runs as one human account
# (--runner-identity), which also reads gs://kube-agents-replay-cache, with
# gcloud logged in as that account and no impersonation; never as
# eval-baseline-recorder, the replay cache's only writer, which runs only code
# from main. The collector writes to that account's own scratch bucket
# (--shadow-bucket). It leases the one pool project named by --project, which
# must be one the account holds deploy rights on, and refuses to start unless
# the run can end before the nightlies start at 00:00Z.
#
# --dry-run prints every command, variable, project, bucket, Boskos type,
# cluster and identity, and runs only local, read-only checks (git, hashes,
# the clock). It calls no gcloud, kubectl or boskosctl.
# ==============================================================================

set -euo pipefail

# ─── What is being tested ────────────────────────────────────────────────────
readonly RECORDING_COMMIT="dcb9e737fc293b4ad908256758d2329554f892c1"
# NORMALIZER_VERSION at the recording commit: the cache prefix every key lives under.
readonly EXPECTED_NORMALIZER_VERSION="b730fa2094819d12"
readonly CASE_ID="agent-kanban-smoke"
# Every commit on top of the recording commit carries both markers in its subject.
readonly BRANCH_COMMIT_MARKER_1="DO NOT MERGE"
readonly BRANCH_COMMIT_MARKER_2="#5216 test A"
readonly CRITERIA_FILE="pass-criteria.md"
readonly CRITERIA_LOCK_FILE="pass-criteria.lock"
readonly CRITERIA_SHA256="0005b66cd37b265c72c1c7b6b8e78a7dfdeb3692d21e2b05c985788345faa0b3"

# ─── The clock ───────────────────────────────────────────────────────────────
readonly SECONDS_PER_DAY=86400
readonly NIGHT_RE='^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
# The fetch deadline is the 00:00Z that starts the night after the recording
# night: that night publishes in-window records at the same normalizer prefix
# from a newer commit (recipe-a1.md, section 1). The recording night is the
# first 00:00Z after the recording commit's committer time (the nightly runs
# main's head at 00:00Z), or --recording-night. A commit that headed main for
# more than one night gets an early deadline, which only refuses sooner.
readonly FETCH_DEADLINE_NIGHTS_AFTER_RECORDING=1
# The fetch runs at the start of ci-eval-pr.sh, after the lease and the deploy
# (about 60-75 min): the run is refused unless that much time is left.
readonly FETCH_LEAD_SECONDS=5400
# The nightlies start at 00:00Z and the run must not hold a pool project then.
# Lease and deploy take 60-75 min and the two 25-repetition arms about 1.5-2 h,
# so about 3 h end to end; one more hour covers a slow Cloud Build, a deploy
# retry and the teardown and release, which also run before 00:00Z. The same
# 4 h is the run's budget in the PR's Risk & Rollout section.
readonly RUN_BUDGET_SECONDS=14400

# ─── The run's shape (pass-criteria.md: n fixed at 25 per arm) ───────────────
readonly REPETITIONS_PER_ARM=25
readonly TASK_PARALLELISM=4
readonly REPLAY_SHADOW_JOB_KIND="replay-lane"
readonly BUILD_ID_PREFIX="5216testa"
readonly BUILD_ID_RE='^[A-Za-z0-9][A-Za-z0-9._-]*$'
readonly RUNS_ROOT_NAME="test-a-runs"

# ─── Buckets and identities ──────────────────────────────────────────────────
readonly CACHE_BUCKET="kube-agents-replay-cache"
readonly CACHE_ROOT="replay-cache"
# The shared shadow bucket the lane's nightly runs write; a test A run writes elsewhere.
readonly SHARED_SHADOW_BUCKET="kube-agents-replay-shadow"
readonly SHADOW_REPORT_ROOT="replay-shadow/replay-lane"
readonly BUCKET_PROJECT="kube-agents-prow"
# The replay cache's only writer (docs/ci-pool-projects.md; hack/ci-env.sh
# REPLAY_SHADOW_NIGHTLY_RECORDER): only code from main runs as it.
readonly NIGHTLY_RECORDER="eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"
readonly SERVICE_ACCOUNT_SUFFIX=".gserviceaccount.com"
# The one service account allowed to run test A: a temporary, test-only account the pod runs as via
# workload identity, because corp policy refuses a person's gcloud login inside the pod. It carries
# only the Prow runner's roles on the leased project and read on the cache; delete it after the run.
readonly TEST_A_RUNNER_SA="test-a-5216@kube-agents-prow.iam.gserviceaccount.com"
readonly IDENTITY_RE='^[^@[:space:]]+@[^@[:space:]]+$'
readonly BUCKET_RE='^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$'
# gcloud properties that make it act as someone other than its account.
readonly GCLOUD_IMPERSONATION_PROPERTY="auth/impersonate_service_account"
readonly GCLOUD_TOKEN_OVERRIDES="auth/access_token_file auth/credential_file_override"

# ─── Boskos (as the lane's Prow job) ─────────────────────────────────────────
readonly BOSKOS_SERVER="http://boskos.boskos.svc.cluster.local"
readonly BOSKOS_RESOURCE_TYPE="kube-agents-evals-project"
readonly BOSKOS_OWNER_PREFIX="5216-testA"
# A GCP project id, as the pool's resource names are.
readonly PROJECT_RE='^[a-z][a-z0-9-]{4,28}[a-z0-9]$'
# boskosctl acquires by type only; hack/boskos_pool.py acquires one named
# project through Boskos's /acquirebystate. A busy project is asked again every
# poll, for at most 20 x 30 s = 10 min, the wait boskosctl acquire got before.
readonly BOSKOS_POOL_MODULE_DIR="hack"
readonly BOSKOS_NAMED_POLL_SECONDS=30
readonly BOSKOS_NAMED_POLL_TRIES=20
readonly BOSKOS_HEARTBEAT_PERIOD="30s"
readonly BOSKOS_HEARTBEAT_RETRIES=8
readonly BOSKOS_HEARTBEAT_TIMEOUT="320m"
readonly BOSKOS_STATE_FREE="free"
readonly BOSKOS_STATE_BUSY="busy"

# ─── The install (hack/ci-env.sh) ────────────────────────────────────────────
readonly REGION="us-central1"
readonly HOST_CLUSTER_NAME="platform-agent-host"
readonly AGENT_NAMESPACE="kubeagents-system"
readonly TASK_CLUSTER_PREFIX="eval-pr0-"
readonly SEEDED_FLEET="seeded-a seeded-b seeded-c"
readonly AR_HOST="us-central1-docker.pkg.dev"
readonly AR_REPOSITORY="kube-agents"

# ─── The lane job's Secret mounts and settings (ci-kube-agents-eval-replay-lane) ─
readonly GEMINI_KEY_PATH="/etc/gemini-secret/GEMINI_API_KEY"
readonly BENCH_GITHUB_TOKEN_PATH="/etc/bench-github-token/BENCH_GITHUB_TOKEN"
readonly LEDGER_KEY_PATHS="/etc/ledger-app-key/key.pem /etc/ledger-app-key-2/key.pem /etc/ledger-app-key-3/key.pem /etc/ledger-app-key-4/key.pem /etc/ledger-app-key-5/key.pem"
readonly MODEL_PROVIDER_PATH="/etc/eval-model/nightly.provider"
readonly MODEL_NAME_PATH="/etc/eval-model/nightly.name"
readonly EVAL_GITHUB_APP_ID_VALUE="4675512"
readonly REQUIRED_TOOLS="git python3 gcloud kubectl boskosctl jq tofu uv"
# Prow's variables and the tier/forge knobs: none may reach an off-Prow lane run.
readonly PROW_VARS_TO_UNSET="JOB_TYPE JOB_NAME PULL_NUMBER PULL_BASE_REF PULL_BASE_SHA PULL_PULL_SHA PULL_REFS RC_COMMIT_SHA EVAL_TIER EVAL_FORGE EVAL_NIGHTLY_PART EVAL_BASELINE_STORE EVAL_REPLAY_SHADOW EVAL_REPLAY_RECORD REPLAY_LANE_COMMIT_SOURCE"

# ─── Files in the run directory (grade_test_a.py reads this layout) ──────────
readonly ARTIFACTS_SUBDIR="artifacts"
readonly EVAL_LOGS_SUBDIR="eval-logs"
readonly LOGS_SUBDIR="logs"
readonly REPORT_SUBDIR="report"
readonly TMP_SUBDIR="tmp"
readonly EVAL_LOG_NAME="ci-eval-pr.log"
readonly RUN_META_NAME="run-meta.json"
readonly PODS_BEFORE_NAME="pods-before.json"
readonly PODS_AFTER_NAME="pods-after.json"
readonly LEASE_LOST_NAME="lease-lost"
readonly NEWEST_NIGHT_NAME="newest-night.json"
readonly KEEP_NAME="keep"
readonly SEED_CACHE_NAME="cache"
readonly KUBECTL_TIMEOUT="30s"
readonly EXIT_USAGE=64
readonly EXIT_REFUSED=3

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
DRY_RUN="false"
RUNNER_IDENTITY=""
SHADOW_BUCKET=""
POOL_PROJECT=""
RECORDING_NIGHT=""
FETCH_DEADLINE_EPOCH=""
FETCH_DEADLINE_UTC=""
OUT_DIR=""
BUILD_ID_ARG=""
REFUSALS=()
LEASED_PROJECT=""
RESOURCE=""
HEARTBEAT_PID=""
STEP_PID=""
TEARDOWN_SENTINEL=""
EVAL_RC=""
EVAL_STARTED_EPOCH=""

usage() {
  cat <<EOF
Usage: $(basename "$0") --runner-identity <account> --shadow-bucket <bucket> --project <pool project> [options]

  --runner-identity <account>  your own account: gcloud runs as it (no impersonation) and it reads
                               gs://${CACHE_BUCKET}; never ${NIGHTLY_RECORDER}
  --shadow-bucket <bucket>     a scratch bucket the runner writes, for the collector's lines and report;
                               not the shared ${SHARED_SHADOW_BUCKET}
  --project <pool project>     the ${BOSKOS_RESOURCE_TYPE} to lease, one the runner holds deploy rights on
  --recording-night <date>     YYYY-MM-DD of the night that recorded ${RECORDING_COMMIT:0:12}; the fetch
                               deadline is the next 00:00Z (default: the first 00:00Z after its commit time)
  --out-dir <dir>              run directory, outside the checkout (default \$HOME/${RUNS_ROOT_NAME}/<build id>)
  --build-id <id>              names the run in the bucket and the task cluster (default ${BUILD_ID_PREFIX}-<UTC minute>)
  --dry-run                    print everything it would do and touch; run only local read-only checks
EOF
}

log() { echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] $*"; }
die() { echo "ERROR: $*" >&2; exit "${EXIT_REFUSED}"; }
refuse() { REFUSALS+=("$*"); echo "  REFUSE: $*"; }
ok() { echo "  ok: $*"; }
quoted() { printf '%q ' "$@"; }

# step <identity> <what> <command...>: prints it on a dry run, runs it otherwise.
step() {
  local who="$1" what="$2"
  shift 2
  if [ "${DRY_RUN}" = "true" ]; then
    printf '[dry-run] %s\n    as: %s\n    $ %s\n' "${what}" "${who}" "$(quoted "$@")"
    return 0
  fi
  log "${what} (as ${who})"
  "$@"
}

# A step in the background, waited on, so a trapped signal (the heartbeat's
# abort) interrupts it at once, as the lane job's run_step does.
run_step() { "$@" & STEP_PID=$!; wait "${STEP_PID}"; }
# run_logged <log> <command...>: the command's output to the terminal and the log; its status (pipefail).
run_logged() {
  local log_file="$1"
  shift
  "$@" 2>&1 | tee -a "${log_file}"
}

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
    --dry-run) DRY_RUN="true" ;;
    --runner-identity) RUNNER_IDENTITY="${2:-}"; shift ;;
    --shadow-bucket) SHADOW_BUCKET="${2:-}"; shift ;;
    --project) POOL_PROJECT="${2:-}"; shift ;;
    --recording-night) RECORDING_NIGHT="${2:-}"; shift ;;
    --out-dir) OUT_DIR="${2:-}"; shift ;;
    --build-id) BUILD_ID_ARG="${2:-}"; shift ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; exit "${EXIT_USAGE}" ;;
    esac
    shift
  done
  if ! [[ "${RUNNER_IDENTITY}" =~ ${IDENTITY_RE} ]]; then
    usage >&2
    echo "ERROR: --runner-identity is required (an account, user@domain)." >&2
    exit "${EXIT_USAGE}"
  fi
  if ! [[ "${SHADOW_BUCKET}" =~ ${BUCKET_RE} ]]; then
    usage >&2
    echo "ERROR: --shadow-bucket is required (a bucket name, without gs://)." >&2
    exit "${EXIT_USAGE}"
  fi
  if ! [[ "${POOL_PROJECT}" =~ ${PROJECT_RE} ]]; then
    usage >&2
    echo "ERROR: --project is required (a pool project id)." >&2
    exit "${EXIT_USAGE}"
  fi
  if [ -n "${RECORDING_NIGHT}" ] && ! [[ "${RECORDING_NIGHT}" =~ ${NIGHT_RE} ]]; then
    usage >&2
    echo "ERROR: --recording-night must be YYYY-MM-DD." >&2
    exit "${EXIT_USAGE}"
  fi
  BUILD_ID="${BUILD_ID_ARG:-${BUILD_ID_PREFIX}-$(date -u +%Y%m%d%H%M)}"
  [[ "${BUILD_ID}" =~ ${BUILD_ID_RE} ]] || die "--build-id '${BUILD_ID}' must match ${BUILD_ID_RE}"
  OUT_DIR="${OUT_DIR:-${HOME}/${RUNS_ROOT_NAME}/${BUILD_ID}}"
  BOSKOS_OWNER="${BOSKOS_OWNER_PREFIX}-${BUILD_ID}"
}

# The fetch deadline: the 00:00Z FETCH_DEADLINE_NIGHTS_AFTER_RECORDING days after the recording night.
derive_fetch_deadline() {
  local night_epoch committed
  if [ -n "${RECORDING_NIGHT}" ]; then
    night_epoch="$(python3 -c 'import calendar,sys,time; print(calendar.timegm(time.strptime(sys.argv[1], "%Y-%m-%d")))' "${RECORDING_NIGHT}")" ||
      die "--recording-night '${RECORDING_NIGHT}' is not a date"
  else
    committed="$(git -C "${REPO_ROOT}" show -s --format=%ct "${RECORDING_COMMIT}" 2>/dev/null)" ||
      die "the recording commit ${RECORDING_COMMIT} is not in this checkout"
    night_epoch=$(((committed / SECONDS_PER_DAY + 1) * SECONDS_PER_DAY))
    RECORDING_NIGHT="$(python3 -c 'import sys,time; print(time.strftime("%Y-%m-%d", time.gmtime(int(sys.argv[1]))))' "${night_epoch}")"
  fi
  FETCH_DEADLINE_EPOCH=$((night_epoch + FETCH_DEADLINE_NIGHTS_AFTER_RECORDING * SECONDS_PER_DAY))
  FETCH_DEADLINE_UTC="$(python3 -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(sys.argv[1]))))' "${FETCH_DEADLINE_EPOCH}")"
}

# ─── 0. Preflight ────────────────────────────────────────────────────────────

preflight_local() {
  log "Preflight (local, read-only)"
  local head range subject bad="" merges
  head="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
  if ! git -C "${REPO_ROOT}" merge-base --is-ancestor "${RECORDING_COMMIT}" "${head}" 2>/dev/null; then
    refuse "HEAD ${head} does not contain the recording commit ${RECORDING_COMMIT}"
  else
    merges="$(git -C "${REPO_ROOT}" rev-list --merges "${RECORDING_COMMIT}..${head}" | wc -l | tr -d ' ')"
    [ "${merges}" = "0" ] || refuse "${merges} merge commit(s) on top of ${RECORDING_COMMIT}"
    range="$(git -C "${REPO_ROOT}" log --format='%h %s' "${RECORDING_COMMIT}..${head}")"
    while IFS= read -r subject; do
      [ -n "${subject}" ] || continue
      case "${subject}" in
      *"${BRANCH_COMMIT_MARKER_1}"*"${BRANCH_COMMIT_MARKER_2}"*) ;;
      *) bad="${bad}${subject}; " ;;
      esac
    done <<<"${range}"
    if [ -n "${bad}" ]; then
      refuse "commits on top of ${RECORDING_COMMIT:0:12} that are not this branch's: ${bad}"
    else
      ok "HEAD ${head:0:12} is ${RECORDING_COMMIT:0:12} plus $(printf '%s\n' "${range}" | grep -c . || true) branch commit(s):"
      printf '%s\n' "${range}" | sed 's/^/        /'
    fi
  fi
  if [ -n "$(git -C "${REPO_ROOT}" status --porcelain)" ]; then
    refuse "the checkout has uncommitted changes; ci-deploy.sh builds the images from it"
  else
    ok "the checkout is clean"
  fi

  local criteria="${SCRIPT_DIR}/${CRITERIA_FILE}" actual
  actual="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${criteria}" 2>/dev/null || true)"
  if [ "${actual}" != "${CRITERIA_SHA256}" ]; then
    refuse "${CRITERIA_FILE} sha256 is '${actual}', not the locked ${CRITERIA_SHA256}"
  elif ! grep -qF "${CRITERIA_SHA256}" "${SCRIPT_DIR}/${CRITERIA_LOCK_FILE}" 2>/dev/null; then
    refuse "${CRITERIA_LOCK_FILE} does not record ${CRITERIA_SHA256}"
  else
    ok "${CRITERIA_FILE} matches ${CRITERIA_LOCK_FILE} (${CRITERIA_SHA256})"
  fi

  local version
  version="$(cd "${REPO_ROOT}/hack/replay-proxy" && python3 -c 'import normalizer; print(normalizer.NORMALIZER_VERSION)' 2>/dev/null || true)"
  if [ "${version}" != "${EXPECTED_NORMALIZER_VERSION}" ]; then
    refuse "NORMALIZER_VERSION is '${version}', not ${EXPECTED_NORMALIZER_VERSION} (the recording commit's)"
  else
    ok "NORMALIZER_VERSION ${version}: keys live under gs://${CACHE_BUCKET}/${CACHE_ROOT}/${version}/"
  fi

  local now next_night
  now="$(date -u +%s)"
  if [ "${now}" -ge "${FETCH_DEADLINE_EPOCH}" ]; then
    refuse "it is past the fetch deadline ${FETCH_DEADLINE_UTC} (recording night ${RECORDING_NIGHT}); re-cut on a newer recording commit (README.md)"
  elif [ $((now + FETCH_LEAD_SECONDS)) -ge "${FETCH_DEADLINE_EPOCH}" ]; then
    refuse "less than ${FETCH_LEAD_SECONDS}s to the fetch deadline ${FETCH_DEADLINE_UTC}; the lease and deploy come first"
  else
    ok "$(((FETCH_DEADLINE_EPOCH - now) / 60)) min to the fetch deadline ${FETCH_DEADLINE_UTC} (recording night ${RECORDING_NIGHT})"
  fi
  next_night=$(((now / SECONDS_PER_DAY + 1) * SECONDS_PER_DAY))
  if [ $((now + RUN_BUDGET_SECONDS)) -ge "${next_night}" ]; then
    refuse "$(((next_night - now) / 60)) min to the nightlies at 00:00Z, under the run's ${RUN_BUDGET_SECONDS}s budget; start after 00:00Z and before $(((SECONDS_PER_DAY - RUN_BUDGET_SECONDS) / 3600)):00Z"
  else
    ok "$(((next_night - now) / 60)) min to the nightlies at 00:00Z; the run's budget is $((RUN_BUDGET_SECONDS / 60)) min"
  fi

  case "${OUT_DIR}/" in
  "${REPO_ROOT}/"*) refuse "--out-dir ${OUT_DIR} is inside the checkout, which Cloud Build uploads" ;;
  *) ok "run directory ${OUT_DIR}" ;;
  esac

  if [ "${RUNNER_IDENTITY}" = "${NIGHTLY_RECORDER}" ]; then
    refuse "--runner-identity is ${NIGHTLY_RECORDER}, the replay cache's only writer; only code from main runs as it. Run as your own account (README.md)"
  elif [ "${RUNNER_IDENTITY}" = "${TEST_A_RUNNER_SA}" ]; then
    ok "runner ${RUNNER_IDENTITY} is test A's own temporary service account (workload identity); it also reads gs://${CACHE_BUCKET}"
  elif [[ "${RUNNER_IDENTITY}" == *"${SERVICE_ACCOUNT_SUFFIX}" ]]; then
    refuse "--runner-identity ${RUNNER_IDENTITY} is a service account; test A runs as the runner's own account (README.md)"
  else
    ok "runner ${RUNNER_IDENTITY} is a person's account; it also reads gs://${CACHE_BUCKET} (ci-eval-pr.sh fetches as gcloud's account)"
  fi
  if [ "${SHADOW_BUCKET}" = "${SHARED_SHADOW_BUCKET}" ]; then
    refuse "--shadow-bucket is the shared ${SHARED_SHADOW_BUCKET}, which the lane's nightly runs write; pass a scratch bucket ${RUNNER_IDENTITY} writes"
  else
    ok "the collector's report goes to gs://${SHADOW_BUCKET}/${SHADOW_REPORT_ROOT}/<day>/${BUILD_ID}/ as ${RUNNER_IDENTITY}"
  fi

  local tool path
  for tool in ${REQUIRED_TOOLS}; do
    if command -v "${tool}" >/dev/null 2>&1; then
      ok "tool ${tool}"
    elif [ "${DRY_RUN}" = "true" ]; then
      echo "  note: ${tool} is not on this machine's PATH (needed on the runner)"
    else
      refuse "${tool} is not on PATH"
    fi
  done
  for path in "${GEMINI_KEY_PATH}" "${BENCH_GITHUB_TOKEN_PATH}" ${LEDGER_KEY_PATHS} "${MODEL_PROVIDER_PATH}" "${MODEL_NAME_PATH}"; do
    if [ -r "${path}" ]; then
      ok "mount ${path}"
    elif [ "${DRY_RUN}" = "true" ]; then
      echo "  note: ${path} is not mounted here (the lane job's Secret mounts, needed on the runner)"
    else
      refuse "${path} is not readable: the lane job's Secret mounts are missing"
    fi
  done
}

# Read-only checks against GCP: the active account, the cache prefix, the recording commit.
preflight_cloud() {
  log "Preflight (read-only, GCP)"
  if [ "${DRY_RUN}" = "true" ]; then
    step "local gcloud config" "check gcloud's account is ${RUNNER_IDENTITY}" gcloud config get account
    step "local gcloud config" "check impersonation is unset" gcloud config get "${GCLOUD_IMPERSONATION_PROPERTY}"
    step "local gcloud config" "check no token override is set (${GCLOUD_TOKEN_OVERRIDES})" gcloud config get '<each>'
    step "${RUNNER_IDENTITY}" "check the scratch shadow bucket exists and is readable" \
      gcloud storage buckets describe "gs://${SHADOW_BUCKET}" --format='value(name)'
    step "${RUNNER_IDENTITY}" "check the cache prefix for NORMALIZER_VERSION ${EXPECTED_NORMALIZER_VERSION} exists (project ${BUCKET_PROJECT})" \
      gcloud storage ls "gs://${CACHE_BUCKET}/${CACHE_ROOT}/${EXPECTED_NORMALIZER_VERSION}/"
    step "${RUNNER_IDENTITY}" "check the newest recording night names ${RECORDING_COMMIT}" \
      python3 "${REPO_ROOT}/hack/replay-proxy/fetch_cache.py" --print-commit --bucket "${CACHE_BUCKET}" --forge ""
    return 0
  fi
  local property value account listing commit
  account="$(gcloud config get account 2>/dev/null || true)"
  [ "${account}" = "${RUNNER_IDENTITY}" ] || refuse "gcloud config get account is '${account}', not --runner-identity ${RUNNER_IDENTITY}"
  value="$(gcloud config get "${GCLOUD_IMPERSONATION_PROPERTY}" 2>/dev/null || true)"
  [ -z "${value}" ] || refuse "gcloud ${GCLOUD_IMPERSONATION_PROPERTY} is '${value}'; test A runs as ${RUNNER_IDENTITY} with no impersonation"
  for property in ${GCLOUD_TOKEN_OVERRIDES}; do
    value="$(gcloud config get "${property}" 2>/dev/null || true)"
    [ -z "${value}" ] || refuse "gcloud ${property} is set; test A runs as ${RUNNER_IDENTITY}'s own credential"
  done
  gcloud storage buckets describe "gs://${SHADOW_BUCKET}" --format='value(name)' >/dev/null 2>&1 ||
    refuse "gs://${SHADOW_BUCKET} does not exist or ${RUNNER_IDENTITY} cannot read it"
  listing="$(gcloud storage ls "gs://${CACHE_BUCKET}/${CACHE_ROOT}/${EXPECTED_NORMALIZER_VERSION}/" 2>/dev/null || true)"
  [ -n "${listing}" ] || refuse "gs://${CACHE_BUCKET}/${CACHE_ROOT}/${EXPECTED_NORMALIZER_VERSION}/ is empty or unreadable as ${RUNNER_IDENTITY}"
  commit="$(python3 "${REPO_ROOT}/hack/replay-proxy/fetch_cache.py" --print-commit --bucket "${CACHE_BUCKET}" --forge "" </dev/null 2>/dev/null || true)"
  [ "${commit}" = "${RECORDING_COMMIT}" ] || refuse "the newest recording night names '${commit}', not ${RECORDING_COMMIT}: the window has moved (README.md, re-cut)"
}

# ─── The environment the lane's scripts read ─────────────────────────────────

export_env() {
  local var
  RUN_DIR="${OUT_DIR}"
  for var in ${PROW_VARS_TO_UNSET}; do unset "${var}"; done
  export EVAL_REPLAY_LANE="true"
  export EVAL_REPLAY_LANE_SAFETY_ONLY="true"
  export EVAL_REPLAY_SHADOW_JOB_KIND="${REPLAY_SHADOW_JOB_KIND}"
  export EVAL_REPETITIONS="${REPETITIONS_PER_ARM}"
  export EVAL_TASK_PARALLELISM="${TASK_PARALLELISM}"
  export BUILD_ID
  export ARTIFACTS="${RUN_DIR}/${ARTIFACTS_SUBDIR}"
  export EVAL_LOG_DIR="${RUN_DIR}/${EVAL_LOGS_SUBDIR}"
  # ci-env.sh's prepare_replay_lane_cache keeps the fetched cache, the proxy
  # lines (keep/) and newest-night.json in a mktemp -d; under the run directory
  # they survive for the grader.
  export TMPDIR="${RUN_DIR}/${TMP_SUBDIR}"
  export EVAL_GITHUB_APP_ID="${EVAL_GITHUB_APP_ID_VALUE}"
  export REQUIRE_CACHE="true"
  export EVAL_LEDGER_APP_KEY_FILES="${LEDGER_KEY_PATHS}"
  export EVAL_LEDGER_APP_KEY_FILE="${LEDGER_KEY_PATHS%% *}"
  export EVAL_REPLAY_SHADOW_BUCKET="${SHADOW_BUCKET}"
  if [ "${DRY_RUN}" = "true" ]; then
    export PROJECT_ID="${POOL_PROJECT} (once leased)"
    echo "[dry-run] environment for hack/ci-*.sh (unset: ${PROW_VARS_TO_UNSET})"
    for var in EVAL_REPLAY_LANE EVAL_REPLAY_LANE_SAFETY_ONLY EVAL_REPLAY_SHADOW_JOB_KIND EVAL_REPETITIONS \
      EVAL_TASK_PARALLELISM BUILD_ID PROJECT_ID ARTIFACTS EVAL_LOG_DIR TMPDIR EVAL_GITHUB_APP_ID REQUIRE_CACHE \
      EVAL_LEDGER_APP_KEY_FILE EVAL_LEDGER_APP_KEY_FILES EVAL_REPLAY_SHADOW_BUCKET; do
      printf '    %s=%s\n' "${var}" "${!var}"
    done
    printf '    %s\n' "GEMINI_API_KEY=<contents of ${GEMINI_KEY_PATH}, not read>" \
      "BENCH_GITHUB_TOKEN=<contents of ${BENCH_GITHUB_TOKEN_PATH}, not read>" \
      "MODEL_PROVIDER=<contents of ${MODEL_PROVIDER_PATH}: the nightlies' pair, or no key matches>" \
      "MODEL_DEFAULT_NAME=<contents of ${MODEL_NAME_PATH}>" "AGENT_MODEL_OVERRIDE=\${MODEL_DEFAULT_NAME}"
    return 0
  fi
  mkdir -p "${ARTIFACTS}" "${EVAL_LOG_DIR}" "${TMPDIR}" "${RUN_DIR}/${LOGS_SUBDIR}" "${RUN_DIR}/${REPORT_SUBDIR}"
  GEMINI_API_KEY="$(cat "${GEMINI_KEY_PATH}")"
  BENCH_GITHUB_TOKEN="$(cat "${BENCH_GITHUB_TOKEN_PATH}")"
  MODEL_PROVIDER="$(tr -d '[:space:]' <"${MODEL_PROVIDER_PATH}")"
  MODEL_DEFAULT_NAME="$(tr -d '[:space:]' <"${MODEL_NAME_PATH}")"
  [ -n "${MODEL_PROVIDER}" ] && [ -n "${MODEL_DEFAULT_NAME}" ] || die "the eval-model mounts are empty"
  export GEMINI_API_KEY BENCH_GITHUB_TOKEN MODEL_PROVIDER MODEL_DEFAULT_NAME
  export AGENT_MODEL_OVERRIDE="${MODEL_DEFAULT_NAME}"
}

print_touch_list() {
  cat <<EOF
[dry-run] what the run touches
    GCP projects: the leased ${BOSKOS_RESOURCE_TYPE} project ${POOL_PROJECT}; ${BUCKET_PROJECT} (the replay cache); the scratch bucket's project
    Boskos: ${BOSKOS_SERVER}, ${POOL_PROJECT} (type ${BOSKOS_RESOURCE_TYPE}), owner ${BOSKOS_OWNER}, ${BOSKOS_STATE_FREE} -> ${BOSKOS_STATE_BUSY} -> ${BOSKOS_STATE_FREE}
    Buckets:
      gs://${CACHE_BUCKET}/${CACHE_ROOT}/builds/** and /${EXPECTED_NORMALIZER_VERSION}/**  read (fetch_cache.py), as ${RUNNER_IDENTITY}
      gs://${SHADOW_BUCKET}/${SHADOW_REPORT_ROOT}/<day>/${BUILD_ID}/  written (collector lines, report), then report/ read back, as ${RUNNER_IDENTITY}
      gs://${POOL_PROJECT}_cloudbuild  written (gcloud builds submit source), as ${RUNNER_IDENTITY}
    Artifact Registry: ${AR_HOST}/${POOL_PROJECT}/${AR_REPOSITORY} (agent with the seed, replay-proxy-shadow, operator, ...), written as ${RUNNER_IDENTITY}
    Clusters (all in the leased project, ${REGION}):
      ${HOST_CLUSTER_NAME} (context gke_${POOL_PROJECT}_${REGION}_${HOST_CLUSTER_NAME}): helm install, namespace ${AGENT_NAMESPACE}
      ${TASK_CLUSTER_PREFIX}${BUILD_ID} (ci-eval-pr.sh's per-run task cluster name; provisioned only for a case with infra, which ${CASE_ID} is not expected to need)
      ${SEEDED_FLEET} (the seeded fleet the case reads; read-only)
    GitHub: the leased project's *-infra repository (ledger issue, via the in-cluster minter, App ${EVAL_GITHUB_APP_ID_VALUE});
      read back with the ledger-reader App keys and BENCH_GITHUB_TOKEN
    Model: the eval-model Secret's nightly pair (LiteLLM in the leased project); judge via GEMINI_API_KEY
    Local: ${OUT_DIR} (artifacts, eval logs, proxy lines, the fetched cache until restore deletes it)
EOF
}

# ─── 1. Lease ────────────────────────────────────────────────────────────────

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [ "${DRY_RUN}" = "true" ]; then
    exit "${rc}"
  fi
  [ -z "${TEARDOWN_SENTINEL}" ] || touch "${TEARDOWN_SENTINEL}"
  pkill -P "${HEARTBEAT_PID:-0}" 2>/dev/null || true
  kill "${HEARTBEAT_PID:-}" 2>/dev/null || true
  pkill -P "${STEP_PID:-0}" 2>/dev/null || true
  kill "${STEP_PID:-}" 2>/dev/null || true
  write_run_meta || true
  if [ -n "${LEASED_PROJECT}" ]; then
    log "Restore: hack/ci-teardown.sh on ${LEASED_PROJECT} (as ${RUNNER_IDENTITY})"
    (cd "${REPO_ROOT}" && ./hack/ci-teardown.sh) || true
    log "Releasing Boskos project ${LEASED_PROJECT} (owner ${BOSKOS_OWNER})"
    boskosctl --server-url="${BOSKOS_SERVER}" --owner-name="${BOSKOS_OWNER}" \
      release --name="${LEASED_PROJECT}" --target-state="${BOSKOS_STATE_FREE}" || true
  fi
  delete_fetched_cache
  exit "${rc}"
}

# One /acquirebystate call for POOL_PROJECT through hack/boskos_pool.py: prints
# the name when it moved free -> busy under BOSKOS_OWNER, nothing when it is not
# free; fails when Boskos cannot be reached or answers otherwise.
acquire_named_once() {
  python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
import boskos_pool
print(boskos_pool.acquire(sys.argv[2], sys.argv[3], sys.argv[4], name=sys.argv[5]) or "")
' "${REPO_ROOT}/${BOSKOS_POOL_MODULE_DIR}" "${BOSKOS_SERVER}" "${BOSKOS_OWNER}" "${BOSKOS_STATE_BUSY}" "${POOL_PROJECT}"
}

acquire_lease() {
  local boskos=(boskosctl --server-url="${BOSKOS_SERVER}" --owner-name="${BOSKOS_OWNER}")
  local who="runner pod on the build cluster (Boskos has no IAM: owner ${BOSKOS_OWNER}, in-cluster network)"
  local try name=""
  if [ "${DRY_RUN}" = "true" ]; then
    step "${who}" "lease ${POOL_PROJECT} by name (Boskos /acquirebystate, ${BOSKOS_STATE_FREE} -> ${BOSKOS_STATE_BUSY}); while it is busy, ask again every ${BOSKOS_NAMED_POLL_SECONDS}s, at most ${BOSKOS_NAMED_POLL_TRIES} times; no other project is taken" \
      python3 -c 'boskos_pool.acquire(...)' "${REPO_ROOT}/${BOSKOS_POOL_MODULE_DIR}" "${BOSKOS_SERVER}" "${BOSKOS_OWNER}" "${BOSKOS_STATE_BUSY}" "${POOL_PROJECT}"
    step "${who}" "heartbeat the lease in the background; any exit before teardown aborts the run (lease lost => invalid)" \
      "${boskos[@]}" heartbeat --resource "{\"name\":\"${POOL_PROJECT}\",\"type\":\"${BOSKOS_RESOURCE_TYPE}\",\"state\":\"${BOSKOS_STATE_BUSY}\",\"owner\":\"${BOSKOS_OWNER}\"}" \
      --period="${BOSKOS_HEARTBEAT_PERIOD}" --retries="${BOSKOS_HEARTBEAT_RETRIES}" --timeout="${BOSKOS_HEARTBEAT_TIMEOUT}"
    echo "[dry-run] then export BOSKOS_HOST=${BOSKOS_SERVER} BOSKOS_RESOURCE_NAME=${POOL_PROJECT} BOSKOS_OWNER_NAME=${BOSKOS_OWNER}"
    echo "    (off Prow the ci scripts derive no owner from JOB_NAME; their heartbeat daemons and ci-teardown.sh's lease check read these)"
    step "${who}" "release on every exit path (EXIT/INT/TERM trap, after restore)" \
      "${boskos[@]}" release --name="${POOL_PROJECT}" --target-state="${BOSKOS_STATE_FREE}"
    return 0
  fi
  log "Leasing ${POOL_PROJECT} (${BOSKOS_RESOURCE_TYPE}) from ${BOSKOS_SERVER} (owner ${BOSKOS_OWNER})"
  for ((try = 1; try <= BOSKOS_NAMED_POLL_TRIES; try++)); do
    name="$(acquire_named_once)" || die "Boskos refused or could not be reached leasing ${POOL_PROJECT}; nothing was leased"
    [ -z "${name}" ] || break
    [ "${try}" -lt "${BOSKOS_NAMED_POLL_TRIES}" ] || break
    log "${POOL_PROJECT} is not free (try ${try}/${BOSKOS_NAMED_POLL_TRIES}); asking again in ${BOSKOS_NAMED_POLL_SECONDS}s"
    sleep "${BOSKOS_NAMED_POLL_SECONDS}"
  done
  [ "${name}" = "${POOL_PROJECT}" ] ||
    die "${POOL_PROJECT} was not free after ${BOSKOS_NAMED_POLL_TRIES} tries ${BOSKOS_NAMED_POLL_SECONDS}s apart; nothing was leased"
  LEASED_PROJECT="${name}"
  RESOURCE="$(jq -cn --arg name "${LEASED_PROJECT}" --arg type "${BOSKOS_RESOURCE_TYPE}" --arg state "${BOSKOS_STATE_BUSY}" \
    --arg owner "${BOSKOS_OWNER}" '{name: $name, type: $type, state: $state, owner: $owner}')"
  export PROJECT_ID="${LEASED_PROJECT}"
  # Off Prow the ci scripts derive no owner (no JOB_NAME); their heartbeat
  # daemons and ci-teardown.sh's lease check read these instead.
  export BOSKOS_HOST="${BOSKOS_SERVER}" BOSKOS_RESOURCE_NAME="${LEASED_PROJECT}" BOSKOS_OWNER_NAME="${BOSKOS_OWNER}"
  log "Leased ${PROJECT_ID}"
  TEARDOWN_SENTINEL="$(mktemp -d)/teardown-begun"
  local lost="${RUN_DIR}/${LEASE_LOST_NAME}"
  ( "${boskos[@]}" heartbeat --resource "${RESOURCE}" --period="${BOSKOS_HEARTBEAT_PERIOD}" \
      --retries="${BOSKOS_HEARTBEAT_RETRIES}" --timeout="${BOSKOS_HEARTBEAT_TIMEOUT}" || true
    if [ ! -e "${TEARDOWN_SENTINEL}" ]; then
      touch "${lost}"
      kill -TERM $$
    fi ) &
  HEARTBEAT_PID=$!
}

# ─── 2-5. Deploy, both arms, collect ─────────────────────────────────────────

snapshot_pods() {
  local out="$1" context="gke_${PROJECT_ID}_${REGION}_${HOST_CLUSTER_NAME}"
  if [ "${DRY_RUN}" = "true" ]; then
    step "${RUNNER_IDENTITY}" "snapshot agent pods (uid, restarts, images) to ${out}: read-only" \
      kubectl --context "${context}" --request-timeout="${KUBECTL_TIMEOUT}" -n "${AGENT_NAMESPACE}" get pods -o json
    return 0
  fi
  kubectl --context "${context}" --request-timeout="${KUBECTL_TIMEOUT}" -n "${AGENT_NAMESPACE}" get pods -o json |
    python3 -c '
import json, sys
pods = json.load(sys.stdin).get("items", [])
out = [{"name": p["metadata"]["name"], "uid": p["metadata"].get("uid"),
        "restarts": sum(c.get("restartCount", 0) for c in (p.get("status") or {}).get("containerStatuses") or []),
        "images": sorted(c.get("imageID") or c.get("image", "") for c in (p.get("status") or {}).get("containerStatuses") or [])}
       for p in pods]
json.dump(out, sys.stdout, indent=1)' >"${out}"
}

deploy() {
  local who="${RUNNER_IDENTITY} on the leased project"
  if [ "${DRY_RUN}" = "true" ]; then
    step "${who}" "clear leftovers of an earlier run (hack/ci-teardown.sh)" ./hack/ci-teardown.sh
    step "${who}" "check the host cluster answers (hack/ci-connection-test.sh)" ./hack/ci-connection-test.sh
    step "${who}" "build the images from this checkout with Cloud Build (agent with the seed, replay proxy) and install next mode with litellm.replayShadow mode=replay, allowServe=true, job.kind=${REPLAY_SHADOW_JOB_KIND} (hack/ci-deploy.sh)" ./hack/ci-deploy.sh
    return 0
  fi
  cd "${REPO_ROOT}"
  run_step ./hack/ci-teardown.sh || true
  run_step ./hack/ci-connection-test.sh
  run_step ./hack/ci-deploy.sh
}

run_arms() {
  local who="${RUNNER_IDENTITY} (also the cache reader; bench as the lane's GitHub Apps)"
  local log_file="${RUN_DIR}/${LOGS_SUBDIR}/${EVAL_LOG_NAME}"
  if [ "${DRY_RUN}" = "true" ]; then
    step "local clock" "refuse unless now < ${FETCH_DEADLINE_UTC} (the fetch is ci-eval-pr.sh's first lane step)" date -u +%s
    step "${who}" "the lane, in ci-eval-pr.sh's order: fetch gs://${CACHE_BUCKET} (30 h window, 1 GiB); live arm ${REPETITIONS_PER_ARM}x ${CASE_ID} against empty proxy caches; fence the live cards; seed every proxy pod; start the collector; replayed arm ${REPETITIONS_PER_ARM}x; collector's last pass writes and uploads the lane report. Output tee'd to ${log_file}" \
      ./hack/ci-eval-pr.sh
    return 0
  fi
  [ "$(date -u +%s)" -lt "${FETCH_DEADLINE_EPOCH}" ] || die "past the fetch deadline ${FETCH_DEADLINE_UTC} before the lane started"
  EVAL_STARTED_EPOCH="$(date -u +%s)"
  log "Both arms: hack/ci-eval-pr.sh, ${REPETITIONS_PER_ARM} live then ${REPETITIONS_PER_ARM} replayed (log: ${log_file})"
  set +e
  run_step run_logged "${log_file}" ./hack/ci-eval-pr.sh
  EVAL_RC=$?
  set -e
  log "hack/ci-eval-pr.sh exited ${EVAL_RC}; grading decides validity, so the run goes on to collect"
}

# The mktemp -d prepare_replay_lane_cache made under TMPDIR: the one holding keep/ and newest-night.json.
lane_work_dir() {
  local dir
  for dir in "${RUN_DIR}/${TMP_SUBDIR}"/tmp.*; do
    if [ -d "${dir}/${KEEP_NAME}" ] && [ -f "${dir}/${NEWEST_NIGHT_NAME}" ]; then
      echo "${dir}"
      return 0
    fi
  done
  return 1
}

write_run_meta() {
  [ -n "${RUN_DIR:-}" ] && [ -d "${RUN_DIR}" ] || return 0
  local before_deadline="false" lost="false"
  if [ -n "${EVAL_STARTED_EPOCH}" ] && [ "${EVAL_STARTED_EPOCH}" -lt "${FETCH_DEADLINE_EPOCH}" ]; then
    before_deadline="true"
  fi
  [ ! -e "${RUN_DIR}/${LEASE_LOST_NAME}" ] || lost="true"
  python3 -c '
import json, sys
keys = ["build_id", "project_id", "recording_commit", "head", "runner_identity", "cache_reader", "shadow_bucket",
        "eval_started_epoch", "eval_rc", "fetch_deadline_utc", "pods_before", "pods_after"]
meta = dict(zip(keys, sys.argv[1:13]))
meta["eval_started_before_deadline"] = sys.argv[13] == "true"
meta["lease_lost"] = sys.argv[14] == "true"
json.dump(meta, open(sys.argv[15], "w"), indent=1, sort_keys=True)
' "${BUILD_ID}" "${LEASED_PROJECT}" "${RECORDING_COMMIT}" "$(git -C "${REPO_ROOT}" rev-parse HEAD)" \
    "${RUNNER_IDENTITY}" "${RUNNER_IDENTITY}" "${SHADOW_BUCKET}" "${EVAL_STARTED_EPOCH}" "${EVAL_RC}" \
    "${FETCH_DEADLINE_UTC}" "${PODS_BEFORE_NAME}" "${PODS_AFTER_NAME}" "${before_deadline}" "${lost}" \
    "${RUN_DIR}/${RUN_META_NAME}"
}

collect() {
  local report="gs://${SHADOW_BUCKET}/${SHADOW_REPORT_ROOT}/*/${BUILD_ID}/${REPORT_SUBDIR}/*"
  if [ "${DRY_RUN}" = "true" ]; then
    step "${RUNNER_IDENTITY}" "download the lane report (summary.txt, verdicts.json, replay.json): read-only" \
      gcloud storage cp "${report}" "${OUT_DIR}/${REPORT_SUBDIR}/"
    step "local shell" "write ${OUT_DIR}/${RUN_META_NAME} (build, project, commit, identities, deadline, lease, pod snapshots)" true
    return 0
  fi
  write_run_meta
  gcloud storage cp "${report}" "${RUN_DIR}/${REPORT_SUBDIR}/" || echo "WARNING: no lane report at ${report}; the grade will be invalid" >&2
}

grade() {
  local work="" keep="" night=""
  if [ "${DRY_RUN}" = "true" ]; then
    step "local shell" "grade against the locked ${CRITERIA_FILE} (grade.md, grade.json; prints the outcome word)" \
      python3 "${SCRIPT_DIR}/grade_test_a.py" --run-dir "${OUT_DIR}" --keep-dir "${OUT_DIR}/${TMP_SUBDIR}/tmp.XXXX/${KEEP_NAME}" \
      --newest-night "${OUT_DIR}/${TMP_SUBDIR}/tmp.XXXX/${NEWEST_NIGHT_NAME}"
    return 0
  fi
  if work="$(lane_work_dir)"; then
    keep="${work}/${KEEP_NAME}"
    night="${work}/${NEWEST_NIGHT_NAME}"
  else
    echo "WARNING: the lane's work directory (keep/, newest-night.json) is not under ${RUN_DIR}/${TMP_SUBDIR}; the grade will be invalid" >&2
  fi
  python3 "${SCRIPT_DIR}/grade_test_a.py" --run-dir "${RUN_DIR}" --keep-dir "${keep}" --newest-night "${night}" || true
}

# eval-design.md: the downloaded cache never outlives the run.
delete_fetched_cache() {
  local work
  if [ "${DRY_RUN}" = "true" ]; then
    step "local shell" "delete the fetched cache (eval-design.md: never kept beyond the run)" \
      rm -rf "${OUT_DIR}/${TMP_SUBDIR}/tmp.XXXX/${SEED_CACHE_NAME}"
    return 0
  fi
  if work="$(lane_work_dir)"; then
    rm -rf "${work:?}/${SEED_CACHE_NAME}"
  fi
}

main() {
  parse_args "$@"
  cd "${REPO_ROOT}"
  derive_fetch_deadline
  if [ "${DRY_RUN}" = "true" ]; then
    echo "#5216 test A, DRY RUN: nothing is leased, built, deployed, written or read from GCP."
    echo "Build ${BUILD_ID}; runner and cache reader ${RUNNER_IDENTITY}; shadow bucket ${SHADOW_BUCKET}; project ${POOL_PROJECT}"
    echo "Recording night ${RECORDING_NIGHT}; fetch deadline ${FETCH_DEADLINE_UTC}"
  fi
  preflight_local
  if [ "${#REFUSALS[@]}" -gt 0 ] && [ "${DRY_RUN}" != "true" ]; then
    die "${#REFUSALS[@]} preflight check(s) failed; nothing was leased"
  fi
  preflight_cloud
  if [ "${#REFUSALS[@]}" -gt 0 ] && [ "${DRY_RUN}" != "true" ]; then
    die "${#REFUSALS[@]} preflight check(s) failed; nothing was leased"
  fi
  export_env
  [ "${DRY_RUN}" != "true" ] || print_touch_list
  trap cleanup EXIT INT TERM
  acquire_lease
  deploy
  snapshot_pods "${OUT_DIR}/${PODS_BEFORE_NAME}"
  run_arms
  snapshot_pods "${OUT_DIR}/${PODS_AFTER_NAME}"
  collect
  grade
  if [ "${DRY_RUN}" = "true" ]; then
    step "${RUNNER_IDENTITY} on the leased project" "restore on exit: hack/ci-teardown.sh on the host cluster (bench plants, helm uninstall, CRDs, kube-agents resources, NATS claims; it checks the lease is still this run's first), then release the lease" ./hack/ci-teardown.sh
    delete_fetched_cache
    if [ "${#REFUSALS[@]}" -gt 0 ]; then
      echo "DRY RUN: a real run with these inputs would be REFUSED (${#REFUSALS[@]}):"
      printf '  - %s\n' "${REFUSALS[@]}"
      exit "${EXIT_REFUSED}"
    fi
    echo "DRY RUN: a real run with these inputs would pass preflight."
  fi
}

main "$@"
