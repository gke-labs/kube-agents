#!/usr/bin/env bash
# Zero-token install smoke check: deploy scripted model and verify pod DNS/egress + card dispatch.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; readonly SCRIPT_DIR
readonly NAMESPACE="${NAMESPACE:-kubeagents-system}" SCRIPTED_MODEL_NAME="${SCRIPTED_MODEL_NAME:-scripted-smoke}" SCRIPTED_MODEL_IMAGE="${SCRIPTED_MODEL_IMAGE:-mirror.gcr.io/library/python:3.14-slim}"
readonly INJECT_LOCAL_PORT="${SMOKE_INJECT_LOCAL_PORT:-28099}" SMOKE_TIMEOUT_SECONDS="${SMOKE_TIMEOUT_SECONDS:-180}"
readonly MODEL_APP="scripted-model" MODEL_CONFIGMAP="scripted-model-code" MODEL_PORT=8080 MODEL_UID=65534 MODEL_HEALTHZ="/healthz" MODEL_PROBE_PERIOD=3 ROLLOUT_TIMEOUT="180s"
readonly MODEL_CPU_REQ="100m" MODEL_CPU_LIM="500m" MODEL_MEM_REQ="128Mi" MODEL_MEM_LIM="256Mi" MODEL_EPHEM="64Mi"
readonly GATEWAY_WORKLOAD="deployment/platform-agent-gateway" GATEWAY_CONTAINER="platform-agent" SHELL_WORKLOAD="statefulset/platform-agent-shell" SHELL_CONTAINER="shell"
readonly INJECT_SECRET="platform-agent-a2a-inject" INJECT_SERVICE="svc/platform-agent-a2a-inject" GATEWAY_LEASE="platform-agent-a2a-gateway" INJECT_HOST="127.0.0.1" INJECT_REMOTE_PORT=8099 INJECT_PATH="/inject"
readonly KANBAN_DB_PATH="/opt/data/kanban.db" CONTAINER_PYTHON_VENV="/opt/hermes/.venv/bin/python3" DISPATCH_MARKER="[SMOKE_DISPATCH_CARD]" WORKER_PING_MARKER="[SMOKE_WORKER_PING]" WORKER_OK_MARKER="SMOKE_WORKER_OK" SMOKE_AUTHOR="devops-bench"
readonly PROBE_TIMEOUT_SECONDS=10 PF_READY_ATTEMPTS=30 INJECT_TIMEOUT_SECONDS=60 CLOCK_SKEW_SECONDS=5 SQLITE_TIMEOUT_SECONDS=10 POLL_INTERVAL_SECONDS=3 RETRY_EXIT_CODE=2
readonly ENDPOINT_INFERENCE="inference-gateway.${NAMESPACE}.svc.cluster.local:80" ENDPOINT_K8S_API="kubernetes.default.svc.cluster.local:443" ENDPOINT_GITHUB="api.github.com:443"
readonly ENDPOINT_CRED_PROXY="platform-agent-credential-proxy.${NAMESPACE}.svc.cluster.local:8765" ENDPOINT_KUBE_PROXY="platform-agent-kube-proxy.${NAMESPACE}.svc.cluster.local:8443"
PF_PID=""; pf_log=""; poll_err=""

deploy_model() {
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -
  kubectl create configmap "${MODEL_CONFIGMAP}" -n "${NAMESPACE}" --from-file=server.py="${SCRIPT_DIR}/scripted-model/server.py" --dry-run=client -o yaml \
    | kubectl label --local -f - app.kubernetes.io/part-of=kube-agents -o yaml | kubectl apply -f -
  kubectl apply -n "${NAMESPACE}" -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: ${MODEL_APP}, labels: {app: ${MODEL_APP}, app.kubernetes.io/part-of: kube-agents}}
