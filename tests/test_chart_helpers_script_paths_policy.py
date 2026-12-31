"""The chart's helpers profile admission policy pins what the chart's helpers profile is (#5622).

charts/kube-agents/templates/helpers-script-paths-admission-policy.yaml refuses an
AgentProfile named helpers whose entry for a pinned script (sa-role-watch,
upgrade-readiness-watch, listing-none-watch or eod-event-watcher-daily-report) names another path than the worker image's, whose spec.scriptsOnly is not true, that lists spec.tools, or whose harness or persona
image is outside the repository the chart renders for the profile. It is chart-native:
the repositories come from the profile's own values. This renders the chart under
default, registry-overridden and customized values and holds, for each, the policy's
pins equal to the rendered helpers profile, so the chart can't refuse its own profile;
holds the envtest's rendered copies (k8s-operator/internal/controller/testdata/
helpers-script-paths-policy-*.yaml) equal to the render; holds the policy to the
admissionPolicy gate the chart's other policies share; and holds the operator's
KUBE_AGENTS_PROFILE_PINS (kube-agents.profilePins) to the policy's pins.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_helpers_script_paths_policy.py' -v
Rewrite the envtest's copies after a template change:
  UPDATE_HELPERS_POLICY_TESTDATA=1 python3 -m unittest discover -s tests -p 'test_chart_helpers_script_paths_policy.py'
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
UPDATE_ENV = "UPDATE_HELPERS_POLICY_TESTDATA"
POLICY = "kube-agents-helpers-script-paths"
SWITCH = "CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES"
# The operator's pin document (kube-agents.profilePins, profilePinsEnv): what it
# checks a gated row's live profile against, keyed by profile name (#9905).
OPERATOR_PINS_ENV = "KUBE_AGENTS_PROFILE_PINS"
# The variable it replaced, which operator.extraEnv may not set either.
OLD_OPERATOR_REPOS_ENV = "HELPERS_PROFILE_IMAGE_REPOSITORIES"
CONTROLLER = REPO_ROOT / "k8s-operator" / "internal" / "controller"
# The upgrade-readiness watch's switch (#5622), set under the same guard.
UR_SWITCH = "CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES"
# The listing-none watch's switch (#5622, I-1030), set under the same guard.
LN_SWITCH = "CREDENTIAL_PROXY_LISTING_NONE_WATCH_ROUTES"
# The broker's weekday recap read switch (#10605), set under the same guard.
EOD_SWITCH = "CREDENTIAL_PROXY_EOD_REPORT_ROUTES"
SWITCHES = (SWITCH, UR_SWITCH, LN_SWITCH, EOD_SWITCH)
TEMPLATE = "templates/helpers-script-paths-admission-policy.yaml"
TESTDATA = CONTROLLER / "testdata"
SCRIPT_PATH = "/opt/kube-agents/scripts/helpers/sa_role_watch.py"
UR_SCRIPT_PATH = "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"
LN_SCRIPT_PATH = "/opt/kube-agents/scripts/helpers/listing_none_watch.py"
MD_SCRIPT_PATH = "/opt/kube-agents/scripts/helpers/memory_dream_row.py"
EOD_SCRIPT_PATH = "/opt/kube-agents/scripts/helpers/eod_report_generator.py"
DEFAULT_WORKER = "ghcr.io/gke-labs/kube-agents/a2a-worker"
DEFAULT_PERSONA = "ghcr.io/gke-labs/kube-agents/persona-helpers"
# Each case: its values, and the repositories the policy and the profile must both name.
CASES = {
    "default": ((), DEFAULT_WORKER, DEFAULT_PERSONA),
    "registry": (
        ("global.imageRegistry=registry.example.com:5000/mirror/",),
        "registry.example.com:5000/mirror/a2a-worker",
        "registry.example.com:5000/mirror/persona-helpers",
    ),
    "custom": (
        (
            "profiles.helpers.harness.image.repository=example.com/team/worker",
            "profiles.helpers.persona.image.repository=example.com/team/helpers-persona",
            "profiles.helpers.harness.image.tag=7.0.1",
        ),
        "example.com/team/worker",
        "example.com/team/helpers-persona",
    ),
}
# What the policy admits after the repository: a tag, a sha256 digest, or both.
IMAGE_SUFFIX = re.compile(r"(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?\Z")


def named(docs: list, kind: str, name: str) -> list:
    return [d for d in docs if d.get("kind") == kind and d.get("metadata", {}).get("name") == name]


def variables(policy: dict) -> dict[str, str]:
    return {v["name"]: v["expression"] for v in policy["spec"]["variables"]}


def pinned_map(policy: dict) -> dict[str, str]:
    return dict(re.findall(r"'([^']+)':\s*'([^']+)'", variables(policy)["pinned"]))


def in_repository(image: str, repository: str) -> bool:
    """The policy's image check, as written in its CEL."""
    return len(image) > len(repository) and image.startswith(repository) and bool(IMAGE_SUFFIX.match(image[len(repository):]))


