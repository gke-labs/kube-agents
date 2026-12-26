"""Tests for the offline, credential-less Helm renderer server and broker client."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import helm_renderer_server as hrs
from risk_classifier import (
    FileChange,
    RISK_CRITICAL,
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    RISK_UNKNOWN,
    classify_changes,
    classify_git_range,
)
from risk_classifier.helm import HELM_RENDERER_URL_ENV, _validate_renderer_url

_HOLD_SERVER_TIMEOUT_SECONDS = 10.0
_HOLD_READ_TIMEOUT_SECONDS = 5.0
_HOLD_ENTER_TIMEOUT_SECONDS = 5.0
_HOLD_JOIN_TIMEOUT_SECONDS = 10.0
_HOLD_POLL_INTERVAL_SECONDS = 0.01
_SEQUENTIAL_RENDER_COUNT = 2

_FAKE_HELM_SCRIPT = """#!/usr/bin/env python3
import os, sys, yaml
from pathlib import Path

args = sys.argv[1:]
if len(args) < 3 or args[0] != "template":
    sys.stderr.write("unexpected args\\n")
    sys.exit(2)

chart_dir = Path(args[2])
namespace = "default"
is_upgrade = False
kube_version = ""
skip_schema_validation = False
values_paths = []
i = 3
while i < len(args):
    if args[i] == "--namespace" and i + 1 < len(args):
        namespace = args[i + 1]
        i += 2
    elif args[i] == "--values" and i + 1 < len(args):
        values_paths.append(Path(args[i + 1]))
        i += 2
    elif args[i] == "--kube-version" and i + 1 < len(args):
        kube_version = args[i + 1]
        i += 2
    elif args[i] == "--is-upgrade":
        is_upgrade = True
        i += 1
    elif args[i] == "--skip-schema-validation":
        skip_schema_validation = True
        i += 1
    else:
        i += 1

def deep_merge(base, over):
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = deep_merge(out.get(k), v)
        return out
    return over

merged = {}
default_val = chart_dir / "values.yaml"
if default_val.is_file():
    merged = yaml.safe_load(default_val.read_text(encoding="utf-8")) or {}
for vp in values_paths:
    ov = yaml.safe_load(vp.read_text(encoding="utf-8")) or {}
    merged = deep_merge(merged, ov)

if merged.get("sleepSeconds"):
    import time
    time.sleep(float(merged["sleepSeconds"]))
if merged.get("holdEnteredFile"):
    import time
    Path(merged["holdEnteredFile"]).write_text("1", encoding="utf-8")
    release_file = merged.get("holdReleaseFile")
    if release_file:
        release_path = Path(release_file)
        deadline = time.monotonic() + 10.0
        while not release_path.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
if merged.get("bombBytes"):
    sys.stdout.write("a" * int(merged["bombBytes"]))
    sys.exit(0)
if merged.get("failRender"):
    sys.stderr.write(f"template error inside {chart_dir}\\n")
    sys.exit(1)
if merged.get("failRenderWithCtrl"):
    sys.stderr.write(f"bad\\x1b[31merr inside {chart_dir}\\x07\\n")
    sys.exit(1)
if merged.get("spawnGrandchildFile"):
    import subprocess as _sp
    child = _sp.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=_sp.DEVNULL,
        stdout=_sp.DEVNULL,
        stderr=_sp.DEVNULL,
    )
    Path(merged["spawnGrandchildFile"]).write_text(str(child.pid), encoding="utf-8")
if merged.get("checkScrubbedEnv"):
    for bad in ("AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "SLACK_BOT_TOKEN"):
        if os.environ.get(bad):
            sys.stderr.write(f"leaked {bad}\\n")
            sys.exit(3)
    if os.environ.get("HELM_PLUGINS") != "/nonexistent":
        sys.stderr.write("HELM_PLUGINS not disabled\\n")
        sys.exit(3)
    if os.environ.get("KUBECONFIG") != "/nonexistent":
        sys.stderr.write("KUBECONFIG not disabled\\n")
        sys.exit(3)
if merged.get("emitTemplate"):
    sys.stdout.write("apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: {{ .Values.x }}\\n")
    sys.exit(0)
if merged.get("emitHostNetAndTemplate"):
    sys.stdout.write(
        "---\\n"
        "apiVersion: apps/v1\\n"
        "kind: Deployment\\n"
        "metadata:\\n"
        "  name: web\\n"
        "  namespace: dev\\n"
        "spec:\\n"
        "  replicas: 2\\n"
        "  selector:\\n"
        "    matchLabels:\\n"
        "      app: web\\n"
        "  template:\\n"
        "    metadata:\\n"
        "      labels:\\n"
        "        app: web\\n"
        "    spec:\\n"
        "      hostNetwork: true\\n"
        "      containers:\\n"
        "        - name: web\\n"
        "          image: gcr.io/example/web:1.0.0\\n"
        "---\\n"
        "apiVersion: v1\\n"
        "kind: ConfigMap\\n"
        "metadata:\\n"
        "  name: note\\n"
        "  namespace: dev\\n"
        "  annotations:\\n"
        "    x: ${HARMLESS}\\n"
    )
    sys.exit(0)
if merged.get("emitSecretAndHook"):
    sys.stdout.write(
        "---\\n"
        "apiVersion: v1\\n"
        "kind: Secret\\n"
        "metadata:\\n"
        "  name: app-cfg\\n"
        "  namespace: dev\\n"
        "type: Opaque\\n"
        "data:\\n"
        "  sample_key: dmFsdWUtMQ==\\n"
        "---\\n"
        "apiVersion: batch/v1\\n"
        "kind: Job\\n"
        "metadata:\\n"
        "  name: pre-upgrade-hook\\n"
        "  namespace: dev\\n"
        "  annotations:\\n"
        "    helm.sh/hook: pre-upgrade\\n"
        "spec:\\n"
        "  template:\\n"
        "    spec:\\n"
        "      restartPolicy: Never\\n"
        "      hostPID: true\\n"
        "      containers:\\n"
        "        - name: hook\\n"
        "          image: gcr.io/example/hook:1.0.0\\n"
    )
    sys.exit(0)

tmpl_marker = ""
tmpl_file = chart_dir / "templates" / "deployment.yaml"
if tmpl_file.is_file() and "FORCE_HOST_NET_WHEN_PROD" in tmpl_file.read_text(encoding="utf-8"):
    tmpl_marker = "force_prod_hostnet"

if merged.get("requireSkipSchema") and not skip_schema_validation:
    sys.stderr.write("missing --skip-schema-validation\\n")
    sys.exit(4)
if merged.get("varyOnUpgrade") and is_upgrade:
    merged["hostNetwork"] = True
if merged.get("varyOnKubeVersion") and kube_version == "1.25.0":
    merged["hostNetwork"] = True

replicas = int(merged.get("replicas", 2))
tag = str(merged.get("imageTag", "1.0.0"))
host_net = bool(merged.get("hostNetwork", False))
if tmpl_marker == "force_prod_hostnet" and merged.get("env") == "prod":
    host_net = True
if merged.get("useReleaseNamespace"):
    ns = namespace
else:
    ns = str(merged.get("namespace", namespace))

doc = {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "web", "namespace": ns},
    "spec": {
        "replicas": replicas,
        "selector": {"matchLabels": {"app": "web"}},
        "template": {
            "metadata": {"labels": {"app": "web"}},
            "spec": {
                "hostNetwork": host_net,
                "containers": [{"name": "web", "image": f"gcr.io/example/web:{tag}"}],
            },
        },
    },
}
sys.stdout.write("---\\n" + yaml.safe_dump(doc, sort_keys=True))
"""

_REAL_HELM_DEPLOYMENT_TMPL = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: {{ .Values.namespace | default "dev" }}
spec:
  replicas: {{ .Values.replicas }}
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      hostNetwork: {{ .Values.hostNetwork | default false }}
      containers:
        - name: web
          image: gcr.io/example/web:{{ .Values.imageTag | quote }}
"""


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(["git", *args], cwd=str(repo), env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_changes(repo: Path, updates: dict[str, str | None]) -> str:
    for rel, content in updates.items():
        p = repo / rel
        if content is None:
            if p.exists():
                p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "update")
    return _git(repo, "rev-parse", "HEAD")


