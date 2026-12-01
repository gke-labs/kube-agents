"""The chart's AgentSchedule creator policy exempts only the operator the chart runs.

k8s-operator/config/admission/agentschedule-creator-policy.yaml refuses anyone
but the operator who sets or changes a user AgentSchedule's creator
annotations. The envtest runs the source file, whose operator identities are the
kustomize path's; the chart's copy has hack/sync-chart-manifests.sh substitute
the release's. This renders the chart and holds three things:

- the exempt chart username is the operator Deployment's own ServiceAccount, so
  a renamed ServiceAccount can't leave the policy exempting some other name;
- the policy exempts exactly two usernames, the kustomize path's operator and
  that one, and so no other identity (the broker's included) can name a creator;
- the operator Deployment carries A2A_AGENTSCHEDULE_CREATOR_POLICY=true exactly
  when the chart renders the policy, since the operator admits no user schedule
  without it.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_agentschedule_creator_policy.py' -v
"""

from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import HELM, rendered_chart  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the policy would pass unread on a runner. Install helm rather than skipping."
POLICY = "kube-agents-agentschedule-creator"
SIGNAL = "A2A_AGENTSCHEDULE_CREATOR_POLICY"
KUSTOMIZE_OPERATOR = "system:serviceaccount:kubeagents-system:kubeagents-controller"


class TheCreatorPolicyExemptsOnlyTheChartsOperator(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")
        self.docs = rendered_chart()
        self.policy = next(
            (d for d in self.docs if d.get("kind") == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == POLICY),
            None,
        )
        # templates/operator-deployment.yaml: <release>-controller-manager.
        self.operator = next(
            (d for d in self.docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-controller-manager")),
            None,
        )
        self.assertIsNotNone(self.operator, "the chart renders no operator Deployment")

    def test_the_policy_exempts_the_operator_deployments_service_account_and_nobody_else(self) -> None:
        self.assertIsNotNone(self.policy, f"the chart renders no {POLICY} policy")
        sa = self.operator["spec"]["template"]["spec"]["serviceAccountName"]
        namespace = self.operator["metadata"].get("namespace", "default")
        username = f"system:serviceaccount:{namespace}:{sa}"
        conditions = self.policy["spec"]["matchConditions"]
        self.assertEqual(len(conditions), 1, "the policy should have one match condition, the operator's exemption")
        exempt = re.findall(r"'([^']*)'", conditions[0]["expression"])
        self.assertEqual(sorted(exempt), sorted([KUSTOMIZE_OPERATOR, username]))

    def test_the_operator_is_told_the_policy_was_rendered(self) -> None:
        self.assertIsNotNone(self.policy, f"the chart renders no {POLICY} policy")
        container = next(c for c in self.operator["spec"]["template"]["spec"]["containers"] if c["name"] == "manager")
        env = {e["name"]: e.get("value") for e in container.get("env", [])}
        self.assertEqual(env.get(SIGNAL), "true", f"the chart renders {POLICY} but doesn't set {SIGNAL} on the operator")

    def test_with_admission_policies_off_neither_the_policy_nor_the_signal_renders(self) -> None:
        docs = rendered_chart(("admissionPolicy.enabled=false",))
        self.assertFalse(
            any(d.get("kind") == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == POLICY for d in docs),
            f"{POLICY} renders with admissionPolicy.enabled=false",
        )
        operator = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-controller-manager"))
        container = next(c for c in operator["spec"]["template"]["spec"]["containers"] if c["name"] == "manager")
        self.assertNotIn(SIGNAL, [e["name"] for e in container.get("env", [])], f"{SIGNAL} is set with no policy rendered")


if __name__ == "__main__":
    unittest.main()
