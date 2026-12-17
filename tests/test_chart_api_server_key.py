"""The agent API door's key (API_SERVER_KEY) in the chart's credentials Secret (#10237).

With platformAgent.credentials.create=true the chart generates the key when no
value is supplied, as it does SESSION_KV_API_KEY and SESSION_KV_SALT: a supplied
value wins, then the one in the cluster's Secret (carried forward with
`lookup`), then a fresh one. With create=false the chart renders no credentials
Secret at all, so a client-side render that gets applied (Argo CD's) never
carries a generated key. The installers keep supplying theirs.

The tests name the key and compare values only to the ones they supplied; a
generated value is checked by length, and nothing prints one.
"""

from __future__ import annotations

import base64
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_SECRET_TEMPLATE = "templates/platform-agent-secret.yaml"
_HELM = shutil.which("helm")
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_SECRET_NAME = "platform-agent-secrets"
_LOOKUP = 'lookup "v1" "Secret" .Release.Namespace .Values.platformAgent.credentials.secretName'


def _render(chart: pathlib.Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["helm", "template", "kube-agents", str(chart), "--namespace", "kubeagents-system", *_REQUIRED, *extra],
        capture_output=True, text=True, check=False,
    )


def _credentials(stdout: str) -> dict | None:
    for doc in yaml.safe_load_all(stdout):
        if doc and doc.get("kind") == "Secret" and doc["metadata"]["name"] == _SECRET_NAME:
            return doc.get("stringData") or {}
    return None


@unittest.skipUnless(_HELM, "helm binary is required for template render tests")
class ApiServerKeyTest(unittest.TestCase):
    def render_ok(self, chart: pathlib.Path, *extra: str) -> str:
        proc = _render(chart, *extra)
        # The render's stderr names no credential value: helm prints values
        # only in the manifest, which is parsed, not echoed.
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        return proc.stdout

    def test_a_missing_key_is_generated_rather_than_refused(self):
        creds = _credentials(self.render_ok(_CHART, "--set", "platformAgent.credentials.create=true"))
        self.assertIsNotNone(creds, "no credentials Secret rendered")
        self.assertIn("API_SERVER_KEY", creds)
        self.assertEqual(len(creds["API_SERVER_KEY"]), 48, "the generated API_SERVER_KEY is not 48 characters")
        # The generated set is the one the session keys use.
        for key in ("SESSION_KV_API_KEY", "SESSION_KV_SALT"):
            self.assertIn(key, creds)

    def test_a_supplied_key_wins(self):
        creds = _credentials(self.render_ok(
            _CHART, "--set", "platformAgent.credentials.create=true",
            "--set-string", "platformAgent.credentials.data.API_SERVER_KEY=supplied-for-test"))
        self.assertEqual(creds.get("API_SERVER_KEY"), "supplied-for-test")

    def test_the_clusters_key_is_carried_forward(self):
        # `lookup` is empty under `helm template`; a copy of the chart stands in
        # a Secret that already holds the key, as an upgrade's render sees it.
        existing = base64.b64encode(b"already-in-the-cluster").decode()
        with tempfile.TemporaryDirectory() as tmp:
            chart = pathlib.Path(tmp) / "kube-agents"
            shutil.copytree(_CHART, chart)
            tpl = chart / _SECRET_TEMPLATE
            text = tpl.read_text()
            self.assertIn(_LOOKUP, text, "the Secret template no longer looks the Secret up; update this test")
            tpl.write_text(text.replace(_LOOKUP, f'dict "data" (dict "API_SERVER_KEY" "{existing}")'))
            creds = _credentials(self.render_ok(chart, "--set", "platformAgent.credentials.create=true"))
        self.assertEqual(creds.get("API_SERVER_KEY"), "already-in-the-cluster")

    def test_an_external_secret_install_renders_no_key(self):
        stdout = self.render_ok(_CHART, "--set", "platformAgent.credentials.create=false")
        self.assertIsNone(_credentials(stdout), "create=false rendered the credentials Secret")
        self.assertNotIn("API_SERVER_KEY:", stdout)


class InstallersStillSupplyTheKeyTest(unittest.TestCase):
    """The installers and CI keep passing their own key in this release, so the
    chart's generation never replaces a key an install already uses."""

    def test_ci_deploy_passes_its_key(self):
        text = (_REPO_ROOT / "hack" / "ci-deploy.sh").read_text()
        self.assertIn('platformAgent.credentials.data.API_SERVER_KEY=${API_SERVER_KEY}', text)

    def test_the_installer_passes_its_key_to_terraform(self):
        text = (_REPO_ROOT / "scripts" / "installer" / "installer_common.sh").read_text()
        self.assertIn('export TF_VAR_api_server_key="${API_SERVER_KEY:-}"', text)
        self.assertIn('echo "api_server_key    = $(hcl_str "${API_SERVER_KEY:-}")"', text)


if __name__ == "__main__":
    unittest.main()
