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

The bus pin is two lists: kube-agents.helpersScriptBusAllowed, the scripts whose
spec.scripts entry may set bus (the policy's busAllowed, the document's
scriptBusAllowed), and kube-agents.helpersScriptBus, those whose entry must (the
chart profile's bus: true, the document's scriptBus). A name moves into allowed one
release before required, so required is always within allowed. Each reader is held
to its define under every set of values, and again on a copy of the chart whose
defines list names (bus_chart), since the chart's own lists start empty and an empty
list can't tell a rendered bus from a hard-coded absence.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_helpers_script_paths_policy.py' -v
Rewrite the envtest's copies after a template change:
  UPDATE_HELPERS_POLICY_TESTDATA=1 python3 -m unittest discover -s tests -p 'test_chart_helpers_script_paths_policy.py'
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
# The defines the bus pin renders from (required, allowed), and their bodies on main: no
# script opts in yet.
REQUIRED_DEFINE = "kube-agents.helpersScriptBus"
ALLOWED_DEFINE = "kube-agents.helpersScriptBusAllowed"
HELPERS_TPL = REPO_ROOT / CHART / "templates" / "_helpers.tpl"
PROFILES_TEMPLATE = "templates/profiles.yaml"
CHART_BUS_REQUIRED: list[str] = []
CHART_BUS_ALLOWED: list[str] = []
# The (allowed, required) lists the test-only chart copy writes (bus_chart): one name
# both allowed and required; a name allowed a release ahead of being required; and
# every entry of the chart's helpers profile, so an entry that renders its bus under
# another name than its own is caught.
TEST_BUS_LISTS = (
    (["memory-dream"], ["memory-dream"]),
    (["feedback-prompt", "memory-dream"], ["memory-dream"]),
    (["eod-event-watcher-daily-report", "feedback-prompt", "memory-dream", "sa-role-watch"], ["eod-event-watcher-daily-report", "feedback-prompt", "memory-dream", "sa-role-watch"]),
)
# The "bus" case the envtest runs: feedback-prompt allowed only, memory-dream required.
ENVTEST_BUS_LISTS = TEST_BUS_LISTS[1]
# The in-between state #11093 creates: memory-dream's entry writes bus: true by hand,
# after its include, while the chart allows memory-dream on the bus and requires nothing.
HAND_BUS_ANCHOR = '      {{- include "kube-agents.helpersScriptBusField" (dict "root" . "name" "memory-dream") }}\n'
HAND_BUS_LINE = "      bus: true\n"
HAND_BUS_SCRIPT = "memory-dream"
REQUIRED_NOT_ALLOWED = "which kube-agents.helpersScriptBusAllowed doesn't allow: a name may be required in release R only if release R-1's policy already admits bus on it, so allow it one release before requiring it"
# kube-agents.agentProfileScriptFieldGuard: the define, its CRD lookup (empty under helm
# template, so a chart copy stands a CRD in for it), and the refusal it fails with.
SCRIPT_GUARD_DEFINE = re.compile(r'\{\{- define "kube-agents\.agentProfileScriptFieldGuard" -\}\}\n.*?\n\{\{- end \}\}', re.S)
SCRIPT_GUARD_LOOKUP = 'lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "agentprofiles.kubeagents.x-k8s.io"'
SCRIPT_GUARD_INCLUDE = 'include "kube-agents.agentProfileScriptFieldGuard"'
SCRIPT_GUARD_REFUSAL = "renders spec.scripts[].bus, but the installed AgentProfile CRD predates it and helm upgrade does not update CRDs"
SCRIPT_GUARD_APPLY = "kubectl apply --server-side -f charts/kube-agents/crds/"
# What the policy admits after the repository: a tag, a sha256 digest, or both.
IMAGE_SUFFIX = re.compile(r"(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?\Z")


def named(docs: list, kind: str, name: str) -> list:
    return [d for d in docs if d.get("kind") == kind and d.get("metadata", {}).get("name") == name]


