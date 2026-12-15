"""The chart renders `platformAgent.deployment.autonomyPilot` into the CR's env.

`enabled: false` (the default) emits nothing, so a default render is byte-for-byte
unchanged even when `mode`, `maxRisk`, or `admins` are populated. `enabled: true`
emits `KUBEAGENTS_DIAL="on"`, `KUBEAGENTS_POST_MERGE_CHECK="report"`, and
`KUBEAGENTS_AUTOMERGE` set to `mode` (`"practice"` or `"on"`), plus
`KUBEAGENTS_DIAL_ADMINS` when `admins` is non-empty and
`KUBEAGENTS_AUTOMERGE_MAX_RISK` when `maxRisk` is non-empty (`"off"`, `"low"`, or
`"medium"`). An explicit entry with the same name in `platformAgent.deployment.env`
wins without producing duplicate env names. While `enabled` is true, a `valueFrom`
entry fails the render for the four literal-only variables (`KUBEAGENTS_DIAL`,
`KUBEAGENTS_POST_MERGE_CHECK`, `KUBEAGENTS_AUTOMERGE`, and `KUBEAGENTS_DIAL_ADMINS`
when `admins` is non-empty), and overrides `KUBEAGENTS_AUTOMERGE_MAX_RISK` (which
only the credential broker reads, and `mergeCredentialProxyEnv` forwards). Invalid
`mode`, `maxRisk`, and `admins` entries fail closed under both `values.schema.json`
and template `fail` guards (`--skip-schema-validation`).

Run: python3 -m unittest discover -s tests -p 'test_chart_autonomy_pilot.py' -v
"""

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_SCHEMA = _CHART / "values.schema.json"
_VALUES = _CHART / "values.yaml"
_CR_TEMPLATE = "templates/platform-agent-cr.yaml"
_OPERATOR_MANIFESTS = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_manifests.go"
_SANDBOX_MANIFESTS = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "shell_sandbox_manifests.go"
_DIAL_STATE = _REPO_ROOT / "agents" / "platform" / "scripts" / "dial_state.py"
_AUTOMATION_RULES = _REPO_ROOT / "agents" / "platform" / "scripts" / "automation_rules.py"
_HELM = shutil.which("helm")
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    # The fold window defaults to an entry of its own; nulled so these renders
    # show the autonomy pilot preset alone.
    "--set", "platformAgent.deployment.incidentWorkloadDedupSeconds=null",
    # The helpers profile's broker switch (CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES)
    # is an entry of its own while admission policies are on; off so these
    # renders show this file's entries alone.
    "--set", "admissionPolicy.enabled=false",
]
_ADMIN_PATTERN = r"^[UW][A-Z0-9]{2,20}$"
_VALUE_FROM = {"configMapKeyRef": {"name": "autonomy-flags", "key": "setting"}}


def _values(preset=None, env=None):
    deployment = {}
    if preset is not None:
        deployment["autonomyPilot"] = preset
    if env is not None:
        deployment["env"] = env
    return {"platformAgent": {"deployment": deployment}}


def _assert_unique_env_names(testcase, env):
    names = [entry["name"] for entry in env]
    testcase.assertEqual(len(names), len(set(names)), f"duplicate env names in {env!r}")


