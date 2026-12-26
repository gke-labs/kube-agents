#!/usr/bin/env bash
# ==============================================================================
# 🛠️ Fast Local Development: Rebuild & Redeploy Agent
# ==============================================================================
# Script to build, push, and redeploy the platform agent image
# for fast local iteration and testing.
# ==============================================================================

set -e

# The Hermes bridge sidecar's image. The operator takes it from the agent image
# on the PlatformAgent: the same registry path and tag, with this name
# (a2aBridgeImage in k8s-operator/internal/controller/platformagent_a2a_bridge.go).
# So a dev tag that has no bridge image leaves the agent pod unable to start.
# It is the bridge binary on a distroless base, built from the a2a module (paths from the repository root).
readonly BRIDGE_IMAGE_NAME="hermes-bridge"
readonly BRIDGE_DOCKERFILE="a2a/Dockerfile.hermes-bridge"
readonly BRIDGE_BUILD_CONTEXT="a2a"
readonly BRIDGE_BUILD_CONFIG="scripts/dev/cloudbuild-hermes-bridge.yaml"

# The shell sandbox's image. The agent runs skill scripts in the sandbox from
# the sandbox image's own copy of agents/platform/skills/, and the operator
# takes the sandbox from its own release, not from the agent image. So the
# rebuild builds it under the dev tag and pins it on the PlatformAgent
# (spec.harness.experimental.shellSandbox.image); without the pin a skill-script
# change runs the installed release's scripts.
readonly SANDBOX_IMAGE_NAME="agent-sandbox"
readonly SANDBOX_DOCKERFILE="deploy/sandbox/Dockerfile"
readonly SANDBOX_BUILD_CONFIG="deploy/sandbox/cloudbuild.yaml"
# The rebuild waits for the sandbox to roll onto the pinned image, and
# --clear-sandbox-pin removes that pin and waits for the sandbox to roll back to
# the operator's image; both read back the image its pod runs. The sandbox is
# the StatefulSet <agent>-shell, its pod <agent>-shell-0 and its container
# `shell` (shellSandboxName and
# shellSandboxContainerName in k8s-operator/internal/controller/shell_sandbox_manifests.go).
readonly SANDBOX_STATEFULSET_SUFFIX="-shell"
readonly SANDBOX_POD_ORDINAL_SUFFIX="-0"
readonly SANDBOX_CONTAINER_NAME="shell"
readonly SANDBOX_PIN_JSON_PATH="/spec/harness/experimental/shellSandbox/image"
# The shape of the pins this script writes: an agent-sandbox image, in any
# registry, at a dev tag. The clear mode removes only pins of this shape, so a
# pin of another shape that the rebuild did not overwrite stays.
readonly DEV_TAG_PREFIX="dev-"
# How long the operator gets to move the StatefulSet's template to or off the
# pinned image, and the rollout after it.
readonly SANDBOX_TEMPLATE_WAIT_ATTEMPTS=60
readonly SANDBOX_TEMPLATE_WAIT_INTERVAL_S=5
readonly SANDBOX_ROLLOUT_TIMEOUT="300s"

# scripts/dev/ is two levels below the repository root, and the shared helpers
# are its sibling in scripts/installer/.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
INSTALLER_DIR="${REPO_ROOT}/scripts/installer"
# Pointed at the installer helpers rather than at this directory: load_state
# creates the file when it is absent, and defaulting it from SCRIPT_DIR would
# leave a stray scripts/dev/vars.sh behind.
# shellcheck disable=SC2034 # read by the installer's load_state, sourced below
VARS_FILE="${INSTALLER_DIR}/vars.sh"

# ─── ANSI Colors ──────────────────────────────────────────────────────────────
source "${INSTALLER_DIR}/common.sh" "$@"

# ─── Argument Parsing ─────────────────────────────────────────────────────────
USE_LOCAL_BUILD=0
CLEAR_SANDBOX_PIN=0
# Set by the redeploy once a PlatformAgent carries the sandbox pin.
SANDBOX_PINNED=0
SELECTED_AGENT=""
for arg in "$@"; do
  case $arg in
    --local) USE_LOCAL_BUILD=1 ;;
    --clear-sandbox-pin) CLEAR_SANDBOX_PIN=1 ;;
    platform) SELECTED_AGENT="$arg" ;;
    *) ;;
  esac
