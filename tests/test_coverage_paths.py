#!/usr/bin/env python3
"""`.coveragerc` maps a CI runner's checkout to the checkout that joins the data.

The Python shards run on the self-hosted runner pool and the job that joins
their coverage runs on a GitHub-hosted runner. The two check the repository out
under different directories, and coverage data holds absolute paths. Without
the `[paths]` section the join finds no source file and prints no total.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RCFILE = REPO_ROOT / ".coveragerc"
#: Where each kind of runner checks the repository out.
RUNNER_CHECKOUTS = {
    "self-hosted pool": "/home/runner/_work/kube-agents/kube-agents",
    "GitHub-hosted": "/home/runner/work/kube-agents/kube-agents",
}
#: A measured file, relative to the checkout. Any file `.coveragerc` does not omit.
MEASURED_FILE = "scripts/merge_gate.py"
MEASURED_LINES = [1, 2]
SHARD_DATA_NAME = "shard.coverage"
JOINED_DATA_NAME = ".coverage"
#: A combine and a report of one file; a minute is for a loaded machine.
RUN_TIMEOUT_SECONDS = 60
TOTAL_PREFIX = "TOTAL"

try:
    from coverage import CoverageData
except ImportError:
    CoverageData = None


@unittest.skipIf(CoverageData is None, "coverage is not installed")
class CoveragePathsTest(unittest.TestCase):
    def _coverage(self, tmp, *arguments):
        env = dict(os.environ)
        # Its own data file, so a run inside `make coverage` adds nothing to
        # the sweep's data.
        env["COVERAGE_FILE"] = os.path.join(tmp, JOINED_DATA_NAME)
        env["COVERAGE_ROOT"] = str(REPO_ROOT)
        return subprocess.run(
            [sys.executable, "-m", "coverage", arguments[0], f"--rcfile={RCFILE}", *arguments[1:]],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS, check=False,
        )

    def test_the_join_reads_a_shards_data_from_either_runner(self):
        self.assertTrue((REPO_ROOT / MEASURED_FILE).is_file(), MEASURED_FILE)
        for runner, checkout in RUNNER_CHECKOUTS.items():
            with self.subTest(runner=runner), tempfile.TemporaryDirectory() as tmp:
                shard = os.path.join(tmp, SHARD_DATA_NAME)
                data = CoverageData(basename=shard)
                data.add_lines({f"{checkout}/{MEASURED_FILE}": MEASURED_LINES})
                data.write()

                combined = self._coverage(tmp, "combine", shard)
                self.assertEqual(combined.returncode, 0, combined.stderr)
                joined = CoverageData(basename=os.path.join(tmp, JOINED_DATA_NAME))
                joined.read()
                self.assertEqual(joined.measured_files(), {str(REPO_ROOT / MEASURED_FILE)})

                report = self._coverage(tmp, "report")
                self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
                totals = [line for line in report.stdout.splitlines() if line.startswith(TOTAL_PREFIX)]
                self.assertTrue(totals, f"the report has no total:\n{report.stdout}{report.stderr}")


if __name__ == "__main__":
    unittest.main()
