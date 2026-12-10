"""The chart's bound profile policy has the install's list and the release's two ServiceAccounts.

k8s-operator/config/admission/bound-profile-policy.yaml holds each write to a
profile with spec.targetShape to the principals that the install names, with
exceptions for two ServiceAccounts: the operator's for the status, for its own
finalizer and for the end-tier-drain annotation, and the pre-delete hook's for
a delete. The envtest runs the source
file, whose list is empty and which names the two ServiceAccounts of one
release. hack/sync-chart-manifests.sh writes the value
admissionPolicy.teamBindingPrincipals and the names of the chart's own release
into the chart's copy. This renders the chart and holds these things:

- the policy and its binding render under the admission values gate from
  Kubernetes 1.30, and not below it or with the gate off;
- the policy matches a create, a change and a delete of an AgentProfile, has
  one match condition, on the mark, and one rule;
- with no value of the install the list of principals is empty, and the policy
  still names the ServiceAccount that the chart's operator runs as and the one
  that the chart's pre-delete hook runs as, in the release's namespace;
- where the chart renders no pre-delete hook, the policy names no hook;
- a list from values reaches the policy with the same names, and it is the
  list of the TeamBinding policy;
- the chart puts neither of the two ServiceAccounts on the list of principals,
  for this policy or for the TeamBinding policy.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_bound_profile_policy.py' -v
"""

from __future__ import annotations

import ast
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
POLICY = "kube-agents-bound-profile"
TEAMBINDING_POLICY = "kube-agents-teambinding"
PRINCIPALS_KEY = "admissionPolicy.teamBindingPrincipals"
PRINCIPALS_VARIABLE = "principals"
OPERATORS_VARIABLE = "operators"
HOOKS_VARIABLE = "hooks"
MATCH_CONDITION = "is-a-bound-profile"
RULE = (
    "request.userInfo.username in variables.principals || "
    "(variables.isOperator && (variables.isStatusUpdate || variables.changesOnlyTheOperatorsFinalizerAndDrainAnnotation)) || "
    "(request.operation == 'DELETE' && request.userInfo.username in variables.hooks)"
)
# The first Kubernetes version that renders the policy.
GATE_VERSION = "1.30.0"
NAMESPACE = "install-ns"
# The operator of the kustomize path, which the source file and the chart's copy both name.
KUSTOMIZE_OPERATOR = "system:serviceaccount:kubeagents-system:kubeagents-controller"
OPERATOR_DEPLOYMENT = f"{CHART_RELEASE}-controller-manager"
HOOK_ANNOTATION = "helm.sh/hook"
PRE_DELETE = "pre-delete"
# The two ways to turn the chart's pre-delete hook off. The web console needs the agent, so the
# second one turns the console off too.
HOOK_OFF = ("platformAgent.cleanupHook.enabled=false",)
AGENT_OFF = ("platformAgent.enabled=false", "webConsole.enabled=false")
NAMES = [
    "ana@example.com",
    "system:serviceaccount:ci:deployer",
    "CORP\\ana",
    "o'brien \"ops\" <x&y>",
]


def _render(*extra: str) -> subprocess.CompletedProcess:
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART), "--namespace", NAMESPACE]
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


def _policy_objects(docs: list, name: str = POLICY) -> list:
    return [d for d in docs if d.get("kind", "").startswith("ValidatingAdmissionPolicy") and d["metadata"]["name"] == name]


def _policy(docs: list, name: str = POLICY) -> dict:
    policy = next((d for d in _policy_objects(docs, name) if d["kind"] == "ValidatingAdmissionPolicy"), None)
    if policy is None:
        raise AssertionError(f"the chart renders no {name} policy")
    return policy


def _variable(policy: dict, name: str) -> str:
    return {v["name"]: v["expression"] for v in policy["spec"]["variables"]}[name]


def _principals(policy: dict) -> list:
    """The list of the policy's `principals` variable, read as JSON."""
    return json.loads(_variable(policy, PRINCIPALS_VARIABLE))


def _names(policy: dict, variable: str) -> list:
    """A variable that is a CEL list of plain names in single quotes, which Python reads the same way."""
    return ast.literal_eval(_variable(policy, variable))


def _service_account_user(namespace: str, name: str) -> str:
    return f"system:serviceaccount:{namespace}:{name}"


def _operator_user(docs: list) -> str:
    """The user name of the ServiceAccount that the chart's operator Deployment runs as."""
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == OPERATOR_DEPLOYMENT)
    return _service_account_user(deployment["metadata"]["namespace"], deployment["spec"]["template"]["spec"]["serviceAccountName"])


def _pre_delete_jobs(docs: list) -> list:
    return [
        d
        for d in docs
        if d["kind"] == "Job" and d["metadata"].get("annotations", {}).get(HOOK_ANNOTATION) == PRE_DELETE
    ]


