"""Profiles of the install's own, declared in the chart's values (profiles.custom).

The chart renders three built-in AgentProfiles. An install that wants its own
(the report was three read-only ones: finops, secops, upgrade-readiness) lists
them under profiles.custom, and the chart renders one AgentProfile per entry
with the settings the cluster profile takes and the persona's parameters. The
rendered profiles here are checked against the AgentProfile CRD's schema. The
chart's values check refuses the entries listed below; it is narrower than the
CRD in places (tiers, an empty model) and looser in others (a quantity's
spelling), and the CRD's CEL rules are not run here.
"""

import pathlib
import re
import shutil
import subprocess
import unittest

import jsonschema
import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATE = "templates/profiles.yaml"
_CRD = _CHART / "crds" / "kubeagents.x-k8s.io_agentprofiles.yaml"
_P = "profiles.custom"
_WORKER_REPOSITORY = "ghcr.io/gke-labs/kube-agents/a2a-worker"
_RESERVED = ("tse", "cluster", "fleet-audit", "fleet-audit-project", "triage", "platform-persona", "platform", "session")
# The CRD bounds name plus tier at 54 characters; "unattended" is the longest.
_LONGEST_NAME = 44

_BASE = (
    "platformAgent.harness.projectId=p",
    "platformAgent.harness.clusterName=c",
    "platformAgent.harness.location=us-central1",
)


def _entry(index: int, name: str, *extra: str) -> tuple[str, ...]:
    prefix = f"{_P}[{index}]."
    return (
        f"{prefix}name={name}",
        f"{prefix}description=Answers {name} questions.",
        f"{prefix}persona.image=registry.example/personas/{name}:1.0",
        *(prefix + item for item in extra),
    )


def _render(*sets: str) -> subprocess.CompletedProcess:
    args = ["helm", "template", "t", str(_CHART), "--show-only", _TEMPLATE]
    for value in _BASE + sets:
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True)


def _profiles(*sets: str) -> dict[str, dict]:
    result = _render(*sets)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    documents = [d for d in yaml.safe_load_all(result.stdout) if d]
    names = [d["metadata"]["name"] for d in documents]
    if len(names) != len(set(names)):
        raise AssertionError(f"two documents share a name: {names}")
    return {d["metadata"]["name"]: d for d in documents}


def _closed(schema: dict) -> dict:
    """The CRD's schema with unknown fields refused, as strict field validation refuses them."""
    if not isinstance(schema, dict):
        return schema
    out = {k: v for k, v in schema.items() if not k.startswith("x-kubernetes-")}
    if "properties" in out:
        out["properties"] = {name: _closed(child) for name, child in out["properties"].items()}
        out.setdefault("additionalProperties", False)
    if "items" in out:
        out["items"] = _closed(out["items"])
    return out


