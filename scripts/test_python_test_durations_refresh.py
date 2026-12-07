#!/usr/bin/env python3
"""Tests for scripts/python_test_durations_refresh.py.

The script calls `gh` and `git`. Each case here puts stand-ins for both first
on PATH, so no case reaches the network or reads this checkout's history. The
stand-in `gh` answers from a directory of fixtures and writes down each call.
scripts/test_python_test_shards.py holds the rules the script applies;
tests/test_python_test_durations_refresh.py holds the Makefile's side.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from scripts import python_test_durations_refresh as refresh  # noqa: E402
from scripts import python_test_shards as shards  # noqa: E402

SCRIPT = _REPO_ROOT / "scripts" / "python_test_durations_refresh.py"
#: Where the stand-ins read their fixtures and write their calls.
FIXTURES_ENV = "REFRESH_TEST_FIXTURES"
CALLS_FILE = "calls.txt"
RUNS_FILE = "runs.json"
CHECKED_IN_FILE = "checked-in.tsv"
#: `gh run list` prints runs.json; `gh run view <run> --json jobs` prints
#: <run>.json; `gh run view <run> --job <job> --log` prints <job>.log. A
#: fixture that is missing is a failed call, as a run gh cannot read is.
FAKE_GH = f"""\
#!{sys.executable}
import os, pathlib, sys
fixtures = pathlib.Path(os.environ["{FIXTURES_ENV}"])
args = sys.argv[1:]
with open(fixtures / "{CALLS_FILE}", "a") as calls:
    calls.write(" ".join(args) + "\\n")
if args[:2] == ["run", "list"]:
    name = "{RUNS_FILE}"
elif "--job" in args:
    name = args[args.index("--job") + 1] + ".log"
else:
    name = args[2] + ".json"
if not (fixtures / name).is_file():
    sys.exit(f"no fixture {{name}}")
sys.stdout.write((fixtures / name).read_text())
"""
#: `git show <ref>:<path>` prints checked-in.tsv.
FAKE_GIT = f"""\
#!{sys.executable}
import os, pathlib, sys
fixtures = pathlib.Path(os.environ["{FIXTURES_ENV}"])
with open(fixtures / "{CALLS_FILE}", "a") as calls:
    calls.write("git " + " ".join(sys.argv[1:]) + "\\n")
if not (fixtures / "{CHECKED_IN_FILE}").is_file():
    sys.exit("no such ref")
sys.stdout.write((fixtures / "{CHECKED_IN_FILE}").read_text())
"""
SHARDS = 2
JOB_NAME = "Run Python Unit Tests (shard {}/{})"
LOG_PREFIX = "Run Python Unit Tests (shard 1/2)\tRun Python unit tests under coverage\t2026-12-07T16:00:00.0000000Z "
A_30 = ("==> tests/test_a.py", "Ran 1 test in 30.000s")
B_70 = ("==> tests/test_b.py", "Ran 1 test in 70.000s")
A_10 = ("==> tests/test_a.py", "Ran 1 test in 10.000s")
B_50 = ("==> tests/test_b.py", "Ran 1 test in 50.000s")


#: Whether the real git can show this checkout's HEAD: not in an image that holds the tree alone.
IN_A_GIT_CHECKOUT = (
    subprocess.run(["git", "-C", str(_REPO_ROOT), "rev-parse", "--verify", "-q", "HEAD"], capture_output=True).returncode
    == 0
)


def log(*lines: str) -> str:
    return "".join(f"{LOG_PREFIX}{line}\n" for line in lines)


def job(job_id: int, shard: int, count: int = SHARDS, conclusion: str = "success") -> dict:
    return {"databaseId": job_id, "name": JOB_NAME.format(shard, count), "conclusion": conclusion}


THREE_SHARD_JOBS = [job(21, 1, 3), job(22, 2, 3), job(23, 3, 3)]


@contextlib.contextmanager
def stand_ins():
    """Yield (fixtures directory, environment with the stand-ins first on PATH)."""
    with tempfile.TemporaryDirectory() as tmp:
        fixtures, tools = Path(tmp, "fixtures"), Path(tmp, "bin")
        fixtures.mkdir()
        tools.mkdir()
        for name, source in (("gh", FAKE_GH), ("git", FAKE_GIT)):
            tool = tools / name
            tool.write_text(source)
            tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        env[FIXTURES_ENV] = str(fixtures)
        env.pop(refresh.REPOSITORY_ENV, None)
        yield fixtures, env


def add_run(fixtures: Path, run: int, jobs: list[dict], logs: dict[int, str]) -> None:
    """Add one run after the ones already there (gh lists newest first), with its jobs' logs."""
    runs_file = fixtures / RUNS_FILE
    runs = json.loads(runs_file.read_text()) if runs_file.is_file() else []
    runs_file.write_text(json.dumps([*runs, {"databaseId": run}]))
    (fixtures / f"{run}.json").write_text(json.dumps({"jobs": jobs}))
    for job_id, text in logs.items():
        (fixtures / f"{job_id}.log").write_text(text)


