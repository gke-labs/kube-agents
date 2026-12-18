"""Which release a Validated Capabilities lane build grades, and whether a Sunday build skips.

Saturday's build grades the newest GA release. Sunday's build is its backup: it grades the
release Saturday graded, even when a newer GA was cut overnight, and it skips only when that
Saturday build is the job's latest build before this one, ran to its end, and reached a full
verdict, red or green. A later build (a Rerun) is what the CI health watch reads, so a skip
naming an older build would hide it. Any other day (a Rerun) grades the newest GA.

Run:
  python3 -m unittest discover -s tests -p 'test_validated_capabilities_release.py' -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "hack" / "validated_capabilities_release.py"

LOGS_ROOT = "gs://example-logs/logs"
JOB = "ci-kube-agents-validated-capabilities-3"
OLD_GA = "v0.56.0"
NEW_GA = "v0.57.0"
SUNDAY = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
SATURDAY_AFTERNOON = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
SATURDAY_LAST_SECOND = datetime(2026, 12, 12, 23, 59, 59, tzinfo=timezone.utc)
SUNDAY_MIDNIGHT = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)
LAST_SATURDAY = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
FRIDAY = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
SUNDAY_BUILD = "9000"
FULL_RED = {"outcome": "red"}
FULL_GREEN = {"outcome": "green"}
NO_OUTCOME = {}
PARTIAL = {"outcome": "red", "partial": True}
# The longest a Sunday may wait on one bucket read before treating it as absent.
MAX_READ_SECONDS = 300
# bench-gate writes a full verdict with this outcome when infrastructure lost every repetition.
NOT_EVALUATED = {"outcome": "not_evaluated"}
# Prow's finished.json result for a build that ran to its end, and for one that was stopped.
RAN_TO_ITS_END = "SUCCESS"
ABORTED = "ABORTED"
# Bucket.build's default: a build that started has finished, green.
_FINISHED_DEFAULT = object()
# Bytes that are not UTF-8, as a corrupt or binary object in the bucket returns them.
NOT_UTF8 = b"\xff\xfe{\x80"
# A stand-in for gsutil on PATH: `ls PREFIX` lists the child directories of PREFIX
# under $FAKE_BUCKET, `cat URL` prints the file; any other read fails, as gsutil does.
FAKE_GSUTIL = """#!/bin/sh
path="$FAKE_BUCKET/${2#gs://}"
case "$1" in
  ls) [ -d "$path" ] || exit 1; for d in "$path"/*/; do [ -d "$d" ] && echo "${2%/}/$(basename "$d")/"; done ;;
  cat) [ -f "$path" ] || exit 1; cat "$path" ;;
  *) exit 1 ;;
esac
"""


def load():
    spec = importlib.util.spec_from_file_location("validated_capabilities_release", SCRIPT)
    if spec is None or not SCRIPT.exists():
        raise AssertionError(f"{SCRIPT.relative_to(REPO_ROOT)} does not exist")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Bucket:
    """This job's builds in the logs bucket, read the way gsutil ls and cat return them."""

    def __init__(self):
        self.objects: dict[str, str] = {}
        self.reads = 0

    def build(self, build, *, started=None, release=None, verdict=None, job=JOB, raw=None, finished=_FINISHED_DEFAULT):
        """A build's objects. A build given `started` has a finished.json with result SUCCESS
        unless `finished` names another result, or is None for a build still running."""
        root = f"{LOGS_ROOT}/{job}/{build}"
        if started is not None:
            stamp = started if isinstance(started, str) else str(int(started.timestamp()))
            self.objects[f"{root}/started.json"] = stamp if isinstance(started, str) else json.dumps({"timestamp": int(stamp)})
        if finished is _FINISHED_DEFAULT:
            finished = RAN_TO_ITS_END if started is not None else None
        if finished is not None:
            self.objects[f"{root}/finished.json"] = json.dumps({"timestamp": 0, "passed": finished == RAN_TO_ITS_END, "result": finished})
        if release is not None:
            self.objects[f"{root}/artifacts/release-under-test.json"] = json.dumps({"release": release, "commit": "abc"})
        if verdict is not None:
            self.objects[f"{root}/artifacts/eval-verdict.json"] = json.dumps(verdict)
        for name, text in (raw or {}).items():
            self.objects[f"{root}/{name}"] = text
        return self

    def ls(self, prefix):
        self.reads += 1
        prefix = prefix.rstrip("/") + "/"
        children = {prefix + key[len(prefix):].split("/", 1)[0] + "/" for key in self.objects if key.startswith(prefix)}
        return sorted(children)

    def cat(self, url):
        self.reads += 1
        return self.objects.get(url)


class DecideTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def decide(self, bucket, now=SUNDAY, newest=NEW_GA, build=SUNDAY_BUILD):
        return tuple(self.mod.decide(newest, JOB, build, now, logs_root=LOGS_ROOT, ls=bucket.ls, cat=bucket.cat))

    def test_a_weekday_rerun_grades_the_newest_ga_without_reading_the_bucket(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket, now=FRIDAY), ("grade", NEW_GA))
        self.assertEqual(bucket.reads, 0)

    def test_saturday_grades_the_newest_ga(self):
        bucket = Bucket().build("7000", started=LAST_SATURDAY, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket, now=SATURDAY_AFTERNOON), ("grade", NEW_GA))

    def test_sunday_after_a_new_ga_grades_saturdays_release_when_saturday_was_cut(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=PARTIAL)
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_sunday_after_a_new_ga_grades_saturdays_release_when_saturday_died_before_its_verdict(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA)
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_sunday_after_a_new_ga_skips_when_saturday_reached_a_verdict(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket), ("skip", OLD_GA, "8000"))

    def test_a_full_red_verdict_on_saturday_skips_sunday(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=NEW_GA, verdict=FULL_RED)
        self.assertEqual(self.decide(bucket), ("skip", NEW_GA, "8000"))

    def test_a_saturday_verdict_with_no_outcome_still_skips_sunday(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=NO_OUTCOME)
        self.assertEqual(self.decide(bucket), ("skip", OLD_GA, "8000"))

    def test_a_saturday_not_evaluated_on_infrastructure_is_graded_again_on_its_release(self):
        # Every repetition lost to infrastructure is the run the backup exists for.
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=NOT_EVALUATED)
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_no_saturday_build_grades_the_newest_ga(self):
        bucket = Bucket().build("7000", started=LAST_SATURDAY, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket), ("grade", NEW_GA))
        self.assertEqual(self.decide(Bucket()), ("grade", NEW_GA), "an empty bucket")

    def test_a_saturday_build_that_never_wrote_its_release_falls_back_to_the_newest_ga(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON)
        self.assertEqual(self.decide(bucket), ("grade", NEW_GA))

    def test_saturday_is_the_previous_utc_date_to_the_second(self):
        bucket = Bucket().build("8000", started=SATURDAY_LAST_SECOND, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket), ("skip", OLD_GA, "8000"))
        bucket = Bucket().build("8001", started=SUNDAY_MIDNIGHT, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket), ("grade", NEW_GA), "a build started on Sunday is not Saturday's")

    def test_the_latest_started_saturday_build_names_the_release(self):
        later = SATURDAY_AFTERNOON.replace(hour=20)
        bucket = (
            Bucket()
            .build("8000", started=SATURDAY_AFTERNOON, release="v0.55.0", verdict=PARTIAL)
            .build("8001", started=later, release=OLD_GA, verdict=PARTIAL)
        )
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_an_older_saturday_verdict_behind_a_newer_saturday_build_grades_saturdays_release(self):
        later = SATURDAY_AFTERNOON.replace(hour=20)
        bucket = (
            Bucket()
            .build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_RED)
            .build("8001", started=later, release=OLD_GA, verdict=PARTIAL)
        )
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_saturday_rerun_with_no_verdict_after_a_full_verdict_grades(self):
        # The rerun is what the CI health watch reads; a skip naming 8000 would hide its red.
        later = SATURDAY_AFTERNOON.replace(hour=20)
        bucket = (
            Bucket()
            .build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)
            .build("8001", started=later, release=OLD_GA, finished="FAILURE")
        )
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_sunday_rerun_before_this_build_after_a_full_saturday_verdict_grades(self):
        # A Rerun started on Sunday, before this build, that died before writing its release.
        bucket = (
            Bucket()
            .build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)
            .build("8001", started=SUNDAY_MIDNIGHT, finished="FAILURE")
        )
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_saturday_build_that_did_not_run_to_its_end_does_not_skip(self):
        for name, finished in (("aborted", ABORTED), ("still running, no finished.json", None)):
            with self.subTest(name):
                bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN, finished=finished)
                self.assertEqual(self.decide(bucket), ("grade", OLD_GA))
        with self.subTest("finished.json unreadable"):
            bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN, raw={"finished.json": "{not json"})
            self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_failed_saturday_build_with_a_full_verdict_still_skips(self):
        # FAILURE is a build that ran to its end red; its verdict stands.
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_RED, finished="FAILURE")
        self.assertEqual(self.decide(bucket), ("skip", OLD_GA, "8000"))

    def test_a_full_verdict_on_another_release_does_not_skip(self):
        later = SATURDAY_AFTERNOON.replace(hour=20)
        bucket = (
            Bucket()
            .build("8000", started=SATURDAY_AFTERNOON, release="v0.55.0", verdict=FULL_GREEN)
            .build("8001", started=later, release=OLD_GA, verdict=PARTIAL)
        )
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_this_build_is_never_its_own_saturday(self):
        bucket = Bucket().build(SUNDAY_BUILD, started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)
        self.assertEqual(self.decide(bucket), ("grade", NEW_GA))

    def test_another_jobs_builds_are_not_read(self):
        bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN, job="ci-kube-agents-validated-capabilities-1")
        self.assertEqual(self.decide(bucket), ("grade", NEW_GA))

    def test_unreadable_files_count_as_absent(self):
        cases = {
            "garbled started.json": Bucket().build("8000", release=OLD_GA, verdict=FULL_GREEN, raw={"started.json": "{not json"}),
            "non-numeric timestamp": Bucket().build("8000", release=OLD_GA, verdict=FULL_GREEN, raw={"started.json": json.dumps({"timestamp": "soon"})}),
        }
        for name, bucket in cases.items():
            with self.subTest(name):
                self.assertEqual(self.decide(bucket), ("grade", NEW_GA))
        verdicts = {
            "garbled verdict": "{not json",
            "verdict not an object": json.dumps([FULL_GREEN]),
            "partial as true": json.dumps(PARTIAL),
        }
        for name, text in verdicts.items():
            with self.subTest(name):
                bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, raw={"artifacts/eval-verdict.json": text})
                self.assertEqual(self.decide(bucket), ("grade", OLD_GA))
        with self.subTest("garbled release"):
            bucket = Bucket().build("8000", started=SATURDAY_AFTERNOON, verdict=FULL_GREEN, raw={"artifacts/release-under-test.json": "{not json"})
            self.assertEqual(self.decide(bucket), ("grade", NEW_GA))


class BucketReadTimeoutTest(unittest.TestCase):
    """The default reads go through gsutil; a hung read must not hold Sunday to the job's deadline."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def test_a_hung_bucket_read_is_bounded_and_counts_as_absent(self):
        calls = []

        def hung(cmd, *args, **kwargs):
            calls.append(kwargs.get("timeout"))
            timeout = kwargs.get("timeout")
            if not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_READ_SECONDS:
                raise AssertionError(f"gsutil called with timeout={timeout!r}: an unbounded read can hang Sunday")
            raise subprocess.TimeoutExpired(cmd, timeout)

        stderr = io.StringIO()
        with mock.patch.object(self.mod.subprocess, "run", side_effect=hung), contextlib.redirect_stderr(stderr):
            decision = tuple(self.mod.decide(NEW_GA, JOB, SUNDAY_BUILD, SUNDAY))
        self.assertTrue(calls, "Sunday reads the bucket")
        self.assertEqual(decision, ("grade", NEW_GA))
        self.assertRegex(stderr.getvalue(), r"WARNING: gsutil ls \S+ failed \(.+\); counted as absent")


class GsutilReadTest(unittest.TestCase):
    """The default reads run the gsutil on PATH; what it returns, or its absence, never crashes a Sunday."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.bucket = self.root / "bucket"

    def put(self, build, name, data):
        path = self.bucket / LOGS_ROOT.removeprefix("gs://") / JOB / build / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def saturday_build(self, build="8000", verdict=FULL_GREEN):
        self.put(build, "started.json", json.dumps({"timestamp": int(SATURDAY_AFTERNOON.timestamp())}))
        self.put(build, "finished.json", json.dumps({"timestamp": 0, "passed": True, "result": RAN_TO_ITS_END}))
        self.put(build, "artifacts/release-under-test.json", json.dumps({"release": OLD_GA}))
        if verdict is not None:
            self.put(build, "artifacts/eval-verdict.json", verdict if isinstance(verdict, bytes) else json.dumps(verdict))

    def decide(self, with_gsutil=True):
        """Decides through the gsutil on PATH. Without it, PATH is an empty directory alone, so no
        gsutil installed on the machine (a CI runner's /usr/bin has one) can answer."""
        if with_gsutil:
            gsutil = self.bin / "gsutil"
            gsutil.write_text(FAKE_GSUTIL)
            gsutil.chmod(0o755)
            path = f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin"
        else:
            path = str(self.bin)
        env = {"PATH": path, "FAKE_BUCKET": str(self.bucket)}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(stderr):
            decision = tuple(self.mod.decide(NEW_GA, JOB, SUNDAY_BUILD, SUNDAY, logs_root=LOGS_ROOT))
        self.stderr = stderr.getvalue()
        return decision

    def test_the_stand_in_serves_a_saturday_verdict(self):
        # The control: through this gsutil, a full Saturday verdict skips Sunday.
        self.saturday_build()
        self.assertEqual(self.decide(), ("skip", OLD_GA, "8000"))

    def test_no_gsutil_on_path_grades_the_newest_ga_and_says_the_read_failed(self):
        self.saturday_build()
        self.assertEqual(self.decide(with_gsutil=False), ("grade", NEW_GA))
        self.assertRegex(self.stderr, rf"WARNING: gsutil ls {LOGS_ROOT}/{JOB}/ failed \(.+\); counted as absent")

    def test_a_verdict_that_is_not_utf8_counts_as_absent(self):
        self.saturday_build(verdict=NOT_UTF8)
        self.assertEqual(self.decide(), ("grade", OLD_GA))

    def test_a_newer_build_whose_started_json_read_fails_grades(self):
        # A directory where the object should be: gsutil cat exits non-zero, as on a failed read.
        self.saturday_build()
        (self.bucket / LOGS_ROOT.removeprefix("gs://") / JOB / "8001" / "started.json").mkdir(parents=True)
        self.assertEqual(self.decide(), ("grade", OLD_GA))

    def test_a_started_json_that_is_not_utf8_passes_the_build_over(self):
        self.saturday_build()
        self.put("8000", "started.json", NOT_UTF8)
        self.assertEqual(self.decide(), ("grade", NEW_GA))


class UnreadableNewerBuildTest(unittest.TestCase):
    """A listed build newer than Saturday's whose started.json cannot be read may be a Rerun the
    CI health watch reads, so Sunday grades rather than skip naming the older build."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def decide(self, bucket):
        return tuple(self.mod.decide(NEW_GA, JOB, SUNDAY_BUILD, SUNDAY, logs_root=LOGS_ROOT, ls=bucket.ls, cat=bucket.cat))

    def saturday(self):
        return Bucket().build("8000", started=SATURDAY_AFTERNOON, release=OLD_GA, verdict=FULL_GREEN)

    def test_the_control_skips(self):
        self.assertEqual(self.decide(self.saturday()), ("skip", OLD_GA, "8000"))

    def test_a_newer_build_with_no_started_json_grades(self):
        bucket = self.saturday().build("8001", raw={"build-log.txt": "starting"})
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_newer_build_with_a_garbled_started_json_grades(self):
        bucket = self.saturday().build("8001", raw={"started.json": "{not json"})
        self.assertEqual(self.decide(bucket), ("grade", OLD_GA))

    def test_a_newer_build_with_a_timestamp_no_clock_can_hold_grades(self):
        for stamp in ("NaN", "Infinity", "-Infinity", "1e30", "-1e30"):
            with self.subTest(timestamp=stamp):
                bucket = self.saturday().build("8001", raw={"started.json": f'{{"timestamp": {stamp}}}'})
                self.assertEqual(self.decide(bucket), ("grade", OLD_GA))


class CatFailureTest(unittest.TestCase):
    """The listing works and every object read fails: the build is unreadable, Sunday grades, and
    the failed read says so."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def run_decide(self, failure):
        def run(cmd, *args, **kwargs):
            timeout = kwargs.get("timeout")
            if not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_READ_SECONDS:
                raise AssertionError(f"gsutil called with timeout={timeout!r}")
            if cmd[1] == "ls":
                return subprocess.CompletedProcess(cmd, 0, f"{LOGS_ROOT}/{JOB}/8000/\n".encode(), b"")
            raise failure(cmd, timeout)

        stderr = io.StringIO()
        with mock.patch.object(self.mod.subprocess, "run", side_effect=run), contextlib.redirect_stderr(stderr):
            decision = tuple(self.mod.decide(NEW_GA, JOB, SUNDAY_BUILD, SUNDAY, logs_root=LOGS_ROOT))
        return decision, stderr.getvalue()

    def test_a_hung_cat_grades_and_warns(self):
        decision, stderr = self.run_decide(lambda cmd, timeout: subprocess.TimeoutExpired(cmd, timeout))
        self.assertEqual(decision, ("grade", NEW_GA))
        self.assertRegex(stderr, rf"WARNING: gsutil cat {LOGS_ROOT}/{JOB}/8000/started.json failed \(.+\); counted as absent")

    def test_a_cat_that_cannot_start_grades_and_warns(self):
        decision, stderr = self.run_decide(lambda cmd, timeout: OSError("gsutil: Text file busy"))
        self.assertEqual(decision, ("grade", NEW_GA))
        self.assertRegex(stderr, rf"WARNING: gsutil cat {LOGS_ROOT}/{JOB}/8000/started.json failed \(.+\); counted as absent")


class CliTest(unittest.TestCase):
    def test_a_weekday_prints_grade_and_the_newest_ga(self):
        # A weekday reads nothing, so the CLI runs here without gsutil.
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--newest-ga", NEW_GA, "--job", JOB, "--build", SUNDAY_BUILD, "--now", str(int(FRIDAY.timestamp()))],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines(), [f"grade {NEW_GA}"])


if __name__ == "__main__":
    unittest.main()
