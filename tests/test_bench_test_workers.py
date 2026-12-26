#!/usr/bin/env python3
"""`make test-bench` runs the bench harness tests on pytest-xdist workers.

The job is on the required check's path. A recipe that lost its `-n`, or
whose default went to one process, still passes every test and only makes
the check slower, so the recipe's command line is held here.
"""

import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _run_make import run_make  # noqa: E402

#: `make -n` prints the recipe and runs nothing; a few seconds is ample.
MAKE_TIMEOUT_SECONDS = 60
#: The variables the recipe reads. Dropped from the environment so an exported
#: value does not stand in for the Makefile's default.
WORKER_TUNABLES = ("BENCH_TEST_JOBS", "PYTHON_TEST_JOBS")
#: A worker count no machine's core count is, so the default is seen to follow
#: PYTHON_TEST_JOBS and not to equal it by chance.
SWEEP_JOBS = "37"
#: The value that turns the workers off: xdist runs `-n 0` in one process.
ONE_PROCESS = "0"
COMMAND = "python3 -m pytest -n %s bench/tests/"


class BenchTestWorkersTest(unittest.TestCase):
    def _recipe(self, *args):
        done = run_make(["-n", "test-bench", *args], timeout=MAKE_TIMEOUT_SECONDS, drop_env=WORKER_TUNABLES)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip().splitlines()

    def test_the_default_worker_count_is_the_sweeps(self):
        self.assertEqual(self._recipe(f"PYTHON_TEST_JOBS={SWEEP_JOBS}"), [COMMAND % SWEEP_JOBS])

    def test_zero_runs_one_process(self):
        self.assertEqual(self._recipe(f"BENCH_TEST_JOBS={ONE_PROCESS}"), [COMMAND % ONE_PROCESS])


if __name__ == "__main__":
    unittest.main()
