#!/usr/bin/env bash
set -euo pipefail

readonly LOG_FILE="/tmp/kind-up.log"
readonly KIND_CLUSTER_NAME="kube-agents-eval"
readonly NAMESPACE="kubeagents-system"
readonly IMAGE_NAMESPACE="kube-agents"
readonly LOCAL_REPO_PREFIX="kind.local"
readonly LOCAL_IMAGE_TAG="kind-local"
readonly DEFAULT_MODEL_NAME="gemini-3.8-flash"
readonly PLACEHOLDER_GEMINI_KEY="service-portal-placeholder"
readonly SERVICE_PORTAL_CA_PATH="/etc/service-portal/ca/tls.crt"

readonly KIND_VERSION="v0.27.0"
readonly KUBECTL_VERSION="v1.32.2"
readonly HELM_VERSION="v3.21.4"
readonly UV_INSTALL_URL="https://astral.sh/uv/install.sh"

readonly DOCKER_WAIT_ATTEMPTS=30
readonly DOCKER_WAIT_SLEEP_SECONDS=2
readonly RETRY_ATTEMPTS_APT=4
readonly RETRY_ATTEMPTS_DOWNLOAD=4
readonly RETRY_ATTEMPTS_UV=5
readonly RETRY_ATTEMPTS_PULL=4
readonly CURL_RETRY_COUNT=5
readonly CURL_RETRY_DELAY_SECONDS=2
readonly KIND_WAIT_TIMEOUT="120s"
readonly HELM_TIMEOUT="15m"
readonly ROLLOUT_TIMEOUT="300s"
readonly GATEWAY_RECONCILE_ATTEMPTS=90
readonly GATEWAY_RECONCILE_SLEEP_SECONDS=2
readonly INJECT_WAIT_ATTEMPTS=60
readonly INJECT_WAIT_SLEEP_SECONDS=2
readonly BRIDGE_WAIT_ATTEMPTS=60
readonly BRIDGE_WAIT_SLEEP_SECONDS=3
readonly LOG_TAIL_LINES=60
readonly BRIDGE_LOG_TAIL_LINES=100
readonly API_KEY_HEX_BYTES=32

readonly ALL_IMAGES=(
  platform-agent
  credential-proxy
  agent-sandbox
  k8s-operator
  hermes-bridge
  kube-proxy
  a2a-gateway
  a2a-authcallout
  a2a-worker
  a2a-verifier
  a2a-tools
  a2a-dispatcher
  persona-cluster
  persona-tse
  persona-fleet-audit
  persona-helpers
  persona-helpers-cluster
  persona-project-planner
)

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
export DOCKER_BUILDKIT=1

: >"${LOG_FILE}"

KEY_DIR=""
cleanup() {
  if [ -n "${KEY_DIR}" ]; then
    rm -rf "${KEY_DIR}"
  fi
}
trap cleanup EXIT

on_err() {
  local rc=$?
  echo "ERROR: setup-kind.sh failed (exit ${rc}) at t=${SECONDS}s; tail of ${LOG_FILE}:" >&2
  tail -n "${LOG_TAIL_LINES}" "${LOG_FILE}" >&2 || true
  exit "${rc}"
}
trap on_err ERR

retry_cmd() {
  local max_attempts="$1"
  shift
  local attempt=1
  while true; do
    if "$@"; then
      return 0
    fi
    if [ "${attempt}" -ge "${max_attempts}" ]; then
      return 1
    fi
    local delay=$((attempt * 2 + (RANDOM % 3)))
    echo "WARN: command failed (attempt ${attempt}/${max_attempts}); retrying in ${delay}s: $*" | tee -a "${LOG_FILE}" >&2
    sleep "${delay}"
    attempt=$((attempt + 1))
  done
}

echo "==> [t=${SECONDS}s] installing tools" | tee -a "${LOG_FILE}"
retry_cmd "${RETRY_ATTEMPTS_APT}" apt-get update -qq
retry_cmd "${RETRY_ATTEMPTS_APT}" apt-get install -y -qq --no-install-recommends \
  ca-certificates curl git openssh-client openssl python3 docker.io docker-buildx >/dev/null

for _ in $(seq 1 "${DOCKER_WAIT_ATTEMPTS}"); do
  if docker info >/dev/null 2>&1; then
    break
  fi
  sleep "${DOCKER_WAIT_SLEEP_SECONDS}"
