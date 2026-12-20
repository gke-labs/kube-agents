"""Tests for the Hermes cron off-switch's persistent mark.

Covers the entrypoint step (hermes_cron_yield_mark.py), the cron syncs that
honour the mark while the operator's list still marks the job
(cron_jobs_sync.merge_job, profile_scaffold.merge_cron_store and
suspend_cron_jobs, through profile_scaffold.yield_mark_holds), and what a
rollback does: the release before the mark (testdata/hermes_cron_yield_mark/,
see its README) gives ``enabled`` back to the image, and this one keeps a
marked job off.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(1, str(HERE.parents[1] / "platform" / "scripts"))

import cron_jobs_sync  # noqa: E402
import hermes_cron_yield_mark as mark_step  # noqa: E402
import profile_scaffold  # noqa: E402

GATE = REPO / "deploy" / "docker" / "patches" / "cron_off_gate.py"
FIXTURES = HERE / "testdata" / "hermes_cron_yield_mark"
MARK = {"enabled": False, "disabled_by": "kube-agents-hermes-cron"}
NO_SUSPEND = {"suspendAll": False, "overrides": {}}


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


gate = profile_scaffold.load_yield_gate(str(GATE))
# The release before the mark. Its cron_jobs_sync imports cron_jobs_lock from
# profile_scaffold, which resolves to this release's: the lock is not under test.
n_sync = _load("n_cron_jobs_sync", FIXTURES / "cron_jobs_sync.py.fixture")
n_scaffold = _load("n_profile_scaffold", FIXTURES / "profile_scaffold.py.fixture")


class ListFixture(unittest.TestCase):
    """Points the syncs and the step at the gate in this tree and a yield list in a temp dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.listing = self.home / "yield.json"
        keys = (gate.SWITCH_ENV, gate.YIELD_FILE_ENV, profile_scaffold.YIELD_GATE_ENV)
        saved = {k: os.environ.get(k) for k in keys}

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            gate._reset_for_tests()

        self.addCleanup(restore)
        os.environ[profile_scaffold.YIELD_GATE_ENV] = str(GATE)
        self.no_list()

    def no_list(self):
        gate._reset_for_tests()
        os.environ.pop(gate.SWITCH_ENV, None)
        os.environ.pop(gate.YIELD_FILE_ENV, None)

    def list(self, document):
        """Mount a list (None: named but not there)."""
        gate._reset_for_tests()
        os.environ[gate.SWITCH_ENV] = gate.SWITCH_OFF
        os.environ[gate.YIELD_FILE_ENV] = str(self.listing)
        if document is None:
            self.listing.unlink(missing_ok=True)
        else:
            self.listing.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
            st = self.listing.stat()
            os.utime(self.listing, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


class _OneScan:
    """The least of cron/jobs.py's due scan the gate's scan reads."""

    def __init__(self, raw):
        from datetime import datetime, timezone

        self.raw_jobs, self.needs_save, self.now = raw, False, datetime(2026, 12, 19, tzinfo=timezone.utc)

    def find(self, job_id):
        return next((j for j in self.raw_jobs if j.get("id") == job_id), None)


class PriorRefreshTest(ListFixture):
    """#10537: while a shipped job stays marked, each sync refreshes the enabled
    the mark replaced, so the in-process lift gives back today's value."""

    IMAGE = {"jobs": [{"id": "compliance-audit", "enabled": True}]}
    SUSPEND = {"suspendAll": False, "overrides": {"compliance-audit": True}}

    def start(self, live, setting):
        merged = profile_scaffold.merge_cron_store(self.IMAGE, live)
        return profile_scaffold.suspend_cron_jobs(merged, self.IMAGE, setting)

    def test_suspended_at_first_mark_then_unsuspended_then_lost_comes_back_on(self):
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        # Start 1: suspended, then marked: the mark records off.
        store = self.start({"jobs": [{"id": "compliance-audit", "enabled": True}]}, self.SUSPEND)
        mark_step.remark(store["jobs"], frozenset({"compliance-audit"}))
        self.assertIs(store["jobs"][0][cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], False)
        # Start 2: the suspension is gone (it reaches the pod only as an env
        # var, so with a restart), and the job is still marked.
        store = self.start(store, NO_SUSPEND)
        mark_step.remark(store["jobs"], frozenset({"compliance-audit"}))
        job = store["jobs"][0]
        self.assertEqual((job["enabled"], job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD]), (False, True))
        # No restart: the replacement is lost and the list stops marking it;
        # the gate's due scan lifts the mark in-process and gives back today's
        # value.
        self.assertIs(self.lift_in_process(job)["enabled"], True)

    def lift_in_process(self, job):
        """The list stops marking ``job``; one due scan through the gate."""
        self.list({"yield": [], "mark": []})
        gate._reset_for_tests()
        raw = [dict(job, schedule={"kind": "interval", "minutes": 5})]
        with self.assertLogs(gate.logger, "WARNING"):
            gate.scan_job(dict(raw[0]), _OneScan(raw), lambda j: None, lambda d: d, lambda r: None)
        self.assertNotIn(gate.MARK_FIELD, raw[0])
        return raw[0]

    def test_a_paused_job_stays_off_though_its_prior_was_refreshed(self):
        # A person paused it in Hermes: the refreshed prior is the image's on,
        # and the lift still keeps it off.
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        live = {"jobs": [{"id": "compliance-audit", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: False, "state": "paused"}]}
        job = self.start(live, NO_SUSPEND)["jobs"][0]
        self.assertIs(job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], True)
        self.assertIs(self.lift_in_process(job)["enabled"], False)

    def test_the_prior_follows_the_setting_while_marked(self):
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        live = {"jobs": [{"id": "compliance-audit", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: True}]}
        job = self.start(live, self.SUSPEND)["jobs"][0]
        self.assertEqual((job["enabled"], job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD]), (False, False))

    def test_with_no_setting_the_merge_alone_refreshes_from_the_image(self):
        # No suspension setting: suspend_cron_jobs returns the store as is, so
        # the merge's refresh is the one that counts.
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        live = {"jobs": [{"id": "compliance-audit", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: False}]}
        job = self.start(live, None)["jobs"][0]
        self.assertEqual((job["enabled"], job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD]), (False, True))

    def test_an_opt_in_jobs_prior_follows_its_override(self):
        self.list({"yield": ["opt"], "mark": ["opt"]})
        image = {"jobs": [{"id": "opt", "enabled": False, "opt_in": True}]}
        live = {"jobs": [{"id": "opt", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: False}]}
        for overrides, want in (({}, False), ({"opt": False}, True)):
            with self.subTest(overrides=overrides):
                setting = {"suspendAll": False, "overrides": overrides}
                merged = profile_scaffold.merge_cron_store(image, live)
                job = profile_scaffold.suspend_cron_jobs(merged, image, setting)["jobs"][0]
                self.assertEqual((job["enabled"], job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD]), (False, want))

    def test_the_front_doors_sync_refreshes_from_the_image(self):
        self.list({"yield": ["oobe"], "mark": ["oobe"]})
        for image_enabled in (True, False):
            with self.subTest(image_enabled=image_enabled):
                merged = cron_jobs_sync.merge_job({"id": "oobe", "enabled": image_enabled},
                                                  {"id": "oobe", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: not image_enabled})
                self.assertEqual((merged["enabled"], merged[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD]), (False, image_enabled))

    def test_no_refresh_outside_a_mark_the_list_holds(self):
        # The list no longer marks it: the syncs leave the prior alone (the
        # lift, not a sync, consumes it).
        self.list({"yield": ["other"], "mark": ["other"]})
        live = {"jobs": [{"id": "compliance-audit", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: False}]}
        job = self.start(live, NO_SUSPEND)["jobs"][0]
        self.assertIs(job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], False)
        merged = cron_jobs_sync.merge_job({"id": "compliance-audit", "enabled": True}, live["jobs"][0])
        self.assertIs(merged[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], False)

    def test_a_persons_own_job_keeps_its_prior(self):
        self.list({"yield": ["mine"], "mark": ["mine"]})
        live = {"jobs": [{"id": "mine", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: False}]}
        job = next(j for j in self.start(live, NO_SUSPEND)["jobs"] if j["id"] == "mine")
        self.assertIs(job[cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], False)


