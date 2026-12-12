#!/usr/bin/env bash
set -euo pipefail

CASE_ID="${1:?usage: run-kind-case.sh <case-id>}"
OUT_DIR="/workspace/out"
mkdir -p "${OUT_DIR}"

write_result() {
  local passed="$1"
  local score="$2"
  local msg="$3"
  local latency_s="${4:-}"
  if command -v uv >/dev/null 2>&1 && [ -d bench ]; then
    uv run --project bench python3 .evals/format_results.py \
      "$CASE_ID" "$passed" "$score" "$msg" "${OUT_DIR}/results.json" "${OUT_DIR}" "${latency_s}"
  else
    python3 .evals/format_results.py \
      "$CASE_ID" "$passed" "$score" "$msg" "${OUT_DIR}/results.json" "${OUT_DIR}" "${latency_s}"
  fi
}

collect_pod_logs() {
  local ctx="kind-${KIND_CLUSTER_NAME}"
  mkdir -p "${OUT_DIR}/logs"
  {
    kubectl --context "${ctx}" -n kubeagents-system get pods -o wide 2>&1 || true
    kubectl --context "${ctx}" -n kubeagents-system-profiles get pods -o wide 2>&1 || true
  } >"${OUT_DIR}/pods.txt" 2>&1 || true
  {
    for pod in $(kubectl --context "${ctx}" -n kubeagents-system get pods -o name 2>/dev/null | grep -E 'platform-agent-gateway|platform-agent-a2a-gateway' || true); do
      echo "--- containers in ${pod} ---"
      kubectl --context "${ctx}" -n kubeagents-system get "${pod}" -o jsonpath='{range .spec.containers[*]}{.name}{" "}{end}{"\n"}' 2>&1 || true
      for ctr in $(kubectl --context "${ctx}" -n kubeagents-system get "${pod}" -o jsonpath='{range .spec.containers[*]}{.name}{"\n"}{end}' 2>/dev/null || true); do
        echo "--- logs: ${pod} container=${ctr} ---"
        kubectl --context "${ctx}" -n kubeagents-system logs "${pod}" -c "${ctr}" --tail=250 2>&1 || true
      done
    done
  } >"${OUT_DIR}/gateway-logs.txt" 2>&1 || true
  {
    for pod in $(kubectl --context "${ctx}" -n kubeagents-system get pods -l app=litellm -o name 2>/dev/null || true); do
      echo "--- logs: ${pod} ---"
      kubectl --context "${ctx}" -n kubeagents-system logs "${pod}" --all-containers --tail=200 2>&1 || true
    done
  } >"${OUT_DIR}/litellm-logs.txt" 2>&1 || true
  cp -f "${OUT_DIR}/pods.txt" "${OUT_DIR}/gateway-logs.txt" "${OUT_DIR}/litellm-logs.txt" \
    "${OUT_DIR}/bench.log" "${OUT_DIR}/kind-up.log" "${OUT_DIR}/logs/" 2>/dev/null || true
}

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
export GEMINI_API_KEY="${GEMINI_API_KEY:-service-portal-placeholder}"
export KIND_CLUSTER_NAME="kube-agents-eval"
export MODEL_DEFAULT_NAME="${MODEL_DEFAULT_NAME:-gemini-3.8-flash}"

# If invoked standalone (outside a taskSet), bootstrap the kind cluster once.
if ! command -v kubectl >/dev/null 2>&1 || ! kubectl --context "kind-${KIND_CLUSTER_NAME}" -n kubeagents-system get deploy/platform-agent-gateway >/dev/null 2>&1; then
  if ! bash .evals/setup-kind.sh; then
    cp -f /tmp/kind-up.log "${OUT_DIR}/kind-up.log" 2>/dev/null || true
    collect_pod_logs
    write_result false 0.0 "setup-kind.sh failed: $(tail -n 30 /tmp/kind-up.log 2>/dev/null || true)"
    exit 0
  fi
fi
cp -f /tmp/kind-up.log "${OUT_DIR}/kind-up.log" 2>/dev/null || true

# Clean any prior devops-bench results from an earlier task in this warm sandbox.
rm -rf bench/results

API_SERVER_KEY="$(kubectl --context "kind-${KIND_CLUSTER_NAME}" -n kubeagents-system get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}')"
export AGENT_CLUSTER_CONTEXT="kind-${KIND_CLUSTER_NAME}"
export PLATFORM_AGENT_TOKEN="${API_SERVER_KEY}"
export AGENT_TRANSPORT="${AGENT_TRANSPORT:-inject}"
if [ "${AGENT_TRANSPORT}" = "inject" ]; then
  AGENT_INJECT_TOKEN="$(kubectl --context "kind-${KIND_CLUSTER_NAME}" -n kubeagents-system get secret platform-agent-a2a-inject -o go-template='{{index .data "token" | base64decode}}')"
  export AGENT_INJECT_TOKEN
fi
export JUDGE_PROVIDER="gemini"
export JUDGE_MODEL="${MODEL_DEFAULT_NAME}"
export AGENT_API_KEY="${GEMINI_API_KEY}"
export BENCH_TF_ROOT="./tf"
export PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-kind}"
export CLUSTER_NAME="kind"

BENCH_START_SECS="${SECONDS}"
if (cd bench && uv run devops-bench "./tasks/${CASE_ID}" --agent-type kubeagents) >"${OUT_DIR}/bench.log" 2>&1; then
  collect_pod_logs
  write_result true 1.0 "devops-bench ${CASE_ID} passed" "$((SECONDS - BENCH_START_SECS))"
else
  collect_pod_logs
  write_result false 0.0 "devops-bench ${CASE_ID} failed: $(tail -n 30 "${OUT_DIR}/bench.log")" "$((SECONDS - BENCH_START_SECS))"
fi