done
if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon at DOCKER_HOST=${DOCKER_HOST:-unset} not reachable" >&2
  exit 1
fi

ARCH="$(dpkg --print-architecture)"
if ! command -v kind >/dev/null 2>&1; then
  curl -fsSL --retry "${CURL_RETRY_COUNT}" --retry-all-errors --retry-delay "${CURL_RETRY_DELAY_SECONDS}" \
    "https://github.com/kubernetes-sigs/kind/releases/download/${KIND_VERSION}/kind-linux-${ARCH}" -o /usr/local/bin/kind
  chmod +x /usr/local/bin/kind
fi
if ! command -v kubectl >/dev/null 2>&1; then
  curl -fsSL --retry "${CURL_RETRY_COUNT}" --retry-all-errors --retry-delay "${CURL_RETRY_DELAY_SECONDS}" \
    "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl
  chmod +x /usr/local/bin/kubectl
fi
if ! command -v helm >/dev/null 2>&1; then
  install_helm() {
    curl -fsSL --retry "${CURL_RETRY_COUNT}" --retry-all-errors --retry-delay "${CURL_RETRY_DELAY_SECONDS}" \
      "https://get.helm.sh/helm-${HELM_VERSION}-linux-${ARCH}.tar.gz" | tar -xz -C /tmp
  }
  retry_cmd "${RETRY_ATTEMPTS_DOWNLOAD}" install_helm
  mv "/tmp/linux-${ARCH}/helm" /usr/local/bin/helm
  chmod +x /usr/local/bin/helm
fi
if ! command -v uv >/dev/null 2>&1; then
  install_uv() {
    curl -LsSf --retry "${CURL_RETRY_COUNT}" --retry-all-errors --retry-delay "${CURL_RETRY_DELAY_SECONDS}" "${UV_INSTALL_URL}" | sh
  }
  retry_cmd "${RETRY_ATTEMPTS_UV}" install_uv
fi

export GEMINI_API_KEY="${GEMINI_API_KEY:-${PLACEHOLDER_GEMINI_KEY}}"
export KIND_CLUSTER_NAME
CTX="kind-${KIND_CLUSTER_NAME}"
MODEL_NAME="${MODEL_DEFAULT_NAME:-${DEFAULT_MODEL_NAME}}"

echo "==> [t=${SECONDS}s] creating kind cluster ${KIND_CLUSTER_NAME}" | tee -a "${LOG_FILE}"
if ! grep -qx "${KIND_CLUSTER_NAME}" <<<"$(kind get clusters 2>/dev/null || true)"; then
  if [ -n "${EVAL_KIND_CONFIG:-}" ] && [ -f "${EVAL_KIND_CONFIG}" ]; then
    kind create cluster --name "${KIND_CLUSTER_NAME}" --config "${EVAL_KIND_CONFIG}" --wait "${KIND_WAIT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
  else
    kind create cluster --name "${KIND_CLUSTER_NAME}" --wait "${KIND_WAIT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
  fi
fi

if [ -n "${EVAL_KIND_TRUST_SCRIPT:-}" ] && [ -f "${EVAL_KIND_TRUST_SCRIPT}" ]; then
  echo "==> [t=${SECONDS}s] applying service portal CA trust + MutatingAdmissionPolicy" | tee -a "${LOG_FILE}"
  sh "${EVAL_KIND_TRUST_SCRIPT}" "${KIND_CLUSTER_NAME}" >>"${LOG_FILE}" 2>&1
  # Exclude pods created by *-a2a-gateway from hostPath CA injection so they pass
  # kube-agents-a2a-gateway-pod ValidatingAdmissionPolicy.
  kubectl --context "${CTX}" patch mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io service-portal-ca-trust --type=json \
    -p '[{"op":"add","path":"/spec/matchConditions/-","value":{"name":"exclude-a2a-gateway-session-pods","expression":"!(request.userInfo.username.startsWith(\"system:serviceaccount:\") && request.userInfo.username.split(\":\")[3].endsWith(\"-a2a-gateway\"))"}}]' >>"${LOG_FILE}" 2>&1
