"""Cross-run state on profile work (#7466): the carry record.

A profile worker empties its scratch after every task, so what a fleet audit
keeps there from one run to the next is lost: manifest_delta's scheduled
digest (the "fleet unchanged" gate) and patch_readiness's served order. A
scheduled run's `finish` now writes both as its own state record
(`state-<task>`, #5619), and the next run's `start` puts them back in
scratch.

Pinned here:
- the carry round-trips through the store into the files the steps read;
- only a published scheduled profile run of the stream writes it, never the
  retrospective's streams, the shell or an on-demand task;
- a record of another version, or none, reads as no carry.
"""

import json
import os
from datetime import datetime, timedelta, timezone
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import audit_report  # noqa: E402
import manifest_delta  # noqa: E402
import patch_readiness  # noqa: E402
import report_status  # noqa: E402
import upgrade_retrospective  # noqa: E402

AUDIT = "patch-readiness"
TASK = "task-0123abcd"
REPO = "acme/fleet"


class FakeStore:
    """The broker client's run-record surface, in memory."""

    def __init__(self, records=None):
        self.records = dict(records or {})  # (prefix, stream, run) -> bytes
        self.writes = []

    def read_run_record(self, prefix, audit_id, repo, run_id):
        return self.records.get((prefix, audit_id, run_id))

    def write_run_record(self, prefix, audit_id, repo, run_id, data):
        key = (prefix, audit_id, run_id)
        if key in self.records and self.records[key] != data:
            raise report_status.ReportStoreError("written once", 409)
        self.records[key] = data
        self.writes.append(key)


def carry_bytes(run, carry, version=report_status.CARRY_RECORD_VERSION):
    return (json.dumps({"version": version, "run_id": run, "carry": carry}) + "\n").encode()


class CarryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name)
        for patcher in (
            mock.patch.object(audit_report, "SCRATCH_DIR", str(self.scratch)),
            mock.patch.object(audit_report, "log", lambda *a, **k: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def on_profile(self, store, task=TASK, trigger=AUDIT):
        """This process is a profile task on the broker store, `current` the stream's current state record."""
        for patcher in (
            mock.patch.object(audit_report, "_report_store_client", lambda: store),
            mock.patch.object(report_status, "task_id_from_credential", lambda: task),
            mock.patch.object(report_status, "task_trigger_stream", lambda: trigger),
            mock.patch.object(audit_report, "shadow_store_repo", lambda audit_id: REPO),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def current(self, data, run="task-prev"):
        patcher = mock.patch.object(report_status, "current_run_record", lambda store, prefix, stream, repo: (run, data) if data is not None else None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def digest_record(self, digest="abc123"):
        return {manifest_delta.RECORD_AUDIT_KEY: AUDIT, manifest_delta.RECORD_DIGEST_KEY: digest}

    def last_run_path(self, project):
        return self.scratch / audit_report.READINESS_STATE_SUBDIR / project / audit_report.READINESS_LAST_RUN_FILE

    def published(self):
        return {"status": "ok", audit_report.RUN_SCHEDULED_KEY: True, "finished_at": "2026-12-09T11:59:00Z"}


class TestRestore(CarryCase):
    def test_start_puts_the_carry_back_where_the_steps_read_it(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(carry_bytes("task-prev", {
            report_status.CARRY_MANIFEST_DIGEST: self.digest_record(),
            report_status.CARRY_READINESS_LAST_RUN: {"proj-alpha": {"us-central1/a": "2026-12-02T10:00:00Z"}},
        }))
        audit_report._restore_carry(AUDIT)
        self.assertEqual("abc123", manifest_delta.read_record(AUDIT, self.scratch)[manifest_delta.RECORD_DIGEST_KEY])
        self.assertEqual({"us-central1/a": "2026-12-02T10:00:00Z"}, json.loads(self.last_run_path("proj-alpha").read_text()))

    def test_a_file_already_in_scratch_stands(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {"proj-alpha": {"x/y": "old"}}}))
        path = self.last_run_path("proj-alpha")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"x/y": "this-task"}))
        audit_report._restore_carry(AUDIT)
        self.assertEqual({"x/y": "this-task"}, json.loads(path.read_text()))

    def test_no_carry_another_version_or_a_bad_project_name_writes_nothing(self):
        store = FakeStore()
        self.on_profile(store)
        retrospective = carry_bytes("task-prev", {report_status.CARRY_MANIFEST_DIGEST: self.digest_record()}, version=upgrade_retrospective.STATE_RECORD_VERSION)
        for data in (None, retrospective, b"not json"):
            self.current(data)
            audit_report._restore_carry(AUDIT)
            self.assertIsNone(manifest_delta.read_record(AUDIT, self.scratch))
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {"../escape": {"a": "b"}}}))
        audit_report._restore_carry(AUDIT)
        self.assertFalse((self.scratch / audit_report.READINESS_STATE_SUBDIR).exists())

    def test_a_stream_whose_runs_published_without_carry_reads_as_a_first_run(self):
        # current_run_record raises for such a stream, for the retrospective's sake.
        def raises(*args):
            raise report_status.ReportStoreError("published runs saved no record")

        with mock.patch.object(report_status, "current_run_record", raises):
            self.assertEqual({}, report_status.read_carry(FakeStore(), AUDIT, REPO))

    def test_the_shell_and_an_on_demand_task_restore_nothing(self):
        with mock.patch.object(audit_report, "_report_store_client", lambda: None):
            self.assertIsNone(audit_report._carry_target(AUDIT))
        self.on_profile(FakeStore(), trigger=None)
        self.assertIsNone(audit_report._carry_target(AUDIT))


