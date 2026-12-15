#!/usr/bin/env bash
set -euo pipefail

readonly DEFAULT_KIND_CLUSTER_NAME="kube-agents-eval"
readonly NAMESPACE="kubeagents-system"
readonly ROLLOUT_TIMEOUT="30s"

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
CTX="kind-${KIND_CLUSTER_NAME:-${DEFAULT_KIND_CLUSTER_NAME}}"

# Verify the warm kind cluster and core kubeagents-system workloads are healthy.
# Exiting non-zero tells eval-runner to recycle this sandbox rather than reuse it.
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deploy/platform-agent-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NAMESPACE}" rollout status deploy/platform-agent-a2a-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NAMESPACE}" get pods -l app=litellm -o jsonpath='{.items[0].status.containerStatuses[0].ready}' | grep -qx true
