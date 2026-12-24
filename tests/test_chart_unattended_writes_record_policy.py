"""The chart renders the policy on the unattended writes record for the operator it runs.

k8s-operator/config/admission/unattended-writes-record-policy.yaml lets only the
operator change a PlatformAgent's `status.unattendedWrites`. It leaves the
operator out of its match by user name. The chart runs the operator as
`<release>-operator-sa` in the release namespace, so the chart's copy must name
that account: with another name, the operator's own write of the record would be
refused on each install. The envtest runs the source file; this holds the
chart's copy, the account that it names, and its gate.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_unattended_writes_record_policy.py' -v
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

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, HELM, REPO_ROOT  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the policy would pass unread on a runner. Install helm rather than skipping."
POLICY_NAME = "kube-agents-unattended-writes-record"
POLICY_KINDS = ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
POLICY_SOURCE = REPO_ROOT / "k8s-operator" / "config" / "admission" / "unattended-writes-record-policy.yaml"
# A release namespace that is not the one of the source file, so that a name
# that did not follow the release shows.
RELEASE_NAMESPACE = "agents-of-this-install"
USERNAME = "system:serviceaccount:{namespace}:{name}"
# The kustomize path's operator, which the source file and the chart's copy both name.
KUSTOMIZE_OPERATOR = USERNAME.format(namespace="kubeagents-system", name="kubeagents-controller")
# The second name of the source file, which the sync script replaces in the chart's copy.
SOURCE_CHART_OPERATOR = USERNAME.format(namespace="kubeagents-system", name="kube-agents-operator-sa")
OPERATOR_CONTAINER_COMMAND = "/manager"
# The match condition of the chart's copy, with each run of white space as one space.
MATCH_CONDITION = "!(request.userInfo.username in [ '{kustomize}', '{release}'])"


def _template(*extra: str) -> list:
    """Every document `helm template` renders under CHART_SETS plus extra arguments."""
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART), "--namespace", RELEASE_NAMESPACE]
    for value in CHART_SETS:
        args += ["--set", value]
    args += list(extra)
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if isinstance(d, dict)]


def _policy_docs(docs: list) -> list:
    return [d for d in docs if d.get("kind") in POLICY_KINDS and d["metadata"]["name"] == POLICY_NAME]


def _operator_usernames(docs: list) -> list:
    """The user name of each Deployment of the render that runs the operator's manager."""
    names = []
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        pod = doc["spec"]["template"]["spec"]
        if any(OPERATOR_CONTAINER_COMMAND in (c.get("command") or []) for c in pod.get("containers") or []):
            names.append(USERNAME.format(namespace=doc["metadata"].get("namespace", RELEASE_NAMESPACE), name=pod["serviceAccountName"]))
    return names


class TheRecordPolicyIsRenderedForTheOperatorOfTheRelease(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def test_from_kubernetes_1_30_the_policy_and_a_binding_that_denies_render(self) -> None:
        docs = _policy_docs(_template("--kube-version", "1.30.0"))
        self.assertEqual(sorted(d["kind"] for d in docs), sorted(POLICY_KINDS))
        binding = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["spec"]["policyName"], POLICY_NAME)
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        self.assertNotIn("matchResources", binding["spec"])
        self.assertNotIn("paramRef", binding["spec"])
        policy = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicy")
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        # The status subresource alone: a rule on the main resource would examine each write of the object.
        self.assertEqual(
            policy["spec"]["matchConstraints"]["resourceRules"],
            [{"apiGroups": ["kubeagents.x-k8s.io"], "apiVersions": ["*"], "operations": ["UPDATE"], "resources": ["platformagents/status"]}],
        )

    def test_the_chart_copy_leaves_out_the_account_that_the_release_runs_the_operator_as(self) -> None:
        docs = _template("--kube-version", "1.30.0")
        operators = _operator_usernames(docs)
        self.assertEqual(operators, [USERNAME.format(namespace=RELEASE_NAMESPACE, name=f"{CHART_RELEASE}-operator-sa")])
        policy = next(d for d in _policy_docs(docs) if d["kind"] == "ValidatingAdmissionPolicy")
        (condition,) = policy["spec"]["matchConditions"]
        # The whole expression, so that one more name, a name of another form or one more clause
        # shows: exactly two accounts are out of the match, the kustomize path's operator and the
        # operator of this release.
        self.assertEqual(
            " ".join(condition["expression"].split()),
            MATCH_CONDITION.format(kustomize=KUSTOMIZE_OPERATOR, release=operators[0]),
        )

    def test_the_source_names_the_account_that_the_sync_script_replaces(self) -> None:
        # The substitution of hack/sync-chart-manifests.sh is on this exact text. If the source
        # loses it, the chart's copy keeps a fixed name, which does not follow the release name or
        # the release namespace.
        source = POLICY_SOURCE.read_text(encoding="utf-8")
        self.assertEqual(source.count(f"'{SOURCE_CHART_OPERATOR}'"), 1)
        self.assertEqual(source.count(f"'{KUSTOMIZE_OPERATOR}'"), 1)

    def test_below_kubernetes_1_30_is_refused_and_admission_policies_off_skips_it(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            _template("--kube-version", "1.29.0")
        self.assertIn("kubeVersion", ctx.exception.stderr)
        self.assertEqual(_policy_docs(_template("--kube-version", "1.31.0", "--set", "admissionPolicy.enabled=false")), [])


if __name__ == "__main__":
    unittest.main()
