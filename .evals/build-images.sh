#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  ca-certificates git python3 >/dev/null
export DOCKER_BUILDKIT=1

[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }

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

COMMIT="$(git -c safe.directory='*' rev-parse HEAD)"
INPUT_HASH="$(git -c safe.directory='*' ls-tree -r HEAD -- deploy/ k8s-operator/ a2a/ agents/ charts/ kube-proxy/ k8s-api-proxy/ tags.env | sha256sum | cut -c1-16)"
SRC_TAG="src-${INPUT_HASH}"
MOCK_GITHUB_HASH="$(git -c safe.directory='*' ls-tree -r HEAD -- mocks/github/ | sha256sum | cut -c1-16)"
MOCK_SRC_TAG="src-${MOCK_GITHUB_HASH}"

retag_images() {
  local src_tag="$1"
  local dst_tag="$2"
  shift 2
  python3 - "${EVAL_IMAGE_REGISTRY}" "${src_tag}" "${dst_tag}" "$@" <<'PY'
import os, ssl, sys, urllib.request

reg, src_tag, dst_tag, *images = sys.argv[1:]
ca = "/etc/service-portal/ca/tls.crt"
ctx = ssl.create_default_context(cafile=ca) if os.path.exists(ca) else ssl.create_default_context()
accept = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

manifests = {}
for name in images:
    url = f"https://{reg}/v2/kube-agents/{name}/manifests/{src_tag}"
    req = urllib.request.Request(url, headers={"Accept": accept})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            manifests[name] = (resp.headers.get("Content-Type", "application/vnd.oci.image.manifest.v1+json"), resp.read())
    except Exception:
        sys.exit(1)

for name, (ctype, body) in manifests.items():
    for tag in (dst_tag, "latest"):
        url = f"https://{reg}/v2/kube-agents/{name}/manifests/{tag}"
        req = urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            if resp.status not in (200, 201):
                sys.exit(1)
print(f"==> Fast-path cache hit: re-tagged {len(images)} image(s) from {src_tag} to {dst_tag}")
PY
}

MAIN_CACHED=0
if retag_images "${SRC_TAG}" "${COMMIT}" "${ALL_IMAGES[@]}"; then
  MAIN_CACHED=1
fi
MOCK_CACHED=0
if retag_images "${MOCK_SRC_TAG}" "${COMMIT}" "mock-github"; then
  MOCK_CACHED=1
fi
if [ "${MAIN_CACHED}" = "1" ] && [ "${MOCK_CACHED}" = "1" ]; then
  exit 0
fi

apt-get install -y -qq --no-install-recommends \
  curl openssl docker.io docker-buildx >/dev/null

# Wait for DinD sidecar
for _ in $(seq 1 30); do
  if docker info >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
docker info >/dev/null 2>&1 || { echo "Docker daemon at DOCKER_HOST=${DOCKER_HOST:-unset} not reachable" >&2; exit 1; }

# Propagate the service portal interception CA into Docker builds so nested
# containers trust TLS interception without disabling MITM.
# Note: persona-* Dockerfiles are pure static copies from busybox with no network
# calls and must NOT receive .service-portal-ca.crt in their build context.
SERVICE_PORTAL_CA="/etc/service-portal/ca/tls.crt"
if [ -f "${SERVICE_PORTAL_CA}" ]; then
  cp "${SERVICE_PORTAL_CA}" .service-portal-ca.crt
  cp "${SERVICE_PORTAL_CA}" k8s-operator/.service-portal-ca.crt
  cp "${SERVICE_PORTAL_CA}" a2a/.service-portal-ca.crt
  cp "${SERVICE_PORTAL_CA}" mocks/github/.service-portal-ca.crt
  python3 - <<'PY'
import pathlib, re

ca_block_shell = (
    "\nCOPY .service-portal-ca.crt /etc/ssl/certs/service-portal-ca.crt\n"
    "COPY .service-portal-ca.crt /usr/local/share/ca-certificates/service-portal-ca.crt\n"
    "RUN cat /etc/ssl/certs/service-portal-ca.crt >> /etc/ssl/certs/ca-certificates.crt 2>/dev/null || true\n"
    "ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt "
    "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt "
    "NODE_EXTRA_CA_CERTS=/etc/ssl/certs/service-portal-ca.crt\n"
)
ca_block_scratch = (
    "\nENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt "
    "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt "
    "NODE_EXTRA_CA_CERTS=/etc/ssl/certs/service-portal-ca.crt\n"
)

