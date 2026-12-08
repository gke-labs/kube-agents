# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for scripts/eval_front_door_nightly.py, the nightly front-door compare step (#6539)."""

from __future__ import annotations

import fnmatch
import io
import json
import sys
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_front_door_nightly as nightly

PREFIX = "gs://bucket/logs"
JOB = "ci-platform"
NOW = 1_000_000.0
TONIGHT = "200"
LAST_NIGHT = "100"
HOUR = 3600.0


# What gcloud storage prints for an absence, by verb (read from real calls).
NO_OBJECTS = "ERROR: (gcloud.storage.ls) One or more URLs matched no objects."
NO_OBJECT = "ERROR: (gcloud.storage.{verb}) The following URLs matched no objects or files:\n{url}"
DENIED = "ERROR: (gcloud.storage) HTTPError 403: the caller does not have storage.objects.list access"


class FakeBucket:
    """A bucket as a dict of object url to text, behind the gcloud calls the
    step makes. ``fail`` maps a verb, or a url, to the stderr of a failure
    that is not an absence; ``cp_limit`` caps how many objects one cp
    delivers, with a non-zero exit when it cut the copy short."""

    def __init__(self, objects: dict[str, str], *, fail: dict[str, str] | None = None, cp_limit: int | None = None) -> None:
        self.objects = dict(objects)
        self.fail = fail or {}
        self.cp_limit = cp_limit
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> tuple[int, str, str]:
        self.calls.append(list(args))
        verb, rest = args[1], args[2:]
        for key in (verb, rest[0]):
            if key in self.fail:
                return 1, "", self.fail[key]
        if verb == "ls":
            pattern = rest[0]
            if pattern.endswith("/"):
                found = sorted({pattern + url[len(pattern) :].split("/", 1)[0] + "/" for url in self.objects if url.startswith(pattern)})
            else:
                found = sorted(url for url in self.objects if fnmatch.fnmatchcase(url, pattern))
            return (0, "\n".join(found) + "\n", "") if found else (1, "", NO_OBJECTS)
        if verb == "cat":
            if rest[0] in self.objects:
                return 0, self.objects[rest[0]], ""
            return 1, "", NO_OBJECT.format(verb=verb, url=rest[0])
        if verb == "cp":
            source, target = rest
            matched = sorted(url for url in self.objects if fnmatch.fnmatchcase(url, source))
            delivered = matched if self.cp_limit is None else matched[: self.cp_limit]
            for url in delivered:
                Path(target, url.rsplit("/", 1)[-1]).write_text(self.objects[url], encoding="utf-8")
            if not matched:
                return 1, "", NO_OBJECT.format(verb=verb, url=source)
            return (0, "", "") if delivered == matched else (1, "", "ERROR: the copy was cut short")
        raise AssertionError(f"unexpected gcloud call: {args}")


def case(name: str, passes: int, scored: int) -> str:
    return json.dumps({"case": name, "passes": passes, "scored": scored})


def platform_build(build: str, started: float, cases: dict[str, tuple[int, int]], *, finished: bool = True) -> dict[str, str]:
    base = f"{PREFIX}/{JOB}/{build}"
    objects = {
        f"{base}/started.json": json.dumps({"timestamp": started, "repo-commit": "a" * 40}),
        f"{base}/artifacts/front-door.txt": "requested=platform\nresolved=platform\n",
    }
    if finished:
        objects[f"{base}/finished.json"] = json.dumps({"timestamp": started + HOUR, "result": "SUCCESS"})
    for name, (passes, scored) in cases.items():
        objects[f"{base}/artifacts/case-{name}.json"] = case(name, passes, scored)
    return objects


class NightlyCompareTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = Path(tmp.name, "artifacts")
        self.session.mkdir()
        self.out = self.session / "front-door-ab"
        (self.session / "front-door.txt").write_text("requested=session\nresolved=session\n", encoding="utf-8")
        self.slept: list[float] = []

    def session_case(self, name: str, passes: int, scored: int) -> None:
        (self.session / f"case-{name}.json").write_text(case(name, passes, scored), encoding="utf-8")

    def run_step(self, bucket: FakeBucket, *, clock=lambda: NOW, wait_seconds: float = 0.0) -> tuple[str, str, str]:
        result = nightly.compare_night(
            logs_prefix=PREFIX,
            platform_job=JOB,
            session_artifacts=self.session,
            out_dir=self.out,
            window_seconds=20 * HOUR,
            wait_seconds=wait_seconds,
            gcloud=bucket,
            clock=clock,
            sleep=self.slept.append,
        )
        return (
            result,
            (self.out / "report.md").read_text(encoding="utf-8"),
            (self.out / "exit-code.txt").read_text(encoding="utf-8"),
        )

    def test_same_cases_passing_on_both_doors_exits_zero(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "0")
        self.assertEqual(code, "0\n")
        self.assertIn(f"`{JOB}` build {TONIGHT}, result SUCCESS, commit aaaaaaaaa", report)
        self.assertIn("| `kept` | same | 3/3 | 3/3 |", report)

    def test_a_case_lost_on_the_session_door_is_recorded_as_exit_one(self) -> None:
        self.session_case("lost", 0, 3)
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"lost": (3, 3), "kept": (3, 3)}))
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "1")
        self.assertEqual(code, "1\n")
        self.assertIn("| `lost` | regression | 3/3 | 0/3 |", report)

    def test_the_newest_build_inside_the_window_is_run_a(self) -> None:
        self.session_case("kept", 3, 3)
        objects = platform_build(LAST_NIGHT, NOW - 29 * HOUR, {"kept": (0, 3)})
        objects.update(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        _, report, _ = self.run_step(FakeBucket(objects))
        self.assertIn(f"build {TONIGHT}", report)
        self.assertNotIn(f"build {LAST_NIGHT}", report)

    def test_last_nights_build_alone_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(LAST_NIGHT, NOW - 29 * HOUR, {"kept": (3, 3)}))
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertEqual(code, "not-run\n")
        self.assertIn("no build of `ci-platform` started in the last 20 hours", report)

    def test_an_empty_job_folder_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        result, report, _ = self.run_step(FakeBucket({}))
        self.assertEqual(result, "not-run")
        self.assertIn("no build of `ci-platform` started in the last 20 hours", report)

    def test_a_listing_that_fails_is_not_reported_as_no_build(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}), fail={"ls": DENIED})
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertEqual(code, "not-run\n")
        self.assertIn(f"Not compared: could not list {PREFIX}/{JOB}/: {DENIED}", report)
        self.assertNotIn("no build of", report)

    def test_a_finished_read_that_fails_is_not_reported_as_unfinished(self) -> None:
        self.session_case("kept", 3, 3)
        finished_url = f"{PREFIX}/{JOB}/{TONIGHT}/finished.json"
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}), fail={finished_url: DENIED})
        result, report, _ = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertIn(f"Not compared: could not read {finished_url}: {DENIED}", report)
        self.assertNotIn("had not finished", report)

    def test_a_partial_copy_of_run_a_is_not_compared(self) -> None:
        # With `lost` missing from run A the compare would call it b-only and exit 0.
        self.session_case("lost", 0, 3)
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"lost": (3, 3), "kept": (3, 3)}), cp_limit=1)
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertEqual(code, "not-run\n")
        self.assertIn("Not compared: copied 1 of the 2 case hand-offs", report)
        self.assertNotIn("b-only", report)

    def test_a_copy_that_reports_success_with_a_file_missing_is_not_compared(self) -> None:
        self.session_case("lost", 0, 3)
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"lost": (3, 3), "kept": (3, 3)}), cp_limit=1)
        quiet = lambda args: (0, "", "") if args[1] == "cp" and bucket(args)[0] else bucket(args)
        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=quiet, clock=lambda: NOW, sleep=self.slept.append,
        )
        self.assertEqual(result, "not-run")
        self.assertIn("Not compared: copied 1 of the 2 case hand-offs", (self.out / "report.md").read_text(encoding="utf-8"))

    def test_a_copy_that_fails_with_every_file_there_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        pattern = f"{PREFIX}/{JOB}/{TONIGHT}/artifacts/case-*.json"
        loud = lambda args: (bucket(args) and (1, "", DENIED)) if args[1:3] == ["cp", pattern] else bucket(args)
        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=loud, clock=lambda: NOW, sleep=self.slept.append,
        )
        self.assertEqual(result, "not-run")
        self.assertIn(f"Not compared: copied 1 of the 1 case hand-offs of {PREFIX}/{JOB}/{TONIGHT}: {DENIED}", (self.out / "report.md").read_text(encoding="utf-8"))

    def test_an_unexpected_error_still_leaves_a_report(self) -> None:
        self.session_case("kept", 3, 3)

        def broken(args):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=broken, clock=lambda: NOW, sleep=self.slept.append,
        )
        self.assertEqual(result, "not-run")
        self.assertEqual((self.out / "exit-code.txt").read_text(encoding="utf-8"), "not-run\n")
        self.assertIn("Not compared: the step failed (UnicodeDecodeError:", (self.out / "report.md").read_text(encoding="utf-8"))

    def test_a_platform_run_that_graded_nothing_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        result, report, _ = self.run_step(FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {})))
        self.assertEqual(result, "not-run")
        self.assertIn("the platform run graded no case", report)

    def test_an_optional_file_that_did_not_come_is_noted_with_why(self) -> None:
        self.session_case("kept", 3, 3)
        objects = platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)})
        started_url = f"{PREFIX}/{JOB}/{TONIGHT}/started.json"
        bucket = FakeBucket(objects)
        # The read of started.json that picks the build succeeds; its copy fails.
        real = bucket.__call__
        bucket_call = lambda args: (1, "", DENIED) if args[1] == "cp" and args[2] == started_url else real(args)
        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=bucket_call, clock=lambda: NOW, sleep=self.slept.append,
        )
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertEqual(result, "0")
        self.assertIn("Note: run A is without eval-grading.log (absent), started.json (the copy failed).", report)

    def test_a_front_door_record_whose_copy_failed_is_not_compared(self) -> None:
        # Without the record the compare would take run A for a platform run unchecked.
        self.session_case("kept", 3, 3)
        front_door_url = f"{PREFIX}/{JOB}/{TONIGHT}/artifacts/front-door.txt"
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}), fail={front_door_url: DENIED})
        result, report, _ = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertIn(f"Not compared: could not copy {front_door_url}: {DENIED}", report)

    def test_a_platform_run_without_a_front_door_record_is_compared(self) -> None:
        self.session_case("kept", 3, 3)
        objects = platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)})
        del objects[f"{PREFIX}/{JOB}/{TONIGHT}/artifacts/front-door.txt"]
        result, report, _ = self.run_step(FakeBucket(objects))
        self.assertEqual(result, "0")
        self.assertIn("front-door.txt (absent)", report)

    def test_hand_offs_still_uploading_are_waited_for(self) -> None:
        # finished.json is there, the last hand-off is not yet: listed alone,
        # `lost` would be missing from run A and read as b-only, exit 0.
        self.session_case("lost", 0, 3)
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        late_url = f"{PREFIX}/{JOB}/{TONIGHT}/artifacts/case-lost.json"

        def sleep(seconds: float) -> None:
            self.slept.append(seconds)
            bucket.objects[late_url] = case("lost", 3, 3)

        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=bucket, clock=lambda: NOW, sleep=sleep,
        )
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertEqual(result, "1")
        self.assertEqual(self.slept, [30.0, 30.0])
        self.assertIn("| `lost` | regression | 3/3 | 0/3 |", report)

    def test_a_listing_that_never_settles_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))

        def sleep(seconds: float) -> None:
            self.slept.append(seconds)
            bucket.objects[f"{PREFIX}/{JOB}/{TONIGHT}/artifacts/case-more-{len(self.slept)}.json"] = case("more", 3, 3)

        result = nightly.compare_night(
            logs_prefix=PREFIX, platform_job=JOB, session_artifacts=self.session, out_dir=self.out,
            window_seconds=20 * HOUR, wait_seconds=0.0, gcloud=bucket, clock=lambda: NOW, sleep=sleep,
        )
        self.assertEqual(result, "not-run")
        self.assertEqual(self.slept, [30.0] * 4)
        self.assertIn("was still changing after 5 reads", (self.out / "report.md").read_text(encoding="utf-8"))

    def test_run_gcloud_reads_a_missing_binary_as_a_failed_command(self) -> None:
        original = nightly.subprocess.run

        def missing(*args, **kwargs):
            raise FileNotFoundError("gcloud")

        nightly.subprocess.run = missing
        self.addCleanup(lambda: setattr(nightly.subprocess, "run", original))
        code, out, err = nightly.run_gcloud(["storage", "ls", PREFIX])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("gcloud", err)

    def test_only_the_newest_builds_are_read_and_other_folders_are_skipped(self) -> None:
        self.session_case("kept", 3, 3)
        objects = {f"{PREFIX}/{JOB}/latest-build.txt": TONIGHT, f"{PREFIX}/{JOB}/not-a-build/started.json": "{}"}
        for build in ("300", "400", "500"):
            objects[f"{PREFIX}/{JOB}/{build}/started.json"] = "not json"
        objects.update(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        bucket = FakeBucket(objects)
        result, report, _ = self.run_step(bucket)
        self.assertEqual(result, "not-run")
        self.assertIn("no build of `ci-platform` started in the last 20 hours", report)
        read = [call[2] for call in bucket.calls if call[1] == "cat"]
        self.assertEqual(read, [f"{PREFIX}/{JOB}/{build}/started.json" for build in ("500", "400", "300")])

    def test_waits_for_the_platform_build_to_finish(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}, finished=False))
        finished_url = f"{PREFIX}/{JOB}/{TONIGHT}/finished.json"
        ticks = iter([NOW, NOW, NOW, NOW + 300, NOW + 600])

        def clock() -> float:
            now = next(ticks)
            if now >= NOW + 300:
                bucket.objects[finished_url] = json.dumps({"result": "FAILURE"})
            return now

        result, report, _ = self.run_step(bucket, clock=clock, wait_seconds=HOUR)
        self.assertEqual(result, "0")
        # Two polls for finished.json, then one pause between the two listings of the hand-offs.
        self.assertEqual(self.slept, [300.0, 300.0, 30.0])
        self.assertIn("result FAILURE", report)

    def test_the_last_sleep_stops_at_the_deadline(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}, finished=False))
        ticks = iter([NOW, NOW, NOW, NOW + 300, NOW + 420])
        result, _, _ = self.run_step(bucket, clock=lambda: next(ticks), wait_seconds=420.0)
        self.assertEqual(result, "not-run")
        self.assertEqual(self.slept, [300.0, 120.0])

    def test_main_caps_the_wait_and_reads_once_on_a_spent_budget(self) -> None:
        self.session_case("kept", 3, 3)
        seen: list[float] = []
        original = nightly.compare_night
        nightly.compare_night = lambda **kwargs: seen.append(kwargs["wait_seconds"]) or "not-run"
        self.addCleanup(lambda: setattr(nightly, "compare_night", original))
        base = ["--platform-job", JOB, "--session-artifacts", str(self.session), "--out-dir", str(self.out)]
        with redirect_stdout(io.StringIO()):
            for minutes in ("-30", "45", "900"):
                self.assertEqual(nightly.main([*base, "--wait-minutes", minutes]), 0)
        self.assertEqual(seen, [0.0, 45 * 60.0, 180 * 60.0])

    def test_a_build_that_never_finishes_is_not_compared(self) -> None:
        self.session_case("kept", 3, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}, finished=False))
        result, report, code = self.run_step(bucket, wait_seconds=0.0)
        self.assertEqual(result, "not-run")
        self.assertEqual(code, "not-run\n")
        self.assertIn(f"build {TONIGHT} had not finished after 0 minutes", report)
        self.assertEqual(self.slept, [])

    def test_a_session_run_with_no_case_is_not_compared_and_does_not_wait(self) -> None:
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}, finished=False))
        result, report, code = self.run_step(bucket, wait_seconds=HOUR)
        self.assertEqual(result, "not-run")
        self.assertEqual(code, "not-run\n")
        self.assertIn("This run has no case-*.json hand-off", report)
        self.assertEqual(bucket.calls, [])
        self.assertEqual(self.slept, [])

    def test_a_run_the_compare_refuses_is_recorded_with_its_reason(self) -> None:
        # Every session case is unscored: the compare exits 2 and says why.
        self.session_case("kept", 0, 0)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        result, report, code = self.run_step(bucket)
        self.assertEqual(result, "2")
        self.assertEqual(code, "2\n")
        self.assertIn("ERROR: no case of run A was graded on run B", report)

    def test_different_commits_are_noted(self) -> None:
        self.session_case("kept", 3, 3)
        (self.session / "baseline-append.jsonl").write_text(json.dumps({"commit": "b" * 40}) + "\n", encoding="utf-8")
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"kept": (3, 3)}))
        _, report, _ = self.run_step(bucket)
        self.assertIn("commit bbbbbbbbb", report)
        self.assertIn("Note: the two runs graded different commits.", report)

    def test_main_exits_zero_whatever_the_compare_found(self) -> None:
        self.session_case("lost", 0, 3)
        bucket = FakeBucket(platform_build(TONIGHT, NOW - 5 * HOUR, {"lost": (3, 3)}))
        original = nightly.run_gcloud, nightly.time.time, nightly.time.sleep
        nightly.run_gcloud, nightly.time.time, nightly.time.sleep = bucket, lambda: NOW, self.slept.append
        self.addCleanup(lambda: setattr(nightly, "run_gcloud", original[0]))
        self.addCleanup(lambda: setattr(nightly.time, "time", original[1]))
        self.addCleanup(lambda: setattr(nightly.time, "sleep", original[2]))
        with redirect_stdout(io.StringIO()):
            code = nightly.main(
                ["--platform-job", JOB, "--session-artifacts", str(self.session), "--out-dir", str(self.out), "--logs-prefix", PREFIX]
            )
        self.assertEqual(code, 0)
        self.assertEqual(self.slept, [30.0])
        self.assertEqual((self.out / "exit-code.txt").read_text(encoding="utf-8"), "1\n")

    def test_main_refuses_a_command_line_without_its_arguments(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(nightly.main([]), 2)


if __name__ == "__main__":
    unittest.main()
