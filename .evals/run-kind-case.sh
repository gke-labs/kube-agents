#!/usr/bin/env bash
set -euo pipefail

CASE_ID="${1:?usage: run-kind-case.sh <case-id>}"
OUT_DIR="${EVAL_OUT_DIR:-/out}"
CLUSTER="kube-agents-eval"
CTX="kind-${CLUSTER}"
NS="kubeagents-system"
readonly MOCK_GITHUB_HOST="mock-github.eval.test"
readonly MOCK_GITHUB_FORGE="github"
readonly MOCK_GITHUB_TOKEN="mock-eval-install-value"
readonly MOCK_GITHUB_REPO="eval-org/eval-infra"
readonly SERVICE_PORTAL_CA_CERT="${EVAL_SERVICE_PORTAL_CA_CERT:-/etc/service-portal/ca/tls.crt}"
mkdir -p "${OUT_DIR}/logs"

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
export AGENT_CLUSTER_CONTEXT="${CTX}"
export AGENT_TRANSPORT="${AGENT_TRANSPORT:-inject}"
PLATFORM_AGENT_TOKEN="$(kubectl --context "${CTX}" -n "${NS}" get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}')"
export PLATFORM_AGENT_TOKEN
if [ "${AGENT_TRANSPORT}" = "inject" ]; then
  AGENT_INJECT_TOKEN="$(kubectl --context "${CTX}" -n "${NS}" get secret platform-agent-a2a-inject -o go-template='{{index .data "token" | base64decode}}')"
  export AGENT_INJECT_TOKEN
fi
if AGENT_A2A_DOOR_TOKEN="$(kubectl --context "${CTX}" -n "${NS}" get secret platform-agent-a2a-door -o go-template='{{index .data "token" | base64decode}}' 2>/dev/null)" && [ -n "${AGENT_A2A_DOOR_TOKEN}" ]; then
  export AGENT_A2A_DOOR_TOKEN
fi
AGENT_MODEL="${EVAL_MODEL:-${MODEL_DEFAULT_NAME:-gemini-3.8-flash}}"
export MODEL_DEFAULT_NAME="${AGENT_MODEL#google/}"
export GEMINI_API_KEY="${GEMINI_API_KEY:-service-portal-placeholder}"
export JUDGE_API_KEY="${JUDGE_API_KEY:-${GEMINI_API_KEY}}"
export JUDGE_PROVIDER="${JUDGE_PROVIDER:-gemini}"
# Keep judge model independent of the evaluated agent model (matches hack/ci-eval-pr.sh).
export JUDGE_MODEL="${JUDGE_MODEL_OVERRIDE:-${JUDGE_MODEL:-gemini-3.8-flash}}"
export AGENT_API_KEY="${GEMINI_API_KEY}"
export BENCH_TF_ROOT="./tf" PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-kind}" CLUSTER_NAME="${CLUSTER}"

if [ "${EVAL_MOCK_GITHUB:-0}" = "1" ]; then
  export BENCH_FORGE="${MOCK_GITHUB_FORGE}"
  export BENCH_GITHUB_HOST="${MOCK_GITHUB_HOST}"
  export BENCH_GITHUB_API_ROOT="https://${MOCK_GITHUB_HOST}/api/v3"
  export BENCH_FORGE_CA_FILE="${SERVICE_PORTAL_CA_CERT}"
  export BENCH_GITHUB_TOKEN="${MOCK_GITHUB_TOKEN}"
  export BENCH_GITOPS_REPO="${MOCK_GITHUB_REPO}"
fi

rm -rf bench/results
BENCH_RC=0
(cd bench && uv run devops-bench "./tasks/${CASE_ID}" --agent-type kubeagents) >"${OUT_DIR}/logs/bench.log" 2>&1 || BENCH_RC=$?

cp -f /tmp/kind-up.log "${OUT_DIR}/logs/kind-up.log" 2>/dev/null || true
kubectl --context "${CTX}" -n "${NS}" get pods -o wide >"${OUT_DIR}/logs/pods.txt" 2>&1 || true
kubectl --context "${CTX}" -n "${NS}" logs -l app=litellm --all-containers --tail=200 >"${OUT_DIR}/logs/litellm-logs.txt" 2>&1 || true
kubectl --context "${CTX}" -n "${NS}" logs deploy/platform-agent-gateway --all-containers --tail=250 >"${OUT_DIR}/logs/gateway-logs.txt" 2>&1 || true

RESULT_FILE="$(find bench/results -name results.json -type f 2>/dev/null | head -n 1 || true)"
if [ -n "${RESULT_FILE}" ] && [ -s "${RESULT_FILE}" ]; then
  cp "${RESULT_FILE}" "${OUT_DIR}/results.json"
  exit 0
fi

echo "ERROR: devops-bench produced no results.json for ${CASE_ID} (exit ${BENCH_RC})" >&2
exit "$((BENCH_RC != 0 ? BENCH_RC : 1))"
