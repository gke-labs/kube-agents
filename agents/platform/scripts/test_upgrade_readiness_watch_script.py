#!/usr/bin/env python3
"""The upgrade-readiness watch in script mode (#5622): its version table read
through the broker's routes and graded by the report script in this process,
its fail-closed command runner, its sweep, and its run against the store."""

from __future__ import annotations

import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
import report_status  # noqa: E402
import upgrade_readiness_watch as watch  # noqa: E402
from test_sa_role_watch import FakeStore  # noqa: E402

PROJECT = "proj-a"
STREAM = "upgrade-readiness-watch-canary"
REPO = "acme/gitops"
CLUSTER = {
    "name": "c1", "location": "us-east4", "status": "RUNNING",
    "currentMasterVersion": "1.30.5-gke.200", "currentNodeVersion": "1.30.5-gke.200",
    "releaseChannel": {"channel": "REGULAR"}, "autopilot": {"enabled": False},
    "nodePools": [{"name": "np", "version": "1.30.5-gke.200", "status": "RUNNING"}],
}
CURRENT = dict(CLUSTER, name="c2", currentMasterVersion="1.31.1-gke.100", currentNodeVersion="1.31.1-gke.100",
               nodePools=[{"name": "np", "version": "1.31.1-gke.100", "status": "RUNNING"}])
CONFIG = {
    "defaultClusterVersion": "1.31.1-gke.100",
    "validMasterVersions": ["1.31.1-gke.100", "1.30.5-gke.200"],
    "validNodeVersions": ["1.31.1-gke.100", "1.30.5-gke.200"],
    "channels": [{"channel": "REGULAR", "defaultVersion": "1.31.1-gke.100", "validVersions": ["1.31.1-gke.100", "1.30.5-gke.200"]}],
}
TARGET = "1.31.1-gke.100"


def versions_answer(clusters=(CLUSTER, CURRENT), configs=None) -> dict:
    return {"project": PROJECT, "clusters": list(clusters), "locations": configs if configs is not None else {"us-east4": CONFIG}}


class FakeBroker:
    """BrokerVersions answered from fixed data."""

    def __init__(self, roster=None, answers=None, fail=None):
        self.roster = roster if roster is not None else {"projects": [PROJECT], "notChecked": [], "membersNotRead": None}
        self.answers = answers if answers is not None else {PROJECT: versions_answer()}
        self.fail = fail or {}
        self.asked: list[str] = []

    def projects(self):
        if "projects" in self.fail:
            raise RuntimeError(self.fail["projects"])
        return self.roster

    def versions(self, project):
        self.asked.append(project)
        if project in self.fail:
            raise RuntimeError(self.fail[project])
        return self.answers[project]


class TheRouteRunner(unittest.TestCase):
    def test_it_answers_the_two_reads_from_the_routes(self):
        run = watch.route_runner(PROJECT, versions_answer())
        rc, out, _ = run(["gcloud", "container", "clusters", "list", f"--project={PROJECT}", "--format=json"])
        self.assertEqual((0, [CLUSTER, CURRENT]), (rc, json.loads(out)))
        rc, out, _ = run(["gcloud", "container", "get-server-config", "--location=us-east4", f"--project={PROJECT}", "--format=json"])
        self.assertEqual((0, CONFIG), (rc, json.loads(out)))

    def test_a_location_the_broker_could_not_read_is_a_failed_read(self):
        run = watch.route_runner(PROJECT, versions_answer(configs={"us-east4": {"error": "the read failed"}}))
        for location in ("us-east4", "europe-west1"):
            with self.subTest(location=location):
                rc, out, err = run(["gcloud", "container", "get-server-config", f"--location={location}", f"--project={PROJECT}", "--format=json"])
                self.assertEqual((1, ""), (rc, out))
                self.assertIn(location, err)

    def test_it_fails_closed_on_every_other_command(self):
        # Fails closed: anything it doesn't map exits SCRIPT_REFUSED_EXIT and
        # starts nothing, whatever the command.
        run = watch.route_runner(PROJECT, versions_answer())
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("a process ran")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a process ran")):
            for argv in (
                ["gcloud", "projects", "describe", PROJECT, "--format=value(projectNumber)"],
                ["gcloud", "container", "clusters", "list", "--project=other-proj", "--format=json"],
                ["gcloud", "container", "clusters", "list", f"--project={PROJECT}", "--format=json", "--impersonate-service-account=x"],
                ["gcloud", "container", "clusters", "get-credentials", "c1", "--location=us-east4", f"--project={PROJECT}"],
                ["gcloud", "container", "get-server-config", "--location=us-east4", "--project=other-proj", "--format=json"],
                ["gcloud", "config", "get-value", "project"],
                ["kubectl", "get", "--raw", "/apis"],
                ["sh", "-c", "curl http://example.com"],
            ):
                with self.subTest(argv=argv):
                    rc, out, err = run(argv)
                    self.assertEqual((watch.SCRIPT_REFUSED_EXIT, ""), (rc, out))
                    self.assertIn("refused", err)


