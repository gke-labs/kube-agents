"""The helpers profile's scripts in the worker image (#5622).

a2a/Dockerfile.worker copies each helper script, executable, and the modules it
imports, flat, into /opt/kube-agents/scripts/helpers. This holds the COPY to
exactly that set of sources and to the path the chart's helpers profile and its
admission policy name, and runs the script from that layout the way the worker
runs it: by its path, with no arguments and a cleared environment, against a
stand-in broker that answers its three reads and the audit-report store. The
weekday recap (eod_report_generator.py) is held the same way, against a
stand-in broker that answers its one events read and takes its ring entry
and `latest` on its own stream.
"""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DOCKERFILE = REPO_ROOT / "a2a" / "Dockerfile.worker"
DEST = "/opt/kube-agents/scripts/helpers/"
SCRIPT = "agents/platform/scripts/sa_role_watch.py"
SCRIPT_DEST = DEST + "sa_role_watch.py"
MODULES = (
    "agents/platform/skills/fleet-audit/scripts/report_status.py",
    "agents/platform/scripts/credential_proxy_client.py",
    "agents/platform/scripts/gitops_workspace.py",
    "agents/platform/scripts/repo_ref.py",
)
POLICY = REPO_ROOT / "charts" / "kube-agents" / "templates" / "helpers-script-paths-admission-policy.yaml"
PROFILES = REPO_ROOT / "charts" / "kube-agents" / "templates" / "profiles.yaml"
HELPERS_TPL = REPO_ROOT / "charts" / "kube-agents" / "templates" / "_helpers.tpl"
DISPATCH_GO = REPO_ROOT / "a2a" / "lib" / "dispatch.go"
MANAGEMENT = "mgmt-proj"
NAMESPACE = "kubeagents-system"
AGENT_GSA = "kubeagents-platform-gsa@mgmt-proj.iam.gserviceaccount.com"


def copies(dockerfile: str) -> list[list[str]]:
    joined = re.sub(r"\\\n\s*", " ", dockerfile)
    return [line.split() for line in joined.splitlines() if line.split()[:1] == ["COPY"]]


# The interpreter line the image's copy gets (a2a/Dockerfile.worker rewrites the
# source's env line): an absolute path, so no PATH entry picks the interpreter.
IMAGE_SHEBANG = "#!/usr/bin/python3 -sE"
SOURCE_SHEBANG = "#!/usr/bin/env python3"
# The runs below use the image's line with this suite's own interpreter in it:
# still an absolute path, so the PATH check holds on a host with no
# /usr/bin/python3 or another python3 there. Linux reads at most 255 bytes of
# a "#!" line.
HOST_SHEBANG = f"#!{sys.executable} -sE"
HOST_SHEBANG_FITS = (
    Path(sys.executable).is_absolute()
    and not any(c in sys.executable for c in " \t\n")
    and len(os.fsencode(HOST_SHEBANG)) < 255
)
# in_operator_pod() keys on the real /etc/gitops, and a script run there reads
# that mount, not the GITOPS_STATE_PATH the run below sets.
ON_AN_OPERATOR_POD = Path("/etc/gitops").is_dir()


def image_layout(tmp: str, interpreter: str = HOST_SHEBANG) -> Path:
    d = Path(tmp) / DEST.strip("/")
    d.mkdir(parents=True)
    source = (REPO_ROOT / SCRIPT).read_text()
    assert source.startswith(SOURCE_SHEBANG + "\n")
    (d / "sa_role_watch.py").write_text(interpreter + source[len(SOURCE_SHEBANG):])
    (d / "sa_role_watch.py").chmod(0o755)
    for src in MODULES:
        shutil.copy(REPO_ROOT / src, d / Path(src).name)
    return d