def calls(fixtures: Path) -> list[str]:
    path = fixtures / CALLS_FILE
    return path.read_text().splitlines() if path.is_file() else []


def run_script(env: dict, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True, env=env)


class ShardJobsTest(unittest.TestCase):
    def test_a_run_with_one_green_job_a_shard_counts(self):
        join = {"databaseId": 13, "name": "Run Python Unit Tests", "conclusion": "success"}
        self.assertEqual(refresh.shard_jobs([job(11, 1), job(12, 2), join], 2), {1: 11, 2: 12})

    def test_a_run_with_another_number_of_shards_does_not_count(self):
        self.assertIsNone(refresh.shard_jobs(THREE_SHARD_JOBS, 2))
        self.assertIsNone(refresh.shard_jobs(THREE_SHARD_JOBS, 5))

    def test_a_run_with_a_shard_missing_or_not_green_does_not_count(self):
        self.assertIsNone(refresh.shard_jobs([job(11, 1)], 2))
        self.assertIsNone(refresh.shard_jobs([job(11, 1), job(12, 2, conclusion="failure")], 2))

    def test_the_name_is_the_one_the_workflow_gives_a_shard_job(self):
        other = {"databaseId": 12, "name": "Bench (shard 2/2)", "conclusion": "success"}
        self.assertIsNone(refresh.shard_jobs([job(11, 1), other], 2))


