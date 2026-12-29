"""platformAgent.harness.tuning.runClaims reaches the PlatformAgent's spec.harness.tuning.runClaims.

Unset renders nothing, so an install that never sets it keeps the operator's default (off).
Set, it renders the boolean as given, so `false` stays an explicit false on the CR.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_run_claims.py' -v
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_CHART = REPO_ROOT / "charts" / "kube-agents"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_RUN_CLAIMS_LINE = re.compile(r"^\s+runClaims: (\S+)$", re.MULTILINE)


def _render(*extra: str) -> str:
    out = subprocess.run(
        ["helm", "template", "kube-agents", str(_CHART), "--namespace", "kubeagents-system",
         "--kube-version", "1.33.0", *_REQUIRED, *extra],
        capture_output=True, text=True, check=True,
    )
    return out.stdout


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class RunClaimsRenderTest(unittest.TestCase):
    def test_unset_renders_nothing(self):
        self.assertEqual([], _RUN_CLAIMS_LINE.findall(_render()))

    def test_true_renders_true(self):
        rendered = _render("--set", "platformAgent.harness.tuning.runClaims=true")
        self.assertEqual(["true"], _RUN_CLAIMS_LINE.findall(rendered))

    def test_false_renders_an_explicit_false(self):
        rendered = _render("--set", "platformAgent.harness.tuning.runClaims=false")
        self.assertEqual(["false"], _RUN_CLAIMS_LINE.findall(rendered))

    def test_the_schema_refuses_a_non_boolean(self):
        with self.assertRaises(subprocess.CalledProcessError):
            _render("--set-string", "platformAgent.harness.tuning.runClaims=yes")


if __name__ == "__main__":
    unittest.main()