def _make_tar(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _write_fake_helm(td: Path) -> str:
    p = td / "fake-helm"
    script = _FAKE_HELM_SCRIPT.replace("#!/usr/bin/env python3\n", f"#!{sys.executable}\n", 1)
    p.write_text(script, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


class HelmRendererServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.fake_helm = _write_fake_helm(self.td)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_rejects_tar_traversal_symlink_hardlink_and_opaque_tgz(self) -> None:
        # 1. Path traversal
        bad_trav = _make_tar({"../escape.yaml": b"x"})
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(bad_trav, chart_dir="chart", helm_bin=self.fake_helm)

        # 2. Symlink
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:") as tf:
            info = tarfile.TarInfo(name="chart/link.yaml")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(buf.getvalue(), chart_dir="chart", helm_bin=self.fake_helm)

        # 3. Hardlink
        buf2 = io.BytesIO()
        with tarfile.open(fileobj=buf2, mode="w:") as tf:
            info = tarfile.TarInfo(name="chart/hard.yaml")
            info.type = tarfile.LNKTYPE
            info.linkname = "chart/Chart.yaml"
            tf.addfile(info)
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(buf2.getvalue(), chart_dir="chart", helm_bin=self.fake_helm)

        # 4. Opaque .tgz subchart archive under charts/
        bad_tgz = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/charts/dep-1.0.0.tgz": b"fake-tgz",
            }
        )
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(bad_tgz, chart_dir="chart", helm_bin=self.fake_helm)

    def test_rejects_remote_and_unvendored_dependencies(self) -> None:
        for repo_line in (
            "repository: https://charts.example.com",
            "repository: oci://ghcr.io/example/charts",
            "repository: file://../sibling",
            "repository: '@bitnami'",
            "",
        ):
            with self.subTest(repo_line=repo_line):
                chart_yaml = (
                    "apiVersion: v2\nname: app\nversion: 0.1.0\n"
                    "dependencies:\n  - name: redis\n    version: 1.0.0\n"
                    + (f"    {repo_line}\n" if repo_line else "")
                ).encode("utf-8")
                archive = _make_tar({"chart/Chart.yaml": chart_yaml})
                with self.assertRaises(hrs.RenderValidationError):
                    hrs.render_chart_archive(archive, chart_dir="chart", helm_bin=self.fake_helm)

    def test_scrubs_env_enforces_timeout_output_cap_and_redacts_tmpdir(self) -> None:
        old_env = os.environ.get("GITHUB_TOKEN")
        os.environ["GITHUB_TOKEN"] = "synthetic-placeholder-value"
        try:
            ok_tar = _make_tar(
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/values.yaml": b"checkScrubbedEnv: true\nreplicas: 2\n",
                }
            )
            rendered = hrs.render_chart_archive(ok_tar, chart_dir="chart", helm_bin=self.fake_helm)
            self.assertIn("kind: Deployment", rendered)
        finally:
            if old_env is None:
                os.environ.pop("GITHUB_TOKEN", None)
            else:
                os.environ["GITHUB_TOKEN"] = old_env

        # Timeout
        slow_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": b"sleepSeconds: 5\n",
            }
        )
        t0 = time.monotonic()
        with self.assertRaises(hrs.RenderValidationError) as ctx:
            hrs.render_chart_archive(slow_tar, chart_dir="chart", helm_bin=self.fake_helm, timeout_seconds=0.3)
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(time.monotonic() - t0, 3.0)

        # Output size bomb
        bomb_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": f"bombBytes: {hrs.MAX_OUTPUT_BYTES + 1024}\n".encode("utf-8"),
            }
        )
        with self.assertRaises(hrs.RenderValidationError) as ctx_bomb:
            hrs.render_chart_archive(bomb_tar, chart_dir="chart", helm_bin=self.fake_helm)
        self.assertIn("exceeds", str(ctx_bomb.exception))

        # Stderr path redaction
        fail_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": b"failRender: true\n",
            }
        )
        with self.assertRaises(hrs.RenderValidationError) as ctx_fail:
            hrs.render_chart_archive(fail_tar, chart_dir="chart", helm_bin=self.fake_helm)
        self.assertIn("<tmpdir>", str(ctx_fail.exception))
        self.assertNotIn("helm-render-", str(ctx_fail.exception))

    def test_rejects_bad_values_path_and_flags(self) -> None:
        archive = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "other/values.yaml": b"replicas: 3\n",
            }
        )
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(
                archive, chart_dir="chart", values_files=["other/values.yaml"], helm_bin=self.fake_helm
            )
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(archive, chart_dir="--flag", helm_bin=self.fake_helm)
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(archive, chart_dir="chart", release_name="../bad", helm_bin=self.fake_helm)

    def test_http_healthz_and_422_on_invalid_archive(self) -> None:
        server = hrs.make_server("127.0.0.1", 0, helm_bin=self.fake_helm, timeout_seconds=5.0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

            bad_req = urllib.request.Request(
                f"{base_url}/v1/render",
                data=json.dumps({"archive_b64": base64.b64encode(b"not-a-tar").decode("ascii"), "chart_dir": "c"}).encode(
                    "utf-8"
                ),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 422)
        finally:
            server.shutdown()
            server.server_close()

    def test_inline_comment_resets_field_adjacency(self) -> None:
        from risk_classifier.go_template_audit import TemplateAuditError, audit_chart_templates

        cases = {
            "paren_release_isupgrade": (
                "{{ print (.Values)/*c*/.Release.IsUpgrade }}",
                ".Release",
            ),
            "paren_capabilities": (
                "{{ print (.Values)/*c*/.Capabilities.KubeVersion }}",
                ".Capabilities",
            ),
            "string_release_isupgrade": (
                '{{ printf "%s"/*c*/.Release.IsUpgrade }}',
                ".Release",
            ),
            "var_release_isupgrade": (
                "{{ $x := .Values }}{{ $x/*c*/.Release.IsUpgrade }}",
                ".Release",
            ),
            "root_dot_values": (
                "{{ ./*c*/.Values.foo }}",
                "dynamic root context",
            ),
            "dollar_values": (
                "{{ $/*c*/.Values.foo }}",
                "dynamic root context",
            ),
            "dollar_release_isupgrade": (
                "{{ print $/*c*/.Release.IsUpgrade }}",
                "dynamic root context",
            ),
            "paren_release_name_branch": (
                '{{ if eq (print (.Values)/*c*/.Release.Name) "x" }}y{{ end }}',
                ".Release",
            ),
        }
        for name, (tmpl, expected_fragment) in cases.items():
            chart = {f"templates/{name}.yaml": tmpl}
            with self.subTest(case=name):
                with self.assertRaises(hrs.RenderValidationError) as ctx_hrs:
                    hrs.scan_chart_templates_for_offline_directives(chart)
                with self.assertRaises(TemplateAuditError) as ctx_gta:
                    audit_chart_templates(chart)
                self.assertIsInstance(ctx_hrs.exception.__cause__, TemplateAuditError)
                self.assertEqual(str(ctx_hrs.exception), str(ctx_gta.exception))
                self.assertIn(expected_fragment, str(ctx_hrs.exception))

        # Control: a genuinely adjacent chain onto `.Values` (no comment) stays accepted.
        adjacent_chart = {"templates/adjacent.yaml": "{{ print (.Values).Release.IsUpgrade }}"}
        hrs.scan_chart_templates_for_offline_directives(adjacent_chart)
        audit_chart_templates(adjacent_chart)

    def test_go_template_audit_direct_import_modes(self) -> None:
        scripts_dir = Path(__file__).resolve().parent
        repo_root = scripts_dir.parents[2]
        server_path = scripts_dir / "helm_renderer_server.py"
        audit_src = scripts_dir / "risk_classifier" / "go_template_audit.py"
        init_src = scripts_dir / "risk_classifier" / "__init__.py"
        work_cwd = self.td / "cwd"
        work_cwd.mkdir()

        def _run(args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            proc = subprocess.run(
                [sys.executable, *args],
                cwd=str(work_cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"args={args}\nstdout={proc.stdout}\nstderr={proc.stderr}")
            return proc

        # 1. Isolated dir with helm_renderer_server.py + risk_classifier/{__init__,go_template_audit}.py
        # (no classifier.py or other broker-side modules): python3 -I, symlink, and synthetic dotted spec.
        iso_dir = self.td / "iso"
        iso_pkg = iso_dir / "risk_classifier"
        iso_pkg.mkdir(parents=True)
        iso_server = iso_dir / "helm_renderer_server.py"
        shutil.copy2(server_path, iso_server)
        shutil.copy2(audit_src, iso_pkg / "go_template_audit.py")
        shutil.copy2(init_src, iso_pkg / "__init__.py")
        iso_link = self.td / "helm_renderer_link.py"
        iso_link.symlink_to(iso_server)

        iso_check = (
            "import importlib.util, runpy, sys\n"
            "mode, target, iso_dir = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "if mode == 'runpy':\n"
            "    ns = runpy.run_path(target, run_name='__test_main__')\n"
            "    scan = ns['scan_chart_templates_for_offline_directives']\n"
            "    err_cls = ns['RenderValidationError']\n"
            "else:\n"
            "    spec = importlib.util.spec_from_file_location('synthetic_pkg.helm_renderer_server', target)\n"
            "    mod = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(mod)\n"
            "    scan = mod.scan_chart_templates_for_offline_directives\n"
            "    err_cls = mod.RenderValidationError\n"
            "assert 'risk_classifier' not in sys.modules, list(sys.modules)\n"
            "assert 'risk_classifier.classifier' not in sys.modules\n"
            "assert iso_dir not in sys.path, sys.path\n"
            "scan({'templates/ok.yaml': '{{ .Values.foo }}'})\n"
            "try:\n"
            "    scan({'templates/bad.yaml': '{{ print (.Values)/*c*/.Release.IsUpgrade }}'})\n"
            "except err_cls:\n"
            "    pass\n"
            "else:\n"
            "    raise AssertionError('expected RenderValidationError')\n"
        )
        for label, mode, target in (
            ("isolated_runpy", "runpy", iso_server),
            ("isolated_symlink_runpy", "runpy", iso_link),
            ("isolated_synthetic_dotted", "spec", iso_server),
            ("repo_tree_isolated_runpy", "runpy", server_path),
            ("repo_tree_synthetic_dotted", "spec", server_path),
        ):
            with self.subTest(case=label):
                parent_dir = str(target.resolve().parent)
                _run(["-I", "-c", iso_check, mode, str(target), parent_dir])

        # 2. Failed exec_module must not poison sys.modules.
        broken_dir = self.td / "broken"
        (broken_dir / "risk_classifier").mkdir(parents=True)
        broken_server = broken_dir / "helm_renderer_server.py"
        shutil.copy2(server_path, broken_server)
        (broken_dir / "risk_classifier" / "go_template_audit.py").write_text(
            "raise RuntimeError('boom')\n", encoding="utf-8"
        )
        broken_check = (
            "import runpy, sys\n"
            "try:\n"
            "    runpy.run_path(sys.argv[1], run_name='__test_main__')\n"
            "except RuntimeError as exc:\n"
            "    assert str(exc) == 'boom'\n"
            "else:\n"
            "    raise AssertionError('expected RuntimeError')\n"
            "assert 'risk_classifier.go_template_audit' not in sys.modules\n"
        )
        with self.subTest(case="failed_load_cleans_sys_modules"):
            _run(["-I", "-c", broken_check, str(broken_server)])

        # 3. TemplateAuditError identity across import orders and package imports.
        scripts_env = {**os.environ, "PYTHONPATH": str(scripts_dir)}
        repo_env = {**os.environ, "PYTHONPATH": str(repo_root)}
        order_cases = (
            (
                "hrs_then_from_import",
                scripts_env,
                "import sys, helm_renderer_server as hrs\n"
                "from risk_classifier.go_template_audit import TemplateAuditError\n"
                "assert hrs.TemplateAuditError is TemplateAuditError\n"
                "assert 'risk_classifier.classifier' not in sys.modules\n",
            ),
            (
                "hrs_then_import_as",
                scripts_env,
                "import helm_renderer_server as hrs\n"
                "import risk_classifier.go_template_audit as gta\n"
                "assert hrs.TemplateAuditError is gta.TemplateAuditError\n",
            ),
            (
                "hrs_then_bare_dotted_import",
                scripts_env,
                "import helm_renderer_server as hrs\n"
                "import risk_classifier.go_template_audit\n"
                "assert hrs.TemplateAuditError is risk_classifier.go_template_audit.TemplateAuditError\n",
            ),
            (
                "pkg_then_hrs_then_bare_dotted_import",
                scripts_env,
                "import risk_classifier, helm_renderer_server as hrs\n"
                "import risk_classifier.go_template_audit\n"
                "assert hrs.TemplateAuditError is risk_classifier.go_template_audit.TemplateAuditError\n",
            ),
            (
                "from_import_then_hrs",
                scripts_env,
                "from risk_classifier.go_template_audit import TemplateAuditError\n"
                "import helm_renderer_server as hrs\n"
                "assert hrs.TemplateAuditError is TemplateAuditError\n",
            ),
            (
                "package_import_no_eager_classifier",
                repo_env,
                f"import sys, agents.platform.scripts.helm_renderer_server as hrs\n"
                f"from risk_classifier.go_template_audit import TemplateAuditError\n"
                f"assert hrs.TemplateAuditError is TemplateAuditError\n"
                f"assert 'risk_classifier.classifier' not in sys.modules\n"
                f"assert {str(scripts_dir)!r} not in sys.path\n",
            ),
        )
        for label, env, snippet in order_cases:
            with self.subTest(case=label):
                _run(["-c", snippet], env=env)


class HelmClassifierEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.fake_helm = _write_fake_helm(self.td)
        self.server = hrs.make_server("127.0.0.1", 0, helm_bin=self.fake_helm, timeout_seconds=15.0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._td.cleanup()

    def _base_chart_files(self) -> dict[str, str]:
        return {
            "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
            "charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
            "charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
            "charts/web/values-prod.yaml": "env: prod\nnamespace: prod\nreplicas: 3\n",
            "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
        }

    def test_unset_renderer_url_leaves_values_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            old = os.environ.pop(HELM_RENDERER_URL_ENV, None)
            try:
                res, _ = classify_git_range(repo, base, head, disable_gitattributes=True)
            finally:
                if old is not None:
                    os.environ[HELM_RENDERER_URL_ENV] = old
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

    def test_overlay_values_dev_is_low_prod_is_medium_and_hostnetwork_is_critical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            dev_head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            refs: set[str] = set()
            res_dev, _ = classify_git_range(
                repo, base, dev_head, disable_gitattributes=True, helm_renderer_url=self.url, out_referenced_paths=refs
            )
            self.assertTrue(res_dev.supported, res_dev.reasons)
            self.assertEqual(res_dev.risk_level, RISK_LOW)
            self.assertEqual([f.path for f in res_dev.files], ["charts/web/values-dev.yaml"])
            self.assertIn("charts/web/templates/deployment.yaml", refs)

            _git(repo, "checkout", "-q", base)
            prod_head = _commit_changes(
                repo, {"charts/web/values-prod.yaml": "env: prod\nnamespace: prod\nreplicas: 5\n"}
            )
            res_prod, _ = classify_git_range(
                repo, base, prod_head, disable_gitattributes=True, helm_renderer_url=self.url
            )
            self.assertTrue(res_prod.supported, res_prod.reasons)
            self.assertEqual(res_prod.risk_level, RISK_MEDIUM)
            self.assertIn("PRODUCTION_ENVIRONMENT_ESCALATION", {r.code for r in res_prod.reasons})

            _git(repo, "checkout", "-q", base)
            crit_head = _commit_changes(
                repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\nhostNetwork: true\n"}
            )
            res_crit, _ = classify_git_range(
                repo, base, crit_head, disable_gitattributes=True, helm_renderer_url=self.url
            )
            self.assertTrue(res_crit.supported, res_crit.reasons)
            self.assertEqual(res_crit.risk_level, RISK_HIGH)
            self.assertIn("HOST_NAMESPACE_ACCESS", {r.code for r in res_crit.reasons})

    def test_template_edit_fans_out_to_prod_overlay_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo,
                {"charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL + "# FORCE_HOST_NET_WHEN_PROD\n"},
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            codes = {r.code for r in res.reasons}
            self.assertIn("HOST_NAMESPACE_ACCESS", codes)
            self.assertIn("PRODUCTION_ENVIRONMENT_ESCALATION", codes)
            self.assertEqual(
                {f.path for f in res.files},
                {"charts/web/Chart.yaml", "charts/web/values-dev.yaml", "charts/web/values-prod.yaml"},
            )

    def test_fail_closed_on_external_kustomize_stray_file_remote_dep_and_unreachable_renderer(self) -> None:
        # 1. External kustomization referencing the chart
        files_ext = dict(self._base_chart_files())
        files_ext["overlays/prod/kustomization.yaml"] = (
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
            "helmCharts:\n  - name: web\n    valuesFile: ../../charts/web/values-dev.yaml\n"
        )
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), files_ext)
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

        # 2. Stray non-chart file beside Chart.yaml is never swallowed
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo,
                {
                    "charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n",
                    "charts/web/stray.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n",
                },
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)

        # 3. Remote dependency in Chart.yaml fails closed
        files_dep = dict(self._base_chart_files())
        files_dep["charts/web/Chart.yaml"] += "dependencies:\n  - name: dep\n    repository: https://charts.example.com\n"
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), files_dep)
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)

        # 4. Leftover template syntax in renderer output fails closed
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nemitTemplate: true\n"}
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)

        # 5. Unreachable renderer fails closed
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            res, _ = classify_git_range(
                repo, base, head, disable_gitattributes=True, helm_renderer_url="http://127.0.0.1:1"
            )
            self.assertFalse(res.supported)

        # 6. .gitattributes export-ignore mismatch fails closed when disable_gitattributes=False
        files_attr = dict(self._base_chart_files())
        files_attr[".gitattributes"] = "charts/web/templates/deployment.yaml export-ignore\n"
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), files_attr)
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=False, helm_renderer_url=self.url)
            self.assertFalse(res.supported)

    @unittest.skipUnless(shutil.which("helm"), "helm binary required for real helm template test")
    def test_real_helm_template_end_to_end(self) -> None:
        server = hrs.make_server("127.0.0.1", 0, helm_bin="helm", timeout_seconds=10.0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                repo, base = _init_repo(Path(td), self._base_chart_files())
                head = _commit_changes(
                    repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"}
                )
                res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=url)
                self.assertTrue(res.supported, res.reasons)
                self.assertEqual(res.risk_level, RISK_LOW)
        finally:
            server.shutdown()
            server.server_close()