class RecordTest(unittest.TestCase):
    def test_it_writes_the_median_of_the_runs_that_count(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 3, THREE_SHARD_JOBS, {})
            add_run(fixtures, 2, [job(31, 1), job(32, 2)], {31: log(*A_10), 32: log(*B_50)})
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            durations = fixtures / "durations.tsv"
            done = run_script(env, "record", str(durations), "2", str(SHARDS))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(shards.read_durations(durations), {"tests/test_a.py": 20.0, "tests/test_b.py": 60.0})
            self.assertIn("run 3:", done.stderr)
            self.assertNotIn("--job 21", "\n".join(calls(fixtures)))

    def test_it_stops_at_a_run_that_does_not_count_after_one_that_did(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 4, THREE_SHARD_JOBS, {})
            add_run(fixtures, 3, [job(31, 1), job(32, 2)], {31: log(*A_10), 32: log(*B_50)})
            add_run(fixtures, 2, THREE_SHARD_JOBS, {})
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            durations = fixtures / "durations.tsv"
            done = run_script(env, "record", str(durations), "1", str(SHARDS))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(shards.read_durations(durations), {"tests/test_a.py": 10.0, "tests/test_b.py": 50.0})
            viewed = [call.split()[2] for call in calls(fixtures) if call.startswith("run view ")]
            self.assertEqual(sorted(set(viewed)), ["3", "4"])

    def test_fewer_runs_that_count_than_asked_for_fails_and_keeps_the_file(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 4, THREE_SHARD_JOBS, {})
            add_run(fixtures, 3, [job(31, 1), job(32, 2)], {31: log(*A_10), 32: log(*B_50)})
            add_run(fixtures, 2, THREE_SHARD_JOBS, {})
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            durations = fixtures / "durations.tsv"
            durations.write_text("kept\n")
            done = run_script(env, "record", str(durations), "5", str(SHARDS))
            self.assertEqual(done.returncode, refresh.EXIT_FAILED, done.stderr)
            self.assertIn("1 of the 5 runs asked for", done.stderr)
            self.assertEqual(durations.read_text(), "kept\n")
            # The scan stops at the first run that does not count after one that did.
            viewed = [call.split()[2] for call in calls(fixtures) if call.startswith("run view ")]
            self.assertEqual(sorted(set(viewed)), ["2", "3", "4"])
            # No log is downloaded for a record that is not written.
            self.assertNotIn("--log", " ".join(calls(fixtures)))

    def test_more_runs_than_the_scan_reads_fails_before_any_call(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            durations = fixtures / "durations.tsv"
            durations.write_text("kept\n")
            asked = str(refresh.RUN_SCAN_LIMIT + 1)
            done = run_script(env, "record", str(durations), asked, str(SHARDS))
            self.assertEqual(done.returncode, refresh.EXIT_FAILED, done.stderr)
            self.assertIn(f"at most {refresh.RUN_SCAN_LIMIT}", done.stderr)
            self.assertEqual(durations.read_text(), "kept\n")
            self.assertEqual(calls(fixtures), [])

    def test_it_reads_green_push_runs_of_the_workflow_on_main(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            run_script(env, "record", str(fixtures / "durations.tsv"), "1", str(SHARDS))
            listed = calls(fixtures)[0].split()
        for flag, value in (
            ("--repo", "gke-labs/kube-agents"),
            ("--workflow", "python-tests.yml"),
            ("--branch", "main"),
            ("--event", "push"),
            ("--status", "success"),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(listed[listed.index(flag) + 1], value)

    def test_it_stops_at_the_number_of_runs_asked_for(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 2, [job(21, 1), job(22, 2)], {21: log(*A_10), 22: log(*B_50)})
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            durations = fixtures / "durations.tsv"
            done = run_script(env, "record", str(durations), "1", str(SHARDS))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(shards.read_durations(durations), {"tests/test_a.py": 10.0, "tests/test_b.py": 50.0})
            self.assertFalse([call for call in calls(fixtures) if call.startswith("run view 1 ")])

    def test_the_repository_follows_gh_repo(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: log(*B_70)})
            fork = dict(env, GH_REPO="someone/fork")
            done = run_script(fork, "record", str(fixtures / "durations.tsv"), "1", str(SHARDS))
            self.assertEqual(done.returncode, 0, done.stderr)
            made = calls(fixtures)
            self.assertTrue(made)
            self.assertTrue(all("--repo someone/fork" in call for call in made), made)

    def assert_fails_and_keeps_the_file(self, fixtures: Path, env: dict, message: str) -> None:
        durations = fixtures / "durations.tsv"
        before = shards.DURATIONS_HEADER + "40\ttests/test_kept.py\n"
        durations.write_text(before)
        done = run_script(env, "record", str(durations), "1", str(SHARDS))
        self.assertEqual(done.returncode, refresh.EXIT_FAILED, done.stderr)
        self.assertIn(message, done.stderr)
        self.assertEqual(durations.read_text(), before)

    def test_no_run_that_counts_fails_and_keeps_the_file(self):
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 2, THREE_SHARD_JOBS, {})
            self.assert_fails_and_keeps_the_file(fixtures, env, "no green push run")

    def test_no_green_run_at_all_fails_and_keeps_the_file(self):
        with stand_ins() as (fixtures, env):
            (fixtures / RUNS_FILE).write_text("[]")
            self.assert_fails_and_keeps_the_file(fixtures, env, "no green push run")

    def test_a_log_with_no_block_fails_and_keeps_the_file(self):
        for text in ("", log("Ran 1 test in 30.000s")):
            with self.subTest(text=text), stand_ins() as (fixtures, env):
                add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30), 12: text})
                self.assert_fails_and_keeps_the_file(fixtures, env, "shard 2")

    def test_a_failed_gh_call_fails_and_keeps_the_file(self):
        with stand_ins() as (fixtures, env):
            self.assert_fails_and_keeps_the_file(fixtures, env, "no fixture runs.json")
        with stand_ins() as (fixtures, env):
            add_run(fixtures, 1, [job(11, 1), job(12, 2)], {11: log(*A_30)})
            self.assert_fails_and_keeps_the_file(fixtures, env, "no fixture 12.log")


