"""The fleet-audit-project AgentProfile's admission policy (#6667).

charts/kube-agents/templates/fleet-audit-project-admission-policy.yaml pins the
profile's project shape, its no-delegation/no-repository-read/no-tools/no-scripts
fields, its tiers and its images. This test holds:

- the policy and its binding render from Kubernetes 1.30 with admission policies
  on, whether or not the profile is enabled, and not otherwise;
- its pinned image repositories follow the profile's own values;
- the operator's pin document (KUBE_AGENTS_PROFILE_PINS, which the pin gate on
  the profile's built-in rows checks the live profile against) carries a
  fleet-audit-project entry always: the policy's repositories, and whether the
  policy and the profile ship;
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
PINS_ENV = "KUBE_AGENTS_PROFILE_PINS"
PINS_KEY = "fleet-audit-project"
GATE_SOURCE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_project_profile_gate.go"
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


def _docs(*extra: str) -> list[dict]:
    result = _helm(*extra)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _operator_env(docs: list[dict]) -> list[dict]:
    deployments = [d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("controller-manager")]
    if len(deployments) != 1:
        raise AssertionError(f"want one operator Deployment, got {[d['metadata']['name'] for d in deployments]}")
    containers = deployments[0]["spec"]["template"]["spec"]["containers"]
    return [e for c in containers for e in c.get("env") or [] if e["name"] == PINS_ENV]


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

    def test_the_pin_document_carries_the_policys_repositories_and_where_it_ships(self) -> None:
        """The operator's pin gate checks the live profile against the same
        repositories the policy pins, rendered from the same helper. The entry
        renders always; admissionPolicy and profileShips say whether the policy
        and the profile ship, and a row renders only where both do."""
        for extra, ships, enabled in (
            ((), True, False),
            (("--set", "profiles.fleetAuditProject.enabled=true", "--set", "global.imageRegistry=mirror.example/m",
              "--set", "profiles.fleetAuditProject.persona.image.repository=registry.example/team/persona-x"), True, True),
            (("--set", "admissionPolicy.enabled=false"), False, False),
            (("--kube-version", "1.29.0"), False, False),
            (("--kube-version", "1.30.0"), True, False),
        ):
            with self.subTest(extra=extra):
                docs = _docs(*extra)
                env = _operator_env(docs)
                self.assertEqual(1, len(env), env)
                entry = json.loads(env[0]["value"])[PINS_KEY]
                self.assertEqual({"admissionPolicy", "profileShips", "images"}, set(entry))
                self.assertIs(ships, entry["admissionPolicy"])
                self.assertIs(enabled, entry["profileShips"])
                policies = [d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == POLICY]
                self.assertEqual(1 if ships else 0, len(policies))
                if ships:
                    variables = {v["name"]: v["expression"] for v in policies[0]["spec"]["variables"]}
                    self.assertEqual(
                        {"harness": json.loads(variables["harnessRepository"]), "persona": json.loads(variables["personaRepository"])},
                        entry["images"],
                    )

    def test_the_operator_checks_this_profile_under_the_documents_key(self) -> None:
        source = GATE_SOURCE.read_text(encoding="utf-8")
        self.assertIn("profilePinChecks[fleetAuditProjectProfileName] = fleetAuditProjectPinCheck", source)
        self.assertIn(f'fleetAuditProjectPolicyName = "{POLICY}"', source)
        schedules = (GATE_SOURCE.parent / "platformagent_builtin_schedules.go").read_text(encoding="utf-8")
        self.assertIn(f'fleetAuditProjectProfileName       = "{PINS_KEY}"', schedules)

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
