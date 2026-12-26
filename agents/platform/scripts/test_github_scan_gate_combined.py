#!/usr/bin/env python3
"""The scan gate's side of the issue poll's combined request and stuck-work check.

Run: python3 -m pytest agents/platform/scripts/test_github_scan_gate_combined.py

The gate hands `resolver.py poll --walk` the two arguments only after a walk
report has shown that the resolver in the sandbox takes them, and asks for a
stuck-work check every `ISSUE_POLL_STUCK_CHECK_EVERY_S`.
"""

import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

gate = importlib.import_module("github_scan_gate")


def _walk(combined=None, stuck=None, after="o/c", seen=3):
    """A poll's walk report; `combined` None is a resolver from before the combined request."""
    walk = {"after": after, "behind": {}, "finished": seen, "seen": seen, "of": 3, "stopped": "", "held_at": ""}
    if combined is not None:
        walk["combined"] = combined
    if stuck is not None:
        walk["stuck"] = stuck
    return walk


class StuckCheckTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = mock.patch.dict("os.environ", {"HERMES_HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.state_file = Path(home.name) / gate.ISSUE_POLL_STATE
        self.now = 1_800_000_000.0

    def sweep(self, walk, seconds=0, payload=None):
        """One tick `seconds` after the first; (result, the combined words handed to the poll)."""
        if payload is None:
            payload = {"status": "NO_ISSUES", "walk": walk} if walk is not None else {"status": "NO_ISSUES"}
        with mock.patch.object(gate, "run_resolver_poll", return_value=payload) as poll, \
             mock.patch.object(gate.time, "time", return_value=self.now + seconds):
            result = gate.sweep_issues()
        return result, poll.call_args.kwargs.get("combined")

    def saved(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def test_the_check_runs_every_thirty_minutes_and_that_is_one_constant(self):
        self.assertEqual(gate.ISSUE_POLL_STUCK_CHECK_EVERY_S, 30 * 60)

    def started(self, quiet=2):
        """Two runs: the report that shows the resolver takes the arguments, then the first run that is handed one."""
        _, words = self.sweep(_walk(combined=0))
        self.assertIsNone(words)
        self.assertEqual(self.saved(), {"after": "o/c", "combined": 0})
        _, words = self.sweep(_walk(combined=quiet), seconds=600)
        self.assertEqual(words, ["--combined"])

    def test_a_resolver_from_before_the_combined_request_is_handed_neither_argument(self):
        for tick in range(4):
            _, words = self.sweep(_walk(), seconds=600 * tick)
            self.assertIsNone(words)
        self.assertEqual(self.saved(), {"after": "o/c"})

    def test_the_first_check_begins_after_the_first_run_that_left_a_repository_unlisted(self):
        self.started()
        self.assertEqual(self.saved(), {"after": "o/c", "combined": 2})
        _, words = self.sweep(_walk(combined=2, stuck={"done": True}), seconds=1200)
        self.assertEqual(words, ["--combined", "--stuck"])
        # Counted from the start of the run that began it.
        self.assertEqual(self.saved(), {"after": "o/c", "combined": 2, "stuck_at": self.now + 1200})

    def test_a_check_is_counted_from_the_start_of_the_run_that_began_it_not_its_end(self):
        self.started()
        # The run takes 400 seconds: the clock reads later each time it is asked.
        reads = iter([self.now + 1200] + [self.now + 1600] * 9)
        payload = {"status": "NO_ISSUES", "walk": _walk(combined=2, stuck={"done": True})}
        with mock.patch.object(gate, "run_resolver_poll", return_value=payload), \
             mock.patch.object(gate.time, "time", side_effect=lambda: next(reads)):
            gate.sweep_issues()
        self.assertEqual(self.saved()["stuck_at"], self.now + 1200)
        # So the third tick after it, 30 minutes after that start, begins the next.
        _, words = self.sweep(_walk(combined=2), seconds=1200 + 1800)
        self.assertEqual(words, ["--combined", "--stuck"])

    def test_no_check_begins_while_the_combined_request_leaves_no_repository_unlisted(self):
        # A forge with no combined request, or one that refuses the filter: every visit sweeps.
        self.started(quiet=0)
        for tick in range(2, 9):
            _, words = self.sweep(_walk(combined=0), seconds=600 * tick)
            self.assertEqual(words, ["--combined"])
        # The run after one that left some unlisted begins it.
        _, words = self.sweep(_walk(combined=4), seconds=600 * 9)
        self.assertEqual(words, ["--combined"])
        _, words = self.sweep(_walk(combined=4, stuck={"done": True}), seconds=600 * 10)
        self.assertEqual(words, ["--combined", "--stuck"])

    def test_the_next_check_begins_thirty_minutes_after_the_last_began(self):
        self.started()
        handed = {}
        for minutes in (20, 30, 40, 50, 60, 70, 80):
            walk = _walk(combined=2, stuck={"done": True}) if minutes in (20, 50, 80) else _walk(combined=2)
            _, handed[minutes] = self.sweep(walk, seconds=60 * minutes)
        self.assertEqual(
            handed,
            {
                20: ["--combined", "--stuck"],
                30: ["--combined"],
                40: ["--combined"],
                50: ["--combined", "--stuck"],
                60: ["--combined"],
                70: ["--combined"],
                80: ["--combined", "--stuck"],
            },
        )
        self.assertEqual(self.saved()["stuck_at"], self.now + 60 * 80)

    def test_a_tick_that_comes_a_little_early_is_still_the_third(self):
        self.started()
        self.sweep(_walk(combined=2, stuck={"done": True}), seconds=1200)
        _, words = self.sweep(_walk(combined=2), seconds=1200 + 1200 + 5)
        self.assertEqual(words, ["--combined"])
        _, words = self.sweep(_walk(combined=2, stuck={"done": True}), seconds=1200 + 1800 - 5)
        self.assertEqual(words, ["--combined", "--stuck"])

    def test_a_check_that_did_not_reach_the_end_goes_on_in_the_next_run_from_where_it_got(self):
        self.started()
        self.sweep(_walk(combined=0, stuck={"done": False, "after": "gitlab.example.com/acme/r12"}), seconds=1200)
        self.assertEqual(
            self.saved(),
            {"after": "o/c", "combined": 0, "stuck_at": self.now + 1200, "stuck_after": "gitlab.example.com/acme/r12"},
        )
        # It goes on whatever the last run counted.
        _, words = self.sweep(_walk(combined=0, stuck={"done": False, "after": "gitlab.example.com/acme/r25"}), seconds=1800)
        self.assertEqual(words, ["--combined", "--stuck", "--stuck-after=gitlab.example.com/acme/r12"])
        _, words = self.sweep(_walk(combined=5, stuck={"done": True}), seconds=2400)
        self.assertEqual(words, ["--combined", "--stuck", "--stuck-after=gitlab.example.com/acme/r25"])
        # The time is the one the check began at, not the run that ended it.
        self.assertEqual(self.saved(), {"after": "o/c", "combined": 5, "stuck_at": self.now + 1200})
        _, words = self.sweep(_walk(combined=5), seconds=3000)
        self.assertEqual(words, ["--combined", "--stuck"])

    def test_a_check_stopped_before_its_first_set_is_asked_for_again_from_the_start(self):
        self.started()
        self.sweep(_walk(combined=0, stuck={"done": False, "after": ""}), seconds=1200)
        self.assertEqual(self.saved()["stuck_after"], "")
        _, words = self.sweep(_walk(combined=0), seconds=1800)
        self.assertEqual(words, ["--combined", "--stuck"])

    def test_a_run_with_no_walk_report_forgets_the_arguments(self):
        self.started()
        self.sweep(_walk(combined=2, stuck={"done": False, "after": "o/a"}), seconds=1200)
        # The sandbox's resolver was put back to an older one: its plain poll answers.
        _, words = self.sweep(None, seconds=1800)
        self.assertEqual(words, ["--combined", "--stuck", "--stuck-after=o/a"])
        self.assertEqual(self.saved(), {"after": "o/c"})
        _, words = self.sweep(_walk(), seconds=2400)
        self.assertIsNone(words)

    def test_a_report_without_the_field_forgets_the_arguments(self):
        self.started()
        self.sweep(_walk(combined=2, stuck={"done": True}), seconds=1200)
        self.sweep(_walk(), seconds=1800)
        self.assertEqual(self.saved(), {"after": "o/c"})

    def test_a_card_that_was_not_filed_keeps_the_place_and_still_saves_the_check(self):
        self.sweep(_walk(combined=0, after="o/a"))
        self.sweep(_walk(combined=1, after="o/a"), seconds=600)
        payload = {
            "status": "FOUND",
            "repository": "o/b",
            "issue_number": 7,
            "title_plain": "broken",
            "walk": _walk(combined=1, stuck={"done": True}, after="o/b"),
        }
        result, words = self.sweep(None, seconds=1200, payload=payload)
        self.assertEqual(words, ["--combined", "--stuck"])
        result.settle(False)
        self.assertEqual(self.saved(), {"after": "o/a", "combined": 1, "stuck_at": self.now + 1200, "unfiled": 1})

    def test_a_saved_time_later_than_now_begins_the_check_again(self):
        self.state_file.parent.mkdir(parents=True)
        record = {"after": "o/c", "combined": 3, "stuck_at": self.now + 86400}
        self.state_file.write_text(json.dumps(record), encoding="utf-8")
        _, words = self.sweep(_walk(combined=3, stuck={"done": True}))
        self.assertEqual(words, ["--combined", "--stuck"])
        self.assertEqual(self.saved()["stuck_at"], self.now)

    def test_a_saved_record_that_is_not_the_gate_s_is_no_record(self):
        self.state_file.parent.mkdir(parents=True)
        for record in (
            {"combined": "3", "stuck_at": 5.0, "stuck_after": "o/a"},
            {"combined": True, "stuck_at": 5.0},
            {"combined": -1, "stuck_after": ""},
            {"stuck_at": 5.0, "stuck_after": "o/a"},
        ):
            with self.subTest(record=record):
                self.state_file.write_text(json.dumps(record), encoding="utf-8")
                self.assertEqual(gate._load_issue_poll_state(), {})
                self.assertEqual(gate._combined_args(gate._load_issue_poll_state(), self.now), [])
        self.state_file.write_text(json.dumps({"combined": 3, "stuck_at": "soon", "stuck_after": ["o/a"]}), encoding="utf-8")
        self.assertEqual(gate._load_issue_poll_state(), {"combined": 3})
        self.state_file.write_text(json.dumps({"combined": 3, "stuck_at": 5, "stuck_after": "x" * 600}), encoding="utf-8")
        self.assertEqual(gate._load_issue_poll_state(), {"combined": 3, "stuck_at": 5.0})

    def test_a_report_whose_fields_are_not_the_resolver_s_is_read_as_none(self):
        # `combined` that is no count is an older resolver's report.
        for combined in (True, "2", None, [1], -1):
            with self.subTest(combined=combined):
                state = gate._note_stuck_check({"combined": 1, "stuck_at": 1.0, "stuck_after": "o/a"}, {"combined": combined}, 5.0)
                self.assertEqual(state, {})
        # A place that is no name is the start of the list.
        state = gate._note_stuck_check({"combined": 1}, {"combined": 0, "stuck": {"done": "yes", "after": 7}}, 5.0)
        self.assertEqual(state, {"combined": 0, "stuck_at": 5.0, "stuck_after": ""})


class CombinedArgumentsTest(unittest.TestCase):
    def test_the_words_reach_the_resolver_as_the_arguments_it_parses(self):
        import argparse

        resolver_dir = Path(__file__).resolve().parent.parent / "skills/github-issue-resolver/scripts"
        sys.path.insert(0, str(resolver_dir))
        self.addCleanup(sys.path.remove, str(resolver_dir))
        resolver = importlib.import_module("resolver")
        answer = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps({"status": "NO_ISSUES"}), stderr="")
        for after in ("gitlab.example.com/acme/r12", "--walk", "a b/c"):
            with self.subTest(after=after):
                words = gate._combined_args({"combined": 0, "stuck_at": 1.0, "stuck_after": after}, 10.0)
                with mock.patch.object(gate, "_resolver_path", return_value=Path(__file__)), \
                     mock.patch.object(subprocess, "run", return_value=answer) as mock_run:
                    gate.run_resolver_poll("o/a", combined=words)
                argv = mock_run.call_args.args[0][2:]
                self.assertEqual(argv[:5], ["poll", "--walk", "--run-seconds", "480", "--after=o/a"])
                seen = []
                with mock.patch.object(sys, "argv", ["resolver.py", *argv]), \
                     mock.patch.object(resolver.sandbox_exec, "sandbox_enabled", return_value=False), \
                     mock.patch.object(resolver, "handle_poll", seen.append):
                    resolver.main()
                self.assertEqual(
                    seen,
                    [
                        argparse.Namespace(
                            subcommand="poll", walk=True, after="o/a", behind="", turn="", unfinished="", large="",
                            run_seconds=480, combined=True, stuck=True, stuck_after=after,
                        )
                    ],
                )

    def test_the_names_are_the_resolver_s(self):
        resolver_dir = Path(__file__).resolve().parent.parent / "skills/github-issue-resolver/scripts"
        sys.path.insert(0, str(resolver_dir))
        self.addCleanup(sys.path.remove, str(resolver_dir))
        resolver = importlib.import_module("resolver")
        self.assertEqual(gate.RESOLVER_COMBINED_FLAG, resolver.WALK_COMBINED_FLAG)
        self.assertEqual(gate.RESOLVER_STUCK_FLAG, resolver.WALK_STUCK_FLAG)
        self.assertEqual(gate.RESOLVER_STUCK_AFTER_FLAG, resolver.WALK_STUCK_AFTER_FLAG)
        self.assertEqual(gate.WALK_COMBINED_FIELD, resolver.WALK_COMBINED_FIELD)
        self.assertEqual(gate.WALK_STUCK_FIELD, resolver.WALK_STUCK_FIELD)
        self.assertEqual(gate.STUCK_AFTER_FIELD, resolver.STUCK_AFTER_FIELD)
        self.assertEqual(gate.STUCK_DONE_FIELD, resolver.STUCK_DONE_FIELD)

    def test_a_run_with_no_words_is_started_as_before(self):
        answer = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps({"status": "NO_ISSUES"}), stderr="")
        with mock.patch.object(gate, "_resolver_path", return_value=Path(__file__)), \
             mock.patch.object(subprocess, "run", return_value=answer) as mock_run:
            gate.run_resolver_poll("o/a")
        self.assertEqual(mock_run.call_args.args[0][2:], ["poll", "--walk", "--run-seconds", "480", "--after=o/a"])


if __name__ == "__main__":
    unittest.main()