class TheVersionTableInProcess(unittest.TestCase):
    def test_no_process_and_no_socket_while_the_report_runs(self):
        # The whole version-table run, with every way out of the process forbidden.
        forbid = AssertionError("script mode left the process")
        with mock.patch.object(subprocess, "run", side_effect=forbid), \
                mock.patch.object(subprocess, "Popen", side_effect=forbid), \
                mock.patch.object(socket, "socket", side_effect=forbid), \
                mock.patch.object(socket, "create_connection", side_effect=forbid):
            envelope = watch.run_report_from_routes([PROJECT], FakeBroker())
        members = {m["cluster"]: m for m in envelope[watch.ENVELOPE_REPORT_KEY]["members"]}
        self.assertEqual(TARGET, members["c1"]["target_version"])
        self.assertEqual([], envelope[watch.ENVELOPE_REPORT_KEY]["errors"])
        self.assertIn("c1", envelope[watch.ENVELOPE_TABLES_KEY])

    def test_a_process_the_runner_never_sees_is_refused_too(self):
        report = watch.report_module()

        def sneaky(cmd, timeout=0, env=None):
            return report.subprocess.run(["gcloud", "version"])

        with mock.patch.object(watch, "route_runner", lambda project, answer: sneaky):
            with self.assertRaises(RuntimeError) as caught:
                watch.run_report_from_routes([PROJECT], FakeBroker())
        self.assertIn("starts no process", str(caught.exception))
        self.assertIs(subprocess, report.subprocess, "the report script's subprocess is put back")

    def test_a_failed_broker_read_is_a_runtime_error_for_the_table(self):
        with self.assertRaises(RuntimeError):
            watch.run_report_from_routes([PROJECT], FakeBroker(fail={PROJECT: "the broker answered HTTP 502"}))


class ParityWithTheSandboxPath(unittest.TestCase):
    """The same cluster list and server config, graded once through the report
    script's own subprocess path (a fake gcloud on PATH, as the sandbox runs it)
    and once through script mode, give the same members, errors and tables."""

    def test_the_two_paths_grade_alike(self):
        answer = versions_answer()
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "gcloud"
            fake.write_text(
                "#!" + sys.executable + "\n"
                "import json, sys\n"
                f"LIST = {json.dumps(json.dumps(answer['clusters']))}\n"
                f"CONFIG = {json.dumps(json.dumps(CONFIG))}\n"
                "a = sys.argv[1:]\n"
                "if a[:3] == ['container', 'clusters', 'list']: print(LIST)\n"
                "elif a[:2] == ['container', 'get-server-config']: print(CONFIG)\n"
                "else: sys.exit(3)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            report = watch.report_module()
            output = Path(directory) / "out.json"
            tables = io.StringIO()
            with mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ.get('PATH', '')}"}), \
                    mock.patch("sys.stdout", tables):
                report.main([f"--project", PROJECT, "--output", str(output), "--state-dir", str(Path(directory) / "s")])
            sandbox = json.loads(output.read_text(encoding="utf-8"))
        script = watch.run_report_from_routes([PROJECT], FakeBroker(answers={PROJECT: answer}))
        ours = script[watch.ENVELOPE_REPORT_KEY]

        def shape(report_doc):
            return (
                sorted((m["cluster"], m.get("target_version"), m.get("status")) for m in report_doc["members"]),
                report_doc["errors"],
            )

        self.assertEqual(shape(sandbox), shape(ours))

        def tables_text(text):
            # The only difference allowed: the private paths the report names (its
            # state directory and output file), which each run makes afresh.
            return re.sub(r"/tmp/\S+", "<path>", text)

        self.assertEqual(tables_text(tables.getvalue()), tables_text(script[watch.ENVELOPE_TABLES_KEY]))


