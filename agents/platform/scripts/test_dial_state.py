"""Tests for dial_state.py: the autonomy dial's board section and its three actions."""

import http.server
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dial_state

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
REPO = "https://github.com/org/infra"
KEY = "github.com/org/infra"
ADMIN = "U0ADMIN01"
# When auto-merge was requested for no-pdb in the step-down tests.
REQUESTED = int(datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc).timestamp())
REAL_REFRESH_ASYNC = dial_state.refresh_pending_async
REAL_REPORT = dial_state.report_level
REAL_RUN_SWITCH = dial_state.run_switch


class _LiveBroker:
    """A local HTTP server that records the method, the path and the `Authorization`
    header of each request and answers `{}`; and a proxy environment whose proxy is
    a closed port, for a test that the call does not take the proxy."""

    def __init__(self, case):
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = _answer  # noqa: N815

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        case.addCleanup(server.server_close)
        case.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{closed.getsockname()[1]}"
        # A plain `urlopen` builds its opener at the first call and keeps it. The
        # test drops the kept one, so that a call that went back to `urlopen`
        # reads this environment and goes to the closed port.
        for patcher in (
            mock.patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy}),
            mock.patch.object(urllib.request, "_opener", None),
        ):
            patcher.start()
            case.addCleanup(patcher.stop)
        for name in ("no_proxy", "NO_PROXY"):
            os.environ.pop(name, None)


def done(results, code=0):
    return mock.Mock(returncode=code, stdout=json.dumps(results), stderr="")


class DialCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.dotenv = Path(tempfile.mkdtemp()) / ".env"
        self.dotenv.write_text(f"KUBEAGENTS_DIAL=on\nKUBEAGENTS_DIAL_ADMINS={ADMIN}\n")
        for target, value in (
            (mock.patch.dict(os.environ, {"HERMES_HOME": self.home}), None),
            (mock.patch.object(dial_state.kubeagents_switches, "MANAGED_DOTENV_PATH", self.dotenv), None),
            (mock.patch.object(dial_state, "managed_repos", lambda: [REPO]), None),
            (mock.patch.object(dial_state, "report_level", lambda level: self.reported.append(level) or True), None),
            (mock.patch.object(dial_state, "refresh_pending_async", lambda state: None), None),
            (mock.patch.object(dial_state, "refresh_blockers_async", lambda state: None), None),
            # The switch and the check run in place, so a test reads their outcome.
            (mock.patch.object(dial_state, "_spawn", lambda target, *args: target(*args)), None),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.reported, self.runs = [], []
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/35", "number": 35}]
        self.check_answer = "open"
        dial_state._checking = False
        dial_state._blocker_checking = False
        runner = mock.patch.object(dial_state, "run_switch", self.fake_run)
        runner.start()
        self.addCleanup(runner.stop)
        dial_state._busy.clear()
        dial_state._last_checked.clear()
        dial_state._last_blocker_checked.clear()
        self.db = sqlite3.connect(":memory:")

    def fake_run(self, argv, timeout):
        self.runs.append(argv)
        if "--check" in argv:
            number = int(argv[-1].rsplit("#", 1)[1])
            return done([{"repo": REPO, "number": number, "state": self.check_answer}])
        return done(self.answer)

    def row(self):
        return self.section()["kinds"][0]["repos"][0]

    def act(self, action, user=ADMIN, **payload):
        return dial_state.handle(action, {"action": action, "user": user, **payload})

    def section(self):
        return dial_state.snapshot_section(self.db, NOW)

    def request(self, action=dial_state.ACTION_REQUEST, **extra):
        return self.act(action, kind="no-pdb", environment="dev", repo_key=KEY, **extra)


class SnapshotTest(DialCase):
    def test_switch_off_is_enabled_false_only(self):
        self.dotenv.write_text("KUBEAGENTS_DIAL=off\n")
        self.assertEqual(self.section(), {"enabled": False})

    def test_the_section_has_the_agreed_shape(self):
        section = self.section()
        self.assertEqual(
            section,
            {
                "enabled": True,
                "level": "propose",
                "set_by": "",
                "set_at": 0,
                "admins": [ADMIN],
                "kinds": [{
                    "kind": "no-pdb", "title": "Disruption budgets", "environment": "dev",
                    "repos": [{
                        "repo": "org/infra", "repo_key": KEY, "clean": 0, "needed": 5, "days": 0,
                        "days_needed": 2, "ready": False, "state": "off",
                    }],
                }],
            },
        )

    def test_clean_merges_are_the_counters(self):
        self.db.execute(
            "CREATE TABLE post_merge_records (repo TEXT, kind TEXT, environment TEXT, outcome TEXT, "
            "merged_at TEXT, human_edited INTEGER, reverted_at TEXT)"
        )
        for day in ("2026-11-14T10:00:00Z", "2026-11-15T10:00:00Z", "2026-11-15T11:00:00Z"):
            self.db.execute("INSERT INTO post_merge_records VALUES (?, 'no-pdb', 'dev', 'verified_fixed', ?, 0, NULL)", (REPO, day))
        row = self.section()["kinds"][0]["repos"][0]
        self.assertEqual((row["clean"], row["days"], row["ready"]), (3, 2, False))

    def step_down_records(self, *rows):
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS post_merge_records (repo TEXT, number INTEGER, kind TEXT, environment TEXT, "
            "outcome TEXT, merged_at TEXT, human_edited INTEGER, reverted_at TEXT, followup_state TEXT, followup_detail TEXT)"
        )
        for number, kind, environment, merged_at, detail in rows:
            self.db.execute("INSERT INTO post_merge_records VALUES (?, ?, ?, ?, 'still_broken', ?, 0, NULL, 'stepped-down', ?)",
                            (REPO, number, kind, environment, merged_at, json.dumps(detail)))

    def auto_merging(self, set_at=REQUESTED):
        entry = {"on": True, "state": "on", "url": REPO}
        if set_at is not None:
            entry["set_at"] = set_at
        dial_state.write_repo("no-pdb", KEY, entry)

    def test_a_step_down_since_the_request_follows_its_rules_pr_to_off(self):
        # #6953: the row read "auto-merges" after the step-down's deny rule merged.
        self.auto_merging()
        self.step_down_records((11, "no-pdb", "Dev", "2026-11-16T11:00:00Z", {"stepDown": f"{REPO}/pull/12"}))
        row = self.row()
        self.assertEqual((row["state"], row["pending_pr"], row["note"]),
                         ("pending", {"number": 12, "url": f"{REPO}/pull/12"},
                          "Stepping down: PR #11 was still broken after it merged."))
        self.check_answer = "merged"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual((row["state"], row["note"]), (
            "off", "Stepped down: PR #11 was still broken after it merged. Delete its deny rule to allow it again."))

    def test_a_tap_on_an_open_step_down_is_refused(self):
        self.auto_merging()
        self.step_down_records((11, "no-pdb", "dev", "2026-11-16T11:00:00Z", {"stepDown": f"{REPO}/pull/12"}))
        self.row()
        dial_state.write_level("automerge", ADMIN)
        for action, expected in ((dial_state.ACTION_STOP, (True, dial_state.STEP_DOWN_STOPPING)),
                                 (dial_state.ACTION_REQUEST, (False, dial_state.STEP_DOWN_OPEN))):
            with self.subTest(action=action):
                answer = self.request(action)
                self.assertEqual((answer["ok"], answer["message"]), expected)
        self.assertEqual(self.runs, [])
        self.assertEqual(self.row()["pending_pr"]["number"], 12)

    def test_a_closed_step_down_puts_the_request_back(self):
        self.auto_merging()
        self.step_down_records((11, "no-pdb", "dev", "2026-11-16T11:00:00Z", {"stepDown": f"{REPO}/pull/12"}))
        self.row()
        self.check_answer = "closed"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        entry = dial_state.read_state()["kinds"]["no-pdb"][KEY]
        # Back on as of the fix, so the closed step-down is not taken up again.
        self.assertEqual((entry["state"], entry["set_at"]), ("on", int(datetime(2026, 11, 16, 11, 0, tzinfo=timezone.utc).timestamp())))
        self.assertEqual((self.row()["state"], self.row().get("note")), ("on", None))

    def test_the_oldest_step_down_is_followed_and_a_closed_one_hands_on_to_the_next(self):
        self.auto_merging()
        self.step_down_records(
            (13, "no-pdb", "dev", "2026-11-16T11:30:00Z", {"stepDown": f"{REPO}/pull/14"}),
            (11, "no-pdb", "dev", "2026-11-16T11:00:00Z", {"stepDown": f"{REPO}/pull/12"}),
        )
        self.assertEqual(self.row()["pending_pr"]["number"], 12)
        self.check_answer = "closed"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual((row["state"], row["pending_pr"]["number"]), ("pending", 14))
        self.check_answer = "merged"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        self.assertEqual(self.row()["state"], "off")

    def test_the_step_downs_own_record_is_what_the_row_follows(self):
        # The real step-down's answer, stored as the post-merge follow-up stores it, so a rename
        # of its action or its stepDown key on either side fails here.
        import post_merge_followups
        import test_post_merge_stepdown as stepdown_test

        answer = stepdown_test.run(stepdown_test.FakeForge(), stepdown_test.FakeOpen())
        self.auto_merging()
        self.db.execute(
            "CREATE TABLE post_merge_records (repo TEXT, number INTEGER, kind TEXT, environment TEXT, "
            "merged_at TEXT, followup_state TEXT, followup_detail TEXT)"
        )
        self.db.execute("INSERT INTO post_merge_records VALUES (?, 7, 'no-pdb', 'dev', '2026-11-16T11:00:00Z', ?, ?)",
                        (REPO, answer["action"], post_merge_followups._detail(answer)))
        row = self.row()
        self.assertEqual((row["state"], row["pending_pr"]["url"]), ("pending", answer["stepDown"]))

    def test_a_closed_stop_keeps_the_request_time(self):
        self.auto_merging()
        self.request(dial_state.ACTION_STOP)
        self.check_answer = "closed"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        entry = dial_state.read_state()["kinds"]["no-pdb"][KEY]
        self.assertEqual((entry["state"], entry["set_at"]), ("on", REQUESTED))

    def test_only_a_step_down_that_opened_a_deny_rule_since_the_request_counts(self):
        self.step_down_records(
            (9, "no-pdb", "dev", "2026-11-16T09:00:00Z", {"stepDown": f"{REPO}/pull/10"}),  # before the request
            (13, "no-pdb", "prod", "2026-11-16T11:00:00Z", {"stepDown": f"{REPO}/pull/14"}),  # another environment
            # A person merged it, or the rule was refused: nothing changes in the rules file.
            (15, "no-pdb", "dev", "2026-11-16T11:00:00Z", {"refused": {"stepDown": "KUBEAGENTS_AUTOMERGE is off"}}),
        )
        for set_at in (REQUESTED, None):
            with self.subTest(set_at=set_at):
                self.auto_merging(set_at)
                self.assertEqual((self.row()["state"], self.row().get("note")), ("on", None))

    def test_admins_take_member_ids_only_and_none_is_nobody(self):
        for value, expected in ((f"{ADMIN}, alice@x.com,W0AB12", [ADMIN, "W0AB12"]), ("none", []), ("", [])):
            with self.subTest(value=value):
                self.dotenv.write_text(f"KUBEAGENTS_DIAL=on\nKUBEAGENTS_DIAL_ADMINS={value}\n")
                self.assertEqual(dial_state.admins(), expected)

    def test_a_damaged_record_shows_the_default(self):
        path = Path(self.home) / dial_state.STATE_NAME
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"level": "explain", "set_by": "<!channel>", "set_at": True}))
        section = self.section()
        self.assertEqual((section["level"], section["set_by"], section["set_at"]), ("explain", "", 0))
        path.write_text("{broken")
        self.assertEqual(self.section()["level"], "propose")

    def test_an_unreadable_repo_list_is_no_rows_not_no_board(self):
        def broken():
            raise OSError("no mount")

        with mock.patch.object(dial_state, "managed_repos", broken):
            self.assertEqual(self.section()["kinds"][0]["repos"], [])