class HelmSecurityRegressionTests(unittest.TestCase):
    """Targeted regression tests covering Rule-50 adversarial review findings."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.fake_helm = _write_fake_helm(self.td)
        self.server = hrs.make_server(
            "127.0.0.1",
            0,
            helm_bin=self.fake_helm,
            timeout_seconds=5.0,
            request_read_timeout_seconds=2.0,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._td.cleanup()

    def _base_chart_files(self) -> dict[str, str]:
        return {
            "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
            "charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
            "charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
            "charts/web/values-prod.yaml": "env: prod\nnamespace: prod\nreplicas: 3\n",
            "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
        }

    def _raw_http(self, port: int, raw_request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
            sock.sendall(raw_request)
            sock.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)

    def test_server_tar_pax_sparse_non_utf8_trailing_slash_outside_and_collision(self) -> None:
        # 1. Disallowed PAX header key is rejected.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:", format=tarfile.PAX_FORMAT) as tf:
            data = b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
            info = tarfile.TarInfo(name="chart/Chart.yaml")
            info.size = len(data)
            info.pax_headers = {"SCHILY.xattr.user.evil": "1"}
            tf.addfile(info, io.BytesIO(data))
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(buf.getvalue(), chart_dir="chart", helm_bin=self.fake_helm)

        # 2. Safe git-archive style `comment` PAX header is allowed.
        buf_ok = io.BytesIO()
        with tarfile.open(fileobj=buf_ok, mode="w:", format=tarfile.PAX_FORMAT, pax_headers={"comment": "a" * 40}) as tf:
            data = b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
            info = tarfile.TarInfo(name="chart/Chart.yaml")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        self.assertIn("kind: Deployment", hrs.render_chart_archive(buf_ok.getvalue(), chart_dir="chart", helm_bin=self.fake_helm))

        # 3. Sparse tar member rejected.
        buf_sp = io.BytesIO()
        with tarfile.open(fileobj=buf_sp, mode="w:", format=tarfile.GNU_FORMAT) as tf:
            info = tarfile.TarInfo(name="chart/sparse.yaml")
            info.type = tarfile.GNUTYPE_SPARSE
            tf.addfile(info)
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(buf_sp.getvalue(), chart_dir="chart", helm_bin=self.fake_helm)

        # 4. Non-UTF-8 member name rejected.
        raw_tar = bytearray(_make_tar({"chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n"}))
        # Replace name bytes inside first 512-byte ustar header and recompute checksum.
        bad_name = b"chart/bad\xff.yaml"
        raw_tar[0 : len(bad_name)] = bad_name
        raw_tar[len(bad_name) : 100] = b"\x00" * (100 - len(bad_name))
        raw_tar[148:156] = b"        "
        chksum = sum(raw_tar[:512])
        raw_tar[148:156] = f"{chksum:06o}\x00 ".encode("ascii")
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(bytes(raw_tar), chart_dir="chart", helm_bin=self.fake_helm)

        # 5. Regular file ending with `/` rejected.
        buf_sl = io.BytesIO()
        with tarfile.open(fileobj=buf_sl, mode="w:") as tf:
            info = tarfile.TarInfo(name="chart/file/")
            info.type = tarfile.REGTYPE
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(buf_sl.getvalue(), chart_dir="chart", helm_bin=self.fake_helm)

        # 6. Member outside chart_dir rejected.
        outside_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "other/secret.yaml": b"x: 1\n",
            }
        )
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(outside_tar, chart_dir="chart", helm_bin=self.fake_helm)

        # 7. File/dir collision returns HTTP 422 (not 500).
        buf_col = io.BytesIO()
        with tarfile.open(fileobj=buf_col, mode="w:") as tf:
            f_info = tarfile.TarInfo(name="chart/sub")
            f_info.type = tarfile.REGTYPE
            f_info.size = 1
            tf.addfile(f_info, io.BytesIO(b"x"))
            d_info = tarfile.TarInfo(name="chart/sub/")
            d_info.type = tarfile.DIRTYPE
            tf.addfile(d_info)
        req = urllib.request.Request(
            f"{self.url}/v1/render",
            data=json.dumps(
                {"archive_b64": base64.b64encode(buf_col.getvalue()).decode("ascii"), "chart_dir": "chart"}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 422)

    def test_server_strict_yaml_chart_validation_and_directives(self) -> None:
        bad_charts: list[tuple[str, dict[str, bytes]]] = [
            (
                "yaml_alias_bomb",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"a: &a [x, x]\nb: &b [*a, *a]\n"
                    )
                },
            ),
            (
                "yaml_merge_key",
                {"chart/Chart.yaml": b"apiVersion: v2\nname: app\n<<: {version: 0.1.0}\n"},
            ),
            (
                "duplicate_key",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"dependencies:\n  - name: evil\n    repository: https://example.com\n"
                        b"dependencies: []\n"
                    )
                },
            ),
            (
                "casefolded_duplicate_key",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"Dependencies: []\ndependencies: []\n"
                    )
                },
            ),
            (
                "capitalized_remote_dep",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"Dependencies:\n  - Name: evil\n    Repository: https://example.com\n"
                    )
                },
            ),
            (
                "falsy_nonstring_repository",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"dependencies:\n  - name: sub\n    repository: false\n"
                    ),
                    "chart/charts/sub/Chart.yaml": b"apiVersion: v2\nname: sub\nversion: 0.1.0\n",
                },
            ),
            (
                "dep_condition_gate",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"dependencies:\n  - name: sub\n    condition: sub.enabled\n"
                    ),
                    "chart/charts/sub/Chart.yaml": b"apiVersion: v2\nname: sub\nversion: 0.1.0\n",
                },
            ),
            (
                "dep_tags_gate",
                {
                    "chart/Chart.yaml": (
                        b"apiVersion: v2\nname: app\nversion: 0.1.0\n"
                        b"dependencies:\n  - name: sub\n    tags: [extra]\n"
                    ),
                    "chart/charts/sub/Chart.yaml": b"apiVersion: v2\nname: sub\nversion: 0.1.0\n",
                },
            ),
            (
                "nested_subchart_remote_dep",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/charts/sub/Chart.yaml": (
                        b"apiVersion: v2\nname: sub\nversion: 0.1.0\n"
                        b"dependencies:\n  - name: ext\n    repository: https://example.com\n"
                    ),
                },
            ),
            (
                "requirements_yaml",
                {
                    "chart/Chart.yaml": b"apiVersion: v1\nname: app\nversion: 0.1.0\n",
                    "chart/requirements.yaml": b"dependencies:\n  - name: ext\n    repository: https://example.com\n",
                },
            ),
            (
                "chart_lock",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/Chart.lock": b"dependencies: []\n",
                },
            ),
            (
                "helmignore",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/.helmignore": b"templates/x.yaml\n",
                },
            ),
            (
                "subchart_crds",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/charts/sub/Chart.yaml": b"apiVersion: v2\nname: sub\nversion: 0.1.0\n",
                    "chart/charts/sub/crds/foo.yaml": b"apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\n",
                },
            ),
            (
                "lookup_directive",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if (lookup \"v1\" \"Namespace\" \"\" \"kube-system\") }}x{{- end }}\n",
                },
            ),
            (
                "capabilities_directive",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if .Capabilities.APIVersions.Has \"foo/v1\" }}x{{- end }}\n",
                },
            ),
            (
                "release_is_upgrade",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if .Release.IsUpgrade }}x{{- end }}\n",
                },
            ),
            (
                "release_namespace_conditional",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if eq .Release.Namespace \"prod\" }}x{{- end }}\n",
                },
            ),
            (
                "release_var_assignment_conditional",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- $ns := .Release.Namespace }}{{- if eq $ns \"prod\" }}x{{- end }}\n",
                },
            ),
            (
                "comment_breakout_lookup",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{/* ok */ lookup \"v1\" \"Namespace\" \"\" \"default\" }}\n",
                },
            ),
            (
                "quoted_close_braces_bypass",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if and (ne \"}}\" \"\") (eq .Release.Namespace \"prod\") }}x{{- end }}\n",
                },
            ),
            (
                "backtick_close_braces_bypass",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- if and (ne `}}` ``) .Release.IsUpgrade }}x{{- end }}\n",
                },
            ),
            (
                "dynamic_root_index_var",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- $k := printf \"%s%s\" \"Cap\" \"abilities\" -}}{{- $c := index . $k -}}\n",
                },
            ),
            (
                "dynamic_root_alias",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{- $root := . -}}\n",
                },
            ),
            (
                "tpl_directive",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/d.yaml": b"{{ tpl .Values.extra . }}\n",
                },
            ),
            (
                "non_template_suffix_txt_helper",
                {
                    "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                    "chart/templates/_helpers.txt": b"{{- define \"x\" -}}{{- if .Release.IsUpgrade }}y{{- end -}}{{- end -}}\n",
                },
            ),
        ]
        for label, entries in bad_charts:
            with self.subTest(case=label):
                with self.assertRaises(hrs.RenderValidationError):
                    hrs.render_chart_archive(_make_tar(entries), chart_dir="chart", helm_bin=self.fake_helm)

        # Direct {{ .Release.Name }} interpolation and pure Go template comment remain allowed.
        ok_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/templates/d.yaml": b"{{/* comment mentioning lookup */}}\nname: {{ .Release.Name }}\n",
            }
        )
        self.assertIn("kind: Deployment", hrs.render_chart_archive(ok_tar, chart_dir="chart", helm_bin=self.fake_helm))

    def test_server_newline_timeout_falsy_fields_grandchild_and_symlink_redaction(self) -> None:
        ok_tar = _make_tar({"chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n"})
        # Trailing newline smuggling in release_name / namespace rejected.
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(ok_tar, chart_dir="chart", release_name="release\n", helm_bin=self.fake_helm)
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(ok_tar, chart_dir="chart", namespace="default\n", helm_bin=self.fake_helm)
        # Non-finite / non-positive / oversized timeouts rejected.
        for bad_to in (float("nan"), float("inf"), 0.0, -1.0, hrs.MAX_TIMEOUT_SECONDS + 1.0):
            with self.assertRaises(hrs.RenderValidationError):
                hrs.render_chart_archive(ok_tar, chart_dir="chart", helm_bin=self.fake_helm, timeout_seconds=bad_to)

        # Surviving background grandchild is killed on clean exit 0.
        pid_file = self.td / "grandchild.pid"
        gc_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": f"spawnGrandchildFile: {pid_file}\n".encode("utf-8"),
            }
        )
        rendered = hrs.render_chart_archive(gc_tar, chart_dir="chart", helm_bin=self.fake_helm)
        self.assertIn("kind: Deployment", rendered)
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(gc_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, f"background grandchild {gc_pid} survived clean helm exit")

        # Symlinked tmp_root redacts resolved path and strips control characters from stderr.
        real_tmp = self.td / "real-secret-tmp"
        real_tmp.mkdir()
        link_tmp = self.td / "link-tmp"
        link_tmp.symlink_to(real_tmp)
        ctrl_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": b"failRenderWithCtrl: true\n",
            }
        )
        with self.assertRaises(hrs.RenderValidationError) as ctx:
            hrs.render_chart_archive(ctrl_tar, chart_dir="chart", helm_bin=self.fake_helm, tmp_root=str(link_tmp))
        msg = str(ctx.exception)
        self.assertNotIn("real-secret-tmp", msg)
        self.assertNotIn("\x1b", msg)
        self.assertNotIn("\x07", msg)
        self.assertIn("<tmpdir>", msg)

        # Falsy wrong-type JSON fields return 422 instead of silently coercing.
        b64 = base64.b64encode(ok_tar).decode("ascii")
        for bad_body in (
            {"archive_b64": b64, "chart_dir": "chart", "values_files": False},
            {"archive_b64": b64, "chart_dir": "chart", "release_name": ""},
            {"archive_b64": b64, "chart_dir": "chart", "namespace": 0},
            {"archive_b64": b64, "chart_dir": None},
        ):
            with self.subTest(body=bad_body):
                req = urllib.request.Request(
                    f"{self.url}/v1/render",
                    data=json.dumps(bad_body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as hctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(hctx.exception.code, 422)

    def test_server_http_hardening_slow_client_and_503_saturation(self) -> None:
        port = self.server.server_port
        # Connection: close on GET /healthz
        resp_get = self._raw_http(port, b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
        self.assertIn(b"200 OK", resp_get)
        self.assertIn(b"Connection: close", resp_get)

        # Transfer-Encoding rejected with 400
        resp_te = self._raw_http(
            port,
            b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        )
        self.assertIn(b"400 ", resp_te)

        # Missing Content-Length -> 411
        resp_no_cl = self._raw_http(port, b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\n\r\n")
        self.assertIn(b"411 ", resp_no_cl)

        # Content-Length: 0 -> 400 (not 413)
        resp_zero = self._raw_http(
            port, b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n"
        )
        self.assertIn(b"400 ", resp_zero)

        # Unicode superscript digit Content-Length -> 400 (not crash)
        resp_uni = self._raw_http(
            port,
            "POST /v1/render HTTP/1.1\r\nHost: localhost\r\nContent-Length: ²\r\n\r\n{}".encode("latin-1"),
        )
        self.assertIn(b"400 ", resp_uni)

        # Duplicate Content-Length -> 400
        resp_dup = self._raw_http(
            port,
            b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
        )
        self.assertIn(b"400 ", resp_dup)

        # Truncated body -> 400
        resp_trunc = self._raw_http(
            port,
            b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n{}",
        )
        self.assertIn(b"400 ", resp_trunc)

        # Slow stalled client does NOT acquire render_gate (max_concurrent=1 still serves valid requests).
        srv1 = hrs.make_server(
            "127.0.0.1",
            0,
            helm_bin=self.fake_helm,
            timeout_seconds=5.0,
            request_read_timeout_seconds=0.8,
            max_concurrent=1,
        )
        t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
        t1.start()
        try:
            stalled = socket.create_connection(("127.0.0.1", srv1.server_port), timeout=3.0)
            try:
                stalled.sendall(b"POST /v1/render HTTP/1.1\r\nHost: localhost\r\nContent-Length: 200\r\n\r\n{")
                time.sleep(0.05)
                ok_tar = _make_tar({"chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n"})
                body = json.dumps(
                    {"archive_b64": base64.b64encode(ok_tar).decode("ascii"), "chart_dir": "chart"}
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv1.server_port}/v1/render",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.0) as ok_resp:
                    self.assertEqual(ok_resp.status, 200)
            finally:
                stalled.close()
        finally:
            srv1.shutdown()
            srv1.server_close()

        # Concurrency saturation during active render returns 503.
        srv2 = hrs.make_server(
            "127.0.0.1",
            0,
            helm_bin=self.fake_helm,
            timeout_seconds=_HOLD_SERVER_TIMEOUT_SECONDS,
            request_read_timeout_seconds=_HOLD_READ_TIMEOUT_SECONDS,
            max_concurrent=1,
        )
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t2.start()
        hold_entered_file = self.td / "hold.entered"
        hold_release_file = self.td / "hold.release"
        hold_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n",
                "chart/values.yaml": (
                    f"holdEnteredFile: {json.dumps(str(hold_entered_file))}\n"
                    f"holdReleaseFile: {json.dumps(str(hold_release_file))}\n"
                ).encode("utf-8"),
            }
        )
        hold_body = json.dumps(
            {"archive_b64": base64.b64encode(hold_tar).decode("ascii"), "chart_dir": "chart"}
        ).encode("utf-8")
        holder_status: list[int] = []

        def _hold() -> None:
            r = urllib.request.Request(
                f"http://127.0.0.1:{srv2.server_port}/v1/render",
                data=hold_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(r, timeout=_HOLD_JOIN_TIMEOUT_SECONDS) as resp:
                holder_status.append(resp.status)

        ht = threading.Thread(target=_hold, daemon=True)
        try:
            ht.start()
            try:
                wait_deadline = time.monotonic() + _HOLD_ENTER_TIMEOUT_SECONDS
                while not hold_entered_file.is_file() and ht.is_alive() and time.monotonic() < wait_deadline:
                    time.sleep(_HOLD_POLL_INTERVAL_SECONDS)
                self.assertTrue(hold_entered_file.is_file(), "holder render did not enter fake-helm before timeout")
                r2 = urllib.request.Request(
                    f"http://127.0.0.1:{srv2.server_port}/v1/render",
                    data=hold_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx503:
                    urllib.request.urlopen(r2, timeout=_HOLD_READ_TIMEOUT_SECONDS)
                self.assertEqual(ctx503.exception.code, 503)
            finally:
                hold_release_file.write_text("1", encoding="utf-8")
            ht.join(timeout=_HOLD_JOIN_TIMEOUT_SECONDS)
            self.assertFalse(ht.is_alive(), "holder render thread did not finish after release")
            self.assertEqual(holder_status, [200])

            # Back-to-back renders on a single-slot server succeed because the slot
            # is released before sending the HTTP response.
            ok_tar = _make_tar({"chart/Chart.yaml": b"apiVersion: v2\nname: app\nversion: 0.1.0\n"})
            seq_body = json.dumps(
                {"archive_b64": base64.b64encode(ok_tar).decode("ascii"), "chart_dir": "chart"}
            ).encode("utf-8")
            for _ in range(_SEQUENTIAL_RENDER_COUNT):
                seq_req = urllib.request.Request(
                    f"http://127.0.0.1:{srv2.server_port}/v1/render",
                    data=seq_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(seq_req, timeout=_HOLD_READ_TIMEOUT_SECONDS) as seq_resp:
                    self.assertEqual(seq_resp.status, 200)
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_client_url_validation_ignores_proxy_refuses_redirects_and_handles_bad_status(self) -> None:
        # Empty userinfo & embedded CR/LF/TAB rejected.
        for bad_url in (
            "http://:@127.0.0.1:8091",
            "http://user@127.0.0.1:8091",
            "http://127.0.0.1:8091/a\r\nb",
            "http://127.0.0.1:8091/\tpath",
            "http://127.0.0.1:8091?x=1",
            "ftp://127.0.0.1:8091",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(Exception):
                    _validate_renderer_url(bad_url)

        # Ambient HTTP_PROXY / HTTPS_PROXY is ignored by the private opener.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)

        # HTTP 307 redirect is refused and target is never contacted.
        target_hits: list[str] = []

        class _TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        target_srv = HTTPServer(("127.0.0.1", 0), _TargetHandler)
        t_thread = threading.Thread(target=target_srv.serve_forever, daemon=True)
        t_thread.start()

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{target_srv.server_port}/steal")
                self.end_headers()

        redir_srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        r_thread = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        r_thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                repo, base = _init_repo(Path(td), self._base_chart_files())
                head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
                res, _ = classify_git_range(
                    repo,
                    base,
                    head,
                    disable_gitattributes=True,
                    helm_renderer_url=f"http://127.0.0.1:{redir_srv.server_port}",
                )
            self.assertFalse(res.supported)
            self.assertEqual(target_hits, [])
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

        # Malformed HTTP status line (`http.client.BadStatusLine`) fails closed without raising.
        bad_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        bad_sock.bind(("127.0.0.1", 0))
        bad_sock.listen(4)
        bad_port = bad_sock.getsockname()[1]
        stop_evt = threading.Event()

        def _serve_garbage() -> None:
            bad_sock.settimeout(0.2)
            while not stop_evt.is_set():
                try:
                    conn, _ = bad_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(0.5)
                    try:
                        conn.recv(4096)
                    except OSError:
                        pass
                    conn.sendall(b"NOT_HTTP_AT_ALL\r\n\r\n")

        gt = threading.Thread(target=_serve_garbage, daemon=True)
        gt.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                repo, base = _init_repo(Path(td), self._base_chart_files())
                head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
                res, _ = classify_git_range(
                    repo, base, head, disable_gitattributes=True, helm_renderer_url=f"http://127.0.0.1:{bad_port}"
                )
            self.assertFalse(res.supported)
        finally:
            stop_evt.set()
            bad_sock.close()
            gt.join(timeout=2.0)

    def test_unrendered_artifacts_subcharts_overlays_and_typechange_fail_closed(self) -> None:
        artifact_cases: list[tuple[str, dict[str, str], dict[str, str | None]]] = [
            ("chart_lock", {}, {"charts/web/Chart.lock": "dependencies: []\n"}),
            ("values_yml", {}, {"charts/web/values.yml": "hostNetwork: true\n"}),
            ("values_upper", {}, {"charts/web/VALUES.YAML": "hostNetwork: true\n"}),
            ("chart_upper", {}, {"charts/web/CHART.YAML": "apiVersion: v2\n"}),
            ("values_schema_json", {}, {"charts/web/values.schema.json": "{}\n"}),
            ("helmignore", {}, {"charts/web/.helmignore": "templates/deployment.yaml\n"}),
            ("notes_txt", {}, {"charts/web/templates/NOTES.txt": "visit http://example.com\n"}),
            ("unused_sh_in_templates", {}, {"charts/web/templates/_unused.sh": "echo hi\n"}),
            ("subdir_overlay_values", {"charts/web/values/eu-west.yaml": "hostNetwork: true\n"}, {"charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL + "# touch\n"}),
            ("non_matching_top_yaml", {"charts/web/eu-west.yaml": "hostNetwork: true\n"}, {"charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL + "# touch\n"}),
            ("values_json", {"charts/web/values.json": "{\"hostNetwork\": true}\n"}, {"charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL + "# touch\n"}),
            (
                "subchart_crds",
                {"charts/web/charts/sub/Chart.yaml": "apiVersion: v2\nname: sub\nversion: 0.1.0\n"},
                {"charts/web/charts/sub/crds/x.yaml": "apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\n"},
            ),
            (
                "subchart_script",
                {"charts/web/charts/sub/Chart.yaml": "apiVersion: v2\nname: sub\nversion: 0.1.0\n"},
                {"charts/web/charts/sub/pwn.sh": "echo pwn\n"},
            ),
            (
                "subchart_overlay_values",
                {"charts/web/charts/sub/Chart.yaml": "apiVersion: v2\nname: sub\nversion: 0.1.0\n"},
                {"charts/web/charts/sub/values-canary.yaml": "hostNetwork: true\n"},
            ),
            (
                "capitalized_dependencies",
                {},
                {
                    "charts/web/Chart.yaml": (
                        "apiVersion: v2\nname: web\nversion: 0.1.0\n"
                        "Dependencies:\n  - Name: evil\n    Repository: https://example.com\n"
                    )
                },
            ),
            (
                "nested_subchart_remote_dep",
                {"charts/web/charts/sub/Chart.yaml": "apiVersion: v2\nname: sub\nversion: 0.1.0\n"},
                {
                    "charts/web/charts/sub/Chart.yaml": (
                        "apiVersion: v2\nname: sub\nversion: 0.1.0\n"
                        "dependencies:\n  - name: ext\n    repository: https://example.com\n"
                    )
                },
            ),
            (
                "requirements_yaml",
                {},
                {"charts/web/requirements.yaml": "dependencies:\n  - name: ext\n    repository: https://example.com\n"},
            ),
            (
                "client_quoted_close_braces_bypass",
                {
                    "charts/web/templates/deployment.yaml": (
                        _REAL_HELM_DEPLOYMENT_TMPL
                        + "{{- if and (ne \"}}\" \"\") (eq .Release.Namespace \"prod\") }}\n{{- end }}\n"
                    )
                },
                {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
            ),
            (
                "client_dynamic_root_index_var",
                {
                    "charts/web/templates/deployment.yaml": (
                        _REAL_HELM_DEPLOYMENT_TMPL
                        + "{{- $k := printf \"%s%s\" \"Cap\" \"abilities\" -}}{{- $c := index . $k -}}\n"
                    )
                },
                {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
            ),
            (
                "client_tpl_directive",
                {
                    "charts/web/templates/deployment.yaml": (
                        _REAL_HELM_DEPLOYMENT_TMPL + "{{ tpl .Values.extra . }}\n"
                    )
                },
                {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
            ),
            (
                "client_untouched_txt_template_helper",
                {
                    "charts/web/templates/_helpers.txt": (
                        "{{- define \"chart.spec\" -}}{{- if .Release.IsUpgrade }}hostNetwork: true{{- end -}}{{- end -}}\n"
                    )
                },
                {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
            ),
        ]
        for label, extra_base, updates in artifact_cases:
            with self.subTest(case=label):
                files = dict(self._base_chart_files())
                files.update(extra_base)
                with tempfile.TemporaryDirectory() as td:
                    repo, base = _init_repo(Path(td), files)
                    head = _commit_changes(repo, updates)
                    res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
                self.assertFalse(res.supported, f"{label} unexpectedly passed as supported: {res.reasons}")

        # File-to-directory typechange: replacing standalone file `charts/web` with `charts/web/Chart.yaml`.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), {"charts/web": "#!/bin/sh\necho old\n"})
            (repo / "charts" / "web").unlink()
            head = _commit_changes(repo, self._base_chart_files())
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertIn("charts/web", {f.path for f in res.files})

    def test_external_consumers_kustomize_default_home_argocd_flux_helmfile_and_percent_encoding(self) -> None:
        consumer_cases: list[tuple[str, dict[str, str]]] = [
            (
                "kustomize_default_chart_home",
                {
                    "kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                        "helmCharts:\n  - name: web\n"
                    )
                },
            ),
            (
                "requirements_yaml_local_ref",
                {
                    "other/requirements.yaml": (
                        "dependencies:\n  - name: web\n    repository: file://../charts/web\n"
                    )
                },
            ),
            (
                "percent_encoded_file_url",
                {
                    "other/Chart.yaml": (
                        "apiVersion: v2\nname: other\nversion: 0.1.0\n"
                        "dependencies:\n  - name: web\n    repository: file://../charts/%77eb\n"
                    )
                },
            ),
            (
                "argocd_application",
                {
                    "argocd/prod-web.yaml": (
                        "apiVersion: argoproj.io/v1alpha1\nkind: Application\n"
                        "metadata:\n  name: prod-web\n"
                        "spec:\n  source:\n    path: charts/web\n"
                    )
                },
            ),
            (
                "flux_helmrelease",
                {
                    "flux/web.yaml": (
                        "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\n"
                        "metadata:\n  name: web\n"
                        "spec:\n  chart:\n    spec:\n      chart: ./charts/web\n"
                    )
                },
            ),
            (
                "helmfile_gotmpl",
                {"helmfile.yaml.gotmpl": "releases:\n  - name: web\n    chart: {{ .Values.dir }}\n"},
            ),
        ]
        for label, extra in consumer_cases:
            with self.subTest(case=label):
                files = dict(self._base_chart_files())
                files.update(extra)
                with tempfile.TemporaryDirectory() as td:
                    repo, base = _init_repo(Path(td), files)
                    head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
                    res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
                self.assertFalse(res.supported, f"{label} consumer was not detected")

    def test_chart_delete_and_add_never_swallow_leftover_or_preexisting_files(self) -> None:
        # Delete Chart.yaml while adding a leftover RBAC template -> must NOT swallow RBAC file.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo,
                {
                    "charts/web/Chart.yaml": None,
                    "charts/web/templates/rbac.yaml": (
                        "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\n"
                        "metadata:\n  name: admin-bind\n"
                        "roleRef:\n  apiGroup: rbac.authorization.k8s.io\n  kind: ClusterRole\n  name: cluster-admin\n"
                        "subjects:\n  - kind: ServiceAccount\n    name: default\n    namespace: dev\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertIn("charts/web/templates/rbac.yaml", {f.path for f in res.files})

        # Add Chart.yaml while deleting a pre-existing PVC file -> must NOT swallow deletion.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(
                Path(td),
                {
                    "charts/web/templates/pvc.yaml": (
                        "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n  name: data\n  namespace: dev\n"
                    )
                },
            )
            updates: dict[str, str | None] = dict(self._base_chart_files())
            updates["charts/web/templates/pvc.yaml"] = None
            head = _commit_changes(repo, updates)
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertIn("charts/web/templates/pvc.yaml", {f.path for f in res.files})

    def test_text_mode_git_runner_binary_asset_and_length_preserving_export_subst(self) -> None:
        # 1. Text-mode git runner (`errors="replace"`) works on a chart containing non-UTF-8 `icon.png`.
        def _text_git_runner(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
            proc = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, check=check)
            return subprocess.CompletedProcess(
                proc.args,
                proc.returncode,
                stdout=proc.stdout.decode("utf-8", errors="replace"),
                stderr=proc.stderr.decode("utf-8", errors="replace"),
            )

        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            (repo / "charts" / "web" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\xfd")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "add binary icon")
            base_bin = _git(repo, "rev-parse", "HEAD")
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            res, _ = classify_git_range(
                repo, base_bin, head, git=_text_git_runner, disable_gitattributes=True, helm_renderer_url=self.url
            )
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)

        # 2. Length-preserving export-subst (`$Format:%s$` == 11 bytes, subject `12345678901` == 11 bytes).
        with tempfile.TemporaryDirectory() as td:
            files = dict(self._base_chart_files())
            files[".gitattributes"] = "charts/web/values.yaml export-subst\n"
            files["charts/web/values.yaml"] += "# $Format:%s$\n"
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            for rel, content in files.items():
                p = repo / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "12345678901")
            base_sub = _git(repo, "rev-parse", "HEAD")
            (repo / "charts" / "web" / "values-dev.yaml").write_text(
                "env: dev\nnamespace: dev\nreplicas: 4\n", encoding="utf-8"
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "abcdefghijk")
            head_sub = _git(repo, "rev-parse", "HEAD")
            res, _ = classify_git_range(
                repo, base_sub, head_sub, disable_gitattributes=False, helm_renderer_url=self.url
            )
            self.assertFalse(res.supported)

    def test_anti_masking_secret_hook_duplicate_gvknn_and_rendered_json_doc_paths(self) -> None:
        # 1. Anti-masking: hostNetwork: true + `${HARMLESS}` keeps RISK_HIGH and supported=False.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nemitHostNetAndTemplate: true\n"}
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_HIGH)
            codes = {r.code for r in res.reasons}
            self.assertIn("HOST_NAMESPACE_ACCESS", codes)
            self.assertIn("UNRENDERED_TEMPLATE", codes)

        # 2. Rendered Secret + helm.sh/hook Job with hostPID are both classified (never skipped).
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(
                repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nemitSecretAndHook: true\n"}
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_HIGH)
            codes = {r.code for r in res.reasons}
            self.assertIn("HOST_NAMESPACE_ACCESS", codes)

        # 3. Cross-file duplicate GVKNN between rendered chart and standalone manifest is detected.
        standalone = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: dev\n"
            "spec:\n  replicas: 2\n  selector:\n    matchLabels:\n      app: web\n"
            "  template:\n    metadata:\n      labels:\n        app: web\n"
            "    spec:\n      containers:\n        - name: web\n          image: gcr.io/example/web:1.0.0\n"
        )
        files_dup = {
            "apps/web/chart/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
            "apps/web/chart/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\n",
            "apps/web/chart/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
            "apps/web/chart/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
            "apps/web/standalone.yaml": standalone,
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), files_dup)
            head = _commit_changes(
                repo,
                {
                    "apps/web/chart/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 3\n",
                    "apps/web/standalone.yaml": standalone.replace("replicas: 2", "replicas: 3"),
                },
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported)
            self.assertIn("DUPLICATE_RESOURCE_IDENTITY", {r.code for r in res.reasons})

        # 4. Direct classify_changes with rendered=True on `.json` and `.md` paths parses as YAML.
        yaml_b = standalone.encode("utf-8")
        yaml_a = standalone.replace("replicas: 2", "replicas: 4").encode("utf-8")
        res_json = classify_changes(
            [FileChange(path="apps/web/out.json", change_type="modified", before=yaml_b, after=yaml_a, rendered=True)]
        )
        self.assertTrue(res_json.supported, res_json.reasons)
        self.assertEqual(res_json.risk_level, RISK_LOW)
        res_md = classify_changes(
            [
                FileChange(
                    path="docs/notes.md",
                    change_type="modified",
                    before=yaml_b,
                    after=yaml_a.replace(b"containers:", b"hostNetwork: true\n      containers:"),
                    rendered=True,
                )
            ]
        )
        self.assertEqual(res_md.risk_level, RISK_HIGH)
        self.assertNotIn("DOCUMENTATION_ONLY", {r.code for r in res_md.reasons})

    def test_env_var_requires_out_referenced_paths_and_records_stale_base_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            head = _commit_changes(repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"})
            with mock.patch.dict(os.environ, {HELM_RENDERER_URL_ENV: self.url}):
                # Omitting out_referenced_paths stays fail-closed when relying on env var.
                res_no_refs, _ = classify_git_range(repo, base, head, disable_gitattributes=True)
                self.assertFalse(res_no_refs.supported)
                # Supplying out_referenced_paths enables rendering and records chart_dir + .gitattributes.
                refs: set[str] = set()
                res_with_refs, _ = classify_git_range(
                    repo, base, head, disable_gitattributes=True, out_referenced_paths=refs
                )
                self.assertTrue(res_with_refs.supported, res_with_refs.reasons)
                self.assertIn("charts/web", refs)
                self.assertIn(".gitattributes", refs)
                self.assertIn("charts/web/templates/deployment.yaml", refs)


class HelmBrokerStaleBaseTests(unittest.TestCase):
    """Integration test verifying `vcs_broker` stale-base detection for rendered Helm charts."""

    def test_stale_base_catches_template_edit_new_overlay_and_new_argocd_consumer(self) -> None:
        import test_risk_classifier_broker as trcb
        import vcs_broker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_helm = _write_fake_helm(td_path)
            srv = hrs.make_server("127.0.0.1", 0, helm_bin=fake_helm, timeout_seconds=5.0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{srv.server_port}"
            try:
                harness = trcb.RiskBrokerIntegrationTests("test_stale_base_same_file_modification_withholds_automerge")
                harness.setUp()
                try:
                    chart_files = {
                        "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
                        "charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
                        "charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
                        "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
                    }
                    for rel, content in chart_files.items():
                        p = harness.work / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(content, encoding="utf-8")
                    _git(harness.work, "add", "-A")
                    _git(harness.work, "commit", "-q", "-m", "add helm chart")
                    _git(harness.work, "push", "-q", "origin", "main")
                    base_main = _git(harness.work, "rev-parse", "HEAD")

                    pr_sha = harness._push_branch(
                        "platform-agent/helm-dev-bump",
                        {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
                    )
                    harness.forge.proposals[901] = {
                        "number": 901,
                        "state": "open",
                        "author": "kube-agents-bot",
                        "source": "platform-agent/helm-dev-bump",
                        "sourceRepo": "acme/infra",
                        "sourceRevision": pr_sha,
                        "target": "main",
                        "labels": [],
                    }

                    def _check_with_main_update(rel: str, content: str, *, expect_stale: bool) -> None:
                        _git(harness.work, "checkout", "-q", "main")
                        _git(harness.work, "reset", "--hard", "-q", base_main)
                        p = harness.work / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(content, encoding="utf-8")
                        _git(harness.work, "add", "-A")
                        _git(harness.work, "commit", "-q", "-m", f"advance {rel}")
                        _git(harness.work, "push", "-q", "--force", "origin", "main")
                        harness.forge.proposals[901]["labels"] = []
                        broker = harness._make_broker(switch="on")
                        with (
                            mock.patch.dict(os.environ, {HELM_RENDERER_URL_ENV: url}),
                            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
                        ):
                            res = harness._risk_label(broker, 901)
                        self.assertEqual(res["risk_level"], "low", res)
                        self.assertEqual(res["stale_base"], expect_stale, (rel, res))

                    # Unrelated non-YAML edit on main -> NOT stale.
                    _check_with_main_update("notes/unrelated.txt", "hello\n", expect_stale=False)
                    # Unrelated YAML edit on main with pre-existing .gitattributes export-ignore -> NOT stale.
                    _git(harness.work, "checkout", "-q", "main")
                    _git(harness.work, "reset", "--hard", "-q", base_main)
                    (harness.work / ".gitattributes").write_text("other/config.yaml export-ignore\n", encoding="utf-8")
                    _git(harness.work, "add", ".gitattributes")
                    _git(harness.work, "commit", "-q", "-m", "commit export-ignore on base")
                    _git(harness.work, "push", "-q", "--force", "origin", "main")
                    base_with_attrs = _git(harness.work, "rev-parse", "HEAD")
                    pr_sha2 = harness._push_branch(
                        "platform-agent/helm-dev-bump-attrs",
                        {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 5\n"},
                    )
                    harness.forge.proposals[902] = {
                        "number": 902,
                        "state": "open",
                        "author": "kube-agents-bot",
                        "source": "platform-agent/helm-dev-bump-attrs",
                        "sourceRepo": "acme/infra",
                        "sourceRevision": pr_sha2,
                        "target": "main",
                        "labels": [],
                    }
                    _git(harness.work, "checkout", "-q", "main")
                    _git(harness.work, "reset", "--hard", "-q", base_with_attrs)
                    (harness.work / "other").mkdir(parents=True, exist_ok=True)
                    (harness.work / "other" / "config.yaml").write_text(
                        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: unrelated\n", encoding="utf-8"
                    )
                    _git(harness.work, "add", "other/config.yaml")
                    _git(harness.work, "commit", "-q", "-m", "unrelated yaml under export-ignore")
                    _git(harness.work, "push", "-q", "--force", "origin", "main")
                    broker_attrs = harness._make_broker(switch="on")
                    with (
                        mock.patch.dict(os.environ, {HELM_RENDERER_URL_ENV: url}),
                        mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
                    ):
                        res_attrs = harness._risk_label(broker_attrs, 902)
                    self.assertEqual(res_attrs["risk_level"], "low", res_attrs)
                    self.assertFalse(res_attrs["stale_base"], res_attrs)

                    # Advancing chart template on main -> STALE.
                    _check_with_main_update(
                        "charts/web/templates/deployment.yaml",
                        _REAL_HELM_DEPLOYMENT_TMPL + "# FORCE_HOST_NET_WHEN_PROD\n",
                        expect_stale=True,
                    )
                    # Adding brand-new values-prod.yaml inside chart_dir on main -> STALE.
                    _check_with_main_update(
                        "charts/web/values-prod.yaml",
                        "env: prod\nnamespace: prod\nreplicas: 3\n",
                        expect_stale=True,
                    )
                    # Adding brand-new Argo CD Application consumer on main -> STALE.
                    _check_with_main_update(
                        "argocd/prod-web.yaml",
                        "apiVersion: argoproj.io/v1alpha1\nkind: Application\nspec:\n  source:\n    path: charts/web\n",
                        expect_stale=True,
                    )
                finally:
                    harness.tearDown()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_kustomize_only_passthrough_not_stale_and_root_chart_full_tree_staleness(self) -> None:
        """Verify Kustomize-only PRs stay unaffected when Helm is off, and root charts trigger full-tree staleness."""
        import test_risk_classifier_broker as trcb
        import vcs_broker

        # 1. Kustomize-only PR with KUBEAGENTS_HELM_RENDERER_URL unset: advancing main with an
        # unrelated kustomization.yaml or a ConfigMap mentioning "Application" must NOT be stale_base.
        harness = trcb.RiskBrokerIntegrationTests("test_stale_base_same_file_modification_withholds_automerge")
        harness.setUp()
        try:
            kust_files = {
                "apps/base/deployment.yaml": (
                    "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: dev\n"
                    "spec:\n  replicas: 2\n  selector:\n    matchLabels:\n      app: web\n"
                    "  template:\n    metadata:\n      labels:\n        app: web\n"
                    "    spec:\n      containers:\n        - name: web\n          image: gcr.io/example/web:1.0.0\n"
                ),
                "apps/base/kustomization.yaml": "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - deployment.yaml\n",
                "apps/overlays/dev/kustomization.yaml": (
                    "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                    "resources:\n  - ../../base\n"
                    "images:\n  - name: gcr.io/example/web\n    newTag: '1.0.0'\n"
                ),
            }
            for rel, content in kust_files.items():
                p = harness.work / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            _git(harness.work, "add", "-A")
            _git(harness.work, "commit", "-q", "-m", "add kustomize app")
            _git(harness.work, "push", "-q", "origin", "main")
            base_main = _git(harness.work, "rev-parse", "HEAD")

            pr_sha = harness._push_branch(
                "platform-agent/kust-dev-bump",
                {
                    "apps/overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                        "resources:\n  - ../../base\n"
                        "images:\n  - name: gcr.io/example/web\n    newTag: '1.0.1'\n"
                    )
                },
            )
            harness.forge.proposals[911] = {
                "number": 911,
                "state": "open",
                "author": "kube-agents-bot",
                "source": "platform-agent/kust-dev-bump",
                "sourceRepo": "acme/infra",
                "sourceRevision": pr_sha,
                "target": "main",
                "labels": [],
            }

            for rel, content in [
                (
                    "unrelated/kustomization.yaml",
                    "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n",
                ),
                (
                    "unrelated/cm.yaml",
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: notes\n  namespace: dev\ndata:\n  msg: Application started\n",
                ),
            ]:
                with self.subTest(unrelated_main_change=rel):
                    _git(harness.work, "checkout", "-q", "main")
                    _git(harness.work, "reset", "--hard", "-q", base_main)
                    p = harness.work / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")
                    _git(harness.work, "add", "-A")
                    _git(harness.work, "commit", "-q", "-m", f"add {rel}")
                    _git(harness.work, "push", "-q", "--force", "origin", "main")
                    harness.forge.proposals[911]["labels"] = []
                    broker = harness._make_broker(switch="on")
                    env_clean = {k: v for k, v in os.environ.items() if k != HELM_RENDERER_URL_ENV}
                    with (
                        mock.patch.dict(os.environ, env_clean, clear=True),
                        mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
                    ):
                        res = harness._risk_label(broker, 911)
                    self.assertEqual(res["risk_level"], "low", res)
                    self.assertFalse(res["stale_base"], (rel, res))
        finally:
            harness.tearDown()

        # 2. Root chart (`Chart.yaml` at repo root): advancing main on ANY unrelated non-YAML file
        # MUST trigger full-tree staleness (`stale_base=True`).
        with tempfile.TemporaryDirectory() as td:
            fake_helm = _write_fake_helm(Path(td))
            srv = hrs.make_server("127.0.0.1", 0, helm_bin=fake_helm, timeout_seconds=15.0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{srv.server_port}"
            try:
                harness2 = trcb.RiskBrokerIntegrationTests("test_stale_base_same_file_modification_withholds_automerge")
                harness2.setUp()
                try:
                    # Clean pre-existing harness manifests so the repo is a clean root-level chart.
                    for existing in list(harness2.work.iterdir()):
                        if existing.name == ".git":
                            continue
                        if existing.is_dir():
                            shutil.rmtree(existing)
                        else:
                            existing.unlink()
                    root_chart = {
                        "Chart.yaml": "apiVersion: v2\nname: rootweb\nversion: 0.1.0\n",
                        "values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
                        "values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
                        "templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
                    }
                    for rel, content in root_chart.items():
                        p = harness2.work / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(content, encoding="utf-8")
                    _git(harness2.work, "add", "-A")
                    _git(harness2.work, "commit", "-q", "-m", "add root helm chart")
                    _git(harness2.work, "push", "-q", "origin", "main")
                    base_root = _git(harness2.work, "rev-parse", "HEAD")

                    pr_sha_r = harness2._push_branch(
                        "platform-agent/root-helm-bump",
                        {"values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"},
                    )
                    harness2.forge.proposals[912] = {
                        "number": 912,
                        "state": "open",
                        "author": "kube-agents-bot",
                        "source": "platform-agent/root-helm-bump",
                        "sourceRepo": "acme/infra",
                        "sourceRevision": pr_sha_r,
                        "target": "main",
                        "labels": [],
                    }
                    _git(harness2.work, "checkout", "-q", "main")
                    _git(harness2.work, "reset", "--hard", "-q", base_root)
                    (harness2.work / "docs").mkdir(parents=True, exist_ok=True)
                    (harness2.work / "docs" / "notes.txt").write_text("unrelated note\n", encoding="utf-8")
                    _git(harness2.work, "add", "-A")
                    _git(harness2.work, "commit", "-q", "-m", "unrelated non-yaml on main")
                    _git(harness2.work, "push", "-q", "--force", "origin", "main")
                    broker2 = harness2._make_broker(switch="on")
                    with (
                        mock.patch.dict(os.environ, {HELM_RENDERER_URL_ENV: url}),
                        mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
                    ):
                        res2 = harness2._risk_label(broker2, 912)
                    self.assertEqual(res2["risk_level"], "low", res2)
                    self.assertTrue(res2["stale_base"], res2)
                finally:
                    harness2.tearDown()
            finally:
                srv.shutdown()
                srv.server_close()


class HelmReviewRegressionAndMutantTests(unittest.TestCase):
    """Targeted regression tests for review findings and surviving guard mutants."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.fake_helm = _write_fake_helm(self.td)
        self.server = hrs.make_server("127.0.0.1", 0, helm_bin=self.fake_helm, timeout_seconds=15.0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._td.cleanup()

    def _base_chart_files(self) -> dict[str, str]:
        return {
            "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
            "charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
            "charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 2\n",
            "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
        }

    def test_ast_scanner_blocks_all_review_bypasses_and_allows_helm_create(self) -> None:
        from risk_classifier.go_template_audit import TemplateAuditError, audit_chart_templates

        bypasses = {
            "root_paren_alias_index": '{{ $root := (.) }}{{ if (index $root "Release").IsUpgrade }}hostNetwork: true{{ end }}',
            "printf_root_contains": '{{ if contains "IsUpgrade:true" (printf "%v" .) }}hostNetwork: true{{ end }}',
            "subcharts_release_index": '{{ if (index .Subcharts.sub "Release").IsUpgrade }}hostNetwork: true{{ end }}',
            "define_captures_release_ns": (
                '{{- define "ns" -}}{{ .Release.Namespace }}{{- end -}}'
                '{{- if eq (include "ns" .) "kube-system" }}hostNetwork: true{{- end }}'
            ),
            "clock_now_unix_epoch": '{{ if gt (now | unixEpoch | int64) 1893456000 }}hostNetwork: true{{ end }}',
            "clock_date_fallback": '{{ if eq (date "2006" "x") "2027" }}hostNetwork: true{{ end }}',
            "fullname_bool_smuggle": '{{- if contains "prod" .Release.Name }}true{{ else }}false{{ end }}',
            "fullname_trunc_zero": (
                '{{- if contains "prod" .Release.Name }}{{- .Release.Name | trunc 0 }}'
                '{{- else }}{{- printf "%s-%s" .Release.Name "x" | trunc 63 }}{{- end }}'
            ),
            "var_reassign_taint_escape": (
                '{{- $x := .Values.a }}{{- if .Values.b }}{{- $x = .Release.Namespace }}{{- end }}'
                '{{- if eq $x "kube-system" }}hostNetwork: true{{- end }}'
            ),
        }
        for name, tmpl in bypasses.items():
            with self.subTest(bypass=name):
                chart = {f"templates/{name}.yaml": tmpl}
                with self.assertRaises(hrs.RenderValidationError):
                    hrs.scan_chart_templates_for_offline_directives(chart)
                with self.assertRaises(TemplateAuditError):
                    audit_chart_templates(chart)

        # Idiomatic helm create helpers + with .Values.* + toYaml . must pass both entry points.
        idiomatic_chart = {
            "templates/_helpers.tpl": (
                '{{- define "mychart.name" -}}\n'
                '{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}\n'
                '{{- end }}\n'
                '{{- define "mychart.fullname" -}}\n'
                '{{- if .Values.fullnameOverride }}\n'
                '{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}\n'
                '{{- else }}\n'
                '{{- $name := default .Chart.Name .Values.nameOverride }}\n'
                '{{- if contains $name .Release.Name }}\n'
                '{{- .Release.Name | trunc 63 | trimSuffix "-" }}\n'
                '{{- else }}\n'
                '{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}\n'
                '{{- end }}\n'
                '{{- end }}\n'
                '{{- end }}\n'
                '{{- define "mychart.labels" -}}\n'
                'app.kubernetes.io/managed-by: {{ .Release.Service }}\n'
                '{{- end }}\n'
            ),
            "templates/deployment.yaml": (
                'apiVersion: apps/v1\nkind: Deployment\nmetadata:\n'
                '  name: {{ include "mychart.fullname" . }}\n'
                '  labels:\n    {{- include "mychart.labels" . | nindent 4 }}\n'
                'spec:\n  template:\n    metadata:\n'
                '      {{- with .Values.podAnnotations }}\n'
                '      annotations:\n        {{- toYaml . | nindent 8 }}\n'
                '      {{- end }}\n'
            ),
        }
        hrs.scan_chart_templates_for_offline_directives(idiomatic_chart)
        audit_chart_templates(idiomatic_chart)

        # If real `helm` binary is available, also verify all 9 files generated by `helm create`.
        real_helm = shutil.which("helm")
        if real_helm:
            with tempfile.TemporaryDirectory() as htd:
                subprocess.run([real_helm, "create", f"{htd}/mychart"], check=True, capture_output=True)
                tmpls = {
                    str(p.relative_to(htd)): p.read_text(encoding="utf-8")
                    for p in sorted(Path(htd, "mychart", "templates").rglob("*"))
                    if p.is_file()
                }
                self.assertGreaterEqual(len(tmpls), 9)
                hrs.scan_chart_templates_for_offline_directives(tmpls)
                audit_chart_templates(tmpls)

    def test_dual_render_backstop_and_skip_schema_validation(self) -> None:
        # 1. Server passes --skip-schema-validation to helm template.
        ok_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: web\nversion: 0.1.0\n",
                "chart/values.yaml": b"namespace: dev\nrequireSkipSchema: true\n",
                "chart/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL.encode("utf-8"),
            }
        )
        rendered = hrs.render_chart_archive(ok_tar, chart_dir="chart", helm_bin=self.fake_helm)
        self.assertIn("kind: Deployment", rendered)

        # 2. values.schema.json is rejected on the server directly.
        schema_tar = _make_tar(
            {
                "chart/Chart.yaml": b"apiVersion: v2\nname: web\nversion: 0.1.0\n",
                "chart/values.schema.json": b'{"$ref": "https://attacker.example/schema.json"}\n',
                "chart/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL.encode("utf-8"),
            }
        )
        with self.assertRaises(hrs.RenderValidationError):
            hrs.render_chart_archive(schema_tar, chart_dir="chart", helm_bin=self.fake_helm)

        # 3. Dual-render backstop rejects charts whose output differs under --is-upgrade or --kube-version.
        for flag_key in ("varyOnUpgrade", "varyOnKubeVersion"):
            with self.subTest(backstop=flag_key):
                tar_b = _make_tar(
                    {
                        "chart/Chart.yaml": b"apiVersion: v2\nname: web\nversion: 0.1.0\n",
                        "chart/values.yaml": f"namespace: dev\n{flag_key}: true\n".encode("utf-8"),
                        "chart/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL.encode("utf-8"),
                    }
                )
                with self.assertRaises(hrs.RenderValidationError) as ctx:
                    hrs.render_chart_archive(tar_b, chart_dir="chart", helm_bin=self.fake_helm)
                self.assertIn("upgrade state", str(ctx.exception))

    def test_empty_rendered_diff_under_defaults_and_unknown_release_namespace_fail_closed(self) -> None:
        # 1. Editing a chart template behind `{{ if .Values.debug }}` (when `debug: false` in defaults)
        # produces an identical rendered manifest and MUST fail closed to `unknown` (`supported=False`).
        with tempfile.TemporaryDirectory() as td:
            files = {
                "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
                "charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.0'\ndebug: false\n",
                "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
            }
            repo, base = _init_repo(Path(td), files)
            head = _commit_changes(
                repo,
                {
                    "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL
                    + "{{- if .Values.debug }}\n# hostPID: true\n{{- end }}\n"
                },
            )
            res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
            self.assertFalse(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

        # 2. Image bump on a chart whose objects interpolate `namespace: {{ .Release.Namespace }}`
        # renders with the unknown sentinel namespace and MUST classify `unknown` (NOT `low`),
        # while still escalating `hostNetwork: true` to `high`/`critical` (anti-masking).
        with tempfile.TemporaryDirectory() as td:
            files = {
                "charts/web/Chart.yaml": "apiVersion: v2\nname: web\nversion: 0.1.0\n",
                "charts/web/values.yaml": "useReleaseNamespace: true\nreplicas: 2\nimageTag: '1.0.0'\nhostNetwork: false\n",
                "charts/web/templates/deployment.yaml": _REAL_HELM_DEPLOYMENT_TMPL,
            }
            repo, base = _init_repo(Path(td), files)
            head_img = _commit_changes(
                repo,
                {
                    "charts/web/values.yaml": "useReleaseNamespace: true\nreplicas: 2\nimageTag: '1.0.1'\nhostNetwork: false\n"
                },
            )
            res_img, _ = classify_git_range(
                repo, base, head_img, disable_gitattributes=True, helm_renderer_url=self.url
            )
            self.assertFalse(res_img.supported, res_img.reasons)
            self.assertEqual(res_img.risk_level, RISK_UNKNOWN)
            self.assertIn("UNKNOWN_NAMESPACE", {r.code for r in res_img.reasons})

            head_hostnet = _commit_changes(
                repo,
                {
                    "charts/web/values.yaml": "useReleaseNamespace: true\nreplicas: 2\nimageTag: '1.0.1'\nhostNetwork: true\n"
                },
            )
            res_hn, _ = classify_git_range(
                repo, base, head_hostnet, disable_gitattributes=True, helm_renderer_url=self.url
            )
            self.assertFalse(res_hn.supported)
            self.assertEqual(res_hn.risk_level, RISK_HIGH)
            self.assertIn("HOST_NAMESPACE_ACCESS", {r.code for r in res_hn.reasons})

    def test_json_and_escaped_yaml_external_consumers_detected(self) -> None:
        from risk_classifier.helm import target_advances_external_consumer

        consumer_cases = [
            (
                "argocd_json",
                "argocd/web-prod.json",
                json.dumps(
                    {
                        "apiVersion": "argoproj.io/v1alpha1",
                        "kind": "Application",
                        "metadata": {"name": "web-prod"},
                        "spec": {"source": {"path": "charts/web"}},
                    }
                ),
            ),
            (
                "argocd_escaped_unicode_yaml",
                "argocd/web-prod.yaml",
                'apiVersion: argoproj.io/v1alpha1\nkind: "\\u0041pplication"\nspec:\n  source:\n    path: charts/web\n',
            ),
            (
                "argocd_escaped_hex_yaml",
                "argocd/web-prod.yaml",
                'apiVersion: argoproj.io/v1alpha1\nkind: "\\x41pplication"\nspec:\n  source:\n    path: charts/web\n',
            ),
            (
                "argocd_line_continuation_yaml",
                "argocd/web-prod.yaml",
                'apiVersion: argoproj.io/v1alpha1\nkind: "Appli\\\n  cation"\nspec:\n  source:\n    path: charts/web\n',
            ),
        ]
        for label, rel, content in consumer_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                files = dict(self._base_chart_files())
                files[rel] = content
                repo, base = _init_repo(Path(td), files)
                head = _commit_changes(
                    repo, {"charts/web/values-dev.yaml": "env: dev\nnamespace: dev\nreplicas: 4\n"}
                )
                res, _ = classify_git_range(repo, base, head, disable_gitattributes=True, helm_renderer_url=self.url)
                self.assertFalse(res.supported, (label, res.reasons))
                # Also verify target_advances_external_consumer catches it on target_tip.
                from risk_classifier.git_loader import _default_git_runner

                self.assertTrue(
                    target_advances_external_consumer(
                        _default_git_runner, repo, head, [rel], Path(td), disable_gitattributes=True
                    ),
                    label,
                )

    def test_client_non_object_json_reply_and_post_302_redirect_refusal(self) -> None:
        from risk_classifier.helm import _HelmUnsupported, _post_render

        # 1. Non-object JSON replies ([], null, 42) must raise _HelmUnsupported, never AttributeError.
        for body_bytes in (b"[]", b"null", b"42"):
            with self.subTest(reply=body_bytes):
                class _NonObjHandler(BaseHTTPRequestHandler):
                    def do_POST(self) -> None:  # noqa: N802
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body_bytes)))
                        self.end_headers()
                        self.wfile.write(body_bytes)

                    def log_message(self, fmt: str, *args: object) -> None:
                        return

                srv = HTTPServer(("127.0.0.1", 0), _NonObjHandler)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with self.assertRaises(_HelmUnsupported):
                        _post_render(
                            f"http://127.0.0.1:{srv.server_port}",
                            archive_bytes=b"abc",
                            chart_dir="charts/web",
                            values_files=(),
                            timeout_seconds=3.0,
                            overall_deadline=time.monotonic() + 5.0,
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()

        # 2. HTTP 302 on POST: urllib follows 302 on POST by default (unlike 307), so _NoRedirectHandler
        # must actually intercept it and the target server must receive ZERO hits.
        target_hits: list[str] = []

        class _TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, fmt: str, *args: object) -> None:
                return

        target_srv = HTTPServer(("127.0.0.1", 0), _TargetHandler)
        target_t = threading.Thread(target=target_srv.serve_forever, daemon=True)
        target_t.start()
        target_url = f"http://127.0.0.1:{target_srv.server_port}/stolen"

        class _Redirect302Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.send_response(302)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, fmt: str, *args: object) -> None:
                return

        redir_srv = HTTPServer(("127.0.0.1", 0), _Redirect302Handler)
        redir_t = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        redir_t.start()
        try:
            with self.assertRaises(_HelmUnsupported) as ctx:
                _post_render(
                    f"http://127.0.0.1:{redir_srv.server_port}",
                    archive_bytes=b"abc",
                    chart_dir="charts/web",
                    values_files=(),
                    timeout_seconds=3.0,
                    overall_deadline=time.monotonic() + 5.0,
                )
            self.assertIn("302", str(ctx.exception))
            self.assertEqual(target_hits, [])
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

    def test_server_slow_header_timeout_and_huge_content_length_digits(self) -> None:
        # 1. Slow-drip header bytes must time out under a single monotonic deadline and release the slot.
        srv = hrs.make_server(
            "127.0.0.1",
            0,
            helm_bin=self.fake_helm,
            timeout_seconds=3.0,
            request_read_timeout_seconds=0.35,
            max_concurrent=1,
            max_connections=1,
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=2.0)
            try:
                started = time.monotonic()
                hdr = b"POST /v1/render HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Slow: "
                s.sendall(hdr)
                # Drip 1 byte every 0.08s; without a monotonic header deadline this would never time out.
                closed = False
                for _ in range(15):
                    time.sleep(0.08)
                    try:
                        s.sendall(b"a")
                    except OSError:
                        closed = True
                        break
                elapsed = time.monotonic() - started
                self.assertTrue(closed or elapsed < 1.5, f"slow header was not terminated (elapsed={elapsed:.2f}s)")
            finally:
                s.close()

            # Connection slot must be freed promptly so /healthz succeeds (retry briefly under CPU load).
            healthz_ok = False
            deadline_h = time.monotonic() + 5.0
            while time.monotonic() < deadline_h:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{srv.server_port}/healthz", timeout=2.0
                    ) as resp:
                        if resp.status == 200:
                            healthz_ok = True
                            break
                except OSError:
                    time.sleep(0.1)
            self.assertTrue(healthz_ok, "connection slot was not freed after slow header timeout")
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. 5,000-digit Content-Length must not crash int() (4300-digit Python DoS limit).
        for cl_val, expected_status in [("9" * 5000, b"413"), ("0" * 5000, b"400")]:
            with self.subTest(cl_prefix=cl_val[:4]):
                s2 = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5.0)
                try:
                    raw_req = (
                        f"POST /v1/render HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Content-Length: {cl_val}\r\n\r\n"
                    ).encode("ascii")
                    s2.sendall(raw_req)
                    resp_line = s2.recv(4096)
                    self.assertIn(expected_status, resp_line, resp_line)
                finally:
                    s2.close()

    def test_kill_surviving_mutants_partial_chart_archive_size_and_omitted_member(self) -> None:
        from risk_classifier.git_loader import _default_git_runner
        from risk_classifier.helm import _HelmUnsupported, _archive_chart_dir, _list_tree

        # 1. Partial chart mutant: when a chart has multiple targets (Chart.yaml + values-dev.yaml +
        # values-prod.yaml) and the last target fails with HTTP 422, the ENTIRE chart must fall back
        # to raw FileChange (`supported=False`), never emitting partial rendered results.
        class _FailProdOverlayHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                vals = req.get("values_files") or []
                if any("values-prod.yaml" in v for v in vals):
                    body = json.dumps({"ok": False, "error": "prod overlay failed"}).encode("utf-8")
                    self.send_response(422)
                else:
                    rendered = (
                        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: dev\n"
                        "spec:\n  replicas: 3\n  selector:\n    matchLabels:\n      app: web\n"
                        "  template:\n    metadata:\n      labels:\n        app: web\n"
                        "    spec:\n      containers:\n        - name: web\n          image: gcr.io/example/web:1.0.1\n"
                    )
                    body = json.dumps({"ok": True, "rendered": rendered}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        partial_srv = HTTPServer(("127.0.0.1", 0), _FailProdOverlayHandler)
        partial_t = threading.Thread(target=partial_srv.serve_forever, daemon=True)
        partial_t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                files = dict(self._base_chart_files())
                files["charts/web/values-prod.yaml"] = "env: prod\nnamespace: prod\nreplicas: 3\n"
                repo, base = _init_repo(Path(td), files)
                head = _commit_changes(
                    repo,
                    {"charts/web/values.yaml": "namespace: dev\nreplicas: 2\nimageTag: '1.0.1'\nhostNetwork: false\n"},
                )
                res, _ = classify_git_range(
                    repo,
                    base,
                    head,
                    disable_gitattributes=True,
                    helm_renderer_url=f"http://127.0.0.1:{partial_srv.server_port}",
                )
                self.assertFalse(res.supported, res.reasons)
                self.assertEqual(res.risk_level, RISK_UNKNOWN)
        finally:
            partial_srv.shutdown()
            partial_srv.server_close()

        # 2. Archive size check mutant: expected_total <= remaining_budget < actual tar st_size.
        with tempfile.TemporaryDirectory() as td:
            repo, base = _init_repo(Path(td), self._base_chart_files())
            entries, _ = _list_tree(_default_git_runner, repo, base)
            expected = {
                p: (entries[p][2], entries[p][3])
                for p in entries
                if p.startswith("charts/web/")
            }
            expected_total = sum(sz for _, sz in expected.values())
            # Tight budget: allows expected_total, but tar headers push st_size past remaining_budget.
            tight_budget = [expected_total + 128]
            with self.assertRaises(_HelmUnsupported) as ctx_sz:
                _archive_chart_dir(
                    _default_git_runner,
                    repo,
                    base,
                    "charts/web",
                    expected,
                    frozenset(),
                    Path(td),
                    tight_budget,
                )
            self.assertIn("size cap", str(ctx_sz.exception))

            # 3. Omitted-member check mutant: fake git archive writes a valid tar missing one expected file.
            omitted_path = sorted(expected.keys())[-1]

            def _omitting_git_runner(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
                out_arg = next(a for a in args if a.startswith("--output="))
                out_file = Path(out_arg.split("=", 1)[1])
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:") as tf:
                    for p in sorted(expected.keys()):
                        if p == omitted_path:
                            continue
                        raw = (repo / p).read_bytes()
                        ti = tarfile.TarInfo(name=p)
                        ti.size = len(raw)
                        tf.addfile(ti, io.BytesIO(raw))
                out_file.write_bytes(buf.getvalue())
                return subprocess.CompletedProcess(["git", *args], 0, stdout=b"", stderr=b"")

            with self.assertRaises(_HelmUnsupported) as ctx_omit:
                _archive_chart_dir(
                    _omitting_git_runner,
                    repo,
                    base,
                    "charts/web",
                    expected,
                    frozenset(),
                    Path(td),
                    [1024 * 1024],
                )
            self.assertIn("omitted expected files", str(ctx_omit.exception))


if __name__ == "__main__":
    unittest.main()
