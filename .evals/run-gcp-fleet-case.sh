#!/usr/bin/env bash
set -euo pipefail

CASE_ID="${1:?usage: run-gcp-fleet-case.sh <case-id>}"
OUT_DIR="/workspace/out"
mkdir -p "${OUT_DIR}"

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
export GEMINI_API_KEY="${GEMINI_API_KEY:-service-portal-placeholder}"

write_result() {
  local passed="$1"
  local score="$2"
  local msg="$3"
  local latency_s="${4:-}"
  local agent_model="${MODEL_DEFAULT_NAME:-}"
  if command -v uv >/dev/null 2>&1 && [ -d bench ]; then
    uv run --project bench python3 .evals/format_results.py \
      --model "${agent_model}" \
      "$CASE_ID" "$passed" "$score" "$msg" "${OUT_DIR}/results.json" "${OUT_DIR}" "${latency_s}"
  else
    python3 .evals/format_results.py \
      --model "${agent_model}" \
      "$CASE_ID" "$passed" "$score" "$msg" "${OUT_DIR}/results.json" "${OUT_DIR}" "${latency_s}"
  fi
}

collect_pod_logs() {
  local ctx="${AGENT_CLUSTER_CONTEXT:-}"
  [ -n "${ctx}" ] || return 0
  mkdir -p "${OUT_DIR}/logs"
  {
    kubectl --context "${ctx}" -n kubeagents-system get pods -o wide 2>&1 || true
    kubectl --context "${ctx}" -n kubeagents-system-profiles get pods -o wide 2>&1 || true
  } >"${OUT_DIR}/pods.txt" 2>&1 || true
  {
    for pod in $(kubectl --context "${ctx}" -n kubeagents-system get pods -o name 2>/dev/null | grep -E 'platform-agent-gateway|platform-agent-a2a-gateway' || true); do
      for ctr in $(kubectl --context "${ctx}" -n kubeagents-system get "${pod}" -o jsonpath='{range .spec.containers[*]}{.name}{"\n"}{end}' 2>/dev/null || true); do
        echo "--- logs: ${pod} container=${ctr} ---"
        kubectl --context "${ctx}" -n kubeagents-system logs "${pod}" -c "${ctr}" --tail=200 2>&1 || true
      done
    done
  } >"${OUT_DIR}/gateway-logs.txt" 2>&1 || true
  cp -f "${OUT_DIR}/pods.txt" "${OUT_DIR}/gateway-logs.txt" "${OUT_DIR}/bench.log" /tmp/gcp-setup.log "${OUT_DIR}/logs/" 2>/dev/null || true
}

if [ ! -f /tmp/eval-gcp-env.sh ]; then
  if ! bash .evals/setup-gcp-fleet.sh; then
    cp -f /tmp/gcp-setup.log "${OUT_DIR}/gcp-setup.log" 2>/dev/null || true
    write_result false 0.0 "setup-gcp-fleet.sh failed: $(tail -n 30 /tmp/gcp-setup.log 2>/dev/null || true)"
    exit 0
  fi
fi
# shellcheck source=/dev/null
source /tmp/eval-gcp-env.sh
cp -f /tmp/gcp-setup.log "${OUT_DIR}/gcp-setup.log" 2>/dev/null || true

# Clean any prior devops-bench results from an earlier task in this warm sandbox.
rm -rf bench/results

API_SERVER_KEY="$(kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n kubeagents-system get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}')"
export PLATFORM_AGENT_TOKEN="${API_SERVER_KEY}"
export AGENT_TRANSPORT="${AGENT_TRANSPORT:-inject}"
if [ "${AGENT_TRANSPORT}" = "inject" ]; then
  AGENT_INJECT_TOKEN="$(kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n kubeagents-system get secret platform-agent-a2a-inject -o go-template='{{index .data "token" | base64decode}}')"
  export AGENT_INJECT_TOKEN
fi

# Judge runs inside the eval-runner sandbox via Service Portal GEMINI_API_KEY.
export JUDGE_PROVIDER="gemini"
export JUDGE_MODEL="${JUDGE_MODEL:-gemini-3.8-flash}"
export AGENT_API_KEY="${GEMINI_API_KEY}"
export BENCH_TF_ROOT="./tf"
export TF_VAR_reuse_existing_cluster="true"
export TF_VAR_project_id="${PROJECT_ID}"
export TF_VAR_host_cluster_name="${CLUSTER_NAME}"
export TF_VAR_host_cluster_location="${REGION}"

