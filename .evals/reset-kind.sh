#!/usr/bin/env bash
set -euo pipefail

readonly CTX="kind-kube-agents-eval"
readonly NS="kubeagents-system"
readonly ROLLOUT_TIMEOUT="30s"
readonly SHELL_SCRATCH_VCS_DIR="/opt/data/scratch/vcs"

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"

kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-a2a-gateway --timeout="${ROLLOUT_TIMEOUT}" >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/litellm --timeout="${ROLLOUT_TIMEOUT}" >/dev/null

if [ "${EVAL_MOCK_GITHUB:-0}" = "1" ]; then
  # eval-runner invokes POST /_admin/reset on the mock-github companion service
  # before running resetCommand; clear cached VCS working copies in the shell
  # sandbox so the next case does not collide with pre-reset repository history.
  kubectl --context "${CTX}" -n "${NS}" exec statefulset/platform-agent-shell -c shell -- rm -rf "${SHELL_SCRATCH_VCS_DIR}" >/dev/null
fi
