#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"

LOG_FILE="/tmp/gcp-setup.log"
: >"${LOG_FILE}"
exec > >(tee -a "${LOG_FILE}") 2> >(tee -a "${LOG_FILE}" >&2)
on_err() {
  local rc="$1"
  local line="$2"
  echo "ERROR: setup-gcp-fleet.sh exited ${rc} at line ${line}" >&2
  tail -n 30 "${LOG_FILE}" >&2
}
trap 'on_err "$?" "${LINENO}"' ERR

retry_cmd() {
  local attempts="$1"
  shift
  local n=1
  while true; do
    if "$@"; then
      return 0
    fi
    if [ "$n" -ge "$attempts" ]; then
      return 1
    fi
    sleep $((n * 3))
    n=$((n + 1))
  done
}

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-${GCP_PROJECT:-}}"
[ -n "${PROJECT_ID}" ] || { echo "ERROR: GOOGLE_CLOUD_PROJECT is not set" >&2; exit 1; }
REGION="${EVAL_GCP_REGION:-us-central1}"
HOST_CLUSTER_NAME="platform-agent-host"
NAMESPACE="kubeagents-system"
MODEL_DEFAULT_NAME="${EVAL_GCP_MODEL:-gemini-3.1-pro-preview}"

echo "==> [t=${SECONDS}s] Setting up GCP eval fleet in project=${PROJECT_ID} region=${REGION} model=${MODEL_DEFAULT_NAME}"

# Ensure Service Portal CA is trusted by system tools (curl, go/crane, tofu, kubectl, python).
SERVICE_PORTAL_CA="/etc/service-portal/ca/tls.crt"
install_service_portal_ca() {
  if [ -f "${SERVICE_PORTAL_CA}" ]; then
    mkdir -p /usr/local/share/ca-certificates
    cp "${SERVICE_PORTAL_CA}" /usr/local/share/ca-certificates/service-portal-ca.crt
    if command -v update-ca-certificates >/dev/null 2>&1; then
      update-ca-certificates >/dev/null 2>&1 || true
    fi
    if [ -f /etc/ssl/certs/ca-certificates.crt ] && ! grep -qF "$(head -n 2 "${SERVICE_PORTAL_CA}" | tail -n 1)" /etc/ssl/certs/ca-certificates.crt 2>/dev/null; then
      cat "${SERVICE_PORTAL_CA}" >> /etc/ssl/certs/ca-certificates.crt || true
    fi
    export SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"
    export REQUESTS_CA_BUNDLE="/etc/ssl/certs/ca-certificates.crt"
  fi
}
install_service_portal_ca

# 1. Install base tools + kubectl + helm + tofu + crane + uv (idempotent)
ARCH="$(dpkg --print-architecture)"
CRANE_ARCH="x86_64"
[ "${ARCH}" = "arm64" ] && CRANE_ARCH="arm64"

if ! command -v jq >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1 || ! command -v unzip >/dev/null 2>&1 || ! command -v ssh-keygen >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing base packages"
  retry_cmd 3 apt-get update -qq
  retry_cmd 3 apt-get install -y -qq --no-install-recommends \
    ca-certificates curl git jq openssl openssh-client python3 unzip >/dev/null
  install_service_portal_ca
fi

if ! command -v kubectl >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing kubectl"
  retry_cmd 4 curl -fsSL "https://dl.k8s.io/release/v1.32.2/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl
  chmod +x /usr/local/bin/kubectl
fi

if ! command -v helm >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing helm"
  retry_cmd 4 curl -fsSL "https://get.helm.sh/helm-v3.17.2-linux-${ARCH}.tar.gz" -o /tmp/helm.tgz
  tar -xzf /tmp/helm.tgz -C /tmp
  mv "/tmp/linux-${ARCH}/helm" /usr/local/bin/helm
  rm -rf /tmp/helm.tgz "/tmp/linux-${ARCH}"
fi

if ! command -v tofu >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing OpenTofu"
  retry_cmd 6 curl -fsSL --connect-timeout 15 --max-time 90 "https://github.com/opentofu/opentofu/releases/download/v1.9.1/tofu_1.9.1_linux_${ARCH}.zip" -o /tmp/tofu.zip
  unzip -qo /tmp/tofu.zip tofu -d /usr/local/bin
  chmod +x /usr/local/bin/tofu
  rm -f /tmp/tofu.zip
