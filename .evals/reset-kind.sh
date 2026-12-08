#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
CTX="kind-${KIND_CLUSTER_NAME:-kube-agents-eval}"

# Verify the warm kind cluster and core kubeagents-system workloads (including A2A) are still healthy.
# Exiting non-zero tells eval-runner to recycle this sandbox rather than reuse it.
kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-a2a-gateway --timeout=30s >/dev/null
litellm_ready="$(kubectl --context "${CTX}" -n kubeagents-system get pods -l app=litellm -o jsonpath='{.items[0].status.containerStatuses[0].ready}')"
grep -qx true <<<"${litellm_ready}"
