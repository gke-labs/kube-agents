"""Tests for memory_dream_row.py, the memory_dream sweep's helpers canary (#9951)."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import memory_dream_row as row  # noqa: E402

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
DAY = 24 * 3600


class DecideTest(unittest.TestCase):
    def test_a_repository_never_dreamed_comes_first_in_list_order(self):
        chosen, state = row.decide(None, ["acme/a", "acme/b"], NOW.timestamp(), DAY)
        self.assertEqual(chosen, ["acme/a"])
        self.assertEqual(state["repos"], {"acme/a": {"last_dream_at": int(NOW.timestamp())}})
        self.assertEqual(state["selected"], ["acme/a"])

    def test_then_the_oldest_past_the_interval(self):
        now = NOW.timestamp()
        previous = {"v": 1, "repos": {"acme/a": {"last_dream_at": now - DAY - 10},
                                      "acme/b": {"last_dream_at": now - DAY - 500},
                                      "acme/c": {"last_dream_at": now - 60}}}
        chosen, state = row.decide(previous, ["acme/a", "acme/b", "acme/c"], now, DAY)
        self.assertEqual(chosen, ["acme/b"])
        self.assertEqual(state["repos"]["acme/a"]["last_dream_at"], int(now - DAY - 10), "an unchosen one keeps its time")

    def test_nothing_is_due_inside_the_interval(self):
        now = NOW.timestamp()
        previous = {"v": 1, "repos": {"acme/a": {"last_dream_at": now - 60}}}
        chosen, state = row.decide(previous, ["acme/a"], now, DAY)
        self.assertEqual(chosen, [])
        self.assertEqual(state["selected"], [])

    def test_a_repository_no_longer_managed_drops_out(self):
        now = NOW.timestamp()
        previous = {"v": 1, "repos": {"acme/gone": {"last_dream_at": now - 60}, "acme/a": {"last_dream_at": now - 60}}}
        _, state = row.decide(previous, ["acme/a"], now, DAY)
        self.assertEqual(list(state["repos"]), ["acme/a"])

    def test_a_malformed_or_future_entry_reads_as_never_dreamed(self):
        now = NOW.timestamp()
        for entry in ("x", {"last_dream_at": "yesterday"}, {"last_dream_at": True}, {"last_dream_at": now + 3600}):
            with self.subTest(entry=entry):
                chosen, _ = row.decide({"v": 1, "repos": {"acme/a": entry}}, ["acme/a"], now, DAY)
                self.assertEqual(chosen, ["acme/a"])

    def test_at_most_one_repository_a_run(self):
        chosen, _ = row.decide(None, [f"acme/r{i}" for i in range(5)], NOW.timestamp(), DAY)
        self.assertEqual(len(chosen), row.MAX_REPOS_PER_RUN)


class IntervalTest(unittest.TestCase):
    def test_clamped_and_defaulted_as_the_hermes_sweep_does(self):
        self.assertEqual(row.interval_seconds(None), 24 * 3600)
        self.assertEqual(row.interval_seconds("nonsense"), 24 * 3600)
        self.assertEqual(row.interval_seconds("0"), 3600)
        self.assertEqual(row.interval_seconds("500"), 168 * 3600)
        self.assertEqual(row.interval_seconds(" 12 "), 12 * 3600)

    def test_the_bounds_are_the_hermes_sweeps(self):
        # Read from github_scan_gate's source rather than imported: it is heavy to import.
        source = (HERE / "github_scan_gate.py").read_text()
        for name, value in (("DEFAULT_DREAM_INTERVAL_HOURS", row.DEFAULT_INTERVAL_HOURS),
                            ("MIN_DREAM_INTERVAL_HOURS", row.MIN_INTERVAL_HOURS),
                            ("MAX_DREAM_INTERVAL_HOURS", row.MAX_INTERVAL_HOURS),
                            ("MAX_DREAM_REPOS_PER_TICK", row.MAX_REPOS_PER_RUN)):
            with self.subTest(name=name):
                self.assertEqual(re.findall(rf"^{name} = (\d+)$", source, re.M), [str(value)])


class ManagedReposTest(unittest.TestCase):
    """The three answers the repo list gives, through the real gitops_workspace."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "gitops"
        env = mock.patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.state / "managed_repos")})
        env.start()
        self.addCleanup(env.stop)
        # The image's directory isn't here; the module beside this test is the same file.
        path = mock.patch.object(row, "WORKER_REPORT_SCRIPTS", str(HERE))
        path.start()
        self.addCleanup(path.stop)

    def test_no_mount_is_unavailable_and_never_reaches_gitops_workspace(self):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("kubectl fallback")):
            with self.assertRaises(row.ReposUnavailable):
                row.managed_repos(str(self.state))

    def test_an_empty_mount_is_unavailable(self):
        # What kubelet projects before the first copy: only its dot entries.
        (self.state / "..2026_12_18").mkdir(parents=True)
        os.symlink("..2026_12_18", self.state / "..data")
        with self.assertRaises(row.ReposUnavailable):
            row.managed_repos(str(self.state))

    def test_the_operators_unusable_sentinel_is_unavailable(self):
        self.state.mkdir()
        (self.state / "managed_repos").write_text(
            "unusable: the operator could not copy this list from the gitops-state ConfigMap")
        with self.assertRaises(row.ReposUnavailable):
            row.managed_repos(str(self.state))

    def test_a_valid_empty_list_is_nothing_managed(self):
        self.state.mkdir()
        (self.state / "managed_repos").write_text("[]")
        self.assertEqual(row.managed_repos(str(self.state)), [])

    def test_a_valid_list_is_read_as_the_sweep_reads_it(self):
        self.state.mkdir()
        (self.state / "managed_repos").write_text(json.dumps(
            [{"type": "github", "url": "https://github.com/acme/infra"}]))
        self.assertEqual(row.managed_repos(str(self.state)), ["acme/infra"])