def variables(policy: dict) -> dict[str, str]:
    return {v["name"]: v["expression"] for v in policy["spec"]["variables"]}


def pinned_map(policy: dict) -> dict[str, str]:
    return dict(re.findall(r"'([^']+)':\s*'([^']+)'", variables(policy)["pinned"]))


def bus_allowed(policy: dict) -> list[str]:
    """The policy's busAllowed variable, a CEL list of quoted names."""
    expr = variables(policy)["busAllowed"]
    names = re.findall(r"'([^']+)'", expr)
    if expr != "[" + ", ".join(f"'{n}'" for n in names) + "]":
        raise AssertionError(f"busAllowed is not a CEL list of names: {expr!r}")
    return names


def list_define(name: str) -> re.Pattern:
    return re.compile(r'(\{\{- define "' + re.escape(name) + r'" -\}\}\n)(.*)(\n\{\{- end \}\})')


def chart_list_define(name: str) -> list[str]:
    """A bus list define as _helpers.tpl writes it: the one source."""
    found = list_define(name).search(HELPERS_TPL.read_text(encoding="utf-8"))
    if not found:
        raise AssertionError(f"{HELPERS_TPL} has no {name} define")
    return json.loads(found.group(2))


def profile_bus(profile: dict) -> dict[str, bool]:
    """Each spec.scripts entry's bus, as the policy reads it: absent is false."""
    return {s["name"]: s.get("bus", False) is True for s in profile["spec"]["scripts"]}


def bus_chart(directory: Path, allowed: list[str], required: list[str]) -> Path:
    """A copy of the chart under directory whose bus lists are allowed and required."""
    chart = directory / "kube-agents"
    shutil.copytree(REPO_ROOT / CHART, chart)
    tpl = chart / "templates" / "_helpers.tpl"
    text = tpl.read_text(encoding="utf-8")
    for name, names in ((ALLOWED_DEFINE, allowed), (REQUIRED_DEFINE, required)):
        text, count = list_define(name).subn(lambda m: m.group(1) + json.dumps(names) + m.group(3), text)
        if count != 1:
            raise AssertionError(f"expected one {name} define, replaced {count}")
    tpl.write_text(text, encoding="utf-8")
    return chart


def stand_in_crd(script_fields: tuple[str, ...]) -> str:
    """A Helm dict standing in for the installed AgentProfile CRD, whose storage
    version's spec.scripts items hold script_fields."""
    props = " ".join(f'"{f}" (dict)' for f in script_fields)
    opened = (
        '(dict "spec" (dict "versions" (list (dict "storage" true "schema" (dict "openAPIV3Schema" '
        '(dict "properties" (dict "spec" (dict "properties" (dict "scripts" (dict "items" '
        f'(dict "properties" (dict {props}'
    )
    return opened + ")" * (opened.count("(") - opened.count(")"))


def with_installed_crd(chart: Path, script_fields: tuple[str, ...]) -> None:
    """Replace the script field guard's CRD lookup in chart's copy with stand_in_crd."""
    tpl = chart / "templates" / "_helpers.tpl"
    text = tpl.read_text(encoding="utf-8")
    found = SCRIPT_GUARD_DEFINE.search(text)
    if not found or found.group(0).count(SCRIPT_GUARD_LOOKUP) != 1:
        raise AssertionError("kube-agents.agentProfileScriptFieldGuard no longer looks the CRD up; update this test")
    guard = found.group(0).replace(SCRIPT_GUARD_LOOKUP, stand_in_crd(script_fields))
    tpl.write_text(text[: found.start()] + guard + text[found.end():], encoding="utf-8")


def rendered(chart: Path, sets: tuple[str, ...], show_only: str | None = None) -> str:
    args = [HELM, "template", "t", str(chart), "--namespace", "kubeagents-system"]
    if show_only:
        args += ["--show-only", show_only]
    for value in (*CHART_SETS, *sets):
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout


