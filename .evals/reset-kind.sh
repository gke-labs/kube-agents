#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
CTX="kind-${KIND_CLUSTER_NAME:-kube-agents-eval}"

kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-a2a-gateway --timeout=30s >/dev/null
[ "$(kubectl --context "${CTX}" -n kubeagents-system get pods -l app=litellm -o jsonpath='{.items[0].status.containerStatuses[0].ready}')" = "true" ]
