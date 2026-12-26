#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
CTX="kind-kube-agents-eval"

kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/platform-agent-a2a-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n kubeagents-system rollout status deploy/litellm --timeout=30s >/dev/null
