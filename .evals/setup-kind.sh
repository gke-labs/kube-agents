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
readonly GITEA_FORGE_VALUE="gitea"
readonly GITEA_FORGE_NAME="in-cluster-gitea"
readonly GITEA_SERVICE="gitea"
readonly GITEA_PORT="3000"
readonly GITEA_SCHEME="http"
readonly GITEA_HOST="${GITEA_SERVICE}.${NS}.svc.cluster.local"
readonly GITEA_ORG="eval"
readonly GITEA_REPO="fleet-gitops"
readonly GITEA_REPO_ROLE="gitops"
readonly GITEA_DEFAULT_BRANCH="main"
readonly GITEA_BOT_USER="platform-agent"
readonly GITEA_BOT_EMAIL="platform-agent@kube-agents.invalid"
readonly GITEA_TOKEN_NAME="kube-agents-eval"
readonly GITEA_TOKEN_SUFFIX_BYTES=4
readonly GITEA_BOOTSTRAP_PASS_BYTES=24
readonly GITEA_TOKEN_SECRET="gitea-forge-token"
readonly GITEA_LOOPBACK_ADDR="127.0.0.1"
readonly GITEA_LOCAL_PORT="13000"
readonly GITEA_READY_ATTEMPTS=30
readonly GITEA_ROLLOUT_TIMEOUT="180s"
readonly GITEA_CPU_REQUEST="50m"
readonly GITEA_MEMORY_REQUEST="128Mi"
readonly GITEA_MEMORY_LIMIT="512Mi"
readonly GITEA_PROBE_DELAY_SECONDS=2
readonly GITEA_PROBE_PERIOD_SECONDS=2
readonly GITEA_SEED_SCRIPT=".evals/gitea_seed.py"
readonly DEMO_NS="demo-app"
readonly DEMO_WORKLOAD="checkout-gateway"
# Held on 3.10 (latest upstream is 3.11) because kindest/node:v1.32.2 (kind v0.27.0)
# preloads registry.k8s.io/pause:3.10 so the demo Deployment starts with no external pull;
# lift when KIND_VERSION moves to a node image preloading 3.11+.
readonly DEMO_PAUSE_IMAGE="registry.k8s.io/pause:3.10"

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
: >"${LOG_FILE}"

KEY_DIR=""
GITEA_PF_PID=""
cleanup() {
  if [ -n "${GITEA_PF_PID}" ]; then
    kill "${GITEA_PF_PID}" 2>/dev/null || true
    wait "${GITEA_PF_PID}" 2>/dev/null || true
  fi
  if [ -n "${KEY_DIR}" ]; then
    rm -rf "${KEY_DIR}" || true
  fi
}
trap cleanup EXIT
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

