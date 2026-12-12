#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"

LOG_FILE="/tmp/kind-up.log"
: >"${LOG_FILE}"

on_err() {
  local rc=$?
  echo "ERROR: setup-kind.sh failed (exit ${rc}) at t=${SECONDS}s; tail of ${LOG_FILE}:" >&2
  tail -n 60 "${LOG_FILE}" >&2 || true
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
    local delay=$(( attempt * 2 + (RANDOM % 3) ))
    echo "WARN: command failed (attempt ${attempt}/${max_attempts}); retrying in ${delay}s: $*" | tee -a "${LOG_FILE}" >&2
    sleep "${delay}"
    attempt=$((attempt + 1))
  done
}

echo "==> [t=${SECONDS}s] installing tools" | tee -a "${LOG_FILE}"
retry_cmd 4 apt-get update -qq
retry_cmd 4 apt-get install -y -qq --no-install-recommends \
  ca-certificates curl git openssh-client openssl python3 docker.io docker-buildx >/dev/null
export DOCKER_BUILDKIT=1

# Wait for DinD sidecar
for _ in $(seq 1 30); do
  if docker info >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon at DOCKER_HOST=${DOCKER_HOST:-unset} not reachable" >&2
  exit 1
fi

ARCH="$(dpkg --print-architecture)"
if ! command -v kind >/dev/null 2>&1; then
  curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 \
    "https://github.com/kubernetes-sigs/kind/releases/download/v0.27.0/kind-linux-${ARCH}" -o /usr/local/bin/kind
  chmod +x /usr/local/bin/kind
fi
if ! command -v kubectl >/dev/null 2>&1; then
  KUBECTL_VER="v1.32.2"
  curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 \
    "https://dl.k8s.io/release/${KUBECTL_VER}/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl
  chmod +x /usr/local/bin/kubectl
fi
if ! command -v helm >/dev/null 2>&1; then
  install_helm() {
    curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 \
      "https://get.helm.sh/helm-v3.21.4-linux-${ARCH}.tar.gz" | tar -xz -C /tmp
  }
  retry_cmd 4 install_helm
  mv "/tmp/linux-${ARCH}/helm" /usr/local/bin/helm
  chmod +x /usr/local/bin/helm
fi
if ! command -v uv >/dev/null 2>&1; then
  install_uv() {
    curl -LsSf --retry 5 --retry-all-errors --retry-delay 2 https://astral.sh/uv/install.sh | sh
  }
  retry_cmd 5 install_uv
fi

export GEMINI_API_KEY="${GEMINI_API_KEY:-service-portal-placeholder}"
export KIND_CLUSTER_NAME="kube-agents-eval"
CTX="kind-${KIND_CLUSTER_NAME}"
NAMESPACE="kubeagents-system"
MODEL_NAME="${MODEL_DEFAULT_NAME:-gemini-3.8-flash}"
SERVICE_PORTAL_CA="/etc/service-portal/ca/tls.crt"

# Create the kind cluster with MutatingAdmissionPolicy enabled (via EVAL_KIND_CONFIG)
# and install the service portal CA + MutatingAdmissionPolicy (via EVAL_KIND_TRUST_SCRIPT)
# so every pod in kubeagents-system (including LiteLLM) trusts service portal TLS on first boot.
echo "==> [t=${SECONDS}s] creating kind cluster ${KIND_CLUSTER_NAME}" | tee -a "${LOG_FILE}"
if ! grep -qx "${KIND_CLUSTER_NAME}" <<<"$(kind get clusters 2>/dev/null || true)"; then
  if [ -n "${EVAL_KIND_CONFIG:-}" ] && [ -f "${EVAL_KIND_CONFIG}" ]; then
    kind create cluster --name "${KIND_CLUSTER_NAME}" --config "${EVAL_KIND_CONFIG}" --wait 120s >>"${LOG_FILE}" 2>&1
  else
    kind create cluster --name "${KIND_CLUSTER_NAME}" --wait 120s >>"${LOG_FILE}" 2>&1
  fi
fi