for df_path in [
    "deploy/docker/Dockerfile",
    "deploy/sandbox/Dockerfile",
    "deploy/kube-proxy/Dockerfile",
    "k8s-operator/Dockerfile",
    "a2a/Dockerfile.hermes-bridge",
    "a2a/Dockerfile.gateway",
    "a2a/Dockerfile.authcallout",
    "a2a/Dockerfile.worker",
    "a2a/Dockerfile.verifier",
    "a2a/Dockerfile.console",
    "a2a/Dockerfile.dispatcher",
    "mocks/github/Dockerfile",
]:
    p = pathlib.Path(df_path)
    if not p.exists():
        continue
    text = p.read_text()
    out_lines = []
    for line in text.splitlines(keepends=True):
        out_lines.append(line)
        if re.match(r"^FROM\s+", line):
            lower = line.lower()
            if "distroless" in lower:
                pass
            elif "scratch" in lower:
                out_lines.append(ca_block_scratch)
            else:
                out_lines.append(ca_block_shell)
    p.write_text("".join(out_lines))
PY
fi

PLATFORM="linux/$(docker version --format '{{.Server.Arch}}')"
HERMES_AGENT_TAG="$(sed -n 's/^HERMES_AGENT_TAG=//p' tags.env)"
TAG="kind-local"

build_image() {
  local name="$1"
  shift
  local cache_args=()
  if [ -n "${EVAL_BUILDKIT_CACHE_REPO:-}" ]; then
    local cache_ref="${EVAL_BUILDKIT_CACHE_REPO}:${name}"
    cache_args+=(--cache-from "type=registry,ref=${cache_ref}")
    if [ "${EVAL_BUILDKIT_CACHE_MODE:-read-only}" = "read-write" ]; then
      cache_args+=(--cache-to "type=registry,ref=${cache_ref},mode=max")
    fi
    docker buildx build --load --platform "${PLATFORM}" \
      "${cache_args[@]}" \
      -t "kind.local/${name}:${TAG}" "$@"
  else
    docker build --platform "${PLATFORM}" \
      --build-arg BUILDKIT_INLINE_CACHE=1 \
      --cache-from "${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:latest" \
      -t "kind.local/${name}:${TAG}" "$@"
  fi
}

push_image() {
  local name="$1"
  local src_tag="$2"
  local dest="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${COMMIT}"
  docker tag "kind.local/${name}:${TAG}" "${dest}"
  docker push "${dest}"
  docker tag "kind.local/${name}:${TAG}" "${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${src_tag}"
  docker push "${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${src_tag}"
  docker tag "kind.local/${name}:${TAG}" "${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:latest"
  docker push "${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:latest" || true
}

if [ "${MAIN_CACHED}" != "1" ]; then
  echo "==> Building kube-agents images for ${PLATFORM} (commit ${COMMIT}, buildkit_cache=${EVAL_BUILDKIT_CACHE_REPO:-none} mode=${EVAL_BUILDKIT_CACHE_MODE:-none})"

  build_image platform-agent \
    --build-arg KUBE_AGENTS_VERSION="${TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" \
    --target platform -f deploy/docker/Dockerfile .

  build_image credential-proxy \
    --build-arg KUBE_AGENTS_VERSION="${TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" \
    --target credential-proxy -f deploy/docker/Dockerfile .

  build_image agent-sandbox \
    -f deploy/sandbox/Dockerfile .

  build_image k8s-operator \
    --build-arg VERSION="${TAG}" k8s-operator

  build_image hermes-bridge \
    --build-arg PLATFORM_AGENT_IMAGE="kind.local/platform-agent:${TAG}" \
    -f a2a/Dockerfile.hermes-bridge a2a

  build_image kube-proxy \
    --build-arg KUBE_AGENTS_VERSION="${TAG}" \
    -f deploy/kube-proxy/Dockerfile .

  build_image a2a-gateway -f a2a/Dockerfile.gateway a2a
  build_image a2a-authcallout -f a2a/Dockerfile.authcallout a2a
  build_image a2a-worker -f a2a/Dockerfile.worker .
  build_image a2a-verifier -f a2a/Dockerfile.verifier a2a
  build_image a2a-console -f a2a/Dockerfile.console a2a
  build_image a2a-dispatcher -f a2a/Dockerfile.dispatcher a2a
  build_image persona-cluster -f a2a/Dockerfile.persona-cluster agents/cluster/persona
  build_image persona-tse -f a2a/Dockerfile.persona-tse agents/tse/persona
  build_image persona-fleet-audit -f a2a/Dockerfile.persona-fleet-audit agents/fleet-audit/persona

  echo "==> Pushing prebuilt main images to ${EVAL_IMAGE_REGISTRY} (commit=${COMMIT}, src_tag=${SRC_TAG})"
  for name in "${ALL_IMAGES[@]}"; do
    push_image "${name}" "${SRC_TAG}"
  done
fi

if [ "${MOCK_CACHED}" != "1" ]; then
  echo "==> Building mock-github image for ${PLATFORM} (commit ${COMMIT}, src_tag=${MOCK_SRC_TAG})"
  build_image mock-github -f mocks/github/Dockerfile mocks/github
  push_image "mock-github" "${MOCK_SRC_TAG}"
fi
echo "==> Prebuild complete for commit ${COMMIT}"
