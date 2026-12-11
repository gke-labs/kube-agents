"""The eval job marks the moment grading starts, before any unit launches.

`hack/ci-eval-pr.sh` writes `grading-started.json` into the artifacts just as the
fan-out begins. A reader of a build's artifacts tells two deaths apart by it: a
build with `release-under-test.json` and no `grading-started.json` died before
grading (the lease, the deploy); one with it and no full `eval-verdict.json` was
cut mid-grading.

This runs the real `write_grading_started` out of the real file with the
script's own constant, and checks that the top-level call comes after the
fan-out clock starts and before the first unit can launch: the replay lane's
live arm, the deferred launcher and the main queue.

Run:
  python3 -m unittest discover -s tests -p 'test_ci_eval_grading_started.py' -v
"""

import json
import pathlib
import re
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from _lift_shell import lift_constant, lift_function

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
CONSTANT = "EVAL_GRADING_STARTED_FILE"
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

    def run_writer(self, cases, repetitions):
        text = source()
        program = "\n".join(
            [
                "set -euo pipefail",
                lift_constant(CONSTANT, text, SCRIPT),
                lift_function(FUNCTION, text, SCRIPT),
                "TASK_NAMES=(" + " ".join(cases) + ")",
                f"EVAL_REPETITIONS={repetitions}",
                FUNCTION,
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            before = datetime.now(timezone.utc)
            result = subprocess.run(["bash", "-c", program], env={"ARTIFACT_DIR": tmp, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False)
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

    def test_the_call_comes_after_the_fanout_clock_and_before_any_unit_launches(self):
        text = source()
        call = top_level_line(rf"^{FUNCTION}$", text)
        clock = top_level_line(r'^EVAL_FANOUT_STARTED_EPOCH="\$\(date -u \+%s\)"$', text)
        self.assertLess(clock, call, "written once the fan-out clock starts")
        for first_launch in (r"^run_replay_lane_live_arm$", r"^start_deferred_launcher$", r'^launch_units "\$\{UNIT_QUEUE\}"'):
            with self.subTest(first_launch):
                self.assertLess(call, top_level_line(first_launch, text), "written before any unit can launch")


if __name__ == "__main__":
    unittest.main()