if [ -n "${EVAL_KIND_TRUST_SCRIPT:-}" ] && [ -f "${EVAL_KIND_TRUST_SCRIPT}" ]; then
  echo "==> [t=${SECONDS}s] applying service portal CA trust + MutatingAdmissionPolicy" | tee -a "${LOG_FILE}"
  sh "${EVAL_KIND_TRUST_SCRIPT}" "${KIND_CLUSTER_NAME}" >>"${LOG_FILE}" 2>&1
  # Exclude pods created by *-a2a-gateway from hostPath CA injection so they pass
  # kube-agents-a2a-gateway-pod ValidatingAdmissionPolicy (a2a-worker already has
  # the service portal CA baked into its image).
  map_conditions="$(kubectl --context "${CTX}" get mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io service-portal-ca-trust -o jsonpath='{.spec.matchConditions[*].name}' 2>/dev/null || true)"
  if ! grep -qw exclude-a2a-gateway-session-pods <<<"${map_conditions}"; then
    kubectl --context "${CTX}" patch mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io service-portal-ca-trust --type=json \
      -p '[{"op":"add","path":"/spec/matchConditions/-","value":{"name":"exclude-a2a-gateway-session-pods","expression":"!(request.userInfo.username.startsWith(\"system:serviceaccount:\") && request.userInfo.username.split(\":\")[3].endsWith(\"-a2a-gateway\"))"}}]' >>"${LOG_FILE}" 2>&1
  fi
elif [ -f "${SERVICE_PORTAL_CA}" ]; then
  docker cp -L "${SERVICE_PORTAL_CA}" "${KIND_CLUSTER_NAME}-control-plane:/usr/local/share/ca-certificates/service-portal.crt"
  docker exec "${KIND_CLUSTER_NAME}-control-plane" sh -c "chmod 0644 /usr/local/share/ca-certificates/service-portal.crt && update-ca-certificates && systemctl restart containerd" >>"${LOG_FILE}" 2>&1
fi

ALL_IMAGES=(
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
  a2a-console
  a2a-dispatcher
  persona-cluster
  persona-tse
  persona-fleet-audit
)

# Pull prebuilt images from EVAL_IMAGE_REGISTRY so we skip docker build.
echo "==> [t=${SECONDS}s] pulling prebuilt images from ${EVAL_IMAGE_REGISTRY:-unset}" | tee -a "${LOG_FILE}"
[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "ERROR: EVAL_IMAGE_REGISTRY is not set" | tee -a "${LOG_FILE}" >&2; exit 1; }
COMMIT="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
[ -n "${COMMIT}" ] || { echo "ERROR: unable to determine git commit" | tee -a "${LOG_FILE}" >&2; exit 1; }

TAG="kind-local"
LOAD_REFS=()
for name in "${ALL_IMAGES[@]}"; do
  src="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${COMMIT}"
  if ! retry_cmd 4 docker pull "${src}" >>"${LOG_FILE}" 2>&1; then
    echo "ERROR: failed to pull prebuilt image ${src}; refusing to cold-build inside task sandbox" | tee -a "${LOG_FILE}" >&2
    exit 1
  fi
  docker tag "${src}" "kind.local/${name}:${TAG}"
  LOAD_REFS+=("kind.local/${name}:${TAG}")
done

echo "==> [t=${SECONDS}s] loading ${#LOAD_REFS[@]} images into kind cluster ${KIND_CLUSTER_NAME}" | tee -a "${LOG_FILE}"
kind load docker-image --name "${KIND_CLUSTER_NAME}" "${LOAD_REFS[@]}" >>"${LOG_FILE}" 2>&1

# Generate credentials once per kind cluster
KEY_DIR="$(umask 077 && mktemp -d)"
trap 'rm -rf "${KEY_DIR}"' EXIT
API_SERVER_KEY="$(kubectl --context "${CTX}" -n "${NAMESPACE}" get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}' 2>/dev/null || true)"
[ -n "${API_SERVER_KEY}" ] || API_SERVER_KEY="$(openssl rand -hex 32)"
ssh-keygen -q -t ed25519 -N '' -C "kube-agents kind sandbox" -f "${KEY_DIR}/id_sandbox"

EXTRA_HELM_ARGS=()
if [ -f "${SERVICE_PORTAL_CA}" ]; then
  EXTRA_HELM_ARGS+=(--set "litellm.networkPolicy=false")
