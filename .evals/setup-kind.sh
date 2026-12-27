#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/tmp/kind-up.log"
CLUSTER="kube-agents-eval"
CTX="kind-${CLUSTER}"
NS="kubeagents-system"
# Held on v0.27.0 (default k8s v1.32.2) because eval-runner's EVAL_KIND_CONFIG
# sets runtimeConfig admissionregistration.k8s.io/v1alpha1=true and this script
# patches mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io;
# kind v0.33.0 defaults to k8s v1.37.0 where MutatingAdmissionPolicy is v1.
# Lift once eval-runner and this script are verified against kind v0.33.0.
KIND_VERSION="v0.27.0"
SANDBOX_DOCKERFILE="deploy/sandbox/Dockerfile"
PLATFORM_DOCKERFILE="deploy/docker/Dockerfile"
CA_CERT="${EVAL_SERVICE_PORTAL_CA_CERT:-/etc/service-portal/ca/tls.crt}"
readonly MOCK_GITHUB_HOST="mock-github.eval.test"
readonly MOCK_GITHUB_ORG="eval-org"
readonly MOCK_GITHUB_REPO="eval-infra"
readonly MOCK_GITHUB_FORGE="github"
readonly MOCK_GITHUB_CA_SECRET="mock-github-ca"
readonly MOCK_GITHUB_CA_KEY="ca.crt"
readonly MOCK_GITHUB_MANIFEST=".evals/mocks/github/k8s/manifest.yaml"
readonly MOCK_TOKEN_MINTER_ROLLOUT_TIMEOUT="120s"

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
: >"${LOG_FILE}"

KEY_DIR=""
trap '[ -n "${KEY_DIR}" ] && rm -rf "${KEY_DIR}"' EXIT
on_err() {
  local rc=$?
  echo "ERROR: setup-kind.sh failed (exit ${rc}) at t=${SECONDS}s:" >&2
  tail -n 60 "${LOG_FILE}" >&2 || true
  exit "${rc}"
}
trap on_err ERR

retry() {
  local max="$1" n=1; shift
  until "$@"; do
    [ "$n" -ge "$max" ] && return 1
    sleep $((n * 2))
    n=$((n + 1))
  done
}

echo "==> [t=${SECONDS}s] installing tools" | tee -a "${LOG_FILE}"
retry 4 apt-get update -qq
retry 4 apt-get install -y -qq --no-install-recommends ca-certificates curl git openssh-client openssl python3 docker.io >/dev/null

for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info >/dev/null 2>&1 || { echo "ERROR: Docker daemon not reachable" >&2; exit 1; }

ARCH="$(dpkg --print-architecture)"
case "${ARCH}" in
  amd64) ARCH_UPPER="AMD64"; UV_ARCH="x86_64" ;;
  arm64) ARCH_UPPER="ARM64"; UV_ARCH="aarch64" ;;
  *) echo "ERROR: unsupported architecture ${ARCH}" >&2; exit 1 ;;
esac
KUBECTL_VERSION="$(sed -n 's/^ARG KUBECTL_VERSION=//p' "${SANDBOX_DOCKERFILE}")"
KUBECTL_SHA256="$(sed -n "s/^ARG KUBECTL_SHA256_${ARCH_UPPER}=//p" "${SANDBOX_DOCKERFILE}")"
HELM_VERSION="$(sed -n 's/^ARG HELM_VERSION=//p' "${SANDBOX_DOCKERFILE}")"
UV_VERSION="$(sed -n 's/^ARG UV_VERSION=//p' "${PLATFORM_DOCKERFILE}")"
UV_SHA256="$(sed -n "s/^ARG UV_SHA256_${ARCH_UPPER}=//p" "${PLATFORM_DOCKERFILE}")"
for var in KUBECTL_VERSION KUBECTL_SHA256 HELM_VERSION UV_VERSION UV_SHA256; do
  [ -n "${!var}" ] || { echo "ERROR: ${var} not found in Dockerfile pins" >&2; exit 1; }
