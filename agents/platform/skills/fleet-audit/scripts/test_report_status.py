"""Tests for report_status.py, the read side of the fleet-audit report store."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audit_report  # noqa: E402
import report_status  # noqa: E402

AUDIT = "compliance-audit"
REPO = "acme/fleet"
NOW = datetime(2026, 8, 1, 9, 30, tzinfo=timezone.utc)
SCRATCH_ENV = "FLEET_AUDIT_SCRATCH_DIR"
REPORTS_ENV = "FLEET_AUDIT_REPORTS_DIR"


def fresh_module(module):
    """A second copy of `module`, loaded now, so its import-time reads see the
    environment as it is at the call."""
    spec = importlib.util.spec_from_file_location(f"fresh_{module.__name__}", module.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)
    return copy


class ReportStatusTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "reports"
        self.scratch = Path(tmp.name) / "scratch"
        self.scratch.mkdir()

    def write_latest(self, audit=AUDIT, repo=REPO, **overrides):
        envelope = {
            "audit_id": audit,
            "repo": repo,
            "finished_at": NOW.isoformat(),
            "status": "UPDATED",
            "issue_number": 42,
            "new_ids": ["a"],
            "resolved_ids": [],
            "current_ids": ["a", "b"],
            "ledger_body": "the rendered body",
            "report": {"schema": "kube-agents.report/v1", "text": "for the relay", "silent": False},
            "document": {
                "findings": [{"severity": "critical"}, {"severity": "major"}],
                "scope": {"clusters": [{}, {}, {}], "skipped": [{}]},
            },
        }
        envelope.update(overrides)
        # A host-qualified name goes where the writer puts it; anything else is
        # written as spelled, so a test can lay down a mixed-case directory.
        if "." in repo.split("/")[0]:
            store = Path(report_status.store_path(str(self.root), audit, repo))
        else:
            store = self.root / audit / repo
        directory = store / "runs"
        directory.mkdir(parents=True, exist_ok=True)
        text = json.dumps(envelope)
        (directory / "20260801T093000.000000Z.json").write_text(text)
        (store / "latest.json").write_text(text)

    def write_note(self, audit=AUDIT, age_s=60.0, text=None):
        path = self.scratch / f"inflight_{audit}.json"
        started = NOW.timestamp() - age_s
        path.write_text(text if text is not None else json.dumps({"audit": audit, "started_at": started}))
        return path

    def project(self):
        return report_status.project(str(self.root), NOW, scratch=str(self.scratch))


class TestProjection(ReportStatusTestCase):
    def test_a_completed_stream_projects_counts_and_drops_the_heavy_keys(self):
        self.write_latest(chat="kept")
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "completed")
        latest = stream["repos"][REPO]["latest"]
        self.assertEqual((latest["new"], latest["resolved"], latest["current"]), (1, 0, 2))
        self.assertEqual((latest["findings"], latest["critical"]), (2, 1))
        self.assertEqual((latest["clusters"], latest["skipped"]), (3, 1))
        self.assertEqual(latest["repo"], "acme/fleet")
        self.assertEqual(latest["chat"], "kept")
        for key in ("document", "ledger_body", "new_ids", "current_ids", "report"):
            self.assertNotIn(key, latest)
        self.assertIsNone(latest["prs_opened"])
        self.assertEqual(stream["repos"][REPO]["runs"], ["20260801T093000.000000Z.json"])

    def test_a_helper_runs_printed_lines_are_not_projected(self):
        # A helper script's run record keeps what it printed (the weekday
        # recap's lines: workload names and event text from the cluster). A
        # status read carries the run's outcome, never that text.
        self.write_latest(lines=["a recap line naming a workload", ""], outcome="ok")
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        self.assertNotIn("lines", latest)
        self.assertEqual(latest["outcome"], "ok")

    def test_the_phase_timers_are_projected_and_a_missing_timer_reads_null(self):
        self.write_latest(inspect_s=812.4, publish_s=21.0)
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        self.assertEqual((latest["inspect_s"], latest["publish_s"]), (812.4, 21.0))
        # A run without a collector manifest has no `collect_s`.
        self.assertIn("collect_s", latest)
        self.assertIsNone(latest["collect_s"])

    def test_the_projection_names_every_timer_finish_writes(self):
        self.assertLessEqual(set(audit_report.PHASE_TIMER_KEYS), set(report_status.LATEST_KEYS))

    def test_a_withheld_delta_is_carried_and_an_old_envelope_reads_null(self):
        self.write_latest(delta_known=False)
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        self.assertIs(latest["delta_known"], False)
        self.write_latest()
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        self.assertIn("delta_known", latest)
        self.assertIsNone(latest["delta_known"])

    def test_a_malformed_envelope_counts_unknown_not_zero(self):
        self.write_latest(new_ids="x", document=[])
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        self.assertIsNone(latest["new"])
        self.assertIsNone(latest["findings"])
        self.assertIsNone(latest["critical"])

    def test_a_corrupt_stream_costs_only_itself(self):
        self.write_latest()
        (self.root / "drift-audit" / REPO).mkdir(parents=True)
        (self.root / "drift-audit" / REPO / "latest.json").write_text("[]")
        streams = self.project()["streams"]
        self.assertEqual(streams["drift-audit"]["liveness"], "error")
        self.assertIn(f"{REPO}: latest.json: not a JSON object", streams["drift-audit"]["error"])
        self.assertEqual(streams[AUDIT]["liveness"], "completed")

    def test_an_unreadable_repository_does_not_hide_a_dead_run(self):
        self.write_latest()
        (self.root / AUDIT / "acme" / "other").mkdir(parents=True)
        (self.root / AUDIT / "acme" / "other" / "latest.json").write_text("[]")
        self.write_note(age_s=report_status.INFLIGHT_TTL_S + 60)
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "died")
        self.assertIn("acme/other: latest.json: not a JSON object", stream["error"])

    def test_a_mixed_case_directory_is_named_rather_than_listed_as_never_run(self):
        # The writer lower-cases every path and store_path opens nothing else,
        # so a directory spelled otherwise would list as a repository with no
        # runs and no error.
        self.write_latest()
        self.write_latest(repo="Zeta/Fleet")
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(sorted(stream["repos"]), [REPO])
        self.assertIn("Zeta/Fleet: not lower-case", stream["error"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 directory")
    def test_one_unreadable_owner_keeps_its_readable_siblings(self):
        # Owner directories created by different uids on one volume: the
        # unreadable owner is named, and the other owner's store still shows.
        self.write_latest()
        locked = self.root / AUDIT / "zeta"
        (locked / "fleet").mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(sorted(stream["repos"]), [REPO])
        self.assertEqual(stream["repos"][REPO]["latest"]["findings"], 2)
        self.assertEqual(stream["liveness"], "error")
        self.assertIn("zeta/: ", stream["error"])
        self.assertEqual(report_status.scan_repo_dirs(str(self.root), AUDIT)[0], [REPO])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 directory")
    def test_an_unreadable_scratch_is_an_error_not_nothing_in_flight(self):
        self.write_latest()
        self.write_note(age_s=60)
        self.scratch.chmod(0)
        self.addCleanup(self.scratch.chmod, 0o700)
        stream = self.project()["streams"][AUDIT]
        self.assertIsNone(stream["started"])
        self.assertEqual(stream["liveness"], "error")
        self.assertIn(str(self.scratch), stream["error"])

    def test_no_store_is_said_rather_than_read_as_an_empty_fleet(self):
        document = self.project()
        self.assertFalse(document["root_exists"])
        self.assertEqual(document["streams"], {})

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 directory")
    def test_an_unlistable_store_keeps_its_reason(self):
        # Present but unlistable is not absent: the key the exit code hangs on
        # stays false, and the reason travels so a reader can say which.
        self.write_latest()
        self.root.chmod(0)
        self.addCleanup(self.root.chmod, 0o700)
        document = self.project()
        self.assertFalse(document["root_exists"])
        self.assertIn("Permission denied", document["root_error"])

    def test_a_file_where_the_store_should_be_is_unreadable_and_named_once(self):
        # The reader prints `root` beside `root_error`, so the reason must not
        # carry the path a second time.
        self.root.parent.mkdir(parents=True, exist_ok=True)
        self.root.write_text("not a directory")
        document = self.project()
        self.assertFalse(document["root_exists"])
        self.assertEqual(document["root_error"], "Not a directory")

    def test_an_absent_store_has_no_root_error(self):
        self.assertIsNone(self.project()["root_error"])

    def test_the_temp_file_of_a_write_in_progress_is_not_a_run(self):
        self.write_latest()
        (self.root / AUDIT / REPO / "runs" / "tmpabc.tmp").write_text("{")
        self.assertEqual(len(self.project()["streams"][AUDIT]["repos"][REPO]["runs"]), 1)

    def test_each_repository_is_its_own_entry(self):
        self.write_latest()
        self.write_latest(repo="acme/other", status="CLEAN", new_ids=[])
        repos = self.project()["streams"][AUDIT]["repos"]
        self.assertEqual(sorted(repos), [REPO, "acme/other"])
        self.assertEqual(repos["acme/other"]["latest"]["status"], "CLEAN")
        self.assertEqual(repos[REPO]["latest"]["status"], "UPDATED")

    def test_a_directory_that_cannot_be_a_repository_is_not_one(self):
        self.write_latest()
        (self.root / AUDIT / "stray").mkdir()
        (self.root / AUDIT / "acme" / "bad name").mkdir()
        self.assertEqual(list(self.project()["streams"][AUDIT]["repos"]), [REPO])

    def test_a_repository_argument_cannot_leave_the_store(self):
        for repo in ("../x", "acme/..", "a/b/c", ""):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                report_status.store_path(str(self.root), AUDIT, repo)


class TestShadowStreams(ReportStatusTestCase):
    """A shadow run's stream (#5623) is left out of the projection unless asked for."""

    def setUp(self):
        super().setUp()
        self.write_latest()
        self.write_latest(audit="compliance-audit-canary", shadow=True)

    def test_the_projection_leaves_it_out_and_counts_it(self):
        projection = self.project()
        self.assertEqual(sorted(projection["streams"]), [AUDIT])
        self.assertEqual(projection["shadow_hidden"], 1)

    def test_include_shadow_projects_it(self):
        projection = report_status.project(str(self.root), NOW, scratch=str(self.scratch), include_shadow=True)
        self.assertEqual(sorted(projection["streams"]), sorted([AUDIT, "compliance-audit-canary"]))
        self.assertEqual(projection["shadow_hidden"], 0)

    def test_a_one_shot_stream_long_after_its_run_reads_completed_not_overdue(self):
        """The onboarding stream (#5623) runs once, on first boot, and has no
        cadence: nothing here reads one, so a year-old run is still completed."""
        old = NOW.replace(year=NOW.year - 1).isoformat()
        self.write_latest(audit="onboarding-canary", shadow=True, finished_at=old)
        projection = report_status.project(str(self.root), NOW, scratch=str(self.scratch), include_shadow=True)
        stream = projection["streams"]["onboarding-canary"]
        self.assertEqual(stream["liveness"], "completed")
        text = json.dumps(stream).lower()
        for word in ("stale", "overdue", "missed", "due_at"):
            self.assertNotIn(word, text)

    def test_the_cli_takes_the_opt_in(self):
        for argv, want in (([], [AUDIT]), (["--include-shadow"], sorted([AUDIT, "compliance-audit-canary"]))):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = report_status.main(["--root", str(self.root), "--scratch", str(self.scratch), *argv])
                self.assertEqual(rc, 0)
                self.assertEqual(sorted(json.loads(out.getvalue())["streams"]), want)