fi

if ! command -v crane >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing crane"
  retry_cmd 6 curl -fsSL --connect-timeout 15 --max-time 90 "https://github.com/google/go-containerregistry/releases/download/v0.20.3/go-containerregistry_Linux_${CRANE_ARCH}.tar.gz" -o /tmp/crane.tgz
  tar -xzf /tmp/crane.tgz -C /usr/local/bin crane
  chmod +x /usr/local/bin/crane
  rm -f /tmp/crane.tgz
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Installing uv"
  retry_cmd 4 sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
  export PATH="$HOME/.local/bin:$PATH"
fi

# 2. Install Service Portal shims for gke-gcloud-auth-plugin and gcloud get-credentials --dns-endpoint.
# Service Portal injects the real eval-task OAuth2 token on *.googleapis.com, *.gke.goog, and *.pkg.dev.
cat >/usr/local/bin/gke-gcloud-auth-plugin <<'EOF'
#!/usr/bin/env bash
cat <<'JSON'
{"kind":"ExecCredential","apiVersion":"client.authentication.k8s.io/v1beta1","spec":{"interactive":false},"status":{"expirationTimestamp":"2099-01-01T00:00:00Z","token":"service-portal-placeholder"}}
JSON
EOF
chmod +x /usr/local/bin/gke-gcloud-auth-plugin

REAL_GCLOUD="$(type -ap gcloud | grep -v '^/usr/local/bin/gcloud$' | head -n 1)"
[ -n "${REAL_GCLOUD}" ] || { echo "ERROR: real gcloud binary not found" >&2; exit 1; }
cat >/usr/local/bin/gcloud <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = "container" ] && [ "\${2:-}" = "clusters" ] && [ "\${3:-}" = "get-credentials" ]; then
  has_dns=0
  for arg in "\$@"; do
    case "\$arg" in
      --dns-endpoint) has_dns=1 ;;
    esac
  done
  if [ "\$has_dns" -eq 0 ]; then
    exec "${REAL_GCLOUD}" "\$@" --dns-endpoint
  fi
fi
exec "${REAL_GCLOUD}" "\$@"
EOF
chmod +x /usr/local/bin/gcloud

gcloud config set project "${PROJECT_ID}" --quiet >/dev/null

# 3. Mirror prebuilt images from EVAL_IMAGE_REGISTRY to project's Artifact Registry via crane.
[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "ERROR: EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }
COMMIT="$(git -c safe.directory='*' rev-parse HEAD)"
IMAGE_TAG="eval-${COMMIT:0:12}"
AR_PREFIX="${REGION}-docker.pkg.dev/${PROJECT_ID}/kube-agents"

if ! gcloud artifacts repositories describe kube-agents --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Creating Artifact Registry repo kube-agents in ${PROJECT_ID}"
  gcloud artifacts repositories create kube-agents \
    --repository-format=docker \
    --location="${REGION}" \
    --description="Eval runner kube-agents images" \
    --project="${PROJECT_ID}" --quiet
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
  mock-github
)

# Configure crane to send a placeholder Bearer token to Artifact Registry so
# Service Portal's *.pkg.dev ReplaceHeaders rule swaps in the leased project's real OAuth2 token.
mkdir -p "${HOME}/.docker"
cat >"${HOME}/.docker/config.json" <<EOF
{"auths":{"${REGION}-docker.pkg.dev":{"registrytoken":"service-portal-placeholder"}}}
EOF

echo "==> [t=${SECONDS}s] Mirroring ${#ALL_IMAGES[@]} prebuilt images to ${AR_PREFIX}:*:${IMAGE_TAG}"
mirror_one() {
  local name="$1"
  local src="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${COMMIT}"
  local dst="${AR_PREFIX}/${name}:${IMAGE_TAG}"
  retry_cmd 4 crane copy "${src}" "${dst}"
}
export -f mirror_one retry_cmd
export EVAL_IMAGE_REGISTRY COMMIT AR_PREFIX IMAGE_TAG
printf '%s\n' "${ALL_IMAGES[@]}" | xargs -P 4 -I {} bash -c 'mirror_one "$@"' _ {}