class TheMarkIsOneValueTest(unittest.TestCase):
    def test_every_copy_of_the_mark_is_the_gates(self):
        self.assertEqual(cron_jobs_sync.YIELD_MARK_PRIOR_FIELD, gate.MARK_PRIOR_FIELD)
        self.assertEqual(profile_scaffold.YIELD_MARK_PRIOR_FIELD, gate.MARK_PRIOR_FIELD)
        for module in (cron_jobs_sync, profile_scaffold):
            with self.subTest(module=module.__name__):
                self.assertEqual((module.YIELD_MARK_FIELD, module.YIELD_MARK_VALUE), (gate.MARK_FIELD, gate.MARK_VALUE))
        self.assertEqual(profile_scaffold.DEFAULT_YIELD_GATE, "/opt/hermes/tools/cron_off_gate.py")

    def test_the_store_layout_is_the_gates(self):
        # The step names a store's profile by its directory; the gate by its path.
        self.assertEqual(mark_step.PROFILES_DIR, gate.PROFILES_DIR)
        self.assertEqual(profile_scaffold.profiles_base(Path("/h")).name, gate.PROFILES_DIR)
        home = Path("/h")
        self.assertEqual(gate.profile_for_store(home / mark_step.PROFILES_DIR / "alice" / mark_step.JOBS_RELATIVE), "alice")
        self.assertIsNone(gate.profile_for_store(home / mark_step.JOBS_RELATIVE))


