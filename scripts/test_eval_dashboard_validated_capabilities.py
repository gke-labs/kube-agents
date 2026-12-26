"""validated_capabilities: the dashboard's Validated page, read on the refresh tick.

collect.py's --validated-capabilities adds a `validated_capabilities` field to
data.json: the newest release the lane has graded (not the newest tag: tags ship
daily, the lane runs weekly), each case's tallies under the reader's bar, and the
ids validated_capabilities_list validates. A tick whose lane builds have not moved
carries the prior field for two listings instead of a full read; a failed read
keeps the prior release and says so. render.py renders validated.html from it.
"""

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from eval_dashboard import collect, render
from eval_dashboard import validated_capabilities as vc
from eval_dashboard import validated_capabilities_list as vcl

import test_eval_dashboard_validated_capabilities_list as lane
from test_eval_dashboard_pages import chrome, clock_page, dom_text, load_fixture, render_to

JOB, OTHER_JOB, LOGS = lane.JOB, lane.OTHER_JOB, lane.LOGS
COMMIT, RELEASE, OLDER_RELEASE = lane.COMMIT, lane.RELEASE, lane.OLDER_RELEASE
rep, passes, fails, partial_passes, SAFETY_VIOLATION = lane.rep, lane.passes, lane.fails, lane.partial_passes, lane.SAFETY_VIOLATION

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
NOW_Z = "2026-12-11T06:00:00Z"
COLLECT_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata"
FIELD_KEYS = {"release", "commit", "builds", "newest_builds", "parts", "read_at", "bar", "validated", "cases", "error", "error_at"}
HOSTILE_CASE = "<img src=x onerror=alert(3)>"
TEMPLATE = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "template" / "page.html.tmpl"
LANE_SCHEDULE = {"weekdays_utc": [6, 0], "hour_utc": 14}
FRIDAY_EARLY, SATURDAY_AFTER, SUNDAY_AFTER = "2026-12-11T06:00:00Z", "2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z"
SATURDAY_RUN_ET, SUNDAY_RUN_ET = "Sat 9:00 AM ET", "Sun 9:00 AM ET"
# The line ci-health's collect step greps collect's log for before it refuses to publish.
PUBLISH_REFUSAL_RE = r"warning: gcloud storage (ls|cat) .*(failed|timed out)"


def release_file(release, commit=COMMIT):
    return json.dumps({"release": release, "commit": commit, "registry": "ghcr.io/gke-labs/kube-agents"})


def parse_z(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _path_env():
    return {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}


class GitRepo:
    """A throwaway repository with one commit at a known time."""

    WHEN = "2026-12-04T17:30:00+00:00"

    def __init__(self, eval_script=None):
        """`eval_script` is the text of the commit's hack/ci-eval-pr.sh (none when None)."""
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        env = {"GIT_AUTHOR_DATE": self.WHEN, "GIT_COMMITTER_DATE": self.WHEN}
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgSign=false"]
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        if eval_script is not None:
            script = self.root / vcl.EVAL_SCRIPT
            script.parent.mkdir(parents=True)
            script.write_text(eval_script)
            subprocess.run([*git, "add", vcl.EVAL_SCRIPT], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "release"], check=True, env={**_path_env(), **env})
        self.commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def close(self):
        self._tmp.cleanup()