class LevelTest(DialCase):
    def test_off_and_non_admins_change_nothing(self):
        self.dotenv.write_text(f"KUBEAGENTS_DIAL=off\nKUBEAGENTS_DIAL_ADMINS={ADMIN}\n")
        self.assertEqual(self.act("dial.level", level="explain")["message"], dial_state.OFF)
        self.dotenv.write_text(f"KUBEAGENTS_DIAL=on\nKUBEAGENTS_DIAL_ADMINS={ADMIN}\n")
        for user in ("U0OTHER01", "", None):
            with self.subTest(user=user):
                answer = self.act("dial.level", user=user, level="explain")
                self.assertEqual((answer["ok"], answer["message"]), (False, dial_state.NOT_ADMIN))
        self.assertFalse((Path(self.home) / dial_state.STATE_NAME).exists())
        self.assertEqual(self.reported, [])

    def test_an_admin_pick_is_recorded_and_reported(self):
        answer = self.act("dial.level", level="explain")
        self.assertEqual(answer, {"action": "dial.level", "ok": True, "message": "Set to Explain.", "reported": True})
        section = self.section()
        self.assertEqual((section["level"], section["set_by"]), ("explain", ADMIN))
        self.assertGreater(section["set_at"], 0)
        self.assertEqual(self.reported, ["explain"])

    def test_an_unconfirmed_report_says_so(self):
        with mock.patch.object(dial_state, "report_level", lambda level: False):
            answer = self.act("dial.level", level="automerge")
        self.assertIn(dial_state.NOT_REPORTED, answer["message"])
        self.assertFalse(answer["reported"])

    def test_an_unknown_level_or_unreadable_record_changes_nothing(self):
        self.assertFalse(self.act("dial.level", level="yolo")["ok"])
        path = Path(self.home) / dial_state.STATE_NAME
        path.parent.mkdir(parents=True)
        path.write_text("{broken")
        self.assertEqual(self.act("dial.level", level="explain")["message"], dial_state.NOT_SAVED)
        self.assertEqual(path.read_text(), "{broken")


