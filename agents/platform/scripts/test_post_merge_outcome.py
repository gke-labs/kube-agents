"""Tests for post_merge_outcome: one outcome per merged record, and the cron run that drives every step."""

import io
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import kubeagents_switches
import post_merge_check
import post_merge_outcome
import post_merge_scope
from test_post_merge_check import (
    MERGE,
    REPO,
    FakeCluster,
    FakeForge,
    argo_app,
    deployment,
    schema,
)

NOW = datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)
URL = f"{REPO}/pull/1"


def record(**columns):
    base = {"url": URL, "repo": REPO, "number": 1, "kind": "no-pdb", "project": "p", "location": "l",
            "cluster": "prod", "namespace": "shop", "object": "Deployment/checkout",
            "merged_at": NOW.isoformat(), "merge_checked_at": NOW.isoformat(), "merge_commit": MERGE,
            "applied_at": None, "sync_state": None, "health_result": None, "health_detail": None, "health_at": None}
    return {**base, **columns}


def clean(_record):
    return {"outcome": "clean"}


class DecideTest(unittest.TestCase):
    def decide(self, minutes, rec, recheck=clean, refusal=None):
        return post_merge_outcome.decide(rec, NOW + timedelta(minutes=minutes), recheck, refusal)

    def test_in_flight_records_have_no_outcome(self):
        self.assertIsNone(self.decide(30, record()))
        self.assertIsNone(self.decide(10, record(applied_at=NOW.isoformat())))

    def test_not_live_by_the_apply_deadline_is_not_applied(self):
        read = (NOW + timedelta(minutes=61)).isoformat()
        outcome, detail = self.decide(61, record(sync_state="pending: OutOfSync", health_checked_at=read))
        self.assertEqual(outcome, post_merge_outcome.NOT_APPLIED)
        self.assertTrue(detail.startswith("apply: not live 60 minutes"), detail)
        outcome, detail = self.decide(61, record(sync_state="unreadable: connection refused", health_checked_at=read))
        self.assertEqual((outcome, detail.split(":")[0]), (post_merge_outcome.NOT_APPLIED, "unreadable"))

    def test_a_deadline_ends_a_record_only_on_a_reading_taken_after_it(self):
        stale = (NOW + timedelta(minutes=30)).isoformat()
        self.assertIsNone(self.decide(200, record(sync_state="pending: OutOfSync", health_checked_at=stale)))
        self.assertIsNone(self.decide(200, record(sync_state="pending")), "never read")
        applied = record(applied_at=NOW.isoformat(), health_detail="sampled 1", health_checked_at=stale)
        self.assertIsNone(self.decide(200, applied))
        applied["health_checked_at"] = (NOW + timedelta(minutes=66)).isoformat()
        self.assertEqual(self.decide(200, applied)[0], post_merge_outcome.APPLIED_NOT_RECHECKED)

    def test_a_healthy_first_sample_after_a_gap_is_never_called_unread(self):
        late = (NOW + timedelta(minutes=70)).isoformat()
        sampled = record(applied_at=NOW.isoformat(), health_checked_at=late,
                         health_detail=f"{post_merge_check.SAMPLED}1, last {late}")
        self.assertIsNone(self.decide(70, sampled))
        unread = dict(sampled, health_detail="unreadable: connection refused")
        self.assertEqual(self.decide(70, unread)[0], post_merge_outcome.APPLIED_NOT_RECHECKED)

    def test_a_scope_stamp_is_not_a_reading(self):
        stamped = (NOW + timedelta(minutes=90)).isoformat()
        for state in ("scope unknown: p could not be read", "out of scope: p/l/prod is excluded"):
            with self.subTest(state=state):
                self.assertIsNone(self.decide(90, record(sync_state=state, health_checked_at=stamped)))
        read = record(sync_state="pending: OutOfSync", health_checked_at=stamped)
        self.assertEqual(self.decide(90, read)[0], post_merge_outcome.NOT_APPLIED)

    def test_a_merge_with_no_merge_commit_ends_unreadable_not_unapplied(self):
        self.assertIsNone(self.decide(30, record(merge_commit=None)))
        outcome, detail = self.decide(61, record(merge_commit=None))
        self.assertEqual(outcome, post_merge_outcome.NOT_APPLIED)
        self.assertTrue(detail.startswith("unreadable: the forge reported no merge commit"), detail)

    def test_each_cannot_judge_reason_maps_to_its_own_outcome(self):
        applied = NOW.isoformat()
        never = "cannot judge: not healthy 35 minutes after the apply; last: not settled: rollout 1/3"
        unread = "cannot judge: not healthy 35 minutes after the apply; this read failed: Timeout(); before it: x"
        baseline = "cannot judge: the restart baseline is unreadable"
        gone = 'cannot judge: deployments.apps "checkout" not found'
        cases = (
            (record(applied_at=applied, health_result="failed", health_detail=never),
             post_merge_outcome.STILL_BROKEN, "health"),
            (record(applied_at=applied, health_result="failed", health_detail=baseline),
             post_merge_outcome.APPLIED_NOT_RECHECKED, "unreadable"),
            (record(health_result="failed", health_detail=gone), post_merge_outcome.NOT_APPLIED, "unreadable"),
            (record(applied_at=applied, health_result="failed", health_detail=unread),
             post_merge_outcome.APPLIED_NOT_RECHECKED, "unreadable"),
        )
        for rec, outcome, category in cases:
            with self.subTest(detail=rec["health_detail"]):
                got, detail = self.decide(10, rec)
                self.assertEqual((got, detail.split(":")[0]), (outcome, category))

    def test_the_cannot_judge_prefixes_are_what_watch_health_writes(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute(schema())
        conn.execute(
            "INSERT INTO post_merge_records (url, repo, number, kind, project, location, cluster, namespace, object, "
            "opened_at, merged_at, merge_commit, applied_at, health_baseline, health_detail) VALUES (?, ?, 1, "
            "'no-pdb', 'p', 'l', 'prod', 'shop', 'Deployment/checkout', ?, ?, ?, ?, '{}', 'not settled: rollout 1/3')",
            (URL, REPO, NOW.isoformat(), NOW.isoformat(), MERGE, NOW.isoformat()))
        rolling = FakeCluster()
        rolling.workload = deployment(updated=1)  # this run's own reading is a rollout under way
        with self.assertLogs("post_merge_check", level="WARNING"):
            post_merge_check.watch_health(conn, rolling, NOW + timedelta(hours=2))
        detail = conn.execute("SELECT health_detail FROM post_merge_records").fetchone()[0]
        self.assertTrue(detail.startswith(post_merge_outcome.CANNOT_JUDGE + post_merge_outcome.NEVER_SETTLED), detail)

    def test_a_scope_that_cannot_be_judged_waits_as_unknown(self):
        def broken(r):
            raise KeyError("project")

        with self.assertLogs("post_merge_check", level="WARNING"):
            self.assertIsNone(self.decide(1, record(), refusal=broken))
        with self.assertLogs("post_merge_check", level="WARNING"):
            outcome, detail = self.decide(121, record(), refusal=broken)
        self.assertEqual((outcome, detail.split(":")[0]), (post_merge_outcome.NOT_APPLIED, "scope unknown"))

    def test_a_merge_noticed_late_still_gets_its_whole_deadline(self):
        late = record(merge_checked_at=(NOW + timedelta(minutes=50)).isoformat())
        self.assertIsNone(self.decide(61, late))

    def test_a_failed_window_is_still_broken_and_a_cannot_judge_is_not_rechecked(self):
        applied = NOW.isoformat()
        outcome, _ = self.decide(10, record(applied_at=applied, health_result="failed", health_detail="restarts rose"))
        self.assertEqual(outcome, post_merge_outcome.STILL_BROKEN)
        outcome, detail = self.decide(10, record(applied_at=applied, health_result="failed",
                                                 health_detail="cannot judge: deployments.apps not found"))
        self.assertEqual(outcome, post_merge_outcome.APPLIED_NOT_RECHECKED)
        self.assertTrue(detail.startswith("unreadable: cannot judge"), detail)

    def test_a_passed_window_is_settled_by_the_recheck(self):
        passed = record(applied_at=NOW.isoformat(), health_result="passed", health_detail="healthy")
        for answer, outcome in (({"outcome": "clean"}, post_merge_outcome.VERIFIED_FIXED),
                                ({"outcome": "reproduces"}, post_merge_outcome.STILL_BROKEN),
                                ({"outcome": "unchecked", "reason": "no on-demand check"},
                                 post_merge_outcome.APPLIED_NOT_RECHECKED)):
            with self.subTest(answer=answer):
                self.assertEqual(self.decide(10, passed, lambda r, a=answer: a)[0], outcome)

    def test_an_unread_or_crashed_recheck_retries_until_the_deadline(self):
        passed = record(applied_at=NOW.isoformat(), health_result="passed", health_detail="healthy")
        for error in (post_merge_scope.RecheckUnread("the read failed its gate"), RuntimeError("hop dropped")):
            def failing(_r, error=error):
                raise error

            with self.subTest(error=error):
                with self.assertLogs("post_merge_check", level="WARNING"):
                    self.assertIsNone(self.decide(10, passed, failing))
                outcome, _ = self.decide(66, passed, failing)
                self.assertEqual(outcome, post_merge_outcome.APPLIED_NOT_RECHECKED)

    def test_a_deferred_recheck_waits(self):
        def deferred(_r):
            raise post_merge_scope.RecheckDeferred

        passed = record(applied_at=NOW.isoformat(), health_result="passed")
        self.assertIsNone(self.decide(10, passed, deferred))

    def test_the_declared_scope_ends_or_holds_a_record(self):
        outcome, detail = self.decide(1, record(), refusal=lambda r: "p/l/prod is excluded by spec.scope.exclude.clusters")
        self.assertEqual((outcome, detail.split(":")[0]), (post_merge_outcome.NOT_APPLIED, "out of scope"))
        outcome, _ = self.decide(1, record(applied_at=NOW.isoformat()), refusal=lambda r: "outside")
        self.assertEqual(outcome, post_merge_outcome.APPLIED_NOT_RECHECKED)
        unknown = lambda r: "unknown: p could not be read"
        self.assertIsNone(self.decide(100, record(), refusal=unknown))
        outcome, detail = self.decide(121, record(), refusal=unknown)
        self.assertEqual((outcome, detail), (post_merge_outcome.NOT_APPLIED, "scope unknown: p could not be read"))

    def test_the_categories_are_what_watch_health_writes(self):
        self.assertEqual(post_merge_outcome.UNREADABLE, "unreadable")
        self.assertEqual(post_merge_scope.UNKNOWN_PREFIX, post_merge_check.SCOPE_UNKNOWN_PREFIX)


class DecideOutcomesTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute(schema())

    def add(self, number, **columns):
        row = {"url": f"{REPO}/pull/{number}", "repo": REPO, "number": number, "kind": "no-pdb", "project": "p",
               "location": "l", "cluster": "prod", "namespace": "shop", "object": "Deployment/checkout",
               "opened_at": NOW.isoformat(), **columns}
        self.conn.execute(f"INSERT INTO post_merge_records ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                          tuple(row.values()))

    def outcome(self, number):
        return self.conn.execute("SELECT outcome, outcome_detail FROM post_merge_records WHERE number = ?",
                                 (number,)).fetchone()

    def test_an_outcome_is_written_once_and_never_changed(self):
        self.add(1, merged_at=NOW.isoformat(), merge_commit=MERGE, applied_at=NOW.isoformat(), health_result="passed")
        seen = post_merge_outcome.decide_outcomes(self.conn, clean, NOW + timedelta(minutes=10))
        self.assertEqual(seen[post_merge_outcome.VERIFIED_FIXED], [f"{REPO}/pull/1"])
        seen = post_merge_outcome.decide_outcomes(self.conn, lambda r: {"outcome": "reproduces"},
                                                  NOW + timedelta(minutes=20))
        self.assertEqual(seen[post_merge_outcome.STILL_BROKEN], [])
        self.assertEqual(self.outcome(1)[0], post_merge_outcome.VERIFIED_FIXED)

    def test_recorded_budget_is_passed_to_recheck_and_handmade_pdb_is_not_verified(self):
        import json
        import subprocess
        import types

        self.add(
            1,
            budget="checkout-pdb",
            merged_at=NOW.isoformat(),
            merge_commit=MERGE,
            applied_at=NOW.isoformat(),
            health_result="passed",
        )
        dump = {
            "items": [
                {
                    "kind": "Deployment",
                    "metadata": {"name": "checkout", "namespace": "shop"},
                    "spec": {"replicas": 2, "template": {"metadata": {"labels": {"app": "checkout"}}}},
                },
                {
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": "handmade-pdb", "namespace": "shop"},
                    "spec": {"minAvailable": 1, "selector": {"matchLabels": {"app": "checkout"}}},
                },
            ]
        }
        stall = types.ModuleType("stall_watch")
        stall.fetch_credentials = lambda *key: "/k/test"
        stall.run_sandbox = lambda argv, timeout, kubeconfig: subprocess.CompletedProcess(
            argv, 0, json.dumps(dump), ""
        )
        with mock.patch.dict(sys.modules, {"stall_watch": stall}):
            recheck = post_merge_scope.sandbox_recheck(scope=None)
            seen = post_merge_outcome.decide_outcomes(self.conn, recheck, NOW + timedelta(minutes=10))
        self.assertEqual(seen[post_merge_outcome.APPLIED_NOT_RECHECKED], [f"{REPO}/pull/1"])
        outcome, detail = self.outcome(1)
        self.assertEqual(outcome, post_merge_outcome.APPLIED_NOT_RECHECKED)
        self.assertIn("PodDisruptionBudget/checkout-pdb", detail)
        self.assertIn("handmade-pdb", detail)

    def test_a_pull_request_closed_without_a_merge_never_ends_not_applied(self):
        # #5800: past CLOSED_GRACE it ends with no outcome, never as a fix that was not applied.
        self.add(1, closed_at=NOW.isoformat())
        post_merge_outcome.decide_outcomes(self.conn, clean, NOW + timedelta(days=3))
        self.assertEqual(self.outcome(1), (None, None))

    def test_at_most_limit_rechecks_run_and_an_unread_one_goes_to_the_back(self):
        for n in range(1, 6):
            self.add(n, merged_at=NOW.isoformat(), merge_commit=MERGE, applied_at=NOW.isoformat(),
                     health_result="passed", health_checked_at=f"2026-11-12T08:0{n}:00+00:00")
        ran = []

        def unread(r):
            ran.append(r["number"])
            raise post_merge_scope.RecheckUnread("the read failed its gate")

        with self.assertLogs("post_merge_check", level="WARNING"):
            post_merge_outcome.decide_outcomes(self.conn, unread, NOW + timedelta(minutes=10), limit=2)
        self.assertEqual(ran, [1, 2])
        ran.clear()
        with self.assertLogs("post_merge_check", level="WARNING"):
            post_merge_outcome.decide_outcomes(self.conn, unread, NOW + timedelta(minutes=11), limit=2)
        self.assertEqual(ran, [3, 4], "the two that did not answer went behind the rest")

    def test_one_record_s_fault_is_an_error_and_the_rest_are_decided(self):
        self.add(1, merged_at=NOW.isoformat(), merge_commit=MERGE, applied_at=NOW.isoformat(), health_result="passed")
        self.add(2, merged_at=NOW.isoformat(), merge_commit=MERGE, applied_at=NOW.isoformat(), health_result="passed")

        real = post_merge_outcome.decide

        def broken(rec, *args):
            if rec["number"] == 1:
                raise KeyError("health_detail")
            return real(rec, *args)

        with mock.patch.object(post_merge_outcome, "decide", broken), \
                self.assertLogs("post_merge_check", level="WARNING"):
            seen = post_merge_outcome.decide_outcomes(self.conn, clean, NOW + timedelta(minutes=10))
        self.assertEqual((seen["errors"], seen[post_merge_outcome.VERIFIED_FIXED]),
                         ([f"{REPO}/pull/1"], [f"{REPO}/pull/2"]))


class TickTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute(schema())
        self.conn.execute(
            "INSERT INTO post_merge_records (url, repo, number, kind, project, location, cluster, namespace, object, "
            "opened_at) VALUES (?, ?, 1, 'no-pdb', 'p', 'l', 'prod', 'shop', 'Deployment/checkout', ?)",
            (URL, REPO, NOW.isoformat()))
        self.forge = FakeForge({1: {"state": "merged", "mergeCommit": MERGE, "closedAt": NOW.isoformat()}})
        self.cluster = FakeCluster()
        self.cluster.apps = [argo_app()]

    def fakes(self, ran):
        return {name: (lambda c, name=name: ran.append(name) or {})
                for name in ("fill_edited", "fill_environments", "report", "followups", "reverts")}

    def tick(self, minutes, **overrides):
        args = {"view": self.forge, "kubectl_json": self.cluster, "recheck": clean, "scope_refusal": lambda r: None,
                "now": NOW + timedelta(minutes=minutes), **self.fakes([]), **overrides}
        return post_merge_outcome.tick(self.conn, "silent", **args)

    def outcome(self):
        return self.conn.execute("SELECT outcome FROM post_merge_records").fetchone()[0]

    def test_a_fix_goes_from_merge_to_verified_fixed(self):
        self.tick(0)  # merged and applied
        self.tick(4)  # inside the window
        self.assertIsNone(self.outcome())
        self.tick(6)  # first healthy reading past the window
        self.tick(7)  # second: passed, re-checked, decided
        self.assertEqual(self.outcome(), post_merge_outcome.VERIFIED_FIXED)
        self.assertEqual(post_merge_outcome.errored(self.tick(8)), [])

    def test_an_unreadable_scope_reads_no_cluster_and_still_notices_merges(self):
        with mock.patch.object(post_merge_scope, "install_scope", side_effect=RuntimeError("render unreadable")), \
                self.assertLogs("post_merge_check", level="WARNING"):
            ran = []
            seen = post_merge_outcome.tick(self.conn, "report", view=self.forge, kubectl_json=self.cluster, now=NOW,
                                           **self.fakes(ran))
        self.assertEqual(seen["notice"]["merged"], [URL])
        self.assertEqual(self.cluster.calls, [])
        self.assertNotIn("outcomes", seen)
        self.assertEqual(ran, ["fill_edited", "report"], "outcomes already reached are still reported")
        self.assertTrue(post_merge_outcome.errored(seen))

    def test_every_step_tick_runs_has_a_plain_task_for_the_chat_line(self):
        # The names come from a real run, so a step added to tick() without a phrase fails here.
        names = set(self.tick(0, **self.fakes([])))
        self.assertLessEqual(names, set(post_merge_outcome.STEP_TASKS))
        # A plain phrase, never the bare internal name.
        self.assertTrue(all(" " in task and task not in names for task in post_merge_outcome.STEP_TASKS.values()))

    def test_every_step_runs_in_order_with_the_environment_before_the_follow_ups(self):
        ran = []
        seen = self.tick(0, **self.fakes(ran))
        self.assertEqual(ran, ["fill_edited", "fill_environments", "report", "followups", "reverts"])
        self.assertEqual(list(seen), ["notice", "edited", "health", "outcomes", "environments", "reports", "followups",
                                      "reverts"])

    def test_the_report_step_gets_the_switch_s_mode(self):
        import post_merge_report

        modes = []
        fakes = self.fakes([])
        del fakes["report"]
        with mock.patch.object(post_merge_report, "report_outcomes",
                               lambda conn, mode, **kw: modes.append(mode) or {}):
            post_merge_outcome.tick(self.conn, "report", view=self.forge, kubectl_json=self.cluster, recheck=clean,
                                    scope_refusal=lambda r: None, now=NOW, **fakes)
        self.assertEqual(modes, ["report"])

    def test_a_step_that_raises_is_kept_and_the_rest_run(self):
        def broken(conn, view, now, limit):
            raise RuntimeError("forge module missing")

        with mock.patch.object(post_merge_check, "notice_merges", broken), \
                self.assertLogs("post_merge_check", level="WARNING"):
            seen = self.tick(1)
        self.assertEqual(seen["notice"], {"errors": ["checking which fixes merged"], "fault": "RuntimeError: forge module missing"})
        self.assertIn("outcomes", seen)


class RunBudgetTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute(schema())
        for n in range(1, 4):
            self.conn.execute(
                "INSERT INTO post_merge_records (url, repo, number, kind, project, location, cluster, namespace, "
                "object, opened_at, merged_at, merge_commit, health_checked_at) VALUES (?, ?, ?, 'no-pdb', 'p', 'l', "
                "'prod', 'shop', 'Deployment/checkout', ?, ?, ?, ?)",
                (f"{REPO}/pull/{n}", REPO, n, NOW.isoformat(), NOW.isoformat(), MERGE, f"2026-11-12T08:0{n}:00+00:00"))
        self.cluster = FakeCluster()
        self.cluster.apps = [argo_app()]
        self.ticks = 0

    def clock(self):
        # Each call is a minute later: the budget of four minutes runs out part-way through the run.
        self.ticks += 1
        return self.ticks * 60.0

    def test_a_run_stops_starting_work_at_its_budget_and_says_so(self):
        ran = []
        fakes = {name: (lambda c, name=name: ran.append(name) or {})
                 for name in ("fill_edited", "fill_environments", "report", "followups", "reverts")}
        seen = post_merge_outcome.tick(self.conn, "silent", view=FakeForge({}), kubectl_json=self.cluster,
                                       recheck=clean, scope_refusal=lambda r: None, now=NOW, clock=self.clock,
                                       **fakes)
        self.assertIn("deadline", seen)
        self.assertTrue(seen["health"].get("not_reached"), seen["health"])
        self.assertNotIn("followups", ran)
        self.assertIn("reverts", seen["deadline"]["skipped"])
        line = post_merge_outcome.stopped_early(seen)
        self.assertIn("stopped early at its 240 s budget", line)
        self.assertIn("health record(s)", line)
        self.assertEqual(post_merge_outcome.errored(seen), [], "running out of time is not an error")

    def test_a_run_inside_its_budget_says_nothing(self):
        seen = post_merge_outcome.tick(self.conn, "silent", view=FakeForge({}), kubectl_json=self.cluster,
                                       recheck=clean, scope_refusal=lambda r: None, now=NOW, clock=lambda: 0.0,
                                       **{name: (lambda c: {}) for name in ("fill_edited", "fill_environments", "report",
                                                                        "followups", "reverts")})
        self.assertNotIn("deadline", seen)
        self.assertIsNone(post_merge_outcome.stopped_early(seen))
        self.assertEqual(len(seen["health"]["applied"]), 3)


class CronRunTest(unittest.TestCase):
    def run_main(self, switch, **overrides):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "kv.db")
            with closing(sqlite3.connect(db)) as conn:
                with conn:
                    conn.execute(schema())
            env = {"KUBEAGENTS_POST_MERGE_CHECK": switch, "SESSION_KV_DB_PATH": db, "PLATFORM_AGENT_HOME": tmp}
            with mock.patch.dict("os.environ", env), \
                    mock.patch.object(kubeagents_switches, "MANAGED_DOTENV_PATH", Path(tmp) / "no-env"), \
                    mock.patch.object(kubeagents_switches, "SWITCH_DIR", Path(tmp) / "no-dir"), \
                    mock.patch("script_log.append") as log, redirect_stdout(out), redirect_stderr(err):
                code = post_merge_check.main([], view=FakeForge({}), kubectl_json=FakeCluster(), **overrides)
        return code, out.getvalue(), err.getvalue(), log

    def test_off_prints_nothing_and_reads_nothing(self):
        code, out, err, log = self.run_main("off")
        self.assertEqual((code, out, err), (0, "", ""))
        log.assert_not_called()

    def test_a_clean_run_prints_nothing_and_logs_its_summary(self):
        code, out, err, log = self.run_main("silent", recheck=clean, scope_refusal=lambda r: None)
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertIn("post-merge check (silent)", log.call_args[0][1][0])

    def test_a_run_with_errors_says_so_in_one_chat_line_and_exits_zero(self):
        with mock.patch.object(post_merge_scope, "install_scope", side_effect=RuntimeError("render unreadable")), \
                self.assertLogs("post_merge_check", level="WARNING"):
            code, out, err, _ = self.run_main("report")
        # Exit 0: a non-zero exit makes the scheduler say the check "didn't run", and it did.
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        self.assertTrue(out.startswith("I checked merged fixes, but this failed: "), out)
        # No plumbing in chat: no file path, step name or exception text, so the line is the same every run.
        self.assertNotIn("logs/", out)
        self.assertNotIn("render unreadable", out)
        self.assertIn("reading this install's declared scope.", out)
        self.assertIn("say so again tomorrow", out)
        self.assertNotIn("keep trying", out, "no promise to retry: a given-up record is never retried")


class FailuresToReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "failures.json")

    def report(self, failures, hours):
        return post_merge_outcome.failures_to_report(failures, NOW + timedelta(hours=hours), self.path)

    def test_a_failure_is_reported_once_a_day_and_a_new_one_at_once(self):
        self.assertEqual(self.report(["scope"], 0), ["scope"])
        self.assertEqual(self.report(["scope"], 1), [], "the same failure five minutes on posts nothing")
        self.assertEqual(self.report(["scope", f"{REPO}/pull/2"], 2), [f"{REPO}/pull/2"])
        self.assertEqual(self.report(["scope"], 25), ["scope"], "a day later it is said again")

    def test_a_broken_state_file_reports_everything(self):
        Path(self.path).write_text("not json", encoding="utf-8")
        self.assertEqual(self.report(["scope"], 0), ["scope"])
        unwritable = str(Path(self.path) / "under-a-file.json")
        with self.assertLogs("post_merge_check", level="WARNING"):
            self.assertEqual(post_merge_outcome.failures_to_report(["scope"], NOW, unwritable), ["scope"])