spec:
  replicas: 1
  selector: {matchLabels: {app: ${MODEL_APP}}}
  template:
    metadata: {labels: {app: ${MODEL_APP}, app.kubernetes.io/part-of: kube-agents}}
    spec:
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: ${MODEL_UID}, runAsGroup: ${MODEL_UID}, seccompProfile: {type: RuntimeDefault}}
      volumes: [{name: code, configMap: {name: ${MODEL_CONFIGMAP}}}]
      containers:
        - name: ${MODEL_APP}
          image: "${SCRIPTED_MODEL_IMAGE}"
          command: ["python3", "/app/server.py"]
          env: [{name: SCRIPTED_MODEL_NAME, value: "${SCRIPTED_MODEL_NAME}"}, {name: SCRIPTED_MODEL_PORT, value: "${MODEL_PORT}"}, {name: PYTHONDONTWRITEBYTECODE, value: "1"}]
          ports: [{containerPort: ${MODEL_PORT}}]
          readinessProbe: {httpGet: {path: ${MODEL_HEALTHZ}, port: ${MODEL_PORT}}, periodSeconds: ${MODEL_PROBE_PERIOD}}
          resources: {requests: {cpu: ${MODEL_CPU_REQ}, memory: ${MODEL_MEM_REQ}, ephemeral-storage: ${MODEL_EPHEM}}, limits: {cpu: ${MODEL_CPU_LIM}, memory: ${MODEL_MEM_LIM}, ephemeral-storage: ${MODEL_EPHEM}}}
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
          volumeMounts: [{name: code, mountPath: /app, readOnly: true}]
---
apiVersion: v1
kind: Service
metadata: {name: ${MODEL_APP}, labels: {app: ${MODEL_APP}, app.kubernetes.io/part-of: kube-agents}}
spec: {selector: {app: ${MODEL_APP}}, ports: [{port: ${MODEL_PORT}, targetPort: ${MODEL_PORT}}]}
EOF
  kubectl rollout status "deployment/${MODEL_APP}" -n "${NAMESPACE}" --timeout="${ROLLOUT_TIMEOUT}"
}

