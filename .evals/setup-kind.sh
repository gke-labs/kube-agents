#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/tmp/kind-up.log"
CLUSTER="kube-agents-eval"
readonly KIND_HOST_PROJECT="kind"
readonly KIND_HOST_LOCATION="kind"
readonly HOST_CLUSTER_PROFILE="cluster-${KIND_HOST_PROJECT}-${CLUSTER}-${KIND_HOST_LOCATION}"
readonly HOST_CLUSTER_GKE_CONTEXT="gke_${KIND_HOST_PROJECT}_${KIND_HOST_LOCATION}_${CLUSTER}"
readonly PLATFORM_AGENT_CONTAINER="platform-agent"
readonly SANDBOX_CONTAINER="shell"
readonly HERMES_PYTHON="/opt/hermes/.venv/bin/python3"
readonly DEFAULTS_SCRIPTS_DIR="/opt/defaults/scripts"
readonly HOST_PROFILE_KUBECONFIG="/opt/data/profiles/${HOST_CLUSTER_PROFILE}/kubeconfig.yaml"
readonly SANDBOX_AGENT_USER="agent"
readonly HOST_PROFILE_KUBECONFIG_MODE="0600"
readonly ROLLOUT_TIMEOUT="300s"
readonly CLUSTER_PROFILE_RESOURCE="agentprofile/cluster"
readonly CLUSTER_PROFILE_READY_CONDITION="condition=CardPublished=True"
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

echo "==> [t=${SECONDS}s] installing kube-agents chart (registry=${EVAL_IMAGE_REGISTRY}/kube-agents, tag=${TAG})" | tee -a "${LOG_FILE}"
helm --kube-context "${CTX}" upgrade --install kube-agents ./charts/kube-agents \
  --namespace "${NS}" --create-namespace \
  --set-string "global.imageRegistry=${EVAL_IMAGE_REGISTRY}/kube-agents" \
  --set "global.imageRegistryKeepsDigest=false" \
  --set-string "operator.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.tag=${TAG}" \
  --set-string "platformAgent.deployment.image.pullPolicy=IfNotPresent" \
  --set-string "agentSandbox.image.tag=${TAG}" \
  --set-string "platformAgent.harness.projectId=${KIND_HOST_PROJECT}" \
  --set-string "platformAgent.harness.location=${KIND_HOST_LOCATION}" \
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
for w in statefulset/platform-agent-a2a-nats deploy/platform-agent-a2a-callout deploy/platform-agent-credential-proxy deploy/platform-agent-kube-proxy deploy/platform-agent-gateway statefulset/platform-agent-shell deploy/platform-agent-a2a-gateway deploy/platform-agent-a2a-verifier deploy/platform-agent-a2a-dispatcher; do
  kubectl --context "${CTX}" -n "${NS}" rollout status "${w}" --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
done
kubectl --context "${CTX}" -n "${NS}" wait --for="${CLUSTER_PROFILE_READY_CONDITION}" "${CLUSTER_PROFILE_RESOURCE}" --timeout="${ROLLOUT_TIMEOUT}" >>"${LOG_FILE}" 2>&1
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

echo "==> [t=${SECONDS}s] scaffolding host Cluster Agent profile ${HOST_CLUSTER_PROFILE}" | tee -a "${LOG_FILE}"
kubectl --context "${CTX}" -n "${NS}" exec -i deploy/platform-agent-gateway -c "${PLATFORM_AGENT_CONTAINER}" -- \
  "${HERMES_PYTHON}" - "${KIND_HOST_PROJECT}" "${CLUSTER}" "${KIND_HOST_LOCATION}" "${DEFAULTS_SCRIPTS_DIR}" >>"${LOG_FILE}" 2>&1 <<'PY'
import sys

project, cluster, location, scripts_dir = sys.argv[1:5]
sys.path.insert(0, scripts_dir)
import cluster_agent_profile as cap