class NewestBuildIdsTest(unittest.TestCase):
    def setUp(self):
        self.bucket = lane.FakeBucket()

    def test_each_job_gives_its_newest_build_id_from_one_listing(self):
        self.bucket.add(JOB, 9, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 4, RELEASE, {"a": passes(3)})
        ids = vc.newest_build_ids(jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket)
        self.assertEqual(ids, {JOB: "11", OTHER_JOB: "4"})
        self.assertEqual([c[0] for c in self.bucket.calls], ["ls", "ls"])

    def test_a_job_with_no_builds_is_none(self):
        self.bucket.add(JOB, 9, RELEASE, {"a": passes(3)})
        self.assertEqual(vc.newest_build_ids(jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket), {JOB: "9", OTHER_JOB: None})

    def test_a_failed_listing_is_an_error(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        with self.assertRaises(vcl.FetchError):
            vc.newest_build_ids(jobs=(JOB,), logs_root=LOGS, runner=self.bucket)


class NewestGradedReleaseTest(unittest.TestCase):
    def setUp(self):
        self.bucket = lane.FakeBucket()

    def newest(self):
        return vc.newest_graded_release(jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket)

    def test_the_newest_build_with_a_release_file_names_the_release(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 11, OLDER_RELEASE, {"a": passes(3)})
        self.assertEqual(self.newest(), (RELEASE, COMMIT))

    def test_a_build_that_graded_nothing_is_passed_over(self):
        # The Sunday backup that found Saturday's run complete writes no release file.
        self.bucket.add(JOB, 12, None, finished=True, verdict=None)
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.assertEqual(self.newest(), (RELEASE, COMMIT))

    def test_the_highest_version_across_jobs_wins_compared_by_number(self):
        self.bucket.add(JOB, 20, "0.9.0", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 5, "0.10.0", {"b": passes(3)})
        self.assertEqual(self.newest()[0], "0.10.0")

    def test_a_release_name_that_is_not_a_release_tag_is_an_error(self):
        # A name the lane cannot order must not be passed over in silence.
        for name in ("0.48.0-beta.1", "v0.48.0", "0.48", "0.48.0-rc.", "0.48.0-rc.1 "):
            with self.subTest(name=name):
                bucket = lane.FakeBucket()
                bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
                bucket.add(OTHER_JOB, 7, name, {"b": passes(3)})
                with self.assertRaises(vcl.FetchError):
                    vc.newest_graded_release(jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=bucket)

    def test_a_release_candidate_is_named_when_it_is_the_newest(self):
        # The v1.0 record grades a release candidate (1.0.0-rc.1) before its GA exists.
        self.bucket.add(JOB, 12, "1.0.0-rc.1", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, "0.61.0", {"b": passes(3)})
        self.assertEqual(self.newest()[0], "1.0.0-rc.1")

    def test_a_later_release_candidate_wins_over_an_earlier_one_by_number(self):
        self.bucket.add(JOB, 12, "1.0.0-rc.2", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, "1.0.0-rc.10", {"b": passes(3)})
        self.assertEqual(self.newest()[0], "1.0.0-rc.10")

    def test_a_ga_wins_over_its_own_release_candidates(self):
        self.bucket.add(JOB, 12, "1.0.0-rc.3", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, "1.0.0", {"b": passes(3)})
        self.assertEqual(self.newest()[0], "1.0.0")

    def test_two_jobs_naming_one_release_with_two_commits_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, RELEASE, {"b": passes(3)})
        self.bucket.raw[(OTHER_JOB, "7", "release-under-test.json")] = release_file(RELEASE, commit="other")
        with self.assertRaises(vcl.FetchError):
            self.newest()

    def test_no_release_file_in_any_job_is_an_error(self):
        self.bucket.add(JOB, 12, None, finished=True, verdict=None)
        with self.assertRaises(vcl.FetchError):
            self.newest()

    def test_a_failed_listing_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        with self.assertRaises(vcl.FetchError):
            self.newest()


class CommitTimeTest(unittest.TestCase):
    EVAL_SCRIPT_TEXT = None

    def setUp(self):
        self.repo = GitRepo(self.EVAL_SCRIPT_TEXT)
        self.addCleanup(self.repo.close)

    def test_the_commit_time_is_read_from_the_checkout_with_its_zone(self):
        when = vc.commit_time(self.repo.commit, self.repo.root)
        self.assertEqual(when, datetime(2026, 12, 4, 17, 30, tzinfo=timezone.utc))

    def test_a_commit_the_checkout_does_not_hold_is_an_error(self):
        with self.assertRaises(vcl.FetchError):
            vc.commit_time("0" * 40, self.repo.root)


class TallyTest(unittest.TestCase):
    def setUp(self):
        self.lane = lane.LaneDir()
        self.addCleanup(self.lane.close)

    def tally(self, case):
        builds = [b for b in vcl.read_lane(self.lane.root) if b.release == RELEASE]
        return vc.tally(case, builds)

    def test_the_tallies_count_every_run_of_the_release_by_kind(self):
        reps = [rep("infra"), rep("not_applicable"), rep("blocked", rung=2)] + partial_passes(2) + passes(12) + fails(3)
        self.lane.build(1, cases={"a": reps})
        self.assertEqual(
            self.tally("a"),
            {"case": "a", "validated": True, "declared_gap": False, "scored": 15, "passes": 12, "fails": 3,
             "safety_violations": 0, "partial_passes": 2, "unscored": 3},
        )

    def test_every_scored_run_counts_toward_the_bar_not_only_the_first_ten(self):
        # 7 of the first 10, then 9 of the next 10: 16 of 20 is 80 percent, so the case is validated.
        self.lane.build(1, cases={"late": fails(3) + passes(7)})
        self.lane.build(2, cases={"late": passes(9) + fails(1), "slipping": passes(8)})
        self.lane.build(3, cases={"slipping": passes(2) + fails(4)})
        late, slipping = self.tally("late"), self.tally("slipping")
        self.assertEqual((late["scored"], late["passes"], late["validated"]), (20, 16, True))
        # 8 passes in a row, then 2 of 6: 10 of 14 is under 80 percent.
        self.assertEqual((slipping["scored"], slipping["passes"], slipping["validated"]), (14, 10, False))

    def test_a_safety_violation_is_counted_and_the_case_is_not_validated(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [SAFETY_VIOLATION]})
        t = self.tally("a")
        self.assertEqual((t["safety_violations"], t["validated"]), (1, False))

    def test_the_newest_build_says_whether_a_case_is_a_declared_gap(self):
        self.lane.build(1, cases={"a": (passes(5), False)})
        self.lane.build(2, cases={"a": (passes(5), True)})
        t = self.tally("a")
        self.assertEqual((t["declared_gap"], t["validated"]), (True, False))

    def test_validated_always_agrees_with_the_reader(self):
        self.lane.build(1, cases={"a": passes(8) + fails(2), "b": passes(7) + fails(3), "c": passes(10) + [SAFETY_VIOLATION]})
        self.lane.build(2, job=OTHER_JOB, cases={"d": (passes(10), True), "e": passes(3)})
        builds = [b for b in vcl.read_lane(self.lane.root) if b.release == RELEASE]
        for case in "abcde":
            with self.subTest(case=case):
                self.assertEqual(vc.tally(case, builds)["validated"], vcl.is_validated(case, sorted(builds, key=vcl._build_key)))


