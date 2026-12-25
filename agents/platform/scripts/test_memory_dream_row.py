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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dream_diary  # noqa: E402
import memory_dream_row as row  # noqa: E402

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
DAY = 24 * 3600


class DecideTest(unittest.TestCase):
    def test_a_repository_never_dreamed_comes_first_in_list_order(self):
        now = NOW.timestamp()
        previous = {"v": 1, "repos": {"acme/old": {"last_dream_at": now - DAY - 999}}}
        chosen, state = row.decide(previous, ["acme/old", "acme/a", "acme/b"], now, DAY)
        self.assertEqual(chosen, ["acme/a", "acme/b", "acme/old"], "never-dreamed first, in list order")
        self.assertEqual(state["repos"]["acme/a"], {"last_dream_at": int(now)})
        self.assertEqual(state["selected"], chosen)

    def test_then_the_oldest_past_the_interval(self):
        now = NOW.timestamp()
        previous = {"v": 1, "repos": {"acme/a": {"last_dream_at": now - DAY - 10},
                                      "acme/b": {"last_dream_at": now - DAY - 500},
                                      "acme/c": {"last_dream_at": now - 60}}}
        chosen, state = row.decide(previous, ["acme/a", "acme/b", "acme/c"], now, DAY)
        self.assertEqual(chosen, ["acme/b", "acme/a"], "oldest first; one inside the interval waits")
        self.assertEqual(state["repos"]["acme/c"]["last_dream_at"], int(now - 60), "an unchosen one keeps its time")

    def test_a_run_that_starts_a_little_early_still_takes_a_repository_due_this_hour(self):
        # The hourly pod reaches its clock a few seconds either side of the hour; the due rule
        # allows one sweep tick of slack, so a repository due on the hour doesn't slip a run.
        now = NOW.timestamp()
        for early in (1, 30, row.DUE_GRACE_SECONDS):
            with self.subTest(early=early):
                previous = {"v": 1, "repos": {"acme/a": {"last_dream_at": now - DAY + early}}}
                chosen, _ = row.decide(previous, ["acme/a"], now, DAY)
                self.assertEqual(chosen, ["acme/a"])
        previous = {"v": 1, "repos": {"acme/a": {"last_dream_at": now - DAY + row.DUE_GRACE_SECONDS + 1}}}
        self.assertEqual(row.decide(previous, ["acme/a"], now, DAY)[0], [], "more than a tick early waits")
        self.assertEqual(row.DUE_GRACE_SECONDS, 600, "the sweep's 10-minute tick")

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

    def test_a_malformed_entry_reads_as_never_dreamed(self):
        now = NOW.timestamp()
        for entry in ("x", {"last_dream_at": "yesterday"}, {"last_dream_at": True}):
            with self.subTest(entry=entry):
                chosen, _ = row.decide({"v": 1, "repos": {"acme/a": entry}}, ["acme/a"], now, DAY)
                self.assertEqual(chosen, ["acme/a"])

    def test_at_most_the_hourly_cap_a_run(self):
        chosen, _ = row.decide(None, [f"acme/r{i}" for i in range(10)], NOW.timestamp(), DAY)
        self.assertEqual(chosen, [f"acme/r{i}" for i in range(6)])
        self.assertEqual(row.MAX_REPOS_PER_RUN, 6, "six 10-minute Hermes ticks an hour, one repository each")

    def test_a_future_time_is_not_yet_due_and_a_non_finite_one_is_never_dreamed(self):
        now = NOW.timestamp()
        chosen, state = row.decide({"v": 1, "repos": {"acme/a": {"last_dream_at": now + 3600}}}, ["acme/a"], now, DAY)
        self.assertEqual(chosen, [])
        for value in (float("-inf"), float("inf"), float("nan")):
            with self.subTest(value=value):
                chosen, _ = row.decide({"v": 1, "repos": {"acme/a": {"last_dream_at": value}}}, ["acme/a"], now, DAY)
                self.assertEqual(chosen, ["acme/a"])