class SwitchTest(DialCase):
    def setUp(self):
        super().setUp()
        self.act("dial.level", level="automerge")

    def test_request_opens_the_rules_pull_request_and_shows_it_pending(self):
        answer = self.request()
        self.assertEqual(answer, {"action": "dial.request", "ok": True, "message": dial_state.OPENING.format(repo="org/infra")})
        self.assertEqual(
            self.runs[-1],
            ["python3", dial_state.SWITCH_SCRIPT, "--kind", "no-pdb", "--environment", "dev", "--state", "on", "--repo", REPO],
        )
        row = self.row()
        self.assertEqual((row["state"], row["pending_pr"]), ("pending", {"number": 35, "url": f"{REPO}/pull/35"}))

    def test_a_second_tap_settles_then_passes_the_pending_number(self):
        self.request()
        self.answer = [{"repo": REPO, "state": "off", "closed": f"{REPO}/pull/35"}]
        self.request(dial_state.ACTION_STOP)
        self.assertEqual(self.runs[-2][-3:], ["--check", "--repo", f"{REPO}#35"])
        self.assertEqual(self.runs[-1][-1], f"{REPO}#35")
        self.assertEqual(self.row()["state"], "off")

    def test_refusals_run_nothing(self):
        for payload, message in (
            ({"kind": "no-hpa", "environment": "dev", "repo_key": KEY}, dial_state.UNKNOWN_KIND),
            ({"kind": "no-pdb", "environment": "prod", "repo_key": KEY}, dial_state.UNKNOWN_KIND),
            ({"kind": "no-pdb", "environment": "dev", "repo_key": "github.com/other/repo"}, dial_state.NOT_MANAGED),
            ({"kind": "no-pdb", "environment": "dev", "repo_key": ""}, dial_state.NOT_MANAGED),
        ):
            with self.subTest(payload=payload):
                answer = self.act(dial_state.ACTION_REQUEST, **payload)
                self.assertEqual((answer["ok"], answer["message"]), (False, message))
        self.act("dial.level", level="propose")
        self.assertEqual(self.request()["message"], dial_state.NEEDS_AUTOMERGE)
        self.act("dial.level", level="explain")
        self.assertEqual(self.request(dial_state.ACTION_STOP)["message"], dial_state.NOT_AT_EXPLAIN)
        self.assertEqual(self.request(user="U0OTHER01")["message"], dial_state.NOT_ADMIN)
        self.assertEqual(self.runs, [])

    def test_stop_works_below_auto_merge(self):
        self.act("dial.level", level="propose")
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/36", "number": 36}]
        self.assertTrue(self.request(dial_state.ACTION_STOP)["ok"])
        self.assertEqual(self.runs[-1][7], "off")

    def test_a_busy_switch_answers_busy(self):
        dial_state._busy.add(("no-pdb", KEY))
        self.assertEqual(self.request()["message"], dial_state.BUSY)
        self.assertEqual(self.runs, [])

    def test_a_failed_or_refused_run_leaves_a_note_and_changes_nothing(self):
        failing = done([], 1)
        failing.stdout, failing.stderr = "", "ssh: connect to host sandbox: Connection refused"
        with mock.patch.object(dial_state, "run_switch", lambda argv, timeout: failing):
            self.request()
        row = self.row()
        self.assertEqual(row["state"], "off")
        self.assertEqual(row["note"], "The switch did not run: ssh: connect to host sandbox: Connection refused")
        self.answer = [{"repo": REPO, "state": "blocked", "reason": "a person's deny rule"}]
        self.request()
        self.assertIn("a person's deny rule", self.row()["note"])
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/35", "number": 35}]
        self.request()
        self.assertNotIn("note", self.row())
        self.assertNotIn(("no-pdb", KEY), dial_state._busy)

    def test_a_file_that_already_agrees_is_on_without_a_pull_request(self):
        self.answer = [{"repo": REPO, "state": "on", "reason": "already allows it"}]
        self.assertTrue(self.request()["ok"])
        row = self.row()
        self.assertEqual(row["state"], "on")
        self.assertNotIn("pending_pr", row)


