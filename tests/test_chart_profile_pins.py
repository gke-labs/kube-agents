"""The chart tells the operator which profile pins ship, and the operator's copy of each pin is the chart's.

The operator uses the credential broker's helper routes, and runs AgentSchedules
on the helpers profile, only while the admission policy that pins the helpers
profile is in force, and runs no AgentSchedule on the fleet-audit profile (its
built-ins render suspended) while the policy that pins that profile is expected
and not in force (k8s-operator/internal/controller/platformagent_profile_pins.go).
For fleet-audit, "expected" is a reserved entry of the PlatformAgent's
spec.deployment.env that charts/kube-agents/templates/platform-agent-cr.yaml
sets under the guard the policy renders under; for helpers it is the helper
route switches, which the chart sets under its policy's guard. This holds:

- each expectation is on the PlatformAgent, a regular resource, exactly where
  its policy renders, also in a render of regular resources alone, and the
  helpers pin has no entry of its own;
- no value sets or clears an entry: platformAgent.deployment.env and
  operator.extraEnv naming one fail the render;
- the names in the operator's source are the chart's: the entries, the policies
  and the ClusterRole rule that reads the policies by name;
- the operator's copy of each policy's match conditions, image variables and
  image rules (the raw-string constants in platformagent_profile_pins.go) is
  the render.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_profile_pins.py' -v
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
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the pins would pass unread on a runner. Install helm rather than skipping."
OPERATOR_SOURCE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_profile_pins.go"
TEMPLATES = REPO_ROOT / CHART / "templates"
NAMESPACE = "kubeagents-system"
ADMISSION_GROUP = "admissionregistration.k8s.io"
POLICY_RESOURCES = ["validatingadmissionpolicies", "validatingadmissionpolicybindings"]
HOOK_ANNOTATION = "helm.sh/hook"
# The entry the helpers pin had before its route switches became its
# expectation: nothing renders it.
DROPPED_HELPERS_ENTRY = "KUBEAGENTS_HELPERS_PROFILE_PIN_EXPECTED"
# The pins with an entry of their own, reserved from values.
PINS_WITH_ENTRY = ("fleet-audit",)
# Each pin: the operator's constant names for its expectation (the entry, or
# for helpers the helper route switch) and its policy, and the define its guard
# is.
PINS = {
    "helpers": ("helperRoutesSaRoleWatchEnv", "helpersProfilePinPolicyName", "kube-agents.helpersScriptPinShips"),
    "fleet-audit": ("fleetAuditProfilePinExpectedEnv", "fleetAuditProfilePinPolicyName", "kube-agents.fleetAuditPinShips"),
}
# The templates that render under each pin's guard: its policy, the
# PlatformAgent, and for helpers the operator's image repositories.
GUARD_CALLERS = {
    "helpers": ["helpers-script-paths-admission-policy.yaml", "operator-deployment.yaml", "platform-agent-cr.yaml"],
    "fleet-audit": ["fleet-audit-admission-policy.yaml", "platform-agent-cr.yaml"],
}
# (sets, kube version, whether the pins ship).
GUARD_CASES = (
    ((), None, True),
    (("admissionPolicy.enabled=false",), None, False),
    ((), "1.29.0", False),
    ((), "1.30.0", True),
    (("admissionPolicy.enabled=false",), "1.30.0", False),
    (("profiles.helpers.enabled=true", "profiles.fleetAudit.enabled=true"), "1.29.0", False),
    (("profiles.helpers.enabled=true", "profiles.fleetAudit.enabled=true"), None, True),
)
VALUE_CASES = {
    "default": (),
    "registry": ("global.imageRegistry=registry.example.com:5000/mirror/",),
}
CONST_RE = re.compile(r'^\s*(\w+)\s*=\s*"([^"]*)"\s*$', re.MULTILINE)
RAW_CONST_RE = re.compile(r"^\s*(profilePin\w+)\s*=\s*`([^`]*)`\s*$", re.MULTILINE)


def go_constants() -> dict[str, str]:
    """The string constants of the operator's pins file, raw and interpreted."""
    text = OPERATOR_SOURCE.read_text(encoding="utf-8")
    found = dict(CONST_RE.findall(text))
    found.update(RAW_CONST_RE.findall(text))
    return found