def _hook_user(docs: list) -> str:
    """The user name of the ServiceAccount that the chart's pre-delete hook Job runs as."""
    jobs = _pre_delete_jobs(docs)
    if len(jobs) != 1:
        raise AssertionError(f"the chart renders {len(jobs)} pre-delete hook Jobs, want 1")
    return _service_account_user(jobs[0]["metadata"]["namespace"], jobs[0]["spec"]["template"]["spec"]["serviceAccountName"])


class TheBoundProfilePolicyNamesTheInstallsPrincipalsAndTheReleasesTwoServiceAccounts(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def _docs(self, *extra: str) -> list:
        # A fixed version: the default of `helm template` is the one of the helm binary.
        return _documents("--kube-version", GATE_VERSION, *extra)

    def test_from_kubernetes_1_30_the_policy_and_its_binding_render(self) -> None:
        objects = _policy_objects(_documents("--kube-version", "1.30.0"))
        self.assertEqual(
            sorted(d["kind"] for d in objects), ["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"]
        )
        binding = next(d for d in objects if d["kind"] == "ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["spec"], {"policyName": POLICY, "validationActions": ["Deny"]})

    def test_below_kubernetes_1_30_or_with_admission_policies_off_it_is_skipped(self) -> None:
        self.assertEqual(_policy_objects(_documents("--kube-version", "1.29.0")), [])
        self.assertEqual(
            _policy_objects(_documents("--kube-version", "1.31.0", "--set", "admissionPolicy.enabled=false")), []
        )

    def test_it_matches_each_write_to_an_agentprofile_with_the_mark_and_has_one_rule(self) -> None:
        spec = _policy(self._docs())["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        self.assertEqual(
            spec["matchConstraints"],
            {
                "resourceRules": [
                    {
                        "apiGroups": ["kubeagents.x-k8s.io"],
                        "apiVersions": ["*"],
                        "operations": ["CREATE", "UPDATE", "DELETE"],
                        "resources": ["agentprofiles", "agentprofiles/*"],
                    }
                ]
            },
        )
        # A match condition is where a policy of this chart exempts an identity. This one has
        # one, and it reads the mark only.
        self.assertEqual([c["name"] for c in spec["matchConditions"]], [MATCH_CONDITION])
        self.assertNotIn("userInfo", spec["matchConditions"][0]["expression"])
        self.assertEqual([v["expression"] for v in spec["validations"]], [RULE])

    def test_with_no_value_it_names_the_operator_and_the_hook_of_the_release_and_no_principal(self) -> None:
        docs = self._docs()
        policy = _policy(docs)
        self.assertEqual(_principals(policy), [])
        self.assertEqual(_names(policy, OPERATORS_VARIABLE), [KUSTOMIZE_OPERATOR, _operator_user(docs)])
        self.assertEqual(_names(policy, HOOKS_VARIABLE), [_hook_user(docs)])
        self.assertEqual(_operator_user(docs), _service_account_user(NAMESPACE, f"{CHART_RELEASE}-operator-sa"))
        self.assertEqual(_hook_user(docs), _service_account_user(NAMESPACE, f"{CHART_RELEASE}-cr-cleanup"))

    def test_where_the_chart_renders_no_hook_the_policy_names_no_hook(self) -> None:
        for off in (HOOK_OFF, AGENT_OFF):
            with self.subTest(off=off):
                docs = self._docs(*(arg for value in off for arg in ("--set", value)))
                self.assertEqual(_pre_delete_jobs(docs), [])
                policy = _policy(docs)
                self.assertEqual(_names(policy, HOOKS_VARIABLE), [])
                self.assertEqual(_names(policy, OPERATORS_VARIABLE), [KUSTOMIZE_OPERATOR, _operator_user(docs)])

    def test_a_list_from_values_reaches_the_policy_and_is_the_list_of_the_teambinding_policy(self) -> None:
        docs = self._docs("--set-json", f"{PRINCIPALS_KEY}={json.dumps(NAMES)}")
        self.assertEqual(_principals(_policy(docs)), NAMES)
        self.assertEqual(_principals(_policy(docs, TEAMBINDING_POLICY)), NAMES)

    def test_the_chart_puts_neither_serviceaccount_on_a_list_of_principals(self) -> None:
        docs = self._docs("--set-json", f"{PRINCIPALS_KEY}={json.dumps(NAMES)}")
        own = {_operator_user(docs), _hook_user(docs), KUSTOMIZE_OPERATOR}
        for name in (POLICY, TEAMBINDING_POLICY):
            with self.subTest(policy=name):
                self.assertEqual(own & set(_principals(_policy(docs, name))), set())
        # The TeamBinding policy has no other variable, so it names neither of the two at all.
        self.assertEqual(
            [v["name"] for v in _policy(docs, TEAMBINDING_POLICY)["spec"]["variables"]], [PRINCIPALS_VARIABLE]
        )


if __name__ == "__main__":
    unittest.main()