done

if [ -z "$SELECTED_AGENT" ]; then
  if is_non_interactive; then
    SELECTED_AGENT="platform"
  else
    echo -ne "  ${C_CYAN}Select agent to rebuild (platform) [${C_WHITE}platform${C_CYAN}]: ${C_RESET}"
    read -r input_val
    SELECTED_AGENT="${input_val:-platform}"
  fi
fi

SELECTED_AGENT=$(echo "$SELECTED_AGENT" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
if [[ ! "$SELECTED_AGENT" =~ ^(platform)$ ]]; then
  print_error "Invalid agent '$SELECTED_AGENT'. Must be one of: platform."
  exit 1
fi

case "$SELECTED_AGENT" in
  platform)
    AGENT_TARGET="platform"
    IMAGE_NAME="platform-agent"
    CR_KIND="PlatformAgent"
    CR_RESOURCE="platformagents.kubeagents.x-k8s.io"
    ;;
esac

# ─── Prerequisites Check ──────────────────────────────────────────────────────
print_step "Checking Local Prerequisites"
if [ "$USE_LOCAL_BUILD" -eq 1 ]; then
  check_prereqs "gcloud" "kubectl" "docker" "python3"
else
  check_prereqs "gcloud" "kubectl" "python3"
fi

# ─── Configuration & State Restoration ────────────────────────────────────────
print_step "Setting up Configuration State for Dev Rebuild"
load_state

ACTIVE_PROJECT="$(gcloud config get-value project 2>/dev/null || echo "")"
DEFAULT_PROJECT_ID="${ACTIVE_PROJECT:-$(whoami 2>/dev/null || echo "user")}"

init_var "PROJECT_ID" "$DEFAULT_PROJECT_ID" "Enter Target GCP Project ID"
init_var "REGION" "$DEFAULT_REGION" "Enter GCP Region for Artifact Registry & GKE"
init_var "CLUSTER_NAME" "$DEFAULT_CLUSTER_NAME" "Enter Host GKE Cluster Name"
init_var "GCP_ARTIFACT_REGISTRY_REPO_NAME" "${GCP_ARTIFACT_REGISTRY_REPO_NAME:-${REPO_NAME:-kube-agents}}" "Enter Artifact Registry Repository Name"

