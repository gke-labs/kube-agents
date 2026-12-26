"""The chart renders `spec.integration.mcpServers` from `platformAgent.integration.mcpServers`.

An item is the switch for one external MCP server behind the credential broker.
The chart default is an empty list, which renders nothing. A list renders behind
the shared CRD guard, because an installed CRD that predates the field would
prune it while the release record keeps it. `lookup` is empty under
`helm template`, so the guard is pinned as text; the render tests need a helm
binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_external_mcp_servers.py' -v
"""

import json
import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATE = _CHART / "templates" / "platform-agent-cr.yaml"
_CRD = _CHART / "crds" / "kubeagents.x-k8s.io_platformagents.yaml"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_GUARD = ('include "kube-agents.crdFieldGuard" (dict "value" "platformAgent.integration.mcpServers" '
          '"path" (list "integration") "field" "mcpServers")')
_DATADOG = {"name": "datadog", "site": "datadoghq.eu", "credentialsRef": {"name": "datadog-mcp", "key": "token"}}


def _servers(*items):
    return ["--set-json", "platformAgent.integration.mcpServers=" + json.dumps(list(items))]


class ExternalMCPServersGuardTest(unittest.TestCase):
    def test_the_list_is_guarded_by_the_shared_crd_guard(self):
        self.assertIn(_GUARD, _TEMPLATE.read_text(encoding="utf-8"))

    def test_the_chart_default_is_an_empty_list(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text())
        self.assertEqual(values["platformAgent"]["integration"]["mcpServers"], [])

    def test_the_chart_crd_has_the_field_the_guard_looks_for(self):
        crd = yaml.safe_load(_CRD.read_text())
        spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
        self.assertIn("mcpServers", spec["properties"]["integration"]["properties"])


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class ExternalMCPServersRenderTest(unittest.TestCase):
    def _render(self, *extra):
        return subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_REQUIRED, *extra,
             "--show-only", "templates/platform-agent-cr.yaml"],
            capture_output=True, text=True, check=False,
        )

    def _spec_of(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for document in yaml.safe_load_all(proc.stdout):
            if isinstance(document, dict) and document.get("kind") == "PlatformAgent":
                return document["spec"]
        self.fail("no PlatformAgent in the render")

    def test_the_default_renders_no_list(self):
        proc = self._render()
        self.assertNotIn("mcpServers", self._spec_of(proc).get("integration", {}))
        self.assertNotIn("mcpServers", proc.stdout)

    def test_an_item_renders_as_written(self):
        spec = self._spec_of(self._render(*_servers(_DATADOG)))
        self.assertEqual(spec["integration"]["mcpServers"], [_DATADOG])

    def test_the_list_shares_the_integration_block_with_the_forges(self):
        proc = self._render(
            *_servers(_DATADOG),
            "--set-json", 'platformAgent.integration.forges=[{"name": "github", "namespace": "acme"}]',
            "--set-json",
            'platformAgent.integration.repositories=[{"forge": "github", "repository": "infra", "role": "gitops"}]',
        )
        integration = self._spec_of(proc)["integration"]
        self.assertEqual(integration["mcpServers"], [_DATADOG])
        # One GitHub forge with a gitops repository renders as the `github`
        # alias; either form is the forge declaration.
        self.assertTrue("github" in integration or "forges" in integration, integration)
        self.assertEqual(proc.stdout.count("\n  integration:\n"), 1)

    def test_the_schema_refuses_an_item_with_a_field_missing_or_unknown(self):
        for name, item in {
            "no site": {k: v for k, v in _DATADOG.items() if k != "site"},
            "no credentialsRef": {k: v for k, v in _DATADOG.items() if k != "credentialsRef"},
            "no key": {**_DATADOG, "credentialsRef": {"name": "datadog-mcp"}},
            "an unknown field": {**_DATADOG, "profile": "sre"},
            "an unknown credentialsRef field": {**_DATADOG, "credentialsRef": {"name": "s", "key": "k", "value": "x"}},
        }.items():
            with self.subTest(name):
                proc = self._render(*_servers(item))
                self.assertNotEqual(proc.returncode, 0, f"the chart rendered an item with {name}")


if __name__ == "__main__":
    unittest.main()
