"""The chart lets no value set the broker's table of streams for findings writes.

docs/designs/platform-as-profile-state-homes.md, the row "The table of streams":
the rows come from the PlatformAgent and the operator's built-in table, not from
a value. The operator renders CREDENTIAL_PROXY_FINDINGS_WRITE_STREAMS on the
broker from its built-in rows alone and reserves the name; the chart fails the
render of a value that names it, in platformAgent.deployment.env (which the
operator copies to its containers) or in operator.extraEnv (which comes last in
the operator's env and so would win).

Run:
  python3 -m unittest discover -s tests -p 'test_chart_findings_write_streams.py' -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_SETS, HELM, REPO_ROOT  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the guard would pass unread on a runner. Install helm rather than skipping."
TABLE_ENV = "CREDENTIAL_PROXY_FINDINGS_WRITE_STREAMS"
# Any value: the guard reads the name.
TABLE_VALUE = "a-table-of-its-own"


class TheTableOfStreamsIsNoValue(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def render(self, *sets: str) -> subprocess.CompletedProcess:
        args = [HELM, "template", "t", str(REPO_ROOT / CHART)]
        for value in (*CHART_SETS, *sets):
            args += ["--set", value]
        return subprocess.run(args, capture_output=True, text=True)

    def test_deployment_env_cannot_set_the_table(self) -> None:
        out = self.render(f"platformAgent.deployment.env[0].name={TABLE_ENV}", f"platformAgent.deployment.env[0].value={TABLE_VALUE}")
        self.assertNotEqual(0, out.returncode, "the chart rendered a platformAgent.deployment.env entry that sets the table")
        self.assertIn(f"platformAgent.deployment.env sets {TABLE_ENV}", out.stderr)

    def test_operator_extra_env_cannot_set_the_table(self) -> None:
        out = self.render(f"operator.extraEnv[0].name={TABLE_ENV}", f"operator.extraEnv[0].value={TABLE_VALUE}")
        self.assertNotEqual(0, out.returncode, "the chart rendered an operator.extraEnv entry that sets the table")
        self.assertIn(f"operator.extraEnv sets {TABLE_ENV}", out.stderr)

    def test_another_entry_still_renders_and_the_chart_sets_no_table(self) -> None:
        # The control: the guard reads the name, and the chart itself renders
        # the table nowhere (the operator does, on the broker).
        out = self.render(
            "platformAgent.deployment.env[0].name=SOMETHING_ELSE", "platformAgent.deployment.env[0].value=1",
            "operator.extraEnv[0].name=SOMETHING_ELSE", "operator.extraEnv[0].value=1",
        )
        self.assertEqual(0, out.returncode, out.stderr)
        self.assertNotIn(TABLE_ENV, out.stdout)
        docs = [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]
        self.assertTrue(docs)


if __name__ == "__main__":
    unittest.main()