# Optional Cloud Build private worker pool. Unset by default, so builds keep
# going to the project's default pool. Opt in by exporting a full resource
# name: projects/PROJECT/locations/REGION/workerPools/POOL
# The region is read back out of that name because `gcloud builds submit`
# otherwise falls back to the `global` region, which cannot reach a regional
# pool.
BUILD_POOL_ARGS=()
if [ -n "${CLOUD_BUILD_WORKER_POOL:-}" ]; then
  case "$CLOUD_BUILD_WORKER_POOL" in
    projects/*/locations/*/workerPools/*) ;;
    *)
      print_error "CLOUD_BUILD_WORKER_POOL must be a full resource name: projects/PROJECT/locations/REGION/workerPools/POOL"
      exit 1
      ;;
  esac
  BUILD_POOL_ARGS=(
    --worker-pool="$CLOUD_BUILD_WORKER_POOL"
    --region="$(echo "$CLOUD_BUILD_WORKER_POOL" | cut -d'/' -f4)"
  )
fi

# Resolve HERMES_AGENT_TAG from tags.env
HERMES_AGENT_TAG=""
if [ -f "${REPO_ROOT}/tags.env" ]; then
  HERMES_AGENT_TAG=$(grep '^HERMES_AGENT_TAG=' "${REPO_ROOT}/tags.env" | cut -d'=' -f2 | tr -d '\r"' | tr -d "'")
fi
if [ -z "$HERMES_AGENT_TAG" ]; then
  print_error "Could not resolve HERMES_AGENT_TAG from ${REPO_ROOT}/tags.env"
  exit 1
fi

DEV_TAG="${DEV_TAG_PREFIX}$(date +%Y%m%d-%H%M%S)"
IMAGE_BASE="$REGION-docker.pkg.dev/$PROJECT_ID/$GCP_ARTIFACT_REGISTRY_REPO_NAME/$IMAGE_NAME"
IMAGE_URI="$IMAGE_BASE:$DEV_TAG"
IMAGE_URI_LATEST="$IMAGE_BASE:latest"
PROXY_IMAGE_BASE="$REGION-docker.pkg.dev/$PROJECT_ID/$GCP_ARTIFACT_REGISTRY_REPO_NAME/credential-proxy"
PROXY_IMAGE_URI="$PROXY_IMAGE_BASE:$DEV_TAG"
PROXY_IMAGE_URI_LATEST="$PROXY_IMAGE_BASE:latest"
BRIDGE_IMAGE_URI="$REGION-docker.pkg.dev/$PROJECT_ID/$GCP_ARTIFACT_REGISTRY_REPO_NAME/$BRIDGE_IMAGE_NAME:$DEV_TAG"
SANDBOX_IMAGE_BASE="$REGION-docker.pkg.dev/$PROJECT_ID/$GCP_ARTIFACT_REGISTRY_REPO_NAME/$SANDBOX_IMAGE_NAME"
SANDBOX_IMAGE_URI="$SANDBOX_IMAGE_BASE:$DEV_TAG"
SANDBOX_IMAGE_URI_LATEST="$SANDBOX_IMAGE_BASE:latest"

# ─── Step Implementations ─────────────────────────────────────────────────────

# Step 1: Verify / Create Artifact Registry Repository
verify_registry() {
  gcloud artifacts repositories describe "$GCP_ARTIFACT_REGISTRY_REPO_NAME" --location="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1
}
execute_registry() {
  print_info "Creating Artifact Registry repository '$GCP_ARTIFACT_REGISTRY_REPO_NAME' in location '$REGION'..."
  gcloud artifacts repositories create "$GCP_ARTIFACT_REGISTRY_REPO_NAME" \
      --repository-format=docker \
      --location="$REGION" \
      --project="$PROJECT_ID" \
      --description="Kubernetes Agentic Harness repository for local development" || return 1
  # Only claim a registry this script actually created: the flag records that
  # this tooling made it. teardown_dev_01_gcp_artifact_registry.sh deletes the
  # repository and every image in it, after asking, and clears the flag.
  save_var "DEV_ARTIFACT_REGISTRY_CREATED" "true"
}

# Step 2: Build & Push Image
verify_image_build() {
  # Always return 1 so local changes are always rebuilt when running this dev tool
  return 1
}
execute_image_build() {
  if [ "$USE_LOCAL_BUILD" -eq 1 ]; then
    print_info "Building '$AGENT_TARGET' agent locally using Docker..."
    docker pull "$IMAGE_URI_LATEST" 2>/dev/null || true
    # --platform linux/amd64: these images deploy to amd64 GKE nodes, and the
    # multi-arch bases otherwise resolve to this machine's architecture (#560).
    # KUBE_AGENTS_VERSION is the dev tag: it is what the agent's remote MCP
    # calls report as their User-Agent, so traffic from a hand-built image is
    # distinguishable from a published one.
    DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --cache-from "$IMAGE_URI_LATEST" --build-arg BUILDKIT_INLINE_CACHE=1 --build-arg HERMES_AGENT_TAG="$HERMES_AGENT_TAG" --build-arg KUBE_AGENTS_VERSION="$DEV_TAG" --target "$AGENT_TARGET" -t "$IMAGE_URI" -t "$IMAGE_URI_LATEST" -f "${REPO_ROOT}/deploy/docker/Dockerfile" "${REPO_ROOT}" || return 1
    print_info "Pushing images to Artifact Registry ($IMAGE_BASE)..."
    docker push "$IMAGE_URI" || return 1
    docker push "$IMAGE_URI_LATEST" || return 1
    DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --cache-from "$PROXY_IMAGE_URI_LATEST" --build-arg BUILDKIT_INLINE_CACHE=1 --build-arg HERMES_AGENT_TAG="$HERMES_AGENT_TAG" --target credential-proxy -t "$PROXY_IMAGE_URI" -t "$PROXY_IMAGE_URI_LATEST" -f "${REPO_ROOT}/deploy/docker/Dockerfile" "${REPO_ROOT}" || return 1
    docker push "$PROXY_IMAGE_URI" || return 1
    docker push "$PROXY_IMAGE_URI_LATEST" || return 1
    # The bridge image, under the agent image's tag: the operator takes the
    # bridge from the deployed agent image's registry path and tag.
    docker build --platform linux/amd64 -t "$BRIDGE_IMAGE_URI" -f "${REPO_ROOT}/${BRIDGE_DOCKERFILE}" "${REPO_ROOT}/${BRIDGE_BUILD_CONTEXT}" || return 1
    docker push "$BRIDGE_IMAGE_URI" || return 1
    DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --cache-from "$SANDBOX_IMAGE_URI_LATEST" --build-arg BUILDKIT_INLINE_CACHE=1 -t "$SANDBOX_IMAGE_URI" -t "$SANDBOX_IMAGE_URI_LATEST" -f "${REPO_ROOT}/${SANDBOX_DOCKERFILE}" "${REPO_ROOT}" || return 1
    docker push "$SANDBOX_IMAGE_URI" || return 1
    docker push "$SANDBOX_IMAGE_URI_LATEST" || return 1
  else
    print_info "Submitting build for '$AGENT_TARGET' agent to Google Cloud Build..."
    print_info "Target Images: $IMAGE_URI and $IMAGE_URI_LATEST"
    (
      cd "${REPO_ROOT}"
      gcloud builds submit \
          --config="deploy/docker/cloudbuild.yaml" \
          --substitutions="_IMAGE_URI=${IMAGE_URI},_IMAGE_URI_LATEST=${IMAGE_URI_LATEST},_TARGET=${AGENT_TARGET},_HERMES_AGENT_TAG=${HERMES_AGENT_TAG},_KUBE_AGENTS_VERSION=${DEV_TAG}" \
          --project="${PROJECT_ID}" \
          ${BUILD_POOL_ARGS[@]+"${BUILD_POOL_ARGS[@]}"} \
          .
    ) || return 1
    (
      cd "${REPO_ROOT}"
      gcloud builds submit \
          --config="deploy/docker/cloudbuild.yaml" \
          --substitutions="_IMAGE_URI=${PROXY_IMAGE_URI},_IMAGE_URI_LATEST=${PROXY_IMAGE_URI_LATEST},_TARGET=credential-proxy,_HERMES_AGENT_TAG=${HERMES_AGENT_TAG}" \
          --project="${PROJECT_ID}" \
          ${BUILD_POOL_ARGS[@]+"${BUILD_POOL_ARGS[@]}"} \
          .
    ) || return 1
    # The bridge image, under the agent image's tag.
    (
      cd "${REPO_ROOT}"
      gcloud builds submit \
          --config="${BRIDGE_BUILD_CONFIG}" \
          --substitutions="_BRIDGE_URI=${BRIDGE_IMAGE_URI}" \
          --project="${PROJECT_ID}" \
          ${BUILD_POOL_ARGS[@]+"${BUILD_POOL_ARGS[@]}"} \
          .
    ) || return 1
    (
      cd "${REPO_ROOT}"
      gcloud builds submit \
          --config="${SANDBOX_BUILD_CONFIG}" \
          --substitutions="_IMAGE_URI=${SANDBOX_IMAGE_URI},_IMAGE_URI_LATEST=${SANDBOX_IMAGE_URI_LATEST}" \
          --project="${PROJECT_ID}" \
          ${BUILD_POOL_ARGS[@]+"${BUILD_POOL_ARGS[@]}"} \
          .
    ) || return 1
  fi
}

# Step 3: Connect to Host GKE Cluster
verify_kubeconfig() {
  local current_ctx
  current_ctx=$(kubectl config current-context 2>/dev/null || echo "")
  [[ "$current_ctx" == *"${PROJECT_ID}"* && "$current_ctx" == *"${CLUSTER_NAME}"* ]]
}
execute_kubeconfig() {
  connect_cluster
}

# Step 4: Trigger Redeployment in GKE
verify_redeploy() {
  # Always return 1 to force redeployment of the updated image
  return 1
}
execute_redeploy() {
  # The operator renders the credential broker and hermes-bridge from this tag too;
  # pointing the CR at it before both exist takes the gateway down, and a sandbox
  # pin to a missing image leaves the agent with no shell (check_image_override.py).
  print_info "Checking the images the operator derives from ${IMAGE_URI}, and the sandbox image..."
  python3 "${REPO_ROOT}/scripts/dev/check_image_override.py" --agent-image "${IMAGE_URI}" --sandbox-image "${SANDBOX_IMAGE_URI}" || {
    print_error "Not redeploying: an image this redeploy points the operator at is missing (above)."
    return 1
  }
  print_info "Searching for running instances of ${CR_KIND} across cluster..."
  local cr_found=0
  if kubectl get crd "${CR_RESOURCE}" >/dev/null 2>&1; then
    local instances
    instances=$(kubectl get "${CR_RESOURCE}" -A -o jsonpath='{range .items[*]}{.metadata.namespace}:{.metadata.name}{"\n"}{end}' 2>/dev/null || echo "")
    if [ -n "$instances" ]; then
      for inst in $instances; do
        local ns="${inst%%:*}"
        local name="${inst#*:}"
        print_info "Updating Custom Resource '${name}' (${CR_KIND}) in namespace '${ns}' to use image '${IMAGE_BASE}' tag '${DEV_TAG}' and sandbox '${SANDBOX_IMAGE_URI}'..."
        kubectl patch "${CR_RESOURCE}" "${name}" -n "${ns}" --type='merge' -p '{"spec":{"deployment":{"image":"'"${IMAGE_BASE}"'","tag":"'"${DEV_TAG}"'"},"harness":{"experimental":{"shellSandbox":{"image":"'"${SANDBOX_IMAGE_URI}"'"}}}}}' || return 1
        cr_found=1
        SANDBOX_PINNED=1
        # A run started before the sandbox rolls would use the old sandbox's
        # skill scripts, so the redeploy ends only once it runs the dev image.
        print_info "Waiting for the shell sandbox of '${name}' to run '${SANDBOX_IMAGE_URI}'..."
        wait_for_sandbox_roll "${ns}" "${name}" "${SANDBOX_IMAGE_URI}" "" || return 1
        print_success "Shell sandbox of '${name}' in '${ns}' runs '${SANDBOX_ROLLED_IMAGE}'."
      done
    fi
  fi

  if [ "$cr_found" -eq 0 ]; then
    print_warning "No active ${CR_KIND} custom resources found in cluster."
  fi

  print_info "Searching for Kubernetes Deployments matching '${AGENT_TARGET}' across cluster..."
  local deployments
  deployments=$(kubectl get deployments -A -o jsonpath='{range .items[*]}{.metadata.namespace}:{.metadata.name}{"\n"}{end}' 2>/dev/null || echo "")
  local dep_found=0
  if [ -n "$deployments" ]; then
    for dep_entry in $deployments; do
      local ns="${dep_entry%%:*}"
      local dep="${dep_entry#*:}"
      if [[ "$dep" == *"${AGENT_TARGET}"* ]]; then
        print_info "Triggering rolling update for Deployment '${dep}' in namespace '${ns}'..."
        # Set image in case it's a standalone deployment not managed by a CR
        local container_name
        local container_names
        # Both lists: the credential proxy is a native sidecar, so it is an
        # initContainer. Querying only .containers[] silently skips its image
        # update and leaves the dev loop running a stale proxy.
        container_names=$(kubectl get deployment "${dep}" -n "${ns}" -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\n"}{end}{range .spec.template.spec.initContainers[*]}{.name}{"\n"}{end}') || return 1
        # Both containers built from the credential-proxy image, wherever they
        # turn up: `envoy-credential-proxy` is the credential runtime, now a
        # native sidecar in the agent pod, and `agent-api-auth` is what is left
        # of it in the gateway pod. Matching by name rather than by Deployment
        # or by which list it sits in is what keeps this working across both.
        local image_updates=()
        local proxy_container
        for proxy_container in envoy-credential-proxy agent-api-auth; do
          if echo "$container_names" | grep -Fxq "${proxy_container}"; then
            image_updates+=("${proxy_container}=${PROXY_IMAGE_URI}")
          fi
        done
        container_name=$(echo "$container_names" | grep -E "agent|${AGENT_TARGET}" | grep -Fxv agent-api-auth | head -n 1)
        if [ -n "$container_name" ]; then
          image_updates=("${container_name}=${IMAGE_URI}" ${image_updates[@]+"${image_updates[@]}"})
        fi
        # A Deployment whose name holds the agent's but runs neither container
        # (the a2a callout on a next install) has nothing of ours to update.
        if [ ${#image_updates[@]} -eq 0 ]; then
          print_info "No agent or credential-proxy container in Deployment '${dep}'; skipping."
          continue
        fi
        kubectl set image "deployment/${dep}" -n "${ns}" "${image_updates[@]}" || return 1
        dep_found=1
      fi
    done
  fi

  if [ "$dep_found" -eq 0 ] && [ "$cr_found" -eq 0 ]; then
    print_warning "Could not locate matching running workloads for '${SELECTED_AGENT}'. Please verify your cluster deployment state."
  else
    print_success "Redeployment triggered successfully for '${SELECTED_AGENT}'!"
  fi
}

# --clear-sandbox-pin: remove each PlatformAgent's shell sandbox pin, wait until
# the operator has moved the sandbox StatefulSet off the pinned image and the
# rollout is done, and read back the image the sandbox pod runs.
# wait_for_sandbox_roll <namespace> <agent> <want> <avoid>: wait until the
# operator has written the sandbox StatefulSet's template (to <want> when it is
# set, else to anything but <avoid>), wait for its rollout, and check that pod
# <agent>-shell-0 runs that image. Sets SANDBOX_ROLLED_IMAGE.
wait_for_sandbox_roll() {
  local ns="$1" name="$2" want="$3" avoid="$4"
  local sts="${name}${SANDBOX_STATEFULSET_SUFFIX}" template="" image="" attempt
  for ((attempt = 1; attempt <= SANDBOX_TEMPLATE_WAIT_ATTEMPTS; attempt++)); do
    template=$(kubectl get statefulset "${sts}" -n "${ns}" \
      -o jsonpath='{.spec.template.spec.containers[?(@.name=="'"${SANDBOX_CONTAINER_NAME}"'")].image}') || return 1
    if [ -n "$want" ]; then
      [ "$template" = "$want" ] && break
    else
      [ -n "$template" ] && [ "$template" != "$avoid" ] && break
    fi
    sleep "$SANDBOX_TEMPLATE_WAIT_INTERVAL_S"
  done
  if [ -n "$want" ] && [ "$template" != "$want" ]; then
    print_error "StatefulSet '${sts}' in '${ns}' runs '${template:-nothing}', not '${want}'; the operator has not reconciled the pin."
    return 1
  fi
  if [ -z "$want" ] && { [ -z "$template" ] || [ "$template" = "$avoid" ]; }; then
    print_error "StatefulSet '${sts}' in '${ns}' still runs '${avoid}'; the operator has not reconciled the cleared pin."
    return 1
  fi
  kubectl rollout status "statefulset/${sts}" -n "${ns}" --timeout="${SANDBOX_ROLLOUT_TIMEOUT}" || return 1
  image=$(kubectl get pod "${sts}${SANDBOX_POD_ORDINAL_SUFFIX}" -n "${ns}" \
    -o jsonpath='{.spec.containers[?(@.name=="'"${SANDBOX_CONTAINER_NAME}"'")].image}') || return 1
  if [ "$image" != "$template" ]; then
    print_error "Pod '${sts}${SANDBOX_POD_ORDINAL_SUFFIX}' in '${ns}' runs '${image}', not the StatefulSet's '${template}'."
    return 1
  fi
  SANDBOX_ROLLED_IMAGE="$image"
}

verify_clear_sandbox_pin() {
  return 1
}
execute_clear_sandbox_pin() {
  if ! kubectl get crd "${CR_RESOURCE}" >/dev/null 2>&1; then
    print_warning "No ${CR_KIND} custom resource definition in the cluster; nothing to clear."
    return 0
  fi
  local instances
  instances=$(kubectl get "${CR_RESOURCE}" -A -o jsonpath='{range .items[*]}{.metadata.namespace}:{.metadata.name}:{.spec.harness.experimental.shellSandbox.image}{"\n"}{end}') || return 1
  local inst ns rest name pinned
  SANDBOX_PINS_CLEARED=0
  SANDBOX_PINS_LEFT=0
  for inst in $instances; do
    ns="${inst%%:*}"
    rest="${inst#*:}"
    name="${rest%%:*}"
    pinned="${rest#*:}"
    if [ -z "$pinned" ]; then
      print_info "${CR_KIND} '${name}' in '${ns}' pins no shell sandbox image."
      continue
    fi
    if [[ "$pinned" != */"${SANDBOX_IMAGE_NAME}:${DEV_TAG_PREFIX}"* ]]; then
      print_warning "${CR_KIND} '${name}' in '${ns}' pins '${pinned}', which is not a pin this script writes; left in place."
      SANDBOX_PINS_LEFT=$((SANDBOX_PINS_LEFT + 1))
      continue
    fi
    print_info "Removing the shell sandbox pin '${pinned}' from ${CR_KIND} '${name}' in '${ns}'..."
    kubectl patch "${CR_RESOURCE}" "${name}" -n "${ns}" --type=json \
      -p '[{"op":"remove","path":"'"${SANDBOX_PIN_JSON_PATH}"'"}]' || return 1
    wait_for_sandbox_roll "${ns}" "${name}" "" "${pinned}" || return 1
    print_success "Shell sandbox of '${name}' in '${ns}' runs the operator's image '${SANDBOX_ROLLED_IMAGE}'."
    SANDBOX_PINS_CLEARED=$((SANDBOX_PINS_CLEARED + 1))
  done
}