# Package & push the two agent plugin images directly via crane append using their Dockerfile base
echo "==> [t=${SECONDS}s] Packaging & pushing plugin images to ${AR_PREFIX}:*:${IMAGE_TAG}"
PUBSUB_PLUGIN_BASE="$(sed -n 's/^FROM[[:space:]]\+//p' agentplugins/pubsub-platform/Dockerfile | head -n1)"
STOCKOUT_PLUGIN_BASE="$(sed -n 's/^FROM[[:space:]]\+//p' agentplugins/gke-stockout-investigator/Dockerfile | head -n1)"
tar -C agentplugins/pubsub-platform/files/platforms/pubsub -cf /tmp/pubsub-platform.tar .
retry_cmd 4 crane --platform=linux/amd64 append \
  -b "${PUBSUB_PLUGIN_BASE}" \
  -f /tmp/pubsub-platform.tar \
  -t "${AR_PREFIX}/pubsub-platform:${IMAGE_TAG}"
tar -C agentplugins/gke-stockout-investigator/files -cf /tmp/gke-stockout-investigator.tar .
retry_cmd 4 crane --platform=linux/amd64 append \
  -b "${STOCKOUT_PLUGIN_BASE}" \
  -f /tmp/gke-stockout-investigator.tar \
  -t "${AR_PREFIX}/gke-stockout-investigator:${IMAGE_TAG}"
rm -f /tmp/pubsub-platform.tar /tmp/gke-stockout-investigator.tar

# 4. Ensure GCS remote state bucket exists
STATE_BUCKET="${PROJECT_ID}-tf-state"
if ! gcloud storage buckets describe "gs://${STATE_BUCKET}" >/dev/null 2>&1; then
  echo "==> [t=${SECONDS}s] Creating remote state bucket gs://${STATE_BUCKET}"
  gcloud storage buckets create "gs://${STATE_BUCKET}" \
    --project="${PROJECT_ID}" \
    --location="${REGION}" \
    --uniform-bucket-level-access --quiet
  gcloud storage buckets update "gs://${STATE_BUCKET}" --versioning --quiet
fi

# 5. Provision host GKE Autopilot cluster & IAM/PubSub via terraform/examples/full-install (infra only)
echo "==> [t=${SECONDS}s] Applying terraform/examples/full-install (infra only) for ${HOST_CLUSTER_NAME}"
(
  cd terraform/examples/full-install
  trap 'rm -f backend_override.tf' EXIT
  cat >backend_override.tf <<EOF
terraform {
  backend "gcs" {
    bucket = "${STATE_BUCKET}"
    prefix = "full-install/${HOST_CLUSTER_NAME}"
  }
}
EOF
  gcloud storage rm "gs://${STATE_BUCKET}/full-install/${HOST_CLUSTER_NAME}/default.tflock" >/dev/null 2>&1 || true
  tofu init -reconfigure -input=false
  tofu apply -auto-approve -input=false \
    -var="project_id=${PROJECT_ID}" \
    -var="cluster_name=${HOST_CLUSTER_NAME}" \
    -var="location=${REGION}" \
    -var="api_server_key=eval-bootstrap-key" \
    -var="model_provider=vertex_ai" \
    -var="allow_external_dns_traffic=true" \
    -var="install_helm_releases=false" \
    -var="enable_drift_pubsub=true" \
    -var="drift_pubsub_topic_publishers=[\"serviceAccount:eval-task@${PROJECT_ID}.iam.gserviceaccount.com\"]" \
    -var="enable_calendar_mode_advice=true"
)

# Set managed OTel scope on host cluster (idempotent)
echo "==> [t=${SECONDS}s] Ensuring managed-otel-scope on ${HOST_CLUSTER_NAME}"
for _ in $(seq 1 20); do
  running="$(gcloud container operations list --project="${PROJECT_ID}" --location="${REGION}" \
    --filter="status!=DONE AND targetLink~'/clusters/${HOST_CLUSTER_NAME}(/|\$)'" --format="value(name)" 2>/dev/null || true)"
  if [ -n "${running}" ]; then
    sleep 15
    continue
  fi
  if gcloud container clusters update "${HOST_CLUSTER_NAME}" \
      --project="${PROJECT_ID}" --location="${REGION}" \
      --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS --quiet 2>/tmp/otel.err; then
    break
  fi
  if ! grep -q "CLUSTER_ALREADY_HAS_OPERATION" /tmp/otel.err; then
    echo "WARNING: managed-otel-scope update returned: $(cat /tmp/otel.err)" >&2
    break
  fi
  sleep 15
