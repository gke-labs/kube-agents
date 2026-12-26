"""The chart's fleet-audit profile admission policy pins what the chart's fleet-audit profile is (#10332).

charts/kube-agents/templates/fleet-audit-admission-policy.yaml refuses an AgentProfile named
fleet-audit in the release's namespace whose parameters are other than dry_run (and optionally
report_only, neither required), that sets a clusterRef, repositoryReads, scriptsOnly, tools,
scripts, bus topics or a ServiceAccount of its own, that lists a tier other than read or
unattended, or whose harness or persona image is outside the repository the chart renders for
the profile. It is chart-native: the repositories come from the profile's own values. This
renders the chart under default and registry-overridden values and holds, for each, the policy's
pins equal to the rendered fleet-audit profile, so the chart can't refuse its own profile; holds
the envtest's rendered copies of the policy and of the profile
(k8s-operator/internal/controller/testdata/fleet-audit-{policy,profile}-*.yaml) equal to the
render; holds the policy to the admissionPolicy gate the chart's other policies share; and holds
that the profile still renders where the policy does not ship.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_fleet_audit_policy.py' -v
Rewrite the envtest's copies after a template change:
  UPDATE_FLEET_AUDIT_POLICY_TESTDATA=1 python3 -m unittest discover -s tests -p 'test_chart_fleet_audit_policy.py'
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_SETS, HELM, REPO_ROOT, rendered_chart  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the policy would pass unread on a runner. Install helm rather than skipping."
UPDATE_ENV = "UPDATE_FLEET_AUDIT_POLICY_TESTDATA"
POLICY = "kube-agents-fleet-audit-shape"
PROFILE = "fleet-audit"
ENABLED = "profiles.fleetAudit.enabled=true"
POLICY_TEMPLATE = "templates/fleet-audit-admission-policy.yaml"
PROFILES_TEMPLATE = "templates/profiles.yaml"
# The envtest's namespace (fleetAuditPolicyNamespace): the policy matches the release's own.
NAMESPACE = "kubeagents-system"
TESTDATA = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "testdata"
DEFAULT_WORKER = "ghcr.io/gke-labs/kube-agents/a2a-worker"
DEFAULT_PERSONA = "ghcr.io/gke-labs/kube-agents/persona-fleet-audit"
PARAMETERS = {"dry_run", "report_only"}
TIERS = {"read", "unattended"}
# Each case: its values, and the repositories the policy and the profile must both name.
CASES = {
    "default": ((), DEFAULT_WORKER, DEFAULT_PERSONA),
    "registry": (
        ("global.imageRegistry=registry.example.com:5000/mirror/",),
        "registry.example.com:5000/mirror/a2a-worker",
        "registry.example.com:5000/mirror/persona-fleet-audit",
    ),
}
# What the policy admits after the repository: a tag, a sha256 digest, or both.
IMAGE_SUFFIX = re.compile(r"(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?\Z")


def named(docs: list, kind: str, name: str) -> list:
    return [d for d in docs if d.get("kind") == kind and d.get("metadata", {}).get("name") == name]


def variables(policy: dict) -> dict[str, str]:
    return {v["name"]: v["expression"] for v in policy["spec"]["variables"]}


def in_repository(image: str, repository: str) -> bool:
    """The policy's image check, as written in its CEL."""
    return len(image) > len(repository) and image.startswith(repository) and bool(IMAGE_SUFFIX.match(image[len(repository):]))


def helm(template: str, sets: tuple[str, ...]) -> str:
    args = [HELM, "template", "t", str(REPO_ROOT / CHART), "--namespace", NAMESPACE, "--show-only", template]
    for value in (*CHART_SETS, *sets):
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout


def policy_text(sets: tuple[str, ...]) -> str:
    out = helm(POLICY_TEMPLATE, sets)
    return "".join(line for line in out.splitlines(keepends=True) if not line.startswith("# Source: "))


