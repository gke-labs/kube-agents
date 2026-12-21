#!/usr/bin/env bash
set -euo pipefail

# Latest stable Gitea release (v28.5.0, published 2026-12-17) pulled through
# mirror.gcr.io so Docker Hub pulls do not hit anonymous rate limits.
readonly GITEA_UPSTREAM_IMAGE="mirror.gcr.io/gitea/gitea:28.5.0-rootless"
readonly PUSH_ATTEMPTS=4

export DEBIAN_FRONTEND=noninteractive
export DOCKER_BUILDKIT=1

[ -n "${EVAL_IMAGE_REGISTRY:-}" ] || { echo "EVAL_IMAGE_REGISTRY is not set" >&2; exit 1; }

retry() {
  local max="$1" n=1; shift
  until "$@"; do
    [ "$n" -ge "$max" ] && return 1
    sleep $((n * 2))
    n=$((n + 1))
  done
}

retry 4 apt-get update -qq
retry 4 apt-get install -y -qq --no-install-recommends ca-certificates docker.io docker-buildx git >/dev/null

for _ in $(seq 1 30); do
  docker info >/dev/null 2>&1 && break
  sleep 2
done
docker info >/dev/null 2>&1 || { echo "Docker daemon not reachable" >&2; exit 1; }

TAG="${EVAL_PREBUILD_INPUT_HASH:+src-${EVAL_PREBUILD_INPUT_HASH:0:16}}"
TAG="${TAG:-$(git -c safe.directory='*' rev-parse --short HEAD)}"
PLATFORM="linux/$(docker version --format '{{.Server.Arch}}')"
HERMES_AGENT_TAG="$(sed -n 's/^HERMES_AGENT_TAG=//p' tags.env)"
[ -n "${HERMES_AGENT_TAG}" ] || { echo "HERMES_AGENT_TAG not found in tags.env" >&2; exit 1; }

build_and_push() {
  local name="$1"; shift
  local ref="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${TAG}"
  local cache_args=()
  if [ -n "${EVAL_BUILDKIT_CACHE_REPO:-}" ]; then
    cache_args+=(--cache-from "type=registry,ref=${EVAL_BUILDKIT_CACHE_REPO}:${name}")
    [ "${EVAL_BUILDKIT_CACHE_MODE:-read-only}" = "read-write" ] && cache_args+=(--cache-to "type=registry,ref=${EVAL_BUILDKIT_CACHE_REPO}:${name},mode=max,ignore-error=true")
    docker buildx build --load --platform "${PLATFORM}" "${cache_args[@]}" -t "${ref}" "$@"
  else
    docker build --platform "${PLATFORM}" -t "${ref}" "$@"
  fi
  for attempt in $(seq 1 "${PUSH_ATTEMPTS}"); do
    docker push "${ref}" && return 0
    [ "${attempt}" -lt "${PUSH_ATTEMPTS}" ] || return 1
    sleep $((attempt * 2))
  done
}

mirror_image() {
  local name="$1" src="$2"
  local ref="${EVAL_IMAGE_REGISTRY}/kube-agents/${name}:${TAG}"
  retry "${PUSH_ATTEMPTS}" docker pull --platform "${PLATFORM}" "${src}"
  docker tag "${src}" "${ref}"
  for attempt in $(seq 1 "${PUSH_ATTEMPTS}"); do
    docker push "${ref}" && return 0
    [ "${attempt}" -lt "${PUSH_ATTEMPTS}" ] || return 1
    sleep $((attempt * 2))
  done
}

echo "==> Building and pushing 18 images + gitea mirror for ${PLATFORM} (tag=${TAG})"
build_and_push platform-agent --build-arg KUBE_AGENTS_VERSION="${TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" --target platform -f deploy/docker/Dockerfile .
build_and_push credential-proxy --build-arg KUBE_AGENTS_VERSION="${TAG}" --build-arg HERMES_AGENT_TAG="${HERMES_AGENT_TAG}" --target credential-proxy -f deploy/docker/Dockerfile .
build_and_push agent-sandbox -f deploy/sandbox/Dockerfile .
build_and_push k8s-operator --build-arg VERSION="${TAG}" -f k8s-operator/Dockerfile k8s-operator
build_and_push kube-proxy --build-arg KUBE_AGENTS_VERSION="${TAG}" -f deploy/kube-proxy/Dockerfile .
build_and_push hermes-bridge -f a2a/Dockerfile.hermes-bridge a2a
build_and_push a2a-gateway -f a2a/Dockerfile.gateway a2a
build_and_push a2a-authcallout -f a2a/Dockerfile.authcallout a2a
build_and_push a2a-worker --build-arg KUBE_AGENTS_VERSION="${TAG}" -f a2a/Dockerfile.worker .
build_and_push a2a-verifier -f a2a/Dockerfile.verifier a2a
build_and_push a2a-tools -f a2a/Dockerfile.tools a2a
build_and_push a2a-dispatcher -f a2a/Dockerfile.dispatcher a2a
build_and_push persona-cluster -f a2a/Dockerfile.persona-cluster agents/cluster/persona
build_and_push persona-tse -f a2a/Dockerfile.persona-tse agents/tse/persona
build_and_push persona-fleet-audit -f a2a/Dockerfile.persona-fleet-audit agents/fleet-audit/persona
build_and_push persona-helpers -f a2a/Dockerfile.persona-helpers agents/helpers/persona
build_and_push persona-helpers-cluster -f a2a/Dockerfile.persona-helpers-cluster agents/helpers-cluster/persona
build_and_push persona-project-planner -f a2a/Dockerfile.persona-project-planner agents/project-planner/persona
mirror_image gitea "${GITEA_UPSTREAM_IMAGE}"
echo "==> Prebuild complete (${TAG})"
