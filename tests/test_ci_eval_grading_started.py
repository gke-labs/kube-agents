"""The eval job marks the moment grading starts, before any unit launches.

`hack/ci-eval-pr.sh` writes `grading-started.json` into the artifacts just as the
fan-out begins. A reader of a build's artifacts tells two deaths apart by it: a
build with `release-under-test.json` and no `grading-started.json` died before
grading (the lease, the deploy); one with it and no full `eval-verdict.json` was
cut mid-grading.

This runs the real `write_grading_started` out of the real file with the
script's own constant, and checks that the top-level call comes once the
fan-out begins and before the first unit can launch: the replay lane's live
arm, the deferred launcher and the main queue. With no artifact directory it
writes nothing and the eval goes on; a write that fails stops the eval before
any unit launches, since the validated list's fetch skips a finished build with
no marker, no case file and no verdict.

Run:
  python3 -m unittest discover -s tests -p 'test_ci_eval_grading_started.py' -v
"""

import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from _lift_shell import lift_constant, lift_function

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
from eval_dashboard import validated_capabilities_list as vcl  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
CONSTANT = "EVAL_GRADING_STARTED_FILE"
EXIT_CONSTANT = "EVAL_GRADING_STARTED_WRITE_FAILED_EXIT"
FUNCTION = "write_grading_started"
CLOCK_SKEW = timedelta(minutes=1)


def source() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def top_level_line(pattern: str, text: str) -> int:
    """The offset of the first column-0 line matching `pattern`."""
    match = re.search(pattern, text, re.M)
    if match is None:
        raise AssertionError(f"{SCRIPT} has no top-level line matching {pattern!r}")
    return match.start()