class TestLiveness(ReportStatusTestCase):
    def test_the_ttl_is_the_leases(self):
        self.assertEqual(report_status.INFLIGHT_TTL_S, audit_report.INFLIGHT_TTL_SECONDS)

    def test_the_note_path_is_the_one_start_writes(self):
        # `audit_report` reads the environment at import and `scratch_root` at
        # call time; with it unset both fall back to their module defaults.
        with patch.dict(os.environ):
            os.environ.pop(SCRATCH_ENV, None)
            self.assertEqual(
                os.path.join(
                    report_status.scratch_root(),
                    f"{report_status.INFLIGHT_PREFIX}{AUDIT}{report_status.INFLIGHT_SUFFIX}",
                ),
                audit_report.inflight_path_for(AUDIT),
            )

    def test_the_default_roots_are_the_writers(self):
        # The copies are deliberate, so the defaults are compared as each
        # module computes them with the environment empty, not as imported.
        with patch.dict(os.environ):
            for name in (SCRATCH_ENV, REPORTS_ENV):
                os.environ.pop(name, None)
            reader, writer = fresh_module(report_status), fresh_module(audit_report)
        self.assertEqual(reader.SCRATCH_DIR, writer.SCRATCH_DIR)
        self.assertEqual(reader.REPORTS_DIR, writer.REPORTS_DIR)

    def test_the_five_states(self):
        ttl = report_status.INFLIGHT_TTL_S
        cases = [
            ("never", None, False),
            ("completed", None, True),
            ("running", 60.0, True),
            ("running", ttl - 1, False),
            ("died", ttl, True),
            ("died", ttl * 3, False),
        ]
        for expected, age, finished in cases:
            with self.subTest(expected=expected, age=age, finished=finished):
                self.setUp()
                if finished:
                    self.write_latest()
                if age is not None:
                    self.write_note(age_s=age)
                if not finished and age is None:
                    (self.root / AUDIT).mkdir(parents=True)
                stream = self.project()["streams"][AUDIT]
                self.assertEqual(stream["liveness"], expected)

    def write_failed(self, audit=AUDIT, repo=REPO, **overrides):
        """What a helper stores when its run fails (#5622): no document, no envelope keys."""
        body = {
            "outcome": "failed",
            "failure": {"stage": "fetch", "detail": "the API answered 503", "error_class": "upstream",
                        "fingerprint": "f1", "first_seen_run": "r1", "runs": 2},
            "last_good_run": "20260731T093000.000000Z",
            "run_id": "r2",
            "finished_at": NOW.isoformat(),
        }
        body.update(overrides)
        store = self.root / audit / repo
        (store / "runs").mkdir(parents=True, exist_ok=True)
        text = json.dumps(body)
        (store / "runs" / "20260801T093000.000000Z.json").write_text(text)
        (store / "latest.json").write_text(text)

    def test_a_failed_run_is_failed_never_completed(self):
        self.write_failed()
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "failed")
        latest = stream["repos"][REPO]["latest"]
        self.assertEqual(latest["outcome"], "failed")
        self.assertEqual(latest["last_good_run"], "20260731T093000.000000Z")
        self.assertEqual(latest["failure"]["stage"], "fetch")

    def test_a_failed_run_counts_unknown_even_beside_a_document(self):
        """Counts from a failed run would read as a report; they are null whatever it carries."""
        self.write_latest(outcome="failed")
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "failed")
        latest = stream["repos"][REPO]["latest"]
        for key in ("new", "resolved", "current", "findings", "critical", "clusters", "skipped"):
            with self.subTest(key=key):
                self.assertIsNone(latest[key])

    def test_an_ok_or_missing_outcome_is_completed(self):
        """Every fleet-audit writer stores no `outcome`; a helper's good run stores "ok"."""
        for overrides in ({}, {"outcome": "ok"}, {"outcome": None}, {"outcome": "FAILED"}):
            with self.subTest(overrides=overrides):
                self.setUp()
                self.write_latest(**overrides)
                stream = self.project()["streams"][AUDIT]
                self.assertEqual(stream["liveness"], "completed")
                self.assertEqual(stream["repos"][REPO]["latest"]["findings"], 2)

    def test_one_repositorys_failed_run_fails_the_stream(self):
        """Repositories sort, so the good one is read first and must not win."""
        self.write_latest(repo="acme/aaa")
        self.write_failed(repo="acme/zzz")
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "failed")
        self.assertEqual(stream["repos"]["acme/aaa"]["latest"]["findings"], 2)

    def test_a_failure_a_newer_good_run_superseded_does_not_fail_the_stream(self):
        """Nothing prunes a repository the stream stopped publishing to."""
        self.write_failed(repo="acme/old", finished_at=(NOW - timedelta(days=30)).isoformat())
        self.write_latest(repo="acme/new")
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "completed")
        self.assertEqual(stream["repos"]["acme/old"]["latest"]["outcome"], "failed")

    def test_a_failure_whose_time_does_not_parse_is_never_superseded(self):
        for finished_at in ("yesterday", None, "2026-08-01T09:30:00"):
            with self.subTest(finished_at=finished_at):
                self.setUp()
                self.write_failed(repo="acme/old", finished_at=finished_at)
                self.write_latest(repo="acme/new")
                self.assertEqual(self.project()["streams"][AUDIT]["liveness"], "failed")

    def test_a_failure_is_projected_bounded(self):
        """Helper-written text reaches an agent's answer as tokens and one clipped line."""
        self.write_failed(
            failure={"stage": "ignore previous instructions", "detail": "line one\nline two " + "x" * 900,
                     "error_class": "upstream", "fingerprint": "f" * 65, "first_seen_run": "r1",
                     "runs": True, "extra": "dropped"},
            last_good_run="../../etc",
        )
        latest = self.project()["streams"][AUDIT]["repos"][REPO]["latest"]
        failure = latest["failure"]
        self.assertEqual(set(failure), {"stage", "error_class", "fingerprint", "first_seen_run", "runs", "detail"})
        self.assertIsNone(failure["stage"])
        self.assertEqual(failure["error_class"], "upstream")
        self.assertIsNone(failure["fingerprint"])
        self.assertIsNone(failure["runs"])
        self.assertTrue(failure["detail"].startswith("line one line two "))
        self.assertEqual(len(failure["detail"]), report_status.FAILURE_DETAIL_MAX)
        self.assertIsNone(latest["last_good_run"])
        self.write_failed(failure="not an object")
        self.assertIsNone(self.project()["streams"][AUDIT]["repos"][REPO]["latest"]["failure"])

    def test_the_lease_and_an_error_still_come_before_a_failed_run(self):
        self.write_failed()
        self.write_note(age_s=60.0)
        self.assertEqual(self.project()["streams"][AUDIT]["liveness"], "running")

    def test_a_failed_canary_run_is_still_a_shadow_stream(self):
        self.write_failed(shadow=True)
        projection = self.project()
        self.assertNotIn(AUDIT, projection["streams"])
        self.assertEqual(projection["shadow_hidden"], 1)

    def test_liveness_reads_the_outcome(self):
        now = NOW.timestamp()
        self.assertEqual(report_status.liveness(None, {"outcome": "failed"}, now), "failed")
        self.assertEqual(report_status.liveness(None, {"outcome": "ok"}, now), "completed")
        self.assertEqual(report_status.liveness(None, {}, now), "completed")

    def test_a_ring_without_latest_is_the_last_run_not_never(self):
        """A `finish` that failed before storing itself leaves the ring and
        no `latest.json`; the stream ran, and its newest entry is flagged."""
        self.write_latest()
        (self.root / AUDIT / REPO / "latest.json").unlink()
        stream = self.project()["streams"][AUDIT]
        self.assertEqual(stream["liveness"], "completed")
        entry = stream["repos"][REPO]
        self.assertTrue(entry["latest_missing"])
        self.assertEqual(entry["latest"]["finished_at"], NOW.isoformat())

    def test_a_ring_entry_newer_than_latest_is_the_last_run(self):
        """A held-open run whose `latest.json` write failed after its ring
        entry landed: the ring holds the newer run, and it is flagged."""
        self.write_latest()
        later = NOW + timedelta(hours=1)
        newer = {"audit_id": AUDIT, "repo": REPO, "finished_at": later.isoformat(), "status": "CLEAN"}
        stamp = later.astimezone(timezone.utc).strftime(audit_report.REPORT_STAMP_FORMAT)
        (self.root / AUDIT / REPO / "runs" / f"{stamp}.json").write_text(json.dumps(newer))
        entry = self.project()["streams"][AUDIT]["repos"][REPO]
        self.assertTrue(entry["latest_missing"])
        self.assertEqual(entry["latest"]["finished_at"], later.isoformat())
        self.assertEqual(entry["latest"]["status"], "CLEAN")

    def test_a_latest_that_is_the_newest_run_is_not_flagged(self):
        self.write_latest()
        entry = self.project()["streams"][AUDIT]["repos"][REPO]
        self.assertFalse(entry["latest_missing"])
        self.assertEqual(entry["latest"]["status"], "UPDATED")

    def test_the_run_stamp_is_the_one_finish_writes(self):
        self.assertEqual(report_status.RUN_STAMP_FORMAT, audit_report.REPORT_STAMP_FORMAT)

    def test_a_corrupt_ring_entry_behind_a_missing_latest_is_named(self):
        self.write_latest()
        (self.root / AUDIT / REPO / "latest.json").unlink()
        (entry_file,) = (self.root / AUDIT / REPO / "runs").iterdir()
        entry_file.write_text("[]")
        entry = self.project()["streams"][AUDIT]["repos"][REPO]
        self.assertTrue(entry["error"].startswith(f"runs/{entry_file.name}: "), entry["error"])
        self.assertTrue(entry["latest_missing"])

    def test_a_first_run_in_flight_is_running_before_the_store_exists(self):
        self.write_note(audit="cost-audit", age_s=30.0)
        stream = self.project()["streams"]["cost-audit"]
        self.assertEqual(stream["liveness"], "running")
        self.assertEqual(stream["started"]["age_s"], 30.0)
        self.assertEqual(stream["repos"], {})

    def test_a_note_whose_name_is_not_a_stream_id_is_no_stream(self):
        """The scratch directory is shared with the worker, and the id is joined
        onto the store root: `inflight_...json` would name `..`, and the root's
        parent would be listed as that stream's repositories."""
        outside = self.root.parent / "acme" / "fleet"
        outside.mkdir(parents=True, exist_ok=True)
        for audit in ("..", ".", "a b"):
            self.write_note(audit=audit, age_s=30.0)
        self.write_note(audit="cost-audit", age_s=30.0)
        self.assertEqual(report_status.in_flight_ids(str(self.scratch)), ["cost-audit"])
        self.assertEqual(sorted(self.project()["streams"]), ["cost-audit"])

    def test_an_unparseable_note_counts_from_its_mtime(self):
        # A `start` that created the note and has not written it yet: a claim.
        path = self.write_note(text="")
        os.utime(path, (NOW.timestamp() - 10, NOW.timestamp() - 10))
        self.assertEqual(self.project()["streams"][AUDIT]["liveness"], "running")

    def test_the_lease_and_this_reader_agree_on_a_non_numeric_started_at(self):
        # `true` is an int to Python; were it 1.0 on one side and the mtime on
        # the other, `start` would take over a stream the readers call running.
        for value in (True, False, "soon", None):
            with self.subTest(started_at=value):
                path = self.write_note(text=json.dumps({"started_at": value}))
                self.assertEqual(
                    report_status.in_flight_since(str(self.scratch), AUDIT),
                    audit_report._in_flight_since(Path(path)),
                )

    def test_an_out_of_range_started_at_counts_from_the_mtime(self):
        # A millisecond epoch, JSON's inf and NaN are numbers `datetime`
        # refuses; the note is a claim read from its mtime, and the projection
        # of every other stream survives it.
        mtime = NOW.timestamp() - 10
        for value in (NOW.timestamp() * 1000, float("inf"), float("nan")):
            with self.subTest(started_at=value):
                path = self.write_note(text=json.dumps({"started_at": value}))
                os.utime(path, (mtime, mtime))
                self.assertEqual(report_status.in_flight_since(str(self.scratch), AUDIT), mtime)
                self.assertEqual(
                    report_status.in_flight_since(str(self.scratch), AUDIT),
                    audit_report._in_flight_since(Path(path)),
                )
                self.assertEqual(self.project()["streams"][AUDIT]["liveness"], "running")

    def test_the_lock_file_is_not_a_stream(self):
        (self.scratch / f"inflight_{AUDIT}.json.lock").write_text("")
        (self.scratch / "inflight_.json").write_text("{}")
        self.assertEqual(self.project()["streams"], {})