class HonourTest(ListFixture):
    """This release's syncs keep a marked job off while the list marks it; the image's enabled: false still wins."""

    def setUp(self):
        super().setUp()
        self.list({"yield": ["oobe", "compliance-audit", "x"], "mark": ["oobe", "compliance-audit", "x"]})

    def test_merge_job_keeps_a_marked_job_off(self):
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", **MARK})["enabled"], False)
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", "enabled": False})["enabled"], True)
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": False}, {"id": "oobe"})["enabled"], False)

    def test_merge_cron_store_and_suspend_keep_a_marked_job_off(self):
        image = {"jobs": [{"id": "compliance-audit", "enabled": True}, {"id": "stall-watch", "enabled": True}]}
        live = {"jobs": [{"id": "compliance-audit", **MARK, "last_run_at": "t"}, {"id": "stall-watch", "enabled": False}]}
        held = profile_scaffold.suspend_cron_jobs(profile_scaffold.merge_cron_store(image, live), image, NO_SUSPEND)
        by_id = {j["id"]: j for j in held["jobs"]}
        self.assertIs(by_id["compliance-audit"]["enabled"], False)
        self.assertEqual(by_id["compliance-audit"]["last_run_at"], "t")
        self.assertIs(by_id["stall-watch"]["enabled"], True)

    def test_the_mark_never_turns_a_job_on(self):
        image = {"jobs": [{"id": "x", "enabled": False}]}
        live = {"jobs": [{"id": "x", "disabled_by": "kube-agents-hermes-cron", "enabled": True}]}
        merged = profile_scaffold.merge_cron_store(image, live)
        self.assertIs(profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND)["jobs"][0]["enabled"], False)

    def test_another_disabled_by_value_is_not_the_mark(self):
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True},
                                               {"id": "oobe", "enabled": False, "disabled_by": "someone"})["enabled"], True)

    def test_a_planted_mark_for_an_id_outside_the_list_is_ignored(self):
        self.assertIs(cron_jobs_sync.merge_job({"id": "stall-watch", "enabled": True}, {"id": "stall-watch", **MARK})["enabled"], True)
        image = {"jobs": [{"id": "stall-watch", "enabled": True}]}
        merged = profile_scaffold.merge_cron_store(image, {"jobs": [{"id": "stall-watch", **MARK}]})
        self.assertIs(profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND)["jobs"][0]["enabled"], True)

    def test_an_unreadable_list_keeps_a_marked_job_off(self):
        self.list("{not json")
        self.assertIs(cron_jobs_sync.merge_job({"id": "stall-watch", "enabled": True}, {"id": "stall-watch", **MARK})["enabled"], False)

    def test_no_list_honours_no_mark(self):
        for setup in (self.no_list, lambda: self.list(None)):
            setup()
            self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", **MARK})["enabled"], True)

    def test_no_gate_honours_no_mark(self):
        os.environ[profile_scaffold.YIELD_GATE_ENV] = str(self.home / "no-gate.py")
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", **MARK})["enabled"], True)