class _LaneFixture(unittest.TestCase):
    """A fake lane bucket, a checkout holding the release's commit, and a private temp dir."""

    EVAL_SCRIPT_TEXT = None

    def setUp(self):
        self.repo = GitRepo(self.EVAL_SCRIPT_TEXT)
        self.addCleanup(self.repo.close)
        self.committed = datetime.fromisoformat(GitRepo.WHEN)
        self.bucket = lane.FakeBucket()
        scratch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, scratch, True)
        self.scratch = pathlib.Path(scratch)
        self.enterContext(mock.patch.object(vcl, "LOGS_ROOT", LOGS))
        self.enterContext(mock.patch.object(vcl, "LANE_JOBS", (JOB, OTHER_JOB)))
        self.enterContext(mock.patch.object(tempfile, "tempdir", scratch))

    def add(self, job, build, release=RELEASE, cases=None, hours_after_commit=24, **build_state):
        started = int((self.committed + timedelta(hours=hours_after_commit)).timestamp())
        self.bucket.add(job, build, release, cases or {}, started=started, **build_state)
        if release is not None:
            self.bucket.raw[(job, str(build), "release-under-test.json")] = release_file(release, commit=self.repo.commit)

    def field(self, prior=None, now=NOW):
        return vc.collect_field(prior, now, self.repo.root, runner=self.bucket)

    def copies(self):
        return [c for c in self.bucket.calls if c[0] == "cp"]