class ParityOnAProjectWithItsApiDisabled(unittest.TestCase):
    """A project whose own GKE API is off: the sandbox path reads gcloud's refusal
    as a project with no clusters, and script mode reads the broker's apiDisabled
    answer (#10654) the same way."""

    def test_the_two_paths_grade_it_alike(self):
        refusal = (
            "ERROR: (gcloud.container.clusters.list) PERMISSION_DENIED: Kubernetes Engine API has not been used "
            f"in project {PROJECT} before or it is disabled. reason: SERVICE_DISABLED"
        )
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "gcloud"
            fake.write_text(
                "#!" + sys.executable + "\n"
                "import sys\n"
                f"sys.stderr.write({refusal!r} + '\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            report = watch.report_module()
            output = Path(directory) / "out.json"
            with mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ.get('PATH', '')}"}), mock.patch("sys.stdout", io.StringIO()):
                report.main(["--project", PROJECT, "--output", str(output), "--state-dir", str(Path(directory) / "s")])
            sandbox = json.loads(output.read_text(encoding="utf-8"))
        disabled = {"project": PROJECT, "clusters": [], "locations": {}, "apiDisabled": True}
        ours = watch.run_report_from_routes([PROJECT], FakeBroker(answers={PROJECT: disabled}))[watch.ENVELOPE_REPORT_KEY]
        self.assertEqual(([], []), (sandbox["members"], sandbox["errors"]), "the sandbox path reads it as no clusters")
        self.assertEqual((sandbox["members"], sandbox["errors"]), (ours["members"], ours["errors"]))

    def test_a_malformed_apidisabled_is_a_failed_read(self):
        broker = watch.BrokerVersions("http://broker.invalid")
        with mock.patch.object(watch.BrokerVersions, "_get", return_value={"project": PROJECT, "clusters": [], "apiDisabled": "yes"}):
            with self.assertRaises(RuntimeError):
                broker.versions(PROJECT)


    def test_each_broker_read_is_bounded_and_a_stall_is_a_failed_read(self):
        import credential_proxy_client as client

        seen = {}

        def stalls(request, *, read_timeout=None):
            seen["read_timeout"] = read_timeout
            raise TimeoutError("timed out")

        with mock.patch.object(client, "open_broker_request", stalls), \
                mock.patch.object(client, "authorization_headers", return_value={}), \
                mock.patch.object(client, "task_credential_headers", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "could not be read"):
                watch.BrokerVersions("http://broker.invalid").projects()
        self.assertEqual(watch.SCRIPT_BROKER_READ_TIMEOUT_SECONDS, seen["read_timeout"])


    def test_a_domain_scoped_project_goes_with_its_colon(self):
        import credential_proxy_client as client

        seen = {}

        def answers(request, *, read_timeout=None):
            seen["url"] = request.full_url
            raise TimeoutError("timed out")

        with mock.patch.object(client, "open_broker_request", answers), \
                mock.patch.object(client, "authorization_headers", return_value={}), \
                mock.patch.object(client, "task_credential_headers", return_value={}):
            with self.assertRaises(RuntimeError):
                watch.BrokerVersions("http://broker.invalid").versions("example.com:my-proj")
        self.assertIn("=example.com:my-proj", seen["url"])
        self.assertNotIn("%3A", seen["url"])


