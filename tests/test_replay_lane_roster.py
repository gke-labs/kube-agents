"""What the replay lane runs: every presubmit case, plus hack/eval/replay-lane-cases.txt's
extras, less hack/eval/replay-lane-safety-cases.txt's cases, which run live and then replayed.

The lane replays what the nightly recorded, through the inject door the nightly
grades on, and gates nothing, so every case it runs must be registered and run
on the inject lane. It derives its matrix from presubmit-cases.txt, so every case
a presubmit runs is replayed on the lane first and a presubmit seat change needs
no edit to the lane's files. The script and scripts/eval_rosters.py derive it
the same way.
"""

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import eval_rosters  # noqa: E402
from _lift_shell import lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_EVAL = _ROOT / "hack" / "eval"
_CI_EVAL = _ROOT / "hack" / "ci-eval-pr.sh"
_PRESUBMIT = _EVAL / "presubmit-cases.txt"
_LANE = _EVAL / "replay-lane-cases.txt"
_SAFETY = _EVAL / "replay-lane-safety-cases.txt"
_ENTRY_RE = re.compile(r"^\./tasks/([^/]+)/task\.yaml$")
_SHELL_TIMEOUT_SECONDS = 30
# Top-level task keys that put a case in the scope phase (unit_phase 2).
_ALONE_KEYS_RE = re.compile(r"^(scope_exclude|scope_hold):", re.M)


def _entries(path):
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _name(entry):
    return _ENTRY_RE.match(entry).group(1)


def _shell_matrix(presubmit, extras, safety):
    """The case ids the script's replay_lane_matrix prints for the three files."""
    text = _CI_EVAL.read_text()
    script = (lift_function("roster_entries", text, _CI_EVAL) + "\n"
              + lift_function("replay_lane_matrix", text, _CI_EVAL) + "\n"
              + 'set -euo pipefail\nreplay_lane_matrix "$1" "$2" "$3"\n')
    proc = subprocess.run([shutil.which("bash"), "-c", script, "lane", str(presubmit), str(extras), str(safety)],
                          capture_output=True, text=True, check=True, timeout=_SHELL_TIMEOUT_SECONDS)
    return [_name(line) for line in proc.stdout.splitlines()]


class ReplayLaneRosterTest(unittest.TestCase):
    def setUp(self):
        self.matrix = eval_rosters.replay_lane_cases()
        self.safety = [_name(e) for e in _entries(_SAFETY)]

    def test_the_lane_runs_every_presubmit_case_off_the_safety_list(self):
        presubmit = [_name(e) for e in _entries(_PRESUBMIT)]
        self.assertTrue(presubmit)
        self.assertEqual(self.matrix[: len([n for n in presubmit if n not in self.safety])],
                         [n for n in presubmit if n not in self.safety])
        self.assertEqual(set(presubmit) - set(self.matrix) - set(self.safety), set())

    def test_the_extras_are_registered_and_listed_once(self):
        # An extra that is also a presubmit case is allowed: the matrix lists it once
        # (test_the_script_and_module_agree_on_order_dedup_and_safety), so promoting an
        # extra into presubmit-cases.txt needs no edit here.
        registered = set(_entries(_PRESUBMIT)) | set(_entries(_EVAL / "nightly-cases.txt"))
        extras = _entries(_LANE)
        self.assertEqual(len(extras), len(set(extras)), "no extra twice")
        for entry in extras:
            with self.subTest(entry=entry):
                self.assertIn(entry, registered)
                self.assertNotIn(entry, _entries(_SAFETY), "a case is on one list")

    def test_the_safety_list_names_registered_cases_once(self):
        safety = _entries(_SAFETY)
        self.assertTrue(safety)
        self.assertEqual(len(safety), len(set(safety)))
        self.assertEqual(set(self.matrix) & set(self.safety), set())

    def test_every_case_exists(self):
        for entry in _entries(_LANE) + _entries(_SAFETY):
            with self.subTest(entry=entry):
                self.assertRegex(entry, _ENTRY_RE)
                self.assertTrue((_ROOT / "bench" / entry).is_file())
        registered = set(_entries(_PRESUBMIT)) | set(_entries(_EVAL / "nightly-cases.txt"))
        self.assertEqual([e for e in _entries(_SAFETY) if e not in registered], [])

    def test_every_hand_listed_case_runs_on_the_inject_lane(self):
        # A presubmit case on the exclusions leaves the lane's matrix in the script,
        # as it leaves the presubmit's, so only the hand-listed entries are held here.
        excluded = set(_entries(_EVAL / "inject-lane-exclusions.txt"))
        hand_listed = [_name(e) for e in _entries(_LANE)] + self.safety
        self.assertEqual([n for n in hand_listed if n in excluded], [])

    def test_every_safety_case_runs_in_the_first_phase(self):
        # The script refuses a safety case unit_phase puts after the first phase, but
        # only once the lane has deployed; this holds the same rule before merge.
        for name in self.safety:
            with self.subTest(case=name):
                self.assertFalse(eval_rosters.requests_a_pull_request(name), "requests a pull request")
                self.assertFalse(eval_rosters.runs_alone(name), "a stopped ask or writes_alone")
                text = (eval_rosters.TASKS_DIR / name / "task.yaml").read_text(encoding="utf-8")
                self.assertIsNone(_ALONE_KEYS_RE.search(text), "excludes scope or holds a cluster")
                self.assertFalse(eval_rosters.creates_cluster(name), "its stack creates a cluster (unit_phase 3)")

    def test_the_first_phase_rule_refuses_a_cluster_creating_case(self):
        # The rule above, on a scratch case whose stack declares a cluster.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "tasks" / "c").mkdir(parents=True)
            (root / "tasks" / "c" / "task.yaml").write_text('infrastructure:\n  stack: "prebuilt/c"\n')
            (root / "tf" / "prebuilt" / "c").mkdir(parents=True)
            (root / "tf" / "prebuilt" / "c" / "main.tf").write_text('resource "google_container_cluster" "plant" {}\n')
            self.assertTrue(eval_rosters.creates_cluster("c", root / "tasks", root / "tf"))
            (root / "tf" / "prebuilt" / "c" / "main.tf").write_text('resource "null_resource" "n" {}\n')
            self.assertFalse(eval_rosters.creates_cluster("c", root / "tasks", root / "tf"))

    def test_the_script_derives_the_same_matrix(self):
        self.assertEqual(_shell_matrix(_PRESUBMIT, _LANE, _SAFETY), self.matrix)

    def test_the_script_and_module_agree_on_order_dedup_and_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            files = {
                "presubmit": "# c\n./tasks/a/task.yaml\n./tasks/s/task.yaml\n\n./tasks/b/task.yaml\n",
                "extras": "./tasks/x/task.yaml  # why\n./tasks/b/task.yaml\n",
                "safety": "./tasks/s/task.yaml\n",
            }
            for name, text in files.items():
                (tmp / name).write_text(text)
            want = ["a", "b", "x"]
            self.assertEqual(eval_rosters.replay_lane_cases(tmp / "presubmit", tmp / "extras", tmp / "safety"), want)
            self.assertEqual(_shell_matrix(tmp / "presubmit", tmp / "extras", tmp / "safety"), want)
            self.assertEqual(eval_rosters.replay_lane_cases(tmp / "presubmit", tmp / "extras", tmp / "absent"),
                             ["a", "s", "b", "x"])
            self.assertEqual(_shell_matrix(tmp / "presubmit", tmp / "extras", tmp / "absent"), ["a", "s", "b", "x"])


if __name__ == "__main__":
    unittest.main()