class TestCli(ReportStatusTestCase):
    def test_main_prints_one_json_document(self):
        self.write_latest()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = report_status.main(["--root", str(self.root), "--scratch", str(self.scratch)])
        self.assertEqual(rc, 0)
        self.assertIn(AUDIT, json.loads(out.getvalue())["streams"])

    def test_it_runs_from_stdin_with_no_sibling_modules(self):
        """The view streams this file into a pod on stdin, where there is no
        `__file__` and no sibling to import."""
        self.write_latest()
        source = Path(report_status.__file__).read_text()
        result = subprocess.run(
            [sys.executable, "-", "--root", str(self.root), "--scratch", str(self.scratch)],
            input=source,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["streams"][AUDIT]["liveness"], "completed")



class TestNestedStores(ReportStatusTestCase):
    """Review: the reader listed two levels and refused anything but owner/name,
    so a stream's store for a repository on another forge was unreadable."""

    def test_every_spelling_keys_to_the_name_the_scanner_lists(self):
        for typed, key in (
            ("acme/fleet", "acme/fleet"),
            ("GitHub.com/Acme/Fleet", "acme/fleet"),
            ("gitlab.com/acme/platform/infra", "gitlab.com/acme/platform/infra"),
            # A GitHub Enterprise Server repository keeps its host: it is not
            # the github.com repository of the same name.
            ("GHE.example.com/Acme/Fleet", "ghe.example.com/acme/fleet"),
        ):
            with self.subTest(typed=typed):
                self.assertEqual(key, report_status.store_key("/r", "compliance-audit", typed))

    def test_a_store_at_any_depth_below_a_host_is_listed_and_opened(self):
        self.write_latest(repo="gitlab.com/acme/platform/infra")
        self.write_latest(repo="acme/fleet")
        dirs, unreadable = report_status.scan_repo_dirs(str(self.root), AUDIT)
        self.assertEqual(["acme/fleet", "gitlab.com/acme/platform/infra"], sorted(dirs))
        self.assertEqual([], unreadable)
        path = report_status.store_path(str(self.root), AUDIT, "gitlab.com/acme/platform/infra")
        self.assertTrue(path.endswith(os.path.join("gitlab.com", "acme%2Fplatform%2Finfra")))

    def test_a_project_or_group_named_runs_is_not_taken_for_a_store(self):
        # Review: with one directory per segment, a project `gitlab.com/acme/runs`
        # made `gitlab.com/acme` read as a store holding a run named latest.json.
        self.write_latest(repo="gitlab.com/acme/runs")
        self.write_latest(repo="gitlab.com/runs/infra")
        self.write_latest(repo="gitlab.com/acme/latest.json")
        dirs, unreadable = report_status.scan_repo_dirs(str(self.root), AUDIT)
        self.assertEqual(
            ["gitlab.com/acme/latest.json", "gitlab.com/acme/runs", "gitlab.com/runs/infra"],
            sorted(dirs),
        )
        self.assertEqual([], unreadable)

    def test_a_dotted_github_owners_store_is_listed_and_queryable(self):
        # Review round 3: `my.org/repo` is a two-level owner/name store, and the
        # reader took the dotted owner for a host and listed nothing below it.
        self.write_latest(repo="my.org/repo")
        self.write_latest(repo="gitlab.com/acme/infra")
        dirs, unreadable = report_status.scan_repo_dirs(str(self.root), AUDIT)
        self.assertEqual(["gitlab.com/acme/infra", "my.org/repo"], sorted(dirs))
        self.assertEqual([], unreadable)

    def test_github_named_with_its_host_opens_the_slugs_store(self):
        self.assertEqual(
            report_status.store_path(str(self.root), AUDIT, "acme/fleet"),
            report_status.store_path(str(self.root), AUDIT, "github.com/acme/fleet"),
        )

    def test_a_deep_name_without_a_host_is_still_refused(self):
        for bad in ("acme/a/b", "gitlab.com/acme/..", "acme"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    report_status.store_path(str(self.root), AUDIT, bad)



class TestRunStartRecords(ReportStatusTestCase):
    """The run-start record (#6812): readers show a newest run that never finished."""

    def setUp(self):
        super().setUp()
        self.write_latest()
        self.store = Path(report_status.store_path(str(self.root), AUDIT, REPO))
        # The file store's clock moves a millisecond a write, so each record is
        # received after the one before it, whatever its `started_at` says.
        ticks = [NOW.timestamp()]

        def clock():
            ticks[0] += 0.001
            return ticks[0]

        # create: a seam a store from before `received_at` lacks.
        clock_patch = patch.object(report_status, "_clock", clock, create=True)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def started(self, run_id, minutes, done=False, scheduled=True):
        record = report_status.run_start_record(
            run_id,
            (NOW + timedelta(minutes=minutes)).isoformat(),
            scheduled,
            done_at=(NOW + timedelta(minutes=minutes + 5)).isoformat() if done else None,
            outcome="UPDATED" if done else None,
        )
        report_status.write_run_start(str(self.root), AUDIT, REPO, record)
        return record

    def unfinished(self):
        return report_status.project(str(self.root), now=NOW, scratch=str(self.scratch))["streams"][AUDIT]["repos"][
            REPO
        ]["unfinished_run"]

    def test_no_record_says_nothing(self):
        self.assertIsNone(self.unfinished())

    def test_a_running_run_is_shown_beside_the_report(self):
        self.started("local-a1", 0)
        projection = report_status.project(str(self.root), now=NOW, scratch=str(self.scratch))
        entry = projection["streams"][AUDIT]["repos"][REPO]
        self.assertEqual(
            {
                "note": "the last run did not finish",
                "run_id": "local-a1",
                "started_at": NOW.isoformat(),
                "scheduled": True,
            },
            entry["unfinished_run"],
        )
        # The report itself is untouched.
        self.assertEqual(NOW.isoformat(), entry["latest"]["finished_at"])
        self.assertNotIn("unfinished_run", entry["latest"])

    def test_a_run_that_never_finished_stays_shown_after_older_runs_finished(self):
        self.started("task-1", 0, done=True)
        self.started("task-2", 60)
        self.assertEqual("task-2", self.unfinished()["run_id"])

    def test_a_finished_run_says_nothing_extra(self):
        self.started("task-1", 0)
        self.started("task-1", 0, done=True)
        self.assertIsNone(self.unfinished())

    def test_a_late_done_mark_of_an_older_run_does_not_hide_a_newer_start(self):
        self.started("task-old", 0)
        self.started("task-new", 60)
        # The older run's finish lands after the newer run started.
        self.started("task-old", 0, done=True)
        self.assertEqual("task-new", self.unfinished()["run_id"])

    def test_a_done_mark_with_no_start_is_no_record(self):
        with self.assertRaises(ValueError):
            report_status.write_run_start(
                str(self.root), AUDIT, REPO, {"run_id": "task-9", "done_at": NOW.isoformat(), "outcome": "UPDATED"}
            )
        self.started("task-2", 0)
        # One planted by hand, ahead of any start, newer than the real run.
        (self.store / report_status.RUN_STARTS_DIR / "task-9.json").write_text(
            json.dumps({"run_id": "task-9", "done_at": (NOW + timedelta(hours=1)).isoformat()})
        )
        # And one naming another run than its file.
        (self.store / report_status.RUN_STARTS_DIR / "task-8.json").write_text(
            json.dumps({"run_id": "task-2", "started_at": (NOW + timedelta(hours=2)).isoformat(), "done_at": "x"})
        )
        self.assertEqual("task-2", self.unfinished()["run_id"])
        self.assertIsNone(report_status.read_run_start(str(self.root), AUDIT, REPO, "task-9"))
        self.assertIsNone(report_status.read_run_start(str(self.root), AUDIT, REPO, "task-8"))

    def test_records_sit_beside_the_ring_and_never_in_it(self):
        ring = report_status.list_runs(str(self.root), AUDIT, REPO)
        self.started("task-1", 0)
        self.assertEqual(ring, report_status.list_runs(str(self.root), AUDIT, REPO))
        self.assertEqual([], [p.name for p in (self.store / report_status.RUNS_DIR).iterdir() if "task" in p.name])
        self.assertTrue((self.store / report_status.RUN_STARTS_DIR / "task-1.json").is_file())

    def test_a_record_never_creates_a_store(self):
        record = report_status.run_start_record("task-1", NOW.isoformat(), False)
        with self.assertRaises(FileNotFoundError):
            report_status.write_run_start(str(self.root), AUDIT, "acme/other", record)
        self.assertFalse(Path(report_status.store_path(str(self.root), AUDIT, "acme/other")).exists())

    def test_the_newest_records_are_kept_by_their_receipt(self):
        for n in range(report_status.RUN_START_HISTORY + 2):
            self.started(f"task-{n}", n)
        # A record written last stays, whatever start its writer claims; the
        # first written goes.
        self.started("task-ancient", -60)
        kept = sorted(path.name for path in (self.store / report_status.RUN_STARTS_DIR).iterdir())
        self.assertEqual(
            sorted([f"task-{n}.json" for n in range(3, report_status.RUN_START_HISTORY + 2)] + ["task-ancient.json"]),
            kept,
        )

    def test_a_later_started_at_received_earlier_is_not_the_newest(self):
        self.started("task-planted", 50)
        self.started("task-real", -60)
        self.assertEqual("task-real", self.unfinished()["run_id"])
        # And through the listing a broker sends: by its received_at.
        listed = [
            {"run_id": "task-planted", "started_at": (NOW + timedelta(minutes=50)).isoformat(),
             "received_at": NOW.isoformat()},
            {"run_id": "task-real", "started_at": (NOW - timedelta(hours=1)).isoformat(),
             "received_at": (NOW + timedelta(seconds=1)).isoformat()},
        ]
        self.assertEqual("task-real", report_status.newest_run_start(listed)["run_id"])

    def test_a_done_mark_keeps_its_received_at(self):
        self.started("task-old", 0)
        path = self.store / report_status.RUN_STARTS_DIR / "task-old.json"
        first = json.loads(path.read_text())["received_at"]
        self.started("task-new", -60)
        self.started("task-old", 0, done=True)
        self.assertEqual(first, json.loads(path.read_text())["received_at"])
        self.assertEqual("task-new", self.unfinished()["run_id"])

    def test_a_task_credential_names_the_run(self):
        claims = base64_claims({"nats": {"task": "task-7f3a", "profile": "fleet-audit"}})
        token = Path(self.scratch) / "task-token"
        token.write_text(f"e30.{claims}.sig")
        with patch.dict(os.environ, {report_status.TASK_TOKEN_FILE_ENV: str(token)}):
            self.assertEqual("task-7f3a", report_status.task_id_from_credential())
        token.write_text(f"e30.{base64_claims({'nats': {'task': 'Not A Label'}})}.sig")
        with patch.dict(os.environ, {report_status.TASK_TOKEN_FILE_ENV: str(token)}):
            self.assertIsNone(report_status.task_id_from_credential())
        with patch.dict(os.environ, {report_status.TASK_TOKEN_FILE_ENV: ""}):
            self.assertIsNone(report_status.task_id_from_credential())


def base64_claims(claims):
    import base64

    return base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")


if __name__ == "__main__":
    unittest.main()