class GradingStartedTest(unittest.TestCase):
    def test_the_artifact_is_named_grading_started_json(self):
        self.assertEqual(lift_constant(CONSTANT, source(), SCRIPT).strip(), f'readonly {CONSTANT}="grading-started.json"')

    def run_program(self, cases, repetitions, artifact_dir, cwd):
        """Runs the real writer under set -u in `cwd`; ARTIFACT_DIR is unset when artifact_dir is None."""
        text = source()
        program = "\n".join(
            [
                "set -euo pipefail",
                lift_constant(CONSTANT, text, SCRIPT),
                lift_constant(EXIT_CONSTANT, text, SCRIPT),
                lift_function(FUNCTION, text, SCRIPT),
                "TASK_NAMES=(" + " ".join(cases) + ")",
                f"EVAL_REPETITIONS={shlex.quote(str(repetitions))}",
                FUNCTION,
                "echo after-the-marker",
            ]
        )
        env = {"PATH": "/usr/bin:/bin"}
        if artifact_dir is not None:
            env["ARTIFACT_DIR"] = str(artifact_dir)
        return subprocess.run(["bash", "-c", program], env=env, cwd=cwd, capture_output=True, text=True, check=False)

    def run_writer(self, cases, repetitions):
        with tempfile.TemporaryDirectory() as tmp:
            before = datetime.now(timezone.utc)
            result = self.run_program(cases, repetitions, tmp, tmp)
            after = datetime.now(timezone.utc)
            self.assertEqual(result.returncode, 0, result.stderr)
            doc = json.loads((pathlib.Path(tmp) / "grading-started.json").read_text(encoding="utf-8"))
        return doc, before, after

    def test_it_records_when_grading_started_and_how_much_was_queued(self):
        doc, before, after = self.run_writer(["case-a", "case-b", "case-c"], 2)
        self.assertEqual(set(doc), {"started_at", "cases", "repetitions"})
        self.assertEqual((doc["cases"], doc["repetitions"]), (3, 2))
        self.assertRegex(doc["started_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        started = datetime.strptime(doc["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertTrue(before - CLOCK_SKEW <= started <= after + CLOCK_SKEW, (before, started, after))

    def test_counts_are_json_numbers(self):
        doc, _, _ = self.run_writer(["only-case"], 10)
        self.assertIs(type(doc["cases"]), int)
        self.assertIs(type(doc["repetitions"]), int)
        self.assertEqual((doc["cases"], doc["repetitions"]), (1, 10))

    def test_every_repetitions_spelling_is_a_json_integer(self):
        # The EVAL_REPETITIONS check takes 02 and +3; the marker must still be valid JSON.
        for spelling, number in (("02", 2), ("+3", 3), (" 3", 3)):
            with self.subTest(spelling=spelling):
                doc, _, _ = self.run_writer(["only-case"], spelling)
                self.assertIs(type(doc["repetitions"]), int)
                self.assertEqual(doc["repetitions"], number)

    def test_with_no_artifact_directory_it_writes_nothing_and_the_eval_goes_on(self):
        with tempfile.TemporaryDirectory() as cwd:
            result = self.run_program(["a"], 2, None, cwd)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "after-the-marker")
            self.assertEqual(list(pathlib.Path(cwd).iterdir()), [])

    def test_a_failed_write_stops_the_eval_before_grading(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "no-such-dir"
            result = self.run_program(["a"], 2, missing, tmp)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), "", "nothing after the marker runs")
            self.assertIn("ERROR: could not write", result.stderr)
            self.assertIn(str(missing / "grading-started.json"), result.stderr)
            self.assertFalse(missing.exists())

    def test_a_failed_write_stops_the_eval_without_set_e(self):
        # The exit is the function's own, not set -e's: a caller under `if` or `||` still stops.
        with tempfile.TemporaryDirectory() as tmp:
            text = source()
            program = "\n".join(
                [
                    lift_constant(CONSTANT, text, SCRIPT),
                    lift_constant(EXIT_CONSTANT, text, SCRIPT),
                lift_constant(EXIT_CONSTANT, text, SCRIPT),
                    lift_function(FUNCTION, text, SCRIPT),
                    "TASK_NAMES=(a)",
                    "EVAL_REPETITIONS=2",
                    f"{FUNCTION} || true",
                    "echo after-the-marker",
                ]
            )
            env = {"PATH": "/usr/bin:/bin", "ARTIFACT_DIR": str(pathlib.Path(tmp) / "no-such-dir")}
            result = subprocess.run(["bash", "-c", program], env=env, cwd=tmp, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("after-the-marker", result.stdout)

    def test_the_failed_write_exits_with_the_name_the_validated_list_fetch_reads(self):
        # fetch skips a markerless build only for a release whose script holds this name, so the
        # fatal write must use it and the probe must look for it.
        text = source()
        self.assertEqual(vcl.MARKER_WRITER, EXIT_CONSTANT)
        self.assertEqual(lift_constant(EXIT_CONSTANT, text, SCRIPT).strip(), f"readonly {EXIT_CONSTANT}=1")
        self.assertIn(f'exit "${{{EXIT_CONSTANT}}}"', lift_function(FUNCTION, text, SCRIPT))

    def test_the_call_comes_as_the_fanout_begins_and_before_any_unit_launches(self):
        text = source()
        call = top_level_line(rf"^{FUNCTION}$", text)
        fanout = top_level_line(r'^profile_begin "task fan-out', text)
        clock = top_level_line(r'^EVAL_FANOUT_STARTED_EPOCH="\$\(date -u \+%s\)"$', text)
        self.assertLess(fanout, call, "written once the fan-out begins, with its matrix final")
        self.assertLess(call, clock, "written before the fan-out clock, which sits right before the replay lane's live arm")
        for first_launch in (r"^run_replay_lane_live_arm$", r"^start_deferred_launcher$", r'^launch_units "\$\{UNIT_QUEUE\}"'):
            with self.subTest(first_launch):
                self.assertLess(call, top_level_line(first_launch, text), "written before any unit can launch")


if __name__ == "__main__":
    unittest.main()