class LockedDatabaseTest(unittest.TestCase):
    def test_a_locked_database_defers_the_outcome_and_is_not_an_error(self):
        real = sqlite3.connect(":memory:")
        self.addCleanup(real.close)
        real.execute(schema())
        real.execute(
            "INSERT INTO post_merge_records (url, repo, number, kind, project, location, cluster, namespace, object, "
            "opened_at, merged_at, merge_commit, applied_at, health_result) VALUES (?, ?, 1, 'no-pdb', 'p', 'l', "
            "'prod', 'shop', 'Deployment/checkout', ?, ?, ?, ?, 'passed')",
            (URL, REPO, NOW.isoformat(), NOW.isoformat(), MERGE, NOW.isoformat()))
        real.commit()

        class Locked:
            def execute(self, sql, params=()):
                if sql.startswith("UPDATE"):
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(sql, params)

            def __enter__(self):
                return real.__enter__()

            def __exit__(self, *exc):
                return real.__exit__(*exc)

        with self.assertLogs("post_merge_check", level="WARNING"):
            seen = post_merge_outcome.decide_outcomes(Locked(), clean, NOW + timedelta(minutes=10))
        self.assertEqual((seen["deferred"], seen["errors"]), ([URL], []))


class RiskOutcomeTest(unittest.TestCase):
    def _record(self, **overrides):
        base = {
            "url": f"{REPO}/pull/50",
            "repo": REPO,
            "number": 50,
            "kind": "risk:REPLICA_COUNT_CHANGE",
            "project": "p",
            "location": "us-central1",
            "cluster": "dev-c",
            "namespace": "shop",
            "object": "Deployment/web",
            "merged_at": (NOW - timedelta(minutes=15)).isoformat(),
            "merge_checked_at": (NOW - timedelta(minutes=15)).isoformat(),
            "merge_commit": "abc1234",
            "applied_at": (NOW - timedelta(minutes=10)).isoformat(),
            "sync_state": "applied: synced",
            "health_result": "passed",
            "health_detail": "rolled out, every pod Ready, no restarts (2 readings)",
            "health_at": (NOW - timedelta(minutes=2)).isoformat(),
            "health_checked_at": (NOW - timedelta(minutes=2)).isoformat(),
        }
        base.update(overrides)
        return base

    def test_risk_kind_reaches_verified_healthy_without_recheck(self):
        called = []

        def recheck(rec):
            called.append(rec)
            raise AssertionError("recheck must not run for risk: kinds")

        outcome = post_merge_outcome.decide(self._record(), NOW, recheck, None)
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome[0], post_merge_outcome.VERIFIED_HEALTHY)
        self.assertEqual(called, [])

    def test_risk_kind_reaches_still_broken_when_health_failed(self):
        outcome = post_merge_outcome.decide(
            self._record(health_result="failed", health_detail="container app in pod web-1 restarted"),
            NOW,
            lambda rec: (_ for _ in ()).throw(AssertionError("recheck must not run")),
            None,
        )
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome[0], post_merge_outcome.STILL_BROKEN)
        self.assertIn("restarted", outcome[1])


if __name__ == "__main__":
    unittest.main()
