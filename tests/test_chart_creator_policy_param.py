"""The AgentSchedule creator policy's param shape (#9233) renders only where the
API server serves the ScheduleRunners kind, so a helm upgrade that hasn't
applied crds/ keeps the paramless policy instead of a policy and binding that
fail to configure and refuse every AgentSchedule write. Policy and binding fall
back together: either one naming an unserved param kind fails on its own."""

import pathlib
import shutil
import subprocess
import unittest

import yaml

_CHART = pathlib.Path(__file__).resolve().parents[1] / "charts" / "kube-agents"
_SETS = [
    "--set", "platformAgent.harness.clusterName=c",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=p",
    # The creator policy needs ValidatingAdmissionPolicy v1 (Kubernetes 1.30).
    "--kube-version", "1.33.0",
]
_RUNNERS_API = "kubeagents.x-k8s.io/v1alpha1/ScheduleRunners"
_NAME = "kube-agents-agentschedule-creator"


def _creator_policy(*extra: str) -> tuple[dict, dict]:
    proc = subprocess.run(["helm", "template", "t", str(_CHART), *_SETS, *extra],
                          capture_output=True, text=True, check=True)
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d and d.get("metadata", {}).get("name") == _NAME]
    policy = [d for d in docs if d["kind"] == "ValidatingAdmissionPolicy"]
    binding = [d for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding"]
    assert len(policy) == 1 and len(binding) == 1, f"want one policy and one binding, got {len(policy)} and {len(binding)}"
    return policy[0], binding[0]


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartCreatorPolicyParamTest(unittest.TestCase):
    def test_the_param_shape_renders_where_the_kind_is_served(self):
        policy, binding = _creator_policy("--api-versions", _RUNNERS_API)
        self.assertEqual(policy["spec"]["paramKind"], {"apiVersion": "kubeagents.x-k8s.io/v1alpha1", "kind": "ScheduleRunners"})
        self.assertEqual(binding["spec"]["paramRef"], {"name": "kube-agents-schedule-runners", "parameterNotFoundAction": "Deny"})
        for rule in policy["spec"]["validations"]:
            self.assertIn("params.spec.usernames", rule["expression"])

    def test_the_paramless_policy_renders_where_it_isnt(self):
        policy, binding = _creator_policy()
        self.assertNotIn("paramKind", policy["spec"])
        self.assertNotIn("paramRef", binding["spec"])
        for rule in policy["spec"]["validations"]:
            self.assertNotIn("params", rule["expression"],
                             "a rule reading params under a paramless policy fails to compile")

    def test_both_shapes_exempt_the_releases_operator(self):
        for extra in ((), ("--api-versions", _RUNNERS_API)):
            policy, _ = _creator_policy(*extra)
            self.assertIn("system:serviceaccount:default:t-operator-sa", policy["spec"]["matchConditions"][0]["expression"])


if __name__ == "__main__":
    unittest.main()