done

# 6. Authenticate to platform-agent-host (via --dns-endpoint wrapper) & deploy kube-agents chart
echo "==> [t=${SECONDS}s] Deploying kube-agents Helm chart onto ${HOST_CLUSTER_NAME}"
gcloud container clusters get-credentials "${HOST_CLUSTER_NAME}" --location="${REGION}" --project="${PROJECT_ID}" --quiet
HOST_CONTEXT="$(kubectl config current-context)"

# Apply latest CRDs server-side before helm upgrade (CRDs exceed the 256KB client-side apply annotation limit)
if [ -d charts/kube-agents/crds ]; then
  kubectl --context "${HOST_CONTEXT}" apply --server-side --force-conflicts -f charts/kube-agents/crds/ >/dev/null
fi

# 6a. Deploy in-cluster mock-github (PV-backed git + GitHub REST/GraphQL + Minty /token)
MOCK_GITHUB_HOST="github-mock.${NAMESPACE}.svc.cluster.local"
MOCK_GITHUB_REPO="gke-agentic/${PROJECT_ID}-infra"
MOCK_GITHUB_PKI_DIR="/tmp/mock-github-pki"
MOCK_GITHUB_CA_FILE="/tmp/mock-github-ca.crt"
echo "==> [t=${SECONDS}s] Deploying mock-github (${MOCK_GITHUB_HOST}, repo=${MOCK_GITHUB_REPO})"
mkdir -p "${MOCK_GITHUB_PKI_DIR}"
if [ ! -s "${MOCK_GITHUB_CA_FILE}" ] || [ ! -s "${MOCK_GITHUB_PKI_DIR}/tls.crt" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
    -keyout "${MOCK_GITHUB_PKI_DIR}/ca.key" -out "${MOCK_GITHUB_CA_FILE}" \
    -subj "/CN=mock-github-eval-ca" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
  cat >"${MOCK_GITHUB_PKI_DIR}/leaf.ext" <<EOF
subjectAltName=DNS:${MOCK_GITHUB_HOST},DNS:github-mock,DNS:localhost,IP:127.0.0.1
basicConstraints=CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
authorityKeyIdentifier=keyid
subjectKeyIdentifier=hash
EOF
  openssl req -new -newkey rsa:2048 -nodes \
    -keyout "${MOCK_GITHUB_PKI_DIR}/tls.key" -out "${MOCK_GITHUB_PKI_DIR}/tls.csr" \
    -subj "/CN=${MOCK_GITHUB_HOST}" 2>/dev/null
  openssl x509 -req -in "${MOCK_GITHUB_PKI_DIR}/tls.csr" \
    -CA "${MOCK_GITHUB_CA_FILE}" -CAkey "${MOCK_GITHUB_PKI_DIR}/ca.key" -CAcreateserial \
    -days 30 -out "${MOCK_GITHUB_PKI_DIR}/tls.crt" -extfile "${MOCK_GITHUB_PKI_DIR}/leaf.ext" 2>/dev/null
  rm -f "${MOCK_GITHUB_PKI_DIR}/ca.key" "${MOCK_GITHUB_PKI_DIR}/tls.csr" "${MOCK_GITHUB_PKI_DIR}/leaf.ext"
fi
mkdir -p /usr/local/share/ca-certificates
cp "${MOCK_GITHUB_CA_FILE}" /usr/local/share/ca-certificates/mock-github-ca.crt
if command -v update-ca-certificates >/dev/null 2>&1; then
  update-ca-certificates >/dev/null 2>&1 || true
fi
if [ -f /etc/ssl/certs/ca-certificates.crt ] && ! grep -qF "$(head -n 2 "${MOCK_GITHUB_CA_FILE}" | tail -n 1)" /etc/ssl/certs/ca-certificates.crt 2>/dev/null; then
  cat "${MOCK_GITHUB_CA_FILE}" >> /etc/ssl/certs/ca-certificates.crt || true
fi

kubectl --context "${HOST_CONTEXT}" create namespace "${NAMESPACE}" --dry-run=client -o yaml | \
  kubectl --context "${HOST_CONTEXT}" apply -f - >/dev/null
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" create secret generic github-forge-ca \
  --from-file="ca.crt=${MOCK_GITHUB_CA_FILE}" --dry-run=client -o yaml | \
  kubectl --context "${HOST_CONTEXT}" apply -f - >/dev/null
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" create secret tls mock-github-tls \
  --cert="${MOCK_GITHUB_PKI_DIR}/tls.crt" --key="${MOCK_GITHUB_PKI_DIR}/tls.key" --dry-run=client -o yaml | \
  kubectl --context "${HOST_CONTEXT}" apply -f - >/dev/null
MOCK_GITHUB_TLS_SHA="$(sha256sum "${MOCK_GITHUB_PKI_DIR}/tls.crt" | awk '{print $1}')"

kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" apply -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: mock-github-data
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 1Gi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mock-github
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: mock-github
  template:
    metadata:
      labels:
        app: mock-github
      annotations:
        mock-github/tls-sha: "${MOCK_GITHUB_TLS_SHA}"
    spec:
      containers:
        - name: mock-github
          image: ${AR_PREFIX}/mock-github:${IMAGE_TAG}
          args:
            - -listen=:8443
            - -minty-listen=:8080
            - -data-dir=/data
            - -public-host=${MOCK_GITHUB_HOST}
            - -seed-repo=${MOCK_GITHUB_REPO}
            - -seed-dir=/seed
            - -cert-file=/etc/tls/tls.crt
            - -key-file=/etc/tls/tls.key
          ports:
            - name: https
              containerPort: 8443
            - name: minty
              containerPort: 8080
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 2
            periodSeconds: 5
          resources:
            requests:
              cpu: 250m
              memory: 512Mi
            limits:
              cpu: "1"
              memory: 1Gi
          volumeMounts:
            - name: data
              mountPath: /data
            - name: tls
              mountPath: /etc/tls
              readOnly: true
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: mock-github-data
        - name: tls
          secret:
            secretName: mock-github-tls
---
apiVersion: v1
kind: Service
metadata:
  name: github-mock
spec:
  selector:
    app: mock-github
  ports:
    - name: https
      port: 443
      targetPort: 8443
    - name: minty
      port: 8080
      targetPort: 8080
---
apiVersion: v1
kind: Service
metadata:
  name: github-token-minter
spec:
  selector:
    app: mock-github
  ports:
    - name: http
      port: 8080
      targetPort: 8080
EOF
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" delete networkpolicy allow-mock-github-egress --ignore-not-found >/dev/null
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" rollout status deployment/mock-github --timeout=300s

KEY_DIR="$(umask 077 && mktemp -d)"
trap 'rm -rf "${KEY_DIR}"' EXIT
API_SERVER_KEY="$(kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" get secret platform-agent-secrets -o go-template='{{index .data "API_SERVER_KEY" | base64decode}}' 2>/dev/null || true)"
[ -n "${API_SERVER_KEY}" ] || API_SERVER_KEY="$(openssl rand -hex 32)"
ssh-keygen -q -t ed25519 -N '' -C "kube-agents gcp eval sandbox" -f "${KEY_DIR}/id_sandbox"

