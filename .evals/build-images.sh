#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export DOCKER_BUILDKIT=1

[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }

ALL_IMAGES=(
  platform-agent credential-proxy agent-sandbox k8s-operator hermes-bridge kube-proxy
  a2a-gateway a2a-authcallout a2a-worker a2a-verifier a2a-tools a2a-dispatcher
  persona-cluster persona-tse persona-fleet-audit persona-helpers persona-helpers-cluster persona-project-planner
)

apt-get update -qq
apt-get install -y -qq --no-install-recommends ca-certificates curl git >/dev/null

SRC_TAG="src-$(git -c safe.directory='*' ls-tree -r HEAD -- deploy/ k8s-operator/ a2a/ agents/ charts/ kube-proxy/ k8s-api-proxy/ tags.env | sha256sum | cut -c1-16)"
CA_ARGS=()
[ -f /etc/service-portal/ca/tls.crt ] && CA_ARGS=(--cacert /etc/service-portal/ca/tls.crt)

all_cached() {
  local accept="application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
  for name in "${ALL_IMAGES[@]}"; do
    curl -fsI --max-time 15 "${CA_ARGS[@]}" -H "Accept: ${accept}" \
      "https://${EVAL_IMAGE_REGISTRY}/v2/kube-agents/${name}/manifests/${SRC_TAG}" >/dev/null 2>&1 || return 1
  done
}

if all_cached; then
  echo "==> Reusing cached images for ${SRC_TAG}"
  exit 0
fi

apt-get install -y -qq --no-install-recommends docker.io docker-buildx python3 >/dev/null

for _ in $(seq 1 30); do
  docker info >/dev/null 2>&1 && break
  sleep 2
done
docker info >/dev/null 2>&1 || { echo "Docker daemon not reachable" >&2; exit 1; }

# Propagate service portal CA into Go/Python Dockerfiles so nested builds trust TLS interception.
# persona-* Dockerfiles COPY "." into /files/ and must not receive the CA file.
if [ -f /etc/service-portal/ca/tls.crt ]; then
  cp /etc/service-portal/ca/tls.crt .service-portal-ca.crt
  cp /etc/service-portal/ca/tls.crt k8s-operator/.service-portal-ca.crt
  cp /etc/service-portal/ca/tls.crt a2a/.service-portal-ca.crt
  python3 - <<'PY'
import pathlib, re

ca_shell = (
    "\nCOPY .service-portal-ca.crt /etc/ssl/certs/service-portal-ca.crt\n"
    "COPY .service-portal-ca.crt /usr/local/share/ca-certificates/service-portal-ca.crt\n"
    "RUN cat /etc/ssl/certs/service-portal-ca.crt >> /etc/ssl/certs/ca-certificates.crt 2>/dev/null || true\n"
    "ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt NODE_EXTRA_CA_CERTS=/etc/ssl/certs/service-portal-ca.crt\n"
)
ca_scratch = "\nENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt NODE_EXTRA_CA_CERTS=/etc/ssl/certs/service-portal-ca.crt\n"

for df in [
    "deploy/docker/Dockerfile", "deploy/sandbox/Dockerfile", "deploy/kube-proxy/Dockerfile",
    "k8s-operator/Dockerfile", "a2a/Dockerfile.hermes-bridge", "a2a/Dockerfile.gateway",
    "a2a/Dockerfile.authcallout", "a2a/Dockerfile.worker", "a2a/Dockerfile.verifier",
    "a2a/Dockerfile.tools", "a2a/Dockerfile.dispatcher",
]:
    p = pathlib.Path(df)
    if not p.exists():
        continue
    out = []
    for line in p.read_text().splitlines(keepends=True):
        out.append(line)
        if re.match(r"^FROM\s+", line):
            low = line.lower()
            if "distroless" not in low:
                out.append(ca_scratch if "scratch" in low else ca_shell)
    p.write_text("".join(out))
PY
fi

PLATFORM="linux/$(docker version --format '{{.Server.Arch}}')"
HERMES_AGENT_TAG="$(sed -n 's/^HERMES_AGENT_TAG=//p' tags.env)"

build_and_push() {
  local name="$1"; shift
  local ref="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${SRC_TAG}"
  local cache_args=()
  if [ -n "${EVAL_BUILDKIT_CACHE_REPO:-}" ]; then
    cache_args+=(--cache-from "type=registry,ref=${EVAL_BUILDKIT_CACHE_REPO}:${name}")
    [ "${EVAL_BUILDKIT_CACHE_MODE:-read-only}" = "read-write" ] && cache_args+=(--cache-to "type=registry,ref=${EVAL_BUILDKIT_CACHE_REPO}:${name},mode=max")
    docker buildx build --load --platform "${PLATFORM}" "${cache_args[@]}" -t "${ref}" "$@"
  else
    docker build --platform "${PLATFORM}" -t "${ref}" "$@"
  fi
  for attempt in 1 2 3 4; do
    docker push "${ref}" && return 0
    [ "${attempt}" -lt 4 ] || return 1
    sleep $((attempt * 2))
  done
}

echo "==> Building and pushing ${#ALL_IMAGES[@]} images for ${PLATFORM} (tag=${SRC_TAG})"
build_and_push platform-agent --build-arg KUBE_AGENTS_VERSION="${SRC_TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" --target platform -f deploy/docker/Dockerfile .
build_and_push credential-proxy --build-arg KUBE_AGENTS_VERSION="${SRC_TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" --target credential-proxy -f deploy/docker/Dockerfile .
build_and_push agent-sandbox -f deploy/sandbox/Dockerfile .
build_and_push k8s-operator --build-arg VERSION="${SRC_TAG}" -f k8s-operator/Dockerfile k8s-operator
build_and_push kube-proxy --build-arg KUBE_AGENTS_VERSION="${SRC_TAG}" -f deploy/kube-proxy/Dockerfile .
build_and_push hermes-bridge -f a2a/Dockerfile.hermes-bridge a2a
build_and_push a2a-gateway -f a2a/Dockerfile.gateway a2a
build_and_push a2a-authcallout -f a2a/Dockerfile.authcallout a2a
build_and_push a2a-worker --build-arg KUBE_AGENTS_VERSION="${SRC_TAG}" -f a2a/Dockerfile.worker .
build_and_push a2a-verifier -f a2a/Dockerfile.verifier a2a
build_and_push a2a-tools -f a2a/Dockerfile.tools a2a
build_and_push a2a-dispatcher -f a2a/Dockerfile.dispatcher a2a
build_and_push persona-cluster -f a2a/Dockerfile.persona-cluster agents/cluster/persona
build_and_push persona-tse -f a2a/Dockerfile.persona-tse agents/tse/persona
build_and_push persona-fleet-audit -f a2a/Dockerfile.persona-fleet-audit agents/fleet-audit/persona
build_and_push persona-helpers -f a2a/Dockerfile.persona-helpers agents/helpers/persona
build_and_push persona-helpers-cluster -f a2a/Dockerfile.persona-helpers-cluster agents/helpers-cluster/persona
build_and_push persona-project-planner -f a2a/Dockerfile.persona-project-planner agents/project-planner/persona
echo "==> Prebuild complete (${SRC_TAG})"