done
if ! command -v kind >/dev/null; then
  curl -fsSL --retry 5 --retry-all-errors "https://github.com/kubernetes-sigs/kind/releases/download/${KIND_VERSION}/kind-linux-${ARCH}" -o /usr/local/bin/kind
  chmod +x /usr/local/bin/kind
fi
if ! command -v kubectl >/dev/null; then
  curl -fsSL --retry 5 --retry-all-errors "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" -o /tmp/kubectl
  printf '%s  %s\n' "${KUBECTL_SHA256}" /tmp/kubectl | sha256sum -c - >>"${LOG_FILE}" 2>&1
  install -m 0755 /tmp/kubectl /usr/local/bin/kubectl
  rm -f /tmp/kubectl
fi
if ! command -v helm >/dev/null; then
  curl -fsSL --retry 5 --retry-all-errors "https://get.helm.sh/helm-v${HELM_VERSION}-linux-${ARCH}.tar.gz" -o /tmp/helm.tar.gz
  curl -fsSL --retry 5 --retry-all-errors "https://get.helm.sh/helm-v${HELM_VERSION}-linux-${ARCH}.tar.gz.sha256sum" -o /tmp/helm.tar.gz.sha256sum
  printf '%s  /tmp/helm.tar.gz\n' "$(awk '{print $1}' /tmp/helm.tar.gz.sha256sum)" | sha256sum -c - >>"${LOG_FILE}" 2>&1
  tar -xzf /tmp/helm.tar.gz -C /tmp "linux-${ARCH}/helm"
  install -m 0755 "/tmp/linux-${ARCH}/helm" /usr/local/bin/helm
  rm -rf /tmp/helm.tar.gz /tmp/helm.tar.gz.sha256sum "/tmp/linux-${ARCH}"
fi
if ! command -v uv >/dev/null; then
  curl -fsSL --retry 5 --retry-all-errors "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${UV_ARCH}-unknown-linux-musl.tar.gz" -o /tmp/uv.tar.gz
  printf '%s  %s\n' "${UV_SHA256}" /tmp/uv.tar.gz | sha256sum -c - >>"${LOG_FILE}" 2>&1
  tar -C /usr/local/bin --strip-components=1 --no-same-owner -xzf /tmp/uv.tar.gz "uv-${UV_ARCH}-unknown-linux-musl/uv" "uv-${UV_ARCH}-unknown-linux-musl/uvx"
  rm -f /tmp/uv.tar.gz
fi

echo "==> [t=${SECONDS}s] creating kind cluster ${CLUSTER}" | tee -a "${LOG_FILE}"
if ! grep -qx "${CLUSTER}" <<<"$(kind get clusters 2>/dev/null)"; then
  kind_args=(--name "${CLUSTER}" --wait 120s)
  [ -n "${EVAL_KIND_CONFIG:-}" ] && [ -f "${EVAL_KIND_CONFIG}" ] && kind_args+=(--config "${EVAL_KIND_CONFIG}")
  kind create cluster "${kind_args[@]}" >>"${LOG_FILE}" 2>&1
fi

if [ -n "${EVAL_KIND_TRUST_SCRIPT:-}" ] && [ -f "${EVAL_KIND_TRUST_SCRIPT}" ]; then
  echo "==> [t=${SECONDS}s] applying service portal CA trust" | tee -a "${LOG_FILE}"
  sh "${EVAL_KIND_TRUST_SCRIPT}" "${CLUSTER}" >>"${LOG_FILE}" 2>&1
  # Exclude pods created by *-a2a-gateway from hostPath CA injection so they pass kube-agents-a2a-gateway-pod ValidatingAdmissionPolicy.
  if [ -f "${CA_CERT}" ] && conds="$(kubectl --context "${CTX}" get mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io service-portal-ca-trust -o jsonpath='{.spec.matchConditions[*].name}' 2>/dev/null)"; then
    case " ${conds} " in
      *" exclude-a2a-gateway-session-pods "*) ;;
      *)
        kubectl --context "${CTX}" patch mutatingadmissionpolicy.v1alpha1.admissionregistration.k8s.io service-portal-ca-trust --type=json \
          -p '[{"op":"add","path":"/spec/matchConditions/-","value":{"name":"exclude-a2a-gateway-session-pods","expression":"!(request.userInfo.username.startsWith(\"system:serviceaccount:\") && request.userInfo.username.split(\":\").size() == 4 && request.userInfo.username.split(\":\")[2] == request.namespace && request.userInfo.username.split(\":\")[3].endsWith(\"-a2a-gateway\"))"}}]' >>"${LOG_FILE}" 2>&1
        ;;
    esac
  fi