probe_endpoints() {
  local workload="$1" container="$2"; shift 2
  # shellcheck disable=SC2016 # expanded inside container sh -c
  kubectl exec -n "${NAMESPACE}" "${workload}" -c "${container}" -- sh -c 'PY="$1"; shift; [ -x "$PY" ] || PY=python3; "$PY" -c "import socket,sys
t=int(sys.argv[1])
for a in sys.argv[2:]: h,p=a.rsplit(\":\",1); socket.create_connection((h,int(p)),timeout=t).close()
print(\"OK:\",\", \".join(sys.argv[2:]))" "$@"' sh "${CONTAINER_PYTHON_VENV}" "${PROBE_TIMEOUT_SECONDS}" "$@"
}

verify_install() {
  probe_endpoints "${GATEWAY_WORKLOAD}" "${GATEWAY_CONTAINER}" "${ENDPOINT_INFERENCE}" "${ENDPOINT_K8S_API}" "${ENDPOINT_GITHUB}"
  if kubectl get "${SHELL_WORKLOAD}" -n "${NAMESPACE}" >/dev/null 2>&1; then probe_endpoints "${SHELL_WORKLOAD}" "${SHELL_CONTAINER}" "${ENDPOINT_CRED_PROXY}" "${ENDPOINT_KUBE_PROXY}"; fi
  local token holder target="${INJECT_SERVICE}" since deadline card="" rc=0 i ready=0
  token="$(kubectl get secret "${INJECT_SECRET}" -n "${NAMESPACE}" -o jsonpath='{.data.token}' | base64 --decode)"
  holder="$(kubectl get lease "${GATEWAY_LEASE}" -n "${NAMESPACE}" -o jsonpath='{.spec.holderIdentity}' 2>/dev/null || true)"
  if [[ -n "${holder}" && "${holder}" =~ ^[a-z0-9.-]+$ ]] && kubectl get "pod/${holder}" -n "${NAMESPACE}" >/dev/null 2>&1; then target="pod/${holder}"; fi
  pf_log="$(mktemp)"; poll_err="$(mktemp)"
  trap 'kill "${PF_PID:-}" 2>/dev/null || true; rm -f "${pf_log:-}" "${poll_err:-}"' EXIT
  kubectl port-forward -n "${NAMESPACE}" "${target}" "${INJECT_LOCAL_PORT}:${INJECT_REMOTE_PORT}" >"${pf_log}" 2>&1 &
  PF_PID=$!
  for ((i = 0; i < PF_READY_ATTEMPTS; i++)); do
    if python3 -c 'import socket,sys; socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=1).close()' "${INJECT_HOST}" "${INJECT_LOCAL_PORT}" 2>/dev/null; then ready=1; break; fi
    if ! kill -0 "${PF_PID}" 2>/dev/null; then echo "ERROR: kubectl port-forward exited early:" >&2; cat "${pf_log}" >&2; return 1; fi
    sleep 1
  done
  if [ "${ready}" -ne 1 ]; then echo "ERROR: inject port-forward not ready:" >&2; cat "${pf_log}" >&2; return 1; fi
  since="$(( $(kubectl exec -n "${NAMESPACE}" "${GATEWAY_WORKLOAD}" -c "${GATEWAY_CONTAINER}" -- date +%s 2>/dev/null || date +%s) - CLOCK_SKEW_SECONDS ))"
  python3 -c 'import json,sys,time,urllib.error,urllib.request
url,tok,author,marker,timeout=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4],int(sys.argv[5]); run=f"install-smoke-{int(time.time())}"
req=urllib.request.Request(url,data=json.dumps({"conversation":run,"author":author,"text":f"{marker} Verify dispatch.","messageId":run}).encode(),headers={"Authorization":f"Bearer {tok}","Content-Type":"application/json"})
try: raw=urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=timeout).read()
except urllib.error.HTTPError as exc: err=exc.read().decode("utf-8",errors="replace"); sys.exit(f"inject HTTP {exc.code}: {err}")
res=json.loads(raw); tid=res.get("taskId"); assert tid, f"inject refused: {res}"; print("dispatched task", tid)' "http://${INJECT_HOST}:${INJECT_LOCAL_PORT}${INJECT_PATH}" "${token}" "${SMOKE_AUTHOR}" "${DISPATCH_MARKER}" "${INJECT_TIMEOUT_SECONDS}"
  deadline=$((SECONDS + SMOKE_TIMEOUT_SECONDS))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    # shellcheck disable=SC2016 # expanded inside container sh -c
    card="$(kubectl exec -n "${NAMESPACE}" "${GATEWAY_WORKLOAD}" -c "${GATEWAY_CONTAINER}" -- sh -c 'PY="$1"; shift; [ -x "$PY" ] || PY=python3; "$PY" -c "import json,sqlite3,sys
since,db,tout,pat=float(sys.argv[1]),sys.argv[2],int(sys.argv[3]),sys.argv[4]
c=sqlite3.connect(f\"file:{db}?mode=ro\",uri=True,timeout=tout); cols={r[1] for r in c.execute(\"PRAGMA table_info(tasks)\")}
bk,res=(\"block_kind\" if \"block_kind\" in cols else \"NULL\"),(\"result\" if \"result\" in cols else \"NULL\")
row=c.execute(f\"SELECT id,status,{bk},{res} FROM tasks WHERE body LIKE ? AND created_at>=? ORDER BY created_at DESC LIMIT 1\",(pat,since)).fetchone(); s=\"\"
if row and c.execute(\"SELECT 1 FROM sqlite_master WHERE type=? AND name=?\",(\"table\",\"task_runs\")).fetchone():
  r=c.execute(\"SELECT summary FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1\",(row[0],)).fetchone(); s=(r[0] or \"\") if r else \"\"
print(json.dumps({\"id\":row[0],\"status\":row[1],\"block_kind\":row[2],\"result\":row[3] or \"\",\"summary\":s}) if row else \"{}\")" "$@"' sh "${CONTAINER_PYTHON_VENV}" "${since}" "${KANBAN_DB_PATH}" "${SQLITE_TIMEOUT_SECONDS}" "%${WORKER_PING_MARKER}%" 2>"${poll_err}" || echo "{}")"
    rc=0
    python3 -c 'import json,sys
ok,retry=sys.argv[2],int(sys.argv[3])
try: d=json.loads(sys.argv[1])
except json.JSONDecodeError: sys.exit(retry)
if not isinstance(d,dict) or d.get("status","") not in ("done","review","blocked","failed","cancelled","archived"): sys.exit(retry)
st=d["status"]
if d.get("block_kind")=="capacity" or st not in ("done","review") or ok not in (str(d.get("result") or "")+"\n"+str(d.get("summary") or "")): sys.exit(f"card failed: {d}")
print("OK: card", d.get("id",""), "status=" + st)' "${card}" "${WORKER_OK_MARKER}" "${RETRY_EXIT_CODE}" || rc=$?
    [ "${rc}" -eq 0 ] && return 0; [ "${rc}" -ne "${RETRY_EXIT_CODE}" ] && return 1; sleep "${POLL_INTERVAL_SECONDS}"
  done
  echo "ERROR: smoke card did not settle within ${SMOKE_TIMEOUT_SECONDS}s (last=${card})" >&2
  if [ -s "${poll_err}" ]; then echo "Last poll stderr:" >&2; cat "${poll_err}" >&2; fi
  return 1
}

case "${1:-}" in deploy-model) deploy_model ;; verify) verify_install ;; *) echo "Usage: $0 {deploy-model|verify}" >&2; exit 2 ;; esac
