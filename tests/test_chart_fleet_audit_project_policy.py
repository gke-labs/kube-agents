"""The fleet-audit-project AgentProfile's admission policy (#6667).

charts/kube-agents/templates/fleet-audit-project-admission-policy.yaml pins the
profile's project shape, its no-delegation/no-repository-read/no-tools/no-scripts
fields, its tiers and its images. This test holds:

- the policy and its binding render from Kubernetes 1.30 with admission policies
  on, whether or not the profile is enabled, and not otherwise;
- its pinned image repositories follow the profile's own values;
- the envtest's rendered copies (k8s-operator/internal/controller/testdata/
  fleet-audit-project-policy-*.yaml) equal `helm template` of the template;
  run with FAP_POLICY_UPDATE=1 to rewrite them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rendered_manifests import CHART, HELM, REPO_ROOT  # noqa: E402

POLICY = "kube-agents-fleet-audit-project-shape"
TEMPLATE = "templates/fleet-audit-project-admission-policy.yaml"
TESTDATA = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "testdata"
# The release, namespace and values the envtest's copies were rendered with.
COPY_SETS = (
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--kube-version", "1.31.0",
    "--namespace", "kubeagents-system",
)
COPIES = {
    "fleet-audit-project-policy-default.yaml": (),
    "fleet-audit-project-policy-registry.yaml": ("--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror"),
}


def _helm(*extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([HELM, "template", "test-release", str(REPO_ROOT / CHART), *COPY_SETS, *extra],
                          capture_output=True, text=True)


def _policy(*extra: str) -> dict | None:
    result = _helm(*extra)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    for doc in yaml.safe_load_all(result.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "ValidatingAdmissionPolicy" and doc["metadata"]["name"] == POLICY:
            return doc
    return None


@unittest.skipUnless(HELM or os.environ.get("CI"), "helm is not installed")
class FleetAuditProjectPolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("helm"):
            self.fail("helm is not on PATH but CI is set: the policy would pass unread on a runner")

    def test_it_renders_with_admission_policies_on_whether_or_not_the_profile_is(self) -> None:
        self.assertIsNotNone(_policy(), "the policy doesn't render with the profile off")
        self.assertIsNotNone(_policy("--set", "profiles.fleetAuditProject.enabled=true"))

    def test_it_is_skipped_below_kubernetes_1_30_or_with_admission_policies_off(self) -> None:
        self.assertIsNone(_policy("--kube-version", "1.29.0"))
        self.assertIsNone(_policy("--set", "admissionPolicy.enabled=false"))

    def test_its_repositories_follow_the_profiles_values(self) -> None:
        policy = _policy("--set", "profiles.fleetAuditProject.persona.image.repository=registry.example/team/persona-x",
                         "--set", "global.imageRegistry=mirror.example/m")
        variables = {v["name"]: v["expression"] for v in policy["spec"]["variables"]}
        self.assertEqual(json.loads(variables["harnessRepository"]), "mirror.example/m/a2a-worker")
        self.assertEqual(json.loads(variables["personaRepository"]), "mirror.example/m/persona-x")

    def test_the_envtest_copies_equal_the_render(self) -> None:
        for name, extra in COPIES.items():
            with self.subTest(copy=name):
                result = _helm(*extra, "-s", TEMPLATE)
                self.assertEqual(result.returncode, 0, result.stderr)
                path = TESTDATA / name
                if os.environ.get("FAP_POLICY_UPDATE"):
                    path.write_text(result.stdout, encoding="utf-8")
                self.assertEqual(path.read_text(encoding="utf-8"), result.stdout,
                                 f"{name} differs from the chart's render; rerun with FAP_POLICY_UPDATE=1")


if __name__ == "__main__":
    unittest.main()