elif [ -f "${SERVICE_PORTAL_CA_PATH}" ]; then
  docker cp -L "${SERVICE_PORTAL_CA_PATH}" "${KIND_CLUSTER_NAME}-control-plane:/usr/local/share/ca-certificates/service-portal.crt"
  docker exec "${KIND_CLUSTER_NAME}-control-plane" sh -c "chmod 0644 /usr/local/share/ca-certificates/service-portal.crt && update-ca-certificates && systemctl restart containerd" >>"${LOG_FILE}" 2>&1
fi

echo "==> [t=${SECONDS}s] pulling prebuilt images from ${EVAL_IMAGE_REGISTRY:-unset}" | tee -a "${LOG_FILE}"
[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "ERROR: EVAL_IMAGE_REGISTRY is not set" | tee -a "${LOG_FILE}" >&2; exit 1; }
COMMIT="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
[ -n "${COMMIT}" ] || { echo "ERROR: unable to determine git commit" | tee -a "${LOG_FILE}" >&2; exit 1; }

LOAD_REFS=()
for name in "${ALL_IMAGES[@]}"; do
  src="${EVAL_IMAGE_REGISTRY}/${IMAGE_NAMESPACE}/${name}:${COMMIT}"
  if ! retry_cmd "${RETRY_ATTEMPTS_PULL}" docker pull "${src}" >>"${LOG_FILE}" 2>&1; then
    echo "ERROR: failed to pull prebuilt image ${src}" | tee -a "${LOG_FILE}" >&2
    exit 1
  fi
  docker tag "${src}" "${LOCAL_REPO_PREFIX}/${name}:${LOCAL_IMAGE_TAG}"
  LOAD_REFS+=("${LOCAL_REPO_PREFIX}/${name}:${LOCAL_IMAGE_TAG}")
done

echo "==> [t=${SECONDS}s] loading ${#LOAD_REFS[@]} images into kind cluster ${KIND_CLUSTER_NAME}" | tee -a "${LOG_FILE}"
kind load docker-image --name "${KIND_CLUSTER_NAME}" "${LOAD_REFS[@]}" >>"${LOG_FILE}" 2>&1

KEY_DIR="$(umask 077 && mktemp -d)"
API_SERVER_KEY="$(kubectl --context "${CTX}" -n "${NAMESPACE}" get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}' 2>/dev/null || true)"
[ -n "${API_SERVER_KEY}" ] || API_SERVER_KEY="$(openssl rand -hex "${API_KEY_HEX_BYTES}")"
ssh-keygen -q -t ed25519 -N '' -C "kube-agents kind sandbox" -f "${KEY_DIR}/id_sandbox"

EXTRA_HELM_ARGS=()
if [ -f "${SERVICE_PORTAL_CA_PATH}" ]; then
  EXTRA_HELM_ARGS+=(--set "litellm.networkPolicy=false")
fi
if [ -n "${EVAL_MAX_SESSIONS:-}" ]; then
  EXTRA_HELM_ARGS+=(--set "platformAgent.harness.tuning.maxSessions=${EVAL_MAX_SESSIONS}")
fi

