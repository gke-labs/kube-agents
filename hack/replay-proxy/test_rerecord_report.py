"""The re-record report: claims per day, their builds' lease time, and the served share around each."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest

import rerecord_report as R
from test_rerecord_gate import FakeBuckets, day, snowflake

CACHE = "replay-cache-bucket"
SHADOW = "replay-shadow-bucket"
LOGS = "prow-logs-bucket"
LOGS_ROOT = f"gs://{LOGS}/logs"
JOB = "ci-kube-agents-replay-rerecord"
# 2026-12-15 12:00 UTC.
NOON = 1_797_336_000.0
HOUR = 3600
DAY = 24 * HOUR
ROOT = "1" * 64 + "-" + "2" * 16
RERECORD_JOB = {"name": JOB, "mode": "next", "forge": "github", "commit": "d" * 40}
NIGHTLY_JOB = dict(RERECORD_JOB, name="ci-kube-agents-eval-nightly")
CASES = ("probe-a",)


class FakeStorage(FakeBuckets):
    """FakeBuckets plus `cat`, which Prow's started.json and finished.json are read with."""

    def __call__(self, kind, cmd, timeout, input=None, env=None):
        args = cmd[2:]
        if args[0] == "cat" and kind not in self.fail:
            self.calls.append((kind, list(cmd)))
            bucket, key = self._split(args[1])
            path = os.path.join(self.root, bucket, key)
            if not os.path.exists(path):
                return subprocess.CompletedProcess(cmd, 1, b"", b"ERROR: The following URLs matched no objects")
            with open(path, "rb") as handle:
                return subprocess.CompletedProcess(cmd, 0, handle.read(), b"")
        return super().__call__(kind, cmd, timeout, input=input, env=env)


class ReportTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.storage = FakeStorage(root)
        self.now = NOON

    def collect(self, days=7):
        return R.Report(cache_bucket=CACHE, shadow_bucket=SHADOW, run=self.storage, days=days, logs_root=LOGS_ROOT,
                        cases=CASES, clock=lambda: self.now).collect()

    def patch(self, name, value):
        """Set a module constant for this test only."""
        self.addCleanup(setattr, R, name, getattr(R, name))
        setattr(R, name, value)

    def cases_file(self):
        path = os.path.join(self.storage.root, "cases.txt")
        with open(path, "w") as handle:
            handle.write("# listed\n" + "\n".join(CASES) + "\n")
        return path

    def claim(self, build, created, root=ROOT):
        body = {"build": build, "created": created, "reason": "new_root", "root": root, "agent": "platform"}
        self.storage.put(CACHE, f"rerecord-claims/{build}.json", json.dumps(body), created)

    def prow(self, build, started, finished=None, passed=True, result=None):
        self.storage.put(LOGS, f"logs/{JOB}/{build}/started.json", json.dumps({"timestamp": int(started)}), started)
        if finished is not None:
            doc = {"timestamp": int(finished), "passed": passed, "result": result or ("SUCCESS" if passed else "FAILURE")}
            self.storage.put(LOGS, f"logs/{JOB}/{build}/finished.json", json.dumps(doc), finished)

    def publish(self, build, created, ms=1, job=RERECORD_JOB, case="probe-a"):
        body = {"build": build, "objects": {}, "runs": [{"case": case, "rep": 1, "outcome": "pass"}], "job": job}
        self.storage.put(CACHE, f"replay-cache/builds/{build}/publish-{ms}.json", json.dumps(body), created)

    def rerecord(self, claimed, run_seconds=HOUR, published_after=10 * 60, finished=True):
        """A claim at `claimed`, its Prow build, and its first publish record `published_after` later."""
        build = snowflake(claimed - 60)
        self.claim(build, claimed)
        self.prow(build, claimed - 60, claimed - 60 + run_seconds if finished else None)
        if published_after is not None:
            self.publish(build, claimed + published_after)
        return build

    def presubmit(self, started, served, missed=0, tokens=100, mode="replay", build=None, seq=1, kind="presubmit",
                  unlisted=False):
        """A presubmit build's segment: `served` served and `missed` missed requests, each its own conversation.

        `unlisted`: every miss is REPLAY_SERVE_CASES sending an unlisted case live.
        """
        build = build or snowflake(started)
        lines = []
        for i in range(served + missed):
            extra = {"eval_run": "run-1/other-case/1", "miss": {"role": "case_not_served"}} if unlisted else {}
            lines.append(json.dumps({**extra,
                "event": "replay_shadow_request", "mode": mode, "ts": started + i, "request_id": f"r{seq}-{i}",
                "served": i < served, "prompt_tokens": tokens, "fingerprint": f"{i:064x}",
                "diag_settings_hash": "a" * 64, "diag_message_hashes": [f"{seq:08x}{i:08x}"],
                "job": {"kind": kind, "build": build, "project": "p", "pr": "7"}}))
        key = f"replay-shadow/presubmit/{day(started)}/{build}/logs/pod-1000-{seq:06d}.jsonl"
        self.storage.put(SHADOW, key, "\n".join(lines) + "\n", started + 1800)
        return build

    # ─── Claims and builds ───────────────────────────────────────────────────

    def test_no_claims_gives_a_zero_row_per_day_and_no_rerecords(self):
        report = self.collect(days=3)
        self.assertEqual(report["rerecords"], [])
        self.assertEqual([d["rerecords"] for d in report["per_day"]], [0, 0, 0, 0])
        self.assertEqual(report["per_day"][-1]["day"], day(NOON))
        self.assertEqual(report["excluded"], R.EXCLUDED)

    def test_a_finished_rerecord_reports_finished_minus_started_as_its_lease(self):
        build = self.rerecord(NOON - 5 * HOUR, run_seconds=5400)
        report = self.collect()
        (row,) = report["rerecords"]
        self.assertEqual((row["build"], row["status"], row["lease_seconds"]), (build, R.PASSED, 5400.0))
        self.assertEqual(row["root"], ROOT[:R.ROOT_SHOWN_CHARS])
        self.assertEqual(report["per_day"][-1]["lease_seconds"], 5400.0)

    def test_a_failed_and_an_aborted_build_keep_their_lease_and_result(self):
        failed = snowflake(NOON - 6 * HOUR)
        self.claim(failed, NOON - 6 * HOUR)
        self.prow(failed, NOON - 6 * HOUR, NOON - 5 * HOUR, passed=False)
        aborted = snowflake(NOON - 4 * HOUR)
        self.claim(aborted, NOON - 4 * HOUR)
        self.prow(aborted, NOON - 4 * HOUR, NOON - 4 * HOUR + 600, passed=False, result="ABORTED")
        rows = {r["build"]: r for r in self.collect()["rerecords"]}
        self.assertEqual((rows[failed]["status"], rows[failed]["lease_seconds"]), (R.FAILED, 3600.0))
        self.assertEqual((rows[aborted]["status"], rows[aborted]["lease_seconds"]), (R.ABORTED, 600.0))

    def test_a_build_time_that_is_not_finite_or_runs_backwards_is_unreadable(self):
        for name, finished_raw in (("NaN", "NaN"), ("Infinity", "Infinity"), ("before started", str(int(NOON - 2 * HOUR)))):
            with self.subTest(name):
                self.setUp()
                build = snowflake(NOON - HOUR)
                self.claim(build, NOON - HOUR)
                self.prow(build, NOON - HOUR)
                self.storage.put(LOGS, f"logs/{JOB}/{build}/finished.json",
                                 '{"timestamp": %s, "passed": true}' % finished_raw, NOON)
                with self.assertRaises(R.ReportError) as caught:
                    self.collect()
                self.assertEqual(caught.exception.args, (R.BUILD_RECORD_UNREADABLE, R.PHASE_BUILDS))

    def test_a_logs_root_without_a_valid_bucket_is_refused(self):
        for root in ("gs://", "gs:///logs", "gs://bad bucket/logs", "gs://Upper/logs"):
            with self.subTest(root), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                R.main(["--cache-bucket", CACHE, "--shadow-bucket", SHADOW, "--logs-root", root,
                        "--cases-file", self.cases_file()], run=self.storage, clock=lambda: self.now)

    def test_a_running_rerecord_has_no_lease_time_and_counts_as_running(self):
        self.rerecord(NOON - HOUR, finished=False)
        report = self.collect()
        (row,) = report["rerecords"]
        self.assertEqual((row["status"], row["lease_seconds"], row["finished"]), (R.RUNNING, None, None))
        today = report["per_day"][-1]
        self.assertEqual((today["rerecords"], today["lease_seconds"], today[R.RUNNING]), (1, 0.0, 1))

    def test_two_rerecords_on_one_day_and_one_the_next_sum_per_utc_day(self):
        self.rerecord(NOON - DAY - 2 * HOUR, run_seconds=1000)
        self.rerecord(NOON - DAY - HOUR, run_seconds=2000)
        self.rerecord(NOON - HOUR, run_seconds=4000)
        per_day = {d["day"]: d for d in self.collect()["per_day"]}
        self.assertEqual((per_day[day(NOON - DAY)]["rerecords"], per_day[day(NOON - DAY)]["lease_seconds"]), (2, 3000.0))
        self.assertEqual((per_day[day(NOON)]["rerecords"], per_day[day(NOON)]["lease_seconds"]), (1, 4000.0))

    def test_a_claim_with_no_build_and_no_records_is_no_build_and_has_no_sides(self):
        build = snowflake(NOON - HOUR)
        self.claim(build, NOON - HOUR)
        report = self.collect()
        (row,) = report["rerecords"]
        self.assertEqual((row["status"], row["lease_seconds"], row["published"]), (R.NO_BUILD, None, None))
        self.assertEqual((row["before"], row["after"]), (None, None))
        self.assertEqual(report["per_day"][-1][R.NO_BUILD], 1)

    def test_records_of_another_job_under_the_claims_build_are_not_its_publish(self):
        build = self.rerecord(NOON - 2 * HOUR, published_after=None)
        self.publish(build, NOON - HOUR, job=NIGHTLY_JOB)
        (row,) = self.collect()["rerecords"]
        self.assertIsNone(row["published"])

    def test_a_claim_older_than_the_days_is_left_out(self):
        self.rerecord(NOON - 2 * DAY - 1)
        self.rerecord(NOON - 2 * DAY + 1)
        self.assertEqual(len(self.collect(days=2)["rerecords"]), 1)

    # ─── The served share around each ────────────────────────────────────────

    def test_served_share_before_and_after_with_thin_samples(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(claimed - 3 * HOUR, served=1, missed=3)
        self.presubmit(claimed + 2 * HOUR, served=3, missed=1, seq=2)
        self.presubmit(claimed + 3 * HOUR, served=4, seq=3)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["before"]["runs"], row["before"]["requests"], row["before"]["served_token_percent"]),
                         (1, 4, 25.0))
        self.assertEqual((row["after"]["runs"], row["after"]["requests"], row["after"]["served_token_percent"]),
                         (2, 8, 87.5))

    def test_a_side_whose_only_build_summarize_leaves_out_has_no_share_not_zero(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(claimed + HOUR, served=0, missed=3, unlisted=True)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["requests"], row["after"]["served_token_percent"]),
                         (0, 0, None))

    def test_a_later_publish_record_leaves_the_first_as_the_anchor(self):
        published = NOON - 6 * HOUR
        build = self.rerecord(published, published_after=0)
        self.publish(build, published + HOUR, ms=2)
        self.presubmit(published + HOUR / 2, served=1)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["published"], row["before"]["end"], row["after"]["start"]),
                         (R.iso(published), R.iso(published), R.iso(published)))
        self.assertEqual(row["after"]["runs"], 1)

    def test_a_side_with_no_runs_has_no_share(self):
        self.rerecord(NOON - 6 * HOUR, published_after=0)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["before"]["runs"], row["before"]["served_token_percent"]), (0, None))

    def test_shadow_mode_and_other_kinds_lines_are_not_counted(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(claimed + HOUR, served=0, missed=4, mode="shadow")
        self.presubmit(claimed + 2 * HOUR, served=0, missed=4, kind="nightly", seq=2)
        self.presubmit(claimed + 3 * HOUR, served=2, seq=3)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["served_token_percent"]), (1, 100.0))

    def test_the_window_bounds(self):
        published = NOON - 30 * HOUR
        self.rerecord(published, published_after=0)
        self.presubmit(published - 24 * HOUR - 1, served=0, missed=1, seq=1)
        self.presubmit(published - 24 * HOUR, served=1, seq=2)
        self.presubmit(published - 1, served=1, seq=3)
        self.presubmit(published, served=0, missed=1, seq=4)
        self.presubmit(published + 24 * HOUR - 1, served=0, missed=1, seq=5)
        self.presubmit(published + 24 * HOUR, served=1, seq=6)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["before"]["runs"], row["before"]["served_token_percent"]), (2, 100.0))
        self.assertEqual((row["after"]["runs"], row["after"]["served_token_percent"]), (2, 0.0))
        self.assertEqual(row["after"]["end"], R.iso(published + 24 * HOUR))

    def test_the_next_rerecord_ends_the_after_side_and_starts_its_own_before(self):
        first = NOON - 20 * HOUR
        second = NOON - 10 * HOUR
        self.rerecord(first, published_after=0)
        self.rerecord(second, published_after=0)
        self.presubmit(second - HOUR, served=1, seq=1)
        self.presubmit(second + HOUR, served=0, missed=1, seq=2)
        rows = self.collect()["rerecords"]
        self.assertEqual(rows[0]["after"]["end"], R.iso(second))
        self.assertEqual(rows[0]["after"]["served_token_percent"], 100.0)
        self.assertEqual(rows[1]["before"]["start"], R.iso(first))
        self.assertEqual(rows[1]["after"]["served_token_percent"], 0.0)

    def test_a_nightly_first_record_between_the_before_bound_and_the_publish_cuts_the_before_side(self):
        published = NOON - 6 * HOUR
        nightly = published - 10 * HOUR
        self.rerecord(published, published_after=0)
        self.publish("2100", nightly, job=NIGHTLY_JOB)
        self.publish("2100", nightly + 2 * HOUR, ms=2, job=NIGHTLY_JOB)
        self.presubmit(nightly - HOUR, served=0, missed=1, seq=1)
        self.presubmit(nightly + HOUR, served=1, seq=2)
        (row,) = self.collect()["rerecords"]
        self.assertEqual(row["before"]["start"], R.iso(nightly))
        self.assertEqual((row["before"]["runs"], row["before"]["served_token_percent"]), (1, 100.0))

    def test_a_nightly_first_record_after_the_publish_cuts_the_after_side(self):
        published = NOON - 12 * HOUR
        self.rerecord(published, published_after=0)
        self.publish("2100", published + 4 * HOUR, job=NIGHTLY_JOB)
        (row,) = self.collect()["rerecords"]
        self.assertEqual(row["after"]["end"], R.iso(published + 4 * HOUR))

    def test_a_nightly_recorded_before_the_days_still_cuts_the_first_before_side(self):
        published = NOON - 20 * HOUR
        self.rerecord(published, published_after=0)
        self.publish("2100", NOON - 30 * HOUR, job=NIGHTLY_JOB)
        (row,) = self.collect(days=1)["rerecords"]
        self.assertEqual(row["before"]["start"], R.iso(NOON - 30 * HOUR))

    def test_a_record_of_an_unlisted_case_or_another_mode_does_not_cut(self):
        published = NOON - 6 * HOUR
        self.rerecord(published, published_after=0)
        self.publish("2100", published - 3 * HOUR, job=NIGHTLY_JOB, case="other-case")
        self.publish("2200", published - 2 * HOUR, job=dict(NIGHTLY_JOB, mode="today"))
        (row,) = self.collect()["rerecords"]
        self.assertEqual(row["before"]["start"], R.iso(published - 24 * HOUR))

    def test_a_rerecord_claimed_before_the_days_that_published_inside_them_cuts_the_next_before_side(self):
        early_publish = NOON - DAY + HOUR
        self.rerecord(NOON - DAY - HOUR, published_after=2 * HOUR)
        self.rerecord(NOON - 6 * HOUR, published_after=0)
        rows = self.collect(days=1)["rerecords"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["before"]["start"], R.iso(early_publish))

    def test_windows_are_bounded_by_now(self):
        (_, before_end), (after_start, after_end) = R.windows(NOON - HOUR, None, None, NOON)
        self.assertEqual((before_end, after_start, after_end), (NOON - HOUR, NOON - HOUR, NOON))

    def segment_reads(self):
        """The stdin of every `cp -I` the report made to read objects: the URLs it copied."""
        return [text for kind, text in self.storage.inputs if kind == "read_segments"]

    def test_a_build_over_the_byte_cap_is_unread_and_counted(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        build = self.presubmit(claimed + HOUR, served=2)
        old = R.MAX_BYTES_PER_BUILD
        R.MAX_BYTES_PER_BUILD = 10
        self.addCleanup(setattr, R, "MAX_BYTES_PER_BUILD", old)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["unread_builds"]), (0, 1))
        self.assertFalse([text for text in self.segment_reads() if f"/{build}/" in text])

    def test_a_build_whose_later_segments_pass_the_report_budget_is_unread(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        build = self.presubmit(claimed + HOUR, served=1)
        self.presubmit(claimed + HOUR, served=50, build=build, seq=2)
        first = os.path.join(self.storage.root, SHADOW, f"replay-shadow/presubmit/{day(claimed + HOUR)}/{build}/logs/"
                                                       "pod-1000-000001.jsonl")
        self.patch("MAX_BYTES_PER_WINDOW", os.path.getsize(first))
        self.patch("FIRST_BYTES_PER_BUILD", os.path.getsize(first))
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["unread_builds"]), (0, 1))
        self.assertFalse([text for text in self.segment_reads() if "pod-1000-000002" in text])

    def test_a_build_whose_first_segment_passes_the_window_budget_is_unread_and_never_copied(self):
        newer = self.presubmit(NOON - HOUR, served=1, seq=1)
        older = self.presubmit(NOON - 2 * HOUR, served=1, seq=2)
        size = max(os.path.getsize(os.path.join(self.storage.root, SHADOW, key)) for key in self.storage.keys(SHADOW))
        self.patch("MAX_BYTES_PER_WINDOW", size)
        share = self.per_day(days=1)[day(NOON)]
        self.assertEqual((share["runs"], share["unread_builds"]), (1, 1))
        self.assertTrue([text for text in self.segment_reads() if f"/{newer}/" in text])
        self.assertFalse([text for text in self.segment_reads() if f"/{older}/" in text])

    def test_the_windows_byte_budgets_add_up_to_no_more_than_the_reports(self):
        for offset in range(4):
            self.presubmit(NOON - offset * DAY - HOUR, served=1, seq=2 * offset + 1)
            self.presubmit(NOON - offset * DAY - 2 * HOUR, served=1, seq=2 * offset + 2)
        size = max(os.path.getsize(os.path.join(self.storage.root, SHADOW, key)) for key in self.storage.keys(SHADOW))
        # Four day rows (--days 3) share a report budget of four segments: one build a day.
        self.patch("MAX_BYTES_PER_REPORT", 4 * size)
        shares = self.per_day(days=3)
        self.assertEqual([(s["runs"], s["unread_builds"]) for s in shares.values()], [(1, 1)] * 4)
        copied = sum(os.path.getsize(os.path.join(self.storage.root, SHADOW, url.split(f"gs://{SHADOW}/", 1)[1]))
                     for text in self.segment_reads() for url in text.split() if url.startswith(f"gs://{SHADOW}/"))
        self.assertLessEqual(copied, 4 * size)

    def test_a_build_whose_later_segments_pass_the_byte_cap_is_unread(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        build = self.presubmit(claimed + HOUR, served=1)
        self.presubmit(claimed + HOUR, served=50, build=build, seq=2)
        first = os.path.join(self.storage.root, SHADOW, f"replay-shadow/presubmit/{day(claimed + HOUR)}/{build}/logs/"
                                                       "pod-1000-000001.jsonl")
        old = R.MAX_BYTES_PER_BUILD, R.FIRST_BYTES_PER_BUILD
        R.MAX_BYTES_PER_BUILD = R.FIRST_BYTES_PER_BUILD = os.path.getsize(first)
        self.addCleanup(setattr, R, "MAX_BYTES_PER_BUILD", old[0])
        self.addCleanup(setattr, R, "FIRST_BYTES_PER_BUILD", old[1])
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["unread_builds"]), (0, 1))

    def test_builds_past_the_examined_cap_are_unread_and_counted(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(claimed + HOUR, served=1, seq=1)
        self.presubmit(claimed + 2 * HOUR, served=1, seq=2)
        self.presubmit(claimed + 3 * HOUR, served=1, seq=3)
        self.patch("MAX_BUILDS_EXAMINED_PER_WINDOW", 2)
        share = self.per_day()[day(NOON)]
        self.assertEqual((share["runs"], share["unread_builds"]), (2, 1))

    def test_a_build_whose_lines_summarize_leaves_out_is_no_run(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(claimed + HOUR, served=0, missed=3, unlisted=True, seq=1)
        self.presubmit(claimed + 2 * HOUR, served=2, seq=2)
        (row,) = self.collect()["rerecords"]
        self.assertEqual((row["after"]["runs"], row["after"]["requests"]), (1, 2))

    # ─── The served share per UTC day ────────────────────────────────────────

    def per_day(self, days=3):
        return {d["day"]: d["presubmits"] for d in self.collect(days=days)["per_day"]}

    def test_a_day_with_replaying_runs_and_no_claims_shows_its_share(self):
        yesterday = NOON - DAY
        self.presubmit(yesterday, served=3, missed=1, seq=1)
        self.presubmit(yesterday + HOUR, served=1, seq=2)
        share = self.per_day()[day(yesterday)]
        self.assertEqual((share["runs"], share["requests"], share["served_token_percent"]), (2, 5, 80.0))

    def test_a_day_with_no_replaying_runs_has_no_share_not_zero(self):
        self.presubmit(NOON - DAY, served=1)
        share = self.per_day()[day(NOON - 2 * DAY)]
        self.assertEqual((share["runs"], share["requests"], share["served_token_percent"]), (0, 0, None))

    def test_the_per_day_share_skips_shadow_mode_and_other_kinds_lines(self):
        self.presubmit(NOON - DAY, served=0, missed=4, mode="shadow", seq=1)
        self.presubmit(NOON - DAY + HOUR, served=0, missed=4, kind="nightly", seq=2)
        self.presubmit(NOON - DAY + 2 * HOUR, served=2, seq=3)
        share = self.per_day()[day(NOON - DAY)]
        self.assertEqual((share["runs"], share["served_token_percent"]), (1, 100.0))

    def test_a_run_started_at_midnight_counts_on_the_day_it_starts(self):
        midnight = NOON - 12 * HOUR
        self.presubmit(midnight, served=1, seq=1)
        self.presubmit(midnight - 1, served=0, missed=1, seq=2)
        shares = self.per_day()
        self.assertEqual((shares[day(midnight)]["runs"], shares[day(midnight)]["served_token_percent"]), (1, 100.0))
        self.assertEqual((shares[day(midnight - 1)]["runs"], shares[day(midnight - 1)]["served_token_percent"]),
                         (1, 0.0))
        self.assertEqual(shares[day(midnight)]["end"], R.iso(NOON))

    def test_a_build_on_the_day_and_a_side_is_read_once(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        build = self.presubmit(claimed + HOUR, served=2)
        report = self.collect()
        self.assertEqual(report["per_day"][-1]["presubmits"]["runs"], 1)
        self.assertEqual(report["rerecords"][0]["after"]["runs"], 1)
        self.assertEqual(len([text for text in self.segment_reads() if f"/{build}/" in text]), 1)

    def test_the_sides_byte_budgets_count_against_the_reports_too(self):
        published = NOON - 6 * HOUR
        self.rerecord(published, published_after=0)
        for i in range(6):
            self.presubmit(published - (i + 1) * 600, served=1, seq=i + 1)
            self.presubmit(published + (i + 1) * 600, served=1, seq=i + 11)
        size = max(os.path.getsize(os.path.join(self.storage.root, SHADOW, key)) for key in self.storage.keys(SHADOW))
        # Two day rows (--days 1) and the re-record's two sides share a report budget of four segments.
        self.patch("MAX_BYTES_PER_REPORT", 4 * size)
        self.collect(days=1)
        copied = sum(os.path.getsize(os.path.join(self.storage.root, SHADOW, url.split(f"gs://{SHADOW}/", 1)[1]))
                     for text in self.segment_reads() for url in text.split() if url.startswith(f"gs://{SHADOW}/"))
        self.assertLessEqual(copied, 4 * size)

    def test_each_day_has_its_own_examined_cap(self):
        claimed = NOON - 6 * HOUR
        self.rerecord(claimed, published_after=0)
        self.presubmit(NOON - DAY, served=1, seq=1)
        self.presubmit(NOON - DAY - HOUR, served=1, seq=2)
        self.presubmit(claimed + HOUR, served=1, seq=3)
        self.patch("MAX_BUILDS_EXAMINED_PER_WINDOW", 1)
        report = self.collect()
        per_day = {d["day"]: d["presubmits"] for d in report["per_day"]}
        self.assertEqual((per_day[day(NOON)]["runs"], per_day[day(NOON)]["unread_builds"]), (1, 0))
        self.assertEqual((per_day[day(NOON - DAY)]["runs"], per_day[day(NOON - DAY)]["unread_builds"]), (1, 1))
        self.assertEqual(report["rerecords"][0]["after"]["runs"], 1)
        # The before side has room for the build the day's cap left unread.
        self.assertEqual((report["rerecords"][0]["before"]["runs"], report["rerecords"][0]["before"]["unread_builds"]),
                         (2, 0))

    def test_a_week_heavier_than_one_cap_gives_every_day_a_share(self):
        # More replaying builds than the gate's 400-build cap, spread over the eight day rows.
        per_day = 60
        for offset in range(8):
            base = NOON - offset * DAY - 11 * HOUR
            for i in range(per_day):
                self.presubmit(base + i * 600, served=1, seq=offset * per_day + i)
        shares = self.per_day(days=7)
        self.assertEqual(len(shares), 8)
        for stamp, share in shares.items():
            self.assertEqual((stamp, share["runs"], share["unread_builds"]), (stamp, per_day, 0))

    def test_shadow_mode_builds_take_no_replaying_slot(self):
        for i in range(3):
            self.presubmit(NOON - HOUR - i * 60, served=0, missed=2, mode="shadow", seq=i + 1)
        self.presubmit(NOON - 3 * HOUR, served=1, seq=10)
        self.presubmit(NOON - 4 * HOUR, served=1, seq=11)
        self.presubmit(NOON - 5 * HOUR, served=1, seq=12)
        self.patch("MAX_REPLAYING_BUILDS_PER_WINDOW", 2)
        share = self.per_day(days=1)[day(NOON)]
        self.assertEqual((share["runs"], share["unread_builds"]), (2, 1))

    def test_shadow_mode_builds_still_count_as_examined(self):
        for i in range(3):
            self.presubmit(NOON - HOUR - i * 60, served=0, missed=2, mode="shadow", seq=i + 1)
        self.presubmit(NOON - 3 * HOUR, served=1, seq=10)
        self.patch("MAX_BUILDS_EXAMINED_PER_WINDOW", 3)
        share = self.per_day(days=1)[day(NOON)]
        self.assertEqual((share["runs"], share["unread_builds"]), (0, 1))

    # ─── Errors and output ───────────────────────────────────────────────────

    def test_a_read_error_names_its_class_and_phase_and_no_tool_text(self):
        self.rerecord(NOON - HOUR)
        self.storage.fail["read_build"] = "AccessDeniedException: 403 user@example.com lacks access"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = R.main(["--cache-bucket", CACHE, "--shadow-bucket", SHADOW, "--logs-root", LOGS_ROOT, "--json",
                             "--cases-file", self.cases_file()], run=self.storage, clock=lambda: self.now)
        self.assertEqual(status, R.EXIT_ERROR)
        failure = json.loads(out.getvalue())
        self.assertEqual(failure["phase"], R.PHASE_BUILDS)
        self.assertTrue(failure["error"].startswith("read_build_failed"))
        self.assertNotIn("example.com", out.getvalue())

    def test_a_failed_claims_listing_is_an_error(self):
        self.storage.fail["list_claims"] = None
        with self.assertRaises(R.ReportError) as caught:
            self.collect()
        self.assertEqual(caught.exception.args, ("list_claims_failed", R.PHASE_CLAIMS))

    def test_json_shape(self):
        self.rerecord(NOON - 6 * HOUR, published_after=0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = R.main(["--cache-bucket", CACHE, "--shadow-bucket", SHADOW, "--logs-root", LOGS_ROOT, "--json",
                             "--days", "2", "--cases-file", self.cases_file()], run=self.storage, clock=lambda: self.now)
        self.assertEqual(status, R.EXIT_OK)
        report = json.loads(out.getvalue())
        self.assertEqual(set(report), {"event", "now", "since", "days", "excluded", "window_hours", "per_day",
                                       "rerecords"})
        self.assertEqual(set(report["per_day"][0]), {"day", "rerecords", "lease_seconds", R.RUNNING, R.NO_BUILD,
                                                     "presubmits"})
        self.assertEqual(set(report["per_day"][0]["presubmits"]), {"start", "end", "runs", "requests",
                                                                   "served_token_percent", "unread_builds"})
        self.assertEqual(set(report["rerecords"][0]), {"build", "claimed", "day", "root", "agent", "status",
                                                       "started", "finished", "lease_seconds", "published",
                                                       "before", "after"})
        self.assertEqual(set(report["rerecords"][0]["after"]), {"start", "end", "runs", "requests",
                                                                "served_token_percent", "unread_builds"})

    def test_text_output_shows_the_table_and_each_rerecord(self):
        build = self.rerecord(NOON - 6 * HOUR, run_seconds=5400, published_after=0)
        self.presubmit(NOON - 2 * DAY, served=1)
        text = R.render(self.collect())
        self.assertIn(f"{day(NOON)}  1", text)
        self.assertIn("1h30m", text)
        self.assertIn("100.0% (1 runs)", text)
        self.assertIn(build, text)
        self.assertIn(f"published {R.iso(NOON - 6 * HOUR)}", text)

    def test_the_default_logs_root_is_the_nightlies(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts", "eval_dashboard",
                            "collect.py")
        with open(path, encoding="utf-8") as handle:
            self.assertIn(f'NIGHTLY_LOGS_ROOT = "{R.DEFAULT_LOGS_ROOT}"', handle.read())


if __name__ == "__main__":
    unittest.main()