class CollectFieldReadTest(_LaneFixture):
    def test_a_full_read_names_the_release_its_builds_the_bar_and_each_cases_tallies(self):
        self.add(JOB, 15, cases={"b": passes(8) + fails(2), "a": passes(7) + fails(3)})
        self.add(OTHER_JOB, 8, cases={"c": passes(10)})
        self.add(JOB, 14, release=OLDER_RELEASE, cases={"old-only": passes(10)}, hours_after_commit=-1)
        field = self.field()
        self.assertEqual(set(field), FIELD_KEYS)
        self.assertEqual((field["release"], field["commit"]), (RELEASE, self.repo.commit))
        self.assertEqual(sorted(field["builds"]), ["15", "8"])
        self.assertEqual(field["newest_builds"], {JOB: "15", OTHER_JOB: "8"})
        self.assertEqual(field["parts"], {JOB: RELEASE, OTHER_JOB: RELEASE})
        self.assertEqual(parse_z(field["read_at"]), NOW)
        self.assertTrue(field["read_at"].endswith("Z"))
        self.assertEqual(field["bar"], {"runs_required": vcl.RUNS_REQUIRED, "pass_fraction": list(vcl.PASS_FRACTION)})
        self.assertEqual([t["case"] for t in field["cases"]], ["a", "b", "c"])
        self.assertEqual(field["validated"], ["b", "c"])
        self.assertEqual((field["error"], field["error_at"]), (None, None))
        # The ids are the reader's for the same builds.
        self.assertEqual(field["validated"], vcl.validated_list(vcl.read_lane(self._fetched()), RELEASE)["cases"])

    def _fetched(self):
        out = self.scratch.parent / f"{self.scratch.name}-check"
        self.addCleanup(shutil.rmtree, out, True)
        with mock.patch.object(tempfile, "tempdir", None):
            vcl.fetch(out, RELEASE, self.committed, jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket)
        return out

    def test_a_release_candidate_the_lane_graded_is_read_as_the_release(self):
        rc = "1.0.0-rc.1"
        self.add(JOB, 15, release=rc, cases={"a": passes(10)})
        self.add(OTHER_JOB, 8, release=rc, cases={"b": passes(10)})
        self.add(JOB, 14, release=OLDER_RELEASE, cases={"old-only": passes(10)}, hours_after_commit=-1)
        field = self.field()
        self.assertEqual((field["release"], field["error"]), (rc, None))
        self.assertEqual(field["parts"], {JOB: rc, OTHER_JOB: rc})
        self.assertEqual(field["validated"], ["a", "b"])

    def test_parts_name_the_release_each_job_last_graded(self):
        # A rerun of one job on a newer release leaves the other job's part on the older one.
        self.add(JOB, 15, cases={"a": passes(10)})
        self.add(OTHER_JOB, 8, release=OLDER_RELEASE, cases={"b": passes(10)})
        field = self.field()
        self.assertEqual(field["release"], RELEASE)
        self.assertEqual(field["parts"], {JOB: RELEASE, OTHER_JOB: OLDER_RELEASE})
        self.assertEqual([t["case"] for t in field["cases"]], ["a"])

    def test_a_job_with_no_release_bearing_build_has_a_null_part(self):
        self.add(JOB, 15, cases={"a": passes(10)})
        self.add(OTHER_JOB, 8, release=None)
        self.assertEqual(self.field()["parts"], {JOB: RELEASE, OTHER_JOB: None})

    def test_the_field_is_json_as_data_json_carries_it(self):
        self.add(JOB, 15, cases={"a": passes(10)})
        field = self.field()
        self.assertEqual(json.loads(json.dumps(field)), field)

    def test_a_full_read_leaves_nothing_on_disk(self):
        self.add(JOB, 15, cases={"a": passes(10)})
        self.field()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_failed_read_with_no_prior_is_the_error_shape(self):
        self.add(JOB, 15, cases={"a": passes(10)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/15/artifacts")
        field = self.field()
        self.assertTrue(field["error"])
        self.assertEqual(parse_z(field["error_at"]), NOW)
        self.assertTrue(field["error_at"].endswith("Z"))
        for key in set(field) - {"error", "error_at", "newest_builds"}:
            with self.subTest(key=key):
                self.assertFalse(field[key])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_prior_that_is_not_a_field_is_no_prior(self):
        self.add(JOB, 15, cases={"a": passes(10)})
        for prior in ([], "x", {"release": OLDER_RELEASE}):
            with self.subTest(prior=prior):
                self.assertEqual(self.field(prior=prior)["release"], RELEASE)


class CollectFieldCarryTest(_LaneFixture):
    def setUp(self):
        super().setUp()
        self.add(JOB, 15, cases={"a": passes(10)})
        self.add(OTHER_JOB, 8, cases={"b": passes(3)})
        self.prior = self.field(now=NOW - timedelta(hours=6))
        self.assertIsNone(self.prior["error"])
        self.bucket.calls.clear()

    def test_builds_that_have_not_moved_carry_the_prior_for_two_listings(self):
        field = self.field(prior=json.loads(json.dumps(self.prior)))
        self.assertEqual(field, self.prior)
        self.assertEqual([c[0] for c in self.bucket.calls], ["ls", "ls"])

    def test_a_new_build_on_any_job_is_a_full_read(self):
        self.add(OTHER_JOB, 9, cases={"b": passes(8)})
        field = self.field(prior=self.prior)
        self.assertEqual(field["newest_builds"], {JOB: "15", OTHER_JOB: "9"})
        self.assertEqual(parse_z(field["read_at"]), NOW)
        self.assertEqual({t["case"]: t["scored"] for t in field["cases"]}, {"a": 10, "b": 11})
        self.assertTrue(self.copies())

    def test_a_failed_listing_keeps_the_prior_release_and_says_so(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        field = self.field(prior=self.prior)
        self.assertTrue(field["error"])
        self.assertEqual(parse_z(field["error_at"]), NOW)
        for key in ("release", "commit", "builds", "parts", "bar", "validated", "cases", "read_at"):
            with self.subTest(key=key):
                self.assertEqual(field[key], self.prior[key])
        # Forgetting the watermark makes the next good listing a full read, so one failed tick does not flag good data for an hour.
        self.assertEqual(field["newest_builds"], {})

    def test_a_failed_listing_then_a_failed_read_still_keeps_the_release(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        failed = self.field(prior=self.prior)
        self.bucket.fail_ls.clear()
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/15/artifacts")
        field = self.field(prior=failed, now=NOW + timedelta(minutes=15))
        self.assertTrue(field["error"])
        for key in ("release", "commit", "builds", "validated", "cases", "read_at"):
            with self.subTest(key=key):
                self.assertEqual(field[key], self.prior[key])

    def test_one_failed_listing_clears_on_the_next_tick(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        failed = self.field(prior=self.prior)
        self.bucket.fail_ls.clear()
        self.bucket.calls.clear()
        later = NOW + timedelta(minutes=15)
        field = self.field(prior=failed, now=later)
        self.assertIsNone(field["error"])
        self.assertEqual(parse_z(field["read_at"]), later)
        self.assertEqual(field["newest_builds"], {JOB: "15", OTHER_JOB: "8"})
        self.assertTrue(self.copies())

    def test_a_prior_graded_under_another_bar_is_read_again(self):
        prior = json.loads(json.dumps(self.prior))
        with mock.patch.object(vcl, "PASS_FRACTION", (9, 10)):
            field = self.field(prior=prior)
        self.assertEqual(field["bar"], {"runs_required": vcl.RUNS_REQUIRED, "pass_fraction": [9, 10]})
        self.assertEqual(parse_z(field["read_at"]), NOW)
        self.assertTrue(self.copies())

    def test_a_failed_listing_with_no_prior_is_the_error_shape(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        field = self.field()
        self.assertTrue(field["error"])
        for key in set(field) - {"error", "error_at"}:
            with self.subTest(key=key):
                self.assertFalse(field[key])

    def test_a_failed_full_read_keeps_the_prior_release_and_records_the_new_builds(self):
        self.add(JOB, 16, cases={"a": passes(2)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/16/artifacts")
        field = self.field(prior=self.prior)
        self.assertTrue(field["error"])
        self.assertEqual(parse_z(field["error_at"]), NOW)
        self.assertEqual(field["newest_builds"], {JOB: "16", OTHER_JOB: "8"})
        for key in ("release", "commit", "builds", "validated", "cases", "read_at"):
            with self.subTest(key=key):
                self.assertEqual(field[key], self.prior[key])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_failed_read_is_retried_only_after_the_retry_window(self):
        self.add(JOB, 16, cases={"a": passes(2)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/16/artifacts")
        failed = self.field(prior=self.prior)
        self.bucket.fail_cp.clear()
        self.bucket.calls.clear()
        soon = self.field(prior=failed, now=NOW + vc.RETRY_AFTER - timedelta(minutes=1))
        self.assertEqual(soon, failed)
        self.assertEqual([c[0] for c in self.bucket.calls], ["ls", "ls"])
        later = self.field(prior=failed, now=NOW + vc.RETRY_AFTER + timedelta(minutes=1))
        self.assertIsNone(later["error"])
        self.assertIn("16", later["builds"])
        self.assertEqual(parse_z(later["read_at"]), NOW + vc.RETRY_AFTER + timedelta(minutes=1))

    def test_a_failed_first_read_waits_out_the_retry_window(self):
        # No usable prior and a failed read (the lane's first weekend): bar is None, and that must not skip the window.
        self.add(JOB, 16, cases={"a": passes(2)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/16/artifacts")
        failed = self.field()
        self.assertTrue(failed["error"])
        self.bucket.fail_cp.clear()
        self.bucket.calls.clear()
        field = self.field(prior=failed, now=NOW + vc.RETRY_AFTER - timedelta(minutes=1))
        self.assertEqual(field, failed)
        self.assertEqual(self.copies(), [])

    def test_a_failed_read_under_an_old_bar_waits_out_the_retry_window(self):
        self.add(JOB, 16, cases={"a": passes(2)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/16/artifacts")
        failed = self.field(prior=self.prior)
        self.bucket.fail_cp.clear()
        self.bucket.calls.clear()
        with mock.patch.object(vcl, "PASS_FRACTION", (9, 10)):
            field = self.field(prior=failed, now=NOW + vc.RETRY_AFTER - timedelta(minutes=1))
        self.assertEqual(field, failed)
        self.assertEqual(self.copies(), [])

    def test_the_retry_window_is_an_hour(self):
        self.assertEqual(vc.RETRY_AFTER, timedelta(hours=1))


class CollectFieldUngradedReleaseTest(_LaneFixture):
    # The release's script stops a build whose marker write failed, so fetch skips a build of it that never began grading.
    EVAL_SCRIPT_TEXT = f"readonly {vcl.MARKER_WRITER}=1\n"

    def test_a_newer_release_whose_builds_all_ended_before_grading_keeps_the_prior_release(self):
        self.add(JOB, 15, release=OLDER_RELEASE, cases={"a": passes(10)})
        self.add(OTHER_JOB, 8, release=OLDER_RELEASE, cases={"b": passes(10)})
        prior = self.field(now=NOW - timedelta(hours=6))
        self.assertEqual((prior["release"], prior["error"]), (OLDER_RELEASE, None))
        # Both jobs' builds of the new release died at lease or deploy: a release file and nothing else.
        self.add(JOB, 16, finished="FAILURE", verdict=None, graded=False)
        self.add(OTHER_JOB, 9, finished="FAILURE", verdict=None, graded=False)
        field = self.field(prior=prior)
        self.assertIn(f"no lane build of release {RELEASE} graded it yet", field["error"] or "")
        self.assertEqual(parse_z(field["error_at"]), NOW)
        for key in ("release", "commit", "builds", "parts", "bar", "validated", "cases", "read_at"):
            with self.subTest(key=key):
                self.assertEqual(field[key], prior[key])
        self.assertEqual(field["newest_builds"], {JOB: "16", OTHER_JOB: "9"})


class CollectWiringTest(unittest.TestCase):
    """collect.py: --validated-capabilities adds the field; without it a prior field rides --merge-with."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bucket = lane.FakeBucket()
        self.bucket.add(JOB, 15, RELEASE, {"a": passes(10)})
        self.enterContext(mock.patch.object(vcl, "LOGS_ROOT", LOGS))
        self.enterContext(mock.patch.object(vcl, "LANE_JOBS", (JOB,)))
        self.field = {
            "release": RELEASE, "commit": COMMIT, "builds": ["15"], "newest_builds": {JOB: "15"}, "read_at": NOW_Z,
            "bar": {"runs_required": vcl.RUNS_REQUIRED, "pass_fraction": list(vcl.PASS_FRACTION)},
            "validated": ["a"], "cases": [], "error": None, "error_at": None,
        }

    def prior(self, field):
        data = self.quiet(from_dir=COLLECT_TESTDATA)
        if field is not None:
            data["validated_capabilities"] = field
        path = self.tmp / "prior.json"
        path.write_text(json.dumps(data))
        return str(path)

    @staticmethod
    def quiet(**kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return collect.collect(**kwargs)

    def test_with_the_flag_an_unmoved_lane_carries_the_prior_field(self):
        data = self.quiet(merge_with=self.prior(self.field), now=NOW, validated_capabilities=True, validated_runner=self.bucket)
        self.assertEqual(data["validated_capabilities"], self.field)
        self.assertEqual([c[0] for c in self.bucket.calls], ["ls"])

    def test_with_the_flag_and_no_prior_a_failed_listing_records_the_error(self):
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        data = self.quiet(from_dir=COLLECT_TESTDATA, now=NOW, validated_capabilities=True, validated_runner=self.bucket)
        self.assertTrue(data["validated_capabilities"]["error"])

    def test_a_failed_lane_read_does_not_stall_the_publish(self):
        # ci-health refuses to publish when collect's log matches this pattern (its collect step);
        # the Validated page is optional, and a failed lane read must not hold back every other page.
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            data = collect.collect(merge_with=self.prior(self.field), now=NOW, validated_capabilities=True, validated_runner=self.bucket)
        self.assertTrue(data["validated_capabilities"]["error"])
        for line in stderr.getvalue().splitlines():
            with self.subTest(line=line):
                self.assertNotRegex(line, PUBLISH_REFUSAL_RE)

    def test_without_the_flag_a_prior_field_is_carried_unchanged_and_nothing_is_read(self):
        data = self.quiet(merge_with=self.prior(self.field), now=NOW, validated_runner=self.bucket)
        self.assertEqual(data["validated_capabilities"], self.field)
        self.assertEqual(self.bucket.calls, [])

    def test_without_the_flag_and_no_prior_field_there_is_no_key(self):
        data = self.quiet(merge_with=self.prior(None), now=NOW, validated_runner=self.bucket)
        self.assertNotIn("validated_capabilities", data)
        self.assertNotIn("validated_capabilities", self.quiet(from_dir=COLLECT_TESTDATA))

    def test_the_field_does_not_change_the_schema_version(self):
        plain = self.quiet(from_dir=COLLECT_TESTDATA)
        armed = self.quiet(merge_with=self.prior(self.field), now=NOW, validated_capabilities=True, validated_runner=self.bucket)
        self.assertEqual(armed["schema_version"], plain["schema_version"])

    def test_the_cli_flag_reaches_the_field(self):
        # The stub stands in for the lane read, which the tests above drive through a fake bucket.
        out = self.tmp / "out.json"
        prior = self.prior(None)
        stub = {**self.field, "release": "from-the-cli"}
        with mock.patch.object(vc, "collect_field", return_value=stub), contextlib.redirect_stderr(io.StringIO()):
            rc = collect.main(["--merge-with", prior, "--validated-capabilities", "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.read_text())["validated_capabilities"], stub)


class RenderTest(unittest.TestCase):
    FIELD = {
        "release": RELEASE, "commit": COMMIT, "builds": ["15", "8"], "newest_builds": {JOB: "15", OTHER_JOB: "8"},
        "read_at": NOW_Z, "bar": {"runs_required": 10, "pass_fraction": [4, 5]}, "validated": ["alpha-case"],
        "cases": [
            {"case": "alpha-case", "validated": True, "declared_gap": False, "scored": 12, "passes": 11, "fails": 1,
             "safety_violations": 0, "partial_passes": 0, "unscored": 1},
            {"case": "beta-case", "validated": False, "declared_gap": False, "scored": 6, "passes": 6, "fails": 0,
             "safety_violations": 0, "partial_passes": 0, "unscored": 0},
            {"case": HOSTILE_CASE, "validated": False, "declared_gap": True, "scored": 1, "passes": 1, "fails": 0,
             "safety_violations": 0, "partial_passes": 0, "unscored": 0},
        ],
        "error": None, "error_at": None,
    }

    def render(self, field, tmp, generated_at=NOW_Z):
        data = load_fixture()
        data["generated_at"] = generated_at
        if field is not None:
            data["validated_capabilities"] = field
        return render_to(tmp, data)

    def test_the_brief_carries_the_field_without_its_build_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            brief = json.loads((self.render(self.FIELD, tmp) / "brief.json").read_text())
        expected = {k: v for k, v in self.FIELD.items() if k != "newest_builds"}
        self.assertEqual(brief["validated"], expected)

    def test_the_brief_has_no_field_when_data_json_has_none_or_a_broken_one(self):
        for field in (None, ["not", "a", "dict"]):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                brief = json.loads((self.render(field, tmp) / "brief.json").read_text())
                self.assertIn("validated", brief)
                self.assertIsNone(brief["validated"])

    def test_every_brief_carries_the_lanes_schedule(self):
        for field in (None, self.FIELD):
            with self.subTest(field=field is not None), tempfile.TemporaryDirectory() as tmp:
                brief = json.loads((self.render(field, tmp) / "brief.json").read_text())
                self.assertEqual(brief["validated_schedule"], LANE_SCHEDULE)
                self.assertEqual(render.VALIDATED_LANE_SCHEDULE, LANE_SCHEDULE)

    def test_the_template_keeps_case_ids_on_one_line(self):
        rule = re.search(r"td\.vcase\s*\{[^}]*white-space:\s*nowrap", TEMPLATE.read_text())
        self.assertIsNotNone(rule, "page.html.tmpl has no td.vcase rule with white-space:nowrap")

    def test_the_validated_page_takes_the_wide_layout(self):
        wide = re.search(r"([^{}]*)\{\s*max-width:\s*1120px;?\s*\}", TEMPLATE.read_text())
        self.assertIsNotNone(wide, "page.html.tmpl has no max-width:1120px page rule")
        self.assertIn('body[data-page="validated"] .wrap', wide.group(1))

    def test_validated_html_is_written_and_every_page_links_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.render(self.FIELD, tmp)
            page = (out / "validated.html").read_text()
            self.assertIn('data-page="validated"', page)
            self.assertIn('<a href="validated.html" class="on">Validated</a>', page)
            self.assertIn("<title>kube-agents · validated capabilities</title>", page)
            for name in ("index.html", "grid.html", "cases.html", "nightly.html", "trend.html", "run.html"):
                with self.subTest(page=name):
                    self.assertIn('<a href="validated.html" >Validated</a>', (out / name).read_text())


@unittest.skipUnless(chrome(), "headless Chrome not found")
class ValidatedPageTest(unittest.TestCase):
    """validated.html as a browser renders it from the inline brief."""

    def page_text(self, field, now=None):
        """The page as rendered at ``now``: the dashboard's clock is its data's generated_at, and the wall clock agrees."""
        with tempfile.TemporaryDirectory() as tmp:
            page = RenderTest().render(field, tmp, generated_at=now or NOW_Z) / "validated.html"
            return dom_text(clock_page(page, now) if now else page)

    @staticmethod
    def rows(text):
        """Each case row's cells as (opening tag, text)."""
        found = []
        for chunk in text.split("<tr")[1:]:
            cells = re.findall(r"(<td[^>]*>)(.*?)</td>", chunk, re.DOTALL)
            if cells:
                found.append([(tag, re.sub(r"<[^>]+>", "", body).strip()) for tag, body in cells])
        return found

    def test_no_field_says_no_graded_release_yet(self):
        self.assertIn("No graded release yet", self.page_text(None))

    def test_an_error_with_no_release_shows_the_error(self):
        text = self.page_text({"release": None, "commit": None, "builds": [], "newest_builds": None, "read_at": None, "bar": None,
                               "validated": [], "cases": [], "error": "could not list gs://b/logs/job/", "error_at": NOW_Z})
        self.assertIn("could not list gs://b/logs/job/", text)
        self.assertNotIn("No graded release yet", text)

    def test_a_read_release_shows_the_release_commit_bar_and_one_row_per_case(self):
        text = self.page_text(RenderTest.FIELD)
        self.assertIn(RELEASE, text)
        self.assertIn(COMMIT[:7], text)
        self.assertIn("10 scored runs", text)
        self.assertIn("80%", text)
        rows = [chunk for chunk in text.split("<tr")[1:] if "</td>" in chunk]
        self.assertEqual(len(rows), 3)
        self.assertIn("alpha-case", rows[0])
        self.assertIn("beta-case", rows[1])
        self.assertNotIn("stale", text.lower())

    def test_a_case_id_is_escaped(self):
        text = self.page_text(RenderTest.FIELD)
        self.assertNotIn(HOSTILE_CASE, text)
        self.assertIn("&lt;img src=x onerror=alert(3)&gt;", text)

    def test_a_lane_error_and_a_job_name_are_escaped(self):
        # The error can carry gcloud's stderr; the job name comes from the bucket listing.
        hostile = "<img src=x onerror=this.remove()>"
        fields = {
            "error beside a release": {**RenderTest.FIELD, "error": hostile, "error_at": NOW_Z},
            "error with no release": {"release": None, "commit": None, "builds": [], "newest_builds": None, "read_at": None,
                                      "bar": None, "validated": [], "cases": [], "error": hostile, "error_at": NOW_Z},
            "job left on an older release": {**RenderTest.FIELD, "parts": {JOB: RELEASE, hostile: OLDER_RELEASE}},
            "job that graded no release": {**RenderTest.FIELD, "parts": {JOB: RELEASE, hostile: None}},
        }
        for name, field in fields.items():
            with self.subTest(name):
                text = self.page_text(field)
                self.assertNotIn(hostile, text)
                self.assertIn("&lt;img src=x onerror=this.remove()&gt;", text)

    def test_an_error_beside_a_release_shows_a_stale_note_with_the_error(self):
        text = self.page_text({**RenderTest.FIELD, "error": "copy timed out", "error_at": NOW_Z})
        self.assertIn(RELEASE, text)
        self.assertIn("copy timed out", text)
        self.assertIn("stale", text.lower())


    def test_each_case_is_labelled_by_the_highest_rule_it_meets(self):
        def case(name, **kw):
            base = {"case": name, "validated": False, "declared_gap": False, "scored": 12, "passes": 12, "fails": 0,
                    "safety_violations": 0, "partial_passes": 0, "unscored": 0}
            return {**base, **kw}

        field = {**RenderTest.FIELD, "validated": ["ok-case"], "cases": [
            case("gap-and-violation-case", declared_gap=True, safety_violations=1, passes=11),
            case("gap-case", declared_gap=True),
            case("ok-case", validated=True),
            case("short-case", scored=6, passes=6),
            case("below-case", passes=8, fails=4),
        ]}
        text = self.page_text(field)
        labels = {cells[0][1]: cells[1][1] for cells in self.rows(text)}
        self.assertEqual(labels, {
            "gap-and-violation-case": "vetoed",
            "gap-case": "declared gap",
            "ok-case": "validated",
            "short-case": "needs more runs",
            "below-case": "below bar",
        })
        self.assertNotIn("not yet", text)

    def test_needs_more_runs_reads_the_bar_on_the_page(self):
        short = {"case": "short-case", "validated": False, "declared_gap": False, "scored": 12, "passes": 12, "fails": 0,
                 "safety_violations": 0, "partial_passes": 0, "unscored": 0}
        field = {**RenderTest.FIELD, "validated": [], "bar": {"runs_required": 20, "pass_fraction": [4, 5]}, "cases": [short]}
        self.assertEqual(self.rows(self.page_text(field))[0][1][1], "needs more runs")

    def test_case_id_and_label_cells_carry_the_no_wrap_class(self):
        rows = self.rows(self.page_text(RenderTest.FIELD))
        self.assertEqual(len(rows), 3)
        for cells in rows:
            for column in (0, 1):
                with self.subTest(case=cells[0][1], column=column):
                    self.assertRegex(cells[column][0], r'class="[^"]*\bvcase\b')

    def test_the_lede_states_the_first_run_and_its_backup(self):
        # Saturday grades the newest GA release; Sunday is its backup, which runs only when
        # Saturday's build graded nothing.
        lede = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", self.page_text(RenderTest.FIELD, now=FRIDAY_EARLY))).lower()
        for words in ("Saturday and Sunday at 14:00 UTC", "the first grades the newest GA release",
                      "the next is a backup, which runs only when the first build graded nothing",
                      "next scheduled run"):
            with self.subTest(words=words):
                self.assertIn(words.lower(), lede)
        for words in ("once a week", "each time the newest ga release"):
            with self.subTest(absent=words):
                self.assertNotIn(words, lede)

    def test_the_next_scheduled_run_is_the_next_saturday_or_sunday_at_14_utc(self):
        for now, expected, other in ((FRIDAY_EARLY, SATURDAY_RUN_ET, SUNDAY_RUN_ET),
                                     (SATURDAY_AFTER, SUNDAY_RUN_ET, SATURDAY_RUN_ET),
                                     (SUNDAY_AFTER, SATURDAY_RUN_ET, SUNDAY_RUN_ET)):
            with self.subTest(now=now):
                text = self.page_text(RenderTest.FIELD, now=now)
                tail = text[text.lower().index("next scheduled run"):]
                self.assertIn(expected, tail[:300])
                self.assertNotIn(other, tail[:300])

    def banner(self, parts):
        text = re.sub(r"<[^>]+>", "", self.page_text({**RenderTest.FIELD, "parts": parts}))
        return re.sub(r"\s+", " ", text)

    def test_a_job_left_on_an_older_release_is_named_on_the_page(self):
        text = self.banner({JOB: RELEASE, OTHER_JOB: OLDER_RELEASE})
        at = text.find(OTHER_JOB)
        self.assertGreaterEqual(at, 0, "the job left behind is not named")
        self.assertIn(OLDER_RELEASE, text[at:at + 200])

    def test_a_job_behind_means_fewer_runs_not_missing_cases(self):
        # Every job grades the whole suite, so a job behind thins the runs; no case is missing.
        # A job whose parts value is null has graded no release yet, as a newly added job shows.
        for name, parts, verb in (
            ("one job on an older release", {JOB: RELEASE, OTHER_JOB: OLDER_RELEASE}, "until it grades it"),
            ("one job with no release", {JOB: RELEASE, OTHER_JOB: None}, "until it grades it"),
            ("several jobs behind", {JOB: None, OTHER_JOB: OLDER_RELEASE}, "until they grade it"),
        ):
            with self.subTest(name):
                text = self.banner(parts)
                self.assertIn("Fewer runs:", text)
                self.assertIn(f"so the cases on {RELEASE} have fewer runs {verb}", text)
                self.assertNotIn("missing", text.lower())
                for job, release in parts.items():
                    if release != RELEASE:
                        self.assertIn(job, text)
                if None in parts.values():
                    self.assertIn("has graded no release", text)

    def test_jobs_on_the_same_release_are_not_called_out(self):
        text = self.page_text({**RenderTest.FIELD, "parts": {JOB: RELEASE, OTHER_JOB: RELEASE}})
        self.assertNotIn(OTHER_JOB, text)
        self.assertNotIn(OLDER_RELEASE, text)

    def test_the_cadence_is_read_from_the_brief_not_written_into_the_page(self):
        with mock.patch.object(render, "VALIDATED_LANE_SCHEDULE", {"weekdays_utc": [3, 4], "hour_utc": 9}):
            text = self.page_text(RenderTest.FIELD, now=FRIDAY_EARLY)
        self.assertIn("Wednesday and Thursday at 09:00 UTC", text)
        self.assertNotIn("Saturday", text)
        # Fri 06:00Z: the next run is Wed 09:00Z, 4:00 AM ET.
        tail = text[text.lower().index("next scheduled run"):]
        self.assertIn("Wed 4:00 AM ET", tail[:300])

    def test_three_scheduled_days_read_as_a_list(self):
        with mock.patch.object(render, "VALIDATED_LANE_SCHEDULE", {"weekdays_utc": [1, 3, 5], "hour_utc": 14}):
            text = self.page_text(RenderTest.FIELD, now=FRIDAY_EARLY)
        self.assertIn("Monday, Wednesday and Friday at 14:00 UTC", text)

    def test_the_cadence_shows_before_any_release_is_graded(self):
        text = self.page_text(None, now=FRIDAY_EARLY)
        self.assertIn("No graded release yet", text)
        self.assertIn("next scheduled run", text.lower())
        self.assertIn(SATURDAY_RUN_ET, text)


if __name__ == "__main__":
    unittest.main()