# ─── Execution Pipeline ───────────────────────────────────────────────────────
if [ "$CLEAR_SANDBOX_PIN" -eq 1 ]; then
  run_step "1. Connect to Host GKE Cluster" verify_kubeconfig execute_kubeconfig 0
  run_step "2. Clear the Shell Sandbox Pin" verify_clear_sandbox_pin execute_clear_sandbox_pin 0
  if [ "${DRY_RUN:-0}" -eq 1 ]; then
    echo -e "\n${C_YELLOW}${C_BOLD}Dry run: the shell sandbox pins were not read or changed.${C_RESET}"
  elif [ "${SANDBOX_PINS_LEFT:-0}" -gt 0 ]; then
    echo -e "\n${C_YELLOW}${C_BOLD}Cleared ${SANDBOX_PINS_CLEARED:-0} shell sandbox pin(s); left ${SANDBOX_PINS_LEFT} that this script did not write (above). Remove those by hand if the install is going back to a release.${C_RESET}"
  else
    echo -e "\n${C_GREEN}${C_BOLD}Cleared ${SANDBOX_PINS_CLEARED:-0} shell sandbox pin(s) for ${SELECTED_AGENT}.${C_RESET}"
  fi
  exit 0
fi

run_step "1. Verify/Create Artifact Registry Repository" verify_registry execute_registry 0
run_step "2. Build & Push Agent Image (${SELECTED_AGENT})" verify_image_build execute_image_build 0
run_step "3. Connect to Host GKE Cluster" verify_kubeconfig execute_kubeconfig 0
run_step "4. Trigger Redeployment in GKE" verify_redeploy execute_redeploy 0

echo -e "\n${C_GREEN}${C_BOLD}🚀 Fast iteration update complete for ${SELECTED_AGENT}!${C_RESET}"
echo -e "  ${C_CYAN}New agent image deployed:${C_RESET} ${IMAGE_URI}"
if [ "$SANDBOX_PINNED" -eq 1 ]; then
  echo -e "  ${C_CYAN}New shell sandbox image pinned:${C_RESET} ${SANDBOX_IMAGE_URI}"
  echo -e "  ${C_CYAN}Before handing the install back to a release:${C_RESET} make dev-rebuild-agent ARGS=\"platform --clear-sandbox-pin\""
else
  echo -e "  ${C_CYAN}New shell sandbox image built (not pinned: no PlatformAgent was patched):${C_RESET} ${SANDBOX_IMAGE_URI}"
fi
echo -e "  ${C_CYAN}New credential proxy image deployed:${C_RESET} ${PROXY_IMAGE_URI}"
echo -e "  ${C_CYAN}New Hermes bridge image built:${C_RESET} ${BRIDGE_IMAGE_URI}"
echo ""
