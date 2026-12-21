"""Tests for the Hermes cron off-switch gate (cron_off_gate.py) and its applier.

The gate module is tested directly, with a stand-in for ``cron/jobs.py``'s
``_DueScan``. The applier is tested against the text of ``cron/jobs.py`` it
was derived from. ``verify_cron_off_gate.py`` drives the real scan and tick
against a real store in the image build.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cron_off_gate as gate
from apply_cron_off_gate import (
    BUILD_MARKER,
    CLAIM,
    CLAIM_PATCHED,
    IMPORT,
    IMPORT_PATCHED,
    RELATIVE,
    SCAN,
    SCAN_PATCHED,
    apply,
)
from cron_skip_ledger import SKIP_REASONS, SKIP_YIELDED

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
MARK = {"enabled": False, gate.MARK_FIELD: gate.MARK_VALUE}


class Scan:
    """Stands in for cron/jobs.py's _DueScan: raw records, now, needs_save."""

    def __init__(self, raw):
        self.raw_jobs = raw
        self.now = NOW
        self.needs_save = False

    def find(self, job_id):
        return next((j for j in self.raw_jobs if j.get("id") == job_id), None)


def recurring(job_id, minutes_late=1, **fields):
    return {"id": job_id, "schedule": {"kind": "interval", "minutes": 5},
            "next_run_at": (NOW - timedelta(minutes=minutes_late)).isoformat(), **fields}


def next_slot(job):
    return (NOW + timedelta(minutes=5)).isoformat()


def aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class GateFixture(unittest.TestCase):
    def setUp(self):
        gate._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "yield.json"
        self.env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.path)}

    def write(self, doc):
        text = doc if isinstance(doc, str) else json.dumps(doc)
        self.path.write_text(text, encoding="utf-8")
        # A new mtime, as the kubelet's swap gives, even within one clock tick.
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def scan(self, raw, env=None):
        """One due scan over ``raw``: (jobs the scan goes on to evaluate, recorded, scan)."""
        scan = Scan(raw)
        recorded = []
        evaluated = []
        for job in [dict(j) for j in raw]:
            if not gate.scan_job(job, scan, next_slot, aware, recorded.append, env if env is not None else self.env):
                evaluated.append(job)
        return evaluated, recorded, scan