# Heal any poisoned release record before upgrading
if helm --kube-context "${HOST_CONTEXT}" -n "${NAMESPACE}" status kube-agents >/dev/null 2>&1; then
  rel_status="$(helm --kube-context "${HOST_CONTEXT}" -n "${NAMESPACE}" status kube-agents -o json | jq -r '.info.status // ""')"
  if [ "${rel_status}" != "deployed" ]; then
    helm --kube-context "${HOST_CONTEXT}" -n "${NAMESPACE}" uninstall kube-agents --wait || true
  fi
fi

retry_cmd 3 helm --kube-context "${HOST_CONTEXT}" upgrade --install kube-agents ./charts/kube-agents \
  --namespace "${NAMESPACE}" --create-namespace \
  --set-string "operator.image.repository=${AR_PREFIX}/k8s-operator" \
  --set-string "operator.image.tag=${IMAGE_TAG}" \
  --set-string "platformAgent.deployment.image.repository=${AR_PREFIX}/platform-agent" \
  --set-string "platformAgent.deployment.image.tag=${IMAGE_TAG}" \
  --set-string "credentialProxy.image.repository=${AR_PREFIX}/credential-proxy" \
  --set-string "credentialProxy.image.tag=${IMAGE_TAG}" \
  --set-string "agentSandbox.image.repository=${AR_PREFIX}/agent-sandbox" \
  --set-string "agentSandbox.image.tag=${IMAGE_TAG}" \
  --set-string "platformAgent.harness.clusterName=${HOST_CLUSTER_NAME}" \
  --set-string "platformAgent.harness.location=${REGION}" \
  --set-string "platformAgent.harness.projectId=${PROJECT_ID}" \
  --set-string "platformAgent.security.serviceAccountAnnotations.iam\.gke\.io/gcp-service-account=kubeagents-platform-gsa@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set "platformAgent.credentials.create=true" \
  --set-string "platformAgent.credentials.data.API_SERVER_KEY=${API_SERVER_KEY}" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PRIVATE_KEY=${KEY_DIR}/id_sandbox" \
  --set-file "platformAgent.credentials.data.SANDBOX_SSH_PUBLIC_KEY=${KEY_DIR}/id_sandbox.pub" \
  --set-string "litellm.modelProvider=vertex_ai" \
  --set-string "litellm.modelDefaultName=${MODEL_DEFAULT_NAME}" \
  --set-string "litellm.vertex.serviceAccountAnnotations.iam\.gke\.io/gcp-service-account=kubeagents-litellm-gsa@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set "litellm.fallback.numRetries=2" \
  --set "litellm.fallback.retryAfterSeconds=20" \
  --set "platformAgent.harness.experimental.shellSandbox.runtimeClassName=" \
  --set "platformAgent.harness.tuning.maxInProgress=5" \
  --set-string "platformAgent.deployment.env[0].name=ALERT_DAILY_LIMIT_WARNING" \
  --set-string "platformAgent.deployment.env[0].value=0" \
  --set-string "platformAgent.deployment.env[1].name=ALERT_DAILY_LIMIT_DRIFT" \
  --set-string "platformAgent.deployment.env[1].value=0" \
  --set-string "platformAgent.deployment.env[2].name=INCIDENT_WORKLOAD_DEDUP_SECONDS" \
  --set-string "platformAgent.deployment.env[2].value=150" \
  --set-string "platformAgent.deployment.env[3].name=CREDENTIAL_PROXY_VCS_READINGS" \
  --set-string "platformAgent.deployment.env[3].value=off" \
  --set-string "platformAgent.deployment.env[4].name=KUBEAGENTS_AUDIT_AUTO_PROMOTE" \
  --set-string "platformAgent.deployment.env[4].value=false" \
  --set-string "platformAgent.deployment.env[5].name=KUBEAGENTS_POST_MERGE_CHECK" \
  --set-string "platformAgent.deployment.env[5].value=silent" \
  --set-string "platformAgent.deployment.env[6].name=POST_MERGE_READS_PER_TICK" \
  --set-string "platformAgent.deployment.env[6].value=5" \
  --set "profiles.cluster.enabled=true" \
  --set-string "profiles.cluster.persona.image.repository=${AR_PREFIX}/persona-cluster" \
  --set-string "profiles.cluster.persona.image.tag=${IMAGE_TAG}" \
  --set-string "profiles.cluster.harness.image.repository=${AR_PREFIX}/a2a-worker" \
  --set-string "profiles.cluster.harness.image.tag=${IMAGE_TAG}" \
  --set "profiles.tse.enabled=true" \
  --set-string "profiles.tse.persona.image.repository=${AR_PREFIX}/persona-tse" \
  --set-string "profiles.tse.persona.image.tag=${IMAGE_TAG}" \
  --set-string "profiles.tse.harness.image.repository=${AR_PREFIX}/a2a-worker" \
  --set-string "profiles.tse.harness.image.tag=${IMAGE_TAG}" \
  --set-string "profiles.fleetAudit.persona.image.repository=${AR_PREFIX}/persona-fleet-audit" \
  --set-string "profiles.fleetAudit.persona.image.tag=${IMAGE_TAG}" \
  --set-string "profiles.fleetAudit.harness.image.repository=${AR_PREFIX}/a2a-worker" \
  --set-string "profiles.fleetAudit.harness.image.tag=${IMAGE_TAG}" \
  --set-string "platformAgent.harness.eventWatcher.alertExclude[0].namespace=eval-kcc-stalled" \
  --set-string "platformAgent.harness.eventWatcher.alertExclude[1].namespace=seeded-reservation" \
  --set "platformAgent.harness.driftDetector.enabled=true" \
  --set-string "platformAgent.harness.driftDetector.subscription=platform-agent-drift-audit-sub" \
  --set "plugins.pubsubPlatform.enabled=true" \
  --set-string "plugins.pubsubPlatform.image.repository=${AR_PREFIX}/pubsub-platform" \
  --set-string "plugins.pubsubPlatform.image.tag=${IMAGE_TAG}" \
  --set "plugins.stockoutInvestigator.enabled=true" \
  --set-string "plugins.stockoutInvestigator.image.repository=${AR_PREFIX}/gke-stockout-investigator" \
  --set-string "plugins.stockoutInvestigator.image.tag=${IMAGE_TAG}" \
  --set "plugins.stockoutInvestigator.applyTuning=false" \
  --set-string "operator.extraEnv[0].name=A2A_GATEWAY_IMAGE" \
  --set-string "operator.extraEnv[0].value=${AR_PREFIX}/a2a-gateway:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[1].name=A2A_CALLOUT_IMAGE" \
  --set-string "operator.extraEnv[1].value=${AR_PREFIX}/a2a-authcallout:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[2].name=A2A_WORKER_IMAGE" \
  --set-string "operator.extraEnv[2].value=${AR_PREFIX}/a2a-worker:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[3].name=A2A_VERIFIER_IMAGE" \
  --set-string "operator.extraEnv[3].value=${AR_PREFIX}/a2a-verifier:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[4].name=A2A_CONSOLE_IMAGE" \
  --set-string "operator.extraEnv[4].value=${AR_PREFIX}/a2a-console:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[5].name=A2A_INJECT_BACKEND" \
  --set-string "operator.extraEnv[5].value=true" \
  --set-string "operator.extraEnv[6].name=A2A_BRIDGE_IMAGE" \
  --set-string "operator.extraEnv[6].value=${AR_PREFIX}/hermes-bridge:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[7].name=A2A_BRIDGE_CONCURRENCY" \
  --set-string "operator.extraEnv[7].value=2" \
  --set-string "operator.extraEnv[8].name=A2A_CARD_STOP" \
  --set-string "operator.extraEnv[8].value=true" \
  --set-string "operator.extraEnv[9].name=A2A_GATEWAY_ELECTION" \
  --set-string "operator.extraEnv[9].value=true" \
  --set-string "operator.extraEnv[10].name=A2A_DISPATCHER_IMAGE" \
  --set-string "operator.extraEnv[10].value=${AR_PREFIX}/a2a-dispatcher:${IMAGE_TAG}" \
  --set-string "operator.extraEnv[11].name=A2A_AGENT_DOOR" \
  --set-string "operator.extraEnv[11].value=true" \
  --set "githubMinter.enabled=false" \
  --set-string "platformAgent.integration.github.gitRepo=" \
  --set-string "platformAgent.integration.forges[0].name=github" \
  --set-string "platformAgent.integration.forges[0].provider=github" \
  --set-string "platformAgent.integration.forges[0].host=${MOCK_GITHUB_HOST}" \
  --set-string "platformAgent.integration.forges[0].namespace=gke-agentic" \
  --set-string "platformAgent.integration.forges[0].caBundleRef.name=github-forge-ca" \
  --set-string "platformAgent.integration.forges[0].caBundleRef.key=ca.crt" \
  --set-string "platformAgent.integration.repositories[0].forge=github" \
  --set-string "platformAgent.integration.repositories[0].repository=https://${MOCK_GITHUB_HOST}/${MOCK_GITHUB_REPO}" \
  --set-string "platformAgent.integration.repositories[0].role=gitops" \
  --wait --timeout 15m