def fold(expr: str) -> str:
    """normalizeCEL: whitespace runs folded to one space."""
    return " ".join(expr.split())


def render(*sets: str, kube: str | None = None, regular_only: bool = False) -> subprocess.CompletedProcess:
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART), "--namespace", NAMESPACE]
    if regular_only:
        args.append("--no-hooks")
    if kube:
        args += ["--kube-version", kube]
    for value in (*CHART_SETS, *sets):
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True)


def docs_of(out: subprocess.CompletedProcess) -> list:
    return [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]


def named(docs: list, kind: str, name: str) -> list:
    return [d for d in docs if d.get("kind") == kind and d.get("metadata", {}).get("name") == name]


def agent_env(docs: list) -> dict[str, str | None]:
    agents = [d for d in docs if d.get("kind") == "PlatformAgent"]
    if len(agents) != 1:
        raise AssertionError(f"want one PlatformAgent in the render, got {len(agents)}")
    return {e["name"]: e.get("value") for e in (agents[0]["spec"].get("deployment") or {}).get("env") or []}


class TheProfilePinsAreTheChartsAndTheOperatorsAlike(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")
        self.constants = go_constants()

    def entry(self, pin: str) -> str:
        return self.constants[PINS[pin][0]]

    def policy(self, pin: str) -> str:
        return self.constants[PINS[pin][1]]

    def test_each_entry_is_on_the_regular_platform_agent_exactly_where_its_policy_renders(self) -> None:
        for sets, kube, ships in GUARD_CASES:
            for regular_only in (True, False):
                with self.subTest(sets=sets, kube=kube, regular_only=regular_only):
                    out = render(*sets, kube=kube, regular_only=regular_only)
                    self.assertEqual(0, out.returncode, out.stderr)
                    docs = docs_of(out)
                    env = agent_env(docs)
                    agent = next(d for d in docs if d.get("kind") == "PlatformAgent")
                    self.assertNotIn(HOOK_ANNOTATION, (agent["metadata"].get("annotations") or {}), "the PlatformAgent must be a regular resource")
                    for pin in PINS:
                        policies = named(docs, "ValidatingAdmissionPolicy", self.policy(pin)) + named(docs, "ValidatingAdmissionPolicyBinding", self.policy(pin))
                        self.assertEqual(2 if ships else 0, len(policies), pin)
                        self.assertEqual("1" if ships else None, env.get(self.entry(pin)), pin)
                    self.assertNotIn(DROPPED_HELPERS_ENTRY, env)

    def test_each_guard_is_one_define(self) -> None:
        for pin, (_, _, define) in PINS.items():
            with self.subTest(pin=pin):
                callers = sorted(f.name for f in TEMPLATES.iterdir() if f.is_file() and f'include "{define}"' in f.read_text())
                self.assertEqual(GUARD_CALLERS[pin], callers)
                if pin not in PINS_WITH_ENTRY:
                    continue
                setters = sorted(f.name for f in TEMPLATES.iterdir() if f.is_file() and f'"{self.entry(pin)}"' in f.read_text())
                self.assertEqual(["_helpers.tpl"], setters, f"{self.entry(pin)} is set outside the reserved list")

    def test_no_value_sets_or_clears_an_entry(self) -> None:
        for pin in PINS_WITH_ENTRY:
            name = self.entry(pin)
            for policy_on in ("true", "false"):
                for value in ("1", "0", ""):
                    for path, message in (
                        ("platformAgent.deployment.env", f"platformAgent.deployment.env sets {name}"),
                        ("operator.extraEnv", f"operator.extraEnv sets {name}"),
                    ):
                        with self.subTest(pin=pin, path=path, value=value, policy_on=policy_on):
                            out = render(f"{path}[0].name={name}", f"{path}[0].value={value}", f"admissionPolicy.enabled={policy_on}")
                            self.assertNotEqual(0, out.returncode, f"{path} naming {name} rendered")
                            self.assertIn(message, out.stderr)
            with self.subTest(pin=pin, path="platformAgent.deployment.env valueFrom"):
                out = render(
                    f"platformAgent.deployment.env[0].name={name}",
                    "platformAgent.deployment.env[0].valueFrom.configMapKeyRef.name=x",
                    "platformAgent.deployment.env[0].valueFrom.configMapKeyRef.key=y",
                )
                self.assertNotEqual(0, out.returncode)
                self.assertIn(f"platformAgent.deployment.env sets {name}", out.stderr)

    def test_the_reserved_list_is_the_operators_names(self) -> None:
        tpl = (TEMPLATES / "_helpers.tpl").read_text()
        block = tpl.split('define "kube-agents.profilePinExpectedEnvNames"', 1)[1].split("{{- end }}", 1)[0]
        self.assertEqual([self.entry(pin) for pin in PINS_WITH_ENTRY], re.findall(r'"([A-Z_]+)"', block))
        self.assertNotIn(DROPPED_HELPERS_ENTRY, " ".join(f.read_text() for f in TEMPLATES.iterdir() if f.is_file()))

    def test_the_operators_cluster_role_reads_each_policy_by_name(self) -> None:
        docs = docs_of(render(kube="1.30.0"))
        for pin in PINS:
            with self.subTest(pin=pin):
                rules = [
                    rule
                    for d in docs
                    if d.get("kind") == "ClusterRole"
                    for rule in d.get("rules") or []
                    if ADMISSION_GROUP in rule.get("apiGroups", []) and self.policy(pin) in rule.get("resourceNames", [])
                ]
                self.assertEqual(1, len(rules), rules)
                self.assertEqual(POLICY_RESOURCES, sorted(rules[0]["resources"]))
                self.assertEqual(["get"], rules[0]["verbs"])
                self.assertEqual([self.policy(pin)], rules[0]["resourceNames"])

    def test_the_operators_copy_of_each_policy_is_the_render(self) -> None:
        c = self.constants
        held_variables = {
            "imageSuffix": c["profilePinCELStringLiteralFormat"].replace("%s", c["profilePinImageSuffix"]),
            "harnessImage": c["profilePinHarnessImageVariable"],
            "personaImage": c["profilePinPersonaImageVariable"],
        }
        for case, sets in VALUE_CASES.items():
            docs = docs_of(render(*sets))
            for pin in PINS:
                with self.subTest(case=case, pin=pin):
                    policies = named(docs, "ValidatingAdmissionPolicy", self.policy(pin))
                    bindings = named(docs, "ValidatingAdmissionPolicyBinding", self.policy(pin))
                    self.assertEqual((1, 1), (len(policies), len(bindings)))
                    spec = policies[0]["spec"]
                    self.assertEqual("Fail", spec["failurePolicy"])
                    conditions = [(m["name"], fold(m["expression"])) for m in spec["matchConditions"]]
                    self.assertEqual(
                        [
                            (c["profilePinNameConditionNameFormat"] % pin, c["profilePinNameConditionFormat"] % pin),
                            (c["profilePinNamespaceConditionName"], c["profilePinNamespaceCondition"] % NAMESPACE),
                            (c["profilePinFinalizerConditionName"], c["profilePinFinalizerCondition"]),
                        ],
                        conditions,
                    )
                    variables = {v["name"]: fold(v["expression"]) for v in spec["variables"]}
                    for name, expr in held_variables.items():
                        self.assertEqual(expr, variables.get(name), name)
                    rules = [fold(v["expression"]) for v in spec["validations"]]
                    self.assertIn(c["profilePinHarnessImageRule"], rules)
                    self.assertIn(c["profilePinPersonaImageRule"], rules)
                    binding = bindings[0]["spec"]
                    self.assertEqual(self.policy(pin), binding["policyName"])
                    self.assertIn("Deny", binding["validationActions"])
                    self.assertNotIn("matchResources", binding)
                    self.assertNotIn("paramRef", binding)


if __name__ == "__main__":
    unittest.main()