class StepTest(ListFixture):
    def store(self, relative: str, jobs) -> Path:
        path = self.home / relative / "cron" / "jobs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        return path

    def jobs(self, path: Path) -> dict:
        return {j["id"]: j for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]}

    def run_step(self) -> int:
        gate._reset_for_tests()
        return mark_step.run(self.home, GATE)

    def test_marks_the_listed_jobs_and_leaves_the_rest(self):
        front = self.store(".", [{"id": "oobe", "enabled": True}, {"id": "profile-cron-tick", "enabled": True}])
        platform = self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True, "last_run_at": "t"},
                                                    {"id": "stall-watch", "enabled": True}])
        self.list({"yield": ["oobe", "compliance-audit", "stall-watch"], "mark": ["oobe", "compliance-audit"]})
        self.assertEqual(self.run_step(), 0)
        self.assertEqual({k: self.jobs(front)["oobe"][k] for k in MARK}, MARK)
        self.assertNotIn("disabled_by", self.jobs(front)["profile-cron-tick"])
        self.assertEqual({k: self.jobs(platform)["compliance-audit"][k] for k in MARK}, MARK)
        self.assertEqual(self.jobs(platform)["compliance-audit"]["last_run_at"], "t")
        self.assertNotIn("disabled_by", self.jobs(platform)["stall-watch"])  # yielded, not marked: in-process only
        self.assertIs(self.jobs(platform)["stall-watch"]["enabled"], True)

    def test_marking_records_what_the_mark_replaces_and_unmarking_gives_it_back(self):
        platform = self.store("profiles/platform", [{"id": "was-off", "enabled": False}, {"id": "was-on", "enabled": True},
                                                    {"id": "alice-job"}])
        self.list({"yield": ["was-off", "was-on", "alice-job"], "mark": ["was-off", "was-on", "alice-job"]})
        self.run_step()
        jobs = self.jobs(platform)
        self.assertEqual([jobs[i][cron_jobs_sync.YIELD_MARK_PRIOR_FIELD] for i in ("was-off", "was-on", "alice-job")], [False, True, True])
        self.run_step()  # a second start doesn't overwrite the record with the mark's own false
        self.assertIs(self.jobs(platform)["was-on"][cron_jobs_sync.YIELD_MARK_PRIOR_FIELD], True)
        self.no_list()
        self.run_step()
        jobs = self.jobs(platform)
        self.assertEqual([jobs[i]["enabled"] for i in ("was-off", "was-on", "alice-job")], [False, True, True])
        for job in jobs.values():
            self.assertNotIn(cron_jobs_sync.YIELD_MARK_PRIOR_FIELD, job)

    def test_a_job_leaving_the_list_loses_its_mark_and_the_sync_restores_it(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.list({"yield": ["compliance-audit"], "mark": []})
        self.run_step()
        job = self.jobs(platform)["compliance-audit"]
        self.assertNotIn("disabled_by", job)
        image = {"jobs": [{"id": "compliance-audit", "enabled": True}]}
        merged = profile_scaffold.merge_cron_store(image, {"jobs": [job]})
        self.assertIs(profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND)["jobs"][0]["enabled"], True)

    def test_a_job_the_image_ships_off_stays_off_after_the_mark_clears(self):
        platform = self.store("profiles/platform", [{"id": "retired", **MARK}])
        self.run_step()
        image = {"jobs": [{"id": "retired", "enabled": False}]}
        merged = profile_scaffold.merge_cron_store(image, {"jobs": list(self.jobs(platform).values())})
        self.assertIs(merged["jobs"][0]["enabled"], False)

    def test_a_planted_mark_with_no_list_is_cleared_and_the_job_runs(self):
        for setup in (self.no_list, lambda: self.list(None)):
            with self.subTest(setup=setup):
                front = self.store(".", [{"id": "oobe", **MARK}])
                setup()
                self.assertEqual(self.run_step(), 0)
                job = self.jobs(front)["oobe"]
                self.assertNotIn("disabled_by", job)
                self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, job)["enabled"], True)

    def test_a_planted_mark_on_an_unlisted_job_is_cleared_at_the_next_start(self):
        alice = self.store("profiles/alice", [{"id": "my-report", **MARK}])
        self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True}])
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.run_step()
        self.assertNotIn("disabled_by", self.jobs(alice)["my-report"])

    def test_an_unreadable_list_leaves_every_mark(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}, {"id": "stall-watch", "enabled": True}])
        before = platform.read_text(encoding="utf-8")
        self.list("{not json")
        self.assertEqual(self.run_step(), 0)
        self.assertEqual(platform.read_text(encoding="utf-8"), before)

    def test_a_mark_outside_the_yield_list_is_not_honoured(self):
        platform = self.store("profiles/platform", [{"id": "stall-watch", "enabled": True}])
        self.list({"yield": [], "mark": ["stall-watch"]})
        self.run_step()
        self.assertNotIn("disabled_by", self.jobs(platform)["stall-watch"])

    def test_nothing_to_do_writes_nothing(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.run_step()
        mtime = platform.stat().st_mtime_ns
        self.run_step()
        self.assertEqual(platform.stat().st_mtime_ns, mtime)

    def test_an_unreadable_store_is_a_warning_and_the_others_still_go(self):
        bad = self.home / "profiles" / "alice" / "cron" / "jobs.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json", encoding="utf-8")
        platform = self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True}])
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.assertEqual(self.run_step(), 1)
        self.assertEqual(self.jobs(platform)["compliance-audit"]["disabled_by"], "kube-agents-hermes-cron")

    def test_no_gate_installed_clears_every_mark(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.list({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.assertEqual(mark_step.run(self.home, self.home / "no-gate.py"), 0)
        self.assertNotIn("disabled_by", self.jobs(platform)["compliance-audit"])


class RollbackTest(ListFixture):
    """A marked job through R, the release before it (N) and back, with each release's real syncs."""

    IMAGE_PLATFORM = {"jobs": [{"id": "compliance-audit", "enabled": True, "schedule": "20 6 * * *"}]}
    IMAGE_FRONT = [{"id": "oobe", "enabled": True}]

    def setUp(self):
        super().setUp()
        self.list({"yield": ["compliance-audit", "oobe"], "mark": ["compliance-audit", "oobe"]})

    def platform_start(self, scaffold, store):
        merged = scaffold.merge_cron_store(self.IMAGE_PLATFORM, store)
        return scaffold.suspend_cron_jobs(merged, self.IMAGE_PLATFORM, NO_SUSPEND)

    def front_start(self, sync, jobs):
        return [sync.merge_job(self.IMAGE_FRONT[0], j) for j in jobs]

    def test_this_release_keeps_a_marked_job_off_and_the_one_before_turns_it_back_on(self):
        marked_platform = {"jobs": [{"id": "compliance-audit", **MARK, "last_run_at": "t"}]}
        marked_front = [{"id": "oobe", **MARK}]

        on_r = self.platform_start(profile_scaffold, marked_platform)
        self.assertIs(on_r["jobs"][0]["enabled"], False)
        self.assertIs(self.front_start(cron_jobs_sync, marked_front)[0]["enabled"], False)

        # The release before the mark gives `enabled` back to the image: why the
        # operator marks a job only once the previous release honours the mark
        # (and runs its replacement row).
        on_n = self.platform_start(n_scaffold, on_r)
        self.assertIs(on_n["jobs"][0]["enabled"], True)
        self.assertIs(self.front_start(n_sync, marked_front)[0]["enabled"], True)
        # It leaves the mark itself on the volume (a key the image doesn't ship),
        self.assertEqual(on_n["jobs"][0]["disabled_by"], "kube-agents-hermes-cron")

        # so a roll forward again keeps the job off from its first start.
        self.assertIs(self.platform_start(profile_scaffold, on_n)["jobs"][0]["enabled"], False)

    def test_an_unmarked_yielded_job_runs_on_the_release_before(self):
        # Yielded in-process only (its row is new in this release): the release
        # before deletes the row, so Hermes runs the job, and there is one runner.
        plain = {"jobs": [{"id": "compliance-audit", "enabled": True}]}
        self.assertIs(self.platform_start(n_scaffold, plain)["jobs"][0]["enabled"], True)


class ProfileScopeTest(ListFixture):
    """Version 2: a profile's marks apply to that profile's store only, through the real step, syncs and tick."""

    DOC = {"version": 2, "yield": ["compliance-audit"], "mark": ["compliance-audit"],
           "profiles": {"alice": {"yield": ["report"], "mark": ["report"]}, "bob": {"yield": ["digest"], "mark": []}}}

    def store(self, relative: str, jobs) -> Path:
        path = self.home / relative / "cron" / "jobs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        return path

    def jobs(self, path: Path) -> dict:
        return {j["id"]: j for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]}

    def run_step(self, phase=mark_step.PHASE_ALL) -> int:
        gate._reset_for_tests()
        return mark_step.run(self.home, GATE, phase)

    def test_an_explicit_gate_names_the_stores_profiles_too(self):
        # --gate with the image's default lookup pointing nowhere: the store's
        # profile is named by the same gate the list was read with.
        alice = self.store("profiles/alice", [{"id": "report", "enabled": True}])
        self.list(self.DOC)
        os.environ[profile_scaffold.YIELD_GATE_ENV] = str(self.home / "no-gate.py")
        self.assertEqual(self.run_step(), 0)
        self.assertEqual({k: self.jobs(alice)["report"][k] for k in MARK}, MARK)

    def test_the_step_marks_a_profiles_job_in_its_own_store_only(self):
        front = self.store(".", [{"id": "report", "enabled": True}])
        alice = self.store("profiles/alice", [{"id": "report", "enabled": True}, {"id": "compliance-audit", "enabled": True}])
        bob = self.store("profiles/bob", [{"id": "report", "enabled": True}, {"id": "digest", "enabled": True}])
        self.list(self.DOC)
        self.assertEqual(self.run_step(), 0)
        self.assertEqual({k: self.jobs(alice)["report"][k] for k in MARK}, MARK)
        self.assertEqual({k: self.jobs(alice)["compliance-audit"][k] for k in MARK}, MARK)  # top level: every store
        self.assertNotIn("disabled_by", self.jobs(front)["report"])
        self.assertNotIn("disabled_by", self.jobs(bob)["report"])
        self.assertNotIn("disabled_by", self.jobs(bob)["digest"])  # yielded in bob's store, not marked

    def test_the_front_door_takes_no_profile_marks_whatever_its_directory_is_called(self):
        self.home = self.home / "alice"
        front = self.store(".", [{"id": "report", "enabled": True}])
        self.list(self.DOC)
        self.run_step()
        self.assertNotIn("disabled_by", self.jobs(front)["report"])

    def test_a_mark_on_the_same_id_in_another_store_is_lifted(self):
        front = self.store(".", [{"id": "report", **MARK}])
        alice = self.store("profiles/alice", [{"id": "report", **MARK}])
        bob = self.store("profiles/bob", [{"id": "report", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: True}])
        self.list(self.DOC)
        self.run_step(mark_step.PHASE_LIFT)
        self.assertEqual({k: self.jobs(alice)["report"][k] for k in MARK}, MARK)
        for path in (front, bob):
            self.assertNotIn("disabled_by", self.jobs(path)["report"])
        self.assertIs(self.jobs(bob)["report"]["enabled"], True)

    def test_a_profile_dropping_its_mark_lifts_it_and_the_sync_gives_it_back(self):
        alice = self.store("profiles/alice", [{"id": "report", **MARK, cron_jobs_sync.YIELD_MARK_PRIOR_FIELD: True}])
        self.list({**self.DOC, "profiles": {"alice": {"yield": ["report"], "mark": []}}})
        self.run_step(mark_step.PHASE_LIFT)
        job = self.jobs(alice)["report"]
        self.assertNotIn("disabled_by", job)
        self.assertIs(job["enabled"], True)

    def test_the_syncs_hold_a_profiles_mark_only_in_its_store(self):
        self.list(self.DOC)
        image = {"jobs": [{"id": "report", "enabled": True}]}
        live = {"jobs": [{"id": "report", **MARK}]}
        for profile, held in (("alice", False), ("bob", True), (None, True), ("carol", True)):
            with self.subTest(profile=profile):
                merged = profile_scaffold.merge_cron_store(image, live, profile=profile)
                suspended = profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND, profile)
                self.assertIs(suspended["jobs"][0]["enabled"], held)
                self.assertIs(cron_jobs_sync.merge_job({"id": "report", "enabled": True}, {"id": "report", **MARK}, profile)["enabled"], held)
        self.assertTrue(profile_scaffold.yield_mark_holds("report", "alice"))
        self.assertFalse(profile_scaffold.yield_mark_holds("report", "bob"))
        self.assertFalse(profile_scaffold.yield_mark_holds("report"))
        self.assertTrue(profile_scaffold.yield_mark_holds("compliance-audit", "bob"))  # top level: every store

    def test_the_sync_scripts_take_the_profile_from_the_store_they_write(self):
        self.list(self.DOC)
        image_jobs = self.home / "image-jobs.json"
        image_jobs.write_text(json.dumps({"jobs": [{"id": "report", "enabled": True}]}), encoding="utf-8")
        results = {}
        for relative in (".", "profiles/alice", "profiles/bob"):
            runtime = self.store(relative, [{"id": "report", **MARK}])
            gate._reset_for_tests()
            self.assertEqual(cron_jobs_sync.sync(image_jobs, runtime, runtime.parent / "ledger.json"), 0)
            results[relative] = self.jobs(runtime)["report"]["enabled"]
        self.assertEqual(results, {".": True, "profiles/alice": False, "profiles/bob": True})

    def test_the_scaffold_overlay_takes_the_profile_from_its_home(self):
        self.list(self.DOC)
        template = self.home / "template"
        (template / "cron").mkdir(parents=True)
        (template / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{"id": "report", "enabled": True}]}), encoding="utf-8")
        # With a suspend setting the suspend pass holds the mark too; without
        # one, the merge alone does.
        for setting in (NO_SUSPEND, None):
            results = {}
            for relative in ("front", "profiles/alice", "profiles/bob"):
                store = self.store(relative, [{"id": "report", **MARK}])
                gate._reset_for_tests()
                profile_scaffold.overlay_template(store.parent.parent, template, None, ("cron",), None, (), setting)
                results[relative] = self.jobs(store)["report"]["enabled"]
            self.assertEqual(results, {"front": True, "profiles/alice": False, "profiles/bob": True}, setting)

    def test_the_tick_spawns_for_a_lift_only_where_the_profile_no_longer_marks(self):
        from datetime import datetime, timezone

        import profile_cron_tick

        self.list(self.DOC)
        held = {"id": "report", **MARK, "next_run_at": "2099-01-01T00:00:00+00:00"}
        due = {}
        for relative in (".", "profiles/alice", "profiles/bob"):
            gate._reset_for_tests()
            due[relative] = profile_cron_tick.due_job_ids(self.store(relative, [held]), datetime(2026, 12, 16, tzinfo=timezone.utc))
        self.assertEqual(due, {".": ["report"], "profiles/alice": [], "profiles/bob": ["report"]})

    def test_the_suspend_policy_reads_the_platform_profiles_marks(self):
        from datetime import datetime, timezone

        import cron_suspend_policy

        self.list({"version": 2, "profiles": {"platform": {"yield": ["stall-watch"], "mark": ["stall-watch"]}}})
        store = {"jobs": [{"id": "stall-watch", **MARK, "enabled": True}]}
        image = {"jobs": [{"id": "stall-watch", "enabled": True}]}
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        held = cron_suspend_policy.to_suspend(store, image, NO_SUSPEND, now, profile_scaffold,
                                              cron_suspend_policy.PLATFORM_PROFILE)
        self.assertEqual([j["id"] for j in held], ["stall-watch"])
        self.assertEqual(cron_suspend_policy.to_suspend(store, image, NO_SUSPEND, now, profile_scaffold), [])
        source = (HERE / "cron_suspend_policy.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("now, scaffold, PLATFORM_PROFILE)"), 2)

    def test_a_symlinked_profile_home_is_named_by_its_target_everywhere(self):
        # Hermes resolves its home before the gate names the store's profile;
        # the step, the syncs, the tick and the gauge resolve it the same way.
        target = self.home / "elsewhere" / "alice"
        target.mkdir(parents=True)
        (self.home / "profiles").mkdir()
        (self.home / "profiles" / "alice").symlink_to(target, target_is_directory=True)
        store = self.store("profiles/alice", [{"id": "report", "enabled": True}])
        self.list(self.DOC)
        self.assertIsNone(profile_scaffold.yield_profile_for_home(self.home / "profiles" / "alice"))
        self.assertIsNone(profile_scaffold.yield_profile_for_store(store))
        self.assertIsNone(gate.profile_for_store(os.path.realpath(store)))
        self.run_step()
        self.assertNotIn("disabled_by", self.jobs(store)["report"])  # not alice's store once resolved
        (self.home / "profiles" / "bob").symlink_to(self.home / "profiles" / "alice", target_is_directory=True)
        self.assertIsNone(profile_scaffold.yield_profile_for_home(self.home / "profiles" / "bob"))

    def test_the_store_profile_is_the_gates(self):
        self.assertEqual(profile_scaffold.yield_profile_for_home(self.home / "profiles" / "alice"), "alice")
        self.assertIsNone(profile_scaffold.yield_profile_for_home(self.home))
        self.assertIsNone(profile_scaffold.yield_profile_for_home(self.home / "profiles" / "Not_A_Profile"))
        self.assertEqual(profile_scaffold.yield_profile_for_store(self.home / "profiles" / "alice" / "cron" / "jobs.json"), "alice")
        self.assertIsNone(profile_scaffold.yield_profile_for_store(self.home / "cron" / "jobs.json"))
        os.environ[profile_scaffold.YIELD_GATE_ENV] = str(self.home / "no-gate.py")
        self.assertIsNone(profile_scaffold.yield_profile_for_home(self.home / "profiles" / "alice"))