fi

[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "ERROR: EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }
TAG="${EVAL_PREBUILD_INPUT_HASH:+src-${EVAL_PREBUILD_INPUT_HASH:0:16}}"
TAG="${TAG:-$(git -c safe.directory='*' rev-parse --short HEAD)}"
AGENT_MODEL="${EVAL_MODEL:-${MODEL_DEFAULT_NAME:-gemini-3.8-flash}}"
AGENT_MODEL="${AGENT_MODEL#google/}"

# Reuse keys from an existing cluster so retried setup does not leave un-restarted pods stale (matches hack/kind-up.sh).
existing_key() {
  kubectl --context "${CTX}" -n "${NS}" get secret platform-agent-secrets \
    -o "go-template={{index .data \"$1\" | base64decode}}" 2>/dev/null || true
}
KEY_DIR="$(umask 077 && mktemp -d)"
existing_key API_SERVER_KEY >"${KEY_DIR}/api_server_key"
if [ ! -s "${KEY_DIR}/api_server_key" ]; then
  printf '%s' "$(openssl rand -hex 32)" >"${KEY_DIR}/api_server_key"
fi
printf '%s' "${GEMINI_API_KEY:-service-portal-placeholder}" >"${KEY_DIR}/gemini_api_key"
existing_key SANDBOX_SSH_PRIVATE_KEY >"${KEY_DIR}/id_sandbox"
existing_key SANDBOX_SSH_PUBLIC_KEY >"${KEY_DIR}/id_sandbox.pub"
if [ ! -s "${KEY_DIR}/id_sandbox" ] || [ ! -s "${KEY_DIR}/id_sandbox.pub" ]; then
  rm -f "${KEY_DIR}/id_sandbox" "${KEY_DIR}/id_sandbox.pub"
  ssh-keygen -q -t ed25519 -N '' -C "kube-agents kind sandbox" -f "${KEY_DIR}/id_sandbox"
fi

EXTRA_HELM_ARGS=()
[ -f "${CA_CERT}" ] && EXTRA_HELM_ARGS+=(--set "litellm.networkPolicy=false")
[ -n "${EVAL_MAX_SESSIONS:-}" ] && EXTRA_HELM_ARGS+=(--set "platformAgent.harness.tuning.maxSessions=${EVAL_MAX_SESSIONS}")
[ -n "${EVAL_DEFAULT_ROUTE:-}" ] && EXTRA_HELM_ARGS+=(--set "platformAgent.harness.tuning.defaultRoute=${EVAL_DEFAULT_ROUTE}")

if [ "${EVAL_MOCK_GITHUB:-0}" = "1" ]; then
  echo "==> [t=${SECONDS}s] configuring mock GitHub forge (${MOCK_GITHUB_HOST}) and in-cluster token minter stub" | tee -a "${LOG_FILE}"
  [ -f "${CA_CERT}" ] || { echo "ERROR: service portal CA cert not found at ${CA_CERT}" >&2; exit 1; }
  kubectl --context "${CTX}" create namespace "${NS}" --dry-run=client -o yaml \
    | kubectl --context "${CTX}" apply -f - >>"${LOG_FILE}" 2>&1
  kubectl --context "${CTX}" -n "${NS}" create secret generic "${MOCK_GITHUB_CA_SECRET}" \
    --from-file="${MOCK_GITHUB_CA_KEY}=${CA_CERT}" \
    --dry-run=client -o yaml | kubectl --context "${CTX}" apply -f - >>"${LOG_FILE}" 2>&1
  sed "s|__CREDENTIAL_PROXY_IMAGE__|${EVAL_IMAGE_REGISTRY}/kube-agents/credential-proxy:${TAG}|g" \
    "${MOCK_GITHUB_MANIFEST}" | kubectl --context "${CTX}" apply -f - >>"${LOG_FILE}" 2>&1
  kubectl --context "${CTX}" -n "${NS}" rollout status deployment/github-token-minter --timeout="${MOCK_TOKEN_MINTER_ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
  EXTRA_HELM_ARGS+=(
    --set-string "platformAgent.integration.github.gitRepo="
    --set-string "platformAgent.integration.forges[0].name=${MOCK_GITHUB_FORGE}"
    --set-string "platformAgent.integration.forges[0].provider=github"
    --set-string "platformAgent.integration.forges[0].host=${MOCK_GITHUB_HOST}"
    --set-string "platformAgent.integration.forges[0].namespace=${MOCK_GITHUB_ORG}"
    --set-string "platformAgent.integration.forges[0].caBundleRef.name=${MOCK_GITHUB_CA_SECRET}"
    --set-string "platformAgent.integration.forges[0].caBundleRef.key=${MOCK_GITHUB_CA_KEY}"
    --set-string "platformAgent.integration.repositories[0].forge=${MOCK_GITHUB_FORGE}"
    --set-string "platformAgent.integration.repositories[0].repository=https://${MOCK_GITHUB_HOST}/${MOCK_GITHUB_ORG}/${MOCK_GITHUB_REPO}"
    --set-string "platformAgent.integration.repositories[0].role=gitops"
  )
fi

echo "==> [t=${SECONDS}s] installing kube-agents chart (registry=${EVAL_IMAGE_REGISTRY}/kube-agents, tag=${TAG})" | tee -a "${LOG_FILE}"
helm --kube-context "${CTX}" upgrade --install kube-agents ./charts/kube-agents \
  --namespace "${NS}" --create-namespace \
  --set-string "global.imageRegistry=${EVAL_IMAGE_REGISTRY}/kube-agents" \
  --set "global.imageRegistryKeepsDigest=false" \
  --set-string "operator.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.pullPolicy=IfNotPresent" \
  --set-string "agentSandbox.image.tag=${TAG}" \
  --set-string "platformAgent.harness.projectId=kind" \
  --set-string "platformAgent.harness.location=kind" \
  --set-string "platformAgent.harness.clusterName=${CLUSTER}" \
  --set "platformAgent.harness.experimental.shellSandbox.runtimeClassName=" \
  --set "platformAgent.harness.hermes.dashboardEnabled=false" \
  --set "platformAgent.harness.tuning.busReplicas=1" \
  --set "platformAgent.credentials.create=true" \
  --set-file "platformAgent.credentials.data.API_SERVER_KEY=${KEY_DIR}/api_server_key" \
  --set-file "platformAgent.credentials.data.GEMINI_API_KEY=${KEY_DIR}/gemini_api_key" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PRIVATE_KEY=${KEY_DIR}/id_sandbox" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PUBLIC_KEY=${KEY_DIR}/id_sandbox.pub" \
  --set-string "litellm.modelProvider=gemini" \
  --set-string "litellm.modelDefaultName=${AGENT_MODEL}" \
  --set "litellm.replicaCount=1" \
  --set-string "litellm.resources.requests.memory=256Mi" \
  --set-string "litellm.resources.limits.memory=1Gi" \
  --set "litellm.podDisruptionBudget.enabled=false" \
  --set "litellm.topologySpread.enabled=false" \
  --set "operator.podDisruptionBudget.enabled=false" \
  --set "operator.topologySpread.enabled=false" \
  --set "operator.cardStop.enabled=true" \
  --set "profiles.cluster.enabled=true" \
  --set "profiles.cluster.concurrency=2" \
  --set "profiles.tse.enabled=true" \
  --set "profiles.tse.concurrency=1" \
  --set-string "operator.extraEnv[0].name=A2A_INJECT_BACKEND" --set-string "operator.extraEnv[0].value=true" \
  --set-string "operator.extraEnv[1].name=A2A_AGENT_DOOR" --set-string "operator.extraEnv[1].value=true" \
  --set-string "operator.extraEnv[2].name=A2A_BRIDGE_CONCURRENCY" --set-string "operator.extraEnv[2].value=2" \
  "${EXTRA_HELM_ARGS[@]}" \
  --wait --timeout 15m >>"${LOG_FILE}" 2>&1

kubectl --context "${CTX}" -n "${NS}" patch platformagent platform-agent --type merge \
  -p '{"spec":{"deployment":{"resources":{"requests":{"cpu":"250m","memory":"1Gi"},"limits":{"memory":"3Gi"}}}}}' >>"${LOG_FILE}" 2>&1

echo "==> [t=${SECONDS}s] waiting for workloads, inject door, and hermes-bridge" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NS}" rollout status deployment/litellm --timeout=300s >>"${LOG_FILE}" 2>&1
kubectl --context "${CTX}" -n "${NS}" wait --for=condition=InferenceKeysServed=True platformagent/platform-agent --timeout=300s >>"${LOG_FILE}" 2>&1
litellm_key_ready=0
for _ in $(seq 1 90); do
  if [ "$(kubectl --context "${CTX}" -n "${NS}" get deploy/platform-agent-gateway -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="LITELLM_API_KEY")].name}' 2>/dev/null || true)" = "LITELLM_API_KEY" ]; then
    litellm_key_ready=1; break
  fi
  sleep 2