def profile_text(sets: tuple[str, ...]) -> str:
    """The rendered fleet-audit AgentProfile document alone, as helm writes it."""
    out = helm(PROFILES_TEMPLATE, (ENABLED, *sets))
    found = []
    for doc in re.split(r"(?m)^---\n", out):
        body = "".join(line for line in doc.splitlines(keepends=True) if not line.startswith("# "))
        parsed = yaml.safe_load(body) if body.strip() else None
        if isinstance(parsed, dict) and parsed.get("kind") == "AgentProfile" and parsed["metadata"]["name"] == PROFILE:
            found.append(body)
    if len(found) != 1:
        raise AssertionError(f"expected one AgentProfile/{PROFILE} in the render, found {len(found)}")
    return found[0]


class TheFleetAuditShapePolicy(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def render(self, *sets: str, kube: str | None = None) -> subprocess.CompletedProcess:
        args = [HELM, "template", "t", str(REPO_ROOT / CHART)]
        if kube:
            args += ["--kube-version", kube]
        for value in (*CHART_SETS, *sets):
            args += ["--set", value]
        return subprocess.run(args, capture_output=True, text=True)

    def docs(self, *sets: str, kube: str | None = None) -> list:
        out = self.render(*sets, kube=kube)
        self.assertEqual(0, out.returncode, out.stderr)
        return [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]

    def test_the_pins_are_the_chart_profiles_under_each_set_of_values(self) -> None:
        for case, (sets, worker, persona) in CASES.items():
            with self.subTest(case=case):
                docs = rendered_chart((ENABLED, *sets))
                policies = named(docs, "ValidatingAdmissionPolicy", POLICY)
                self.assertEqual(1, len(policies), f"the chart renders no {POLICY} policy")
                self.assertEqual(1, len(named(docs, "ValidatingAdmissionPolicyBinding", POLICY)))
                self.assertEqual("Fail", policies[0]["spec"]["failurePolicy"])
                found = variables(policies[0])
                self.assertEqual((worker, persona), (json.loads(found["harnessRepository"]), json.loads(found["personaRepository"])))
                profile = named(docs, "AgentProfile", PROFILE)
                self.assertEqual(1, len(profile))
                spec = profile[0]["spec"]
                params = spec.get("parameters") or []
                self.assertIn("dry_run", {p["name"] for p in params})
                self.assertLessEqual({p["name"] for p in params}, PARAMETERS)
                self.assertFalse(any(p.get("required") for p in params), params)
                for key in ("clusterRef", "repositoryReads", "scriptsOnly", "tools", "scripts", "bus"):
                    self.assertNotIn(key, spec, f"the chart's fleet-audit profile renders {key}")
                self.assertFalse((spec.get("identity") or {}).get("serviceAccountName"))
                self.assertLessEqual(set(spec["allowedTiers"]), TIERS)
                self.assertTrue(in_repository(spec["harness"]["image"], worker), spec["harness"]["image"])
                self.assertTrue(in_repository(spec["persona"]["image"], persona), spec["persona"]["image"])
                conditions = {c["name"]: c["expression"] for c in policies[0]["spec"]["matchConditions"]}
                self.assertEqual(["is-the-fleet-audit-profile", "is-this-releases-namespace", "is-not-a-finalizer-removal"], list(conditions))
                self.assertEqual(f"object.metadata.namespace == '{profile[0]['metadata']['namespace']}'", conditions["is-this-releases-namespace"])

    def test_the_policy_is_rendered_whether_or_not_the_profile_is(self) -> None:
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                docs = self.docs(f"profiles.fleetAudit.enabled={enabled}")
                self.assertEqual(1 if enabled == "true" else 0, len(named(docs, "AgentProfile", PROFILE)))
                policy = named(docs, "ValidatingAdmissionPolicy", POLICY)
                self.assertEqual(1, len(policy))
                self.assertEqual(1, len(named(docs, "ValidatingAdmissionPolicyBinding", POLICY)))
                self.assertEqual(DEFAULT_WORKER, json.loads(variables(policy[0])["harnessRepository"]))

    def test_it_ships_only_with_admission_policies_on_kubernetes_1_30_or_later(self) -> None:
        for sets, kube, ships in (
            ((), None, True),
            ((), "1.30.0", True),
            ((), "1.29.0", False),
            (("admissionPolicy.enabled=false",), None, False),
            (("admissionPolicy.enabled=false",), "1.30.0", False),
        ):
            with self.subTest(sets=sets, kube=kube):
                docs = self.docs(*sets, kube=kube)
                policy = named(docs, "ValidatingAdmissionPolicy", POLICY) + named(docs, "ValidatingAdmissionPolicyBinding", POLICY)
                self.assertEqual(2 if ships else 0, len(policy))

    def test_the_profile_still_renders_where_the_policy_does_not_ship(self) -> None:
        # Built-in schedules run on the fleet-audit profile on these installs
        # today: the policy is not a precondition of the profile.
        for sets, kube in ((("admissionPolicy.enabled=false",), None), ((), "1.29.0")):
            with self.subTest(sets=sets, kube=kube):
                docs = self.docs(ENABLED, *sets, kube=kube)
                self.assertEqual([], named(docs, "ValidatingAdmissionPolicy", POLICY))
                profile = named(docs, "AgentProfile", PROFILE)
                self.assertEqual(1, len(profile))
                self.assertTrue(profile[0]["spec"]["delegates"])

    def test_its_repositories_follow_the_profiles_values(self) -> None:
        docs = self.docs(
            "global.imageRegistry=mirror.example/m",
            "profiles.fleetAudit.persona.image.repository=registry.example/team/persona-x",
        )
        found = variables(named(docs, "ValidatingAdmissionPolicy", POLICY)[0])
        self.assertEqual("mirror.example/m/a2a-worker", json.loads(found["harnessRepository"]))
        self.assertEqual("mirror.example/m/persona-x", json.loads(found["personaRepository"]))

    def test_the_tier_ceiling_is_written_in_the_policy_not_read_from_values(self) -> None:
        # values.schema.json already holds profiles.fleetAudit.allowedTiers to
        # read and unattended; the policy's list holds a profile written
        # outside helm, and changing the values doesn't move it.
        docs = self.docs("profiles.fleetAudit.allowedTiers={read}")
        policy = named(docs, "ValidatingAdmissionPolicy", POLICY)[0]
        tiers = [v["expression"] for v in policy["spec"]["validations"] if "allowedTiers" in v["expression"]]
        self.assertEqual(["!has(object.spec.allowedTiers) || object.spec.allowedTiers.all(t, t in ['read', 'unattended'])"], tiers)

    def test_the_image_check_refuses_another_repository(self) -> None:
        # The rendered policy's own suffix pattern, so the cases below test the
        # template, not only this file's copy of it (CEL's matches() is RE2,
        # which this pattern reads the same in Python).
        policy = named(self.docs(), "ValidatingAdmissionPolicy", POLICY)[0]
        rendered = next(v["expression"] for v in policy["spec"]["variables"] if v["name"] == "imageSuffix")
        self.assertEqual("'^" + IMAGE_SUFFIX.pattern.removesuffix("\\Z") + "$'", rendered.strip())
        digest = "@sha256:" + "0" * 64
        for image in (DEFAULT_WORKER + ":1", DEFAULT_WORKER + digest, DEFAULT_WORKER + ":1" + digest):
            self.assertTrue(in_repository(image, DEFAULT_WORKER), image)
        for image in (DEFAULT_WORKER, DEFAULT_WORKER + "-evil:1", DEFAULT_WORKER + "/sub:1", DEFAULT_WORKER + ":1/x", "x" + DEFAULT_WORKER + ":1"):
            self.assertFalse(in_repository(image, DEFAULT_WORKER), image)

    def test_the_envtest_runs_the_render(self) -> None:
        update = os.environ.get(UPDATE_ENV) == "1"
        for case, (sets, _, _) in CASES.items():
            for kind, text, docs in (
                ("policy", policy_text(sets), 2),
                ("profile", profile_text(sets), 1),
            ):
                with self.subTest(case=case, kind=kind):
                    path = TESTDATA / f"fleet-audit-{kind}-{case}.yaml"
                    if update:
                        path.write_text(text, encoding="utf-8")
                    self.assertEqual(text, path.read_text(encoding="utf-8"), f"{path} is not the chart's render; rerun with {UPDATE_ENV}=1")
                    self.assertEqual(docs, len([d for d in yaml.safe_load_all(text) if d]))


if __name__ == "__main__":
    unittest.main()