class ListTest(GateFixture):
    def test_without_the_switch_or_a_file_nothing_yields(self):
        self.write({"yield": ["a"]})
        for env in ({}, {gate.SWITCH_ENV: "on", gate.YIELD_FILE_ENV: str(self.path)}, {gate.SWITCH_ENV: gate.SWITCH_OFF}):
            with self.subTest(env=env):
                self.assertEqual(gate.read_yield_list(env).state, gate.STATE_INACTIVE)
                evaluated, recorded, _ = self.scan([recurring("a")], env)
                self.assertEqual(([j["id"] for j in evaluated], recorded), (["a"], []))

    def test_a_missing_file_is_silent(self):
        with self.assertNoLogs(gate.logger, logging.WARNING):
            self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_MISSING)

    def test_an_unreadable_file_yields_nothing_and_warns_once(self):
        for bad in ("{not json", json.dumps(["a"]), json.dumps({"yield": "a"}), json.dumps({"yield": [1]}),
                    json.dumps({"yield": ["a"], "mark": "a"}), json.dumps({"yield": [""]}),
                    json.dumps({"yield": ["x" * (gate.MAX_ID_LEN + 1)]}),
                    json.dumps({"yield": [f"j{i}" for i in range(gate.MAX_IDS + 1)]}),
                    json.dumps({"version": 3, "yield": ["a"]}),
                    json.dumps({"version": 1, "yield": ["a"], "profiles": {}}),
                    json.dumps({"yield": ["a"], "profiles": {"alice": {"yield": ["x"]}}}),
                    json.dumps({"version": True, "yield": ["a"]}), json.dumps({"version": 1.0, "yield": ["a"]}),
                    json.dumps({"version": 2.0, "yield": ["a"], "profiles": {}}),
                    json.dumps({"yield": ["a"], "yield_by_profile": {"alice": ["x"]}})):
            with self.subTest(bad=bad[:50]):
                gate._reset_for_tests()
                self.write(bad)
                with self.assertLogs(gate.logger, logging.WARNING) as logs:
                    self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)
                    self.write(bad + " ")  # a second change: still one warning per process
                    self.assertEqual(self.scan([recurring("a")])[0][0]["id"], "a")
                self.assertEqual(len([r for r in logs.records if r.levelno == logging.WARNING]), 1)

    def test_version_one_reads_as_the_unversioned_list(self):
        self.write({"version": 1, "yield": ["a"], "mark": ["a"]})
        listed = gate.read_yield_list(self.env)
        self.assertEqual((listed.state, listed.yield_ids, listed.mark_ids), (gate.STATE_OK, frozenset({"a"}), frozenset({"a"})))

    def test_sweeps_are_read_and_validated(self):
        self.write({"yield": ["a"], "sweeps": {"github-repo-watcher": ["memory_dream", "repo_memory"]}})
        listed = gate.read_yield_list(self.env)
        self.assertEqual(dict(listed.sweeps), {"github-repo-watcher": frozenset({"memory_dream", "repo_memory"})})
        self.assertEqual(gate.sweeps_standing_down("github-repo-watcher", self.env), frozenset({"memory_dream", "repo_memory"}))
        self.assertEqual(gate.sweeps_standing_down("other", self.env), frozenset())
        with self.assertRaises(TypeError):
            listed.sweeps["x"] = frozenset()  # read-only
        for bad in ({"yield": [], "sweeps": ["memory_dream"]}, {"yield": [], "sweeps": {"j": "memory_dream"}},
                    {"yield": [], "sweeps": {"j": [3]}}, {"yield": [], "sweeps": {"": ["s"]}},
                    {"yield": [], "sweeps": {"j": ["Memory-Dream"]}}, {"yield": [], "sweeps": {"j": ["x" * 64]}},
                    {"yield": [], "sweeps": {"j": ["2nd"]}}):
            with self.subTest(bad=bad):
                gate._reset_for_tests()
                self.write(bad)
                with self.assertLogs(gate.logger, logging.WARNING):
                    self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)
                self.assertEqual(gate.sweeps_standing_down("j", self.env), frozenset())

    def test_no_or_unreadable_list_stands_no_sweep_down(self):
        self.assertEqual(gate.sweeps_standing_down("github-repo-watcher", {}), frozenset())
        self.assertEqual(gate.sweeps_standing_down("github-repo-watcher", self.env), frozenset())  # missing

    def test_an_unknown_but_well_formed_sweep_name_reads_and_matches_what_it_names(self):
        self.write({"yield": [], "sweeps": {"github-repo-watcher": ["a_sweep_from_a_newer_release"]}})
        self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_OK)
        self.assertEqual(gate.sweeps_standing_down("github-repo-watcher", self.env), frozenset({"a_sweep_from_a_newer_release"}))

    def test_jobs_still_yield_normally_with_sweeps_present(self):
        self.write({"yield": ["a"], "mark": ["a"], "sweeps": {"github-repo-watcher": ["memory_dream"]}})
        evaluated, recorded, _ = self.scan([recurring("a"), recurring("github-repo-watcher"), recurring("b")])
        self.assertEqual(([j["id"] for j in evaluated], recorded), (["github-repo-watcher", "b"], ["a"]))
        self.assertTrue(gate.claim_refused({"id": "a"}, self.env))
        self.assertFalse(gate.claim_refused({"id": "github-repo-watcher"}, self.env))

    def test_the_scan_ignores_sweeps(self):
        self.write({"yield": [], "sweeps": {"a": ["s"]}})
        self.assertEqual([j["id"] for j in self.scan([recurring("a")])[0]], ["a"])

    def test_a_transient_read_error_is_not_held(self):
        self.write({"yield": ["a"]})
        real_open = open
        calls = {"n": 0}

        def flaky(path, *args, **kwargs):
            if str(path) == str(self.path) and calls["n"] == 0:
                calls["n"] += 1
                raise OSError(24, "Too many open files")
            return real_open(path, *args, **kwargs)

        import builtins
        from unittest import mock

        with mock.patch.object(builtins, "open", flaky), self.assertLogs(gate.logger, logging.WARNING):
            self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)
        self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_OK)  # same file, read again

    def test_a_file_gone_between_stat_and_open_is_missing(self):
        self.write({"yield": ["a"]})
        import builtins
        from unittest import mock

        def gone(path, *args, **kwargs):
            raise FileNotFoundError(2, "No such file")

        with mock.patch.object(builtins, "open", gone), self.assertNoLogs(gate.logger, logging.WARNING):
            self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_MISSING)

    def test_an_oversized_file_is_unreadable(self):
        self.write(json.dumps({"yield": ["a"], "mark": ["x" * 10] * (gate.MAX_FILE_BYTES // 10)}))
        with self.assertLogs(gate.logger, logging.WARNING):
            self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)

    def test_mark_is_kept_within_yield(self):
        self.write({"yield": ["a", "b"], "mark": ["a", "c"]})
        listed = gate.read_yield_list(self.env)
        self.assertEqual((listed.yield_ids, listed.mark_ids), (frozenset({"a", "b"}), frozenset({"a"})))

    def test_a_change_to_the_file_is_picked_up(self):
        self.write({"yield": ["a"]})
        self.assertTrue(gate.yielded({"id": "a"}, self.env))
        self.write({"yield": ["b"]})
        self.assertFalse(gate.yielded({"id": "a"}, self.env))


class ScanTest(GateFixture):
    def test_a_due_yielded_job_is_skipped_moved_on_and_recorded_once(self):
        self.write({"yield": ["a"]})
        raw = [recurring("a", pending_slot={"scheduled_at": "x"}), recurring("b")]
        evaluated, recorded, scan = self.scan(raw)
        self.assertEqual(([j["id"] for j in evaluated], recorded), (["b"], ["a"]))
        self.assertEqual(raw[0]["next_run_at"], next_slot(raw[0]))
        self.assertIsNone(raw[0]["pending_slot"])
        self.assertTrue(scan.needs_save)
        # The next scan: not due any more, so nothing is recorded again.
        self.assertEqual(self.scan(raw)[1], [])

    def test_a_yielded_job_not_yet_due_is_skipped_untouched(self):
        self.write({"yield": ["a"]})
        raw = [recurring("a", minutes_late=-3)]
        before = dict(raw[0])
        evaluated, recorded, scan = self.scan(raw)
        self.assertEqual((evaluated, recorded, raw[0], scan.needs_save), ([], [], before, False))

    def test_a_marked_yielded_job_is_moved_on_too(self):
        self.write({"yield": ["a"], "mark": ["a"]})
        raw = [recurring("a", minutes_late=60 * 24 * 14, **MARK)]
        self.assertEqual(self.scan(raw)[:2], ([], ["a"]))
        self.assertEqual(raw[0]["next_run_at"], next_slot(raw[0]))
        self.assertIs(raw[0]["enabled"], False)

    def test_a_yielded_one_shot_is_skipped_without_a_claim(self):
        self.write({"yield": ["once"]})
        raw = [{"id": "once", "schedule": {"kind": "once"}, "next_run_at": (NOW - timedelta(minutes=1)).isoformat()}]
        evaluated, recorded, _ = self.scan(raw)
        self.assertEqual((evaluated, recorded), ([], []))
        self.assertNotIn("run_claim", raw[0])

    def test_a_failing_record_still_skips_the_job(self):
        self.write({"yield": ["a"]})
        scan = Scan([recurring("a")])

        def boom(_):
            raise RuntimeError("ledger full")

        self.assertTrue(gate.scan_job(dict(scan.raw_jobs[0]), scan, next_slot, aware, boom, self.env))

    def test_a_failing_gate_evaluates_the_job_as_usual(self):
        self.write({"yield": ["a"]})

        class Broken(Scan):
            def find(self, job_id):
                raise RuntimeError("no")

        self.assertFalse(gate.scan_job(recurring("a"), Broken([]), next_slot, aware, lambda _: None, self.env))

    def test_jobs_without_a_string_id_are_evaluated(self):
        self.write({"yield": ["a"]})
        scan = Scan([])
        for job in ({"id": None}, "not a job"):
            self.assertFalse(gate.scan_job(job, scan, next_slot, aware, lambda _: None, self.env))

    def test_each_yielded_job_is_logged_once_per_change(self):
        self.write({"yield": ["a"]})
        with self.assertLogs(gate.logger, logging.INFO) as logs:
            self.scan([recurring("a")])
            self.scan([recurring("a")])
            self.write({"yield": ["a", "b"]})
            self.scan([recurring("a")])
        self.assertEqual(len([r for r in logs.records if "job a yields" in r.getMessage()]), 2)


class ReplacementLostTest(GateFixture):
    def test_a_job_our_mark_turned_off_that_the_list_no_longer_marks_is_turned_back_on(self):
        self.write({"yield": ["other"]})
        raw = [recurring("a", minutes_late=60 * 24 * 14, **MARK, last_run_at="t")]
        with self.assertLogs(gate.logger, logging.WARNING):
            evaluated, recorded, scan = self.scan(raw)
        self.assertEqual(([j["id"] for j in evaluated], recorded), (["a"], []))
        self.assertIs(raw[0]["enabled"], True)
        self.assertNotIn(gate.MARK_FIELD, raw[0])
        self.assertEqual((raw[0]["next_run_at"], raw[0]["last_run_at"]), (next_slot(raw[0]), "t"))
        self.assertIs(evaluated[0]["enabled"], True)  # the scan's copy too, so it is evaluated now
        self.assertTrue(scan.needs_save)

    def test_an_unreadable_list_never_turns_a_job_back_on(self):
        self.write("{not json")
        raw = [recurring("a", **MARK)]
        with self.assertLogs(gate.logger, logging.WARNING):
            self.scan(raw)
        self.assertEqual({k: raw[0][k] for k in MARK}, MARK)

    def test_no_list_never_turns_a_job_back_on(self):
        raw = [recurring("a", **MARK)]
        self.scan(raw)  # named, missing
        self.scan(raw, env={})  # not in effect: the entrypoint clears marks, at start
        self.assertEqual({k: raw[0][k] for k in MARK}, MARK)

    def test_a_job_still_yielded_but_not_marked_keeps_its_mark_until_start(self):
        self.write({"yield": ["a"]})
        raw = [recurring("a", **MARK)]
        self.assertEqual(self.scan(raw)[0], [])
        self.assertEqual({k: raw[0][k] for k in MARK}, MARK)

    def test_a_job_turned_off_another_way_is_left_alone(self):
        self.write({"yield": ["other"]})
        raw = [recurring("a", enabled=False), recurring("b", enabled=False, disabled_by="someone")]
        self.scan(raw)
        self.assertEqual([j["enabled"] for j in raw], [False, False])

    def test_the_gate_skips_only_listed_jobs_never_marked_ones(self):
        # A job carrying the mark, as one planted on the agent-writable volume
        # would: not on the list, so it is not skipped.
        self.write({"yield": ["a"]})
        evaluated = self.scan([recurring("a"), recurring("planted", **MARK)])[0]
        self.assertEqual([j["id"] for j in evaluated], ["planted"])


class SecondReviewTest(GateFixture):
    def test_lifting_the_mark_gives_back_what_it_replaced(self):
        self.write({"yield": ["other"]})
        raw = [recurring("was-off", **MARK, **{gate.MARK_PRIOR_FIELD: False}),
               recurring("was-on", **MARK, **{gate.MARK_PRIOR_FIELD: True}),
               recurring("no-record", **MARK)]
        with self.assertLogs(gate.logger, logging.WARNING):
            evaluated, _, _ = self.scan(raw)
        self.assertEqual([j["enabled"] for j in raw], [False, True, True])
        for job in raw:
            self.assertNotIn(gate.MARK_FIELD, job)
            self.assertNotIn(gate.MARK_PRIOR_FIELD, job)
        self.assertEqual(raw[0]["next_run_at"], recurring("x")["next_run_at"])  # off: its slot isn't moved

    def test_lifting_the_mark_never_resumes_a_paused_job(self):
        self.write({"yield": ["other"]})
        raw = [recurring("p", **MARK, **{gate.MARK_PRIOR_FIELD: True}, state="paused"),
               recurring("q", **MARK, **{gate.MARK_PRIOR_FIELD: True}, paused_at="t")]
        with self.assertLogs(gate.logger, logging.WARNING):
            self.scan(raw)
        self.assertEqual([j["enabled"] for j in raw], [False, False])

    def test_a_trigger_on_a_marked_yielded_job_is_swallowed_and_the_job_put_back_off(self):
        self.write({"yield": ["a"], "mark": ["a"]})
        raw = [recurring("a", **{**MARK, "enabled": True}, manual_run_at="t", manual_run_prompt="extra")]
        evaluated, recorded, scan = self.scan(raw)
        self.assertEqual(evaluated, [])
        self.assertIs(raw[0]["enabled"], False)
        self.assertNotIn("manual_run_at", raw[0])
        self.assertNotIn("manual_run_prompt", raw[0])

    def test_a_yielded_unmarked_job_keeps_its_enabled(self):
        self.write({"yield": ["a"]})
        raw = [recurring("a", enabled=True)]
        self.scan(raw)
        self.assertIs(raw[0]["enabled"], True)

    def test_no_next_slot_records_nothing(self):
        self.write({"yield": ["a"]})
        scan = Scan([recurring("a")])
        recorded = []
        for _ in range(3):
            gate.scan_job(dict(scan.raw_jobs[0]), scan, lambda job: None, aware, recorded.append, self.env)
        self.assertEqual(recorded, [])

    def test_null_lists_read_as_empty(self):
        self.write({"yield": None, "mark": None})
        listed = gate.read_yield_list(self.env)
        self.assertEqual((listed.state, listed.yield_ids, listed.mark_ids), (gate.STATE_OK, frozenset(), frozenset()))


class ClaimTest(GateFixture):
    def test_a_yielded_job_is_refused_and_others_are_not(self):
        self.write({"yield": ["a"]})
        with self.assertLogs(gate.logger, logging.INFO):
            self.assertTrue(gate.claim_refused({"id": "a"}, self.env))
        self.assertFalse(gate.claim_refused({"id": "b"}, self.env))
        self.assertFalse(gate.claim_refused({"id": "a"}, {}))

    def test_the_ledger_knows_the_reason(self):
        self.assertEqual(gate.SKIP_YIELDED, SKIP_YIELDED)
        self.assertIn(SKIP_YIELDED, SKIP_REASONS)


class ProfilesTest(GateFixture):
    """Version 2: a profile's ids apply to that profile's store alone."""

    DOC = {"version": 2, "yield": ["builtin"], "mark": ["builtin"],
           "profiles": {"alice": {"yield": ["report", "digest"], "mark": ["report"]},
                        "bob": {"yield": ["other"], "mark": None}}}

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name) / "data"

    def home_env(self, home):
        return {**self.env, gate.HOME_ENV: str(home)}

    def store(self, profile=None):
        home = self.root if profile is None else self.root / "profiles" / profile
        return home / "cron" / "jobs.json"

    def scan_in(self, raw, profile=None, **kw):
        """One scan of ``raw`` as the store of ``profile`` (None: the front door's) is scanned."""
        scan = Scan(raw)
        recorded, evaluated = [], []
        for job in [dict(j) for j in raw]:
            if not gate.scan_job(job, scan, next_slot, aware, recorded.append, self.env, store=self.store(profile), **kw):
                evaluated.append(job["id"])
        return evaluated, recorded

    def test_version_one_carries_no_profiles_and_reads_as_before(self):
        self.write({"version": 1, "yield": ["a"], "mark": ["a", "b"]})
        listed = gate.read_yield_list(self.env)
        self.assertEqual((listed.state, listed.yield_ids, listed.mark_ids, dict(listed.profiles)),
                         (gate.STATE_OK, frozenset({"a"}), frozenset({"a"}), {}))
        self.assertEqual(listed.ids_for("alice"), gate.StoreIds(frozenset({"a"}), frozenset({"a"})))
        self.assertEqual(listed.ids_for(None), listed.ids_for("alice"))

    def test_version_two_reads_profiles(self):
        self.write(self.DOC)
        listed = gate.read_yield_list(self.env)
        self.assertEqual(listed.state, gate.STATE_OK)
        self.assertEqual(listed.ids_for(None), gate.StoreIds(frozenset({"builtin"}), frozenset({"builtin"})))
        self.assertEqual(listed.ids_for("alice"), gate.StoreIds(frozenset({"builtin", "report", "digest"}),
                                                                frozenset({"builtin", "report"})))
        self.assertEqual(listed.ids_for("bob"), gate.StoreIds(frozenset({"builtin", "other"}), frozenset({"builtin"})))
        self.assertEqual(listed.ids_for("carol"), listed.ids_for(None))
        with self.assertRaises(TypeError):
            listed.profiles["eve"] = gate.StoreIds()  # read-only

    def test_version_two_without_profiles_or_with_null_reads(self):
        for doc in ({"version": 2, "yield": ["a"]}, {"version": 2, "yield": ["a"], "profiles": None},
                    {"version": 2, "yield": ["a"], "profiles": {"alice": {}}},
                    {"version": 2, "yield": ["a"], "profiles": {"alice": {"yield": None, "mark": None}}}):
            with self.subTest(doc=doc):
                gate._reset_for_tests()
                self.write(doc)
                listed = gate.read_yield_list(self.env)
                self.assertEqual((listed.state, listed.ids_for("alice").yield_ids), (gate.STATE_OK, frozenset({"a"})))

    def test_a_profiles_mark_is_kept_within_its_own_yield(self):
        self.write({"version": 2, "yield": ["top"], "profiles": {
            "alice": {"yield": ["a"], "mark": ["a", "b", "top"]}, "bob": {"yield": ["b"], "mark": []}}})
        listed = gate.read_yield_list(self.env)
        self.assertEqual(listed.profiles["alice"].mark_ids, frozenset({"a"}))
        self.assertEqual(listed.ids_for("alice").mark_ids, frozenset({"a"}))  # not b (bob's), not top (unmarked)
        self.assertEqual(listed.ids_for("bob").mark_ids, frozenset())

    def test_a_bad_profiles_entry_makes_the_whole_list_unreadable(self):
        good = {"yield": ["report"], "mark": ["report"]}
        many = [f"j{i}" for i in range(gate.MAX_IDS // 2 + 1)]
        for profiles in ({"Alice": good}, {"al.ice": good}, {"-alice": good}, {"alice-": good}, {"": good},
                         {"a" * (gate.MAX_PROFILE_NAME_LEN + 1): good}, {"alice\n": good}, {"al ice": good},
                         {"alice": None}, {"alice": ["report"]}, {"alice": "report"},
                         {"alice": {**good, "sweeps": {}}}, {"alice": {**good, "profiles": {}}},
                         {"alice": {"yield": "report"}}, {"alice": {"yield": [3]}}, {"alice": {"yield": [""]}},
                         {"alice": {"yield": ["x" * (gate.MAX_ID_LEN + 1)]}},
                         {"alice": {"yield": [f"j{i}" for i in range(gate.MAX_IDS + 1)]}},
                         {"alice": {"yield": many}, "bob": {"yield": many}},
                         {"alice": {"yield": ["a"], "mark": many}, "bob": {"yield": ["b"], "mark": many}},
                         {f"p{i}": {} for i in range(gate.MAX_PROFILES + 1)},
                         ["alice"], "alice"):
            with self.subTest(profiles=str(profiles)[:60]):
                gate._reset_for_tests()
                self.write({"version": 2, "yield": ["builtin"], "profiles": profiles})
                with self.assertLogs(gate.logger, logging.WARNING):
                    listed = gate.read_yield_list(self.env)
                self.assertEqual(listed.state, gate.STATE_UNREADABLE)
                # Never partly applied: the top-level ids don't yield either.
                self.assertEqual(self.scan_in([recurring("builtin"), recurring("report")], "alice")[0], ["builtin", "report"])

    def test_the_bounds_hold_at_the_limit(self):
        half = [f"j{i}" for i in range(gate.MAX_IDS // 2)]
        self.write({"version": 2, "profiles": {**{f"p{i}": {} for i in range(gate.MAX_PROFILES - 2)},
                                               "alice": {"yield": half, "mark": half}, "bob": {"yield": half},
                                               "a" * gate.MAX_PROFILE_NAME_LEN: {}}})
        self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)  # MAX_PROFILES + 1
        gate._reset_for_tests()
        self.write({"version": 2, "profiles": {**{f"p{i}": {} for i in range(gate.MAX_PROFILES - 3)},
                                               "alice": {"yield": half, "mark": half}, "bob": {"yield": half},
                                               "a" * gate.MAX_PROFILE_NAME_LEN: {}}})
        self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_OK)

    def test_other_versions_are_unreadable(self):
        for version in (0, 3, "2", None, [2], {"v": 2}):
            with self.subTest(version=version):
                gate._reset_for_tests()
                self.write({"version": version, "yield": ["a"]})
                with self.assertLogs(gate.logger, logging.WARNING):
                    self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)

    def test_a_profiles_ids_yield_only_in_its_own_store(self):
        self.write(self.DOC)
        raw = [recurring("builtin"), recurring("report"), recurring("other"), recurring("plain")]
        self.assertEqual(self.scan_in([dict(j) for j in raw], "alice"), (["other", "plain"], ["builtin", "report"]))
        self.assertEqual(self.scan_in([dict(j) for j in raw], "bob"), (["report", "plain"], ["builtin", "other"]))
        self.assertEqual(self.scan_in([dict(j) for j in raw], "carol"), (["report", "other", "plain"], ["builtin"]))

    def test_the_front_door_takes_no_profile_entries(self):
        self.write(self.DOC)
        raw = [recurring("builtin"), recurring("report"), recurring("other")]
        self.assertEqual(self.scan_in(raw), (["report", "other"], ["builtin"]))
        self.assertFalse(gate.claim_refused({"id": "report"}, self.env, store=self.store()))
        self.assertTrue(gate.claim_refused({"id": "builtin"}, self.env, store=self.store()))

    def test_the_same_id_in_two_profiles_yields_only_where_listed(self):
        self.write({"version": 2, "profiles": {"alice": {"yield": ["report"]}, "bob": {"yield": []}}})
        self.assertEqual(self.scan_in([recurring("report")], "alice")[0], [])
        self.assertEqual(self.scan_in([recurring("report")], "bob")[0], ["report"])
        with self.assertLogs(gate.logger, logging.INFO):
            self.assertTrue(gate.claim_refused({"id": "report"}, self.env, store=self.store("alice")))
        self.assertFalse(gate.claim_refused({"id": "report"}, self.env, store=self.store("bob")))

    def test_without_a_store_the_process_home_decides(self):
        self.write(self.DOC)
        alice = self.home_env(self.root / "profiles" / "alice")
        self.assertTrue(gate.claim_refused({"id": "report"}, alice))
        self.assertFalse(gate.claim_refused({"id": "report"}, self.home_env(self.root / "profiles" / "bob")))
        self.assertFalse(gate.claim_refused({"id": "report"}, self.home_env(self.root)))
        self.assertFalse(gate.claim_refused({"id": "report"}, self.env))  # no HERMES_HOME
        evaluated = [j["id"] for j in self.scan([recurring("report"), recurring("builtin")], env=alice)[0]]
        self.assertEqual(evaluated, [])

    def test_the_store_wins_over_the_process_home(self):
        self.write(self.DOC)
        alice = self.home_env(self.root / "profiles" / "alice")
        self.assertFalse(gate.claim_refused({"id": "report"}, alice, store=self.store()))
        self.assertFalse(gate.claim_refused({"id": "report"}, alice, store=self.store("bob")))

    def test_a_mark_is_lifted_only_where_its_profile_no_longer_marks_it(self):
        self.write(self.DOC)
        marked = recurring("report", **MARK, **{gate.MARK_PRIOR_FIELD: True})
        raw = [dict(marked)]
        self.assertEqual(self.scan_in(raw, "alice")[0], [])
        self.assertEqual({k: raw[0][k] for k in MARK}, MARK)  # alice marks it: held
        for profile in (None, "bob"):
            with self.subTest(profile=profile):
                raw = [dict(marked)]
                with self.assertLogs(gate.logger, logging.WARNING):
                    self.assertEqual(self.scan_in(raw, profile)[0], ["report"])
                self.assertIs(raw[0]["enabled"], True)
                self.assertNotIn(gate.MARK_FIELD, raw[0])

    def test_a_profiles_mark_puts_a_triggered_job_back_off_in_its_store(self):
        self.write(self.DOC)
        raw = [recurring("report", **{**MARK, "enabled": True}, manual_run_at="t")]
        self.assertEqual(self.scan_in(raw, "alice")[0], [])
        self.assertIs(raw[0]["enabled"], False)

    def test_profile_for_home_and_store(self):
        root = "/opt/data"
        for home, want in ((f"{root}/profiles/alice", "alice"), (f"{root}/profiles/alice/", "alice"),
                           (f"{root}/profiles/./alice", "alice"), (Path(root) / "profiles" / "a-1", "a-1"),
                           (root, None), (f"{root}/profiles", None), (f"{root}/profiles/Alice", None),
                           (f"{root}/profiles/al.ice", None), (f"{root}/profiles/{'a' * 64}", None),
                           (f"{root}/other/alice", None), ("", None), (None, None), (3, None)):
            with self.subTest(home=home):
                self.assertEqual(gate.profile_for_home(home), want)
        self.assertEqual(gate.profile_for_store(f"{root}/profiles/alice/cron/jobs.json"), "alice")
        self.assertIsNone(gate.profile_for_store(f"{root}/cron/jobs.json"))
        self.assertIsNone(gate.profile_for_store(None))


# The excerpt of cron/jobs.py (v2026.9.14) the three anchors sit in.
JOBS = (
    "from utils import atomic_replace, atomic_write_text\n"
    "\n"
    "\n"
    "def claim_job_for_fire(job_id, *, manual=False, force=False):\n"
    "    def apply(jobs, _i, job):\n"
    "        if is_terminal_job(job) and not _is_recoverable_error_job(job):\n"
    "            return False\n"
    "        # Both enabled and pause markers must clear — a half-paused record must not claim. ``force``\n"
    "        return True\n"
    "    return apply(None, 0, STORE[job_id])\n"
    "\n"
    "\n"
    "def _get_due_jobs_locked():\n"
    "    scan = SCAN_FACTORY()\n"
    "    due = []\n"
    "    for job in [dict(j) for j in scan.raw_jobs]:\n"
    "        try:\n"
    "            if not job.get(\"enabled\", True):\n"
    "                continue\n"
    "            if _has_pause_marker(job):\n"
    "                continue\n"
    "            if job.get(\"next_run_at\", \"\") > NOW_ISO:\n"
    "                continue\n"
    "            due.append(job[\"id\"])\n"
    "        except Exception:\n"
    "            pass\n"
    "    return due\n"
)


class ApplierTest(unittest.TestCase):
    def setUp(self):
        gate._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "cron").mkdir()
        (self.root / RELATIVE).write_text(JOBS, encoding="utf-8")
        self.listing = self.root / "yield.json"
        self.store = self.root / "cron" / "jobs.json"

    def read(self):
        return (self.root / RELATIVE).read_text(encoding="utf-8")

    def load(self, source, env, raw):
        recorded = []

        class _Gate:
            @staticmethod
            def scan_job(job, scan, next_run, ensure_aware, record, store=None):
                return gate.scan_job(job, scan, next_run, ensure_aware, record, env, store=store)

            @staticmethod
            def claim_refused(job, store=None):
                return gate.claim_refused(job, env, store=store)

        namespace = {
            "STORE": {j["id"]: j for j in raw},
            "SCAN_FACTORY": lambda: Scan(raw),
            "is_terminal_job": lambda job: False,
            "_is_recoverable_error_job": lambda job: False,
            "_has_pause_marker": lambda job: False,
            "compute_next_run": lambda schedule, last: (NOW + timedelta(minutes=5)).isoformat(),
            "_ensure_aware": aware,
            "NOW_ISO": NOW.isoformat(),
            "_cron_off_gate": _Gate,
            "_CRON_OFF_GATE_REASON": SKIP_YIELDED,
            "_cron_off_gate_record_skip": lambda job_id, **kw: recorded.append((job_id, kw)),
            "_current_cron_store": lambda: types.SimpleNamespace(jobs_file=self.store),
        }
        body = source.split("from tools.cron_skip_ledger import record_skip as _cron_off_gate_record_skip\n", 1)[-1]
        if body == source:
            body = source.split("from utils import atomic_replace, atomic_write_text\n", 1)[1]
        exec(compile(body, RELATIVE, "exec"), namespace)
        return namespace, recorded

    def test_the_anchors_are_each_in_the_excerpt_once(self):
        for anchor in (IMPORT, SCAN, CLAIM):
            self.assertEqual(JOBS.count(anchor), 1, anchor)

    def test_the_patched_scan_and_claim(self):
        apply(self.root)
        source = self.read()
        for patched in (IMPORT_PATCHED, SCAN_PATCHED, CLAIM_PATCHED):
            self.assertIn(patched, source)
        self.listing.write_text(json.dumps({"yield": ["yields"]}), encoding="utf-8")
        env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.listing)}
        raw = [recurring("yields"), recurring("keeps"), recurring("unmarked", **MARK)]
        namespace, recorded = self.load(source, env, raw)
        # "unmarked" is turned back on and moved to its next slot, so not due now.
        self.assertEqual(namespace["_get_due_jobs_locked"](), ["keeps"])
        self.assertEqual(recorded, [("yields", {"source": "builtin", "reason": SKIP_YIELDED})])
        self.assertIs(raw[2]["enabled"], True)
        self.assertFalse(namespace["claim_job_for_fire"]("yields"))
        self.assertTrue(namespace["claim_job_for_fire"]("keeps"))

    def test_the_patched_scan_and_claim_scope_profile_ids_to_the_store(self):
        apply(self.root)
        source = self.read()
        self.listing.write_text(json.dumps({"version": 2, "profiles": {"alice": {"yield": ["report"]}}}), encoding="utf-8")
        env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.listing)}
        for profile, due, claimable in (("alice", [], False), ("bob", ["report"], True), (None, ["report"], True)):
            with self.subTest(profile=profile):
                gate._reset_for_tests()
                home = self.root if profile is None else self.root / "profiles" / profile
                self.store = home / "cron" / "jobs.json"
                namespace, _ = self.load(source, env, [recurring("report")])
                self.assertEqual(namespace["_get_due_jobs_locked"](), due)
                self.assertIs(namespace["claim_job_for_fire"]("report"), claimable)

    def test_a_store_that_cant_be_resolved_leaves_the_process_home(self):
        apply(self.root)
        source = self.read()
        self.listing.write_text(json.dumps({"version": 2, "profiles": {"alice": {"yield": ["report"]}}}), encoding="utf-8")
        env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.listing),
               gate.HOME_ENV: str(self.root / "profiles" / "alice")}
        namespace, _ = self.load(source, env, [recurring("report")])

        def broken():
            raise RuntimeError("no store")

        namespace["_current_cron_store"] = broken
        self.assertIsNone(namespace["_cron_off_gate_store"]())
        self.assertEqual(namespace["_get_due_jobs_locked"](), [])
        self.assertFalse(namespace["claim_job_for_fire"]("report"))

    def test_unused_the_patched_scan_is_upstreams(self):
        apply(self.root)
        raw = [recurring("yields"), recurring("off", enabled=False)]
        namespace, recorded = self.load(self.read(), {}, raw)
        self.assertEqual((namespace["_get_due_jobs_locked"](), recorded), (["yields"], []))
        self.assertTrue(namespace["claim_job_for_fire"]("yields"))

    def test_a_second_run_is_refused(self):
        apply(self.root)
        with self.assertRaises(SystemExit) as caught:
            apply(self.root)
        self.assertIn(BUILD_MARKER, str(caught.exception))

    def test_a_moved_anchor_fails_the_build_and_writes_nothing(self):
        for anchor in (SCAN, CLAIM):
            with self.subTest(anchor=anchor[:40]):
                moved = JOBS.replace(anchor, anchor.replace("job", "record", 1))
                (self.root / RELATIVE).write_text(moved, encoding="utf-8")
                with self.assertRaises(SystemExit):
                    apply(self.root)
                self.assertEqual(self.read(), moved)


if __name__ == "__main__":
    unittest.main()