class TestSave(CarryCase):
    def test_finish_writes_the_scratch_pieces_once_as_its_state_record(self):
        store = FakeStore()
        self.on_profile(store)
        kept = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {"proj-beta": {"b/1": kept}}}))
        manifest_delta.digest_path_for(AUDIT, self.scratch).write_text(json.dumps(self.digest_record("new")))
        path = self.last_run_path("proj-alpha")
        path.parent.mkdir(parents=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(json.dumps({"a/1": now}))
        audit_report._save_carry(AUDIT, self.published())
        self.assertEqual([(report_status.STATE_RECORD_PREFIX, AUDIT, TASK)], store.writes)
        record = json.loads(store.records[store.writes[0]])
        self.assertEqual(report_status.CARRY_RECORD_VERSION, record["version"])
        self.assertEqual(TASK, record["run_id"])
        carry = record["carry"]
        self.assertEqual("new", carry[report_status.CARRY_MANIFEST_DIGEST][manifest_delta.RECORD_DIGEST_KEY])
        # This run's project, over the record's, and a project it did not serve carried forward.
        self.assertEqual({"proj-alpha": {"a/1": now}, "proj-beta": {"b/1": kept}}, carry[report_status.CARRY_READINESS_LAST_RUN])

    def test_a_removed_digest_is_removed_from_the_carry(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(carry_bytes("task-prev", {report_status.CARRY_MANIFEST_DIGEST: self.digest_record()}))
        audit_report._save_carry(AUDIT, self.published())
        record = json.loads(store.records[store.writes[0]])
        self.assertNotIn(report_status.CARRY_MANIFEST_DIGEST, record["carry"])

    def test_round_trip_into_the_next_run(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(None)
        manifest_delta.digest_path_for(AUDIT, self.scratch).write_text(json.dumps(self.digest_record("d1")))
        audit_report._save_carry(AUDIT, self.published())
        saved = store.records[store.writes[0]]
        # The next task: an empty scratch, the record just saved as current.
        for path in self.scratch.rglob("*"):
            if path.is_file():
                path.unlink()
        self.current(saved, run=TASK)
        audit_report._restore_carry(AUDIT)
        self.assertEqual("d1", manifest_delta.read_record(AUDIT, self.scratch)[manifest_delta.RECORD_DIGEST_KEY])

    def test_only_a_published_scheduled_run_writes_one(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(None)
        for stored in (None, {"status": "ok"}, {"status": "ok", audit_report.RUN_SCHEDULED_KEY: False}):
            audit_report._save_carry(AUDIT, stored)
        with mock.patch.object(audit_report, "is_diverted", lambda stored: True):
            audit_report._save_carry(AUDIT, self.published())
        self.assertEqual([], store.writes)

    def test_the_retrospective_and_its_canary_are_never_carry_streams(self):
        for trigger in ("upgrade-retrospective", "upgrade-retrospective-canary"):
            self.on_profile(FakeStore(), trigger=trigger)
            self.assertIsNone(audit_report._carry_target("upgrade-retrospective"))

    def test_a_canary_trigger_carries_nothing(self):
        # A canary is a shadow run: it neither restores nor records.
        self.on_profile(FakeStore(), trigger=AUDIT + "-canary")
        self.assertIsNone(audit_report._carry_target(AUDIT))

    def test_a_finish_again_in_the_same_task_does_not_write_again(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(carry_bytes(TASK, {report_status.CARRY_MANIFEST_DIGEST: self.digest_record("first")}), run=TASK)
        manifest_delta.digest_path_for(AUDIT, self.scratch).write_text(json.dumps(self.digest_record("second")))
        audit_report._save_carry(AUDIT, self.published())
        self.assertEqual([], store.writes)

    def test_an_outage_saves_nothing_rather_than_a_carry_with_projects_dropped(self):
        store = FakeStore()
        self.on_profile(store)

        def down(*args):
            raise report_status.ReportStoreUnavailable("the broker did not answer")

        path = self.last_run_path("proj-alpha")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"a/1": "2026-12-09T10:00:00Z"}))
        with mock.patch.object(report_status, "current_run_record", down):
            audit_report._save_carry(AUDIT, self.published())
            # The restore reads an outage as no carry and goes on.
            audit_report._restore_carry(AUDIT)
        self.assertEqual([], store.writes)

    def test_an_unreachable_carry_saves_nothing_and_says_so(self):
        # A carry an earlier run saved and none reachable (#10820): no write over
        # it with projects dropped, and a warning naming the stream.
        store = FakeStore()
        self.on_profile(store)
        logged = []

        def superseded(*args):
            raise report_status.SeedSuperseded(f"{AUDIT}: one of this stream's scheduled runs completed", 409)

        path = self.last_run_path("proj-alpha")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"a/1": "2026-12-09T10:00:00Z"}))
        with mock.patch.object(report_status, "current_run_record", superseded), \
                mock.patch.object(audit_report, "log", lambda message, *a, **k: logged.append(message)):
            audit_report._restore_carry(AUDIT)
            audit_report._save_carry(AUDIT, self.published())
        self.assertEqual([], store.writes)
        self.assertTrue(any(line.startswith("WARNING: ") and AUDIT in line and "saves none" in line for line in logged), logged)

    def test_a_project_not_served_for_sixty_days_is_dropped(self):
        store = FakeStore()
        self.on_profile(store)
        old = (datetime.now(timezone.utc) - timedelta(days=61)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = (datetime.now(timezone.utc) - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {
            "proj-gone": {"a/1": old}, "proj-kept": {"b/1": recent}, "example.com:legacy": {"c/1": recent}, "../escape": {"d/1": recent},
        }}))
        audit_report._save_carry(AUDIT, self.published())
        carry = json.loads(store.records[store.writes[0]])["carry"]
        self.assertEqual({"proj-kept": {"b/1": recent}, "example.com:legacy": {"c/1": recent}}, carry[report_status.CARRY_READINESS_LAST_RUN])

    def test_a_domain_scoped_project_is_restored(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {"example.com:legacy": {"c/1": "t"}}}))
        audit_report._restore_carry(AUDIT)
        self.assertEqual({"c/1": "t"}, json.loads(self.last_run_path("example.com:legacy").read_text()))

    def test_finish_uses_what_start_read_not_the_store_after_publishing(self):
        # After `finish` publishes, `latest` is this run's, and the store's
        # current record would take a slow path to reach the previous one.
        store = FakeStore()
        self.on_profile(store)
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.current(carry_bytes("task-prev", {report_status.CARRY_READINESS_LAST_RUN: {"proj-beta": {"b/1": recent}}}))
        audit_report._restore_carry(AUDIT)

        def unexpected(*args):
            raise AssertionError("finish read the store")

        with mock.patch.object(report_status, "current_run_record", unexpected):
            audit_report._save_carry(AUDIT, self.published())
            # A `finish` again in the same task: the record is written once.
            audit_report._save_carry(AUDIT, self.published())
        self.assertEqual(1, len(store.writes))
        carry = json.loads(store.records[store.writes[0]])["carry"]
        self.assertEqual({"proj-beta": {"b/1": recent}}, carry[report_status.CARRY_READINESS_LAST_RUN])

    def test_a_refused_write_never_fails_finish(self):
        store = FakeStore()
        self.on_profile(store)
        self.current(None)

        def refuse(*args):
            raise report_status.ReportStoreError("refused", 403)

        store.write_run_record = refuse
        audit_report._save_carry(AUDIT, self.published())

    def test_the_readiness_layout_matches_patch_readiness(self):
        self.assertEqual(patch_readiness.READINESS_STATE_SUBDIR, audit_report.READINESS_STATE_SUBDIR)
        self.assertEqual(patch_readiness.READINESS_LAST_RUN_FILE, audit_report.READINESS_LAST_RUN_FILE)


class TestPlacement(unittest.TestCase):
    def test_start_restores_after_recording_its_run(self):
        source = Path(audit_report.__file__).read_text(encoding="utf-8")
        body = source[source.index("def _start(args"):]
        self.assertLess(body.index("record_run_start("), body.index("_restore_carry("))


if __name__ == "__main__":
    unittest.main()
