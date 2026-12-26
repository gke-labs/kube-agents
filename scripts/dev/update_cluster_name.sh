#!/usr/bin/env bash
# ==============================================================================
# 🔄 Utility: Update GKE Cluster Name in PlatformAgent CRD
# ==============================================================================
# Renders and patches the PlatformAgent resource with a new target GKE cluster name.
# ==============================================================================

set -euo pipefail

readonly DEFAULT_NAMESPACE="kubeagents-system"
readonly DEFAULT_AGENT_NAME="platform-agent"
readonly NAMESPACE="${NAMESPACE:-${DEFAULT_NAMESPACE}}"
readonly AGENT_NAME="${AGENT_NAME:-${DEFAULT_AGENT_NAME}}"
readonly PATCH_TYPE="merge"

# Colors for output
readonly C_GREEN="\033[0;32m"
readonly C_RED="\033[0;31m"
readonly C_YELLOW="\033[0;33m"
readonly C_RESET="\033[0m"

print_info() {
  printf '%b[INFO]%b %s\n' "${C_YELLOW}" "${C_RESET}" "$1"
}

print_success() {
  printf '%b[SUCCESS]%b %s\n' "${C_GREEN}" "${C_RESET}" "$1"
}

print_error() {
  printf '%b[ERROR]%b %s\n' "${C_RED}" "${C_RESET}" "$1" >&2
}

# 1. Parse arguments or prompt user
CLUSTER_NAME="${1:-}"
if [ -z "${CLUSTER_NAME}" ]; then
  read -r -p "Enter new GKE Cluster Name to watch: " CLUSTER_NAME || true
fi

if [ -z "${CLUSTER_NAME}" ]; then
  print_error "Cluster name cannot be empty."
  exit 1
fi

# 2. Check if platform-agent resource exists in the cluster
print_info "Verifying PlatformAgent resource '${AGENT_NAME}' in namespace '${NAMESPACE}'..."
if ! get_err="$(kubectl get platformagent "${AGENT_NAME}" -n "${NAMESPACE}" 2>&1 >/dev/null)"; then
  print_error "PlatformAgent resource '${AGENT_NAME}' not found in namespace '${NAMESPACE}'."
  if [ -n "${get_err}" ]; then
    printf '%s\n' "${get_err}" >&2
  fi
  print_info "Make sure you are connected to the correct GKE cluster context."
  exit 1
fi

# 3. Patch the resource
print_info "Updating cluster name to '${CLUSTER_NAME}'..."
patch_payload="$(python3 -c 'import json, sys; print(json.dumps({"spec": {"harness": {"clusterName": sys.argv[1]}}}))' "${CLUSTER_NAME}")"
if ! patch_err="$(kubectl patch platformagent "${AGENT_NAME}" -n "${NAMESPACE}" --type="${PATCH_TYPE}" -p "${patch_payload}" 2>&1 >/dev/null)"; then
  print_error "Failed to patch PlatformAgent resource."
  if [ -n "${patch_err}" ]; then
    printf '%s\n' "${patch_err}" >&2
  fi
  exit 1
fi
print_success "Successfully updated GKE cluster name to '${CLUSTER_NAME}' in PlatformAgent spec!"
print_info "The operator will automatically reconcile the deployment and restart the sidecar container shortly."
