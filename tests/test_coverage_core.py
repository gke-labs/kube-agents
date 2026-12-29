#!/usr/bin/env python3
"""`.coveragerc` measures with the sys.monitoring core where Python has one.

The core is why `make coverage` costs what it does. Where coverage.py cannot
use it, it goes back to the C tracer, and `.coveragerc` turns that warning
off: every test still passes, the totals are the same, and only the time
comes back. This test is the signal the warning was.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RCFILE = REPO_ROOT / ".coveragerc"
#: The first Python with sys.monitoring.
SYS_MONITORING_SINCE = (3, 12)
#: What `coverage run --debug=sys` prints for the core in use.
CORE_LINE = "core: SysMonitor"
#: Wins over the file's `core`; dropped so the file's own line is what is read.
CORE_OVERRIDE = "COVERAGE_CORE"
#: A run of one trivial file; a minute is for a loaded machine.
RUN_TIMEOUT_SECONDS = 60
SUBJECT_NAME = "subject.py"
SUBJECT_SOURCE = "value = 1\n"
DATA_NAME = ".coverage"


def _has_coverage():
    done = subprocess.run([sys.executable, "-m", "coverage", "--version"], capture_output=True, check=False)
    return done.returncode == 0


@unittest.skipUnless(sys.version_info >= SYS_MONITORING_SINCE, "this Python has no sys.monitoring")
@unittest.skipUnless(_has_coverage(), "coverage is not installed")
class CoverageCoreTest(unittest.TestCase):
    def test_the_rcfile_selects_the_sys_monitoring_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, SUBJECT_NAME).write_text(SUBJECT_SOURCE)
            env = {name: value for name, value in os.environ.items() if name != CORE_OVERRIDE}
            # Its own data file and root, so a run inside `make coverage` adds
            # nothing to the sweep's data.
            env["COVERAGE_FILE"] = os.path.join(tmp, DATA_NAME)
            env["COVERAGE_ROOT"] = tmp
            done = subprocess.run(
                [sys.executable, "-m", "coverage", "run", f"--rcfile={RCFILE}", "--debug=sys", SUBJECT_NAME],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS, check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(CORE_LINE, done.stdout + done.stderr, "coverage went back to the C tracer")


if __name__ == "__main__":
    unittest.main()