class EntrypointTest(unittest.TestCase):
    def test_marks_are_lifted_before_the_syncs_and_set_after_every_store_exists(self):
        text = (REPO / "deploy" / "shared" / "docker-entrypoint.sh").read_text(encoding="utf-8")
        lift = text.index('"$YIELD_MARK" --home "$TARGET_DIR" --phase lift')
        mark = text.index('"$YIELD_MARK" --home "$TARGET_DIR" --phase mark')
        self.assertLess(lift, text.index('"$CRON_SYNC" \\\n'))
        self.assertLess(lift, text.index('--items "$(platform_sync_items)"'))
        # After 2c-bis, the platform scaffold (2.5), its force-sync (2.6) and the
        # optional profiles (2.6c).
        for later_than in ('"$CRON_SYNC" \\\n', "# 2.5 Scaffold the Platform Agent", '--items "$(platform_sync_items)"', "# 2.6c Reconcile optional"):
            self.assertLess(text.index(later_than), mark, later_than)
        self.assertIn('|| echo "WARN: Hermes cron yield mark', text[lift:lift + 400])
        self.assertIn('|| echo "WARN: Hermes cron yield mark failed', text[mark:mark + 400])


class PhaseTest(ListFixture):
    def store(self, relative: str, jobs) -> Path:
        path = self.home / relative / "cron" / "jobs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        return path

    def jobs(self, path: Path) -> dict:
        return {j["id"]: j for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]}

    def test_lift_only_removes_and_mark_only_sets(self):
        platform = self.store("profiles/platform", [{"id": "stale", **MARK}, {"id": "new", "enabled": True}])
        self.list({"yield": ["new"], "mark": ["new"]})
        mark_step.run(self.home, GATE, mark_step.PHASE_LIFT)
        jobs = self.jobs(platform)
        self.assertNotIn("disabled_by", jobs["stale"])
        self.assertNotIn("disabled_by", jobs["new"])  # lift sets nothing
        gate._reset_for_tests()
        planted = self.store("profiles/alice", [{"id": "planted", **MARK}])
        mark_step.run(self.home, GATE, mark_step.PHASE_MARK)
        self.assertEqual(self.jobs(platform)["new"]["disabled_by"], "kube-agents-hermes-cron")
        self.assertEqual(self.jobs(planted)["planted"]["disabled_by"], "kube-agents-hermes-cron")  # mark lifts nothing

    def test_a_store_made_after_the_lift_is_marked_with_the_synced_value(self):
        # A fresh volume: no platform store at 2c-pre; 2.5 scaffolds it with a
        # suspended job off; 2.6d marks it and records that.
        self.list({"yield": ["compliance-audit", "stall-watch"], "mark": ["compliance-audit", "stall-watch"]})
        mark_step.run(self.home, GATE, mark_step.PHASE_LIFT)
        platform = self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True}, {"id": "stall-watch", "enabled": False}])
        gate._reset_for_tests()
        mark_step.run(self.home, GATE, mark_step.PHASE_MARK)
        jobs = self.jobs(platform)
        self.assertEqual([jobs[i]["disabled_by"] for i in ("compliance-audit", "stall-watch")], ["kube-agents-hermes-cron"] * 2)
        self.assertEqual([jobs[i][cron_jobs_sync.YIELD_MARK_PRIOR_FIELD] for i in ("compliance-audit", "stall-watch")], [True, False])

    def test_the_phase_flag_is_parsed(self):
        self.assertEqual(mark_step.main(["--home", str(self.home), "--gate", str(GATE), "--phase", "lift"]), 0)
        with self.assertRaises(SystemExit):
            mark_step.main(["--home", str(self.home), "--phase", "everything"])


