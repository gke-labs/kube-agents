"""The chart's operator RBAC policy selects the operator the chart runs, and is skipped with a warning.

k8s-operator/config/admission/operator-rbac-policy.yaml holds the operator's
RBAC writes to the objects it manages. The envtest runs the source file, whose
operator identities are the kustomize path's; the chart's copy has
hack/sync-chart-manifests.sh substitute the release's. If the substitution and
the operator Deployment's ServiceAccount drifted apart, the policy would select
nobody, so this renders both and holds them equal. Below Kubernetes 1.30, Chart.yaml
refuses the render; with admissionPolicy.enabled=false, the chart renders no policy
and its notes say so.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_operator_rbac_policy.py' -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, HELM, REPO_ROOT, rendered_chart  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the policy would pass unread on a runner. Install helm rather than skipping."
POLICY = "kube-agents-operator-rbac"
WARNING = "WARNING: the operator RBAC admission policy (kube-agents-operator-rbac) is not"


GATE = '.Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version)'
TEMPLATE = REPO_ROOT / CHART / "templates" / "operator-rbac-admission-policy.yaml"
NOTES = REPO_ROOT / CHART / "templates" / "NOTES.txt"


def _template(*extra: str) -> list:
    """The policy documents `helm template` renders under CHART_SETS plus extra arguments."""
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART)]
    for value in CHART_SETS:
        args += ["--set", value]
    args += list(extra)
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if isinstance(d, dict)]
    return [d for d in docs if d.get("kind", "").startswith("ValidatingAdmissionPolicy") and d["metadata"]["name"] == POLICY]


class TheOperatorRBACPolicyFollowsTheChartsOperator(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def test_the_selected_username_is_the_operator_deployments_service_account(self) -> None:
        docs = rendered_chart()
        policy = next(
            (d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == POLICY),
            None,
        )
        self.assertIsNotNone(policy, f"the chart renders no {POLICY} policy")
        binding = next(
            (d for d in docs if d.get("kind") == "ValidatingAdmissionPolicyBinding" and d["metadata"]["name"] == POLICY),
            None,
        )
        self.assertIsNotNone(binding, f"the chart renders no {POLICY} binding")
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        operator = next(
            (d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-controller-manager")),
            None,
        )
        self.assertIsNotNone(operator, "the chart renders no operator Deployment")
        sa = operator["spec"]["template"]["spec"]["serviceAccountName"]
        namespace = operator["metadata"].get("namespace", "default")
        username = f"system:serviceaccount:{namespace}:{sa}"
        expression = policy["spec"]["matchConditions"][0]["expression"]
        self.assertIn(f"'{username}'", expression, f"the policy doesn't select the chart's operator {username}")

    def test_from_kubernetes_1_30_it_renders(self) -> None:
        self.assertEqual(len(_template("--kube-version", "1.30.0")), 2, "want the policy and its binding")

    def test_below_kubernetes_1_30_is_refused_and_admission_policies_off_skips_it(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            _template("--kube-version", "1.29.0")
        self.assertIn("kubeVersion", ctx.exception.stderr)
        self.assertEqual(_template("--kube-version", "1.31.0", "--set", "admissionPolicy.enabled=false"), [])

    def test_the_notes_warn_exactly_when_it_is_skipped(self) -> None:
        """`helm template` renders no notes, so this holds the two gates equal: the policy
        template renders under GATE, and the notes warn under its negation."""
        self.assertTrue(TEMPLATE.read_text(encoding="utf-8").startswith("{{- if and " + GATE + " }}"))
        notes = NOTES.read_text(encoding="utf-8")
        self.assertIn("(not (and " + GATE + "))", notes)
        self.assertIn(WARNING, notes)

if __name__ == "__main__":
    unittest.main()
