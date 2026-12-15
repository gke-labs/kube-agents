"""The chart's built-in Tiers carry their read rules only with tier identity on (#9517),
and the switch reaches the PlatformAgent's spec.security.tierIdentity only then (#9522).

With `platformAgent.security.tierIdentity` `Disabled` (the default) the chart's
`read` and `unattended` Tiers render as before, with no `spec.permissions`.
With it `Enabled`, both carry `files/builtin-tier-read-rules.yaml`, followed by
`platformAgent.security.builtinTierExtraReadRules`. The schema refuses any other
switch value and an extra rule outside the Tier's own shape.

Run: python3 -m unittest discover -s tests -p 'test_chart_builtin_tier_permissions.py' -v
"""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_RULES = _CHART / "files" / "builtin-tier-read-rules.yaml"
_HELM = shutil.which("helm")
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--api-versions", "kubeagents.x-k8s.io/v1alpha1/Tier",
]
_EXTRA = {"apiGroups": ["cert-manager.io"], "resources": ["certificates", "issuers"], "verbs": ["get", "list", "watch"]}


def _render(security=None):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        json.dump({"platformAgent": {"security": security or {}}}, f)
        f.flush()
        return subprocess.run(
            [_HELM, "template", "t", str(_CHART), *_REQUIRED, "-f", f.name, "--show-only", "templates/tiers.yaml"],
            capture_output=True, text=True,
        )


def _tiers(security=None):
    out = _render(security)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(out.stdout) if d}


@unittest.skipUnless(_HELM, "helm is not installed")
class BuiltinTierPermissions(unittest.TestCase):
    def setUp(self):
        self.rules = yaml.safe_load(_RULES.read_text())["rules"]

    def test_disabled_renders_no_permissions(self):
        for security in (None, {"tierIdentity": "Disabled"}, {"tierIdentity": "Disabled", "builtinTierExtraReadRules": [_EXTRA]}):
            tiers = _tiers(security)
            self.assertEqual(sorted(tiers), ["read", "unattended"])
            for name, tier in tiers.items():
                self.assertEqual(tier["spec"], {"mode": "interactive" if name == "read" else "unattended", "writeMode": "propose"}, (security, name))

    def test_enabled_renders_the_rules_file(self):
        for name, tier in _tiers({"tierIdentity": "Enabled"}).items():
            self.assertEqual(tier["spec"]["permissions"], {"kubernetes": {"rules": self.rules}}, name)

    def test_enabled_appends_the_extra_rules(self):
        for name, tier in _tiers({"tierIdentity": "Enabled", "builtinTierExtraReadRules": [_EXTRA]}).items():
            self.assertEqual(tier["spec"]["permissions"]["kubernetes"]["rules"], self.rules + [_EXTRA], name)

    def test_the_schema_refuses_other_values(self):
        for security in (
            {"tierIdentity": "On"},
            {"tierIdentity": True},
            {"builtinTierExtraReadRules": [{**_EXTRA, "verbs": ["create"]}]},
            {"builtinTierExtraReadRules": [{"apiGroups": ["x"], "verbs": ["get"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "nonResourceURLs": ["/healthz"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "resources": []}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": []}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "verbs": []}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["secrets"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "resources": [f"r{i}" for i in range(33)]}]},
            # What the Tier CRD refuses, refused at render too.
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": ["*"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "resources": ["*"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "resources": ["*/log"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["pods/exec"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["pods/attach"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["pods/portforward"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["services/proxy"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": [""], "resources": ["nodes/stats"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "apiGroups": ["", "apps"], "resources": ["secrets/status"]}]},
            {"builtinTierExtraReadRules": [{**_EXTRA, "verbs": ["get", "get"]}]},
        ):
            self.assertNotEqual(_render(security).returncode, 0, security)

    def test_the_schema_takes_what_the_crd_takes(self):
        # A Secret plural in a group other than the core one is the cluster's
        # own resource, which the Tier CRD allows; so does a plain subresource.
        for rule in (
            {"apiGroups": ["doppler.com"], "resources": ["secrets"], "verbs": ["get", "list", "watch"]},
            {"apiGroups": ["example.com"], "resources": ["widgets", "widgets/status"], "verbs": ["get"]},
        ):
            out = _render({"tierIdentity": "Enabled", "builtinTierExtraReadRules": [rule]})
            self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_non_string_switch_renders_as_off_without_the_schema(self):
        # With schema validation skipped, a bool or number neither fails the
        # template nor turns the rules on.
        for value in ("true", "1"):
            out = subprocess.run(
                [_HELM, "template", "t", str(_CHART), *_REQUIRED, "--skip-schema-validation",
                 "--set", f"platformAgent.security.tierIdentity={value}", "--show-only", "templates/tiers.yaml"],
                capture_output=True, text=True,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertNotIn("permissions", out.stdout)

    def test_the_switch_reaches_the_platform_agent_only_when_enabled(self):
        def security(values):
            with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
                json.dump({"platformAgent": {"security": values}}, f)
                f.flush()
                out = subprocess.run(
                    [_HELM, "template", "t", str(_CHART), *_REQUIRED, "-f", f.name, "--show-only", "templates/platform-agent-cr.yaml"],
                    capture_output=True, text=True,
                )
            self.assertEqual(out.returncode, 0, out.stderr)
            return yaml.safe_load(out.stdout)["spec"].get("security", {})

        self.assertEqual(security({"tierIdentity": "Enabled"}).get("tierIdentity"), "Enabled")
        for values in ({}, {"tierIdentity": "Disabled"}):
            self.assertNotIn("tierIdentity", security(values), values)

    def test_more_rules_than_the_crd_holds_fail_the_render(self):
        room = 64 - len(self.rules)
        extra = [{"apiGroups": [f"g{i}.example.com"], "resources": ["things"], "verbs": ["get"]} for i in range(room + 1)]
        self.assertEqual(_render({"tierIdentity": "Enabled", "builtinTierExtraReadRules": extra[:room]}).returncode, 0)
        out = _render({"tierIdentity": "Enabled", "builtinTierExtraReadRules": extra})
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("over the Tier CRD's 64", out.stderr)


if __name__ == "__main__":
    unittest.main()
