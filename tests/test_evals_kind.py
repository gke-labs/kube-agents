"""Tests for the .evals/ eval-runner discovery manifest and kind scripts."""

from pathlib import Path
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = REPO_ROOT / ".evals"
EVALS_LIST = EVALS_DIR / "list"
SETUP_KIND = EVALS_DIR / "setup-kind.sh"
RESET_KIND = EVALS_DIR / "reset-kind.sh"
RUN_KIND_CASE = EVALS_DIR / "run-kind-case.sh"
GITEA_SEED = EVALS_DIR / "gitea_seed.py"
EXPECTED_SCRIPTS = (
    "list",
    "build-images.sh",
    "gitea_seed.py",
    "setup-kind.sh",
    "run-kind-case.sh",
    "reset-kind.sh",
)
SEEDED_CLUSTER_TASKS = (
    "chat-reply-under-kept-report-after-roll",
    "cluster-agent-kcc-audit-collector",
    "cluster-agent-security-audit-script",
    "cluster-agent-storage-audit-collector",
)


class EvalsKindTest(unittest.TestCase):
    def test_list_emits_valid_kind_manifest(self):
        proc = subprocess.run(
            [sys.executable, str(EVALS_LIST)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = yaml.safe_load(proc.stdout)

        prebuild = manifest["prebuilds"]["kube-agents-images"]
        self.assertIn(".evals/build-images.sh", prebuild["paths"])

        eval_sets = {es["name"]: es for es in manifest["evalSets"]}
        self.assertEqual(
            set(eval_sets),
            {
                "kind-kube-agents",
                "kind-kube-agents-session",
                "kind-kube-agents-cap2",
                "kind-kube-agents-api",
                "kind-kube-agents-gitea",
            },
        )
        self.assertGreater(len(eval_sets["kind-kube-agents"]["evals"]), 0)
        self.assertGreater(len(eval_sets["kind-kube-agents-session"]["evals"]), 0)
        self.assertEqual(
            eval_sets["kind-kube-agents-gitea"]["setupCommand"],
            ["env", "EVAL_FORGE=gitea", "bash", ".evals/setup-kind.sh"],
        )
        self.assertIn(
            "kube-agents/gitops-pdb-pr-gitea",
            {entry["id"] for entry in eval_sets["kind-kube-agents-gitea"]["evals"]},
        )

        seen_ids = set()
        for eval_set in eval_sets.values():
            for entry in eval_set["evals"]:
                eval_id = entry["id"]
                self.assertNotIn(eval_id, seen_ids, f"duplicate eval id {eval_id}")
                seen_ids.add(eval_id)
                spec_path = REPO_ROOT / entry["spec"]
                self.assertTrue(spec_path.is_file(), f"missing spec {entry['spec']}")
                task = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
                self.assertEqual((task.get("infrastructure") or {}).get("deployer"), "noop")
                self.assertFalse(task.get("fixtures"), f"{eval_id} declares fixtures")

        for task_id in SEEDED_CLUSTER_TASKS:
            self.assertNotIn(f"kube-agents/{task_id}", seen_ids)

    def test_scripts_executable_and_plumbing(self):
        for name in EXPECTED_SCRIPTS:
            path = EVALS_DIR / name
            self.assertTrue(path.is_file(), f"missing {path}")
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")

        setup_text = SETUP_KIND.read_text(encoding="utf-8")
        run_text = RUN_KIND_CASE.read_text(encoding="utf-8")
        self.assertIn('CLUSTER="kube-agents-eval"', setup_text)
        self.assertIn('CLUSTER="kube-agents-eval"', run_text)
        self.assertIn('CLUSTER_NAME="${CLUSTER}"', run_text)
        self.assertNotIn('CLUSTER_NAME="kind"', run_text)
        self.assertIn("existing_key()", setup_text)

        sandbox_df = (REPO_ROOT / "deploy/sandbox/Dockerfile").read_text(encoding="utf-8")
        platform_df = (REPO_ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
        for arg in ("KUBECTL_VERSION", "KUBECTL_SHA256_AMD64", "KUBECTL_SHA256_ARM64", "HELM_VERSION"):
            self.assertIn(f"ARG {arg}=", sandbox_df)
        for arg in ("UV_VERSION", "UV_SHA256_AMD64", "UV_SHA256_ARM64"):
            self.assertIn(f"ARG {arg}=", platform_df)

        # Keep Gitea constants and loopback --noproxy probes aligned across scripts.
        reset_text = RESET_KIND.read_text(encoding="utf-8")
        for script_text in (setup_text, reset_text, run_text):
            self.assertIn("curl -fsS --noproxy '*'", script_text)
        self.assertLess(
            run_text.index('export NO_PROXY='),
            run_text.index("curl -fsS --noproxy '*'"),
        )
        for const in (
            'readonly DEMO_PAUSE_IMAGE="registry.k8s.io/pause:3.10"',
            'readonly GITEA_ORG="eval"',
            'readonly GITEA_REPO="fleet-gitops"',
            'readonly DEMO_NS="demo-app"',
            'readonly DEMO_WORKLOAD="checkout-gateway"',
        ):
            self.assertIn(const, setup_text)
            self.assertIn(const, reset_text)

    def test_gitea_seed_check_token_seed_and_reset_against_http_server(self):
        events: list[tuple[str, str]] = []
        state = {"repo_exists": False, "seeded": False, "valid_token": "tok-good"}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code: int, body: dict | None = None):
                self.send_response(code)
                if body is not None:
                    raw = json.dumps(body).encode("utf-8")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.end_headers()

            def _authorized(self) -> bool:
                return self.headers.get("Authorization") == f"token {state['valid_token']}"

            def do_GET(self):
                events.append(("GET", self.path))
                if not self._authorized():
                    self._send(401, {"message": "unauthorized"})
                    return
                if self.path == "/api/v1/user":
                    self._send(200, {"login": "platform-agent"})
                elif "/contents/" in self.path:
                    self._send(200 if state["seeded"] else 404, {})
                else:
                    self._send(404, {})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                events.append(("POST", self.path))
                if not self._authorized():
                    self._send(401, {"message": "unauthorized"})
                    return
                if self.path == "/api/v1/orgs":
                    self._send(201, {})
                elif self.path.endswith("/repos"):
                    code = 409 if state["repo_exists"] else 201
                    state["repo_exists"] = True
                    self._send(code, {})
                elif "/contents/" in self.path:
                    state["seeded"] = True
                    self._send(201, {})
                else:
                    self._send(404, {})

            def do_DELETE(self):
                events.append(("DELETE", self.path))
                if not self._authorized():
                    self._send(401, {"message": "unauthorized"})
                    return
                if self.path == "/api/v1/repos/eval/fleet-gitops":
                    code = 204 if state["repo_exists"] else 404
                    state["repo_exists"] = False
                    state["seeded"] = False
                    self._send(code)
                else:
                    self._send(404, {})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api_url = f"http://127.0.0.1:{port}/api/v1"
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                good_tok = tmp_path / "good_token"
                bad_tok = tmp_path / "bad_token"
                manifest_path = tmp_path / "checkout-gateway.yaml"
                good_tok.write_text("tok-good\n", encoding="utf-8")
                bad_tok.write_text("tok-stale\n", encoding="utf-8")

                # render-manifest
                rendered = subprocess.run(
                    [
                        sys.executable,
                        str(GITEA_SEED),
                        "render-manifest",
                        "--namespace",
                        "demo-app",
                        "--workload",
                        "checkout-gateway",
                        "--pause-image",
                        "registry.k8s.io/pause:3.10",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rendered.returncode, 0, rendered.stderr)
                self.assertIn("image: registry.k8s.io/pause:3.10", rendered.stdout)
                manifest_path.write_text(rendered.stdout, encoding="utf-8")

                # check-token accepts valid token and rejects stale token (401)
                ok = subprocess.run(
                    [sys.executable, str(GITEA_SEED), "check-token", "--api-url", api_url, "--token-file", str(good_tok)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ok.returncode, 0, ok.stderr)
                stale = subprocess.run(
                    [sys.executable, str(GITEA_SEED), "check-token", "--api-url", api_url, "--token-file", str(bad_tok)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(stale.returncode, 0)

                common_args = [
                    "--api-url",
                    api_url,
                    "--token-file",
                    str(good_tok),
                    "--org",
                    "eval",
                    "--repo",
                    "fleet-gitops",
                    "--seed-path",
                    "clusters/kube-agents-eval/demo-app/checkout-gateway.yaml",
                    "--seed-file",
                    str(manifest_path),
                ]
                seed_res = subprocess.run(
                    [sys.executable, str(GITEA_SEED), "seed", *common_args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(seed_res.returncode, 0, seed_res.stderr)
                self.assertTrue(state["seeded"])

                reset_res = subprocess.run(
                    [sys.executable, str(GITEA_SEED), "reset", *common_args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(reset_res.returncode, 0, reset_res.stderr)
                self.assertTrue(state["repo_exists"])
                self.assertTrue(state["seeded"])
                self.assertIn(("DELETE", "/api/v1/repos/eval/fleet-gitops"), events)
        finally:
            server.shutdown()
            server.server_close()

    def test_shell_scripts_do_not_reassign_readonly_vars(self):
        readonly_re = re.compile(r"^\s*readonly\s+([A-Za-z_][A-Za-z0-9_]*)=")
        assign_re = re.compile(r"(?:^|[ \t;|&(])([A-Za-z_][A-Za-z0-9_]*)=")
        for path in sorted(EVALS_DIR.glob("*.sh")):
            syntax = subprocess.run(
                ["bash", "-n", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(syntax.returncode, 0, f"{path.name}: {syntax.stderr}")

            readonly_vars = set()
            heredoc_delim = None
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if heredoc_delim is not None:
                    if line.strip() == heredoc_delim:
                        heredoc_delim = None
                    continue
                if "<<" in line and "<<<" not in line:
                    m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", line)
                    if m_hd:
                        heredoc_delim = m_hd.group(1)
                stripped = line.lstrip()
                if stripped.startswith("#"):
                    continue
                m_ro = readonly_re.match(line)
                if m_ro:
                    readonly_vars.add(m_ro.group(1))
                    continue
                for m_as in assign_re.finditer(line):
                    if m_as.group(1) in readonly_vars:
                        self.fail(
                            f"{path.name}:{lineno} assigns readonly variable {m_as.group(1)} "
                            "(bash aborts even on simple-command env prefixes; use `env \"VAR=...\" cmd`)"
                        )

        # Confirm bash with `set -euo pipefail` accepts passing readonly vars via `env`
        # to python3, matching setup-kind.sh and reset-kind.sh.
        probe = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                "\n".join(
                    [
                        'readonly GITEA_ORG="eval"',
                        'readonly GITEA_REPO="fleet-gitops"',
                        'readonly AGENT_BRANCH_PREFIX="platform-agent/"',
                        'env "GITEA_ORG=${GITEA_ORG}" "GITEA_REPO=${GITEA_REPO}" '
                        '"AGENT_BRANCH_PREFIX=${AGENT_BRANCH_PREFIX}" python3 - <<\'PY\'',
                        "import os",
                        'assert os.environ["GITEA_ORG"] == "eval"',
                        'assert os.environ["GITEA_REPO"] == "fleet-gitops"',
                        'assert os.environ["AGENT_BRANCH_PREFIX"] == "platform-agent/"',
                        "PY",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)


if __name__ == "__main__":
    unittest.main()
