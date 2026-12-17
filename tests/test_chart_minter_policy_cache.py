"""The token minter reads a rewritten policy again within seconds.

minty keeps each repository policy it has read in memory and reads the file
again only when the entry expires: 900 seconds unless a variable says otherwise.
The operator rewrites a repository's policy in `github-token-minter-config` when
its role changes and deletes it when the repository is unregistered, and the
kubelet updates the mounted files, but until the entry expired the minter
answered from the old policy: a granted scope was refused (`scope ... not found
in config`) and a revoked one honoured, for up to 15 minutes.

So the chart and the Kustomize manifest set the lifetime. minty v2.7.1, the
version the image is built from, reads the seconds from `CONFIG_CACHE_MINUTES`;
upstream's main names the variable `CONFIG_CACHE_SECONDS`. Both are asserted, so
a move to a later minty does not put the 15 minutes back.
"""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_KUSTOMIZE_DEPLOYMENT = (
    _REPO_ROOT / "k8s-operator" / "config" / "integrations" / "github" / "deployment.yaml.template"
)

_MINTER_DEPLOYMENT = "github-token-minter"
_CACHE_VARIABLES = ("CONFIG_CACHE_MINUTES", "CONFIG_CACHE_SECONDS")
# A rewritten policy is served within this many seconds of the kubelet updating
# the file, which is the bound the two manifests are held to.
_MAX_CACHE_SECONDS = 60

_HELM_ARGS = [
    "--set",
    "platformAgent.harness.clusterName=ci-cluster",
    "--set",
    "platformAgent.harness.location=us-central1",
    "--set",
    "platformAgent.harness.projectId=ci-project",
    "--set",
    "githubMinter.enabled=true",
    "--set",
    "githubMinter.org=acme",
    "--set",
    "githubMinter.repo=gke-fleet-iac",
    "--set",
    "githubMinter.appId=12345",
]


def _minter_env(documents) -> dict:
    for document in documents:
        if (
            isinstance(document, dict)
            and document.get("kind") == "Deployment"
            and document.get("metadata", {}).get("name") == _MINTER_DEPLOYMENT
        ):
            (container,) = document["spec"]["template"]["spec"]["containers"]
            return {entry["name"]: entry.get("value") for entry in container["env"]}
    raise AssertionError(f"Deployment {_MINTER_DEPLOYMENT} was not rendered")


class MinterPolicyCacheTest(unittest.TestCase):
    def assert_short_cache(self, env: dict, where: str) -> None:
        for name in _CACHE_VARIABLES:
            with self.subTest(where=where, variable=name):
                self.assertIn(name, env, f"{where}: without {name} minty keeps a policy for 900 seconds")
                seconds = int(env[name])
                # minty reads 0 as 1, and the cache refuses a negative lifetime.
                self.assertGreaterEqual(seconds, 1, where)
                self.assertLessEqual(seconds, _MAX_CACHE_SECONDS, where)
        self.assertEqual(
            1,
            len({env[name] for name in _CACHE_VARIABLES}),
            f"{where}: the two names carry one value, so a later minty keeps it",
        )

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_chart_sets_a_short_policy_cache(self):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_HELM_ARGS],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assert_short_cache(_minter_env(yaml.safe_load_all(proc.stdout)), "chart")

    def test_the_kustomize_manifest_sets_the_same_policy_cache(self):
        text = _KUSTOMIZE_DEPLOYMENT.read_text(encoding="utf-8")
        self.assert_short_cache(_minter_env(yaml.safe_load_all(text)), "kustomize")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_chart_and_the_kustomize_manifest_agree(self):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_HELM_ARGS],
            capture_output=True,
            text=True,
            check=True,
        )
        chart = _minter_env(yaml.safe_load_all(proc.stdout))
        kustomize = _minter_env(yaml.safe_load_all(_KUSTOMIZE_DEPLOYMENT.read_text(encoding="utf-8")))
        for name in _CACHE_VARIABLES:
            self.assertEqual(chart.get(name), kustomize.get(name), name)


if __name__ == "__main__":
    unittest.main()
