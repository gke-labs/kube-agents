#!/usr/bin/env bash
set -euo pipefail

readonly IMAGE_NAMESPACE="kube-agents"
readonly LOCAL_REPO_PREFIX="kind.local"
readonly LOCAL_IMAGE_TAG="kind-local"
readonly CACHE_MODE_READ_WRITE="read-write"
readonly CACHE_MODE_DEFAULT="read-only"
readonly DOCKER_WAIT_ATTEMPTS=30
readonly DOCKER_WAIT_SLEEP_SECONDS=2
readonly PUSH_MAX_ATTEMPTS=4
readonly PUSH_BACKOFF_STEP_SECONDS=2
readonly SOURCE_HASH_LENGTH=16
readonly SERVICE_PORTAL_CA_PATH="/etc/service-portal/ca/tls.crt"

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
export DOCKER_BUILDKIT=1

[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }

apt-get update -qq
apt-get install -y -qq --no-install-recommends ca-certificates git python3 >/dev/null

COMMIT="$(git -c safe.directory='*' rev-parse HEAD)"
INPUT_HASH="$(git -c safe.directory='*' ls-tree -r HEAD -- deploy/ k8s-operator/ a2a/ agents/ charts/ kube-proxy/ k8s-api-proxy/ tags.env | sha256sum | cut -c1-"${SOURCE_HASH_LENGTH}")"
SRC_TAG="src-${INPUT_HASH}"

retag_images() {
  local src_tag="$1"
  local dst_tag="$2"
  shift 2
  python3 - "${EVAL_IMAGE_REGISTRY}" "${IMAGE_NAMESPACE}" "${SERVICE_PORTAL_CA_PATH}" "${src_tag}" "${dst_tag}" "$@" <<'PY'
import os, ssl, sys, urllib.request

reg, ns, ca, src_tag, dst_tag, *images = sys.argv[1:]
ctx = ssl.create_default_context(cafile=ca) if os.path.exists(ca) else ssl.create_default_context()
accept = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

manifests = {}
for name in images:
    url = f"https://{reg}/v2/{ns}/{name}/manifests/{src_tag}"
    req = urllib.request.Request(url, headers={"Accept": accept})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            manifests[name] = (resp.headers.get("Content-Type", "application/vnd.oci.image.manifest.v1+json"), resp.read())
    except Exception:
        sys.exit(1)

for name, (ctype, body) in manifests.items():
    for tag in (dst_tag, "latest"):
        url = f"https://{reg}/v2/{ns}/{name}/manifests/{tag}"
        req = urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            if resp.status not in (200, 201, 202):
                sys.exit(1)
PY
}

if retag_images "${SRC_TAG}" "${COMMIT}" "${ALL_IMAGES[@]}"; then
  echo "==> Reused cached images via source tag ${SRC_TAG} -> ${COMMIT}"
  exit 0
fi

apt-get install -y -qq --no-install-recommends curl openssl docker.io docker-buildx >/dev/null

for _ in $(seq 1 "${DOCKER_WAIT_ATTEMPTS}"); do
  if docker info >/dev/null 2>&1; then
    break
  fi
  sleep "${DOCKER_WAIT_SLEEP_SECONDS}"
done
docker info >/dev/null 2>&1 || { echo "Docker daemon at DOCKER_HOST=${DOCKER_HOST:-unset} not reachable" >&2; exit 1; }

# Propagate the service portal interception CA into Docker builds so nested
# build stages (go build, apt-get, pip, uv) and runtime a2a-worker pods trust
# TLS interception without disabling MITM.
# Note: persona-* Dockerfiles copy "." into /files/ and must NOT receive the CA file.
if [ -f "${SERVICE_PORTAL_CA_PATH}" ]; then
  cp "${SERVICE_PORTAL_CA_PATH}" .service-portal-ca.crt
  cp "${SERVICE_PORTAL_CA_PATH}" k8s-operator/.service-portal-ca.crt
  cp "${SERVICE_PORTAL_CA_PATH}" a2a/.service-portal-ca.crt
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
    "a2a/Dockerfile.tools",
    "a2a/Dockerfile.dispatcher",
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

