"""The chart names the project planner in `spec.projectPlanner.profile`.

The field is rendered only while `profiles.projectPlanner.enabled` is true, and
then always as "project-planner", the profile's fixed name. An install without
the profile, or a values file from before the key, renders no field. The field
sits behind the shared CRD guard: an installed CRD that predates it would prune
it while the release record keeps it. `lookup` is empty under `helm template`,
so the guard is pinned as text; the render tests need a helm binary.

Until the profile's values ship, the schema refuses the key, so the enabled
case renders with schema validation off.

Run: python3 -m unittest discover -s tests -p 'test_chart_project_planner.py' -v
"""

import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATE = _CHART / "templates" / "platform-agent-cr.yaml"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_GUARD = ('include "kube-agents.crdFieldGuard" (dict "value" "profiles.projectPlanner.enabled" '
          '"path" (list) "field" "projectPlanner")')


class ProjectPlannerGuardTest(unittest.TestCase):
    def test_the_field_is_guarded_by_the_shared_crd_guard(self):
        self.assertIn(_GUARD, _TEMPLATE.read_text(encoding="utf-8"))


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class ProjectPlannerRenderTest(unittest.TestCase):
    def _spec(self, *extra):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_REQUIRED, *extra,
             "--show-only", "templates/platform-agent-cr.yaml"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for document in yaml.safe_load_all(proc.stdout):
            if isinstance(document, dict) and document.get("kind") == "PlatformAgent":
                return document["spec"]
        self.fail("no PlatformAgent in the render")

    def test_the_default_renders_no_field(self):
        self.assertNotIn("projectPlanner", self._spec())

    def test_a_disabled_profile_renders_no_field(self):
        spec = self._spec("--skip-schema-validation",
                          "--set", "profiles.projectPlanner.enabled=false")
        self.assertNotIn("projectPlanner", spec)

    def test_a_null_profile_renders_no_field(self):
        spec = self._spec("--skip-schema-validation",
                          "--set-json", "profiles.projectPlanner=null")
        self.assertNotIn("projectPlanner", spec)

    def test_an_enabled_profile_names_the_planner(self):
        spec = self._spec("--skip-schema-validation",
                          "--set", "profiles.projectPlanner.enabled=true")
        self.assertEqual(spec["projectPlanner"], {"profile": "project-planner"})

    def test_the_platform_agent_switch_still_governs_the_cr(self):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_REQUIRED,
             "--skip-schema-validation",
             "--set", "platformAgent.enabled=false",
             "--set", "profiles.projectPlanner.enabled=true",
             "--show-only", "templates/platform-agent-cr.yaml"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotIn("projectPlanner", proc.stdout)


if __name__ == "__main__":
    unittest.main()
