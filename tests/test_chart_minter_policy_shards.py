"""The minter reads its policies from every ConfigMap the operator writes them to.

The operator spreads the per-repository policies over shard 0
(`github-token-minter-config`) and hashed shards 1 to N
(`github-token-minter-config-<n>`), N being `minterPolicyShardCount` in
k8s-operator/internal/controller/platformagent_minter_shards.go. The minter
Deployment's `config-volume` must project all of them, shard 0 first. Shard 0
is required as before, and each hashed shard is optional: the chart renders the
hashed shards empty and the operator only fills them, never creating one, so a
pod scheduled while a shard is absent still starts. The chart and the Kustomize
template must list the same sources, and the operator counts the minter as
reading the shards only when the volume names every one, so a source the
chart drops shows up as withheld policies, not as a 403 nobody can explain.
"""

import pathlib
import re
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_KUSTOMIZE_DEPLOYMENT = (
    _REPO_ROOT / "k8s-operator" / "config" / "integrations" / "github" / "deployment.yaml.template"
)
_CONTROLLER = _REPO_ROOT / "k8s-operator" / "internal" / "controller"


def _go_constant(pattern: str) -> str:
    for path in sorted(_CONTROLLER.glob("*.go")):
        if path.name.endswith("_test.go"):
            continue
        found = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
        if found:
            return found.group(1)
    raise AssertionError(f"no Go constant matches {pattern!r} under {_CONTROLLER}")


def _expected_sources() -> list[dict]:
    base = _go_constant(r'^\s*minterConfigMapName\s*=\s*"([^"]+)"')
    count = int(_go_constant(r"^\s*minterPolicyShardCount\s*=\s*(\d+)"))
    return [{"configMap": {"name": base}}] + [
        {"configMap": {"name": f"{base}-{n}", "optional": True}} for n in range(1, count + 1)
    ]


def _assert_hashed_shards_rendered_empty(case: unittest.TestCase, docs: list[dict]) -> None:
    """Each hashed shard is rendered, labelled with its number, with no data for an apply to
    overwrite, so the operator's copies survive an upgrade and a rollback deletes them."""
    names = [src["configMap"]["name"] for src in _expected_sources()[1:]]
    shards = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] in names}
    case.assertEqual(sorted(shards), sorted(names))
    for n, name in enumerate(names, start=1):
        case.assertNotIn("data", shards[name])
        case.assertNotIn("binaryData", shards[name])
        case.assertEqual(shards[name]["metadata"]["labels"]["kubeagents.x-k8s.io/minter-policy-shard"], str(n))


def _config_volume(deployment: dict) -> dict:
    volumes = {v["name"]: v for v in deployment["spec"]["template"]["spec"]["volumes"]}
    return volumes["config-volume"]


class TheMinterProjectsEveryPolicyShard(unittest.TestCase):
    def test_the_expected_sources_follow_the_operator(self) -> None:
        sources = _expected_sources()
        self.assertGreater(len(sources), 1)
        self.assertEqual(sources[0], {"configMap": {"name": "github-token-minter-config"}})

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_chart_projects_shard_zero_then_each_hashed_shard(self) -> None:
        cmd = [
            "helm", "template", "test-release", str(_CHART),
            "--set-string", "platformAgent.harness.clusterName=test-cluster",
            "--set-string", "platformAgent.harness.location=us-central1",
            "--set-string", "platformAgent.harness.projectId=test-project",
            "--set", "githubMinter.enabled=true",
            "--set-string", "githubMinter.org=test-org",
            "--set-string", "githubMinter.repo=test-repo",
            "-s", "templates/github-minter.yaml",
        ]
        docs = [d for d in yaml.safe_load_all(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout) if d]
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "github-token-minter")
        self.assertEqual(_config_volume(deployment), {"name": "config-volume", "projected": {"sources": _expected_sources()}})
        _assert_hashed_shards_rendered_empty(self, docs)

    def test_the_kustomize_template_projects_the_same_sources(self) -> None:
        text = _KUSTOMIZE_DEPLOYMENT.read_text(encoding="utf-8")
        docs = [d for d in yaml.safe_load_all(re.sub(r"\$\{[A-Z_]+\}", "x", text)) if d]
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        self.assertEqual(_config_volume(deployment), {"name": "config-volume", "projected": {"sources": _expected_sources()}})

    def test_the_kustomize_manifests_render_the_hashed_shards_empty(self) -> None:
        directory = _KUSTOMIZE_DEPLOYMENT.parent
        resources = yaml.safe_load((directory / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertIn("policy-shards.yaml", resources)
        docs = [d for d in yaml.safe_load_all((directory / "policy-shards.yaml").read_text(encoding="utf-8")) if d]
        _assert_hashed_shards_rendered_empty(self, docs)


if __name__ == "__main__":
    unittest.main()