echo "==> [t=${SECONDS}s] installing kube-agents Helm chart (A2A + inject door, maxSessions=${EVAL_MAX_SESSIONS:-default})" | tee -a "${LOG_FILE}"
helm --kube-context "${CTX}" upgrade --install kube-agents ./charts/kube-agents \
  --namespace "${NAMESPACE}" --create-namespace \
  --set-string "operator.image.repository=${LOCAL_REPO_PREFIX}/k8s-operator" \
  --set-string "operator.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "platformAgent.deployment.image.repository=${LOCAL_REPO_PREFIX}/platform-agent" \
  --set-string "platformAgent.deployment.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "platformAgent.deployment.image.pullPolicy=IfNotPresent" \
  --set-string "agentSandbox.image.repository=${LOCAL_REPO_PREFIX}/agent-sandbox" \
  --set-string "agentSandbox.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "platformAgent.harness.projectId=kind" \
  --set-string "platformAgent.harness.location=kind" \
  --set-string "platformAgent.harness.clusterName=${KIND_CLUSTER_NAME}" \
  --set "platformAgent.harness.experimental.shellSandbox.runtimeClassName=" \
  --set "platformAgent.harness.hermes.dashboardEnabled=false" \
  --set "platformAgent.harness.tuning.busReplicas=1" \
  --set "platformAgent.credentials.create=true" \
  --set-string "platformAgent.credentials.data.API_SERVER_KEY=${API_SERVER_KEY}" \
  --set-string "platformAgent.credentials.data.GEMINI_API_KEY=${GEMINI_API_KEY}" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PRIVATE_KEY=${KEY_DIR}/id_sandbox" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PUBLIC_KEY=${KEY_DIR}/id_sandbox.pub" \
  --set-string "litellm.modelProvider=gemini" \
  --set-string "litellm.modelDefaultName=${MODEL_NAME}" \
  --set "litellm.replicaCount=1" \
  --set-string "litellm.resources.requests.memory=256Mi" \
  --set-string "litellm.resources.limits.memory=1Gi" \
  --set "litellm.podDisruptionBudget.enabled=false" \
  --set "litellm.topologySpread.enabled=false" \
  --set "operator.podDisruptionBudget.enabled=false" \
  --set "operator.topologySpread.enabled=false" \
  --set "profiles.cluster.enabled=true" \
  --set "profiles.cluster.concurrency=2" \
  --set-string "profiles.cluster.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-cluster" \
  --set-string "profiles.cluster.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.cluster.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.cluster.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set "profiles.tse.enabled=true" \
  --set "profiles.tse.concurrency=1" \
  --set-string "profiles.tse.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-tse" \
  --set-string "profiles.tse.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.tse.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.tse.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.fleetAudit.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-fleet-audit" \
  --set-string "profiles.fleetAudit.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.fleetAudit.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.fleetAudit.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.helpers.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-helpers" \
  --set-string "profiles.helpers.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.helpers.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.helpers.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.helpersCluster.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-helpers-cluster" \
  --set-string "profiles.helpersCluster.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.helpersCluster.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.helpersCluster.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.projectPlanner.persona.image.repository=${LOCAL_REPO_PREFIX}/persona-project-planner" \
  --set-string "profiles.projectPlanner.persona.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "profiles.projectPlanner.harness.image.repository=${LOCAL_REPO_PREFIX}/a2a-worker" \
  --set-string "profiles.projectPlanner.harness.image.tag=${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[0].name=A2A_GATEWAY_IMAGE" \
  --set-string "operator.extraEnv[0].value=${LOCAL_REPO_PREFIX}/a2a-gateway:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[1].name=A2A_CALLOUT_IMAGE" \
  --set-string "operator.extraEnv[1].value=${LOCAL_REPO_PREFIX}/a2a-authcallout:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[2].name=A2A_WORKER_IMAGE" \
  --set-string "operator.extraEnv[2].value=${LOCAL_REPO_PREFIX}/a2a-worker:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[3].name=A2A_VERIFIER_IMAGE" \
  --set-string "operator.extraEnv[3].value=${LOCAL_REPO_PREFIX}/a2a-verifier:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[4].name=A2A_TOOLS_IMAGE" \
  --set-string "operator.extraEnv[4].value=${LOCAL_REPO_PREFIX}/a2a-tools:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[5].name=A2A_INJECT_BACKEND" \
  --set-string "operator.extraEnv[5].value=true" \
  --set-string "operator.extraEnv[6].name=A2A_BRIDGE_IMAGE" \
  --set-string "operator.extraEnv[6].value=${LOCAL_REPO_PREFIX}/hermes-bridge:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[7].name=A2A_BRIDGE_CONCURRENCY" \
  --set-string "operator.extraEnv[7].value=2" \
  --set-string "operator.extraEnv[8].name=A2A_CARD_STOP" \
  --set-string "operator.extraEnv[8].value=true" \
  --set-string "operator.extraEnv[9].name=A2A_GATEWAY_ELECTION" \
  --set-string "operator.extraEnv[9].value=true" \
  --set-string "operator.extraEnv[10].name=A2A_DISPATCHER_IMAGE" \
  --set-string "operator.extraEnv[10].value=${LOCAL_REPO_PREFIX}/a2a-dispatcher:${LOCAL_IMAGE_TAG}" \
  --set-string "operator.extraEnv[11].name=A2A_AGENT_DOOR" \
  --set-string "operator.extraEnv[11].value=true" \
  --set-string "operator.extraEnv[12].name=KUBE_PROXY_IMAGE" \
  --set-string "operator.extraEnv[12].value=${LOCAL_REPO_PREFIX}/kube-proxy:${LOCAL_IMAGE_TAG}" \
  "${EXTRA_HELM_ARGS[@]}" \
  --wait --timeout "${HELM_TIMEOUT}" >>"${LOG_FILE}" 2>&1

kubectl --context "${CTX}" -n "${NAMESPACE}" patch platformagent platform-agent --type merge \
  -p '{"spec":{"deployment":{"resources":{"requests":{"cpu":"250m","memory":"1Gi"},"limits":{"memory":"3Gi"}}}}}' >>"${LOG_FILE}" 2>&1

echo "==> [t=${SECONDS}s] waiting for litellm, InferenceKeysServed, and core workloads" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/litellm --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" wait --for=condition=Ready pod -l app=litellm --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" wait --for=condition=InferenceKeysServed=True platformagent/platform-agent --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1

gateway_reconciled=0
for _ in $(seq 1 "${GATEWAY_RECONCILE_ATTEMPTS}"); do
  has_key="$(kubectl --context "${CTX}" -n "${NAMESPACE}" get deployment platform-agent-gateway -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="LITELLM_API_KEY")].name}' 2>/dev/null || true)"
  if [ "${has_key}" = "LITELLM_API_KEY" ]; then
    gateway_reconciled=1
    break
  fi
  sleep "${GATEWAY_RECONCILE_SLEEP_SECONDS}"
done
[ "${gateway_reconciled}" = "1" ] || { echo "ERROR: platform-agent-gateway did not reconcile LITELLM_API_KEY" | tee -a "${LOG_FILE}" >&2; exit 1; }

echo "==> [t=${SECONDS}s] waiting for A2A bus, callout, gateway, verifier, and agent workloads" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status statefulset/platform-agent-a2a-nats --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-callout --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-credential-proxy --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-gateway --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status statefulset/platform-agent-shell --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-gateway --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-verifier --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1

echo "==> [t=${SECONDS}s] waiting for platform-agent-a2a-inject service and secret" | tee -a "${LOG_FILE}"
inject_ready=0
for _ in $(seq 1 "${INJECT_WAIT_ATTEMPTS}"); do
  if kubectl --context "${CTX}" -n "${NAMESPACE}" get service/platform-agent-a2a-inject secret/platform-agent-a2a-inject >/dev/null 2>&1; then
    inject_ready=1
    break
  fi
  sleep "${INJECT_WAIT_SLEEP_SECONDS}"
done
[ "${inject_ready}" = "1" ] || { echo "ERROR: platform-agent-a2a-inject service/secret did not appear" | tee -a "${LOG_FILE}" >&2; exit 1; }

echo "==> [t=${SECONDS}s] waiting for hermes-bridge sidecar to consume platform tasks" | tee -a "${LOG_FILE}"
bridge_ready=0
for _ in $(seq 1 "${BRIDGE_WAIT_ATTEMPTS}"); do
  if kubectl --context "${CTX}" -n "${NAMESPACE}" logs deployment/platform-agent-gateway -c hermes-bridge --tail="${BRIDGE_LOG_TAIL_LINES}" 2>/dev/null \
     | grep -F '"msg":"hermes bridge consuming"' | grep -qF '"profile":"platform"'; then
    bridge_ready=1
    break
  fi
  sleep "${BRIDGE_WAIT_SLEEP_SECONDS}"
done
if [ "${bridge_ready}" != "1" ]; then
  echo "ERROR: hermes-bridge sidecar did not start consuming platform tasks" | tee -a "${LOG_FILE}" >&2
  kubectl --context "${CTX}" -n "${NAMESPACE}" get pods -A >>"${LOG_FILE}" 2>&1 || true
  kubectl --context "${CTX}" -n "${NAMESPACE}" logs deployment/platform-agent-gateway -c hermes-bridge --tail="${BRIDGE_LOG_TAIL_LINES}" >>"${LOG_FILE}" 2>&1 || true
  exit 1
fi

echo "==> [t=${SECONDS}s] syncing bench virtualenv" | tee -a "${LOG_FILE}"
sync_bench_uv() {
  (cd bench && uv sync) >>"${LOG_FILE}" 2>&1
}
retry_cmd "${RETRY_ATTEMPTS_DOWNLOAD}" sync_bench_uv

echo "==> [t=${SECONDS}s] warm kind sandbox ready (A2A + inject door active)" | tee -a "${LOG_FILE}"
