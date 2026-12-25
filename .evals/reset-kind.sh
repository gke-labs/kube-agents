#!/usr/bin/env bash
set -euo pipefail

readonly CLUSTER="kube-agents-eval"
readonly CTX="kind-${CLUSTER}"
readonly NS="kubeagents-system"
readonly ROLLOUT_TIMEOUT="30s"
readonly GITEA_SERVICE="gitea"
readonly GITEA_PORT="3000"
readonly GITEA_SCHEME="http"
readonly GITEA_LOOPBACK_ADDR="127.0.0.1"
readonly GITEA_LOCAL_PORT="13000"
readonly GITEA_ORG="eval"
readonly GITEA_REPO="fleet-gitops"
readonly GITEA_TOKEN_SECRET="gitea-forge-token"
readonly GITEA_READY_ATTEMPTS=20
readonly GITEA_SEED_SCRIPT=".evals/gitea_seed.py"
readonly DEMO_NS="demo-app"
readonly DEMO_WORKLOAD="checkout-gateway"
# Keep in step with .evals/setup-kind.sh (preloaded in kindest/node:v1.32.2).
readonly DEMO_PAUSE_IMAGE="registry.k8s.io/pause:3.10"

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"

GITEA_PF_PID=""
WORK_DIR=""
cleanup() {
  if [ -n "${GITEA_PF_PID}" ]; then
    kill "${GITEA_PF_PID}" 2>/dev/null || true
    wait "${GITEA_PF_PID}" 2>/dev/null || true
  fi
  if [ -n "${WORK_DIR}" ]; then
    rm -rf "${WORK_DIR}" || true
  fi
}
trap cleanup EXIT

kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-a2a-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/litellm --timeout="${ROLLOUT_TIMEOUT}" >/dev/null

if kubectl --context "${CTX}" -n "${NS}" get "deploy/${GITEA_SERVICE}" >/dev/null 2>&1; then
  kubectl --context "${CTX}" -n "${NS}" rollout status "deploy/${GITEA_SERVICE}" --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
  kubectl --context "${CTX}" -n "${DEMO_NS}" delete poddisruptionbudget --all --ignore-not-found >/dev/null 2>&1 || true

  WORK_DIR="$(umask 077 && mktemp -d)"
  python3 "${GITEA_SEED_SCRIPT}" render-manifest \
    --namespace "${DEMO_NS}" \
    --workload "${DEMO_WORKLOAD}" \
    --pause-image "${DEMO_PAUSE_IMAGE}" >"${WORK_DIR}/${DEMO_WORKLOAD}.yaml"
  kubectl --context "${CTX}" create namespace "${DEMO_NS}" --dry-run=client -o yaml \
    | kubectl --context "${CTX}" apply -f - >/dev/null
  kubectl --context "${CTX}" apply -f "${WORK_DIR}/${DEMO_WORKLOAD}.yaml" >/dev/null

  kubectl --context "${CTX}" -n "${NS}" get secret "${GITEA_TOKEN_SECRET}" \
    -o 'go-template={{index .data "token" | base64decode}}' >"${WORK_DIR}/token"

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
  [ "${gitea_ready}" = "1" ] || { echo "ERROR: Gitea port-forward did not become ready during reset" >&2; exit 1; }

  python3 "${GITEA_SEED_SCRIPT}" reset \
    --api-url "${gitea_api_url}" \
    --token-file "${WORK_DIR}/token" \
    --org "${GITEA_ORG}" \
    --repo "${GITEA_REPO}" \
    --seed-path "clusters/${CLUSTER}/${DEMO_NS}/${DEMO_WORKLOAD}.yaml" \
    --seed-file "${WORK_DIR}/${DEMO_WORKLOAD}.yaml"
fi
