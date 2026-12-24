"""The chart's TeamBinding policy has the install's list of principals, and no other name.

k8s-operator/config/admission/teambinding-policy.yaml lets only a named
principal create or change a TeamBinding. The envtest runs the source file,
whose list is empty; the chart's copy has hack/sync-chart-manifests.sh write
the value admissionPolicy.teamBindingPrincipals in its place. This renders the
chart and holds these things:

- the policy and its binding render under the admission values gate from
  Kubernetes 1.30, Chart.yaml refuses versions below 1.30, and admissionPolicy.enabled=false
  skips them;
- the policy has one rule, on the list, and no match condition, so no identity
  passes that the list does not name;
- with no value the list is empty, so the chart adds no name itself: not the
  operator's ServiceAccount and not the pre-delete hook's;
- a list from values reaches the policy as a JSON list with the same names,
  also a name with a quote, a backslash or an angle bracket. The envtest shows
  that the API server reads such a JSON list as the same names;
- the values schema refuses a value that is no list of names.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_teambinding_policy.py' -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, HELM, REPO_ROOT  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the policy would pass unread on a runner. Install helm rather than skipping."
POLICY = "kube-agents-teambinding"
PRINCIPALS_KEY = "admissionPolicy.teamBindingPrincipals"
PRINCIPALS_VARIABLE = "principals"
RULE = "request.userInfo.username in variables.principals"
# The first Kubernetes version that renders the policy.
GATE_VERSION = "1.30.0"
NAMES = [
    "ana@example.com",
    "system:serviceaccount:ci:deployer",
    "CORP\\ana",
    "o'brien \"ops\" <x&y>",
]


def _render(*extra: str) -> subprocess.CompletedProcess:
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART)]
    for value in CHART_SETS:
        args += ["--set", value]
    args += list(extra)
    return subprocess.run(args, capture_output=True, text=True)


def _documents(*extra: str) -> list:
    """Each document `helm template` renders under CHART_SETS plus extra arguments."""
    result = _render(*extra)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _policy_objects(docs: list) -> list:
    return [d for d in docs if d.get("kind", "").startswith("ValidatingAdmissionPolicy") and d["metadata"]["name"] == POLICY]


def _principals(policy: dict) -> list:
    """The list of the policy's `principals` variable, read as JSON."""
    variables = {v["name"]: v["expression"] for v in policy["spec"]["variables"]}
    return json.loads(variables[PRINCIPALS_VARIABLE])


class TheTeamBindingPolicyNamesOnlyTheInstallsPrincipals(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def _policy(self, *extra: str) -> dict:
        # A fixed version: the default of `helm template` is the one of the helm binary.
        objects = _policy_objects(_documents("--kube-version", GATE_VERSION, *extra))
        policy = next((d for d in objects if d["kind"] == "ValidatingAdmissionPolicy"), None)
        self.assertIsNotNone(policy, f"the chart renders no {POLICY} policy")
        return policy

    def test_from_kubernetes_1_30_the_policy_and_its_binding_render(self) -> None:
        objects = _policy_objects(_documents("--kube-version", "1.30.0"))
        self.assertEqual(
            sorted(d["kind"] for d in objects), ["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"]
        )
        binding = next(d for d in objects if d["kind"] == "ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["spec"], {"policyName": POLICY, "validationActions": ["Deny"]})

    def test_below_kubernetes_1_30_is_refused_and_admission_policies_off_skips_it(self) -> None:
        result = _render("--kube-version", "1.29.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kubeVersion", result.stderr)
        self.assertEqual(
            _policy_objects(_documents("--kube-version", "1.31.0", "--set", "admissionPolicy.enabled=false")), []
        )

    def test_it_holds_each_create_and_change_of_a_teambinding_to_the_list_with_no_exception(self) -> None:
        spec = self._policy()["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        self.assertEqual(
            spec["matchConstraints"],
            {
                "resourceRules": [
                    {
                        "apiGroups": ["kubeagents.x-k8s.io"],
                        "apiVersions": ["*"],
                        "operations": ["CREATE", "UPDATE"],
                        "resources": ["teambindings", "teambindings/*"],
                    }
                ]
            },
        )
        # A match condition is where a policy of this chart exempts an identity.
        self.assertNotIn("matchConditions", spec)
        self.assertEqual([v["name"] for v in spec["variables"]], [PRINCIPALS_VARIABLE])
        self.assertEqual([v["expression"] for v in spec["validations"]], [RULE])

    def test_with_no_value_the_list_is_empty(self) -> None:
        self.assertEqual(_principals(self._policy()), [])

    def test_a_list_from_values_reaches_the_policy_with_the_same_names(self) -> None:
        policy = self._policy("--set-json", f"{PRINCIPALS_KEY}={json.dumps(NAMES)}")
        self.assertEqual(_principals(policy), NAMES)

    def test_the_schema_refuses_a_value_that_is_no_list_of_names(self) -> None:
        for value in ('""', '[""]', "[7]", '{"name": "ana@example.com"}'):
            with self.subTest(value=value):
                result = _render("--set-json", f"{PRINCIPALS_KEY}={value}")
                self.assertNotEqual(result.returncode, 0, f"the chart renders with {PRINCIPALS_KEY}={value}")
                self.assertIn("teamBindingPrincipals", result.stderr)


if __name__ == "__main__":
    unittest.main()