class RefreshTest(DialCase):
    def setUp(self):
        super().setUp()
        self.act("dial.level", level="automerge")
        self.request()

    def pending(self):
        return [(k, key, e) for k, repos in dial_state.read_state()["kinds"].items() for key, e in repos.items()]

    def test_a_merged_rules_pull_request_turns_the_kind_on(self):
        self.check_answer = "merged"
        dial_state.refresh_pending(self.pending())
        self.assertEqual(self.runs[-1][-3:], ["--check", "--repo", f"{REPO}#35"])
        self.assertEqual(self.row()["state"], "on")

    def test_a_closed_one_puts_the_switch_back(self):
        self.check_answer = "closed"
        dial_state.refresh_pending(self.pending())
        self.assertEqual(self.row()["state"], "off")

    def test_an_open_one_or_a_failed_check_stays_pending(self):
        dial_state.refresh_pending(self.pending())
        with mock.patch.object(dial_state, "run_switch", mock.Mock(side_effect=TimeoutError("sandbox"))):
            dial_state.refresh_pending(self.pending())
        self.assertEqual(self.row()["state"], "pending")

    def test_a_stop_over_a_merged_request_that_is_then_closed_leaves_it_on(self):
        # #35 merged while the row still said pending; the stop's own pull
        # request #40 is then closed unmerged, so the file still allows it.
        self.check_answer = "merged"
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/40", "number": 40}]
        self.request(dial_state.ACTION_STOP)
        self.assertEqual(self.row()["pending_pr"]["number"], 40)
        self.check_answer = "closed"
        dial_state.refresh_pending(self.pending())
        self.assertEqual(self.row()["state"], "on")

    def test_a_stale_check_does_not_settle_a_newer_pull_request(self):
        stale = self.pending()
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/40", "number": 40}]
        self.request(dial_state.ACTION_STOP)
        self.check_answer = "merged"
        dial_state.refresh_pending([(k, key, {**e, "number": 35}) for k, key, e in stale])
        self.assertEqual(self.row()["pending_pr"]["number"], 40)

    def test_one_check_in_flight_at_a_time_and_at_most_once_a_minute(self):
        started = []
        with mock.patch.object(dial_state, "_spawn", lambda target, *args: started.append(args)):
            dial_state._last_checked.clear()
            REAL_REFRESH_ASYNC(dial_state.read_state())
            dial_state._last_checked.clear()
            REAL_REFRESH_ASYNC(dial_state.read_state())
        self.assertEqual(len(started), 1)

    def test_a_check_in_flight_does_not_stamp_a_due_entry(self):
        started = []
        with mock.patch.object(dial_state, "_spawn", lambda target, *args: started.append(args)):
            dial_state._last_checked.clear()
            dial_state._checking = True
            REAL_REFRESH_ASYNC(dial_state.read_state())
            self.assertEqual(dial_state._last_checked, {})
            dial_state._checking = False
            REAL_REFRESH_ASYNC(dial_state.read_state())
        self.assertEqual(len(started), 1)