fi
if [ -n "${EVAL_MAX_SESSIONS:-}" ]; then
  EXTRA_HELM_ARGS+=(--set "platformAgent.harness.tuning.maxSessions=${EVAL_MAX_SESSIONS}")
fi

echo "==> [t=${SECONDS}s] installing kube-agents Helm chart (A2A + inject door, maxSessions=${EVAL_MAX_SESSIONS:-default})" | tee -a "${LOG_FILE}"
helm --kube-context "${CTX}" upgrade --install kube-agents ./charts/kube-agents \
  --namespace "${NAMESPACE}" --create-namespace \
  --set-string "operator.image.repository=kind.local/k8s-operator" \
  --set-string "operator.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.repository=kind.local/platform-agent" \
  --set-string "platformAgent.deployment.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.pullPolicy=IfNotPresent" \
  --set-string "agentSandbox.image.repository=kind.local/agent-sandbox" \
  --set-string "agentSandbox.image.tag=${TAG}" \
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
  --set-string "profiles.cluster.persona.image.repository=kind.local/persona-cluster" \
  --set-string "profiles.cluster.persona.image.tag=${TAG}" \
  --set-string "profiles.cluster.harness.image.repository=kind.local/a2a-worker" \
  --set-string "profiles.cluster.harness.image.tag=${TAG}" \
  --set "profiles.tse.enabled=true" \
  --set "profiles.tse.concurrency=1" \
  --set-string "profiles.tse.persona.image.repository=kind.local/persona-tse" \
  --set-string "profiles.tse.persona.image.tag=${TAG}" \
  --set-string "profiles.tse.harness.image.repository=kind.local/a2a-worker" \
  --set-string "profiles.tse.harness.image.tag=${TAG}" \
  --set-string "profiles.fleetAudit.persona.image.repository=kind.local/persona-fleet-audit" \
  --set-string "profiles.fleetAudit.persona.image.tag=${TAG}" \
  --set-string "profiles.fleetAudit.harness.image.repository=kind.local/a2a-worker" \
  --set-string "profiles.fleetAudit.harness.image.tag=${TAG}" \
  --set-string "operator.extraEnv[0].name=A2A_GATEWAY_IMAGE" \
  --set-string "operator.extraEnv[0].value=kind.local/a2a-gateway:${TAG}" \
  --set-string "operator.extraEnv[1].name=A2A_CALLOUT_IMAGE" \
  --set-string "operator.extraEnv[1].value=kind.local/a2a-authcallout:${TAG}" \
  --set-string "operator.extraEnv[2].name=A2A_WORKER_IMAGE" \
  --set-string "operator.extraEnv[2].value=kind.local/a2a-worker:${TAG}" \
  --set-string "operator.extraEnv[3].name=A2A_VERIFIER_IMAGE" \
  --set-string "operator.extraEnv[3].value=kind.local/a2a-verifier:${TAG}" \
  --set-string "operator.extraEnv[4].name=A2A_CONSOLE_IMAGE" \
  --set-string "operator.extraEnv[4].value=kind.local/a2a-console:${TAG}" \
  --set-string "operator.extraEnv[5].name=A2A_INJECT_BACKEND" \
  --set-string "operator.extraEnv[5].value=true" \
  --set-string "operator.extraEnv[6].name=A2A_BRIDGE_IMAGE" \
  --set-string "operator.extraEnv[6].value=kind.local/hermes-bridge:${TAG}" \
  --set-string "operator.extraEnv[7].name=A2A_BRIDGE_CONCURRENCY" \
  --set-string "operator.extraEnv[7].value=2" \
  --set-string "operator.extraEnv[8].name=A2A_CARD_STOP" \
  --set-string "operator.extraEnv[8].value=true" \
  --set-string "operator.extraEnv[9].name=A2A_GATEWAY_ELECTION" \
  --set-string "operator.extraEnv[9].value=true" \
  --set-string "operator.extraEnv[10].name=A2A_DISPATCHER_IMAGE" \
  --set-string "operator.extraEnv[10].value=kind.local/a2a-dispatcher:${TAG}" \
  --set-string "operator.extraEnv[11].name=A2A_AGENT_DOOR" \
  --set-string "operator.extraEnv[11].value=true" \
  "${EXTRA_HELM_ARGS[@]}" \
  --wait --timeout 15m >>"${LOG_FILE}" 2>&1