name = cap.profile_name(project, cluster, location)
with cap._profile_lock(name) as locked:
    if not locked:
        raise SystemExit(f"ERROR: could not lock profile {name}")
    if not cap.TEMPLATE_DIR.is_dir():
        raise SystemExit(f"ERROR: cluster template dir not found: {cap.TEMPLATE_DIR}")
    description = f"Read-only Cluster Agent for GKE cluster {cluster} ({project}/{location})."
    home = cap.ensure_profile(name, description, cap.HERMES_HOME)
    cap.overlay_template(home, cap.TEMPLATE_DIR, cap.SHARED_PLUGINS_DIR, items=cap.OVERLAY_ITEMS)
    cluster_cron = home / "cron" / "jobs.json"
    if cluster_cron.is_file():
        cap.backfill_cron_file(cluster_cron)
    cap._pin_otel_endpoint(home, name)
    cap._inject_cluster_identity(home, project, cluster, location)
    cap._stamp_soul_identity(home, project, cluster, location)
    try:
        from profile_plugins import link_plugins
        link_plugins(home, cap.PLUGIN_MOUNT_ROOT, name)
    except Exception as exc:
        cap.log(f"{name}: linking targeted plugin volumes failed ({exc})")
    try:
        from profile_overlay import sync_profile
        sync_profile(home, cap.OVERLAY_DIR)
    except Exception as exc:
        cap.log(f"{name}: overlay sync failed ({exc})")
    cap._push_sandbox_layout(name)
PY

kubectl --context "${CTX}" -n "${NS}" exec -i statefulset/platform-agent-shell -c "${SANDBOX_CONTAINER}" -- \
  python3 - "${HOST_PROFILE_KUBECONFIG}" "${HOST_CLUSTER_GKE_CONTEXT}" "${DEFAULTS_SCRIPTS_DIR}" "${SANDBOX_AGENT_USER}" "${HOST_PROFILE_KUBECONFIG_MODE}" >>"${LOG_FILE}" 2>&1 <<'PY'
import os
import pathlib
import pwd
import sys

kubeconfig_path, ctx, scripts_dir, owner, mode_oct = sys.argv[1:6]
sys.path.insert(0, scripts_dir)
import credential_proxy_client as cpc

target = pathlib.Path(kubeconfig_path)
if not target.parent.is_dir():
    raise SystemExit(f"ERROR: sandbox profile dir missing before kubeconfig write: {target.parent}")
target.write_text(cpc.build_kube_proxy_kubeconfig(ctx), encoding="utf-8")
pw = pwd.getpwnam(owner)
os.chown(target, pw.pw_uid, pw.pw_gid)
os.chmod(target, int(mode_oct, 8))
PY

kubectl --context "${CTX}" -n "${NS}" exec -i deploy/platform-agent-gateway -c "${PLATFORM_AGENT_CONTAINER}" -- \
  "${HERMES_PYTHON}" - "${KIND_HOST_PROJECT}" "${CLUSTER}" "${KIND_HOST_LOCATION}" "${DEFAULTS_SCRIPTS_DIR}" >>"${LOG_FILE}" 2>&1 <<'PY'
import sys

project, cluster, location, scripts_dir = sys.argv[1:5]
sys.path.insert(0, scripts_dir)
import agent_roster
import cluster_agent_profile as cap

name = cap.profile_name(project, cluster, location)
with cap._profile_lock(name) as locked:
    if not locked:
        raise SystemExit(f"ERROR: could not lock profile {name}")
    home = cap.profile_home(name)
    kubeconfig = home / "kubeconfig.yaml"
    if not cap.kubeconfig_landed(kubeconfig):
        raise SystemExit(f"ERROR: kubeconfig not landed at {kubeconfig}")
    cap._pin_kubeconfig_env(home, kubeconfig)
    cap._pin_terminal_env(home, name)
    (home / cap.USER_MD_NAME).write_text(
        "# Cluster Agent Context\n\n"
        "This Cluster Agent is permanently scoped to the following GKE cluster:\n\n"
        f"- project: {project}\n"
        f"- cluster: {cluster}\n"
        f"- location: {location}\n"
        f"- kubeconfig: {kubeconfig}\n",
        encoding="utf-8",
    )
    cap._push_sandbox_layout(name)
    if not cap._probe_connectivity(name, kubeconfig, None):
        raise SystemExit(f"ERROR: {name} connectivity probe failed against {kubeconfig}")
names = {entry["name"] for entry in (agent_roster.discover() or [])}
if name not in names:
    raise SystemExit(f"ERROR: {name} missing from agent_roster after scaffold")
PY

echo "==> [t=${SECONDS}s] syncing bench virtualenv" | tee -a "${LOG_FILE}"
retry 4 bash -c "(cd bench && uv sync) >>'${LOG_FILE}' 2>&1"
echo "==> [t=${SECONDS}s] warm kind sandbox ready" | tee -a "${LOG_FILE}"