if [ "${EVAL_FORGE:-}" = "${GITEA_FORGE_VALUE}" ]; then
  echo "==> [t=${SECONDS}s] deploying in-cluster Gitea (${GITEA_HOST}:${GITEA_PORT})" | tee -a "${LOG_FILE}"
  kubectl --context "${CTX}" create namespace "${NS}" --dry-run=client -o yaml \
    | kubectl --context "${CTX}" apply -f - >>"${LOG_FILE}" 2>&1
  kubectl --context "${CTX}" -n "${NS}" apply -f - >>"${LOG_FILE}" 2>&1 <<EOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${GITEA_SERVICE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: ${GITEA_SERVICE}
  template:
    metadata:
      labels:
        app: ${GITEA_SERVICE}
    spec:
      containers:
        - name: ${GITEA_SERVICE}
          image: ${EVAL_IMAGE_REGISTRY}/kube-agents/gitea:${TAG}
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: ${GITEA_PORT}
          env:
            - name: GITEA__database__DB_TYPE
              value: sqlite3
            - name: GITEA__database__PATH
              value: /var/lib/gitea/data/gitea.db
            - name: GITEA__security__INSTALL_LOCK
              value: "true"
            - name: GITEA__service__DISABLE_REGISTRATION
              value: "true"
            - name: GITEA__server__ROOT_URL
              value: "${GITEA_SCHEME}://${GITEA_HOST}:${GITEA_PORT}/"
            - name: GITEA__server__DOMAIN
              value: "${GITEA_HOST}"
            - name: GITEA__server__HTTP_PORT
              value: "${GITEA_PORT}"
            - name: GITEA__server__DISABLE_SSH
              value: "true"
            - name: GITEA__repository__DEFAULT_BRANCH
              value: ${GITEA_DEFAULT_BRANCH}
          resources:
            requests:
              cpu: ${GITEA_CPU_REQUEST}
              memory: ${GITEA_MEMORY_REQUEST}
            limits:
              memory: ${GITEA_MEMORY_LIMIT}
          readinessProbe:
            httpGet:
              path: /api/v1/version
              port: http
            initialDelaySeconds: ${GITEA_PROBE_DELAY_SECONDS}
            periodSeconds: ${GITEA_PROBE_PERIOD_SECONDS}
          volumeMounts:
            - name: data
              mountPath: /var/lib/gitea
            - name: config
              mountPath: /etc/gitea
      volumes:
        - name: data
          emptyDir: {}
        - name: config
          emptyDir: {}
---
apiVersion: v1
kind: Service
metadata:
  name: ${GITEA_SERVICE}
spec:
  selector:
    app: ${GITEA_SERVICE}
  ports:
    - name: http
      port: ${GITEA_PORT}
      targetPort: http
EOF
  kubectl --context "${CTX}" -n "${NS}" rollout status "deployment/${GITEA_SERVICE}" --timeout="${GITEA_ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1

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
  [ "${gitea_ready}" = "1" ] || { echo "ERROR: Gitea port-forward did not become ready" | tee -a "${LOG_FILE}" >&2; exit 1; }

  kubectl --context "${CTX}" -n "${NS}" get secret "${GITEA_TOKEN_SECRET}" \
    -o 'go-template={{index .data "token" | base64decode}}' 2>/dev/null >"${KEY_DIR}/gitea_token" || true
  token_valid=0
  if [ -s "${KEY_DIR}/gitea_token" ] && python3 "${GITEA_SEED_SCRIPT}" check-token \
      --api-url "${gitea_api_url}" --token-file "${KEY_DIR}/gitea_token" >>"${LOG_FILE}" 2>&1; then
    token_valid=1
  fi
  if [ "${token_valid}" != "1" ]; then
    gitea_pass="$(openssl rand -hex "${GITEA_BOOTSTRAP_PASS_BYTES}")"
    kubectl --context "${CTX}" -n "${NS}" exec "deploy/${GITEA_SERVICE}" -- \
      gitea admin user create \
        --username "${GITEA_BOT_USER}" \
        --password "${gitea_pass}" \
        --email "${GITEA_BOT_EMAIL}" \
        --admin \
        --must-change-password=false >>"${LOG_FILE}" 2>&1 || true
    unset gitea_pass
    token_name="${GITEA_TOKEN_NAME}-$(openssl rand -hex "${GITEA_TOKEN_SUFFIX_BYTES}")"
    kubectl --context "${CTX}" -n "${NS}" exec "deploy/${GITEA_SERVICE}" -- \
      gitea admin user generate-access-token \
        --username "${GITEA_BOT_USER}" \
        --token-name "${token_name}" \
        --scopes all \
        --raw 2>>"${LOG_FILE}" | tr -d '\r\n' >"${KEY_DIR}/gitea_token"
    [ -s "${KEY_DIR}/gitea_token" ] || { echo "ERROR: failed to generate Gitea access token" | tee -a "${LOG_FILE}" >&2; exit 1; }
    python3 "${GITEA_SEED_SCRIPT}" check-token \
      --api-url "${gitea_api_url}" --token-file "${KEY_DIR}/gitea_token" >>"${LOG_FILE}" 2>&1 \
      || { echo "ERROR: generated Gitea access token was rejected by /api/v1/user" | tee -a "${LOG_FILE}" >&2; exit 1; }
    kubectl --context "${CTX}" -n "${NS}" create secret generic "${GITEA_TOKEN_SECRET}" \
      --from-file="token=${KEY_DIR}/gitea_token" --dry-run=client -o yaml \
      | kubectl --context "${CTX}" apply --server-side --force-conflicts -f - >>"${LOG_FILE}" 2>&1
  fi

  python3 "${GITEA_SEED_SCRIPT}" render-manifest \
    --namespace "${DEMO_NS}" \
    --workload "${DEMO_WORKLOAD}" \
    --pause-image "${DEMO_PAUSE_IMAGE}" >"${KEY_DIR}/${DEMO_WORKLOAD}.yaml"
  kubectl --context "${CTX}" create namespace "${DEMO_NS}" --dry-run=client -o yaml \
    | kubectl --context "${CTX}" apply -f - >>"${LOG_FILE}" 2>&1
  kubectl --context "${CTX}" apply -f "${KEY_DIR}/${DEMO_WORKLOAD}.yaml" >>"${LOG_FILE}" 2>&1

  python3 "${GITEA_SEED_SCRIPT}" seed \
    --api-url "${gitea_api_url}" \
    --token-file "${KEY_DIR}/gitea_token" \
    --org "${GITEA_ORG}" \
    --repo "${GITEA_REPO}" \
    --seed-path "clusters/${CLUSTER}/${DEMO_NS}/${DEMO_WORKLOAD}.yaml" \
    --seed-file "${KEY_DIR}/${DEMO_WORKLOAD}.yaml" >>"${LOG_FILE}" 2>&1
  kill "${GITEA_PF_PID}" 2>/dev/null || true
  wait "${GITEA_PF_PID}" 2>/dev/null || true
  GITEA_PF_PID=""

  EXTRA_HELM_ARGS+=(
    --set-string "platformAgent.integration.forges[0].name=${GITEA_FORGE_NAME}"
    --set-string "platformAgent.integration.forges[0].provider=${GITEA_FORGE_VALUE}"
    --set-string "platformAgent.integration.forges[0].host=${GITEA_HOST}"
    --set "platformAgent.integration.forges[0].port=${GITEA_PORT}"
    --set-string "platformAgent.integration.forges[0].scheme=${GITEA_SCHEME}"
    --set-string "platformAgent.integration.forges[0].namespace=${GITEA_ORG}"
    --set-string "platformAgent.integration.forges[0].credentialsRef.name=${GITEA_TOKEN_SECRET}"
    --set-string "platformAgent.integration.repositories[0].forge=${GITEA_FORGE_NAME}"
    --set-string "platformAgent.integration.repositories[0].repository=${GITEA_REPO}"
    --set-string "platformAgent.integration.repositories[0].role=${GITEA_REPO_ROLE}"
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