def _crd_spec_schema() -> dict:
    crd = yaml.safe_load(_CRD.read_text())
    return _closed(crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"])


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class CustomProfilesTest(unittest.TestCase):
    def test_the_reported_three_render_one_profile_each(self) -> None:
        profiles = _profiles(
            *_entry(0, "finops"),
            *_entry(1, "secops", "allowedTiers[0]=read", "allowedTiers[1]=unattended"),
            *_entry(2, "upgrade-readiness", "parameters[0].name=cluster", "parameters[0].required=true", "parameters[1].name=target_version"),
        )
        self.assertEqual(sorted(profiles), ["finops", "secops", "upgrade-readiness"])
        finops = profiles["finops"]["spec"]
        self.assertEqual(finops["description"], "Answers finops questions.")
        self.assertEqual(finops["persona"], {"image": "registry.example/personas/finops:1.0"})
        self.assertEqual(finops["allowedTiers"], ["read"])
        self.assertNotIn("parameters", finops)
        self.assertTrue(finops["harness"]["image"].startswith(_WORKER_REPOSITORY + ":"))
        self.assertEqual(profiles["secops"]["spec"]["allowedTiers"], ["read", "unattended"])
        self.assertEqual(
            profiles["upgrade-readiness"]["spec"]["parameters"],
            [{"name": "cluster", "required": True}, {"name": "target_version", "required": False}],
        )

    def test_an_entry_with_only_the_required_fields_gets_the_defaults(self) -> None:
        # The whole spec: a field added to every custom profile, or a default
        # changed in the template alone, fails here.
        spec = _profiles(*_entry(0, "finops"), "platformAgent.deployment.image.tag=v9.9.9")["finops"]["spec"]
        self.assertEqual(
            spec,
            {
                "description": "Answers finops questions.",
                "persona": {"image": "registry.example/personas/finops:1.0"},
                "harness": {"image": _WORKER_REPOSITORY + ":v9.9.9", "model": "model-default", "maxTurns": 90},
                "identity": {},
                "allowedTiers": ["read"],
                "lifecycle": {"activeDeadlineSeconds": 1800, "ttlSecondsAfterFinished": 600},
                "concurrency": 1,
                "resources": {
                    "requests": {"cpu": "250m", "memory": "512Mi"},
                    "limits": {"cpu": "1", "memory": "2Gi"},
                },
            },
        )

    def test_the_example_in_values_yaml_states_the_defaults(self) -> None:
        # values.yaml's commented example is where the docs send a reader for
        # the defaults; the ones that take effect are in the template.
        text = (_CHART / "values.yaml").read_text()
        block = re.search(r"\n  #   custom:\n((?:  #     .*\n)+)", text)
        self.assertIsNotNone(block, "the commented profiles.custom example is missing from values.yaml")
        example = yaml.safe_load("".join(line[len("  #   ") :] for line in block.group(1).splitlines(keepends=True)))[0]
        defaults = _profiles(*_entry(0, "finops"))["finops"]["spec"]
        self.assertEqual(example["harness"]["image"]["repository"], _WORKER_REPOSITORY)
        self.assertEqual(example["harness"]["image"]["tag"], "")
        self.assertEqual(example["harness"]["model"], defaults["harness"]["model"])
        self.assertEqual(example["harness"]["maxTurns"], defaults["harness"]["maxTurns"])
        self.assertEqual(example["parameters"], [])
        for field in ("allowedTiers", "lifecycle", "concurrency", "resources"):
            self.assertEqual(example[field], defaults[field], field)

    def test_the_worker_image_follows_the_chart_tag_or_the_entry(self) -> None:
        profiles = _profiles(
            *_entry(0, "finops"),
            *_entry(1, "secops", "harness.image.tag=v1.2.3", "harness.image.repository=registry.example/workers/mine"),
            "platformAgent.deployment.image.tag=v9.9.9",
        )
        self.assertEqual(profiles["finops"]["spec"]["harness"]["image"], _WORKER_REPOSITORY + ":v9.9.9")
        self.assertEqual(profiles["secops"]["spec"]["harness"]["image"], "registry.example/workers/mine:v1.2.3")

    def test_an_entry_replaces_a_default_and_a_zero_stays_zero(self) -> None:
        spec = _profiles(
            *_entry(0, "finops", "allowedTiers[0]=unattended", "harness.maxTurns=0", "lifecycle.ttlSecondsAfterFinished=0")
        )["finops"]["spec"]
        self.assertEqual(spec["allowedTiers"], ["unattended"])
        self.assertEqual(spec["harness"]["maxTurns"], 0)
        self.assertEqual(spec["lifecycle"], {"activeDeadlineSeconds": 1800, "ttlSecondsAfterFinished": 0})

    def test_every_rendered_profile_is_one_the_crd_admits(self) -> None:
        schema = _crd_spec_schema()
        profiles = _profiles(
            *_entry(0, "finops"),
            *_entry(
                1,
                "x" * _LONGEST_NAME,
                "allowedTiers[0]=unattended",
                "harness.model=model-large",
                "harness.maxTurns=40",
                "lifecycle.activeDeadlineSeconds=600",
                "concurrency=3",
                "resources.limits.memory=4Gi",
                "parameters[0].name=project",
            ),
        )
        self.assertEqual(len(profiles), 2)
        for name, document in profiles.items():
            with self.subTest(name):
                jsonschema.validate(document["spec"], schema)
        tuned = profiles["x" * _LONGEST_NAME]["spec"]
        self.assertEqual(tuned["harness"]["model"], "model-large")
        self.assertEqual(tuned["harness"]["maxTurns"], 40)
        self.assertEqual(tuned["lifecycle"], {"activeDeadlineSeconds": 600, "ttlSecondsAfterFinished": 600})
        self.assertEqual(tuned["concurrency"], 3)
        self.assertEqual(tuned["resources"]["limits"], {"cpu": "1", "memory": "4Gi"})

    def test_the_persona_image_is_used_as_written(self) -> None:
        digest = "registry.example/personas/finops@sha256:" + "0123456789abcdef" * 4
        profiles = _profiles(
            f"{_P}[0].name=finops",
            f"{_P}[0].description=Answers cost questions.",
            f"{_P}[0].persona.image={digest}",
            # A mirror holds the chart's images, not the installer's persona.
            "global.imageRegistry=mirror.example/ka",
        )
        spec = profiles["finops"]["spec"]
        self.assertEqual(spec["persona"]["image"], digest)
        self.assertTrue(spec["harness"]["image"].startswith("mirror.example/ka/a2a-worker:"))

    def test_a_custom_profile_grants_nothing_the_built_ins_do_not(self) -> None:
        spec = _profiles(*_entry(0, "finops"))["finops"]["spec"]
        # No ServiceAccount of the installer's choosing, no topic grants, no tools.
        self.assertEqual(spec["identity"], {})
        for field in ("bus", "tools", "scripts", "delegates", "clusterRef"):
            self.assertNotIn(field, spec)

    def test_custom_profiles_render_beside_the_built_ins(self) -> None:
        profiles = _profiles(*_entry(0, "finops"), "profiles.cluster.enabled=true", "profiles.tse.enabled=true")
        self.assertEqual(sorted(profiles), ["cluster", "finops", "tse"])

    def test_no_custom_profile_renders_nothing(self) -> None:
        result = _render()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([d for d in yaml.safe_load_all(result.stdout) if d], [])

    def test_the_platform_agent_off_renders_no_custom_profile(self) -> None:
        result = _render(*_entry(0, "finops"), "platformAgent.enabled=false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([d for d in yaml.safe_load_all(result.stdout) if d], [])

    def test_a_reserved_or_repeated_name_fails_the_render(self) -> None:
        for name in _RESERVED:
            with self.subTest(name):
                result = _render(*_entry(0, name))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("is reserved", result.stderr)
        result = _render(*_entry(0, "finops"), *_entry(1, "finops"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("listed twice", result.stderr)

    def test_a_repeated_parameter_fails_the_render(self) -> None:
        # The CRD keys the list by name, which a schema over values cannot say.
        result = _render(*_entry(0, "finops", "parameters[0].name=cluster", "parameters[1].name=cluster"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("twice", result.stderr)

    def test_an_entry_the_chart_does_not_take_fails_the_values_check(self) -> None:
        good = _entry(0, "finops")
        for label, sets in (
            ("no description", tuple(s for s in good if "description" not in s)),
            ("no persona image", tuple(s for s in good if "persona.image" not in s)),
            ("an empty persona image", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=",)),
            ("the built-in profiles' persona shape", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image.repository=registry.example/p", f"{_P}[0].persona.image.tag=1")),
            ("a persona image with no tag or digest", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=registry.example:5000/personas/finops",)),
            ("a persona image with a short digest", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=registry.example/p:1@sha256:abc",)),
            ("a persona image with a port and no path", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=registry.example:5000:1.0",)),
            ("a persona image with two tags", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=registry.example/p:1:2",)),
            ("a persona image with an empty path segment", tuple(s for s in good if "persona.image" not in s) + (f"{_P}[0].persona.image=registry.example//p:1",)),
            ("a tier listed twice", (*good, f"{_P}[0].allowedTiers[0]=read", f"{_P}[0].allowedTiers[1]=read")),
            ("a concurrency of zero", (*good, f"{_P}[0].concurrency=0")),
            ("a deadline of zero", (*good, f"{_P}[0].lifecycle.activeDeadlineSeconds=0")),
            ("more parameters than the CRD takes", (*good, *(f"{_P}[0].parameters[{i}].name=p{i}" for i in range(17)))),
            ("more profiles than the list takes", tuple(item for i in range(33) for item in _entry(i, f"p{i}"))),
            ("an empty worker repository", (*good, f"{_P}[0].harness.image.repository=")),
            ("an empty model", (*good, f"{_P}[0].harness.model=")),
            ("a tier that is a Tier resource", (*good, f"{_P}[0].allowedTiers[0]=oncall")),
            ("the worker type", (*good, f"{_P}[0].harness.type=claude-code")),
            ("a name with a dot", _entry(0, "fin.ops")),
            ("a name with capitals", _entry(0, "FinOps")),
            ("a name too long for the tier suffix", _entry(0, "x" * (_LONGEST_NAME + 1))),
            ("a tier the chart does not know", (*good, f"{_P}[0].allowedTiers[0]=admin")),
            ("a parameter name the CRD refuses", (*good, f"{_P}[0].parameters[0].name=Bad-Name")),
            ("a ServiceAccount of the installer's choosing", (*good, f"{_P}[0].identity.serviceAccountName=admin")),
            ("topic grants", (*good, f"{_P}[0].bus.publishTopics[0]=shared.all")),
            ("a map in place of the list", ("profiles.custom.finops.description=x",)),
        ):
            with self.subTest(label):
                result = _render(*sets)
                self.assertNotEqual(result.returncode, 0, result.stdout[-300:])
                self.assertIn("/profiles/custom", result.stderr)
        # A fraction of a CPU written as a number: the CRD takes an integer or a string.
        result = subprocess.run(
            ["helm", "template", "t", str(_CHART), "--show-only", _TEMPLATE]
            + [arg for value in _BASE + good for arg in ("--set", value)]
            + ["--set-json", f"{_P}[0].resources.limits.cpu=0.5"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout[-300:])
        self.assertIn("/profiles/custom", result.stderr)
        # A worker tag written as a number would render in scientific notation.
        result = subprocess.run(
            ["helm", "template", "t", str(_CHART), "--show-only", _TEMPLATE]
            + [arg for value in _BASE + good for arg in ("--set", value)]
            + ["--set-json", f"{_P}[0].harness.image.tag=20240101"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout[-300:])
        self.assertIn("/profiles/custom", result.stderr)

    def test_parameters_are_guarded_against_an_older_installed_crd(self) -> None:
        # helm upgrade does not update CRDs, and an AgentProfile CRD from before
        # parameters drops the field with only a warning. `lookup` is empty under
        # `helm template`, so the guard's call is pinned as text.
        template = (_CHART / _TEMPLATE).read_text()
        self.assertRegex(
            template,
            r'\{\{- include "kube-agents\.agentProfileFieldGuard" \(dict "value" \(printf "profiles\.custom \(%s\) parameters" \$name\) "field" "parameters"\) \}\}\n\s*parameters:',
        )


if __name__ == "__main__":
    unittest.main()
