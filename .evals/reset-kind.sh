#!/usr/bin/env bash
set -euo pipefail

readonly CTX="kind-kube-agents-eval"
readonly NS="kubeagents-system"
readonly GITEA_SERVICE="gitea"
readonly GITEA_PORT="3000"
readonly GITEA_LOCAL_PORT="13000"
readonly GITEA_ORG="eval"
readonly GITEA_REPO="fleet-gitops"
readonly GITEA_TOKEN_SECRET="gitea-forge-token"
readonly GITEA_READY_ATTEMPTS=20
readonly DEMO_NS="demo-app"
readonly AGENT_BRANCH_PREFIX="platform-agent/"

export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"

GITEA_PF_PID=""
TOKEN_DIR=""
cleanup() {
  if [ -n "${GITEA_PF_PID}" ]; then
    kill "${GITEA_PF_PID}" 2>/dev/null || true
    wait "${GITEA_PF_PID}" 2>/dev/null || true
  fi
  if [ -n "${TOKEN_DIR}" ]; then
    rm -rf "${TOKEN_DIR}" || true
  fi
}
trap cleanup EXIT

kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/platform-agent-a2a-gateway --timeout=30s >/dev/null
kubectl --context "${CTX}" -n "${NS}" rollout status deploy/litellm --timeout=30s >/dev/null

if kubectl --context "${CTX}" -n "${NS}" get "deploy/${GITEA_SERVICE}" >/dev/null 2>&1; then
  kubectl --context "${CTX}" -n "${NS}" rollout status "deploy/${GITEA_SERVICE}" --timeout=30s >/dev/null
  kubectl --context "${CTX}" -n "${DEMO_NS}" delete poddisruptionbudget --all --ignore-not-found >/dev/null 2>&1 || true

  TOKEN_DIR="$(umask 077 && mktemp -d)"
  kubectl --context "${CTX}" -n "${NS}" get secret "${GITEA_TOKEN_SECRET}" \
    -o 'go-template={{index .data "token" | base64decode}}' >"${TOKEN_DIR}/token"

  kubectl --context "${CTX}" -n "${NS}" port-forward "svc/${GITEA_SERVICE}" "${GITEA_LOCAL_PORT}:${GITEA_PORT}" >/dev/null 2>&1 &
  GITEA_PF_PID=$!
  gitea_ready=0
  for _ in $(seq 1 "${GITEA_READY_ATTEMPTS}"); do
    if curl -fsS "http://127.0.0.1:${GITEA_LOCAL_PORT}/api/v1/version" >/dev/null 2>&1; then
      gitea_ready=1; break
    fi
    sleep 1
  done
  [ "${gitea_ready}" = "1" ] || { echo "ERROR: Gitea port-forward did not become ready during reset" >&2; exit 1; }

  env \
    "GITEA_API_URL=http://127.0.0.1:${GITEA_LOCAL_PORT}/api/v1" \
    "GITEA_TOKEN_FILE=${TOKEN_DIR}/token" \
    "GITEA_REPO_PATH=${GITEA_ORG}/${GITEA_REPO}" \
    "AGENT_BRANCH_PREFIX=${AGENT_BRANCH_PREFIX}" \
    python3 - <<'PY'
import json
import os
import pathlib
import urllib.error
import urllib.parse
import urllib.request

api = os.environ["GITEA_API_URL"]
token = pathlib.Path(os.environ["GITEA_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
repo = os.environ["GITEA_REPO_PATH"]
prefix = os.environ["AGENT_BRANCH_PREFIX"]

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def req(method, path, body=None, allow=(200, 201, 204)):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(api + path, data=data, headers=headers, method=method)
    try:
        with opener.open(request, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as exc:
        if exc.code in allow:
            return exc.code, None
        raise RuntimeError(f"{method} {path} returned {exc.code}: {exc.read().decode('utf-8', 'replace')}") from exc

_, pulls = req("GET", f"/repos/{repo}/pulls?state=open&limit=50")
for pr in pulls or []:
    number = pr.get("number")
    if isinstance(number, int):
        req("PATCH", f"/repos/{repo}/pulls/{number}", {"state": "closed"}, allow=(200, 201))

_, branches = req("GET", f"/repos/{repo}/branches?limit=50")
for branch in branches or []:
    name = str(branch.get("name") or "")
    if name.startswith(prefix):
        encoded = urllib.parse.quote(name, safe="/")
        req("DELETE", f"/repos/{repo}/branches/{encoded}", allow=(204, 404))
PY
fi
