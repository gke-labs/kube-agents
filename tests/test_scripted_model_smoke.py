"""Unit tests for the zero-token scripted model server, the install smoke wiring, and the openai_compatible endpoint settings of hack/ci-deploy.sh."""
from __future__ import annotations

import base64, http.server, importlib.util, json, os, pathlib, re, shutil, socket, stat, subprocess, sys, tempfile, threading, unittest, urllib.error, urllib.request
from typing import Any

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CI_DEPLOY, CI_SMOKE = REPO_ROOT / "hack" / "ci-deploy.sh", REPO_ROOT / "hack" / "ci-install-smoke.sh"
CHART_HELPERS = REPO_ROOT / "charts" / "kube-agents" / "templates" / "_helpers.tpl"
_SPEC = importlib.util.spec_from_file_location("scripted_model_server", REPO_ROOT / "hack" / "scripted-model" / "server.py")
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_KANBAN_CREATE = [{"type": "function", "function": {"name": "kanban_create"}}]
_WORKER_TOOLS = [{"type": "function", "function": {"name": n}} for n in ("kanban_show", "kanban_complete")]

def _block(begin: str, end: str) -> str:
    t = CI_DEPLOY.read_text(); return t[t.index(begin) : t.index(end) + len(end)] + "\n"

def _bash(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script], env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True, check=False)

def _deploy_constant(name: str) -> int:
    return int(re.search(r"^readonly " + name + r"=(\d+)$", CI_DEPLOY.read_text(), re.MULTILINE).group(1))

def _chart_bound(define: str, name: str) -> int:
    body = CHART_HELPERS.read_text().split('{{- define "kube-agents.' + define + '" -}}', 1)[1].split("{{- define ", 1)[0]
    return int(re.search(r"\{\{- \$" + name + r" := (\d+) -\}\}", body).group(1))

class ScriptedModelServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _MOD.ScriptedModelServer(("127.0.0.1", 0), model_name="scripted-smoke")
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown(); cls.server.server_close()

    def _get(self, path: str) -> dict[str, Any]:
        with _NO_PROXY.open(self.base + path, timeout=5) as r: self.assertEqual(r.status, 200); return json.loads(r.read())

    def _post(self, payload: dict[str, Any]) -> tuple[str, str]:
        req = urllib.request.Request(self.base + "/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with _NO_PROXY.open(req, timeout=5) as r: self.assertEqual(r.status, 200); return r.headers.get("Content-Type", ""), r.read().decode()

    def test_healthz_models_and_fallback_json_sse(self) -> None:
        self.assertEqual((self._get("/healthz"), self._get("/v1/models")["data"][0]["id"]), ({"status": "ok"}, "scripted-smoke"))
        body = json.loads(self._post({"messages": [{"role": "user", "content": "ping"}], "stream": False})[1])
        self.assertEqual((body["choices"][0]["message"]["content"], body["choices"][0]["finish_reason"], body["usage"]), ("pong (scripted-smoke)", "stop", _MOD.ZERO_USAGE))
        ctype, raw = self._post({"messages": [{"role": "user", "content": "ping"}], "stream": True})
        lines = [ln[6:] for ln in raw.splitlines() if ln.startswith("data: ")]
        chunks = [json.loads(ln) for ln in lines[:-1]]
        self.assertIn("text/event-stream", ctype)
        self.assertEqual((lines[-1], chunks[0]["choices"][0]["delta"]["content"], chunks[-1]["choices"][0]["finish_reason"], chunks[-1]["usage"]), ("[DONE]", "pong (scripted-smoke)", "stop", _MOD.ZERO_USAGE))

    def test_dispatch_card_and_worker_flow(self) -> None:
        choice = json.loads(self._post({"messages": [{"role": "user", "content": "[SMOKE_DISPATCH_CARD]"}], "tools": _KANBAN_CREATE})[1])["choices"][0]
        tc = choice["message"]["tool_calls"][0]["function"]
        self.assertEqual((choice["finish_reason"], tc["name"], json.loads(tc["arguments"])["assignee"]), ("tool_calls", "kanban_create", "platform"))
        self.assertIn("[SMOKE_WORKER_PING]", json.loads(tc["arguments"])["body"])
        _, sse_raw = self._post({"messages": [{"role": "user", "content": "[SMOKE_DISPATCH_CARD]"}], "tools": _KANBAN_CREATE, "stream": True})
        sse_chunks = [json.loads(ln[6:]) for ln in sse_raw.splitlines() if ln.startswith("data: ") and ln != "data: [DONE]"]
        self.assertEqual((sse_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"], sse_chunks[-1]["choices"][0]["finish_reason"]), ("kanban_create", "tool_calls"))
        self.assertEqual(json.loads(self._post({"messages": [{"role": "user", "content": "[SMOKE_DISPATCH_CARD]"}, {"role": "tool", "content": '{"task_id":"t_1"}'}], "tools": _KANBAN_CREATE})[1])["choices"][0]["message"]["content"], "SMOKE_CARD_FILED")
        self.assertEqual(json.loads(self._post({"messages": [{"role": "user", "content": "[SMOKE_WORKER_PING]"}]})[1])["choices"][0]["message"]["content"], "SMOKE_WORKER_OK")
        self.assertEqual(json.loads(self._post({"messages": [{"role": "user", "content": "work kanban task t_42"}], "tools": _WORKER_TOOLS})[1])["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "kanban_show")
        comp = json.loads(self._post({"messages": [{"role": "user", "content": "work kanban task t_42"}, {"role": "tool", "content": '{"body":"[SMOKE_WORKER_PING]"}'}], "tools": _WORKER_TOOLS})[1])["choices"][0]["message"]["tool_calls"][0]["function"]
        self.assertEqual((comp["name"], json.loads(comp["arguments"])["result"]), ("kanban_complete", "SMOKE_WORKER_OK"))

    def test_malformed_requests_and_model_coercion(self) -> None:
        for raw_body in (b"[]", b'"str"', b"123", b"null"):
            req = urllib.request.Request(self.base + "/v1/chat/completions", data=raw_body, headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as ctx: _NO_PROXY.open(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400, raw_body)
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=5) as s:
            s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Length: -1\r\nConnection: close\r\n\r\n")
            self.assertIn(b"400", s.recv(256))
        for bad_model in ("", 123, None, ["x"]):
            self.assertEqual(json.loads(self._post({"model": bad_model, "messages": []})[1])["model"], "scripted-smoke")
        self.assertEqual(json.loads(self._post({"model": "custom-id", "messages": []})[1])["model"], "custom-id")

class CiDeployOpenAICompatibleTest(unittest.TestCase):
    def test_shell_syntax_and_openai_compatible_wiring(self) -> None:
        self.assertEqual(subprocess.run(["bash", "-n", str(CI_SMOKE), str(CI_DEPLOY)], capture_output=True, text=True).returncode, 0)
        deploy = CI_DEPLOY.read_text()
        self.assertIn('--set-string "litellm.openaiCompatible.apiBase=${EVAL_OPENAI_COMPATIBLE_API_BASE}"', deploy)
        self.assertIn('--set "litellm.openaiCompatible.targetPort=${EVAL_OPENAI_COMPATIBLE_TARGET_PORT}"', deploy)
        self.assertIn("readonly MAX_TCP_PORT=65535", deploy)
        prefix = 'readonly MODEL_PROVIDER_OPENAI_COMPATIBLE="openai_compatible"\nreadonly MAX_TCP_PORT=65535\n'
        key_snip = prefix + _block("# --- gemini api key required: begin", "# --- gemini api key required: end")
        self.assertEqual((_bash(key_snip, {"MODEL_PROVIDER": "openai_compatible"}).returncode == 0, _bash(key_snip, {"MODEL_PROVIDER": "vertex_ai"}).returncode != 0), (True, True))
        ep_snip = prefix + _block("# --- openai_compatible endpoint: begin", "# --- openai_compatible endpoint: end") + 'printf "%s\\n" ${OPENAI_COMPATIBLE_HELM_ARGS[@]+"${OPENAI_COMPATIBLE_HELM_ARGS[@]}"}\n'
        base = {"MODEL_PROVIDER": "openai_compatible", "EVAL_OPENAI_COMPATIBLE_API_BASE": "http://scripted-model.kubeagents-system.svc.cluster.local:8080/v1"}
        ok = _bash(ep_snip, {**base, "EVAL_OPENAI_COMPATIBLE_TARGET_PORT": "8080"})
        self.assertEqual((ok.returncode, "litellm.openaiCompatible.targetPort=8080" in ok.stdout), (0, True))
        for empty_env in (base, {**base, "EVAL_OPENAI_COMPATIBLE_TARGET_PORT": ""}):
            ext = _bash(ep_snip, empty_env)
            self.assertEqual((ext.returncode, "litellm.openaiCompatible.apiBase=" in ext.stdout, "targetPort" in ext.stdout), (0, True, False))
        for bad in ("abc", "0", "08080", "65536", "70000", "-1"):
            self.assertNotEqual(_bash(ep_snip, {**base, "EVAL_OPENAI_COMPATIBLE_TARGET_PORT": bad}).returncode, 0, bad)
        self.assertNotEqual(_bash(ep_snip, {"MODEL_PROVIDER": "openai_compatible", "EVAL_OPENAI_COMPATIBLE_TARGET_PORT": "8080"}).returncode, 0)

    def test_openai_compatible_egress_cidrs(self) -> None:
        deploy = CI_DEPLOY.read_text()
        self.assertIn('--set "litellm.openaiCompatible.egressCIDRs={${EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS}}"', deploy)
        helm_call = re.search(r"^ *helm upgrade --install .*?[^\\]\n", deploy, re.MULTILINE | re.DOTALL)
        self.assertIn('${OPENAI_COMPATIBLE_HELM_ARGS[@]+"${OPENAI_COMPATIBLE_HELM_ARGS[@]}"} \\\n', helm_call.group(0) if helm_call else "")
        max_cidrs, min_prefix = _deploy_constant("OPENAI_COMPATIBLE_EGRESS_MAX_CIDRS"), _deploy_constant("OPENAI_COMPATIBLE_EGRESS_MIN_PREFIX")
        self.assertEqual((max_cidrs, min_prefix), (_chart_bound("openaiCompatibleEgress", "maxCIDRs"), _chart_bound("openaiCompatibleCIDRRefusal", "minIPv4Prefix")))
        names = ("readonly MODEL_PROVIDER_OPENAI_COMPATIBLE=", "readonly MAX_TCP_PORT=", "readonly OPENAI_COMPATIBLE_EGRESS_")
        prefix = "".join(line + "\n" for line in deploy.splitlines() if line.startswith(names))
        snip = prefix + _block("# --- openai_compatible endpoint: begin", "# --- openai_compatible endpoint: end") + 'printf "%s\\n" ${OPENAI_COMPATIBLE_HELM_ARGS[@]+"${OPENAI_COMPATIBLE_HELM_ARGS[@]}"}\n'
        base = {"MODEL_PROVIDER": "openai_compatible", "EVAL_OPENAI_COMPATIBLE_API_BASE": "http://10.20.30.40/model/v1"}
        for good in ("10.20.30.40/32", f"10.20.30.40/32,10.0.0.0/{min_prefix}", f"0.0.0.0/{min_prefix}", "255.255.255.255/32"):
            ok = _bash(snip, {**base, "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": good})
            self.assertEqual((ok.returncode, "litellm.openaiCompatible.egressCIDRs={" + good + "}" in ok.stdout), (0, True), ok.stderr)
        for unset in (base, {**base, "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": ""}):
            none = _bash(snip, unset)
            self.assertEqual((none.returncode, "egressCIDRs" in none.stdout), (0, False), none.stderr)
        too_many = ",".join(f"10.0.{n}.1/32" for n in range(max_cidrs + 1))
        for bad in ("10.20.30.40", "10.20.30.40/32 ", " 10.20.30.40/32", "10.20.30.40/32,", ",10.20.30.40/32", "10.20.30.40/32, 10.0.0.1/32",
                    "010.1.1.1/32", "10.1.1.1/032", "256.1.1.1/32", "10.0.0.999/32", f"10.0.0.0/{min_prefix - 1}", "10.0.0.0/8", "10.0.0.0/33", "10.0.0.0/0", "fd00::/48",
                    f"10.20.30.40/32,10.0.0.0/{min_prefix - 1}", "10.20.30.40/32,300.1.1.1/32", "10.20.30.40/32,10.0.0.1/33", "10.20.30.40/32;id", too_many):
            refused = _bash(snip, {**base, "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": bad})
            self.assertEqual((refused.returncode != 0, "FATAL: EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS" in refused.stderr, "egressCIDRs" in refused.stdout), (True, True, False), bad)
            self.assertNotIn(bad, refused.stderr)
        self.assertEqual(_bash(snip, {**base, "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": ",".join(f"10.0.{n}.1/32" for n in range(max_cidrs))}).returncode, 0)
        self.assertNotEqual(_bash(snip, {"MODEL_PROVIDER": "openai_compatible", "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": "10.20.30.40/32"}).returncode, 0)
        other = _bash(snip, {"MODEL_PROVIDER": "vertex_ai", "EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS": "10.20.30.40/32"})
        self.assertEqual((other.returncode, other.stdout.strip()), (0, ""))

    def test_verify_timeout_prints_last_poll_stderr(self) -> None:
        class _InjectHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None: return
            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 0: self.rfile.read(n)
                raw = b'{"taskId":"t_smoke"}'
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _InjectHandler)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pf_targets = pathlib.Path(tmp) / "pf_targets.log"
                fake_kubectl = pathlib.Path(tmp) / "kubectl"
                fake_kubectl.write_text(
                    "#!/usr/bin/env bash\n"
                    'case "$*" in\n'
                    '  *"get secret"*) printf "dG9r" ;;\n'
                    '  *"get lease"*) printf "rogue-pod" ;;\n'
                    '  *"get svc"*) printf "app=platform-agent," ;;\n'
                    '  *"get pods"*) printf "pod/platform-agent-gateway-0\\n" ;;\n'
                    '  *"get statefulset"*) exit 1 ;;\n'
                    f'  *"port-forward"*) printf "%s\\n" "$*" >> "{pf_targets}"; sleep 2 ;;\n'
                    '  *"-- date +%s"*) date +%s ;;\n'
                    '  *"kanban.db"*) echo "sqlite3.OperationalError: unable to open database file" >&2; exit 1 ;;\n'
                    '  *) exit 0 ;;\n'
                    "esac\n"
                )
                fake_kubectl.chmod(fake_kubectl.stat().st_mode | stat.S_IXUSR)
                env = {
                    "PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "SMOKE_INJECT_LOCAL_PORT": str(srv.server_address[1]),
                    "SMOKE_TIMEOUT_SECONDS": "1",
                }
                res = subprocess.run(["bash", str(CI_SMOKE), "verify"], env=env, capture_output=True, text=True, check=False)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Last poll stderr:", res.stderr)
                self.assertIn("sqlite3.OperationalError: unable to open database file", res.stderr)
                targets = pf_targets.read_text()
                self.assertIn("svc/platform-agent-a2a-inject", targets)
                self.assertNotIn("pod/rogue-pod", targets)
        finally:
            srv.shutdown(); srv.server_close()

    def test_verify_does_not_pass_inject_token_on_python_argv(self) -> None:
        bearer_value = "smoke-bearer-value-9f3a"
        for raw_bearer in (bearer_value, bearer_value + "\r\n"):
            with self.subTest(raw_bearer=raw_bearer):
                bearer_b64 = base64.b64encode(raw_bearer.encode()).decode()
                received_auth: list[str] = []

                class _InjectHandler(http.server.BaseHTTPRequestHandler):
                    def log_message(self, fmt: str, *args: Any) -> None: return
                    def do_POST(self) -> None:
                        received_auth.append(self.headers.get("Authorization", ""))
                        n = int(self.headers.get("Content-Length", "0"))
                        if n > 0: self.rfile.read(n)
                        raw = b'{"taskId":"t_smoke"}'
                        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

                srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _InjectHandler)
                threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_path = pathlib.Path(tmp)
                        argv_log = tmp_path / "python_argv.jsonl"
                        real_python = shutil.which("python3") or sys.executable
                        fake_python = tmp_path / "python3"
                        fake_python.write_text(
                            f"#!{real_python}\n"
                            "import json, os, sys\n"
                            f"with open({str(argv_log)!r}, 'a', encoding='utf-8') as fh:\n"
                            "    fh.write(json.dumps(sys.argv) + '\\n')\n"
                            f"os.execv({real_python!r}, [{real_python!r}, *sys.argv[1:]])\n"
                        )
                        fake_python.chmod(fake_python.stat().st_mode | stat.S_IXUSR)

                        fake_kubectl = tmp_path / "kubectl"
                        fake_kubectl.write_text(
                            "#!/usr/bin/env bash\n"
                            'case "$*" in\n'
                            f'  *"get secret"*) printf "{bearer_b64}" ;;\n'
                            '  *"get svc"*) printf "app=platform-agent," ;;\n'
                            '  *"get pods"*) printf "pod/platform-agent-gateway-0\\n" ;;\n'
                            '  *"get statefulset"*) exit 1 ;;\n'
                            '  *"port-forward"*) exec sleep 30 ;;\n'
                            '  *"-- date +%s"*) date +%s ;;\n'
                            '  *"kanban.db"*) printf \'{"id":"c_1","status":"done","block_kind":null,"result":"SMOKE_WORKER_OK","summary":""}\' ;;\n'
                            '  *) exit 0 ;;\n'
                            "esac\n"
                        )
                        fake_kubectl.chmod(fake_kubectl.stat().st_mode | stat.S_IXUSR)
                        env = {
                            "PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                            "SMOKE_INJECT_LOCAL_PORT": str(srv.server_address[1]),
                            "SMOKE_TIMEOUT_SECONDS": "15",
                        }
                        res = subprocess.run(["bash", str(CI_SMOKE), "verify"], env=env, capture_output=True, text=True, check=False)
                        self.assertEqual(res.returncode, 0, msg=f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
                        self.assertEqual(received_auth, [f"Bearer {bearer_value}"])
                        logged_invocations = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                        self.assertGreater(len(logged_invocations), 0)
                        for argv in logged_invocations:
                            for arg in argv:
                                self.assertNotIn(bearer_value, arg, msg=f"inject bearer token leaked in python3 argv: {argv}")
                finally:
                    srv.shutdown(); srv.server_close()

    def test_verify_fails_fast_when_inject_token_is_empty(self) -> None:
        for raw_value in ("", "\r", "\r\n", "\r\n\r\n"):
            with self.subTest(raw_value=raw_value), tempfile.TemporaryDirectory() as tmp:
                tmp_path = pathlib.Path(tmp)
                pf_log = tmp_path / "pf.log"
                payload_b64 = base64.b64encode(raw_value.encode()).decode()
                fake_kubectl = tmp_path / "kubectl"
                fake_kubectl.write_text(
                    "#!/usr/bin/env bash\n"
                    'case "$*" in\n'
                    f'  *"get secret"*) printf "{payload_b64}" ;;\n'
                    '  *"get svc"*) printf "app=platform-agent," ;;\n'
                    '  *"get pods"*) printf "pod/platform-agent-gateway-0\\n" ;;\n'
                    '  *"get statefulset"*) exit 1 ;;\n'
                    f'  *"port-forward"*) printf "started\\n" >> "{pf_log}"; exit 0 ;;\n'
                    '  *) exit 0 ;;\n'
                    "esac\n"
                )
                fake_kubectl.chmod(fake_kubectl.stat().st_mode | stat.S_IXUSR)
                env = {"PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
                res = subprocess.run(["bash", str(CI_SMOKE), "verify"], env=env, capture_output=True, text=True, check=False)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("token is empty", res.stderr)
                self.assertFalse(pf_log.exists(), "port-forward should not start when inject token is empty")

if __name__ == "__main__":
    unittest.main()