class TheScriptSweep(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 20, 10, 10, tzinfo=timezone.utc)

    def sweep(self, broker, ledger=None):
        ledger = ledger if ledger is not None else watch.empty_ledger()
        with mock.patch.object(watch, "SCRIPT_BROKER", broker):
            lines, gaps = watch.script_sweep(ledger, broker.projects(), self.now)
        return ledger, lines, gaps

    def test_a_due_version_names_its_clusters_and_says_readiness_is_not_checked(self):
        ledger, lines, gaps = self.sweep(FakeBroker())
        self.assertEqual([], gaps)
        self.assertEqual(1, len(lines))
        self.assertIn(TARGET, lines[0])
        self.assertIn("c1", lines[0])
        self.assertIn("Readiness isn't graded yet", lines[0])
        # Never a readiness verdict: the word isn't in the line at all.
        self.assertIsNone(re.search(r"\bready\b", lines[0], re.IGNORECASE), lines[0])
        self.assertIn("pending for 1 cluster:", lines[0])
        self.assertIn(TARGET, ledger[watch.TARGETS_KEY])

    def test_the_next_day_says_nothing_and_a_complete_table_retires(self):
        ledger, _, _ = self.sweep(FakeBroker())
        self.now = self.now.replace(day=21)
        _, lines, _ = self.sweep(FakeBroker(), ledger)
        self.assertEqual([], lines)
        caught_up = FakeBroker(answers={PROJECT: versions_answer(clusters=(CURRENT,))})
        _, lines, _ = self.sweep(caught_up, ledger)
        self.assertEqual([watch.RETIRED_LINE.format(version=TARGET)], lines)

    def test_not_checked_projects_and_a_member_gap_are_named_as_gaps(self):
        roster = {"projects": [PROJECT], "notChecked": [{"project": "123456789", "reason": "a project number"}],
                  "membersNotRead": "the resolved scope's state is not ok"}
        _, lines, gaps = self.sweep(FakeBroker(roster=roster))
        self.assertTrue(any("123456789" in g for g in gaps))
        self.assertTrue(any("scope members" in g for g in gaps))
        self.assertTrue(any("declared scope wasn't listed" in line for line in lines))

    def test_a_member_gap_is_said_once_while_it_stands(self):
        roster = {"projects": [PROJECT], "notChecked": [], "membersNotRead": "no resolved scope"}
        ledger, lines, _ = self.sweep(FakeBroker(roster=roster))
        self.assertEqual(1, sum("declared scope wasn't listed" in line for line in lines))
        self.now = self.now.replace(day=21)
        _, lines, gaps = self.sweep(FakeBroker(roster=roster), ledger)
        self.assertEqual(0, sum("declared scope wasn't listed" in line for line in lines))
        self.assertTrue(any("scope members" in g for g in gaps), "still a gap in the store")

    def test_a_member_gap_carries_the_members_pending_clusters_forward(self):
        # A scope member the broker couldn't list is outside the table, as an
        # unresolved scope is on the Hermes path: its clusters stay pending.
        member = "proj-m"
        answers = {PROJECT: versions_answer(clusters=(CURRENT,)), member: dict(versions_answer(clusters=(dict(CLUSTER, name="m1"),)), project=member)}
        ledger, _, _ = self.sweep(FakeBroker(roster={"projects": [PROJECT, member], "notChecked": [], "membersNotRead": None}, answers=answers))
        self.assertEqual([f"{member}/us-east4/m1"], ledger[watch.TARGETS_KEY][TARGET]["pending"])
        # On the refresh day, with the member unlisted, the version is still said, with its cluster.
        self.now = self.now + timedelta(days=watch.refresh_days() + 1)
        gap = {"projects": [PROJECT], "notChecked": [], "membersNotRead": "no resolved scope"}
        _, lines, _ = self.sweep(FakeBroker(roster=gap, answers=answers), ledger)
        self.assertEqual([f"{member}/us-east4/m1"], ledger[watch.TARGETS_KEY][TARGET]["pending"])
        self.assertEqual(1, sum(TARGET in line and "m1" in line for line in lines), lines)

    def test_a_project_that_failed_keeps_its_clusters_and_is_a_partial_line_once(self):
        other = "proj-b"
        roster = {"projects": [PROJECT, other], "notChecked": [], "membersNotRead": None}
        answers = {PROJECT: versions_answer(), other: versions_answer(clusters=(CURRENT,))}
        ledger, _, _ = self.sweep(FakeBroker(roster=roster, answers=answers))
        self.assertIn(TARGET, ledger[watch.TARGETS_KEY])
        failing = FakeBroker(roster=roster, answers=answers, fail={PROJECT: "the broker answered HTTP 502"})
        self.now = self.now.replace(day=21)
        _, lines, gaps = self.sweep(failing, ledger)
        self.assertIn(TARGET, ledger[watch.TARGETS_KEY], "the unread project's clusters are carried forward")
        self.assertEqual(1, sum("couldn't read part of the fleet" in line for line in lines))
        self.assertTrue(any(PROJECT in g for g in gaps))
        self.now = self.now.replace(day=22)
        _, lines, _ = self.sweep(failing, ledger)
        self.assertEqual(0, sum("couldn't read part of the fleet" in line for line in lines), "said once")

    def test_every_project_failing_fails_the_sweep(self):
        with self.assertRaises(Exception):
            self.sweep(FakeBroker(fail={PROJECT: "the broker answered HTTP 502"}))


class TheScriptRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            watch.SCRIPT_MODE_ENV: str(Path(self.tmp.name) / "task-token"),
            watch.BROKER_URL_ENV: "http://broker.invalid:8080",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = FakeStore()
        self.task = "task-1"
        self.broker = FakeBroker()
        import gitops_workspace

        for target, name, value in (
            (report_status, "BrokerReportStore", lambda url, log=None: self.store),
            (report_status, "task_trigger_stream", lambda: STREAM),
            (report_status, "task_id_from_credential", lambda: self.task),
            (gitops_workspace, "report_publish_repository", lambda: REPO),
            (watch, "BrokerVersions", lambda url: self.broker),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_once(self, dry_run=False):
        self.store.task = self.task
        out, err = io.StringIO(), io.StringIO()
        code = watch.run_script(out=out, err=err, dry_run=dry_run)
        return code, out.getvalue().strip(), err.getvalue()

    def test_a_run_posts_the_due_version_and_keeps_its_ledger_in_the_store(self):
        code, out, _ = self.run_once()
        self.assertEqual(0, code)
        self.assertIn("Readiness isn't graded yet", out)
        record = self.store.records[report_status.STATE_RECORD_PREFIX + self.task]
        self.assertIn(TARGET, json.loads(record)[watch.TARGETS_KEY])
        latest = json.loads(self.store.latest)
        self.assertEqual((report_status.OK_OUTCOME, False, False), (latest[report_status.OUTCOME_KEY], latest["partial"], latest["silent_ok"]))

    def test_a_canary_stream_is_marked_shadow_and_a_live_one_is_not(self):
        self.run_once()
        self.assertIs(True, json.loads(self.store.latest).get(report_status.SHADOW_KEY))
        self.assertNotIn(report_status.SHADOW_KEY, json.loads(watch.script_envelope("upgrade-readiness-watch", REPO, "r", [], [], datetime.now(timezone.utc), None)))

    def test_the_ring_entry_is_named_for_the_runs_finished_at(self):
        # A ring entry named after finished_at reads as a later run whose latest
        # failed to write (report_status._newer_ring_entry).
        with mock.patch.object(watch, "now_utc", side_effect=[datetime(2026, 12, 24, 10, 40, 0, tzinfo=timezone.utc),
                                                               datetime(2026, 12, 24, 10, 40, 9, tzinfo=timezone.utc)] * 3):
            self.run_once()
        finished = json.loads(self.store.latest)["finished_at"]
        stamp = datetime.fromisoformat(finished).strftime(report_status.RUN_STAMP_FORMAT) + ".json"
        self.assertEqual([stamp], sorted(self.store.ring))

    def test_a_409_with_no_record_of_this_run_is_a_store_failure_not_a_claimed_run(self):
        def refuses(prefix, audit_id, repo, run, data):
            raise report_status.ReportStoreError("the store path is a symlink", 409)

        with mock.patch.object(self.store, "write_run_record", refuses):
            code, out, _ = self.run_once()
        self.assertEqual(1, code)
        self.assertEqual("", out)

    def test_the_next_run_reads_the_ledger_back_and_is_silent(self):
        self.run_once()
        self.task = "task-2"
        code, out, _ = self.run_once()
        self.assertEqual((0, watch.SILENT_MARKER), (code, out))
        self.assertTrue(json.loads(self.store.latest)["silent_ok"])

    def test_a_retried_attempt_of_a_claimed_run_says_nothing(self):
        self.run_once()
        self.broker = FakeBroker(answers={PROJECT: versions_answer(clusters=(CURRENT,))})
        code, out, _ = self.run_once()
        self.assertEqual((0, watch.SILENT_MARKER), (code, out))

    def test_a_dry_run_writes_nothing(self):
        code, out, _ = self.run_once(dry_run=True)
        self.assertEqual(0, code)
        self.assertIn("Readiness isn't graded yet", out)
        self.assertEqual([], self.store.writes)

    def test_a_roster_the_broker_will_not_give_is_a_failed_run(self):
        self.broker = FakeBroker(fail={"projects": "the broker answered HTTP 403"})
        code, out, _ = self.run_once()
        self.assertEqual(0, code)
        self.assertIn("didn't run today", out)
        latest = json.loads(self.store.latest)
        self.assertEqual(report_status.FAILED_OUTCOME, latest[report_status.OUTCOME_KEY])

    def test_a_failure_is_said_once_and_its_recovery_said(self):
        self.broker = FakeBroker(fail={"projects": "the broker answered HTTP 502"})
        self.assertIn("didn't run today", self.run_once()[1])
        self.task = "task-2"
        self.assertEqual(watch.SILENT_MARKER, self.run_once()[1], "a standing failure is said once")
        self.task = "task-3"
        self.broker = FakeBroker()
        out = self.run_once()[1]
        self.assertTrue(out.startswith(watch.RECOVERED_LINE), out)
        self.assertIn("Readiness isn't graded yet", out)

    def test_a_failed_sweep_saves_the_ledger_as_it_was_loaded(self):
        self.run_once()
        before = json.loads(self.store.records[report_status.STATE_RECORD_PREFIX + self.task])
        self.task = "task-2"
        with mock.patch.object(watch, "decide", side_effect=RuntimeError("after the table")):
            self.run_once()
        after = json.loads(self.store.records[report_status.STATE_RECORD_PREFIX + self.task])
        for key in (watch.TARGETS_KEY, watch.TABLE_RUNS_KEY, watch.LAST_TICK_KEY):
            self.assertEqual(before.get(key), after.get(key), key)

    def test_no_broker_url_or_no_run_identity_does_not_start(self):
        with mock.patch.dict(os.environ, {watch.BROKER_URL_ENV: ""}):
            self.assertEqual(2, self.run_once()[0])
        with mock.patch.object(report_status, "task_id_from_credential", lambda: ""):
            self.assertEqual(2, self.run_once()[0])
        self.assertEqual([], self.store.writes)

    def test_main_runs_script_mode_when_the_worker_hands_a_credential(self):
        with mock.patch.object(watch, "run_script", return_value=0) as ran, \
                mock.patch.object(watch, "tick", side_effect=AssertionError("the Hermes tick ran")):
            self.assertEqual(0, watch.main([]))
        ran.assert_called_once_with(dry_run=False)

    def test_script_mode_ignores_the_dry_run_parameter(self):
        # A canary row passes dry_run=true, and its only writes are its own report-store
        # stream; read as a dry run, it would write no ledger and store no report.
        for value in ("true", "1", "on"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {watch.DRY_RUN_PARAMETER: value}), \
                    mock.patch.object(watch, "run_script", return_value=0) as ran, \
                    mock.patch.object(watch, "tick", side_effect=AssertionError("the Hermes tick ran")):
                self.assertEqual(0, watch.main([]))
                ran.assert_called_once_with(dry_run=False)


if __name__ == "__main__":
    unittest.main()