class IntervalTest(unittest.TestCase):
    def test_clamped_and_defaulted_as_the_hermes_sweep_does(self):
        self.assertEqual(row.interval_seconds(None), 24 * 3600)
        self.assertEqual(row.interval_seconds("nonsense"), 24 * 3600)
        self.assertEqual(row.interval_seconds("0"), 3600)
        self.assertEqual(row.interval_seconds("500"), 168 * 3600)
        self.assertEqual(row.interval_seconds(" 12 "), 12 * 3600)

    def test_the_off_values_are_the_hermes_sweeps(self):
        source = (HERE / "github_scan_gate.py").read_text()
        found = re.findall(r'^_FALSY_ENV_VALUES = frozenset\(\{([^}]*)\}\)', source, re.M)
        self.assertEqual(len(found), 1)
        self.assertEqual(set(re.findall(r'"([^"]+)"', found[0])), set(row.ENABLED_FALSE))

    def test_the_bounds_are_the_hermes_sweeps(self):
        # Read from github_scan_gate's source rather than imported: it is heavy to import.
        source = (HERE / "github_scan_gate.py").read_text()
        for name, value in (("DEFAULT_DREAM_INTERVAL_HOURS", row.DEFAULT_INTERVAL_HOURS),
                            ("MIN_DREAM_INTERVAL_HOURS", row.MIN_INTERVAL_HOURS),
                            ("MAX_DREAM_INTERVAL_HOURS", row.MAX_INTERVAL_HOURS),
                            ("MAX_DREAM_REPOS_PER_TICK", row.HERMES_REPOS_PER_TICK)):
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
        # Without the mount, gitops_workspace would fall back to kubectl: the
        # script must decide before calling it, not let the fallback fail.
        import gitops_workspace
        with mock.patch.object(gitops_workspace, "get_managed_repos") as read, \
                mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(row.ReposUnavailable):
                row.managed_repos(str(self.state))
        read.assert_not_called()
        run.assert_not_called()

    def test_an_empty_mount_is_nothing_managed(self):
        # What kubelet projects for an empty copy (an install with no repository
        # registered): only its dot entries. Known-empty, as gitops_workspace reads it.
        (self.state / "..2026_12_18").mkdir(parents=True)
        os.symlink("..2026_12_18", self.state / "..data")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("kubectl fallback")):
            self.assertEqual(row.managed_repos(str(self.state)), [])

    def test_a_list_of_unserved_forges_only_is_unavailable(self):
        self.state.mkdir()
        (self.state / "managed_repos").write_text(json.dumps([{"type": "no-such-forge", "url": "https://x.example/a/b"}]))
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


class RealApiClient:
    """Only BrokerReportStore's real method names: a call to any other fails."""

    def __init__(self, writer=None, record=None):
        self.writer, self.record, self.writes = writer, record, []

    def latest_writer(self, stream, repo):
        return self.writer

    def read_run_record(self, prefix, stream, repo, run):
        return self.record

    def write_run(self, stream, repo, name, data):
        self.writes.append(("ring", name))

    def write_run_record(self, prefix, stream, repo, run, data):
        self.writes.append(("state", run))

    def write_latest(self, stream, repo, data):
        self.writes.append(("latest",))


class StoreTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(HERE.parent / "skills" / "fleet-audit" / "scripts"))
        self.addCleanup(sys.path.remove, str(HERE.parent / "skills" / "fleet-audit" / "scripts"))
        p = mock.patch.object(row, "WORKER_REPORT_SCRIPTS", str(HERE.parent / "skills" / "fleet-audit" / "scripts"))
        p.start()
        self.addCleanup(p.stop)
        self.rs = row._report_status()
        self.stamp = f"{self.rs.REPORT_WRITER_BUILTIN}:memory-dream-canary:"

    def test_the_client_methods_used_exist_on_the_real_store(self):
        for name in ("latest_writer", "read_run_record", "write_run", "write_run_record", "write_latest"):
            self.assertTrue(callable(getattr(self.rs.BrokerReportStore, name, None)), name)

    def test_no_latest_is_a_fresh_start(self):
        self.assertIsNone(row.Store(RealApiClient(), "memory-dream-canary", "k", "r1").current())

    def test_the_state_latest_names_is_read(self):
        state = {"v": 1, "repos": {}, "selected": []}
        client = RealApiClient(self.stamp + "r0", json.dumps(state).encode())
        self.assertEqual(row.Store(client, "memory-dream-canary", "k", "r1").current(), state)

    def test_a_damaged_state_is_an_error_never_a_fresh_start(self):
        for writer, record in ((self.stamp + "r0", None), (self.stamp + "r0", b"not json"),
                               (self.stamp + "r0", json.dumps({"v": 9}).encode()), ("someone-else:x:r0", b"{}")):
            with self.subTest(writer=writer, record=record):
                with self.assertRaises(row.StoreError):
                    row.Store(RealApiClient(writer, record), "memory-dream-canary", "k", "r1").current()

    def test_save_writes_ring_state_then_latest(self):
        client = RealApiClient()
        with mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": "true"}):
            row.Store(client, "memory-dream-canary", "k", "r1").save({"v": 1}, NOW)
        self.assertEqual([w[0] for w in client.writes], ["ring", "state", "latest"])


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

    def test_dreams_turned_off_decide_nothing_and_write_nothing(self):
        for value in ("false", "off", "disabled", "0"):
            with self.subTest(value=value):
                code, out, store = self._run({"KA_PARAM_DRY_RUN": "true", "KA_PARAM_ENABLED": value},
                                             repos=lambda: self.fail("read the repos"))
                self.assertEqual((code, out, store.saved), (0, "[SILENT]\n", []))

    def test_a_canary_run_with_the_real_store_api_runs_no_curator_command(self):
        # Through the real Store against a client with only the broker store's
        # methods, with every process and socket failing.
        client = RealApiClient()
        store = row.Store(client, "memory-dream-canary", "k", "r1")
        with mock.patch.object(row, "_report_status", return_value=mock.Mock(
                REPORT_WRITER_BUILTIN="builtin", STATE_RECORD_PREFIX="state-", SHADOW_KEY="shadow")), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("ran a process")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("ran a process")), \
                mock.patch("socket.socket", side_effect=AssertionError("opened a socket")):
            code, out, _ = self._run({"KA_PARAM_DRY_RUN": "true"}, store=store)
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual([w[0] for w in client.writes], ["ring", "state", "latest"])

    def test_a_live_run_without_the_bus_settings_fails_and_says_why(self):
        # A live row whose entry has no bus opt-in shows on the schedule's
        # status instead of passing as a quiet run; it reads and writes nothing.
        store = FakeStore()
        code, out, _ = self._run({}, repos=lambda: self.fail("read the repos"), store=store)
        self.assertEqual((code, out), (1, row.NO_BUS + "\n"))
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



FINDINGS = {"revision": "r1", "silent": True, "obsolete": [{"id": "DEC-1"}], "conflicts": [],
            "supersession_issues": [], "graduated_decisions": [], "demoted_drifted": []}
QUIET = {"revision": "r1", "silent": True, "obsolete": [], "conflicts": [],
         "supersession_issues": [], "graduated_decisions": [], "demoted_drifted": []}


def curator(report=None, code=0, stderr=""):
    """A stand-in for `curator dream` that records each call."""
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, stdout=json.dumps(report) if report is not None else "", stderr=stderr)
    run.calls = calls
    return run