class CompareTest(unittest.TestCase):
    FILES = "tests/test_a.py\ntests/test_b.py\ntests/test_c.py\ntests/test_d.py\n"

    def compare(
        self, checked_in: str, refreshed: str, workers: str = "1", ref: str = "HEAD"
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        with stand_ins() as (fixtures, env):
            (fixtures / CHECKED_IN_FILE).write_text(checked_in)
            durations = fixtures / "durations.tsv"
            durations.write_text(refreshed)
            done = run_script(env, "compare", ref, str(durations), str(SHARDS), workers, stdin=self.FILES)
            return done, calls(fixtures)

    def test_the_same_durations_are_not_a_refresh(self):
        text = "60\ttests/test_a.py\n50\ttests/test_b.py\n"
        done, made = self.compare(text, text)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], "refresh=false")
        self.assertEqual(
            made, [f"git -C {_REPO_ROOT} show --end-of-options HEAD:scripts/python_test_durations.tsv"]
        )

    def test_a_split_the_new_durations_unbalance_is_a_refresh(self):
        # The checked-in file puts a alone and b with c and d. Re-recorded, c and d are long
        # too, so that split's second shard holds three of the four long files.
        done, _ = self.compare(
            "100\ttests/test_a.py\n90\ttests/test_b.py\n",
            "100\ttests/test_a.py\n90\ttests/test_b.py\n100\ttests/test_c.py\n90\ttests/test_d.py\n",
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertEqual(len(lines), SHARDS + 2)
        self.assertIn("283 s wall on 1 worker with the checked-in durations, 192 s re-recorded", lines[-2])
        self.assertEqual(lines[-1], "refresh=true")

    def test_the_prediction_is_for_the_workers_named(self):
        # Four files on four workers: each split's shards take their longest file.
        done, _ = self.compare(
            "100\ttests/test_a.py\n90\ttests/test_b.py\n",
            "100\ttests/test_a.py\n90\ttests/test_b.py\n100\ttests/test_c.py\n90\ttests/test_d.py\n",
            workers="4",
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertIn("101 s wall on 4 workers with the checked-in durations, 101 s re-recorded", lines[-2])
        self.assertEqual(lines[-1], "refresh=false")

    def test_a_durations_file_with_no_entry_on_either_side_fails(self):
        good = "100\ttests/test_a.py\n"
        for hollow in ("", shards.DURATIONS_HEADER, "\n"):
            for checked_in, refreshed, message in (
                (hollow, good, "no entry in scripts/python_test_durations.tsv at HEAD"),
                (good, hollow, "no entry in the durations file at"),
            ):
                with self.subTest(hollow=hollow, message=message):
                    done, _ = self.compare(checked_in, refreshed)
                    self.assertEqual(done.returncode, refresh.EXIT_FAILED)
                    self.assertIn(message, done.stderr)
                    self.assertEqual(done.stdout, "")

    def test_a_ref_that_starts_with_a_dash_reaches_git_after_end_of_options(self):
        text = "60\ttests/test_a.py\n"
        for ref in ("--output=/tmp/x", "-p", "--"):
            with self.subTest(ref=ref):
                _, made = self.compare(text, text, ref=ref)
                (shown,) = made
                words = shown.split()
                self.assertEqual(words[-2:], ["--end-of-options", f"{ref}:scripts/python_test_durations.tsv"])
                self.assertEqual(words[:4], ["git", "-C", str(_REPO_ROOT), "show"])

    @unittest.skipUnless(IN_A_GIT_CHECKOUT, "needs git and this checkout's history")
    def test_git_itself_takes_such_a_ref_as_a_revision_it_does_not_have(self):
        """With the real git: `--output=<file>` as the ref would make `git show` write the file."""
        with tempfile.TemporaryDirectory() as tmp:
            durations = Path(tmp, "durations.tsv")
            durations.write_text("60\ttests/test_a.py\n")
            # `git show --output=<tmp>/out:scripts/python_test_durations.tsv` writes to that path.
            Path(tmp, "out:scripts").mkdir()
            written = Path(tmp, "out:scripts", "python_test_durations.tsv")
            done = subprocess.run(
                [sys.executable, str(SCRIPT), "compare", f"--output={tmp}/out", str(durations), "2", "4"],
                input=self.FILES,
                capture_output=True,
                text=True,
            )
            self.assertEqual(done.returncode, refresh.EXIT_FAILED, done.stdout)
            self.assertEqual(done.stdout, "")
            self.assertFalse(written.exists())

    def test_a_ref_git_cannot_show_fails(self):
        with stand_ins() as (fixtures, env):
            durations = fixtures / "durations.tsv"
            durations.write_text("")
            done = run_script(env, "compare", "no-such-ref", str(durations), str(SHARDS), "4", stdin=self.FILES)
        self.assertEqual(done.returncode, refresh.EXIT_FAILED)
        self.assertIn("no such ref", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_an_empty_list_of_files_fails(self):
        with stand_ins() as (fixtures, env):
            durations = fixtures / "durations.tsv"
            durations.write_text("60\ttests/test_a.py\n")
            for stdin in ("", "\n"):
                with self.subTest(stdin=stdin):
                    done = run_script(env, "compare", "HEAD", str(durations), str(SHARDS), "4", stdin=stdin)
                    self.assertEqual(done.returncode, refresh.EXIT_FAILED)
                    self.assertIn("no test file", done.stderr)
                    self.assertEqual(done.stdout, "")
            self.assertEqual(calls(fixtures), [])

    def test_a_durations_file_that_is_not_there_fails(self):
        with stand_ins() as (fixtures, env):
            absent = fixtures / "absent.tsv"
            done = run_script(env, "compare", "HEAD", str(absent), str(SHARDS), "4", stdin=self.FILES)
        self.assertEqual(done.returncode, refresh.EXIT_FAILED)
        self.assertIn(str(absent), done.stderr)
        self.assertEqual(done.stdout, "")


class UsageTest(unittest.TestCase):
    def test_anything_else_is_a_usage_error(self):
        for args in (
            (),
            ("record",),
            ("record", "x", "5"),
            ("record", "x", "0", "5"),
            ("record", "x", "5", "0"),
            ("record", "x", "five", "5"),
            ("compare", "HEAD", "x", "2"),
            ("compare", "HEAD", "x", "0", "4"),
            ("compare", "HEAD", "x", "2", "0"),
            ("compare", "HEAD", "x", "2", "four"),
            ("compare", "HEAD", "x", "2", str(shards.MAX_WORKERS + 1)),
            ("compare", "HEAD", "x", "2", "9" * 30),
            ("record", "x", "5", "5", "4"),
            ("fetch", "x", "5", "5"),
        ):
            with self.subTest(args=args), stand_ins() as (fixtures, env):
                done = run_script(env, *args)
                self.assertEqual(done.returncode, refresh.EXIT_USAGE)
                self.assertIn("usage:", done.stderr)
                self.assertEqual(calls(fixtures), [])


if __name__ == "__main__":
    unittest.main()
