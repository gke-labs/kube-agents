#!/usr/bin/env bash
set -euo pipefail

[ -f /tmp/eval-gcp-env.sh ] || exit 1
# shellcheck source=/dev/null
source /tmp/eval-gcp-env.sh

CTX="${AGENT_CLUSTER_CONTEXT}"
kubectl config use-context "${CTX}" >/dev/null 2>&1 || true

# Verify core platform-agent, A2A, and mock-github workloads on platform-agent-host are healthy (non-watching get avoids watch hangs).
for dep in platform-agent-gateway platform-agent-a2a-gateway litellm mock-github; do
  ready="$(kubectl --request-timeout=15s --context "${CTX}" -n kubeagents-system get deploy "${dep}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
  [ "${ready:-0}" -ge 1 ]
done

# Reset mock-github repository state (issues, PRs, feature branches -> clean seeded main) between tasks.
if [ -n "${MOCK_GITHUB_CA_FILE:-}" ] && [ -s "${MOCK_GITHUB_CA_FILE}" ]; then
  RESET_PORT=28444
  kubectl --context "${CTX}" -n kubeagents-system port-forward svc/github-mock "${RESET_PORT}:443" >/tmp/mock-github-reset-pf.log 2>&1 &
  PF_PID=$!
  trap 'kill "${PF_PID}" 2>/dev/null || true' EXIT
  for _ in $(seq 1 20); do
    if NO_PROXY="127.0.0.1,localhost" no_proxy="127.0.0.1,localhost" \
      curl -fsS --cacert "${MOCK_GITHUB_CA_FILE}" --max-time 5 "https://127.0.0.1:${RESET_PORT}/_mock/healthz" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
  NO_PROXY="127.0.0.1,localhost" no_proxy="127.0.0.1,localhost" \
    curl -fsS --cacert "${MOCK_GITHUB_CA_FILE}" --max-time 30 -X POST "https://127.0.0.1:${RESET_PORT}/_mock/reset" >/dev/null
fi