def policy_text(sets: tuple[str, ...]) -> str:
    # The envtest's namespace (helpersScriptPathsNamespace): the policy matches the release's own.
    args = [HELM, "template", "t", str(REPO_ROOT / CHART), "--namespace", "kubeagents-system", "--show-only", TEMPLATE]
    for value in (*CHART_SETS, *sets):
        args += ["--set", value]
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    return "".join(line for line in out.splitlines(keepends=True) if not line.startswith("# Source: "))


class TheHelpersScriptPathsPolicy(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def test_the_pins_are_the_chart_profiles_under_each_set_of_values(self) -> None:
        for case, (sets, worker, persona) in CASES.items():
            with self.subTest(case=case):
                docs = rendered_chart(("profiles.helpers.enabled=true", *sets))
                policies = named(docs, "ValidatingAdmissionPolicy", POLICY)
                self.assertEqual(1, len(policies), f"the chart renders no {POLICY} policy")
                self.assertEqual(1, len(named(docs, "ValidatingAdmissionPolicyBinding", POLICY)))
                found = variables(policies[0])
                pinned = pinned_map(policies[0])
                self.assertEqual({"sa-role-watch": SCRIPT_PATH, "upgrade-readiness-watch": UR_SCRIPT_PATH, "listing-none-watch": LN_SCRIPT_PATH, "memory-dream": MD_SCRIPT_PATH, "eod-event-watcher-daily-report": EOD_SCRIPT_PATH}, pinned)
                self.assertEqual((worker, persona), (json.loads(found["harnessRepository"]), json.loads(found["personaRepository"])))
                # The refusal names every pinned script, from the same define.
                path_message = policies[0]["spec"]["validations"][0]["message"]
                for name in pinned:
                    self.assertIn(name, path_message)
                profile = named(docs, "AgentProfile", "helpers")
                self.assertEqual(1, len(profile))
                spec = profile[0]["spec"]
                scripts = {s["name"]: s["path"] for s in spec["scripts"]}
                self.assertEqual(SCRIPT_PATH, scripts["sa-role-watch"])
                # The profile lists listing-none-watch at its pinned path, as the
                # worker image ships it.
                self.assertEqual(LN_SCRIPT_PATH, scripts["listing-none-watch"])
                self.assertEqual(EOD_SCRIPT_PATH, scripts["eod-event-watcher-daily-report"])
                # Pinned before the profile carries it: an entry by that name
                # must have that path, whoever adds it.
                self.assertEqual(UR_SCRIPT_PATH, scripts.get("upgrade-readiness-watch", UR_SCRIPT_PATH))
                self.assertIs(True, spec["scriptsOnly"])
                self.assertNotIn("tools", spec)
                self.assertTrue(in_repository(spec["harness"]["image"], worker), spec["harness"]["image"])
                self.assertTrue(in_repository(spec["persona"]["image"], persona), spec["persona"]["image"])
                conditions = {c["name"]: c["expression"] for c in policies[0]["spec"]["matchConditions"]}
                self.assertEqual(["is-the-helpers-profile", "is-this-releases-namespace", "is-not-a-finalizer-removal"], list(conditions))
                # The policy matches the namespace the chart's helpers profile is in, and no other.
                self.assertEqual(f"object.metadata.namespace == '{profile[0]['metadata']['namespace']}'", conditions["is-this-releases-namespace"])

    def test_the_policy_is_rendered_with_the_helpers_profile_off(self) -> None:
        # A profile named helpers that someone else writes is held to the
        # chart's pins too: the broker's gate reads the name alone.
        docs = rendered_chart(("profiles.helpers.enabled=false",))
        self.assertEqual([], named(docs, "AgentProfile", "helpers"))
        policy = named(docs, "ValidatingAdmissionPolicy", POLICY)
        self.assertEqual(1, len(policy))
        self.assertEqual(DEFAULT_WORKER, json.loads(variables(policy[0])["harnessRepository"]))

    def test_the_image_check_refuses_another_repository(self) -> None:
        digest = "@sha256:" + "0" * 64
        for image in (DEFAULT_WORKER + ":1", DEFAULT_WORKER + digest, DEFAULT_WORKER + ":1" + digest):
            self.assertTrue(in_repository(image, DEFAULT_WORKER), image)
        for image in (DEFAULT_WORKER, DEFAULT_WORKER + "-evil:1", DEFAULT_WORKER + "/sub:1", DEFAULT_WORKER + ":1/x", "x" + DEFAULT_WORKER + ":1"):
            self.assertFalse(in_repository(image, DEFAULT_WORKER), image)

    def test_the_envtest_runs_the_render(self) -> None:
        update = os.environ.get(UPDATE_ENV) == "1"
        for case, (sets, _, _) in CASES.items():
            with self.subTest(case=case):
                path = TESTDATA / f"helpers-script-paths-policy-{case}.yaml"
                text = policy_text(sets)
                if update:
                    path.write_text(text, encoding="utf-8")
                self.assertEqual(text, path.read_text(encoding="utf-8"), f"{path} is not the chart's render; rerun with {UPDATE_ENV}=1")
                self.assertEqual(2, len([d for d in yaml.safe_load_all(text) if d]))

    def render(self, *sets: str, kube: str | None = None) -> subprocess.CompletedProcess:
        args = [HELM, "template", "t", str(REPO_ROOT / CHART)]
        if kube:
            args += ["--kube-version", kube]
        for value in (*CHART_SETS, *sets):
            args += ["--set", value]
        return subprocess.run(args, capture_output=True, text=True)

    def test_the_broker_switch_and_the_policy_render_together(self) -> None:
        """The broker's sa-role-watch, upgrade-readiness watch, listing-none
        watch and weekday recap switches are set on the PlatformAgent exactly
        where the policy renders: one guard (kube-agents.helpersScriptPinShips)."""
        for sets, kube, ships in (
            ((), None, True),
            (("admissionPolicy.enabled=false",), None, False),
            ((), "1.29.0", False),
            ((), "1.30.0", True),
            (("admissionPolicy.enabled=false",), "1.30.0", False),
            (("profiles.helpers.enabled=true",), "1.29.0", False),
        ):
            with self.subTest(sets=sets, kube=kube):
                out = self.render(*sets, kube=kube)
                self.assertEqual(0, out.returncode, out.stderr)
                docs = [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]
                agent = [d for d in docs if d.get("kind") == "PlatformAgent"]
                self.assertEqual(1, len(agent))
                env = [e for e in (agent[0]["spec"].get("deployment") or {}).get("env") or [] if e["name"] in SWITCHES]
                policy = named(docs, "ValidatingAdmissionPolicy", POLICY) + named(docs, "ValidatingAdmissionPolicyBinding", POLICY)
                self.assertEqual([{"name": name, "value": "1"} for name in SWITCHES] if ships else [], env)
                self.assertEqual(2 if ships else 0, len(policy))

    def operator_env(self, docs: list) -> list:
        deployments = [d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("controller-manager")]
        self.assertEqual(1, len(deployments), [d["metadata"]["name"] for d in docs if d.get("kind") == "Deployment"])
        containers = deployments[0]["spec"]["template"]["spec"]["containers"]
        env = [e for c in containers for e in c.get("env") or []]
        self.assertEqual([], [e for e in env if e["name"] == OLD_OPERATOR_REPOS_ENV])
        return [e for e in env if e["name"] == OPERATOR_PINS_ENV]

    def operator_pins(self, docs: list) -> dict:
        env = self.operator_env(docs)
        self.assertEqual(1, len(env), env)
        return json.loads(env[0]["value"])

    def test_the_operator_gets_the_policys_pins(self) -> None:
        """The operator checks the live helpers profile against the same
        repositories and script paths the policy pins, rendered from the same
        defines, under each set of values."""
        for case, (sets, worker, persona) in CASES.items():
            with self.subTest(case=case):
                docs = rendered_chart(("profiles.helpers.enabled=true", *sets))
                policy = named(docs, "ValidatingAdmissionPolicy", POLICY)[0]
                found = variables(policy)
                pins = self.operator_pins(docs)
                self.assertEqual(["fleet-audit", "helpers"], sorted(pins))
                helpers = pins["helpers"]
                self.assertEqual({"admissionPolicy", "profileShips", "images", "scriptsOnly", "tools", "scriptPaths"}, set(helpers))
                self.assertIs(True, helpers["profileShips"])
                self.assertEqual({"harness": worker, "persona": persona}, helpers["images"])
                self.assertEqual(
                    {"harness": json.loads(found["harnessRepository"]), "persona": json.loads(found["personaRepository"])},
                    helpers["images"],
                )
                self.assertEqual(pinned_map(policy), helpers["scriptPaths"])
                self.assertEqual({"sa-role-watch": SCRIPT_PATH, "upgrade-readiness-watch": UR_SCRIPT_PATH, "listing-none-watch": LN_SCRIPT_PATH, "memory-dream": MD_SCRIPT_PATH, "eod-event-watcher-daily-report": EOD_SCRIPT_PATH}, helpers["scriptPaths"])
                self.assertIs(True, helpers["admissionPolicy"])
                self.assertIs(True, helpers["scriptsOnly"])
                self.assertEqual("none", helpers["tools"])
                # Each script the chart's profile lists under a pinned name has the pinned path.
                profile = named(docs, "AgentProfile", "helpers")[0]
                listed = {s["name"]: s["path"] for s in profile["spec"]["scripts"]}
                shared = set(listed) & set(helpers["scriptPaths"])
                self.assertLessEqual({"sa-role-watch", "listing-none-watch"}, shared)
                for name in shared:
                    self.assertEqual(helpers["scriptPaths"][name], listed[name], name)

    def test_the_operator_gets_the_pins_wherever_the_profile_ships(self) -> None:
        """The document and its helpers entry render always: admissionPolicy true
        exactly where the policy ships, and profileShips exactly where the chart
        ships the helpers profile. The policy can pin a hand-made helpers profile
        with the chart's off, so the entry is there for it too."""
        for sets, kube, entry, ships in (
            (("profiles.helpers.enabled=true",), None, True, True),
            (("profiles.helpers.enabled=true", "admissionPolicy.enabled=false"), None, True, False),
            (("profiles.helpers.enabled=true",), "1.29.0", True, False),
            (("profiles.helpers.enabled=true",), "1.30.0", True, True),
            (("profiles.helpers.enabled=false",), None, False, True),
            (("profiles.helpers.enabled=false", "admissionPolicy.enabled=false"), None, False, False),
            ((), None, False, True),
        ):
            with self.subTest(sets=sets, kube=kube):
                out = self.render(*sets, kube=kube)
                self.assertEqual(0, out.returncode, out.stderr)
                docs = [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]
                pins = self.operator_pins(docs)
                self.assertEqual(1 if ships else 0, len(named(docs, "ValidatingAdmissionPolicy", POLICY)))
                self.assertEqual(1 if entry else 0, len(named(docs, "AgentProfile", "helpers")))
                self.assertEqual(["fleet-audit", "helpers"], sorted(pins))
                self.assertIs(ships, pins["helpers"]["admissionPolicy"])
                self.assertIs(entry, pins["helpers"]["profileShips"])

    def test_the_operator_reads_the_charts_variable(self) -> None:
        """The operator takes the pins, script paths included, from the
        variable the chart sets, and holds no copy of the paths."""
        source = "\n".join(f.read_text() for f in sorted(CONTROLLER.glob("*.go")) if not f.name.endswith("_test.go"))
        for path in (SCRIPT_PATH, UR_SCRIPT_PATH, LN_SCRIPT_PATH, EOD_SCRIPT_PATH):
            self.assertNotIn(f'"{path}"', source)
            self.assertNotIn(f"`{path}`", source)
        self.assertEqual([OPERATOR_PINS_ENV], re.findall(r'^\s*profilePinsEnv\s*=\s*"([^"]+)"', source, re.M))

    def test_the_helpers_script_paths_are_one_define(self) -> None:
        """The chart writes the pinned paths in kube-agents.helpersScriptPaths
        alone: the policy and the profile render them from it."""
        templates = REPO_ROOT / CHART / "templates"
        for path in (SCRIPT_PATH, UR_SCRIPT_PATH, LN_SCRIPT_PATH, EOD_SCRIPT_PATH):
            holders = sorted(f.name for f in templates.iterdir() if f.is_file() and path in f.read_text())
            self.assertEqual(["_helpers.tpl"], holders, path)

    def test_operator_extra_env_cannot_set_the_pins(self) -> None:
        """operator.extraEnv comes last in the operator's env, so an entry
        there would override the chart's pins: the render fails instead,
        whether or not the policy ships, for the variable and the one it
        replaced."""
        for name in (OPERATOR_PINS_ENV, OLD_OPERATOR_REPOS_ENV):
            for policy_on in ("true", "false"):
                with self.subTest(name=name, policy_on=policy_on):
                    out = self.render(
                        f"operator.extraEnv[0].name={name}",
                        'operator.extraEnv[0].value={"harness":"x"\\,"persona":"y"}',
                        f"admissionPolicy.enabled={policy_on}",
                    )
                    self.assertNotEqual(0, out.returncode)
                    self.assertIn(f"operator.extraEnv sets {name}", out.stderr)
        # Another extraEnv entry still renders, with the chart's value.
        out = self.render("operator.extraEnv[0].name=SOMETHING_ELSE", "operator.extraEnv[0].value=1", "profiles.helpers.enabled=true")
        self.assertEqual(0, out.returncode, out.stderr)
        docs = [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]
        self.assertEqual({"harness": DEFAULT_WORKER, "persona": DEFAULT_PERSONA}, self.operator_pins(docs)["helpers"]["images"])

    def test_deployment_env_cannot_set_the_switch(self) -> None:
        for name in SWITCHES:
            for value in ("1", "0"):
                entry = (f"platformAgent.deployment.env[0].name={name}", f"platformAgent.deployment.env[0].value={value}")
                for policy_on in ("true", "false"):
                    with self.subTest(entry=entry, policy_on=policy_on):
                        out = self.render(*entry, f"admissionPolicy.enabled={policy_on}")
                        self.assertNotEqual(0, out.returncode)
                        self.assertIn(f"platformAgent.deployment.env sets {name}", out.stderr)

    def test_the_guard_is_one_define(self) -> None:
        templates = REPO_ROOT / CHART / "templates"
        callers = sorted(
            f.name for f in templates.iterdir() if f.is_file() and 'include "kube-agents.helpersScriptPinShips"' in f.read_text()
        )
        self.assertEqual(["_helpers.tpl", "helpers-script-paths-admission-policy.yaml", "platform-agent-cr.yaml"], callers)
        for name in SWITCHES:
            setters = sorted(f.name for f in templates.iterdir() if f.is_file() and f'"{name}"' in f.read_text())
            self.assertEqual(["platform-agent-cr.yaml"], setters, name)
        self.assertNotIn("admissionPolicy.enabled", (templates / "helpers-script-paths-admission-policy.yaml").read_text().split("*/}}", 1)[1])

    def test_the_admission_gate_turns_it_off(self) -> None:
        docs = rendered_chart(("admissionPolicy.enabled=false",))
        self.assertEqual([], named(docs, "ValidatingAdmissionPolicy", POLICY))
        self.assertEqual([], named(docs, "ValidatingAdmissionPolicyBinding", POLICY))


if __name__ == "__main__":
    unittest.main()
