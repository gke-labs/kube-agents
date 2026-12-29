"""Report-only runs of `audit_report.py` (#11071).

Run:
  python3 -m pytest agents/platform/skills/fleet-audit/scripts/test_audit_report_report_only.py -q

A live built-in fleet-audit row on a profile carries the task parameter
`report_only=true`, which the worker exports as PROFILE_TASK_REPORT_ONLY. Such
a run is live on the audit's own stream and writes the report store's envelope
and nothing else: no forge probe or clone, no ledger, no labels, no
remediation. A shadow run (PROFILE_TASK_DRY_RUN) wins over it. Fakes only: no
cluster, no forge, no broker.
"""

import json
import os
import sys
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audit_report  # noqa: E402
import test_audit_report as base  # noqa: E402

AUDIT = base.AUDIT
STORE_KEY = "acme/gitops"


def _forbidden(name):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a report-only run called {name}")

    return refuse


class TestReportOnlyRun(base.BaseTestCase):
    """A report-only run: the envelope on the audit's own stream under the install's store key, and nothing else."""

    def setUp(self):
        super().setUp()
        self.patch_attr("GITOPS_WORKSPACE", str(self.tmp_path / "gitops"))
        # Every git command and forge call lands here: a report-only run makes none.
        self.recorder = base.Recorder()
        self.patch_attr("run_cmd", self.recorder)
        no_remote = type(sys)("github_token_refresh")
        no_remote.get_current_git_repo = lambda cwd=None: None
        for patcher in (
            patch("gitops_workspace.get_managed_repos", return_value=[STORE_KEY]),
            patch("gitops_workspace._read_state_text", lambda key: STORE_KEY),
            patch("gitops_workspace.get_context_github_repo_entries", return_value=[]),
            patch.dict(sys.modules, {"github_token_refresh": no_remote}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # The forge path's entry points fail the test outright if reached.
        for name in (
            "resolve_reachable_repo",
            "finish_target",
            "ensure_workspace",
            "ensure_labels",
            "refresh_credentials",
            "_open_ledger",
            "_open_store_ledger",
            "find_existing_issue",
        ):
            self.patch_attr(name, _forbidden(name))
        self.discover = mock.MagicMock(
            name="discover_declarations",
            side_effect=lambda audit_id, repo, root, entries: (
                [],
                [f"{entry['repo']}@0123abc" for entry in entries],
                [],
            ),
        )
        self.patch_attr("discover_declarations", self.discover)
        env = patch.dict(os.environ, {audit_report.REPORT_ONLY_TASK_ENV: "true"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(audit_report.SHADOW_TASK_ENV, None)
        os.environ.pop(audit_report.SHADOW_TRIGGER_STREAM_ENV, None)

    def live_store(self, stream=AUDIT, repo=STORE_KEY):
        return Path(audit_report.reports_dir_for(stream, repo))

    def start(self, *extra):
        code = self.run_main(["start", "--audit", AUDIT, *extra])
        self.assertEqual(code, 0, self.err)
        return self.stdout_json()

    def finish(self, doc, scheduled=True, extra=()):
        self.start()
        path = audit_report.findings_path_for(AUDIT)
        Path(path).write_text(json.dumps(doc), encoding="utf-8")
        code = self.run_main(
            ["finish", "--audit", AUDIT, "--findings-file", path, *extra]
            + (["--scheduled"] if scheduled else [])
        )
        self.assertEqual(code, 0, self.err)
        return self.stdout_json()

    def latest(self):
        return json.loads((self.live_store() / "latest.json").read_text())

    def test_finish_stores_the_envelope_on_the_live_stream_and_asks_the_forge_nothing(self):
        out = self.finish(base.make_doc(findings=base.THREE_SEVERITIES))
        self.assertTrue(out[audit_report.REPORT_ONLY_KEY])
        self.assertEqual(out["status"], audit_report.NO_FORGE_STATUS)
        self.assertIsNone(out["issue_url"])
        self.assertEqual(out["no_forge"], audit_report.REPORT_ONLY_NOTE)
        self.assertEqual(out["prs_opened"], [])
        self.assertNotIn(audit_report.SHADOW_KEY, out)
        latest = self.latest()
        self.assertEqual(latest["audit_id"], AUDIT)
        self.assertEqual(latest["repo"], STORE_KEY)
        self.assertNotIn(audit_report.SHADOW_KEY, latest)
        # No shadow stream, no no-forge key, no git or forge call at all.
        self.assertFalse(self.live_store(AUDIT + audit_report.SHADOW_STREAM_SUFFIX).exists())
        self.assertFalse(self.live_store(repo=audit_report.NO_FORGE_REPO).exists())
        self.assertEqual(self.recorder.calls, [])

    def test_scheduled_quiet_is_silent_and_news_is_not(self):
        doc = base.make_doc(findings=base.THREE_SEVERITIES)
        first = self.finish(doc)
        self.assertFalse(first["silent_ok"])
        quiet = self.finish(doc)
        self.assertTrue(quiet["silent_ok"])
        self.assertTrue(self.latest()[audit_report.ENVELOPE_REPORT_KEY]["silent"])
        news = self.finish(base.make_doc(findings=base.THREE_SEVERITIES[1:]))
        self.assertFalse(news["silent_ok"])
        self.assertEqual(news["resolved"], 1)
        self.assertFalse(self.latest()[audit_report.ENVELOPE_REPORT_KEY]["silent"])
        self.assertEqual(self.recorder.calls, [])

    def test_an_unscheduled_run_is_never_silent(self):
        doc = base.make_doc(findings=base.THREE_SEVERITIES)
        self.finish(doc, scheduled=False)
        again = self.finish(doc, scheduled=False)
        self.assertFalse(again["silent_ok"])
        self.assertFalse(self.latest()[audit_report.ENVELOPE_REPORT_KEY]["silent"])

    def run_starts(self):
        directory = self.live_store() / audit_report._report_status().RUN_STARTS_DIR
        return {path.stem: json.loads(path.read_text()) for path in directory.glob("*.json")}

    def test_a_finish_the_store_does_not_keep_marks_the_start_record_unstored(self):
        # The in-flight note carries the run id from `start` to `finish`.
        self.patch_attr("claim_in_flight", self.real_claim_in_flight)
        # A first run creates the store, so the next `start` records its run there.
        self.finish(base.make_doc(findings=[]))
        before = set(self.run_starts())
        self.patch_attr("write_report", lambda *args, **kwargs: False)
        self.finish(base.make_doc(findings=[]))
        (run_id,) = set(self.run_starts()) - before
        record = self.run_starts()[run_id]
        # Marked where `start` wrote it, under the install's store key, though
        # no envelope names that key.
        self.assertIsInstance(record.get("done_at"), str)
        self.assertEqual(record.get("outcome"), "unstored")

    def test_an_unreadable_store_key_at_the_mark_logs_once_and_finish_succeeds(self):
        self.patch_attr("claim_in_flight", self.real_claim_in_flight)
        audit_report._RUN_START_LOGGED.clear()
        self.addCleanup(audit_report._RUN_START_LOGGED.clear)
        self.finish(base.make_doc(findings=[]))
        before = set(self.run_starts())
        # The store refuses the envelope, then the repository list can't be
        # read: only `_mark_finished` asks for the store key after the write.
        real_key = audit_report.shadow_store_repo
        refused = []

        def write_refused(*args, **kwargs):
            refused.append(True)
            return False

        def key(audit_id):
            if refused:
                raise RuntimeError("repository list unreadable")
            return real_key(audit_id)

        self.patch_attr("write_report", write_refused)
        self.patch_attr("shadow_store_repo", key)
        self.finish(base.make_doc(findings=[]))
        (run_id,) = set(self.run_starts()) - before
        self.assertNotIn("done_at", self.run_starts()[run_id])
        warnings = [line for line in self.err.splitlines() if "was not marked done" in line]
        self.assertEqual(len(warnings), 1, self.err)
        self.assertIn("repository list unreadable", warnings[0])

    def test_a_stored_finish_never_asks_for_the_store_key_at_the_mark(self):
        # The envelope names the key, so a repository list unreadable by then
        # costs nothing and logs nothing.
        self.patch_attr("claim_in_flight", self.real_claim_in_flight)
        audit_report._RUN_START_LOGGED.clear()
        self.addCleanup(audit_report._RUN_START_LOGGED.clear)
        self.finish(base.make_doc(findings=[]))
        before = set(self.run_starts())
        real_key, real_write = audit_report.shadow_store_repo, audit_report.write_report
        written = []

        def write(*args, **kwargs):
            written.append(True)
            return real_write(*args, **kwargs)

        def key(audit_id):
            if written:
                raise RuntimeError("repository list unreadable")
            return real_key(audit_id)

        self.patch_attr("write_report", write)
        self.patch_attr("shadow_store_repo", key)
        self.finish(base.make_doc(findings=[]))
        (run_id,) = set(self.run_starts()) - before
        self.assertIsInstance(self.run_starts()[run_id].get("done_at"), str)
        self.assertNotIn("was not marked done", self.err)

    def test_start_probes_and_clones_nothing(self):
        record = mock.MagicMock(name="record_run_start")
        self.patch_attr("record_run_start", record)
        out = self.start()
        self.assertTrue(out[audit_report.REPORT_ONLY_KEY])
        self.assertIsNone(out["repo"])
        self.assertEqual(out["mode"], audit_report.NO_FORGE_MODE)
        self.assertEqual(out["no_forge"], audit_report.REPORT_ONLY_NOTE)
        self.assertEqual(self.recorder.calls, [])
        run = audit_report.read_run_record(AUDIT)
        self.assertEqual(run["repo"], audit_report.NO_FORGE_REPO)
        self.assertIsNot(run.get(audit_report.RUN_RECORD_SHADOW_KEY), True)
        # Live on its own stream: the run-start record goes under the store key.
        record.assert_called_once()
        self.assertEqual(record.call_args.args[:2], (AUDIT, STORE_KEY))

    def test_a_scheduled_start_delegates_its_search_on_its_own_stream(self):
        delegated = mock.MagicMock(name="request_delegated_search", return_value=False)
        self.patch_attr("request_delegated_search", delegated)
        with patch.dict(os.environ, {audit_report.SHADOW_TRIGGER_STREAM_ENV: AUDIT}):
            self.start()
            self.assertEqual(audit_report.delegated_search_stream(AUDIT), AUDIT)
        delegated.assert_called_once_with(AUDIT)
        self.discover.assert_not_called()
        self.assertEqual(self.recorder.calls, [])

    def test_remediate_is_refused(self):
        self.start()
        path = audit_report.findings_path_for(AUDIT)
        Path(path).write_text(json.dumps(base.make_doc(findings=base.THREE_SEVERITIES)), encoding="utf-8")
        code = self.run_main(["remediate", "--audit", AUDIT, "--findings-file", path, "--finding", "x"])
        self.assertNotEqual(code, 0)
        self.assertIn(audit_report.REPORT_ONLY_TASK_ENV, self.err)
        self.assertEqual(self.recorder.calls, [])

    def test_store_only_and_repo_are_refused(self):
        self.assertNotEqual(self.run_main(["start", "--audit", AUDIT, audit_report.STORE_ONLY_FLAG]), 0)
        self.assertIn(audit_report.REPORT_ONLY_TASK_ENV, self.err)
        self.assertNotEqual(self.run_main(["start", "--audit", AUDIT, "--repo", STORE_KEY]), 0)
        self.assertIn(audit_report.REPORT_ONLY_TASK_ENV, self.err)
        self.assertFalse(self.live_store().exists())

    def test_only_an_explicit_true_is_report_only(self):
        for value in ("true", "TRUE", " 1 ", "yes", "on"):
            with self.subTest(value=value), patch.dict(os.environ, {audit_report.REPORT_ONLY_TASK_ENV: value}):
                self.assertTrue(audit_report.task_is_report_only())
        for value in ("", " ", "false", "0", "no", "off", "maybe", "truthy", "y"):
            with self.subTest(value=value), patch.dict(os.environ, {audit_report.REPORT_ONLY_TASK_ENV: value}):
                self.assertFalse(audit_report.task_is_report_only())
        os.environ.pop(audit_report.REPORT_ONLY_TASK_ENV)
        self.assertFalse(audit_report.task_is_report_only())

    def test_an_unknown_value_takes_the_normal_path(self):
        reached = mock.MagicMock(name="resolve_reachable_repo", side_effect=RuntimeError("normal path"))
        self.patch_attr("resolve_reachable_repo", reached)
        with patch.dict(os.environ, {audit_report.REPORT_ONLY_TASK_ENV: "maybe"}):
            self.assertNotEqual(self.run_main(["start", "--audit", AUDIT]), 0)
        reached.assert_called_once()

    def test_precheck_reads_the_live_stream_as_a_run_with_no_forge(self):
        doc = base.make_doc(findings=base.THREE_SEVERITIES)
        self.finish(doc)
        replay = mock.MagicMock(name="stored_document_replay_problem", return_value=None)
        self.patch_attr("stored_document_replay_problem", replay)
        pending = mock.MagicMock(name="pending_ledger_requests", return_value=([], None))
        self.patch_attr("pending_ledger_requests", pending)
        # The envelope comes from the live stream under the store key; the run
        # record, declarations and requests are a run with no forge's.
        document, source = audit_report.stored_scheduled_document(AUDIT, None)
        self.assertIsNotNone(document, source)
        self.assertEqual(replay.call_args.args[1:], (AUDIT, audit_report.NO_FORGE_REPO))
        pending.assert_called_once_with(AUDIT, audit_report.NO_FORGE_REPO)
        self.assertEqual(self.recorder.calls, [])

    def test_workspace_clones_nothing(self):
        self.start()
        self.assertEqual(self.run_main(["workspace", "--audit", AUDIT]), 0, self.err)
        self.assertIn("no GitOps repository", self.out)
        self.assertEqual(self.recorder.calls, [])


class TestShadowWinsOverReportOnly(base.BaseTestCase):
    """DRY_RUN and REPORT_ONLY both true: exactly today's shadow run."""

    def setUp(self):
        super().setUp()
        self.patch_attr("GITOPS_WORKSPACE", str(self.tmp_path / "gitops"))
        self.recorder = base.Recorder()
        self.patch_attr("run_cmd", self.recorder)
        no_remote = type(sys)("github_token_refresh")
        no_remote.get_current_git_repo = lambda cwd=None: None
        for patcher in (
            patch("gitops_workspace.get_managed_repos", return_value=[STORE_KEY]),
            patch("gitops_workspace._read_state_text", lambda key: STORE_KEY),
            patch("gitops_workspace.get_context_github_repo_entries", return_value=[]),
            patch.dict(sys.modules, {"github_token_refresh": no_remote}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.patch_attr(
            "discover_declarations",
            lambda audit_id, repo, root, entries: ([], [f"{entry['repo']}@0123abc" for entry in entries], []),
        )
        env = patch.dict(
            os.environ,
            {audit_report.SHADOW_TASK_ENV: "true", audit_report.REPORT_ONLY_TASK_ENV: "true"},
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(audit_report.SHADOW_TRIGGER_STREAM_ENV, None)

    def test_finish_without_store_only_is_refused(self):
        path = audit_report.findings_path_for(AUDIT)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(base.make_doc(findings=base.THREE_SEVERITIES)), encoding="utf-8")
        self.assertNotEqual(self.run_main(["start", "--audit", AUDIT]), 0)
        self.assertIn(audit_report.STORE_ONLY_FLAG, self.err)
        self.assertNotEqual(self.run_main(["finish", "--audit", AUDIT, "--findings-file", path]), 0)
        self.assertIn(audit_report.STORE_ONLY_FLAG, self.err)
        self.assertFalse(audit_report.run_report_only(AUDIT))
        self.assertFalse(Path(audit_report.reports_dir_for(AUDIT, STORE_KEY)).exists())

    def test_store_only_writes_the_shadow_stream(self):
        self.assertEqual(self.run_main(["start", "--audit", AUDIT, audit_report.STORE_ONLY_FLAG]), 0, self.err)
        path = audit_report.findings_path_for(AUDIT)
        Path(path).write_text(json.dumps(base.make_doc(findings=base.THREE_SEVERITIES)), encoding="utf-8")
        code = self.run_main(
            ["finish", "--audit", AUDIT, "--findings-file", path, "--scheduled", audit_report.STORE_ONLY_FLAG]
        )
        self.assertEqual(code, 0, self.err)
        out = self.stdout_json()
        self.assertTrue(out[audit_report.SHADOW_KEY])
        self.assertNotIn(audit_report.REPORT_ONLY_KEY, out)
        self.assertEqual(out[audit_report.SHADOW_STREAM_KEY], AUDIT + audit_report.SHADOW_STREAM_SUFFIX)
        shadow = Path(audit_report.reports_dir_for(AUDIT + audit_report.SHADOW_STREAM_SUFFIX, STORE_KEY))
        self.assertTrue((shadow / "latest.json").exists())
        self.assertFalse(Path(audit_report.reports_dir_for(AUDIT, STORE_KEY)).exists())

    def test_remediate_is_refused_as_a_shadow_run(self):
        path = audit_report.findings_path_for(AUDIT)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(base.make_doc(findings=base.THREE_SEVERITIES)), encoding="utf-8")
        self.assertNotEqual(self.run_main(["remediate", "--audit", AUDIT, "--findings-file", path, "--finding", "x"]), 0)
        self.assertIn("shadow run", self.err)

    def test_the_delegated_search_is_asked_on_the_shadow_stream(self):
        self.assertEqual(audit_report.delegated_search_stream(AUDIT), audit_report.shadow_stream(AUDIT))

    def test_a_shadow_record_wins_when_the_runtime_goes_silent(self):
        # A shadow start, then a finish whose runtime gives no shadow word but still says
        # report-only: the stream's record says shadow, so the finish is a shadow run's.
        self.assertEqual(self.run_main(["start", "--audit", AUDIT, audit_report.STORE_ONLY_FLAG]), 0, self.err)
        os.environ.pop(audit_report.SHADOW_TASK_ENV, None)
        self.assertFalse(audit_report.run_report_only(AUDIT))
        path = audit_report.findings_path_for(AUDIT)
        Path(path).write_text(json.dumps(base.make_doc(findings=base.THREE_SEVERITIES)), encoding="utf-8")
        self.assertNotEqual(self.run_main(["finish", "--audit", AUDIT, "--findings-file", path, "--scheduled"]), 0)
        self.assertIn(audit_report.STORE_ONLY_FLAG, self.err)
        self.assertFalse(Path(audit_report.reports_dir_for(AUDIT, STORE_KEY)).exists())