# Keep agent pod memory request modest for kind
kubectl --context "${CTX}" -n "${NAMESPACE}" patch platformagent platform-agent --type merge \
  -p '{"spec":{"deployment":{"resources":{"requests":{"cpu":"250m","memory":"1Gi"},"limits":{"memory":"3Gi"}}}}}' >>"${LOG_FILE}" 2>&1

echo "==> [t=${SECONDS}s] waiting for litellm, InferenceKeysServed, and core workloads" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/litellm --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" wait --for=condition=Ready pod -l app=litellm --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" wait --for=condition=InferenceKeysServed=True platformagent/platform-agent --timeout=300s >>"${LOG_FILE}" 2>&1

# Wait for LITELLM_API_KEY injection on platform-agent-gateway before rollout check
gateway_reconciled=0
for _ in $(seq 1 90); do
  has_key="$(kubectl --context "${CTX}" -n "${NAMESPACE}" get deployment platform-agent-gateway -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="LITELLM_API_KEY")].name}' 2>/dev/null || true)"
  if [ "${has_key}" = "LITELLM_API_KEY" ]; then
    gateway_reconciled=1
    break
  fi
  sleep 2
done
[ "${gateway_reconciled}" = "1" ] || { echo "ERROR: platform-agent-gateway did not reconcile LITELLM_API_KEY" | tee -a "${LOG_FILE}" >&2; exit 1; }

echo "==> [t=${SECONDS}s] waiting for A2A bus, callout, gateway, verifier, and agent workloads" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status statefulset/platform-agent-a2a-nats --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-callout --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-credential-proxy --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-gateway --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status statefulset/platform-agent-shell --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-gateway --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deployment/platform-agent-a2a-verifier --timeout=300s >>"${LOG_FILE}" 2>&1

# Wait for inject door Service + Secret
echo "==> [t=${SECONDS}s] waiting for platform-agent-a2a-inject service and secret" | tee -a "${LOG_FILE}"
inject_ready=0
for _ in $(seq 1 60); do
  if kubectl --context "${CTX}" -n "${NAMESPACE}" get service/platform-agent-a2a-inject secret/platform-agent-a2a-inject >/dev/null 2>&1; then
    inject_ready=1
    break
  fi
  sleep 2
done
[ "${inject_ready}" = "1" ] || { echo "ERROR: platform-agent-a2a-inject service/secret did not appear" | tee -a "${LOG_FILE}" >&2; exit 1; }

# Wait for hermes-bridge sidecar to start consuming platform tasks
echo "==> [t=${SECONDS}s] waiting for hermes-bridge sidecar to consume platform tasks" | tee -a "${LOG_FILE}"
bridge_ready=0
for _ in $(seq 1 60); do
  bridge_logs="$(kubectl --context "${CTX}" -n "${NAMESPACE}" logs deployment/platform-agent-gateway -c hermes-bridge --tail=100 2>/dev/null || true)"
  if grep -F '"msg":"hermes bridge consuming"' <<<"${bridge_logs}" | grep -F '"profile":"platform"' >/dev/null; then
    bridge_ready=1
    break
  fi
  sleep 3
done
if [ "${bridge_ready}" != "1" ]; then
  echo "ERROR: hermes-bridge sidecar did not start consuming platform tasks" | tee -a "${LOG_FILE}" >&2
  kubectl --context "${CTX}" -n "${NAMESPACE}" get pods -A >>"${LOG_FILE}" 2>&1 || true
  kubectl --context "${CTX}" -n "${NAMESPACE}" logs deployment/platform-agent-gateway -c hermes-bridge --tail=100 >>"${LOG_FILE}" 2>&1 || true
  exit 1
fi

# Pre-sync the devops-bench virtualenv once per warm sandbox.
echo "==> [t=${SECONDS}s] syncing bench virtualenv" | tee -a "${LOG_FILE}"
sync_bench_uv() {
  (cd bench && uv sync) >>"${LOG_FILE}" 2>&1
}
retry_cmd 4 sync_bench_uv

echo "==> [t=${SECONDS}s] warm kind sandbox ready (A2A + inject door active)" | tee -a "${LOG_FILE}"
