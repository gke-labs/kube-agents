"""Tests for the Hermes cron off-switch's persistent mark.

Covers the entrypoint step (hermes_cron_yield_mark.py), the cron syncs that
honour the mark (cron_jobs_sync.merge_job, profile_scaffold.merge_cron_store
and suspend_cron_jobs), and what a rollback does: the release before the mark
(testdata/hermes_cron_yield_mark/, see its README) gives ``enabled`` back to
the image, and this one keeps a marked job off.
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


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


gate = mark_step.load_gate(GATE)
# The release before the mark. Its cron_jobs_sync imports cron_jobs_lock from
# profile_scaffold, which resolves to this release's: the lock is not under test.
n_sync = _load("n_cron_jobs_sync", FIXTURES / "cron_jobs_sync.py.fixture")
n_scaffold = _load("n_profile_scaffold", FIXTURES / "profile_scaffold.py.fixture")

NO_SUSPEND = {"suspendAll": False, "overrides": {}}


class TheMarkIsOneValueTest(unittest.TestCase):
    def test_every_copy_of_the_mark_is_the_gates(self):
        for module in (cron_jobs_sync, profile_scaffold):
            with self.subTest(module=module.__name__):
                self.assertEqual((module.YIELD_MARK_FIELD, module.YIELD_MARK_VALUE), (gate.MARK_FIELD, gate.MARK_VALUE))


class HonourTest(unittest.TestCase):
    """This release's syncs keep a marked job off; the image's enabled: false still wins."""

    def test_merge_job_keeps_a_marked_job_off(self):
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", **MARK})["enabled"], False)
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": True}, {"id": "oobe", "enabled": False})["enabled"], True)
        self.assertIs(cron_jobs_sync.merge_job({"id": "oobe", "enabled": False}, {"id": "oobe"})["enabled"], False)

    def test_merge_cron_store_and_suspend_keep_a_marked_job_off(self):
        image = {"jobs": [{"id": "compliance-audit", "enabled": True}, {"id": "stall-watch", "enabled": True}]}
        live = {"jobs": [{"id": "compliance-audit", **MARK, "last_run_at": "t"}, {"id": "stall-watch", "enabled": False}]}
        merged = profile_scaffold.merge_cron_store(image, live)
        held = profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND)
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


class StepTest(unittest.TestCase):
    def setUp(self):
        gate._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.listing = self.home / "yield.json"
        self.env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.listing)}
        self.saved = {k: os.environ.get(k) for k in self.env}
        self.addCleanup(self.restore_env)

    def restore_env(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def store(self, relative: str, jobs) -> Path:
        path = self.home / relative / "cron" / "jobs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        return path

    def jobs(self, path: Path) -> dict:
        return {j["id"]: j for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]}

    def run_step(self, document=None, switch=True) -> int:
        gate._reset_for_tests()
        for key in self.env:
            os.environ.pop(key, None)
        if switch:
            os.environ.update(self.env)
        if document is not None:
            self.listing.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        return mark_step.run(self.home, GATE)

    def test_marks_the_listed_jobs_and_leaves_the_rest(self):
        front = self.store(".", [{"id": "oobe", "enabled": True}, {"id": "profile-cron-tick", "enabled": True}])
        platform = self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True, "last_run_at": "t"},
                                                    {"id": "stall-watch", "enabled": True}])
        self.assertEqual(self.run_step({"yield": ["oobe", "compliance-audit", "stall-watch"], "mark": ["oobe", "compliance-audit"]}), 0)
        self.assertEqual({k: self.jobs(front)["oobe"][k] for k in MARK}, MARK)
        self.assertNotIn("disabled_by", self.jobs(front)["profile-cron-tick"])
        self.assertEqual({k: self.jobs(platform)["compliance-audit"][k] for k in MARK}, MARK)
        self.assertEqual(self.jobs(platform)["compliance-audit"]["last_run_at"], "t")
        self.assertNotIn("disabled_by", self.jobs(platform)["stall-watch"])  # yielded, not marked: in-process only
        self.assertIs(self.jobs(platform)["stall-watch"]["enabled"], True)

    def test_a_job_leaving_the_list_loses_its_mark_and_the_sync_restores_it(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.run_step({"yield": ["compliance-audit"], "mark": []})
        job = self.jobs(platform)["compliance-audit"]
        self.assertNotIn("disabled_by", job)
        image = {"jobs": [{"id": "compliance-audit", "enabled": True}]}
        merged = profile_scaffold.merge_cron_store(image, {"jobs": [job]})
        self.assertIs(profile_scaffold.suspend_cron_jobs(merged, image, NO_SUSPEND)["jobs"][0]["enabled"], True)

    def test_a_job_the_image_ships_off_stays_off_after_the_mark_clears(self):
        platform = self.store("profiles/platform", [{"id": "retired", **MARK}])
        self.run_step(switch=False)
        image = {"jobs": [{"id": "retired", "enabled": False}]}
        merged = profile_scaffold.merge_cron_store(image, {"jobs": list(self.jobs(platform).values())})
        self.assertIs(merged["jobs"][0]["enabled"], False)

    def test_a_planted_mark_on_an_unlisted_job_is_cleared_at_the_next_start(self):
        alice = self.store("profiles/alice", [{"id": "my-report", **MARK}])
        self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True}])
        self.run_step({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.assertNotIn("disabled_by", self.jobs(alice)["my-report"])

    def test_the_switch_not_in_effect_clears_every_mark(self):
        front = self.store(".", [{"id": "oobe", **MARK}])
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.assertEqual(self.run_step(switch=False), 0)
        self.assertNotIn("disabled_by", self.jobs(front)["oobe"])
        self.assertNotIn("disabled_by", self.jobs(platform)["compliance-audit"])

    def test_a_missing_or_unreadable_list_changes_nothing(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}, {"id": "stall-watch", "enabled": True}])
        before = platform.read_text(encoding="utf-8")
        self.assertEqual(self.run_step(None), 0)  # named, not there
        self.assertEqual(platform.read_text(encoding="utf-8"), before)
        self.assertEqual(self.run_step("{not json"), 0)
        self.assertEqual(platform.read_text(encoding="utf-8"), before)

    def test_a_mark_outside_the_yield_list_is_not_honoured(self):
        platform = self.store("profiles/platform", [{"id": "stall-watch", "enabled": True}])
        self.run_step({"yield": [], "mark": ["stall-watch"]})
        self.assertNotIn("disabled_by", self.jobs(platform)["stall-watch"])

    def test_nothing_to_do_writes_nothing(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        self.run_step({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        mtime = platform.stat().st_mtime_ns
        self.run_step({"yield": ["compliance-audit"], "mark": ["compliance-audit"]})
        self.assertEqual(platform.stat().st_mtime_ns, mtime)

    def test_an_unreadable_store_is_a_warning_and_the_others_still_go(self):
        bad = self.home / "profiles" / "alice" / "cron" / "jobs.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json", encoding="utf-8")
        platform = self.store("profiles/platform", [{"id": "compliance-audit", "enabled": True}])
        self.assertEqual(self.run_step({"yield": ["compliance-audit"], "mark": ["compliance-audit"]}), 1)
        self.assertEqual(self.jobs(platform)["compliance-audit"]["disabled_by"], "kube-agents-hermes-cron")

    def test_no_gate_installed_clears_every_mark(self):
        platform = self.store("profiles/platform", [{"id": "compliance-audit", **MARK}])
        os.environ.update(self.env)
        self.listing.write_text(json.dumps({"yield": ["compliance-audit"], "mark": ["compliance-audit"]}), encoding="utf-8")
        self.assertEqual(mark_step.run(self.home, self.home / "no-gate.py"), 0)
        self.assertNotIn("disabled_by", self.jobs(platform)["compliance-audit"])


class RollbackTest(unittest.TestCase):
    """A marked job through R, the release before it (N) and back, with each release's real syncs."""

    IMAGE_PLATFORM = {"jobs": [{"id": "compliance-audit", "enabled": True, "schedule": "20 6 * * *"}]}
    IMAGE_FRONT = [{"id": "oobe", "enabled": True}]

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
        # operator marks only jobs whose replacement that release also runs.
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


class EntrypointTest(unittest.TestCase):
    def test_the_step_runs_before_the_cron_syncs_that_honour_it(self):
        text = (REPO / "deploy" / "shared" / "docker-entrypoint.sh").read_text(encoding="utf-8")
        step = text.index('"$YIELD_MARK" --home "$TARGET_DIR"')
        self.assertLess(step, text.index('"$CRON_SYNC" \\\n'))
        self.assertLess(step, text.index('--items "$(platform_sync_items)"'))
        self.assertIn('|| echo "WARN: Hermes cron yield mark failed', text[step:step + 400])


if __name__ == "__main__":
    unittest.main()
