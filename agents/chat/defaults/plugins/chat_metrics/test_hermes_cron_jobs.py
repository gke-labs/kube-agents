"""Tests for the Hermes cron jobs gauge (hermes_cron_jobs.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chat_metrics import metrics  # noqa: E402
from chat_metrics.hermes_cron_jobs import (  # noqa: E402
    HERMES_CRON_JOBS_METRIC,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_YIELD_UNREADABLE,
    STATE_YIELDED,
    TICK_JOB_ID,
    HermesCronJobsGauge,
)

# The image's tools/cron_off_gate.py: its YieldList is what the gauge's reader returns.
_GATE_PATH = Path(__file__).resolve().parents[5] / "deploy" / "docker" / "patches" / "cron_off_gate.py"
_spec = importlib.util.spec_from_file_location("cron_off_gate_for_the_gauge", _GATE_PATH)
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate  # its dataclass looks its module up while it is defined
_spec.loader.exec_module(gate)
Listed = gate.YieldList


class HermesCronJobsGaugeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.listed = Listed("inactive")

    def store(self, home: Path, jobs) -> None:
        (home / "cron").mkdir(parents=True, exist_ok=True)
        (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")

    def gauge(self) -> HermesCronJobsGauge:
        roster = self.root / "image-roster.json"
        roster.write_text(json.dumps({"jobs": [{"id": "retired", "enabled": False}, {"id": "compliance-audit"}]}), encoding="utf-8")
        return HermesCronJobsGauge(root=lambda: self.root, yield_list=lambda: self.listed, image_rosters=(roster,))

    def test_counts_every_roster_and_profile_and_leaves_out_the_tick(self):
        self.store(self.root, [{"id": TICK_JOB_ID}, {"id": "oobe"}, {"id": "retired", "enabled": False}])
        self.store(self.root / "profiles" / "platform", [{"id": "compliance-audit"}, {"id": "stall-watch"}])
        self.store(self.root / "profiles" / "alice", [{"id": "my-nightly-report"}])
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 4, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_a_listed_job_is_yielded_whether_or_not_the_mark_turned_it_off(self):
        self.store(self.root / "profiles" / "platform", [
            {"id": "compliance-audit"},
            {"id": "stall-watch", "enabled": False, "disabled_by": "kube-agents-hermes-cron"},
            {"id": "leeway-watch"},
        ])
        self.listed = Listed("ok", frozenset({"compliance-audit", "stall-watch"}))
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 2, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_an_unreadable_yield_list_is_flagged_and_yields_nothing(self):
        self.store(self.root, [{"id": "oobe"}])
        self.listed = Listed("unreadable", frozenset({"oobe"}))
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 1})

    def test_a_store_that_cannot_be_read_leaves_the_counts_out(self):
        self.store(self.root, [{"id": "oobe"}])
        bad = self.root / "profiles" / "alice" / "cron"
        bad.mkdir(parents=True)
        (bad / "jobs.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.gauge().counts(), {STATE_YIELD_UNREADABLE: 0})

    def test_a_fifo_or_symlink_at_a_stores_name_is_unreadable_without_blocking(self):
        import os

        self.store(self.root, [{"id": "oobe"}])
        alice = self.root / "profiles" / "alice" / "cron"
        alice.mkdir(parents=True)
        os.mkfifo(alice / "jobs.json")
        self.assertEqual(self.gauge().counts(), {STATE_YIELD_UNREADABLE: 0})
        (alice / "jobs.json").unlink()
        (alice / "jobs.json").symlink_to(self.root / "cron" / "jobs.json")
        self.assertEqual(self.gauge().counts(), {STATE_YIELD_UNREADABLE: 0})

    def test_no_stores_count_zero(self):
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 0, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_a_bare_list_store_and_junk_entries(self):
        (self.root / "cron").mkdir()
        (self.root / "cron" / "jobs.json").write_text(json.dumps([{"id": "a"}, "junk", {"id": 3}, {"name": "x"}]), encoding="utf-8")
        self.assertEqual(self.gauge().counts()[STATE_RUNNING], 1)

    def test_a_failing_reader_counts_as_no_list(self):
        self.store(self.root, [{"id": "oobe"}])

        def boom():
            raise RuntimeError("no")

        gauge = HermesCronJobsGauge(root=lambda: self.root, yield_list=boom)
        self.assertEqual(gauge.counts(), {STATE_RUNNING: 1, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_a_persons_paused_jobs_count_as_paused_and_the_images_and_finished_ones_dont(self):
        self.store(self.root / "profiles" / "alice", [
            {"id": "paused-report", "enabled": False},
            {"id": "done-once", "enabled": False, "state": "completed"},
            {"id": "retired", "enabled": False},
        ])
        self.assertEqual(self.gauge().counts()[STATE_PAUSED], 1)

    def test_a_state_that_is_not_a_string_counts_as_paused_and_never_fails_the_scrape(self):
        self.store(self.root / "profiles" / "alice", [
            {"id": "edited", "enabled": False, "state": []},
            {"id": "edited-too", "enabled": False, "state": {"a": 1}},
        ])
        self.assertEqual(self.gauge().counts()[STATE_PAUSED], 2)

    def test_a_job_our_mark_turned_off_that_the_list_doesnt_mark_counts_as_running(self):
        marked = {"enabled": False, "disabled_by": "kube-agents-hermes-cron"}
        self.store(self.root / "profiles" / "platform", [{"id": "compliance-audit", **marked}, {"id": "stall-watch", **marked}])
        self.listed = Listed("ok", frozenset({"compliance-audit"}), frozenset({"compliance-audit"}))
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 1, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})
        self.listed = Listed("unreadable")
        self.assertEqual(self.gauge().counts()[STATE_RUNNING], 2)

    def test_the_mark_is_the_gates(self):
        import importlib.util

        from chat_metrics import hermes_cron_jobs

        path = Path(__file__).resolve().parents[5] / "deploy" / "docker" / "patches" / "cron_off_gate.py"
        spec = importlib.util.spec_from_file_location("cron_off_gate_mark_check", path)
        gate = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = gate
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(gate)
        self.assertEqual((hermes_cron_jobs.YIELD_MARK_FIELD, hermes_cron_jobs.YIELD_MARK_VALUE), (gate.MARK_FIELD, gate.MARK_VALUE))

    def test_the_real_gate_reader_is_read_the_way_this_gauge_reads_it(self):
        """The image's tools/cron_off_gate.py: the state name and attributes this gauge relies on."""
        import importlib.util

        path = Path(__file__).resolve().parents[5] / "deploy" / "docker" / "patches" / "cron_off_gate.py"
        spec = importlib.util.spec_from_file_location("cron_off_gate_under_test", path)
        gate = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = gate  # its dataclass looks its module up while it is defined
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(gate)
        self.assertEqual(gate.STATE_UNREADABLE, "unreadable")
        listed = gate.parse_yield_document(json.dumps({"yield": ["oobe"]}).encode())
        self.store(self.root, [{"id": "oobe"}, {"id": "stall-watch"}])
        self.listed = listed
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 1, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})
        self.listed = gate.parse_yield_document(b"{not json")
        self.assertEqual(self.gauge().counts()[STATE_YIELD_UNREADABLE], 1)

    def test_a_profile_scoped_yield_counts_as_yielded_only_in_its_profile(self):
        self.listed = gate.parse_yield_document(json.dumps({
            "version": 2, "yield": ["compliance-audit"], "mark": [],
            "profiles": {"alice": {"yield": ["report"], "mark": ["report"]}, "bob": {"yield": []}},
        }).encode())
        marked = {"enabled": False, "disabled_by": "kube-agents-hermes-cron"}
        self.store(self.root, [{"id": "report"}, {"id": "oobe"}])
        self.store(self.root / "profiles" / "platform", [{"id": "compliance-audit"}])
        self.store(self.root / "profiles" / "alice", [{"id": "report", **marked}, {"id": "compliance-audit"}])
        self.store(self.root / "profiles" / "bob", [{"id": "report"}, {"id": "other", **marked}])
        # yielded: platform's and alice's compliance-audit, alice's report. running:
        # the front door's report and oobe, bob's report, and bob's "other", whose
        # mark no list holds in bob's store.
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 4, STATE_YIELDED: 3, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_the_front_door_takes_no_profile_entries_whatever_its_directory_is_called(self):
        self.root = self.root / "alice"
        self.listed = gate.parse_yield_document(json.dumps({
            "version": 2, "profiles": {"alice": {"yield": ["report"]}}}).encode())
        self.store(self.root, [{"id": "report"}])
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_a_symlinked_profile_home_counts_under_its_target(self):
        self.listed = gate.parse_yield_document(json.dumps({
            "version": 2, "profiles": {"alice": {"yield": ["report"]}, "bob": {"yield": ["digest"]}}}).encode())
        self.store(self.root / "profiles" / "bob", [{"id": "digest"}])
        (self.root / "profiles" / "alice").symlink_to(self.root / "profiles" / "bob", target_is_directory=True)
        # alice -> bob's store: counted as bob's both times (digest yielded).
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 0, STATE_YIELDED: 2, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})
        (self.root / "profiles" / "alice").unlink()
        elsewhere = self.root / "elsewhere" / "alice"
        self.store(elsewhere, [{"id": "report"}])
        (self.root / "profiles" / "alice").symlink_to(elsewhere, target_is_directory=True)
        # alice -> outside profiles/: top-level ids alone, so its report runs.
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 1, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_the_profile_homes_are_where_the_gate_finds_profiles(self):
        from common import audit_sink

        self.assertEqual(audit_sink.PROFILES_DIR_NAME, gate.PROFILES_DIR)

    def test_a_mark_held_in_one_profile_counts_as_running_in_another(self):
        self.listed = gate.parse_yield_document(json.dumps({
            "version": 2, "profiles": {"alice": {"yield": ["report"], "mark": ["report"]}}}).encode())
        marked = {"id": "report", "enabled": False, "disabled_by": "kube-agents-hermes-cron"}
        self.store(self.root / "profiles" / "bob", [marked])
        self.assertEqual(self.gauge().counts(), {STATE_RUNNING: 1, STATE_YIELDED: 0, STATE_PAUSED: 0, STATE_YIELD_UNREADABLE: 0})

    def test_the_exposition_has_the_three_states_and_no_job_names(self):
        self.store(self.root / "profiles" / "alice", [{"id": "my-nightly-report"}, {"id": "compliance-audit"}])
        self.listed = Listed("ok", frozenset({"compliance-audit"}))
        exposition = metrics.ChatMetrics(hermes_cron=self.gauge()).render()
        lines = [line for line in exposition.splitlines() if line.startswith(HERMES_CRON_JOBS_METRIC)]
        self.assertEqual(lines, [
            f'{HERMES_CRON_JOBS_METRIC}{{state="paused"}} 0',
            f'{HERMES_CRON_JOBS_METRIC}{{state="running"}} 1',
            f'{HERMES_CRON_JOBS_METRIC}{{state="yield_unreadable"}} 0',
            f'{HERMES_CRON_JOBS_METRIC}{{state="yielded"}} 1',
        ])
        self.assertIn(f"# TYPE {HERMES_CRON_JOBS_METRIC} gauge", exposition)
        self.assertNotIn("my-nightly-report", exposition)
        self.assertNotIn("compliance-audit", exposition)


if __name__ == "__main__":
    unittest.main()
