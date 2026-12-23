"""The chart renders `spec.integration.teams.backend` and `.answerFeedback` from the values.

The chart defaults render neither: an absent backend is the gateway, and the
CRD defaults answerFeedback to true. The one backend value, gateway, renders
quoted, the values schema refuses hermes as it refuses any other value, and
only a false answerFeedback renders. `lookup` is empty under
`helm template`, so the CRD guard passes; the tests need a helm binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_teams_backend_keys.py' -v
"""

import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--set", "platformAgent.integration.teams.enabled=true",
]


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class TeamsBackendKeysRenderTest(unittest.TestCase):
    def _render(self, *extra):
        return subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_REQUIRED, *extra,
             "--show-only", "templates/platform-agent-cr.yaml"],
            capture_output=True, text=True, check=False,
        )

    def _teams_of(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for document in yaml.safe_load_all(proc.stdout):
            if isinstance(document, dict) and document.get("kind") == "PlatformAgent":
                return document["spec"]["integration"]["teams"]
        self.fail("no PlatformAgent in the render")

    def test_the_defaults_render_neither_key(self):
        teams = self._teams_of(self._render())
        self.assertIs(teams["enabled"], True)
        self.assertNotIn("backend", teams)
        self.assertNotIn("answerFeedback", teams)

    def test_the_schema_refuses_hermes(self):
        proc = self._render("--set", "platformAgent.integration.teams.backend=hermes")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("backend", proc.stderr)
        self.assertNotIn("kind: PlatformAgent", proc.stdout)

    def test_gateway_renders_the_backend_quoted(self):
        proc = self._render("--set", "platformAgent.integration.teams.backend=gateway")
        self.assertEqual(self._teams_of(proc)["backend"], "gateway")
        self.assertIn('\n      backend: "gateway"\n', proc.stdout)

    def test_answer_feedback_false_renders_the_field(self):
        proc = self._render("--set", "platformAgent.integration.teams.answerFeedback=false")
        self.assertIs(self._teams_of(proc)["answerFeedback"], False)

    def test_answer_feedback_true_renders_no_key(self):
        proc = self._render("--set", "platformAgent.integration.teams.answerFeedback=true")
        self.assertNotIn("answerFeedback", self._teams_of(proc))

    def test_the_schema_refuses_a_backend_outside_the_enum(self):
        proc = self._render("--set", "platformAgent.integration.teams.backend=other")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("backend", proc.stderr)


if __name__ == "__main__":
    unittest.main()
