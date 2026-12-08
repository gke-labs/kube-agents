"""The Makefile's side of re-recording the Python test durations file.

`make python-test-durations-refresh` and `make python-test-durations-compare`
run scripts/python_test_durations_refresh.py. That script's own tests hold what
it does with each answer of `gh` and `git`; these cases hold what make passes
it, and that the shard count and the job name it looks for are the ones
`.github/workflows/python-tests.yml` has. A workflow that moves to another
number of shards, or renames the shard job, would otherwise leave the refresh
with no run it counts.

No case reaches the network: `gh` and `git` are the stand-ins of the script's
tests, first on PATH.
"""

import pathlib
import sys
import tempfile
import unittest

import yaml

_HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = _HERE.parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(REPO_ROOT))

from _run_make import run_make  # noqa: E402
from scripts import python_test_durations_refresh as refresh  # noqa: E402
from scripts import python_test_shards as shards  # noqa: E402
from scripts.test_python_test_durations_refresh import (  # noqa: E402
    CHECKED_IN_FILE,
    add_run,
    calls,
    job,
    log,
    stand_ins,
)

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "python-tests.yml"
SHARD_JOB = "test-shard"
#: The expression the workflow's shard job name holds for the shard's number.
SHARD_EXPRESSION = "${{ matrix.shard }}"
REFRESH_TARGET = "python-test-durations-refresh"
COMPARE_TARGET = "python-test-durations-compare"
MAKE_TIMEOUT_SECONDS = 120
COUNT_MARKER = "CI-SHARDS:"
#: Prints the shard count the two targets pass.
COUNT_MAKEFILE = f"""\
include Makefile
print-ci-shards:
\t@echo "{COUNT_MARKER}$(PYTHON_TEST_CI_SHARDS)"
"""
SWEEP_FILES = "PYTHON_TEST_FILES=tests/test_a.py tests/test_b.py tests/test_c.py tests/test_d.py"


def make_ci_shards() -> int:
    """PYTHON_TEST_CI_SHARDS as make expands it."""
    with tempfile.TemporaryDirectory() as tmp:
        wrapper = pathlib.Path(tmp, "wrapper.mk")
        wrapper.write_text(COUNT_MAKEFILE)
        done = run_make(
            ["-I", str(REPO_ROOT), "-f", str(wrapper), "print-ci-shards"],
            timeout=MAKE_TIMEOUT_SECONDS,
            drop_env=("PYTHON_TEST_CI_SHARDS",),
        )
    lines = [line for line in done.stdout.splitlines() if line.startswith(COUNT_MARKER)]
    assert lines, done.stderr
    return int(lines[-1][len(COUNT_MARKER) :])


class WorkflowAgreementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.shard_job = cls.workflow["jobs"][SHARD_JOB]
        cls.matrix = cls.shard_job["strategy"]["matrix"]["shard"]

    def test_the_shard_count_is_the_workflows_matrix(self):
        self.assertEqual(make_ci_shards(), len(self.matrix))

    def test_the_script_finds_the_workflows_shard_jobs_by_name(self):
        name = self.shard_job["name"]
        self.assertIn(SHARD_EXPRESSION, name)
        jobs = [
            {"databaseId": shard, "name": name.replace(SHARD_EXPRESSION, str(shard)), "conclusion": refresh.GREEN}
            for shard in self.matrix
        ]
        self.assertEqual(refresh.shard_jobs(jobs, len(self.matrix)), {shard: shard for shard in self.matrix})

    def test_the_script_reads_this_workflows_push_runs_on_main(self):
        self.assertEqual(refresh.WORKFLOW, WORKFLOW.name)
        # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertIn(refresh.BRANCH, triggers[refresh.EVENT]["branches"])


class RefreshTargetTest(unittest.TestCase):
    def test_it_writes_the_durations_file_from_the_runs_with_the_workflows_shard_count(self):
        count = make_ci_shards()
        with stand_ins() as (fixtures, env):
            jobs = [job(100 + shard, shard, count) for shard in range(1, count + 1)]
            logs = {
                100 + shard: log(f"==> tests/test_{shard}.py", f"Ran 1 test in {shard * 10}.000s")
                for shard in range(1, count + 1)
            }
            add_run(fixtures, 1, jobs, logs)
            durations = fixtures / "durations.tsv"
            done = run_make(
                [REFRESH_TARGET, f"PYTHON_TEST_DURATIONS={durations}", "PYTHON_TEST_DURATIONS_RUNS=1"],
                timeout=MAKE_TIMEOUT_SECONDS,
                extra_env=env,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(
                shards.read_durations(durations),
                {f"tests/test_{shard}.py": shard * 10.0 for shard in range(1, count + 1)},
            )

    def test_it_fails_and_writes_nothing_when_no_run_counts(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 1, [job(11, 1, 1)], {11: log("==> tests/test_a.py", "Ran 1 test in 30.000s")})
            durations = fixtures / "durations.tsv"
            done = run_make(
                [REFRESH_TARGET, f"PYTHON_TEST_DURATIONS={durations}"],
                timeout=MAKE_TIMEOUT_SECONDS,
                extra_env=env,
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse(durations.exists())
            self.assertNotIn("Wrote", done.stdout)


class CompareTargetTest(unittest.TestCase):
    def compare(self, checked_in, refreshed, ref=()):
        with stand_ins() as (fixtures, env):
            (fixtures / CHECKED_IN_FILE).write_text(checked_in)
            durations = fixtures / "durations.tsv"
            durations.write_text(refreshed)
            done = run_make(
                [COMPARE_TARGET, f"PYTHON_TEST_DURATIONS={durations}", SWEEP_FILES, "PYTHON_TEST_CI_SHARDS=2", *ref],
                timeout=MAKE_TIMEOUT_SECONDS,
                extra_env=env,
            )
            return done, calls(fixtures)

    def test_it_compares_the_file_at_head_with_the_working_trees(self):
        done, made = self.compare(
            "100\ttests/test_a.py\n90\ttests/test_b.py\n",
            "100\ttests/test_a.py\n90\ttests/test_b.py\n100\ttests/test_c.py\n90\ttests/test_d.py\n",
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("refresh=true", done.stdout.splitlines())
        self.assertTrue(made[-1].endswith(f"show HEAD:{refresh.DURATIONS_REPO_PATH}"), made)

    def test_an_unchanged_file_is_not_a_refresh(self):
        text = "100\ttests/test_a.py\n90\ttests/test_b.py\n"
        done, _ = self.compare(text, text)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("refresh=false", done.stdout.splitlines())

    def test_the_ref_can_be_named(self):
        text = "100\ttests/test_a.py\n"
        done, made = self.compare(text, text, ref=("PYTHON_TEST_DURATIONS_REF=origin/main",))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(made[-1].endswith(f"show origin/main:{refresh.DURATIONS_REPO_PATH}"), made)


class HelpTest(unittest.TestCase):
    def test_make_help_lists_both_targets(self):
        done = run_make(["help"], timeout=MAKE_TIMEOUT_SECONDS)
        for target in (REFRESH_TARGET, COMPARE_TARGET):
            with self.subTest(target=target):
                self.assertIn(target, done.stdout)


if __name__ == "__main__":
    unittest.main()
