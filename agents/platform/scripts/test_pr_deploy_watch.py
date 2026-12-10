"""Unit tests for pr_deploy_watch.py."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pr_deploy_watch as watch


class PrDeployWatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        watch.init_db(self.conn)
        self.conn.execute(
            """
            CREATE TABLE intercepted_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cluster TEXT,
                workload_key TEXT,
                severity TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

    def tearDown(self) -> None:
        self.conn.close()

    def test_parse_pr_url_forges_and_negatives(self) -> None:
        self.assertEqual(
            watch.parse_pr_url("https://github.com/org/repo/pull/42"),
            ("org/repo", 42),
        )
        self.assertEqual(
            watch.parse_pr_url("https://gitea.example.com/platform-ops/fleet/pulls/7"),
            ("platform-ops/fleet", 7),
        )
        self.assertEqual(
            watch.parse_pr_url("https://gitlab.example.com/org/repo/-/merge_requests/19"),
            ("org/repo", 19),
        )
        self.assertEqual(
            watch.parse_pr_url("https://bitbucket.org/org/repo/pull-requests/3"),
            ("org/repo", 3),
        )
        self.assertIsNone(watch.parse_pr_url("not-a-url"))
        self.assertIsNone(watch.parse_pr_url("https://github.com/org/repo/issues/42"))

    def test_backfill_from_board_extracts_stall_watch_workload_and_cluster(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            board = Path(tmp) / "kanban.db"
            bconn = sqlite3.connect(board)
            bconn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, session_id TEXT, title TEXT)")
            bconn.execute(
                "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, payload TEXT)"
            )
            bconn.execute(
                "INSERT INTO tasks VALUES (?, ?, ?)",
                ("t_1", "k8s-evt-abc", "Triage shop/Deployment/api (CrashLoopBackOff) on prod-us-west1"),
            )
            bconn.execute(
                "INSERT INTO task_events (task_id, kind, payload) VALUES (?, 'pr_opened', ?)",
                ("t_1", json.dumps({"pr_url": "https://github.com/org/gitops/pull/12"})),
            )
            bconn.commit()
            bconn.close()

            added = watch.backfill_from_board(self.conn, str(board), now=1000.0)
            self.assertEqual(added, 1)
            row = self.conn.execute(
                "SELECT session_id, repo, pr_number, cluster, workload_key, state FROM pr_deployments"
            ).fetchone()
            self.assertEqual(
                row,
                ("k8s-evt-abc", "org/gitops", 12, "prod-us-west1", "shop/Deployment/api", "open"),
            )

    def test_merge_requires_subsequent_ticks_and_two_synced_healthy_checks(self) -> None:
        watch.upsert_tracked_pr(
            self.conn,
            session_id="k8s-evt-1",
            repo="org/gitops",
            pr_number=5,
            pr_url="https://github.com/org/gitops/pull/5",
            cluster="prod-1",
            workload_key="app/Deployment/web",
            now=1000.0,
        )
        emitted: list[tuple[str, str]] = []

        # Tick 1: detects merge, does NOT run Phase 2 in the same tick.
        verify_calls = 0

        def _verify(*args, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            return {
                "healthy": True,
                "fatal": False,
                "reconciler_synced": True,
                "post_merge_rollout": False,
                "detail": "2/2 pods Ready in app",
            }

        stats1 = watch.run_tick(
            self.conn,
            board_db_path="",
            fetch_pr_status=lambda _r, _n, _u: {"state": "MERGED", "merge_sha": "abcdef123456"},
            verify_cluster=_verify,
            emit_session_message=lambda sid, text: emitted.append((sid, text)) or True,
            now_fn=lambda: 1100.0,
        )
        self.assertEqual(stats1["merged"], 1)
        self.assertEqual(verify_calls, 0)
        self.assertIn("state=merged", emitted[-1][1])

        # Tick 2: healthy without reconciler_synced or post_merge_rollout does NOT advance streak.
        watch.run_tick(
            self.conn,
            board_db_path="",
            fetch_pr_status=lambda _r, _n, _u: {"state": "MERGED", "merge_sha": "abcdef123456"},
            verify_cluster=lambda *a, **kw: {
                "healthy": True,
                "fatal": False,
                "reconciler_synced": False,
                "post_merge_rollout": False,
                "detail": "stale pods",
            },
            emit_session_message=lambda sid, text: emitted.append((sid, text)) or True,
            now_fn=lambda: 1220.0,
        )
        streak = self.conn.execute("SELECT consecutive_healthy, state FROM pr_deployments").fetchone()
        self.assertEqual(streak, (0, watch.STATE_MERGED_VERIFYING))

        # Tick 3: first synced healthy check -> streak 1
        watch.run_tick(
            self.conn,
            board_db_path="",
            fetch_pr_status=lambda _r, _n, _u: {"state": "MERGED", "merge_sha": "abcdef123456"},
            verify_cluster=_verify,
            emit_session_message=lambda sid, text: emitted.append((sid, text)) or True,
            now_fn=lambda: 1340.0,
        )
        streak = self.conn.execute("SELECT consecutive_healthy, state FROM pr_deployments").fetchone()
        self.assertEqual(streak, (1, watch.STATE_MERGED_VERIFYING))

        # Tick 4: second synced healthy check -> verified_deployed
        stats4 = watch.run_tick(
            self.conn,
            board_db_path="",
            fetch_pr_status=lambda _r, _n, _u: {"state": "MERGED", "merge_sha": "abcdef123456"},
            verify_cluster=_verify,
            emit_session_message=lambda sid, text: emitted.append((sid, text)) or True,
            now_fn=lambda: 1460.0,
        )
        self.assertEqual(stats4["verified"], 1)
        self.assertIn("state=verified_deployed", emitted[-1][1])

    def test_new_warning_resets_healthy_streak(self) -> None:
        merged_at = 1_700_000_000.0
        after_utc = dt.datetime.fromtimestamp(merged_at + 60, tz=dt.timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            "INSERT INTO intercepted_events (cluster, workload_key, severity, created_at) VALUES (?, ?, ?, ?)",
            ("prod-1", "app/Deployment/web", "Warning", after_utc),
        )
        self.assertTrue(
            watch.has_new_warnings_since(self.conn, "prod-1", "app/Deployment/web", merged_at)
        )
        self.assertFalse(
            watch.has_new_warnings_since(self.conn, "prod-1", "app/Deployment/web", merged_at + 120)
        )

    def test_fatal_error_and_timeout_mark_deploy_failed(self) -> None:
        watch.upsert_tracked_pr(
            self.conn,
            session_id="k8s-evt-2",
            repo="org/gitops",
            pr_number=9,
            pr_url="https://github.com/org/gitops/pull/9",
            cluster="prod-1",
            workload_key="app/Deployment/api",
            now=1000.0,
        )
        self.conn.execute(
            "UPDATE pr_deployments SET state = ?, merged_at = ? WHERE pr_number = 9",
            (watch.STATE_MERGED_VERIFYING, 1000.0),
        )
        self.conn.commit()
        emitted: list[str] = []
        stats = watch.run_tick(
            self.conn,
            board_db_path="",
            verify_cluster=lambda *a, **kw: {
                "healthy": False,
                "fatal": True,
                "detail": "api-123:CrashLoopBackOff",
            },
            emit_session_message=lambda _sid, text: emitted.append(text) or True,
            now_fn=lambda: 1120.0,
        )
        self.assertEqual(stats["failed"], 1)
        self.assertIn("state=deploy_failed", emitted[-1])
        self.assertIn("CrashLoopBackOff", emitted[-1])

    def test_pod_prefix_match_excludes_unrelated_substrings(self) -> None:
        self.assertTrue(watch._pod_matches_workload("api", "api"))
        self.assertTrue(watch._pod_matches_workload("api-7d4b-xyz", "api"))
        self.assertFalse(watch._pod_matches_workload("api-gateway-7d4b", "api-gw"))
        self.assertFalse(watch._pod_matches_workload("my-api-7d4b", "api"))


if __name__ == "__main__":
    unittest.main()
