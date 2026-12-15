#!/usr/bin/env bash
set -euo pipefail

readonly DEFAULT_OUT_DIR="/out"
readonly KIND_CLUSTER_NAME="kube-agents-eval"
readonly NAMESPACE="kubeagents-system"
readonly PROFILES_NAMESPACE="kubeagents-system-profiles"
readonly DEFAULT_MODEL_NAME="gemini-3.8-flash"
readonly PLACEHOLDER_GEMINI_KEY="service-portal-placeholder"
readonly DEFAULT_AGENT_TRANSPORT="inject"
readonly KIND_SETUP_LOG="/tmp/kind-up.log"
readonly GATEWAY_LOG_TAIL_LINES=250
readonly LITELLM_LOG_TAIL_LINES=200

CASE_ID="${1:?usage: run-kind-case.sh <case-id>}"
OUT_DIR="${EVAL_OUT_DIR:-${DEFAULT_OUT_DIR}}"
mkdir -p "${OUT_DIR}"

collect_pod_logs() {
  local ctx="kind-${KIND_CLUSTER_NAME}"
  mkdir -p "${OUT_DIR}/logs"
  {
    kubectl --context "${ctx}" -n "${NAMESPACE}" get pods -o wide 2>&1 || true
    kubectl --context "${ctx}" -n "${PROFILES_NAMESPACE}" get pods -o wide 2>&1 || true
  } >"${OUT_DIR}/pods.txt" 2>&1 || true
  {
    for pod in $(kubectl --context "${ctx}" -n "${NAMESPACE}" get pods -o name 2>/dev/null | grep -E 'platform-agent-gateway|platform-agent-a2a-gateway' || true); do
      echo "--- containers in ${pod} ---"
      kubectl --context "${ctx}" -n "${NAMESPACE}" get "${pod}" -o jsonpath='{range .spec.containers[*]}{.name}{" "}{end}{"\n"}' 2>&1 || true
      for ctr in $(kubectl --context "${ctx}" -n "${NAMESPACE}" get "${pod}" -o jsonpath='{range .spec.containers[*]}{.name}{"\n"}{end}' 2>/dev/null || true); do
        echo "--- logs: ${pod} container=${ctr} ---"
        kubectl --context "${ctx}" -n "${NAMESPACE}" logs "${pod}" -c "${ctr}" --tail="${GATEWAY_LOG_TAIL_LINES}" 2>&1 || true
      done
    done
  } >"${OUT_DIR}/gateway-logs.txt" 2>&1 || true
  {
    for pod in $(kubectl --context "${ctx}" -n "${NAMESPACE}" get pods -l app=litellm -o name 2>/dev/null || true); do
      echo "--- logs: ${pod} ---"
      kubectl --context "${ctx}" -n "${NAMESPACE}" logs "${pod}" --all-containers --tail="${LITELLM_LOG_TAIL_LINES}" 2>&1 || true
    done
  } >"${OUT_DIR}/litellm-logs.txt" 2>&1 || true
  cp -f "${OUT_DIR}/pods.txt" "${OUT_DIR}/gateway-logs.txt" "${OUT_DIR}/litellm-logs.txt" \
    "${OUT_DIR}/bench.log" "${OUT_DIR}/kind-up.log" "${OUT_DIR}/logs/" 2>/dev/null || true
}

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
export GEMINI_API_KEY="${GEMINI_API_KEY:-${PLACEHOLDER_GEMINI_KEY}}"
export KIND_CLUSTER_NAME
export MODEL_DEFAULT_NAME="${MODEL_DEFAULT_NAME:-${DEFAULT_MODEL_NAME}}"

# If invoked standalone (outside a warm evalSet), bootstrap the kind cluster once.
if ! command -v kubectl >/dev/null 2>&1 || ! kubectl --context "kind-${KIND_CLUSTER_NAME}" -n "${NAMESPACE}" get deploy/platform-agent-gateway >/dev/null 2>&1; then
  if ! bash .evals/setup-kind.sh; then
    cp -f "${KIND_SETUP_LOG}" "${OUT_DIR}/kind-up.log" 2>/dev/null || true
    collect_pod_logs
    exit 1
  fi
fi
cp -f "${KIND_SETUP_LOG}" "${OUT_DIR}/kind-up.log" 2>/dev/null || true

# Clean any prior devops-bench results from an earlier task in this warm sandbox.
rm -rf bench/results

API_SERVER_KEY="$(kubectl --context "kind-${KIND_CLUSTER_NAME}" -n "${NAMESPACE}" get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}')"
export AGENT_CLUSTER_CONTEXT="kind-${KIND_CLUSTER_NAME}"
export PLATFORM_AGENT_TOKEN="${API_SERVER_KEY}"
export AGENT_TRANSPORT="${AGENT_TRANSPORT:-${DEFAULT_AGENT_TRANSPORT}}"
if [ "${AGENT_TRANSPORT}" = "inject" ]; then
  AGENT_INJECT_TOKEN="$(kubectl --context "kind-${KIND_CLUSTER_NAME}" -n "${NAMESPACE}" get secret platform-agent-a2a-inject -o go-template='{{index .data "token" | base64decode}}')"
  export AGENT_INJECT_TOKEN
fi
export JUDGE_PROVIDER="gemini"
export JUDGE_MODEL="${MODEL_DEFAULT_NAME}"
export AGENT_API_KEY="${GEMINI_API_KEY}"
export BENCH_TF_ROOT="./tf"
export PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-kind}"
export CLUSTER_NAME="kind"

BENCH_RC=0
if ! (cd bench && uv run devops-bench "./tasks/${CASE_ID}" --agent-type kubeagents) >"${OUT_DIR}/bench.log" 2>&1; then
  BENCH_RC=$?
fi
collect_pod_logs

# Copy devops-bench's native results.json so eval-runner ingests it directly.
RESULT_FILE="$(find bench/results -name results.json -type f 2>/dev/null | head -n 1 || true)"
if [ -n "${RESULT_FILE}" ] && [ -s "${RESULT_FILE}" ]; then
  cp "${RESULT_FILE}" "${OUT_DIR}/results.json"
  exit 0
fi

echo "ERROR: devops-bench produced no results.json for ${CASE_ID} (exit ${BENCH_RC})" >&2
exit "${BENCH_RC:-1}"