class SchemaDeclaresTheKeyTest(unittest.TestCase):
    """Readable without helm: defaults, closed schema, and parity with runtime validators."""

    def test_values_yaml_defaults(self):
        values = yaml.safe_load(_VALUES.read_text())
        self.assertEqual(
            values["platformAgent"]["deployment"]["autonomyPilot"],
            {"enabled": False, "admins": [], "mode": "practice", "maxRisk": ""},
        )

    def test_schema_declares_closed_object_and_constraints(self):
        schema = json.loads(_SCHEMA.read_text())
        node = schema["properties"]["platformAgent"]["properties"]["deployment"]["properties"]["autonomyPilot"]
        self.assertEqual(node["type"], "object")
        self.assertIs(node["additionalProperties"], False)
        self.assertEqual(sorted(node["properties"]), ["admins", "enabled", "maxRisk", "mode"])
        self.assertEqual(node["properties"]["enabled"], {"type": "boolean"})
        self.assertEqual(node["properties"]["mode"], {"type": "string", "enum": ["practice", "on"]})
        self.assertEqual(node["properties"]["maxRisk"], {"type": "string", "enum": ["", "off", "low", "medium"]})
        self.assertEqual(
            node["properties"]["admins"],
            {"type": "array", "items": {"type": "string", "pattern": _ADMIN_PATTERN}},
        )

    def test_slack_member_id_pattern_matches_operator_and_dial_state(self):
        operator_text = _OPERATOR_MANIFESTS.read_text()
        self.assertIn(f"regexp.MustCompile(`{_ADMIN_PATTERN}`)", operator_text)
        dial_text = _DIAL_STATE.read_text()
        unanchored = _ADMIN_PATTERN.removeprefix("^").removesuffix("$")
        self.assertIn(f'MEMBER_ID = re.compile(r"{unanchored}")', dial_text)
        template_text = (_CHART / _CR_TEMPLATE).read_text()
        self.assertIn(f'regexMatch "{_ADMIN_PATTERN}"', template_text)

    def test_allowed_values_match_operator_and_automation_rules(self):
        sandbox_text = _SANDBOX_MANIFESTS.read_text()
        self.assertRegex(sandbox_text, r'envPostMergeCheck:\s*\{"silent",\s*"report"\}')
        self.assertRegex(sandbox_text, r'envAutomerge:\s*\{"practice",\s*"on"\}')
        self.assertRegex(sandbox_text, r'envDial:\s*\{"on"\}')
        rules_text = _AUTOMATION_RULES.read_text()
        self.assertIn('ALLOWABLE_RISK_LEVELS = ("low", "medium")', rules_text)

    def test_template_names_every_emitted_env_var(self):
        template_text = (_CHART / _CR_TEMPLATE).read_text()
        for name in (
            "KUBEAGENTS_DIAL",
            "KUBEAGENTS_POST_MERGE_CHECK",
            "KUBEAGENTS_AUTOMERGE",
            "KUBEAGENTS_DIAL_ADMINS",
            "KUBEAGENTS_AUTOMERGE_MAX_RISK",
        ):
            with self.subTest(name=name):
                self.assertIn(f'"{name}"', template_text)

    def test_admin_pattern_accepts_and_rejects_expected_strings(self):
        compiled = re.compile(_ADMIN_PATTERN)
        for valid in ("U01", "U0123ABCD", "W0456EFGH", "U" + "A" * 20):
            with self.subTest(valid=valid):
                self.assertIsNotNone(compiled.fullmatch(valid))
        for invalid in (
            "",
            "U1",
            "U" + "A" * 21,
            "u0123abcd",
            "C0123ABCD",
            "alice@example.com",
            " U0123ABCD",
            "U0123ABCD ",
            "U0123ABCD,U0456EFGH",
            "U0123ABCD\nFOO=bar",
            "U0123ABCD\n",
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(compiled.fullmatch(invalid))


@unittest.skipUnless(_HELM, "helm is not installed")
class AutonomyPilotRenderTest(unittest.TestCase):
    def _render(self, values=None, extra_args=()):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as fh:
            yaml.safe_dump(values or {}, fh)
            fh.flush()
            return subprocess.run(
                [_HELM, "template", "r", str(_CHART), "-s", _CR_TEMPLATE, *_REQUIRED,
                 "-f", fh.name, *extra_args],
                capture_output=True, text=True,
            )

    def _deployment(self, values=None, extra_args=()):
        res = self._render(values, extra_args)
        self.assertEqual(res.returncode, 0, res.stderr)
        docs = [d for d in yaml.safe_load_all(res.stdout) if d and d.get("kind") == "PlatformAgent"]
        self.assertEqual(len(docs), 1, res.stdout)
        return docs[0]["spec"]["deployment"]

    def test_default_and_false_render_no_env_and_zero_diff(self):
        default_res = self._render()
        self.assertEqual(default_res.returncode, 0, default_res.stderr)
        self.assertNotIn("env", self._deployment())
        for preset in (
            {"enabled": False},
            {"enabled": False, "mode": "on", "maxRisk": "medium", "admins": ["U0123ABCD"]},
        ):
            with self.subTest(preset=preset):
                res = self._render(_values(preset))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, default_res.stdout)

    def test_enabled_defaults_to_practice_without_admins_or_max_risk(self):
        env = self._deployment(_values({"enabled": True}))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
        ])

    def test_mode_on_emits_automerge_on(self):
        env = self._deployment(_values({"enabled": True, "mode": "on"}))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "on"},
        ])

    def test_max_risk_values(self):
        env_empty = self._deployment(_values({"enabled": True, "maxRisk": ""}))["env"]
        self.assertNotIn("KUBEAGENTS_AUTOMERGE_MAX_RISK", {e["name"] for e in env_empty})
        for level in ("off", "low", "medium"):
            with self.subTest(maxRisk=level):
                env = self._deployment(_values({"enabled": True, "maxRisk": level}))["env"]
                _assert_unique_env_names(self, env)
                self.assertEqual(env, [
                    {"name": "KUBEAGENTS_DIAL", "value": "on"},
                    {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
                    {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
                    {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "value": level},
                ])

    def test_admins_comma_joined_in_order(self):
        expected = [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
            {"name": "KUBEAGENTS_DIAL_ADMINS", "value": "U0123ABCD,W0456EFGH"},
        ]
        env_file = self._deployment(_values({"enabled": True, "admins": ["U0123ABCD", "W0456EFGH"]}))["env"]
        _assert_unique_env_names(self, env_file)
        self.assertEqual(env_file, expected)

        env_set = self._deployment(extra_args=(
            "--set", "platformAgent.deployment.autonomyPilot.enabled=true",
            "--set", "platformAgent.deployment.autonomyPilot.admins={U0123ABCD,W0456EFGH}",
        ))["env"]
        _assert_unique_env_names(self, env_set)
        self.assertEqual(env_set, expected)

    def test_explicit_literal_env_overrides_each_preset_var_without_duplicates(self):
        preset = {"enabled": True, "mode": "practice", "maxRisk": "low", "admins": ["U0123ABCD"]}
        overrides = [
            {"name": "KUBEAGENTS_DIAL", "value": "off"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "silent"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "on"},
            {"name": "KUBEAGENTS_DIAL_ADMINS", "value": "W9999ZZZZ"},
            {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "value": "medium"},
        ]
        env = self._deployment(_values(preset, overrides))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, overrides)

        partial = self._deployment(_values(preset, [{"name": "KUBEAGENTS_AUTOMERGE", "value": "on"}]))["env"]
        _assert_unique_env_names(self, partial)
        self.assertEqual(partial, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_DIAL_ADMINS", "value": "U0123ABCD"},
            {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "value": "low"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "on"},
        ])

    def test_explicit_value_from_overrides_max_risk_without_duplicates(self):
        preset = {"enabled": True, "maxRisk": "low"}
        override = [{"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "valueFrom": _VALUE_FROM}]
        env = self._deployment(_values(preset, override))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
            {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "valueFrom": _VALUE_FROM},
        ])

    def test_value_from_for_literal_only_preset_vars_fails_render(self):
        preset = {"enabled": True, "admins": ["U0123ABCD"]}
        for name in (
            "KUBEAGENTS_DIAL",
            "KUBEAGENTS_POST_MERGE_CHECK",
            "KUBEAGENTS_AUTOMERGE",
            "KUBEAGENTS_DIAL_ADMINS",
        ):
            with self.subTest(name=name):
                res = self._render(_values(preset, [{"name": name, "valueFrom": _VALUE_FROM}]))
                self.assertNotEqual(res.returncode, 0, res.stdout)
                self.assertIn("autonomyPilot is enabled", res.stderr)
                self.assertIn(name, res.stderr)
                self.assertIn("valueFrom", res.stderr)

    def test_value_from_for_dial_admins_renders_when_admins_empty(self):
        override = [{"name": "KUBEAGENTS_DIAL_ADMINS", "valueFrom": _VALUE_FROM}]
        env = self._deployment(_values({"enabled": True, "admins": []}, override))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
            {"name": "KUBEAGENTS_DIAL_ADMINS", "valueFrom": _VALUE_FROM},
        ])

    def test_value_from_renders_unchanged_when_disabled(self):
        override = [{"name": "KUBEAGENTS_DIAL", "valueFrom": _VALUE_FROM}]
        env = self._deployment(_values({"enabled": False}, override))["env"]
        self.assertEqual(env, override)

    def test_unrelated_env_entry_renders_alongside_preset(self):
        gke_projects = [{"name": "GKE_PROJECTS", "value": "dev-fleet-project,prod-fleet-project"}]
        env = self._deployment(_values({"enabled": True, "maxRisk": "low"}, gke_projects))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
            {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "value": "low"},
            {"name": "GKE_PROJECTS", "value": "dev-fleet-project,prod-fleet-project"},
        ])

    def test_second_values_document_keeps_preset(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as extra:
            yaml.safe_dump(_values(env=[{"name": "GKE_PROJECTS", "value": "fleet-a,fleet-b"}]), extra)
            extra.flush()
            env = self._deployment(_values({"enabled": True}), ("-f", extra.name))["env"]
        _assert_unique_env_names(self, env)
        self.assertEqual(env, [
            {"name": "KUBEAGENTS_DIAL", "value": "on"},
            {"name": "KUBEAGENTS_POST_MERGE_CHECK", "value": "report"},
            {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
            {"name": "GKE_PROJECTS", "value": "fleet-a,fleet-b"},
        ])

    def test_invalid_mode_fails(self):
        for bad_mode in ("", "off", "auto", "PRACTICE", True, 123):
            for extra in ((), ("--skip-schema-validation",)):
                with self.subTest(mode=bad_mode, extra=extra):
                    res = self._render(_values({"enabled": True, "mode": bad_mode}), extra)
                    self.assertNotEqual(res.returncode, 0, res.stdout)
                    self.assertIn("autonomyPilot", res.stderr)
                    self.assertIn("mode", res.stderr)

    def test_unquoted_yaml_bool_mode_and_max_risk_fail_with_quote_hint(self):
        raw_mode_on = (
            "platformAgent:\n"
            "  deployment:\n"
            "    autonomyPilot:\n"
            "      enabled: true\n"
            "      mode: on\n"
        )
        raw_max_risk_off = (
            "platformAgent:\n"
            "  deployment:\n"
            "    autonomyPilot:\n"
            "      enabled: true\n"
            "      maxRisk: off\n"
        )
        for label, raw_yaml in (("mode: on", raw_mode_on), ("maxRisk: off", raw_max_risk_off)):
            with self.subTest(case=label):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
                    tmp.write(raw_yaml)
                    path = tmp.name
                try:
                    for extra in ((), ("--skip-schema-validation",)):
                        res = subprocess.run(
                            ["helm", "template", "test-release", str(_CHART), "-s", _CR_TEMPLATE, *_REQUIRED, "-f", path, *extra],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertNotEqual(res.returncode, 0, res.stdout)
                        self.assertIn("autonomyPilot", res.stderr)
                        if "--skip-schema-validation" in extra:
                            self.assertIn("quote the value", res.stderr)
                finally:
                    pathlib.Path(path).unlink(missing_ok=True)

    def test_invalid_max_risk_fails(self):
        for bad_risk in ("high", "critical", "LOW", False, 1):
            for extra in ((), ("--skip-schema-validation",)):
                with self.subTest(maxRisk=bad_risk, extra=extra):
                    res = self._render(_values({"enabled": True, "maxRisk": bad_risk}), extra)
                    self.assertNotEqual(res.returncode, 0, res.stdout)
                    self.assertIn("autonomyPilot", res.stderr)
                    self.assertIn("maxRisk", res.stderr)

    def test_invalid_admins_entry_fails(self):
        bad_values = (
            [""],
            ["U1"],
            ["U" + "A" * 21],
            ["u0123abcd"],
            ["C0123ABCD"],
            ["alice@example.com"],
            [" U0123ABCD "],
            ["U0123ABCD,U0456EFGH"],
            ["U0123ABCD\nFOO=bar"],
            ["U0123ABCD\n"],
            [123],
            [None],
            "U0123ABCD",
        )
        for bad_admins in bad_values:
            for extra in ((), ("--skip-schema-validation",)):
                with self.subTest(admins=bad_admins, extra=extra):
                    res = self._render(_values({"enabled": True, "admins": bad_admins}), extra)
                    self.assertNotEqual(res.returncode, 0, res.stdout)
                    self.assertIn("autonomyPilot", res.stderr)
                    self.assertIn("admins", res.stderr)

    def test_invalid_enabled_and_unknown_key_fail(self):
        for bad_enabled in ("true", 1):
            for extra in ((), ("--skip-schema-validation",)):
                with self.subTest(enabled=bad_enabled, extra=extra):
                    res = self._render(_values({"enabled": bad_enabled}), extra)
                    self.assertNotEqual(res.returncode, 0, res.stdout)
                    self.assertIn("autonomyPilot", res.stderr)
                    self.assertIn("enabled", res.stderr)
        res = self._render(_values({"enabled": True, "projects": ["dev-project"]}))
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("autonomyPilot", res.stderr)


if __name__ == "__main__":
    unittest.main()
