"""The chart renders the unattended writes policy under the names the operator reads.

k8s-operator/config/admission/unattended-writes-policy.yaml holds `setBy` of an
entry of the PlatformAgent's `spec.schedules.unattendedWrites` to the requester.
The operator uses an entry of that list only when it saw the entry arrive while
the policy and its binding were in the cluster as they ship, and it reads both
by one name with a `get` its ClusterRole grants for that name alone. So the name in the operator's source, the names the chart
renders and the name in the chart's ClusterRole rule must be one name, or an
install would carry the policy and use no entry. The envtest runs the source
file; this holds the chart's copy and its gate.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_unattended_writes_policy.py' -v
"""

from __future__ import annotations

import os
import re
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
OPERATOR_SOURCE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_unattended_writes.go"
POLICY_NAME_RE = re.compile(r'^\s*unattendedWritesPolicyName\s*=\s*"([^"]+)"$', re.MULTILINE)
POLICY_KINDS = ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
POLICY_RESOURCES = ["validatingadmissionpolicies", "validatingadmissionpolicybindings"]
ADMISSION_GROUP = "admissionregistration.k8s.io"


def _operator_policy_name() -> str:
    """The name the operator reads the policy and its binding by."""
    names = POLICY_NAME_RE.findall(OPERATOR_SOURCE.read_text(encoding="utf-8"))
    if len(names) != 1:
        raise AssertionError(f"{OPERATOR_SOURCE} declares unattendedWritesPolicyName {len(names)} times, want 1")
    return names[0]


def _template(*extra: str) -> list:
    """Every document `helm template` renders under CHART_SETS plus extra arguments."""
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART)]
    for value in CHART_SETS:
        args += ["--set", value]
    args += list(extra)
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if isinstance(d, dict)]


def _policy_docs(docs: list, name: str) -> list:
    return [d for d in docs if d.get("kind") in POLICY_KINDS and d["metadata"]["name"] == name]


class TheUnattendedWritesPolicyIsRenderedUnderTheOperatorsName(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")
        self.name = _operator_policy_name()

    def test_from_kubernetes_1_30_the_policy_and_a_binding_that_denies_render(self) -> None:
        docs = _policy_docs(_template("--kube-version", "1.30.0"), self.name)
        self.assertEqual(sorted(d["kind"] for d in docs), sorted(POLICY_KINDS))
        binding = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["spec"]["policyName"], self.name)
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        self.assertNotIn("matchResources", binding["spec"])
        policy = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicy")
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")

    def test_below_kubernetes_1_30_is_refused_and_admission_policies_off_skips_it(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            _template("--kube-version", "1.29.0")
        self.assertIn("kubeVersion", ctx.exception.stderr)
        self.assertEqual(_policy_docs(_template("--kube-version", "1.31.0", "--set", "admissionPolicy.enabled=false"), self.name), [])

    def test_the_operators_cluster_role_reads_both_by_that_name(self) -> None:
        rules = [
            rule
            for d in _template("--kube-version", "1.30.0")
            if d.get("kind") == "ClusterRole"
            for rule in d.get("rules") or []
            if ADMISSION_GROUP in rule.get("apiGroups", []) and self.name in rule.get("resourceNames", [])
        ]
        self.assertEqual(len(rules), 1, f"want one ClusterRole rule on {self.name}, got {rules}")
        self.assertEqual(sorted(rules[0]["resources"]), POLICY_RESOURCES)
        self.assertEqual(rules[0]["verbs"], ["get"])
        self.assertEqual(rules[0]["resourceNames"], [self.name])


if __name__ == "__main__":
    unittest.main()
