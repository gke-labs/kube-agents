"""The Makefile's side of re-recording the Python test durations file.

`make python-test-durations-refresh` and `make python-test-durations-compare`
run scripts/python_test_durations_refresh.py. That script's own tests hold what
it does with each answer of `gh` and `git`; these cases hold what make passes
it, and that the shard count, the job name it looks for and the workers of a
shard are the ones `.github/workflows/python-tests.yml` has. A workflow that
moves to another number of shards, or renames the shard job, would otherwise
leave the refresh with no run it counts; one that moves the shard job to a
runner with another number of cores, or sets PYTHON_TEST_JOBS, would leave the
comparison predicting a shard nobody runs.

No case reaches the network: `gh` and `git` are the stand-ins of the script's
tests, first on PATH.
"""

import os
import pathlib
import shutil
import subprocess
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
VALUE_MARKER = "VALUE:"
PRINT_TARGET = "print-value"
SHARDS_VARIABLE = "PYTHON_TEST_CI_SHARDS"
CI_JOBS_VARIABLE = "PYTHON_TEST_CI_JOBS"
#: What the sweep hands xargs as its number of workers.
JOBS_VARIABLE = "PYTHON_TEST_JOBS"
#: What the shard job's `runs-on` is while the pool is down: the hosted label
#: alone (.agents/rules/github_actions.md).
OUTAGE_RUNNER = "ubuntu-24.04"
#: The variable a GitHub Actions runner sets to say what kind it is, and its
#: value on the self-hosted pool.
RUNNER_ENVIRONMENT_VARIABLE = "RUNNER_ENVIRONMENT"
SELF_HOSTED = "self-hosted"
#: The cores of each runner the shard job may name, which is what `nproc`
#: prints there. The shard job runs on the self-hosted pool, whose sandbox
#: gives a job one more CPU than the runner container's limit of seven. A new
#: `runs-on` goes here with its cores.
RUNNER_CORES = {
    "${{ github.repository == 'gke-labs/kube-agents' && 'kube-agents-ubuntu-latest' || 'ubuntu-24.04' }}": 8,
}
NPROC = "nproc"
SWEEP_FILES = "PYTHON_TEST_FILES=tests/test_a.py tests/test_b.py tests/test_c.py tests/test_d.py"


def make_variable(name: str) -> int:
    """The Makefile's own value of a variable that holds a count, as make expands it."""
    with tempfile.TemporaryDirectory() as tmp:
        wrapper = pathlib.Path(tmp, "wrapper.mk")
        wrapper.write_text(f'include Makefile\n{PRINT_TARGET}:\n\t@echo "{VALUE_MARKER}$({name})"\n')
        done = run_make(
            ["-I", str(REPO_ROOT), "-f", str(wrapper), PRINT_TARGET],
            timeout=MAKE_TIMEOUT_SECONDS,
            drop_env=(name,),
        )
    lines = [line for line in done.stdout.splitlines() if line.startswith(VALUE_MARKER)]
    assert lines, done.stderr
    return int(lines[-1][len(VALUE_MARKER) :])


def make_ci_shards() -> int:
    return make_variable(SHARDS_VARIABLE)


class WorkflowAgreementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.shard_job = cls.workflow["jobs"][SHARD_JOB]
        cls.matrix = cls.shard_job["strategy"]["matrix"]["shard"]

    def test_the_shard_count_is_the_workflows_matrix(self):
        self.assertEqual(make_ci_shards(), len(self.matrix))

    def test_the_workers_are_the_cores_of_the_shard_jobs_runner(self):
        runner = self.shard_job["runs-on"]
        if runner == OUTAGE_RUNNER:
            self.skipTest("the shards are off the pool for an outage; the prediction keeps the pool's number")
        self.assertIn(runner, RUNNER_CORES)
        self.assertEqual(make_variable(CI_JOBS_VARIABLE), RUNNER_CORES[runner])

    @unittest.skipUnless(os.environ.get(RUNNER_ENVIRONMENT_VARIABLE) == SELF_HOSTED, "not a job on the self-hosted pool")
    @unittest.skipUnless(shutil.which(NPROC), "no nproc to ask")
    def test_a_pool_job_has_the_cores_the_prediction_counts(self):
        # Runs inside the shard sweep on the pool, which is the one place the number can be measured.
        cores = int(subprocess.run([NPROC], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(make_variable(CI_JOBS_VARIABLE), cores)

    def test_the_workflow_leaves_the_workers_to_the_runners_cores(self):
        # Set anywhere in the workflow, the variable is no longer `nproc` in the shard job.
        self.assertNotIn(JOBS_VARIABLE, WORKFLOW.read_text())

    @unittest.skipUnless(shutil.which(NPROC), "the Makefile falls back to a fixed number where nproc is missing")
    def test_the_sweeps_workers_are_the_machines_cores(self):
        cores = int(subprocess.run([NPROC], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(make_variable(JOBS_VARIABLE), cores)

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
    def compare(self, checked_in, refreshed, extra=(), environment=None):
        with stand_ins() as (fixtures, env):
            env = {**env, **(environment or {})}
            (fixtures / CHECKED_IN_FILE).write_text(checked_in)
            durations = fixtures / "durations.tsv"
            durations.write_text(refreshed)
            done = run_make(
                [
                    COMPARE_TARGET,
                    f"PYTHON_TEST_DURATIONS={durations}",
                    SWEEP_FILES,
                    "PYTHON_TEST_CI_SHARDS=2",
                    *(extra or (f"{CI_JOBS_VARIABLE}=1",)),
                ],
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
        self.assertTrue(made[-1].endswith(f"show --end-of-options HEAD:{refresh.DURATIONS_REPO_PATH}"), made)

    def test_it_predicts_for_the_workers_a_shard_job_has(self):
        text = "100\ttests/test_a.py\n90\ttests/test_b.py\n"
        count = make_variable(CI_JOBS_VARIABLE)
        done, _ = self.compare(text, text, extra=("PYTHON_TEST_DURATIONS_REF=HEAD", f"{CI_JOBS_VARIABLE}={count}"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"s wall on {count} workers with the checked-in durations", done.stdout)
        done, _ = self.compare(text, text, extra=(f"{CI_JOBS_VARIABLE}=3",))
        self.assertIn("s wall on 3 workers with the checked-in durations", done.stdout)

    def test_the_environment_names_the_workers_in_place_of_the_makefiles_number(self):
        # How the issue job gets the record job's number to the script's own make.
        text = "100\ttests/test_a.py\n90\ttests/test_b.py\n"
        done, _ = self.compare(
            text, text, extra=("PYTHON_TEST_DURATIONS_REF=HEAD",), environment={CI_JOBS_VARIABLE: "7"}
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("s wall on 7 workers with the checked-in durations", done.stdout)
        for bad in ("", "0", str(shards.MAX_WORKERS + 1)):
            with self.subTest(workers=bad):
                done, _ = self.compare(
                    text, text, extra=("PYTHON_TEST_DURATIONS_REF=HEAD",), environment={CI_JOBS_VARIABLE: bad}
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertNotIn("refresh=", done.stdout)

    def test_an_unchanged_file_is_not_a_refresh(self):
        text = "100\ttests/test_a.py\n90\ttests/test_b.py\n"
        done, _ = self.compare(text, text)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("refresh=false", done.stdout.splitlines())

    def test_the_ref_can_be_named(self):
        text = "100\ttests/test_a.py\n"
        done, made = self.compare(text, text, extra=("PYTHON_TEST_DURATIONS_REF=origin/main",))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(made[-1].endswith(f"show --end-of-options origin/main:{refresh.DURATIONS_REPO_PATH}"), made)


class HelpTest(unittest.TestCase):
    def test_make_help_lists_both_targets(self):
        done = run_make(["help"], timeout=MAKE_TIMEOUT_SECONDS)
        for target in (REFRESH_TARGET, COMPARE_TARGET):
            with self.subTest(target=target):
                self.assertIn(target, done.stdout)


if __name__ == "__main__":
    unittest.main()