class ReporterTest(DialCase):
    def test_the_broker_url_falls_back_to_the_mcp_relay(self):
        relay = "http://broker.ns.svc:8765/v1/mcp"
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "", "KUBE_AGENTS_MCP_RELAY_URL": relay}):
            self.assertEqual(dial_state.broker_url(), "http://broker.ns.svc:8765")
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "http://explicit:1/", "KUBE_AGENTS_MCP_RELAY_URL": relay}):
            self.assertEqual(dial_state.broker_url(), "http://explicit:1")

    def test_an_unreadable_repository_list_keeps_the_error_out_of_the_answer(self):
        self.act("dial.level", level="automerge")
        boom = mock.Mock(side_effect=RuntimeError("secret path /opt/data/x"))
        with mock.patch.object(dial_state, "managed_repos", boom):
            answer = self.act(dial_state.ACTION_REQUEST, kind=dial_state.FIX_KINDS[0][0],
                              environment=dial_state.FIX_KINDS[0][2], repo_key=KEY)
        self.assertFalse(answer["ok"])
        self.assertNotIn("secret", answer["message"])

    def test_the_switch_runs_with_a_vcs_root_hermes_can_write(self):
        import types

        calls = []
        fake = types.SimpleNamespace(run=lambda argv, **kw: calls.append(kw) or done([]))
        with mock.patch.dict(sys.modules, {"sandbox_exec": fake}):
            REAL_RUN_SWITCH(["python3", "x"], 5)
        self.assertEqual(calls, [{"timeout": 5, "remote_env": {"KUBE_AGENTS_VCS_ROOT": "/home/hermes/kube-agents-vcs"}}])

    def test_the_reporter_starts_while_the_switch_is_off(self):
        started = []
        fake = mock.Mock(side_effect=lambda **kw: mock.Mock(start=lambda: started.append(kw["name"])))
        with mock.patch.object(dial_state, "enabled", lambda: False), \
                mock.patch.object(dial_state, "_reporter_started", False), \
                mock.patch.object(dial_state.threading, "Thread", fake):
            dial_state.start_reporter()
        self.assertEqual(started, ["dial-report"])

    def test_the_recorded_level_or_the_default_is_reported(self):
        self.assertTrue(dial_state.report_recorded())
        self.act("dial.level", level="explain")
        self.reported.clear()
        dial_state.report_recorded()
        self.assertEqual(self.reported, ["explain"])
        path = Path(self.home) / dial_state.STATE_NAME
        path.write_text("{broken")
        self.reported.clear()
        self.assertFalse(dial_state.report_recorded())
        self.assertEqual(self.reported, [])

    def test_a_proxy_in_the_environment_is_not_used_to_reach_the_broker(self):
        # The broker is an in-cluster Service. With a proxy variable and no NO_PROXY
        # entry for its host, urllib hands the level report and its bearer token to the proxy.
        broker = _LiveBroker(self)
        token = Path(self.home) / "token"
        token.write_text("chat-token\n")
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": broker.url, "CREDENTIAL_PROXY_TOKEN_FILE": str(token)}):
            REAL_REPORT("automerge")
        self.assertEqual([("POST", "/v1/dial", "Bearer chat-token")], broker.seen)

    def test_report_level_posts_with_the_token_and_reads_the_answer(self):
        import http.server
        import threading

        seen, answers = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers.get("Authorization"), body))
                payload = json.dumps(answers.pop(0) if answers else {"level": body["level"]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.shutdown)
        token = Path(self.home) / "token"
        token.write_text("chat-token\n")
        env = {"CREDENTIAL_PROXY_URL": f"http://127.0.0.1:{server.server_port}", "CREDENTIAL_PROXY_TOKEN_FILE": str(token)}
        real = REAL_REPORT
        with mock.patch.dict(os.environ, env):
            self.assertTrue(real("automerge"))
        self.assertEqual(seen, [("/v1/dial", "Bearer chat-token", {"level": "automerge"})])
        with mock.patch.dict(os.environ, {**env, "CREDENTIAL_PROXY_URL": "http://127.0.0.1:1"}):
            self.assertFalse(real("explain"))
        for answer in (None, [], "ok"):
            answers.append(answer)
            with mock.patch.dict(os.environ, env):
                self.assertFalse(real("explain"))


class MergeBlockerTest(DialCase):
    def test_request_records_merge_blocker_and_surfaces_on_row(self):
        dial_state.write_level("automerge", ADMIN)
        blocker = "Won't merge on its own: main needs 1 approval from CODEOWNERS"
        self.answer = [{
            "repo": REPO,
            "state": "proposed",
            "pr": f"{REPO}/pull/35",
            "number": 35,
            "mergeBlocker": blocker,
        }]
        self.assertTrue(self.request()["ok"])
        row = self.row()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["merge_blocker"], blocker)
        self.assertEqual(row["note"], blocker)

        # Merging the rules PR keeps the blocker visible while auto-merge is on.
        self.check_answer = "merged"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual(row["state"], "on")
        self.assertEqual(row["merge_blocker"], blocker)
        self.assertEqual(row["note"], blocker)

        # Stopping and merging the deny PR clears the blocker.
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/36", "number": 36}]
        self.assertTrue(self.request(dial_state.ACTION_STOP)["ok"])
        self.check_answer = "merged"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual(row["state"], "off")
        self.assertNotIn("merge_blocker", row)
        self.assertNotIn("note", row)

    def test_refresh_blockers_updates_and_clears_active_rows(self):
        dial_state.write_repo("no-pdb", KEY, {"on": True, "state": "on", "url": REPO})
        blocker = "Won't merge on its own: no merge workflow found for kube-agents:auto-merge"
        with mock.patch.object(
            dial_state,
            "run_switch",
            return_value=done([{"repo": REPO, "mergeBlocker": blocker, "mergeBlockerStatus": "blocked"}]),
        ):
            dial_state.refresh_blockers([(KEY, REPO)])
        self.assertEqual(self.row()["merge_blocker"], blocker)
        self.assertEqual(self.row()["note"], blocker)

        with mock.patch.object(
            dial_state,
            "run_switch",
            return_value=done([{"repo": REPO, "mergeBlocker": "", "mergeBlockerStatus": "clear"}]),
        ):
            dial_state.refresh_blockers([(KEY, REPO)])
        self.assertNotIn("merge_blocker", self.row())
        self.assertNotIn("note", self.row())

    def test_closed_stop_pr_restores_merge_blocker_on_active_row(self):
        blocker = "Won't merge on its own: main needs 1 approval from CODEOWNERS"
        dial_state.write_repo(
            "no-pdb", KEY, {"on": True, "state": "on", "url": REPO, "set_at": REQUESTED, "merge_blocker": blocker}
        )
        self.answer = [{"repo": REPO, "state": "proposed", "pr": f"{REPO}/pull/37", "number": 37}]
        self.assertTrue(self.request(dial_state.ACTION_STOP)["ok"])
        self.check_answer = "closed"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual(row["state"], "on")
        self.assertEqual(row["merge_blocker"], blocker)
        self.assertEqual(row["note"], blocker)

    def test_closed_step_down_pr_restores_merge_blocker_on_active_row(self):
        blocker = "Won't merge on its own: main needs 1 approval from CODEOWNERS"
        dial_state.write_repo(
            "no-pdb", KEY, {"on": True, "state": "on", "url": REPO, "set_at": REQUESTED, "merge_blocker": blocker}
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS post_merge_records (repo TEXT, number INTEGER, kind TEXT, environment TEXT, "
            "outcome TEXT, merged_at TEXT, human_edited INTEGER, reverted_at TEXT, followup_state TEXT, followup_detail TEXT)"
        )
        self.db.execute(
            "INSERT INTO post_merge_records VALUES (?, 11, 'no-pdb', 'dev', 'still_broken', '2026-11-16T11:00:00Z', 0, NULL, 'stepped-down', ?)",
            (REPO, json.dumps({"stepDown": f"{REPO}/pull/12"})),
        )
        # Adopting the step-down moves the row to pending.
        self.assertEqual(self.row()["state"], "pending")
        self.check_answer = "closed"
        dial_state.refresh_pending([("no-pdb", KEY, dial_state.read_state()["kinds"]["no-pdb"][KEY])])
        row = self.row()
        self.assertEqual(row["state"], "on")
        self.assertEqual(row["merge_blocker"], blocker)
        self.assertEqual(row["note"], blocker)


if __name__ == "__main__":
    unittest.main()