build_image() {
  local name="$1"
  shift
  local local_ref="${LOCAL_REPO_PREFIX}/${name}:${LOCAL_IMAGE_TAG}"
  local cache_args=()
  if [ -n "${EVAL_BUILDKIT_CACHE_REPO:-}" ]; then
    local cache_ref="${EVAL_BUILDKIT_CACHE_REPO}:${name}"
    cache_args+=(--cache-from "type=registry,ref=${cache_ref}")
    if [ "${EVAL_BUILDKIT_CACHE_MODE:-${CACHE_MODE_DEFAULT}}" = "${CACHE_MODE_READ_WRITE}" ]; then
      cache_args+=(--cache-to "type=registry,ref=${cache_ref},mode=max")
    fi
    docker buildx build --load --platform "${PLATFORM}" "${cache_args[@]}" -t "${local_ref}" "$@"
  else
    docker build --platform "${PLATFORM}" \
      --build-arg BUILDKIT_INLINE_CACHE=1 \
      --cache-from "${EVAL_IMAGE_REGISTRY}/${IMAGE_NAMESPACE}/${name}:latest" \
      -t "${local_ref}" "$@"
  fi
}

push_image() {
  local name="$1"
  local extra_tag="${2:-}"
  local local_ref="${LOCAL_REPO_PREFIX}/${name}:${LOCAL_IMAGE_TAG}"
  local target="${EVAL_IMAGE_REGISTRY}/${IMAGE_NAMESPACE}/${name}:${COMMIT}"
  docker tag "${local_ref}" "${target}"
  for attempt in $(seq 1 "${PUSH_MAX_ATTEMPTS}"); do
    if docker push "${target}"; then
      break
    fi
    [ "${attempt}" -lt "${PUSH_MAX_ATTEMPTS}" ] || return 1
    sleep $((attempt * PUSH_BACKOFF_STEP_SECONDS))
  done
  if [ -n "${extra_tag}" ]; then
    local extra_target="${EVAL_IMAGE_REGISTRY}/${IMAGE_NAMESPACE}/${name}:${extra_tag}"
    docker tag "${local_ref}" "${extra_target}"
    docker push "${extra_target}" || true
  fi
  local latest_target="${EVAL_IMAGE_REGISTRY}/${IMAGE_NAMESPACE}/${name}:latest"
  docker tag "${local_ref}" "${latest_target}"
  docker push "${latest_target}" || true
}

echo "==> Building ${#ALL_IMAGES[@]} images for ${PLATFORM} (commit ${COMMIT}, src_tag=${SRC_TAG}, buildkit_cache=${EVAL_BUILDKIT_CACHE_REPO:-none} mode=${EVAL_BUILDKIT_CACHE_MODE:-none})"

build_image platform-agent \
  --build-arg KUBE_AGENTS_VERSION="${LOCAL_IMAGE_TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" \
  --target platform -f deploy/docker/Dockerfile .

build_image credential-proxy \
  --build-arg KUBE_AGENTS_VERSION="${LOCAL_IMAGE_TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" \
  --target credential-proxy -f deploy/docker/Dockerfile .

build_image agent-sandbox -f deploy/sandbox/Dockerfile .
build_image k8s-operator --build-arg VERSION="${LOCAL_IMAGE_TAG}" -f k8s-operator/Dockerfile k8s-operator
build_image kube-proxy --build-arg KUBE_AGENTS_VERSION="${LOCAL_IMAGE_TAG}" -f deploy/kube-proxy/Dockerfile .
build_image hermes-bridge -f a2a/Dockerfile.hermes-bridge a2a
build_image a2a-gateway -f a2a/Dockerfile.gateway a2a
build_image a2a-authcallout -f a2a/Dockerfile.authcallout a2a
build_image a2a-worker --build-arg KUBE_AGENTS_VERSION="${LOCAL_IMAGE_TAG}" -f a2a/Dockerfile.worker .
build_image a2a-verifier -f a2a/Dockerfile.verifier a2a
build_image a2a-tools -f a2a/Dockerfile.tools a2a
build_image a2a-dispatcher -f a2a/Dockerfile.dispatcher a2a
build_image persona-cluster -f a2a/Dockerfile.persona-cluster agents/cluster/persona
build_image persona-tse -f a2a/Dockerfile.persona-tse agents/tse/persona
build_image persona-fleet-audit -f a2a/Dockerfile.persona-fleet-audit agents/fleet-audit/persona
build_image persona-helpers -f a2a/Dockerfile.persona-helpers agents/helpers/persona
build_image persona-helpers-cluster -f a2a/Dockerfile.persona-helpers-cluster agents/helpers-cluster/persona
build_image persona-project-planner -f a2a/Dockerfile.persona-project-planner agents/project-planner/persona

echo "==> Pushing ${#ALL_IMAGES[@]} prebuilt images to ${EVAL_IMAGE_REGISTRY} (commit=${COMMIT}, src_tag=${SRC_TAG})"
for name in "${ALL_IMAGES[@]}"; do
  push_image "${name}" "${SRC_TAG}"
done

echo "==> Prebuild complete for commit ${COMMIT}"