echo "==> [t=${SECONDS}s] Waiting for platform-agent & A2A workloads on ${HOST_CLUSTER_NAME}"
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" rollout status deployment/litellm --timeout=300s
kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" wait --for=condition=InferenceKeysServed=True platformagent/platform-agent --timeout=300s
for dep in platform-agent-gateway platform-agent-credential-proxy platform-agent-a2a-gateway platform-agent-a2a-dispatcher; do
  for _ in $(seq 1 60); do
    kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" get deployment "${dep}" >/dev/null 2>&1 && break
    sleep 5
  done
  kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" rollout status "deployment/${dep}" --timeout=300s
done
for _ in $(seq 1 60); do
  kubectl --context "${HOST_CONTEXT}" -n "${NAMESPACE}" get secret platform-agent-a2a-inject >/dev/null 2>&1 && break
  sleep 2
done

# 7. Provision/verify seeded dirty fleet (bench/tf/fleet)
echo "==> [t=${SECONDS}s] Provisioning/verifying seeded dirty fleet (bench/tf/fleet)"
(
  cd bench/tf/fleet
  gcloud storage rm "gs://${STATE_BUCKET}/seeded-fleet/default.tflock" >/dev/null 2>&1 || true
  tofu init -reconfigure -input=false \
    -backend-config="bucket=${STATE_BUCKET}" \
    -backend-config="prefix=seeded-fleet"
  FLEET_VARS=(
    -var="project_id=${PROJECT_ID}"
    -var="use_dns_endpoint=true"
    -var="fleet_reader_token_creators=[\"serviceAccount:eval-task@${PROJECT_ID}.iam.gserviceaccount.com\"]"
    -var="pool_state_readers=[]"
  )
  # Pass 1: ensure seeded_a & seeded_c exist before full plan reads Gateway API / ComputeClass CRDs.
  tofu_state="$(tofu state list 2>/dev/null || true)"
  if ! grep -q '^google_container_cluster\.seeded_a$' <<<"${tofu_state}"; then
    echo "==> [t=${SECONDS}s] First-time fleet pass 1: creating seeded-a and seeded-c"
    tofu apply -auto-approve -input=false "${FLEET_VARS[@]}" \
      -target=google_container_cluster.seeded_a \
      -target=google_container_cluster.seeded_c
  fi
  echo "==> [t=${SECONDS}s] Running full bench/tf/fleet apply"
  tofu apply -auto-approve -input=false "${FLEET_VARS[@]}"
)

