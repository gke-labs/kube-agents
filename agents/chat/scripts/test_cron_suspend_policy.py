#!/usr/bin/env python3
"""Tests for cron_suspend_policy.py: a suspended job goes back off after an on-demand run.

Every case drives :func:`cron_suspend_policy.apply` over a scratch install
whose platform store entries carry the fields Hermes writes around a manual
run (``manual_run_at``, ``fire_claim``, ``last_run_at``), beside a scratch
image roster.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import cron_idle_policy as cip  # noqa: E402
import cron_suspend_policy as csp  # noqa: E402

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
NEXT_SLOT = "2026-11-27T06:20:00+00:00"
SUSPEND_ALL = json.dumps({"suspendAll": True, "overrides": {}})


def iso(when: datetime) -> str:
    return when.isoformat()


def job(job_id, **extra):
    entry = {
        "id": job_id,
        "enabled": True,
        "state": "scheduled",
        "schedule": {"kind": "cron", "expr": "20 6 * * *"},
        "next_run_at": NEXT_SLOT,
    }
    entry.update(extra)
    return entry


def marked(job_id, **extra):
    """As ``trigger_job`` leaves it: on, due now, the one string in both fields."""
    mark = iso(NOW - timedelta(seconds=20))
    return job(job_id, next_run_at=mark, manual_run_at=mark, **extra)


def finished(job_id, **extra):
    """As ``mark_job_run`` leaves it: the mark gone, the claim cleared, the run recorded."""
    return job(job_id, last_run_at=iso(NOW - timedelta(seconds=30)), last_status="ok", fire_claim=None, **extra)


class SuspendPolicyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "data"
        self.cron = self.home / "profiles" / "platform" / "cron"
        self.cron.mkdir(parents=True)
        self.store = self.cron / "jobs.json"
        self.image = Path(self._tmp.name) / "image-jobs.json"
        self.ship(job("compliance-audit"), job("stall-watch"), job("retired-watch", enabled=False))

    def ship(self, *jobs):
        self.image.write_text(json.dumps({"jobs": list(jobs)}), encoding="utf-8")

    def write(self, *jobs):
        self.store.write_text(json.dumps({"jobs": list(jobs)}, indent=2) + "\n", encoding="utf-8")

    def jobs(self):
        return {j["id"]: j for j in json.loads(self.store.read_text(encoding="utf-8"))["jobs"]}

    def run_policy(self, setting=SUSPEND_ALL, now=NOW):
        environ = {} if setting is None else {csp.SETTING_ENV: setting}
        return csp.apply(self.home, now, environ, self.image)

    def assert_untouched(self, setting=SUSPEND_ALL, now=NOW):
        before = self.store.read_text()
        self.assertEqual(self.run_policy(setting, now), [])
        self.assertEqual(self.store.read_text(), before)


class PendingRunTest(SuspendPolicyCase):
    """The run somebody asked for still happens: nothing is turned off under it."""

    def test_a_job_marked_due_by_hand_is_left_for_the_tick(self):
        self.write(marked("compliance-audit"))
        self.assert_untouched()

    def test_a_marked_job_the_tick_advanced_is_left_for_its_worker(self):
        # advance_next_runs moved next_run_at before any worker took the fire
        # claim; claim_job_for_fire refuses a job that is not enabled.
        entry = marked("compliance-audit")
        entry["next_run_at"] = NEXT_SLOT
        self.assertFalse(cip.marked_by_hand(entry))
        self.write(entry)
        self.assert_untouched()

    def test_a_running_job_is_left_alone(self):
        claim = {"at": iso(NOW - timedelta(seconds=45)), "by": "pod:1:abc"}
        self.write(job("compliance-audit", manual_run_at=iso(NOW - timedelta(minutes=9)), fire_claim=claim))
        self.assert_untouched()

    def test_a_run_started_without_a_mark_is_left_alone_while_its_claim_is_fresh(self):
        # cronjob(action='run') claims with no manual_run_at.
        claim = {"at": iso(NOW - timedelta(seconds=299)), "by": "pod:1:abc"}
        self.write(job("compliance-audit", fire_claim=claim))
        self.assert_untouched()


class FinishedRunTest(SuspendPolicyCase):
    def test_a_finished_on_demand_run_is_suspended_again_with_its_run_state_kept(self):
        self.write(finished("compliance-audit"), job("stall-watch", enabled=False))
        before = self.jobs()
        lines = self.run_policy()
        self.assertEqual(
            lines,
            [
                "platform: suspended compliance-audit again, no run of it is pending "
                f"and {csp.SETTING_ENV} holds it off"
            ],
        )
        after = self.jobs()
        self.assertEqual(after["compliance-audit"], {**before["compliance-audit"], "enabled": False})
        self.assertEqual(after["stall-watch"], before["stall-watch"])

    def test_the_whole_cycle_runs_once_and_ends_suspended(self):
        self.write(marked("compliance-audit"))
        self.assert_untouched()  # marked: the tick fires it
        self.write(finished("compliance-audit"))
        self.assertEqual(len(self.run_policy()), 1)
        self.assertFalse(self.jobs()["compliance-audit"]["enabled"])
        self.assert_untouched()  # nothing left to do on the next tick

    def test_a_claim_past_its_time_to_live_is_not_a_run(self):
        claim = {"at": iso(NOW - timedelta(seconds=300)), "by": "pod:1:abc"}
        self.write(job("compliance-audit", fire_claim=claim))
        self.assertEqual(len(self.run_policy()), 1)
        self.assertFalse(self.jobs()["compliance-audit"]["enabled"])

    def test_a_claim_dated_in_the_future_or_unreadable_is_not_a_run(self):
        for claim in ({"at": iso(NOW + timedelta(minutes=5))}, {"at": "soon"}, {"by": "x"}, "x"):
            with self.subTest(claim=claim):
                self.write(job("compliance-audit", fire_claim=claim))
                self.assertEqual(len(self.run_policy()), 1)

    def test_an_override_suspends_one_job_with_the_rest_left_on(self):
        self.write(finished("compliance-audit"), finished("stall-watch"))
        lines = self.run_policy(json.dumps({"overrides": {"stall-watch": True}}))
        self.assertEqual(len(lines), 1)
        jobs = self.jobs()
        self.assertFalse(jobs["stall-watch"]["enabled"])
        self.assertTrue(jobs["compliance-audit"]["enabled"])

    def test_the_file_is_replaced_and_no_scratch_file_stays(self):
        self.write(finished("compliance-audit"))
        self.run_policy()
        self.assertEqual(sorted(p.name for p in self.cron.iterdir()), [".jobs.lock", "jobs.json"])


class LeftAloneTest(SuspendPolicyCase):
    def test_a_job_the_override_turns_back_on(self):
        self.write(finished("compliance-audit"))
        self.assert_untouched(json.dumps({"suspendAll": True, "overrides": {"compliance-audit": False}}))

    def test_a_job_the_image_does_not_ship(self):
        self.write(finished("operators-own"))
        self.assert_untouched()

    def test_a_job_already_off(self):
        self.write(job("compliance-audit", enabled=False), job("stall-watch", enabled=False, state="paused"))
        self.assert_untouched()

    def test_never_turns_a_job_on(self):
        # suspend_cron_jobs writes the image's value on a job the setting leaves
        # on; a job somebody paused must stay paused between pod starts.
        self.write(job("compliance-audit", enabled=False, state="paused", paused_at=iso(NOW)))
        self.assert_untouched(json.dumps({"overrides": {"stall-watch": True}}))

    def test_an_image_disabled_job_the_setting_leaves_on(self):
        # On because somebody ran it; the image holds it off at the next start,
        # and the setting has nothing to say about it.
        self.write(finished("retired-watch"))
        self.assert_untouched(json.dumps({"suspendAll": True, "overrides": {"retired-watch": False}}))
        self.assert_untouched(json.dumps({"overrides": {"stall-watch": True}}))

    def test_an_image_disabled_job_the_setting_suspends_goes_off_again(self):
        self.write(finished("retired-watch"))
        self.assertEqual(len(self.run_policy()), 1)
        self.assertFalse(self.jobs()["retired-watch"]["enabled"])

    def test_another_profile_is_not_read(self):
        other = self.home / "profiles" / "cluster-a" / "cron"
        other.mkdir(parents=True)
        (other / "jobs.json").write_text(json.dumps({"jobs": [finished("compliance-audit")]}), encoding="utf-8")
        self.write(job("compliance-audit", enabled=False))
        self.assertEqual(self.run_policy(), [])
        self.assertTrue(json.loads((other / "jobs.json").read_text())["jobs"][0]["enabled"])


class PassThroughTest(SuspendPolicyCase):
    def setUp(self):
        super().setUp()
        self.write(finished("compliance-audit"), finished("stall-watch"))

    def test_no_setting(self):
        self.assert_untouched(None)
        self.assert_untouched("")
        self.assert_untouched("  ")

    def test_a_setting_that_suspends_nothing(self):
        self.assert_untouched(json.dumps({"suspendAll": False, "overrides": {}}))
        self.assert_untouched(json.dumps({"overrides": {"compliance-audit": False}}))
        self.assert_untouched("{}")

    def test_an_unreadable_setting_changes_nothing_and_says_so(self):
        for text in ("{not json", "[]", '{"suspendAll": "yes"}', '{"suspendall": true}', '{"overrides": {"x": 1}}'):
            with self.subTest(text=text):
                before = self.store.read_text()
                lines = self.run_policy(text)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"cron suspend policy cannot read {csp.SETTING_ENV}", lines[0])
                self.assertIn("nothing changed", lines[0])
                self.assertEqual(self.store.read_text(), before)

    def test_the_process_environment_is_the_default(self):
        saved = os.environ.pop(csp.SETTING_ENV, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, csp.SETTING_ENV, saved)
        self.assertEqual(csp.apply(self.home, NOW, image_roster=self.image), [])
        os.environ[csp.SETTING_ENV] = SUSPEND_ALL
        self.addCleanup(os.environ.pop, csp.SETTING_ENV, None)
        self.assertEqual(len(csp.apply(self.home, NOW, image_roster=self.image)), 2)

    def test_no_store_no_image_roster_or_a_torn_store(self):
        self.image.unlink()
        before = self.store.read_text()
        lines = self.run_policy()
        self.assertEqual(len(lines), 1)
        self.assertIn("cannot read the image roster", lines[0])
        self.assertEqual(self.store.read_text(), before)
        self.ship(job("compliance-audit"))
        self.store.write_text("{torn", encoding="utf-8")
        self.assert_untouched()
        self.store.write_text(json.dumps([finished("compliance-audit")]), encoding="utf-8")
        self.assert_untouched()  # a bare list is not the store's shape; left to Hermes
        self.store.unlink()
        self.assertEqual(self.run_policy(), [])

    def test_a_held_store_lock_skips_the_tick(self):
        import fcntl

        scaffold = cip._platform_module(cip.LOCK_MODULE)
        saved = scaffold.DEFAULT_JOBS_LOCK_TIMEOUT_SECONDS
        scaffold.DEFAULT_JOBS_LOCK_TIMEOUT_SECONDS = 0.1
        self.addCleanup(setattr, scaffold, "DEFAULT_JOBS_LOCK_TIMEOUT_SECONDS", saved)
        before = self.store.read_text()
        with open(self.cron / ".jobs.lock", "a+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            lines = self.run_policy()
        self.assertEqual(len(lines), 1)
        self.assertIn("skipped this tick, the store lock is held", lines[0])
        self.assertEqual(self.store.read_text(), before)
        self.assertEqual(len(self.run_policy()), 2)  # the next tick, lock free

    def test_opt_in_job_turns_back_off_after_on_demand_run_even_when_nothing_is_suspended(self):
        self.ship(
            job("upgrade-preflight-check", enabled=False, opt_in=True),
            job("compliance-audit"),
        )
        self.write(finished("upgrade-preflight-check"), finished("compliance-audit"))
        # Setting suspends nothing (suspendAll=False, overrides={})
        lines = self.run_policy(setting=json.dumps({"suspendAll": False, "overrides": {}}))
        self.assertEqual(len(lines), 1)
        self.assertIn("upgrade-preflight-check", lines[0])
        self.assertEqual(
            {k: v["enabled"] for k, v in self.jobs().items()},
            {"upgrade-preflight-check": False, "compliance-audit": True},
        )

    def test_opt_in_job_stays_enabled_when_explicitly_opted_in(self):
        self.ship(
            job("upgrade-preflight-check", enabled=False, opt_in=True),
            job("compliance-audit"),
        )
        self.write(finished("upgrade-preflight-check"), finished("compliance-audit"))
        setting = json.dumps({"suspendAll": False, "overrides": {"upgrade-preflight-check": False}})
        self.assert_untouched(setting=setting)
        self.assertEqual(
            {k: v["enabled"] for k, v in self.jobs().items()},
            {"upgrade-preflight-check": True, "compliance-audit": True},
        )


if __name__ == "__main__":
    unittest.main()
