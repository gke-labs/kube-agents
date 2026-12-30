#!/usr/bin/env bash
set -euo pipefail

CASE_ID="${1:?usage: run-kind-case.sh <case-id>}"
OUT_DIR="${EVAL_OUT_DIR:-/out}"
CLUSTER="kube-agents-eval"
CTX="kind-${CLUSTER}"
NS="kubeagents-system"
readonly GITEA_FORGE_VALUE="gitea"
readonly GITEA_SERVICE="gitea"
readonly GITEA_PORT="3000"
readonly GITEA_SCHEME="http"
readonly GITEA_LOOPBACK_ADDR="127.0.0.1"
readonly GITEA_LOCAL_PORT="13000"
readonly GITEA_HOST="${GITEA_SERVICE}.${NS}.svc.cluster.local"
readonly GITEA_ORG="eval"
readonly GITEA_REPO="fleet-gitops"
readonly GITEA_BOT_USER="platform-agent"
readonly GITEA_TOKEN_SECRET="gitea-forge-token"
readonly GITEA_READY_ATTEMPTS=20
readonly LOOPBACK_NO_PROXY="127.0.0.1,localhost"
mkdir -p "${OUT_DIR}/logs"

GITEA_PF_PID=""
cleanup() {
  if [ -n "${GITEA_PF_PID}" ]; then
    kill "${GITEA_PF_PID}" 2>/dev/null || true
    wait "${GITEA_PF_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT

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

if kubectl --context "${CTX}" -n "${NS}" get "svc/${GITEA_SERVICE}" >/dev/null 2>&1; then
  export NO_PROXY="${NO_PROXY:+${NO_PROXY},}${LOOPBACK_NO_PROXY}"
  export no_proxy="${no_proxy:+${no_proxy},}${LOOPBACK_NO_PROXY}"
  kubectl --context "${CTX}" -n "${NS}" port-forward "svc/${GITEA_SERVICE}" "${GITEA_LOCAL_PORT}:${GITEA_PORT}" >/dev/null 2>&1 &
  GITEA_PF_PID=$!
  gitea_api_url="${GITEA_SCHEME}://${GITEA_LOOPBACK_ADDR}:${GITEA_LOCAL_PORT}/api/v1"
  gitea_ready=0
  for _ in $(seq 1 "${GITEA_READY_ATTEMPTS}"); do
    if curl -fsS --noproxy '*' "${gitea_api_url}/version" >/dev/null 2>&1; then
      gitea_ready=1; break
    fi
    sleep 1
  done
  [ "${gitea_ready}" = "1" ] || { echo "ERROR: Gitea port-forward did not become ready" >&2; exit 1; }

  BENCH_GITEA_TOKEN="$(kubectl --context "${CTX}" -n "${NS}" get secret "${GITEA_TOKEN_SECRET}" -o 'go-template={{index .data "token" | base64decode}}')"
  export BENCH_FORGE="${GITEA_FORGE_VALUE}"
  export BENCH_GITEA_HOST="${GITEA_HOST}:${GITEA_PORT}"
  export BENCH_GITEA_API_ROOT="${gitea_api_url}"
  export BENCH_GITEA_TOKEN
  export BENCH_GITEA_AGENT_LOGIN="${GITEA_BOT_USER}"
  export BENCH_GITOPS_REPO="${GITEA_ORG}/${GITEA_REPO}"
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