class FakeBroker:
    """The broker as the script sees it: its three reads and the store routes, in memory."""

    def __init__(self, policy: dict):
        self.records: dict[str, bytes] = {}
        self.latest: tuple[bytes, str] | None = None
        self.ring: dict[str, bytes] = {}
        self.seen: list[tuple[str, str, bool]] = []
        broker = self
        stream = "/v1/audit-reports/sa-role-watch/no_forge%2Flocal"

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, body=None, headers=()):
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                broker.seen.append(("GET", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                if self.path == "/v1/helpers/sa-role-watch/platform-agent":
                    return self.answer(200, {"items": [{"metadata": {"name": "platformagent"}, "spec": {"security": {
                        "serviceAccountName": "kubeagents-platform-agent"}}}]})
                if self.path == "/v1/helpers/sa-role-watch/service-accounts":
                    return self.answer(200, {"namespaces": {
                        NAMESPACE: {"items": [{"metadata": {"name": "kubeagents-platform-agent", "namespace": NAMESPACE,
                                                            "annotations": {"iam.gke.io/gcp-service-account": AGENT_GSA}}}]},
                        NAMESPACE + "-profiles": {"items": []},
                    }})
                if self.path == f"/v1/helpers/sa-role-watch/iam-policy?project={MANAGEMENT}":
                    return self.answer(200, policy)
                if self.path == f"{stream}/latest" and broker.latest:
                    data, writer = broker.latest
                    self.send_response(200)
                    self.send_header("X-Report-Writer", writer)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                if self.path == f"{stream}/runs":
                    return self.answer(200, sorted(broker.ring))
                name = self.path.rpartition("/")[2]
                if self.path.startswith(f"{stream}/runs/") and name in broker.records:
                    data = broker.records[name]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                return self.answer(404, {"error": "not found"})

            def do_PUT(self):  # noqa: N802
                broker.seen.append(("PUT", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                name = self.path.rpartition("/")[2]
                if self.path == f"{stream}/latest":
                    broker.latest = (data, "builtin-schedule:sa-role-watch:task-1")
                elif name.startswith("state-"):
                    if name in broker.records and broker.records[name] != data:
                        return self.answer(409, {"error": "written already"})
                    broker.records[name] = data
                else:
                    broker.ring[name] = data
                return self.answer(204)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def task_token() -> str:
    def segment(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    nats = {"type": "task", "task": "task-1", "tier": "unattended", "trigger": {
        "name": "schedule/sa-role-watch", "origin": "builtin", "stream": "sa-role-watch", "script": "sa-role-watch"}}
    return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"


class WorkerHelperScriptsTest(unittest.TestCase):
    def test_the_copies_name_exactly_the_script_and_its_closure(self):
        found = copies(WORKER_DOCKERFILE.read_text())
        script = [c for c in found if c[-1] == SCRIPT_DEST]
        self.assertEqual([["COPY", "--chmod=0755", SCRIPT, SCRIPT_DEST]], script)
        # Other helpers' copies land in the same directory; this script's
        # closure is the one copy that names its imports.
        modules = [c for c in found if c[-1] == DEST and set(MODULES) & set(c[1:-1])]
        self.assertEqual(1, len(modules))
        self.assertEqual(["--chmod=0644"], [w for w in modules[0][1:-1] if w.startswith("--")])
        self.assertEqual(sorted(MODULES), sorted(w for w in modules[0][1:-1] if not w.startswith("--")))

    def test_the_directory_exists_before_the_moded_copies(self):
        lines = [line.strip() for line in re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text()).splitlines()]
        first = min(i for i, line in enumerate(lines) if line.split()[:1] == ["COPY"] and line.split()[-1].startswith(DEST))
        self.assertIn("RUN mkdir -p " + DEST.rstrip("/"), lines[:first])

    def test_the_path_is_the_profiles_and_the_policys(self):
        m = re.search(r'^const ScriptRoot\s*=\s*"([^"]+)"', DISPATCH_GO.read_text(), re.M)
        self.assertTrue(m and SCRIPT_DEST.startswith(m.group(1)))
        # The path is written once, in kube-agents.helpersScriptPaths; the policy's pins and
        # the profile's entry both render from it (the render itself is checked in
        # test_chart_helpers_script_paths_policy.py).
        m = re.search(r'define "kube-agents\.helpersScriptPaths" -\}\}\n(\{.*\})\n', HELPERS_TPL.read_text())
        self.assertTrue(m)
        self.assertEqual(SCRIPT_DEST, json.loads(m.group(1))["sa-role-watch"])
        self.assertIn('include "kube-agents.helpersScriptPaths"', POLICY.read_text())
        self.assertRegex(PROFILES.read_text(), r'- name: sa-role-watch\n\s+path: \{\{ index \(include "kube-agents\.helpersScriptPaths" \. \| fromJson\) "sa-role-watch" \}\}\n')
        self.assertTrue((REPO_ROOT / SCRIPT).read_text().startswith(SOURCE_SHEBANG + "\n"))

    def test_the_image_names_the_interpreter_by_absolute_path(self):
        """The worker execs the entry with its own PATH; the image's copy names
        /usr/bin/python3 itself, so no python3 that PATH finds first runs it."""
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        self.assertIn(f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' sa_role_watch.py", joined)
        self.assertIn(f"test \"$(head -n 1 sa_role_watch.py)\" = '{IMAGE_SHEBANG}'", joined)
        self.assertTrue(Path(IMAGE_SHEBANG.split()[0][2:]).is_absolute())

    def test_a_python3_ahead_on_path_runs_the_env_line_and_not_the_images(self):
        """The control for the run below: with the source's env line, a python3
        ahead on PATH is what runs; with the image's line, it is not.

        The planted directory stands in for any python3 that the PATH a script
        run inherits would find first. Today that PATH is the image's own
        directories (/opt/credential-proxy/bin:/usr/local/sbin:/usr/local/bin:
        /usr/sbin:/usr/bin:/sbin:/bin), with a profile's spec.tools bin/
        directories after them (profileWorkerImagePath in agentprofile_pool.go),
        so the image's line is what keeps the interpreter from depending on it."""
        if not HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        for interpreter, shadowed in ((SOURCE_SHEBANG, True), (HOST_SHEBANG, False)):
            with self.subTest(interpreter=interpreter), tempfile.TemporaryDirectory() as tmp:
                d = image_layout(tmp, interpreter)
                shadow = Path(tmp) / "tools-bin"
                shadow.mkdir()
                (shadow / "python3").write_text("#!/bin/sh\necho shadowed > \"$HOME/shadowed\"\nexit 3\n")
                (shadow / "python3").chmod(0o755)
                env = {"PATH": f"{shadow}:/usr/bin:/bin", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
                run = subprocess.run([str(d / "sa_role_watch.py"), "--help"], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(shadowed, (Path(tmp) / "shadowed").exists(), run.stderr)
                if not shadowed:
                    self.assertEqual(0, run.returncode, run.stderr)

    def test_the_closure_imports_from_one_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = image_layout(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run(
                [sys.executable, "-c", "import sys; sys.path[:0] = ['.']; import sa_role_watch, report_status, credential_proxy_client, gitops_workspace, repo_ref"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            # The shell sandbox's and the fleet scope's modules aren't in its closure
            # (the stall watch ships them, WorkerStallWatchTest below), and not needed.
            for absent in ("sandbox_exec.py", "fleet_scope_targets.py"):
                self.assertFalse((d / absent).exists())

    def test_the_script_runs_as_the_worker_runs_it(self):
        """By its path, with no arguments, and only the worker's hand-off
        variables and the task's parameters (a2a/worker-adapter/script.go)."""
        if not HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        if ON_AN_OPERATOR_POD:
            self.skipTest("an operator pod's /etc/gitops is read in place of this run's state")
        policy = {"bindings": [{"role": "roles/container.admin", "members": [f"serviceAccount:{AGENT_GSA}"]}]}
        broker = FakeBroker(policy)
        self.addCleanup(broker.close)
        with tempfile.TemporaryDirectory() as tmp:
            d = image_layout(tmp)
            (Path(tmp) / "broker-token").write_text("broker-token\n")
            (Path(tmp) / "task-token").write_text(task_token())
            state = Path(tmp) / "gitops"
            state.mkdir()
            (state / "managed_repos").write_text("[]")
            python_dir = str(Path(sys.executable).parent)
            env = {
                "PATH": f"{python_dir}:/usr/bin:/bin",
                "HOME": tmp,
                "CREDENTIAL_PROXY_URL": broker.url,
                "CREDENTIAL_PROXY_TOKEN_FILE": str(Path(tmp) / "broker-token"),
                "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(Path(tmp) / "task-token"),
                "KA_PARAM_MANAGEMENT_PROJECT": MANAGEMENT,
                # Off the operator's pod there is no /etc/gitops mount; the
                # worker's environment carries no such variable.
                "GITOPS_STATE_PATH": str(state / "managed_repos"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            # A python3 the inherited PATH finds first (none does today: a
            # profile's tools bin/ directories go after the image's own) is
            # not the one that runs the script.
            shadow = Path(tmp) / "tools-bin"
            shadow.mkdir()
            (shadow / "python3").write_text("#!/bin/sh\necho shadowed > \"$HOME/shadowed\"\nexit 3\n")
            (shadow / "python3").chmod(0o755)
            env["PATH"] = f"{shadow}:{env['PATH']}"
            first = subprocess.run([str(d / "sa_role_watch.py")], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertFalse((Path(tmp) / "shadowed").exists())
            self.assertEqual(0, first.returncode, first.stderr)
            self.assertIn("roles/container.admin", first.stdout)
            self.assertIn("state-task-1", broker.records)
            self.assertIsNotNone(broker.latest)
            reads = [path for method, path, _ in broker.seen if path.startswith("/v1/helpers/")]
            self.assertEqual(3, len(reads), broker.seen)
            self.assertTrue(all(sent for method, path, sent in broker.seen if path.startswith("/v1/helpers/")))
            # The same task again, after an earlier attempt claimed its state
            # record with other bytes and died before publishing latest: it
            # starts from no state, finds the drift, is refused the claim
            # (409) and says nothing.
            broker.latest = None
            broker.ring.clear()
            broker.records["state-task-1"] = b'{"run_id":"task-1","version":1}\n'
            again = subprocess.run([str(d / "sa_role_watch.py")], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((0, "[SILENT]\n"), (again.returncode, again.stdout), again.stderr)
            self.assertIsNone(broker.latest)
            self.assertEqual({}, broker.ring)
        parsed = {urllib.parse.urlsplit(path).path for _, path, _ in broker.seen}
        self.assertNotIn("/v1/exec", parsed)


# helper_state.py, the run record a helper's port imports from beside it: one
# copy of its own, read-only, and a closure that is already in the directory.
HELPER_STATE = "agents/platform/scripts/helper_state.py"
HELPER_STATE_CLOSURE = ("report_status", "gitops_workspace", "repo_ref")


class WorkerHelperStateTest(unittest.TestCase):
    def test_the_copy_names_exactly_the_module(self):
        found = [c for c in copies(WORKER_DOCKERFILE.read_text()) if HELPER_STATE in c]
        self.assertEqual([["COPY", "--chmod=0644", HELPER_STATE, DEST]], found)

    def test_its_closure_is_copied_beside_it(self):
        imported = set()
        for node in ast.walk(ast.parse((REPO_ROOT / HELPER_STATE).read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        local = sorted(imported - set(sys.stdlib_module_names) - {"__future__"})
        self.assertEqual(sorted(HELPER_STATE_CLOSURE[:2]), local)
        shipped = {Path(src).stem for src in MODULES}
        self.assertTrue(set(HELPER_STATE_CLOSURE) <= shipped, shipped)

    def test_the_build_imports_it_from_the_directory(self):
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        check = re.search(r"RUN cd /opt/kube-agents/scripts/helpers .*?\]; import ([^\"]+)\"", joined)
        self.assertIsNotNone(check)
        self.assertIn("helper_state", [name.strip() for name in check.group(1).split(",")])
        # The import check's own line, not the first RUN in that directory:
        # other steps cd there too.
        self.assertLess(joined.index(HELPER_STATE), check.start())

    def test_it_imports_from_one_directory_with_a_cleared_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = image_layout(tmp)
            shutil.copy(REPO_ROOT / HELPER_STATE, d / "helper_state.py")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run(
                [sys.executable, "-I", "-c", "import sys; sys.path[:0] = ['.']; import helper_state; print(helper_state.stream_name('x'))"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )


EOD_SCRIPT = "agents/platform/scripts/eod_report_generator.py"
EOD_SCRIPT_DEST = DEST + "eod_report_generator.py"
# The recap's closure beyond itself: copied by sa-role-watch's module COPY above.
# credential_proxy_client for the events read; report_status, gitops_workspace
# and repo_ref for its ring entry and latest under the install's store key.
EOD_MODULES = (
    "agents/platform/skills/fleet-audit/scripts/report_status.py",
    "agents/platform/scripts/credential_proxy_client.py",
    "agents/platform/scripts/gitops_workspace.py",
    "agents/platform/scripts/repo_ref.py",
)
EOD_IMPORTS = "import eod_report_generator, credential_proxy_client, report_status, gitops_workspace, repo_ref"
EOD_ROUTE = "/v1/helpers/eod-event-watcher-daily-report/events"
EOD_SCRIPT_NAME = "eod-event-watcher-daily-report"


def eod_layout(tmp: str, interpreter: str = HOST_SHEBANG) -> Path:
    d = Path(tmp) / DEST.strip("/")
    d.mkdir(parents=True)
    source = (REPO_ROOT / EOD_SCRIPT).read_text()
    assert source.startswith(SOURCE_SHEBANG + "\n")
    (d / "eod_report_generator.py").write_text(interpreter + source[len(SOURCE_SHEBANG):])
    (d / "eod_report_generator.py").chmod(0o755)
    for src in EOD_MODULES:
        shutil.copy(REPO_ROOT / src, d / Path(src).name)
    return d


class EventsBroker:
    """The broker as the recap sees it: its one events read, two pages of one
    row each, and the store's two writes on the recap's stream, in memory."""

    def __init__(self):
        self.seen: list[tuple[str, str, bool]] = []
        self.ring: dict[str, bytes] = {}
        self.latest: bytes | None = None
        broker = self
        stream = f"/v1/audit-reports/{EOD_SCRIPT_NAME}/no_forge%2Flocal"

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):  # noqa: N802
                broker.seen.append(("PUT", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == f"{stream}/latest":
                    broker.latest = data
                elif self.path.startswith(f"{stream}/runs/"):
                    broker.ring[self.path.rpartition("/")[2]] = data
                else:
                    return self.answer(403, {"rule": "report.trigger-stream"})
                self.send_response(204)
                self.end_headers()

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                broker.seen.append(("GET", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                route, _, query = self.path.partition("?")
                if route != EOD_ROUTE:
                    return self.answer(404, {"error": "not found"})
                params = dict(urllib.parse.parse_qsl(query, strict_parsing=True))
                row = {"cluster": "", "namespace": "prod", "workload": "api", "object_uid": "u1", "object_kind": "Pod",
                       "reason": "BackOff", "message": "Back-off pulling image", "severity": "Info", "occurrences": 1,
                       "notified": 0, "created_at": params["since"], "delivery_error": "", "duplicate_of": None, "excluded": 0}
                if params.get("since_id") == "0":
                    return self.answer(200, {"events": [{**row, "id": 1}], "truncated": True, "next_since_id": 1})
                return self.answer(200, {"events": [{**row, "id": 2, "workload": "web"}], "truncated": False, "next_since_id": 2})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def eod_task_token() -> str:
    def segment(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    nats = {"type": "task", "task": "task-1", "tier": "unattended", "trigger": {
        "name": f"schedule/{EOD_SCRIPT_NAME}", "origin": "builtin", "stream": EOD_SCRIPT_NAME, "script": EOD_SCRIPT_NAME}}
    return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"


class WorkerEodScriptTest(unittest.TestCase):
    def test_the_copy_names_exactly_the_script(self):
        found = copies(WORKER_DOCKERFILE.read_text())
        self.assertEqual([["COPY", "--chmod=0755", EOD_SCRIPT, EOD_SCRIPT_DEST]], [c for c in found if c[-1] == EOD_SCRIPT_DEST])
        # Its imports (EOD_MODULES) are in the helpers directory already, from sa-role-watch's module copy.
        shipped = {w for c in found if c[-1] == DEST for w in c[1:-1] if not w.startswith("--")}
        self.assertLessEqual(set(EOD_MODULES), shipped)

    def test_the_path_is_the_profiles_and_the_policys(self):
        # kube-agents.helpersScriptPaths is the one source: the policy's pinned
        # map and the operator's pin document render from it, and the profile's
        # entry takes its path from it.
        define = re.search(r'define "kube-agents.helpersScriptPaths" -}}\n(\{.*\})\n', HELPERS_TPL.read_text())
        self.assertIsNotNone(define)
        self.assertEqual(EOD_SCRIPT_DEST, json.loads(define.group(1)).get(EOD_SCRIPT_NAME))
        self.assertIn('include "kube-agents.helpersScriptPaths"', POLICY.read_text())
        self.assertRegex(
            PROFILES.read_text(),
            rf'- name: {EOD_SCRIPT_NAME}\n\s+path: \{{\{{ index \(include "kube-agents.helpersScriptPaths" \. \| fromJson\) "{EOD_SCRIPT_NAME}" \}}\}}\n',
        )
        self.assertTrue((REPO_ROOT / EOD_SCRIPT).read_text().startswith(SOURCE_SHEBANG + "\n"))

    def test_the_image_names_the_interpreter_by_absolute_path(self):
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        self.assertIn(f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' eod_report_generator.py", joined)
        self.assertIn(f"test \"$(head -n 1 eod_report_generator.py)\" = '{IMAGE_SHEBANG}'", joined)

    def test_the_closure_imports_from_one_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = eod_layout(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run(
                [sys.executable, "-c", f"import sys; sys.path[:0] = ['.']; {EOD_IMPORTS}"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )

    def test_the_image_checks_the_closure_imports(self):
        checks = re.findall(r"import eod_report_generator[^\"]*", WORKER_DOCKERFILE.read_text())
        self.assertEqual([EOD_IMPORTS], checks)

    def test_the_script_runs_as_the_worker_runs_it(self):
        """By its path, with no arguments, and only the worker's hand-off
        variables and the task's parameters (a2a/worker-adapter/script.go)."""
        if not HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        if ON_AN_OPERATOR_POD:
            self.skipTest("an operator pod's /etc/gitops is read in place of this run's state")
        broker = EventsBroker()
        self.addCleanup(broker.close)
        with tempfile.TemporaryDirectory() as tmp:
            d = eod_layout(tmp)
            (Path(tmp) / "broker-token").write_text("broker-token\n")
            (Path(tmp) / "task-token").write_text(eod_task_token())
            shadow = Path(tmp) / "tools-bin"
            shadow.mkdir()
            (shadow / "python3").write_text("#!/bin/sh\necho shadowed > \"$HOME/shadowed\"\nexit 3\n")
            (shadow / "python3").chmod(0o755)
            state = Path(tmp) / "gitops"
            state.mkdir()
            (state / "managed_repos").write_text("[]")
            env = {
                "PATH": f"{shadow}:{Path(sys.executable).parent}:/usr/bin:/bin",
                "HOME": tmp,
                "CREDENTIAL_PROXY_URL": broker.url,
                "CREDENTIAL_PROXY_TOKEN_FILE": str(Path(tmp) / "broker-token"),
                "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(Path(tmp) / "task-token"),
                "KA_PARAM_DRY_RUN": "true",
                # Off the operator's pod there is no /etc/gitops mount; the
                # worker's environment carries no such variable.
                "GITOPS_STATE_PATH": str(state / "managed_repos"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            run = subprocess.run([str(d / "eod_report_generator.py")], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertFalse((Path(tmp) / "shadowed").exists())
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("k8s-event-watcher Daily Activity Recap", run.stdout)
        self.assertIn("prod/api", run.stdout)
        self.assertIn("prod/web", run.stdout)
        self.assertEqual("", run.stderr)
        reads = [seen for seen in broker.seen if seen[0] == "GET"]
        self.assertEqual(2, len(reads), broker.seen)
        self.assertTrue(all(sent and path.startswith(EOD_ROUTE + "?") for _, path, sent in reads), broker.seen)
        # Its ring entry, then latest, the same bytes, on its own stream: a
        # canary's (dry_run) run, so a shadow one, holding the printed recap.
        self.assertEqual(["PUT", "PUT"], [method for method, _, _ in broker.seen[2:]])
        self.assertTrue(all(sent for _, _, sent in broker.seen[2:]))
        self.assertEqual(1, len(broker.ring))
        self.assertEqual(next(iter(broker.ring.values())), broker.latest)
        body = json.loads(broker.latest)
        self.assertEqual((EOD_SCRIPT_NAME, "no_forge/local", "task-1", "ok", True),
                         (body["audit_id"], body["repo"], body["run_id"], body["outcome"], body["shadow"]))
        self.assertEqual(run.stdout.rstrip("\n").split("\n"), body["lines"])

STALL_SCRIPT = "agents/platform/scripts/stall_watch.py"
STALL_SCRIPT_DEST = DEST + "stall_watch.py"
# Its own copy, beside it: its imports at load, credential_shapes on a failure,
# and the per-cluster report a stall-scan child runs (no /opt/defaults/scripts here).
STALL_MODULES = (
    "agents/platform/scripts/fleet_scope_targets.py",
    "agents/platform/scripts/fleet_scope_args.py",
    "agents/platform/scripts/sandbox_exec.py",
    "agents/platform/scripts/gke_endpoint.py",
    "agents/platform/scripts/script_task_exec.py",
    "agents/platform/scripts/credential_shapes.py",
    "agents/platform/scripts/stall_report.py",
)
# What else it imports from beside it, copied by other helpers' COPYs above.
STALL_SHARED = ("credential_proxy_client", "gitops_workspace", "helper_state", "report_status", "repo_ref")
# Imported only on the Hermes job's path, which never runs in this image.
STALL_HERMES_ONLY = {"cluster_agent_profile", "hermes_cli"}
LIB_DEST = "/opt/kube-agents/scripts/lib/"
DELEGATE_CLIENT = "agents/platform/scripts/delegate_client.py"
STALL_IMPORTS = ("import stall_watch, fleet_scope_targets, fleet_scope_args, sandbox_exec, gke_endpoint, "
                 "script_task_exec, credential_shapes, helper_state, delegate_client")
STALL_PROFILES = {"helpers": ("stall-watch", 1500), "helpers-cluster": ("stall-scan", 600)}


def stall_layout(tmp: str, interpreter: str = HOST_SHEBANG) -> Path:
    """The helpers directory and its lib sibling, as the image lays them out."""
    d = image_layout(tmp, interpreter)
    source = (REPO_ROOT / STALL_SCRIPT).read_text()
    assert source.startswith(SOURCE_SHEBANG + "\n")
    (d / "stall_watch.py").write_text(interpreter + source[len(SOURCE_SHEBANG):])
    (d / "stall_watch.py").chmod(0o755)
    for src in (*STALL_MODULES, HELPER_STATE):
        shutil.copy(REPO_ROOT / src, d / Path(src).name)
    lib = d.parent / "lib"
    lib.mkdir()
    shutil.copy(REPO_ROOT / DELEGATE_CLIENT, lib / "delegate_client.py")
    return d


class WorkerStallWatchTest(unittest.TestCase):
    """The stall watch (#10730): the helpers profile's stall-watch parent and
    helpers-cluster's stall-scan child, one file."""

    def test_the_copies_name_exactly_the_script_and_its_own_modules(self):
        found = copies(WORKER_DOCKERFILE.read_text())
        self.assertEqual([["COPY", "--chmod=0755", STALL_SCRIPT, STALL_SCRIPT_DEST]], [c for c in found if c[-1] == STALL_SCRIPT_DEST])
        modules = [c for c in found if c[-1] == DEST and set(STALL_MODULES) & set(c[1:-1])]
        self.assertEqual(1, len(modules))
        self.assertEqual(["--chmod=0644"], [w for w in modules[0][1:-1] if w.startswith("--")])
        self.assertEqual(sorted(STALL_MODULES), sorted(w for w in modules[0][1:-1] if not w.startswith("--")))
        shipped = {Path(w).stem for c in found if c[-1] == DEST for w in c[1:-1] if not w.startswith("--")}
        self.assertLessEqual(set(STALL_SHARED), shipped)
        # delegate_client is in the script root's lib, beside the helpers directory.
        self.assertIn(["COPY", "--chmod=0644", DELEGATE_CLIENT, LIB_DEST + "delegate_client.py"], found)
        self.assertEqual(str(Path(DEST).parent / "lib") + "/", LIB_DEST)

    def test_every_import_is_shipped_or_hermes_only(self):
        """A new import that isn't copied fails here, not on an install."""
        imported = set()
        for node in ast.walk(ast.parse((REPO_ROOT / STALL_SCRIPT).read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        local = imported - set(sys.stdlib_module_names) - {"__future__"}
        shipped = {Path(src).stem for src in STALL_MODULES} | set(STALL_SHARED) | {"delegate_client"}
        self.assertEqual(set(), local - shipped - STALL_HERMES_ONLY)

    def test_the_image_names_the_interpreter_by_absolute_path(self):
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        self.assertIn(f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' stall_watch.py", joined)
        self.assertIn(f"test \"$(head -n 1 stall_watch.py)\" = '{IMAGE_SHEBANG}'", joined)
        self.assertIn("test \"$(stat -c '%U %a' stall_watch.py)\" = 'root 755'", joined)
        self.assertTrue((REPO_ROOT / STALL_SCRIPT).read_text().startswith(SOURCE_SHEBANG + "\n"))

    def test_the_image_checks_the_closure_as_the_worker_runs_it(self):
        # Isolated as the interpreter line is (-sE), as the worker's user:
        # delegate_client resolves only through the lib path the script appends.
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        self.assertEqual([STALL_IMPORTS], re.findall(r"import stall_watch,[^\"\\]*", joined))
        self.assertIn("su node -s /bin/sh -c 'cd /opt/kube-agents/scripts/helpers && PYTHONDONTWRITEBYTECODE=1 python3 -sE -c", joined)
        self.assertIn("./stall_watch.py --help | grep -q -- --export-state", joined)

    def test_the_closure_imports_from_the_layout_with_no_pythonpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = stall_layout(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1",
                   # Ignored under -E, as in the image: only the appended lib path finds delegate_client.
                   "PYTHONPATH": str(REPO_ROOT / "agents" / "platform" / "scripts")}
            run = subprocess.run(
                [sys.executable, "-sE", "-c", f"import sys; sys.path[:0] = ['.']; {STALL_IMPORTS}; print(delegate_client.__file__)"],
                cwd=d, env=env, capture_output=True, text=True,
            )
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertEqual(str((d.parent / "lib" / "delegate_client.py").resolve()), str(Path(run.stdout.strip()).resolve()))
            # Without the lib directory, delegate_client doesn't resolve: the append is what finds it.
            shutil.rmtree(d.parent / "lib")
            run = subprocess.run([sys.executable, "-sE", "-c", f"import sys; sys.path[:0] = ['.']; {STALL_IMPORTS}"],
                                 cwd=d, env=env, capture_output=True, text=True)
            self.assertNotEqual(0, run.returncode)
            self.assertIn("delegate_client", run.stderr)

    def test_the_script_answers_help_by_its_path(self):
        if not HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        with tempfile.TemporaryDirectory() as tmp:
            d = stall_layout(tmp)
            env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            run = subprocess.run([str(d / "stall_watch.py"), "--help"], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("--export-state", run.stdout)

    def test_the_entries_and_their_bounds(self):
        """Both entries name the copy. The parent's timeout is the bound the
        script's round gate assumes when the worker gives none; the child's
        covers its budget."""
        text = PROFILES.read_text()
        for name, timeout in STALL_PROFILES.values():
            self.assertRegex(text, rf"- name: {name}\n\s+path: {re.escape(STALL_SCRIPT_DEST)}\n\s+timeoutSeconds: {timeout}\n")
        with tempfile.TemporaryDirectory() as tmp:
            d = stall_layout(tmp)
            run = subprocess.run(
                [sys.executable, "-sE", "-c", "import sys; sys.path[:0] = ['.']; import stall_watch as s; "
                 "print(s.RECORD_SCRIPT_TIMEOUT_SECONDS, s.CHILD_BUDGET_SECONDS)"],
                cwd=d, env={"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, check=True,
            )
        record_timeout, child_budget = (int(v) for v in run.stdout.split())
        self.assertEqual(STALL_PROFILES["helpers"][1], record_timeout)
        # The worker ends a script its kill grace and margin before the task's
        # deadline (by default, a2a/worker-adapter: KillGrace 10 s, deadlineMargin
        # KillGrace + 5 s), so the child's real bound is the entry's timeout less
        # that; after its budget it still needs room to print its part.
        worker_margin = 15
        self.assertGreaterEqual(STALL_PROFILES["helpers-cluster"][1] - worker_margin, child_budget + 60)


if __name__ == "__main__":
    unittest.main()