# 8. Populate BENCH_FLEET_KUBECONFIG_DIR
FLEET_DIR="/tmp/kube-agents-fleet-kubeconfigs"
echo "==> [t=${SECONDS}s] Writing seeded-fleet kubeconfigs to ${FLEET_DIR}"
FLEET_PROJECT_ID="${PROJECT_ID}" \
  FLEET_ALLOW_RUNNER_CREDENTIAL=1 \
  BENCH_FLEET_KUBECONFIG_DIR="${FLEET_DIR}" \
  bash hack/fleet-kubeconfigs.sh >/dev/null

# 9. Sync devops-bench Python virtualenv once per taskSet sandbox
echo "==> [t=${SECONDS}s] Syncing bench Python environment"
rm -f bench/.venv 2>/dev/null || true
(cd bench && uv sync --quiet)

# 10. Persist environment for run-gcp-fleet-case.sh
cat >/tmp/eval-gcp-env.sh <<EOF
export PROJECT_ID="${PROJECT_ID}"
export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
export REGION="${REGION}"
export CLUSTER_NAME="${HOST_CLUSTER_NAME}"
export AGENT_CLUSTER_CONTEXT="${HOST_CONTEXT}"
export BENCH_FLEET_KUBECONFIG_DIR="${FLEET_DIR}"
export MODEL_DEFAULT_NAME="${MODEL_DEFAULT_NAME}"
export MOCK_GITHUB_HOST="${MOCK_GITHUB_HOST}"
export MOCK_GITHUB_REPO="${MOCK_GITHUB_REPO}"
export MOCK_GITHUB_CA_FILE="${MOCK_GITHUB_CA_FILE}"
export SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"
export REQUESTS_CA_BUNDLE="/etc/ssl/certs/ca-certificates.crt"
export PATH="/usr/local/bin:\$HOME/.local/bin:\$PATH"
EOF

echo "==> [t=${SECONDS}s] GCP eval fleet setup complete in ${PROJECT_ID}"