def without_source_lines(text: str) -> str:
    return "".join(line for line in text.splitlines(keepends=True) if not line.startswith("# Source: "))


def helpers_profile_text(chart: Path, sets: tuple[str, ...] = ()) -> str:
    """The rendered helpers AgentProfile document alone, as helm writes it."""
    out = rendered(chart, ("profiles.helpers.enabled=true", *sets), PROFILES_TEMPLATE)
    found = []
    for doc in re.split(r"(?m)^---\n", out):
        body = "".join(line for line in doc.splitlines(keepends=True) if not line.startswith("# "))
        parsed = yaml.safe_load(body) if body.strip() else None
        if isinstance(parsed, dict) and parsed.get("kind") == "AgentProfile" and parsed["metadata"]["name"] == "helpers":
            found.append(body)
    if len(found) != 1:
        raise AssertionError(f"expected one AgentProfile/helpers in the render, found {len(found)}")
    return found[0]


def in_repository(image: str, repository: str) -> bool:
    """The policy's image check, as written in its CEL."""
    return len(image) > len(repository) and image.startswith(repository) and bool(IMAGE_SUFFIX.match(image[len(repository):]))


def policy_text(sets: tuple[str, ...], chart: Path = REPO_ROOT / CHART) -> str:
    # The envtest's namespace (helpersScriptPathsNamespace): the policy matches the release's own.
    return without_source_lines(rendered(chart, sets, TEMPLATE))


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
                self.assertEqual({"sa-role-watch": SCRIPT_PATH, "upgrade-readiness-watch": UR_SCRIPT_PATH, "listing-none-watch": LN_SCRIPT_PATH, "eod-event-watcher-daily-report": EOD_SCRIPT_PATH}, pinned)
                self.assertEqual((worker, persona), (json.loads(found["harnessRepository"]), json.loads(found["personaRepository"])))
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
                # The bus pin: the policy's list is the define, and each entry's bus is
                # whether the list names it. An unlisted entry renders no bus key.
                required, allowed = chart_list_define(REQUIRED_DEFINE), chart_list_define(ALLOWED_DEFINE)
                self.assertEqual(allowed, bus_allowed(policies[0]))
                self.assertLessEqual(set(required), set(allowed), "a required name isn't allowed")
                self.assertEqual({name: name in required for name in scripts}, profile_bus(profile[0]))
                self.assertEqual([], [s["name"] for s in spec["scripts"] if "bus" in s and s["name"] not in required])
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

    def test_the_chart_starts_with_no_script_on_the_bus(self) -> None:
        """No helpers entry sets bus on main; a script opts in by its name in
        the defines, not by a bus: true written by hand."""
        self.assertEqual(CHART_BUS_REQUIRED, chart_list_define(REQUIRED_DEFINE))
        self.assertEqual(CHART_BUS_ALLOWED, chart_list_define(ALLOWED_DEFINE))

    def test_names_added_to_the_bus_lists_flow_to_the_profile_the_policy_and_the_pins(self) -> None:
        """On a copy of the chart whose defines list names, each required entry
        of the chart's helpers profile renders bus: true and no other does, the
        policy's busAllowed is the allowed list, and the operator's scriptBus and
        scriptBusAllowed are the two lists."""
        for allowed, required in TEST_BUS_LISTS:
            with self.subTest(allowed=allowed, required=required), tempfile.TemporaryDirectory() as tmp:
                chart = bus_chart(Path(tmp), allowed, required)
                docs = [d for d in yaml.safe_load_all(rendered(chart, ("profiles.helpers.enabled=true",))) if isinstance(d, dict)]
                policy = named(docs, "ValidatingAdmissionPolicy", POLICY)[0]
                profile = named(docs, "AgentProfile", "helpers")[0]
                self.assertEqual(allowed, bus_allowed(policy))
                helpers = self.operator_pins(docs)["helpers"]
                self.assertEqual(required, helpers["scriptBus"])
                self.assertEqual(allowed, helpers["scriptBusAllowed"])
                listed = profile_bus(profile)
                self.assertEqual({name: name in required for name in listed}, listed)
                self.assertEqual(set(required), {name for name, bus in listed.items() if bus})

    def test_a_required_name_that_isnt_allowed_fails_the_render(self) -> None:
        """A release that requires a name it doesn't allow can't render: the
        policy would refuse the chart's own profile. Whether or not the chart
        ships the profile or the policy, the pin document refuses it too."""
        for sets in (("profiles.helpers.enabled=true",), ("profiles.helpers.enabled=false",), ("admissionPolicy.enabled=false",)):
            with self.subTest(sets=sets), tempfile.TemporaryDirectory() as tmp:
                chart = bus_chart(Path(tmp), ["feedback-prompt"], ["memory-dream"])
                out = subprocess.run(
                    [HELM, "template", "t", str(chart), *[a for v in (*CHART_SETS, *sets) for a in ("--set", v)]],
                    capture_output=True, text=True,
                )
                self.assertNotEqual(0, out.returncode, "a required name that isn't allowed rendered")
                self.assertIn(f"kube-agents.helpersScriptBus requires memory-dream, {REQUIRED_NOT_ALLOWED}", out.stderr)

    def test_a_listed_script_needs_the_installed_crd_to_hold_bus(self) -> None:
        """Where the chart lists a script for the bus and the installed
        AgentProfile CRD predates spec.scripts[].bus, the render fails naming
        the field and the apply command, rather than the API server pruning
        it silently; a CRD that holds bus renders."""
        with tempfile.TemporaryDirectory() as tmp:
            chart = bus_chart(Path(tmp), *TEST_BUS_LISTS[0])
            with_installed_crd(chart, ("name", "path", "timeoutSeconds"))
            out = subprocess.run(
                [HELM, "template", "t", str(chart), *[a for v in (*CHART_SETS, "profiles.helpers.enabled=true") for a in ("--set", v)]],
                capture_output=True, text=True,
            )
            self.assertNotEqual(0, out.returncode, "a CRD without spec.scripts[].bus rendered a listed script's bus")
            self.assertIn(SCRIPT_GUARD_REFUSAL, out.stderr)
            self.assertIn(SCRIPT_GUARD_APPLY, out.stderr)
            self.assertIn(f"kube-agents.helpersScriptBus ({TEST_BUS_LISTS[0][1][0]})", out.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            chart = bus_chart(Path(tmp), *TEST_BUS_LISTS[0])
            with_installed_crd(chart, ("name", "path", "timeoutSeconds", "bus"))
            profile = yaml.safe_load(helpers_profile_text(chart))
            self.assertEqual({n: n in TEST_BUS_LISTS[0][1] for n in profile_bus(profile)}, profile_bus(profile))

    def test_an_empty_bus_list_never_calls_the_crd_guard(self) -> None:
        """The chart's own (empty) list renders under a CRD that predates bus,
        and the guard's one call sits inside the listed branch of
        kube-agents.helpersScriptBusField, so an empty list looks nothing up."""
        self.assertEqual([], chart_list_define(REQUIRED_DEFINE))
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "kube-agents"
            shutil.copytree(REPO_ROOT / CHART, chart)
            with_installed_crd(chart, ("name", "path", "timeoutSeconds"))
            self.assertEqual(helpers_profile_text(REPO_ROOT / CHART), helpers_profile_text(chart))
        templates = REPO_ROOT / CHART / "templates"
        callers = sorted(f.name for f in templates.iterdir() if f.is_file() and SCRIPT_GUARD_INCLUDE in f.read_text())
        self.assertEqual(["profiles.yaml"], callers)
        profiles = (templates / "profiles.yaml").read_text()
        self.assertEqual(1, profiles.count(SCRIPT_GUARD_INCLUDE))
        field = profiles.split('{{- define "kube-agents.helpersScriptBusField" }}', 1)[1].split('{{- define "', 1)[0]
        branch = field.split('{{- if has .name (include "kube-agents.helpersScriptBus" .root | fromJsonArray) }}', 1)[1].split("{{- end }}", 1)[0]
        self.assertIn(SCRIPT_GUARD_INCLUDE, branch)
        self.assertIn("bus: true", branch)

    def test_each_bus_list_is_one_define(self) -> None:
        """The profile's entries and the pin document read the required list,
        the policy and the pin document the allowed one, and nothing writes bus
        by hand."""
        templates = REPO_ROOT / CHART / "templates"
        for define, want in (
            (REQUIRED_DEFINE, ["_helpers.tpl", "profiles.yaml"]),
            (ALLOWED_DEFINE, ["_helpers.tpl", "helpers-script-paths-admission-policy.yaml"]),
        ):
            callers = sorted(f.name for f in templates.iterdir() if f.is_file() and f'include "{define}"' in f.read_text())
            self.assertEqual(want, callers, define)
        profiles = (templates / "profiles.yaml").read_text()
        block = profiles.split('{{- if include "kube-agents.helpersProfileShips" . }}', 1)[1].split("{{- end }}\n{{- if and", 1)[0]
        self.assertNotIn("bus:", block)
        entries = re.findall(r"^    - name: (\S+)$", block.split("  scripts:\n", 1)[1], re.M)
        fields = re.findall(r'include "kube-agents.helpersScriptBusField" \(dict "root" \. "name" "([^"]+)"\)', block)
        self.assertEqual(entries, fields, "each helpers script entry renders its bus from the define, under its own name")

    def test_a_hand_written_bus_on_an_allowed_script_renders_once_and_is_admitted(self) -> None:
        """#11093's in-between state: memory-dream's entry hand-writes bus: true
        while helpersScriptBusAllowed=["memory-dream"] and helpersScriptBus=[].
        The entry renders bus once (the include adds no second key), and the
        policy's busAllowed names it, so the policy admits the profile (the
        envtest runs both goldens written here:
        TestTheHelpersPolicyAdmitsAHandWrittenBusOnAnAllowedScript). With
        nothing allowed the same copy's policy is the default render, which
        refuses it, so the allowed list is what admits it."""
        update = os.environ.get(UPDATE_ENV) == "1"

        def hand_bus_chart(directory: Path, allowed: list[str]) -> Path:
            chart = bus_chart(directory, allowed, [])
            profiles = chart / "templates" / "profiles.yaml"
            text = profiles.read_text(encoding="utf-8")
            self.assertEqual(1, text.count(HAND_BUS_ANCHOR), "memory-dream's entry no longer renders its bus through the include; update this test")
            profiles.write_text(text.replace(HAND_BUS_ANCHOR, HAND_BUS_ANCHOR + HAND_BUS_LINE), encoding="utf-8")
            return chart

        with tempfile.TemporaryDirectory() as tmp:
            chart = hand_bus_chart(Path(tmp), [HAND_BUS_SCRIPT])
            profile_text = helpers_profile_text(chart)
            entry = profile_text.split(f"    - name: {HAND_BUS_SCRIPT}\n", 1)[1].split("    - name: ", 1)[0]
            self.assertEqual(1, entry.count("bus:"), entry)
            self.assertIn("      bus: true\n", entry)
            profile = yaml.safe_load(profile_text)
            self.assertEqual({n: n == HAND_BUS_SCRIPT for n in profile_bus(profile)}, profile_bus(profile))
            policy_doc = policy_text((), chart)
            policy = next(d for d in yaml.safe_load_all(policy_doc) if d and d["kind"] == "ValidatingAdmissionPolicy")
            self.assertEqual([HAND_BUS_SCRIPT], bus_allowed(policy))
            # The policy's rule, over the render: bus true only on an allowed name.
            self.assertEqual([], [n for n, on in profile_bus(profile).items() if on and n not in bus_allowed(policy)])
            pins = self.operator_pins([d for d in yaml.safe_load_all(rendered(chart, ("profiles.helpers.enabled=true",))) if isinstance(d, dict)])
            self.assertEqual(([], [HAND_BUS_SCRIPT]), (pins["helpers"]["scriptBus"], pins["helpers"]["scriptBusAllowed"]))
            for name, text in (("helpers-script-paths-policy-handbus.yaml", policy_doc), ("helpers-profile-handbus.yaml", profile_text)):
                with self.subTest(file=name):
                    path = TESTDATA / name
                    if update:
                        path.write_text(text, encoding="utf-8")
                    self.assertEqual(text, path.read_text(encoding="utf-8"), f"{path} is not the chart's render; rerun with {UPDATE_ENV}=1")
        with tempfile.TemporaryDirectory() as tmp:
            refusing = policy_text((), hand_bus_chart(Path(tmp), []))
            policy = next(d for d in yaml.safe_load_all(refusing) if d and d["kind"] == "ValidatingAdmissionPolicy")
            self.assertEqual([], bus_allowed(policy))
            self.assertIn(HAND_BUS_SCRIPT, [n for n, on in profile_bus(yaml.safe_load(profile_text)).items() if on and n not in bus_allowed(policy)])
            # The envtest runs the default golden against the hand-written profile for this.
            self.assertEqual((TESTDATA / "helpers-script-paths-policy-default.yaml").read_text(encoding="utf-8"), refusing)

    def test_the_envtest_runs_the_render(self) -> None:
        """The envtest's copies: the policy under each set of values, the
        chart's helpers profile, and both again from a chart copy that allows
        feedback-prompt and memory-dream and requires memory-dream (the "bus"
        case)."""
        update = os.environ.get(UPDATE_ENV) == "1"
        with tempfile.TemporaryDirectory() as tmp:
            listed = bus_chart(Path(tmp), *ENVTEST_BUS_LISTS)
            files = [(f"helpers-script-paths-policy-{case}.yaml", policy_text(sets), 2) for case, (sets, _, _) in CASES.items()]
            files += [
                ("helpers-script-paths-policy-bus.yaml", policy_text((), listed), 2),
                ("helpers-profile-default.yaml", helpers_profile_text(REPO_ROOT / CHART), 1),
                ("helpers-profile-bus.yaml", helpers_profile_text(listed), 1),
            ]
            for name, text, count in files:
                with self.subTest(file=name):
                    path = TESTDATA / name
                    if update:
                        path.write_text(text, encoding="utf-8")
                    self.assertEqual(text, path.read_text(encoding="utf-8"), f"{path} is not the chart's render; rerun with {UPDATE_ENV}=1")
                    self.assertEqual(count, len([d for d in yaml.safe_load_all(text) if d]))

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
                self.assertEqual({"admissionPolicy", "profileShips", "images", "scriptsOnly", "tools", "scriptPaths", "scriptBus", "scriptBusAllowed"}, set(helpers))
                self.assertEqual(bus_allowed(policy), helpers["scriptBusAllowed"])
                self.assertEqual(chart_list_define(ALLOWED_DEFINE), helpers["scriptBusAllowed"])
                self.assertEqual(chart_list_define(REQUIRED_DEFINE), helpers["scriptBus"])
                self.assertLessEqual(set(helpers["scriptBus"]), set(helpers["scriptBusAllowed"]))
                self.assertIs(True, helpers["profileShips"])
                self.assertEqual({"harness": worker, "persona": persona}, helpers["images"])
                self.assertEqual(
                    {"harness": json.loads(found["harnessRepository"]), "persona": json.loads(found["personaRepository"])},
                    helpers["images"],
                )
                self.assertEqual(pinned_map(policy), helpers["scriptPaths"])
                self.assertEqual({"sa-role-watch": SCRIPT_PATH, "upgrade-readiness-watch": UR_SCRIPT_PATH, "listing-none-watch": LN_SCRIPT_PATH, "eod-event-watcher-daily-report": EOD_SCRIPT_PATH}, helpers["scriptPaths"])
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