class FakeStore:
    def __init__(self, previous=None):
        self.previous, self.saved = previous, []

    def current(self):
        return self.previous

    def save(self, state, now):
        self.saved.append(state)


class MainTest(unittest.TestCase):
    def _run(self, env, repos=lambda: ["acme/a"], store=None):
        store = store if store is not None else FakeStore()
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(row, "_log"):
            code = row.main(store_factory=lambda: store, repos_source=repos, clock=lambda: NOW, out=out)
        return code, out.getvalue(), store

    def test_a_canary_run_records_its_decision_and_prints_silent(self):
        code, out, store = self._run({"KA_PARAM_DRY_RUN": "true"})
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual(store.saved[0]["selected"], ["acme/a"])

    def test_a_canary_run_runs_no_curator_command_and_delivers_nothing(self):
        # No process, no socket: no `curator dream`, no publish on curator-outcomes, no diary.
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("ran a process")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("ran a process")), \
                mock.patch("socket.socket", side_effect=AssertionError("opened a socket")):
            code, out, _ = self._run({"KA_PARAM_DRY_RUN": "true"})
        self.assertEqual((code, out), (0, "[SILENT]\n"), "the only output is the silent marker")

    def test_a_live_run_is_refused_without_reading_or_writing(self):
        store = FakeStore()
        code, out, _ = self._run({}, repos=lambda: self.fail("read the repos"), store=store)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(store.saved, [])

    def test_an_unavailable_list_says_so_and_writes_no_state(self):
        def unavailable():
            raise row.ReposUnavailable("no gitops state is mounted")
        code, out, store = self._run({"KA_PARAM_DRY_RUN": "true"}, repos=unavailable)
        self.assertEqual((code, out), (1, "repo list unavailable\n"))
        self.assertEqual(store.saved, [], "never a false 'nothing due' record")

    def test_a_store_failure_prints_nothing(self):
        class Failing(FakeStore):
            def save(self, state, now):
                raise row.StoreError("refused")
        code, out, _ = self._run({"KA_PARAM_DRY_RUN": "true"}, store=Failing())
        self.assertEqual((code, out), (1, ""))


if __name__ == "__main__":
    unittest.main()