class SpawnTest(ListFixture):
    """A named profile whose only work is a mark to lift still gets a tick."""

    def setUp(self):
        super().setUp()
        import profile_cron_tick

        self.pct = profile_cron_tick
        self.path = self.home / "jobs.json"

    def due(self, jobs):
        from datetime import datetime, timezone

        self.path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        gate._reset_for_tests()
        return self.pct.due_job_ids(self.path, datetime(2026, 12, 16, tzinfo=timezone.utc))

    def test_a_mark_the_list_no_longer_holds_is_due(self):
        self.list({"yield": ["other"]})
        self.assertEqual(self.due([{"id": "stall-watch", **MARK, "next_run_at": "2099-01-01T00:00:00+00:00"}]), ["stall-watch"])

    def test_a_mark_still_held_an_unreadable_or_absent_list_or_another_off_job_is_not(self):
        held = {"id": "stall-watch", **MARK, "next_run_at": "2099-01-01T00:00:00+00:00"}
        self.list({"yield": ["stall-watch"], "mark": ["stall-watch"]})
        self.assertEqual(self.due([held]), [])
        self.list("{not json")
        self.assertEqual(self.due([held]), [])
        self.no_list()
        self.assertEqual(self.due([held]), [])
        self.list({"yield": []})
        self.assertEqual(self.due([{"id": "paused", "enabled": False}, {"id": "x", "enabled": False, "disabled_by": "someone"}]), [])

    def test_a_mark_on_a_job_still_yielded_but_no_longer_marked_is_not_due(self):
        # The scan takes the yield branch for it and leaves the mark alone, so
        # a tick would have nothing to do; the mark lifts at the next start.
        self.list({"yield": ["stall-watch"], "mark": []})
        self.assertEqual(self.due([{"id": "stall-watch", **MARK, "next_run_at": "2099-01-01T00:00:00+00:00"}]), [])


if __name__ == "__main__":
    unittest.main()