# Ensure ambient context starts on host cluster before task deployer runs.
kubectl config use-context "${AGENT_CLUSTER_CONTEXT}" >/dev/null 2>&1 || true

# Ensure loopback port-forwards bypass the sandbox HTTP_PROXY.
export NO_PROXY="${NO_PROXY:+${NO_PROXY},}127.0.0.1,localhost"
export no_proxy="${no_proxy:+${no_proxy},}127.0.0.1,localhost"

MOCK_PF_PID=""
cleanup_mock_pf() {
  if [ -n "${MOCK_PF_PID}" ]; then
    kill "${MOCK_PF_PID}" 2>/dev/null || true
  fi
}
trap cleanup_mock_pf EXIT

if [ -n "${MOCK_GITHUB_HOST:-}" ] && [ -n "${MOCK_GITHUB_CA_FILE:-}" ] && [ -s "${MOCK_GITHUB_CA_FILE}" ]; then
  MOCK_LOCAL_PORT=28443
  kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n kubeagents-system port-forward svc/github-mock "${MOCK_LOCAL_PORT}:443" >/tmp/mock-github-pf.log 2>&1 &
  MOCK_PF_PID=$!
  mock_ready=0
  for _ in $(seq 1 30); do
    if curl -fsS --cacert "${MOCK_GITHUB_CA_FILE}" --max-time 5 "https://127.0.0.1:${MOCK_LOCAL_PORT}/_mock/healthz" >/dev/null 2>&1; then
      mock_ready=1
      break
    fi
    sleep 0.5
  done
  if [ "${mock_ready}" != "1" ]; then
    write_result false 0.0 "mock-github port-forward failed healthz: $(tail -n 20 /tmp/mock-github-pf.log 2>/dev/null || true)"
    exit 0
  fi
  export BENCH_FORGE="github"
  export BENCH_GITHUB_HOST="${MOCK_GITHUB_HOST}"
  export BENCH_GITHUB_API_ROOT="https://127.0.0.1:${MOCK_LOCAL_PORT}/api/v3"
  export BENCH_FORGE_CA_FILE="${MOCK_GITHUB_CA_FILE}"
  export BENCH_GITHUB_TOKEN="ghs_mock_installation_token_0001"
  export BENCH_GITOPS_REPO="${MOCK_GITHUB_REPO}"
  MOCK_TOKEN_FILE="/tmp/mock-github-token"
  (umask 077 && printf '%s\n' "${BENCH_GITHUB_TOKEN}" > "${MOCK_TOKEN_FILE}")
  export TF_VAR_gitops_repo="${MOCK_GITHUB_REPO}"
  export TF_VAR_bench_gitops_write_token_file="${MOCK_TOKEN_FILE}"
  export TF_VAR_kcc_cluster_name="seeded-a"
  export TF_VAR_kcc_cluster_location="us-central1-a"
  export TF_VAR_kcc_google_service_account="kcc-eval-context@${PROJECT_ID}.iam.gserviceaccount.com"
  export TF_VAR_agent_namespace="kubeagents-system"
  if [ "${CASE_ID}" = "remediation-context-repository-owns-the-fix" ]; then
    TF_VAR_fixture_dir="$(pwd)/bench/tasks/remediation-context-repository-owns-the-fix/fixture"
    export TF_VAR_fixture_dir
  fi
fi

BENCH_START_SECS="${SECONDS}"
if (cd bench && uv run devops-bench "./tasks/${CASE_ID}" --agent-type kubeagents) >"${OUT_DIR}/bench.log" 2>&1; then
  collect_pod_logs
  write_result true 1.0 "devops-bench ${CASE_ID} passed" "$((SECONDS - BENCH_START_SECS))"
else
  collect_pod_logs
  write_result false 0.0 "devops-bench ${CASE_ID} failed: $(tail -n 30 "${OUT_DIR}/bench.log")" "$((SECONDS - BENCH_START_SECS))"
fi