done
[ "${litellm_key_ready}" = "1" ] || { echo "ERROR: LITELLM_API_KEY was not injected into deploy/platform-agent-gateway" | tee -a "${LOG_FILE}" >&2; exit 1; }
for w in statefulset/platform-agent-a2a-nats deploy/platform-agent-a2a-callout deploy/platform-agent-credential-proxy deploy/platform-agent-gateway statefulset/platform-agent-shell deploy/platform-agent-a2a-gateway deploy/platform-agent-a2a-verifier; do
  kubectl --context "${CTX}" -n "${NS}" rollout status "${w}" --timeout=300s >>"${LOG_FILE}" 2>&1
done
inject_ready=0
for _ in $(seq 1 60); do
  if kubectl --context "${CTX}" -n "${NS}" get service/platform-agent-a2a-inject secret/platform-agent-a2a-inject >/dev/null 2>&1; then
    inject_ready=1; break
  fi
  sleep 2
done
[ "${inject_ready}" = "1" ] || { echo "ERROR: platform-agent-a2a-inject service or secret did not appear" | tee -a "${LOG_FILE}" >&2; exit 1; }
bridge_ready=0
for _ in $(seq 1 60); do
  bridge_logs="$(kubectl --context "${CTX}" -n "${NS}" logs deploy/platform-agent-gateway -c hermes-bridge --tail=100 2>/dev/null || true)"
  if grep -qE '"msg":"hermes bridge consuming".*"profile":"platform"|"profile":"platform".*"msg":"hermes bridge consuming"' <<<"${bridge_logs}"; then
    bridge_ready=1; break
  fi
  sleep 3
done
[ "${bridge_ready}" = "1" ] || { echo "ERROR: hermes-bridge did not start consuming platform tasks" | tee -a "${LOG_FILE}" >&2; exit 1; }

echo "==> [t=${SECONDS}s] syncing bench virtualenv" | tee -a "${LOG_FILE}"
retry 4 bash -c "(cd bench && uv sync) >>'${LOG_FILE}' 2>&1"
echo "==> [t=${SECONDS}s] warm kind sandbox ready" | tee -a "${LOG_FILE}"