class LiveRunTest(unittest.TestCase):
    """The live row: the curator's dream, the sweep's diary, and the cursor."""

    def _run(self, runner, store=None, repos=lambda: ["acme/a"], when=NOW):
        store = store if store is not None else FakeStore()
        out = io.StringIO()
        env = {"NATS_URL": "tls://bus:4222"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(row, "_log"), \
                mock.patch.object(row.os.path, "exists", side_effect=lambda p: p == row.CURATOR):
            code = row.main(store_factory=lambda: store, repos_source=repos, clock=lambda: when, out=out, runner=runner)
        return code, out.getvalue(), store

    def test_findings_print_the_sweeps_diary_and_commit_its_hash(self):
        self.assertTrue(dream_diary._dream_report_has_findings(FINDINGS), "the fixture holds findings")
        run = curator(FINDINGS)
        code, out, store = self._run(run)
        self.assertEqual(code, 0)
        self.assertEqual(out, dream_diary._format_dream_diary("acme/a", FINDINGS) + "\n")
        self.assertEqual(run.calls, [[row.CURATOR, "dream", "--repo-id", "acme/a", "--nats-only"]])
        entry = store.saved[0]["repos"]["acme/a"]
        self.assertEqual(entry["last_report_hash"], dream_diary._dream_report_hash("acme/a", FINDINGS))
        self.assertEqual(entry["last_revision"], "r1")

    def test_an_unchanged_report_prints_silent_on_the_next_run(self):
        _, _, first = self._run(curator(FINDINGS))
        later = NOW + timedelta(days=30)
        run = curator(FINDINGS)
        code, out, store = self._run(run, store=FakeStore(first.saved[0]), when=later)
        self.assertEqual(len(run.calls), 1, "the repository was due and dreamed again")
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual(store.saved[0]["repos"]["acme/a"]["last_dream_at"], int(later.timestamp()), "the cursor moves")

    def test_no_findings_print_silent(self):
        code, out, store = self._run(curator(QUIET))
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual(store.saved[0]["repos"]["acme/a"]["last_report_hash"], "")

    def test_a_failed_dream_leaves_the_cursor(self):
        before = {"v": 1, "repos": {"acme/a": {"last_dream_at": int(NOW.timestamp()) - 3 * 86400}}}
        code, out, store = self._run(curator(code=1, stderr="boom"), store=FakeStore(before))
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual(store.saved[0]["repos"]["acme/a"], before["repos"]["acme/a"])

    def test_no_responders_backs_off_for_an_hour(self):
        code, out, store = self._run(curator(code=2, stderr="no responders"))
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        state = store.saved[0]
        self.assertEqual(state["no_responders_at"], int(NOW.timestamp()))
        self.assertNotIn("acme/a", state["repos"])
        run = curator(FINDINGS)
        self._run(run, store=FakeStore(state), when=NOW + timedelta(minutes=30))
        self.assertEqual(run.calls, [], "no curator call inside the backoff")

    def test_the_back_off_allows_the_hourly_start_slack(self):
        # The next hourly run starts a few seconds earlier past the hour than
        # the failed one: the hour's back-off is over, as the due check allows.
        _, _, store = self._run(curator(code=2))
        run = curator(QUIET)
        self._run(run, store=FakeStore(store.saved[0]), when=NOW + timedelta(seconds=row.NO_RESPONDERS_BACKOFF_SECONDS - 7))
        self.assertEqual(len(run.calls), 1, "the run an hour later dreams")

    def test_an_empty_list_keeps_a_state_that_held_repositories(self):
        before = {"v": 1, "repos": {"acme/a": {"last_dream_at": 1}}, "selected": []}
        run = curator(FINDINGS)
        code, out, store = self._run(run, store=FakeStore(before), repos=lambda: [])
        self.assertEqual((code, out), (0, "[SILENT]\n"))
        self.assertEqual(store.saved[0], before)
        self.assertEqual(run.calls, [])

    def test_the_hermes_sweep_formats_the_diary_with_the_same_module(self):
        import github_scan_gate
        for name in ("_format_dream_diary", "_dream_report_has_findings", "_dream_report_hash"):
            self.assertIs(getattr(github_scan_gate, name), getattr(dream_diary, name), name)

    def test_no_responders_stops_the_run_before_the_next_repository(self):
        run = curator(code=2)
        code, out, store = self._run(run, repos=lambda: ["acme/a", "acme/b"])
        self.assertEqual(len(run.calls), 1, "no second dream once no curator answered")
        self.assertEqual(store.saved[0]["no_responders_at"], int(NOW.timestamp()))

    def test_a_no_responders_message_backs_off_whatever_the_exit_code(self):
        _, _, store = self._run(curator(code=1, stderr="nats: no responders available for request"))
        self.assertEqual(store.saved[0]["no_responders_at"], int(NOW.timestamp()))

    def test_a_run_starts_no_dream_past_its_budget(self):
        # Each dream takes 100 s: two fit under the budget with a dream's
        # timeout to spare, the third would not; what the run did is kept.
        clock = iter([0.0, 0.0, 100.0, 200.0, 300.0])
        run = curator(QUIET)
        diaries, state = row.live_run(None, ["acme/a", "acme/b", "acme/c"], NOW.timestamp(), 24 * 3600,
                                      runner=run, monotonic=lambda: next(clock))
        self.assertEqual(len(run.calls), 1 + int(100.0 + row.CURATOR_DREAM_TIMEOUT_S <= row.RUN_BUDGET_S))
        self.assertEqual(len(state["selected"]), len(run.calls))
        self.assertTrue(set(state["selected"]) < {"acme/a", "acme/b", "acme/c"})



if __name__ == "__main__":
    unittest.main()
