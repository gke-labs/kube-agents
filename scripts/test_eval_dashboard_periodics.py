"""scripts/eval_dashboard/periodics.py: the watched Prow periodics' latest
finished builds, read from the bucket they log to, and the notes health.py carries.

* `fetch` reads the pointer, walks back to a finished build, keeps the job's
  report when the build wrote one, writes one <job>.json per job with a
  build, and nothing for a job that never ran or whose pointer is denied;
* `assess` notes a failed build (the sweep's once two consecutive checks have
  failed) and a job whose last finished build is older than its stale window,
  keeps `since` across ticks, and names the report's failed projects;
* the workflow fetches the readings before it adjudicates and hands the
  directory to health.py.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from eval_dashboard import periodics  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "ci-health.yml"
NOW = datetime(2026, 9, 30, 14, 0, tzinfo=timezone.utc)
SWEEP = periodics.WATCHED_BY_JOB["ci-kube-agents-pull-sweep"]
DAILY = periodics.WATCHED_BY_JOB["ci-kube-agents-fleet-reconcile-daily"]
POST = periodics.WATCHED_BY_JOB["post-kube-agents-fleet-reconcile"]


def epoch(when: datetime) -> int:
    return int(when.timestamp())


def _range_start(cmd):
    """The start of a `--range=-N` suffix read, as a negative slice index; None
    for a whole-object read."""
    ranges = [arg for arg in cmd if isinstance(arg, str) and arg.startswith("--range=")]
    return int(ranges[0].split("=", 1)[1]) if ranges else None


class FakeGcloud:
    """Answers `gcloud storage cat|ls <path>` from a dict of gs:// paths to text
    (or bytes, for the byte reader), whole or a `--range=-N` tail; a missing
    path is a NotFound unless `denied` names it."""

    def __init__(self, objects: dict, denied=(), hanging=(), partial=()):
        self.objects = objects
        self.denied = set(denied)
        # Paths whose read times out, as subprocess.run reports it.
        self.hanging = set(hanging)
        # Paths whose read writes some output and then exits non-zero.
        self.partial = set(partial)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        verb, path = cmd[2], cmd[-1]
        if path in self.hanging:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))
        if path in self.partial:
            return subprocess.CompletedProcess(cmd, 1, "fatal: half a line", "ERROR: (gcloud.storage.cat) HTTPError 500: Backend error")
        if not kwargs.get("text") and path in self.objects and isinstance(self.objects[path], bytes):
            # A bytes object for a reader that takes bytes (the log tail).
            data = self.objects[path]
            if _range_start(cmd) is not None:
                data = data[_range_start(cmd):]
            return subprocess.CompletedProcess(cmd, 0, data, b"")
        if path in self.denied:
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: (gcloud.storage.cat) HTTPError 403: caller does not have storage.objects.get access to the Google Cloud Storage object.")
        if verb == "cat":
            if path in self.objects:
                text = self.objects[path]
                if _range_start(cmd) is not None:
                    text = text[_range_start(cmd):]
                return subprocess.CompletedProcess(cmd, 0, text, "")
            return subprocess.CompletedProcess(cmd, 1, "", f"ERROR: (gcloud.storage.cat) The following URLs matched no objects or files:\n{path}")
        if verb == "ls":
            names = sorted({key[len(path):].split("/", 1)[0] for key in self.objects if key.startswith(path)})
            return subprocess.CompletedProcess(cmd, 0, "".join(f"{path}{name}/\n" for name in names), "")
        raise AssertionError(cmd)


def archive(job, builds, podinfo=None, log=None):
    """{build id: (finished dict or None, artifact dict or None)} -> objects;
    `podinfo` and `log` are written beside every build when given."""
    root = f"{periodics.LOGS_ROOT}/{job}"
    objects = {f"{root}/{periodics.POINTER}": max(builds, key=int) + "\n"}
    for build, (finished, artifact) in builds.items():
        objects[f"{root}/{build}/started.json"] = "{}"
        if finished is not None:
            objects[f"{root}/{build}/{periodics.FINISHED}"] = json.dumps(finished)
        if artifact is not None:
            objects[f"{root}/{build}/{periodics.ARTIFACTS_DIR}/{periodics.WATCHED_BY_JOB[job].artifact}"] = json.dumps(artifact)
        if podinfo is not None:
            objects[f"{root}/{build}/{periodics.PODINFO}"] = podinfo if isinstance(podinfo, str) else json.dumps(podinfo)
        if log is not None:
            objects[f"{root}/{build}/{periodics.BUILD_LOG}"] = log
    return objects


# The lane's twelve jobs each grade the whole suite on the same release; the
# names are the Prow job names in oss-test-infra.
LANE_JOB_COUNT = 12
LANE_JOB_NAMES = tuple(f"ci-kube-agents-validated-capabilities-{n}" for n in range(1, LANE_JOB_COUNT + 1))
LANE = tuple(periodics.WATCHED_BY_JOB[name] for name in LANE_JOB_NAMES if name in periodics.WATCHED_BY_JOB)
CERT = periodics.WATCHED_BY_JOB["ci-kube-agents-validated-capabilities-1"]
CERT_2 = periodics.WATCHED_BY_JOB["ci-kube-agents-validated-capabilities-2"]
REPLAY_LANE = periodics.WATCHED_BY_JOB["ci-kube-agents-eval-replay-lane"]
REPLAY_RERECORD = periodics.WATCHED_BY_JOB["ci-kube-agents-replay-rerecord"]


def archive_at(root, builds):
    """`archive` for a job with no artifact, under any logs root."""
    objects = {f"{root}/{periodics.POINTER}": max(builds, key=int) + "\n"}
    for build, finished_doc in builds.items():
        objects[f"{root}/{build}/started.json"] = "{}"
        if finished_doc is not None:
            objects[f"{root}/{build}/{periodics.FINISHED}"] = json.dumps(finished_doc)
    return objects


PODINFO = {"pod": {"spec": {"nodeName": "gke-kube-agents-prow-default-pool-eb220b2a-ru4s"}, "status": {"phase": "Failed"}}, "events": [{"type": "Normal", "reason": "Scheduled", "message": "assigned"}, {"type": "Warning", "reason": "NodeNotReady", "message": "Node is not ready"}]}


def finished(when, passed=True):
    return {"timestamp": epoch(when), "passed": passed, "result": "SUCCESS" if passed else "FAILURE"}


class FetchTest(unittest.TestCase):
    def test_a_job_that_logs_beside_the_nightlies_is_read_from_its_own_bucket(self):
        # The validated-capabilities slices and the replay lane are decorated like the
        # nightlies, so their builds live under EVAL_NIGHTLY_LOGS_ROOT; a read
        # under the periodic-logs root would find nothing and the lane would be
        # unwatched without anyone knowing.
        for job in (*LANE, REPLAY_LANE, REPLAY_RERECORD):
            with self.subTest(job=job.job):
                root = f"{periodics.EVAL_NIGHTLY_LOGS_ROOT}/{job.job}"
                # The newest build is still running (no finished.json), so the read
                # walks back through the `ls` of the job's builds; that listing, the
                # pointer, finished.json and the failure-cause reads must all stay
                # under the job's own root.
                objects = archive_at(root, {"301": None, "300": finished(NOW - timedelta(days=2), passed=False)})
                gcloud = FakeGcloud(objects)
                with tempfile.TemporaryDirectory() as tmp:
                    reading = periodics.fetch(pathlib.Path(tmp), watched=(job,), runner=gcloud)[job.job]
                self.assertEqual((reading["build"], reading["passed"], reading["artifact"]), ("300", False, None))
                self.assertIn("ls", [call[2] for call in gcloud.calls], "the walk-back listing ran")
                self.assertTrue(all(call[-1].startswith(root) for call in gcloud.calls), gcloud.calls)
        self.assertNotIn(periodics.LOGS_ROOT, "".join(call[-1] for call in gcloud.calls))
        self.assertEqual(periodics.history_url(CERT.job, CERT.logs_root), f"https://oss.gprow.dev/job-history/gs/kube-agents-evals-nightly-logs/logs/{CERT.job}")
        self.assertEqual(periodics.history_url(DAILY.job), f"https://oss.gprow.dev/job-history/gs/kube-agents-periodic-logs/logs/{DAILY.job}")
        for slice_ in LANE:
            self.assertEqual(slice_.stale_after, timedelta(days=8), "a week between runs plus a day: a missed Saturday with no Sunday backup reads STALE on the Monday")

    def test_each_lane_job_grades_the_whole_suite_at_one_repetition_under_its_own_name(self):
        # Twelve jobs x 1 repetition make 12 runs a case a week. Every job
        # runs the whole suite, so no note may speak of a part; a note still
        # has to say which job stopped recording, or one silent job hides
        # behind eleven that record.
        self.assertEqual([job.job for job in LANE], list(LANE_JOB_NAMES), "all twelve lane jobs are watched")
        for words in ("label", "absence", "presence"):
            self.assertEqual(len({getattr(job, words) for job in LANE}), LANE_JOB_COUNT, f"each lane job's {words} names it")
        for job in LANE:
            with self.subTest(job=job.job):
                for words in (job.label, job.absence, job.presence, job.does, job.effect):
                    self.assertNotRegex(words, r"\bpart\b|\bslice\b", "every job grades the whole suite")
                self.assertIn("at 1 repetition against", job.does)
                self.assertNotRegex(job.does, r"\b[0-9]+ repetitions\b")
                self.assertIn("1 run a week", job.effect)
                self.assertIn("Saturday", job.does)
                self.assertEqual((job.logs_root, job.artifact, job.runbook), (CERT.logs_root, CERT.artifact, CERT.runbook))

    def test_a_failed_build_of_one_slice_is_a_note_and_the_other_slice_stays_silent(self):
        objects = archive_at(f"{periodics.EVAL_NIGHTLY_LOGS_ROOT}/{CERT_2.job}", {"300": finished(NOW - timedelta(days=1), passed=False)})
        watched = (CERT, CERT_2)
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=watched, runner=FakeGcloud(objects))
        notes = periodics.assess(readings, NOW, {}, watched=watched)
        self.assertEqual(sorted(notes), [CERT_2.job], "slice 1 has no build here and writes nothing")
        self.assertEqual(notes[CERT_2.job][periodics.KEY_VERDICT], periodics.VERDICT_FAILED)

    def test_a_lane_slice_with_no_build_yet_writes_no_note(self):
        # A slice is watched here before its job has run once: nothing to
        # read is not a stale run, and the slice that has builds is still read.
        objects = archive_at(f"{periodics.EVAL_NIGHTLY_LOGS_ROOT}/{CERT.job}", {"300": finished(NOW - timedelta(days=2))})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(CERT, CERT_2), runner=FakeGcloud(objects))
        self.assertEqual(sorted(readings), [CERT.job])
        self.assertEqual(periodics.assess(readings, NOW, {}, watched=(CERT, CERT_2)), {})
        self.assertEqual(REPLAY_LANE.stale_after, timedelta(hours=36), "a daily run: one missed morning reads STALE")
        self.assertEqual(REPLAY_RERECORD.stale_after, timedelta(hours=4),
                         "half-hourly ticks, a recording of about two hours: four hours with no finished build reads STALE")

    LANE_ROOT = f"{periodics.EVAL_NIGHTLY_LOGS_ROOT}/{CERT.job}"
    SKIP_MARKER_PATH = f"{LANE_ROOT}/301/{periodics.ARTIFACTS_DIR}/lane-skip.json"

    def lane_with_sunday_skip(self, saturday_passed, skip_marker, saturday_finished=None, log=print, **faults):
        """CERT's Saturday build 300 and a Sunday backup 301 that skipped (exit 0)
        and wrote `skip_marker` as artifacts/lane-skip.json; `faults` go to FakeGcloud."""
        saturday = saturday_finished if saturday_finished is not None else finished(NOW - timedelta(days=1, hours=2), passed=saturday_passed)
        objects = archive_at(self.LANE_ROOT, {"300": saturday, "301": finished(NOW - timedelta(hours=2))})
        if skip_marker is not None:
            objects[self.SKIP_MARKER_PATH] = skip_marker
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(CERT,), runner=FakeGcloud(objects, **faults), log=log)
        return readings, periodics.assess(readings, NOW, {}, watched=(CERT,))

    def test_a_sunday_skip_after_a_red_saturday_still_notes_the_saturday_build(self):
        # The Sunday backup exits 0 when Saturday reached a verdict, red or green;
        # read as the latest build, it would hide Saturday's red, which reaches
        # a person only through this note.
        readings, notes = self.lane_with_sunday_skip(saturday_passed=False, skip_marker=json.dumps({"saturday_build": "300"}))
        self.assertEqual((readings[CERT.job]["build"], readings[CERT.job]["passed"]), ("300", False))
        self.assertEqual(sorted(notes), [CERT.job])
        self.assertEqual(notes[CERT.job][periodics.KEY_VERDICT], periodics.VERDICT_FAILED)
        self.assertEqual(notes[CERT.job]["build"], "300")
        self.assertEqual(notes[CERT.job]["finished_at"], (NOW - timedelta(days=1, hours=2)).isoformat(timespec="seconds"))

    def test_a_sunday_skip_after_a_green_saturday_writes_no_note(self):
        readings, notes = self.lane_with_sunday_skip(saturday_passed=True, skip_marker=json.dumps({"saturday_build": "300"}))
        self.assertEqual((readings[CERT.job]["build"], readings[CERT.job]["passed"]), ("300", True))
        self.assertEqual(notes, {})

    def test_a_skip_marker_whose_read_fails_leaves_the_job_unread(self):
        # A failure other than NotFound is a blind tick, as for finished.json:
        # reading the skip build as passed would clear a red Saturday's note
        # for one tick and post it again on the next.
        marker = json.dumps({"saturday_build": "300"})
        for name, faults in (
            ("denied", {"denied": (self.SKIP_MARKER_PATH,)}),
            ("server error", {"partial": (self.SKIP_MARKER_PATH,)}),
            ("timeout", {"hanging": (self.SKIP_MARKER_PATH,)}),
        ):
            with self.subTest(name):
                warnings = []
                readings, notes = self.lane_with_sunday_skip(saturday_passed=False, skip_marker=marker, log=lambda *a, **k: warnings.append(" ".join(map(str, a))), **faults)
                self.assertEqual(readings, {})
                self.assertEqual(notes, {})
                self.assertTrue(any(line.startswith(periodics.WARNING_PREFIX) for line in warnings), warnings)

    def test_a_named_saturday_build_whose_finished_json_read_fails_leaves_the_job_unread(self):
        marker = json.dumps({"saturday_build": "300"})
        saturday_finished = f"{self.LANE_ROOT}/300/{periodics.FINISHED}"
        for name, faults in (("denied", {"denied": (saturday_finished,)}), ("server error", {"partial": (saturday_finished,)})):
            with self.subTest(name):
                readings, _ = self.lane_with_sunday_skip(saturday_passed=False, skip_marker=marker, log=lambda *a, **k: None, **faults)
                self.assertEqual(readings, {})

    def test_a_skip_marker_naming_an_aborted_build_leaves_the_skip_build_as_read(self):
        aborted = {"timestamp": epoch(NOW - timedelta(days=1)), "passed": False, "result": periodics.RESULT_ABORTED}
        readings, notes = self.lane_with_sunday_skip(saturday_passed=False, skip_marker=json.dumps({"saturday_build": "300"}), saturday_finished=aborted)
        self.assertEqual((readings[CERT.job]["build"], readings[CERT.job]["passed"]), ("301", True))
        self.assertEqual(notes, {})

    def test_a_skip_marker_that_names_nothing_readable_leaves_the_skip_build_as_read(self):
        for name, marker in (
            ("names a build with no finished.json", json.dumps({"saturday_build": "299"})),
            ("garbled marker", "{not json"),
            ("marker not an object", json.dumps(["300"])),
        ):
            with self.subTest(name):
                readings, notes = self.lane_with_sunday_skip(saturday_passed=False, skip_marker=marker)
                self.assertEqual((readings[CERT.job]["build"], readings[CERT.job]["passed"]), ("301", True))
                self.assertEqual(notes, {})

    def test_the_latest_finished_build_is_read_with_its_artifact(self):
        report = {"schema_version": 1, "mode": "all", "dry_run": True, "exit": "failed", "outcomes": {"kube-agents-evals-3": {"outcome": "refused", "detail": "1 to add; not a create: delete x"}}}
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), report)})
        gcloud = FakeGcloud(objects)
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=gcloud)
            written = json.loads((pathlib.Path(tmp) / f"{DAILY.job}.json").read_text())
        self.assertEqual(readings[DAILY.job], written)
        self.assertEqual((written["build"], written["passed"], written["result"]), ("100", False, "FAILURE"))
        self.assertEqual(written["finished_at"], (NOW - timedelta(hours=1)).isoformat(timespec="seconds"))
        self.assertEqual(written["artifact"], report)

    def test_a_failed_build_reads_how_it_died_and_a_passed_one_does_not(self):
        log = "x" * 5000 + "\nsweeping kube-agents-evals-22\n/bin/sh:   python3: not found\n\n"
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, podinfo=PODINFO, log=log)
        gcloud = FakeGcloud(objects)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=gcloud)[DAILY.job]
        self.assertEqual((reading["node"], reading["last_event"], reading["last_line"]), ("gke-kube-agents-prow-default-pool-eb220b2a-ru4s", "NodeNotReady", "/bin/sh: python3: not found"))
        log_reads = [cmd for cmd in gcloud.calls if cmd[-1].endswith(periodics.BUILD_LOG)]
        self.assertEqual(log_reads, [["gcloud", "storage", "cat", f"--range=-{periodics.BUILD_LOG_TAIL_BYTES}", f"{periodics.LOGS_ROOT}/{DAILY.job}/100/{periodics.BUILD_LOG}"]], "a ranged read of the tail")
        # A passed build: no podinfo, no log, no keys.
        objects = archive(DAILY.job, {"101": (finished(NOW - timedelta(hours=1)), {"exit": "ok"})}, podinfo=PODINFO, log=log)
        gcloud = FakeGcloud(objects)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=gcloud)[DAILY.job]
        self.assertFalse({"node", "last_event", "last_line"} & set(reading))
        self.assertFalse([cmd for cmd in gcloud.calls if cmd[-1].endswith((periodics.BUILD_LOG, periodics.PODINFO))])
        # A pod with Normal events only, the autoscaler's included, names no event.
        routine = dict(PODINFO, events=[{"type": "Normal", "reason": "Scheduled"}, {"type": "Normal", "reason": "TriggeredScaleUp"}, {"type": "Normal", "reason": "Started"}])
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, podinfo=routine, log=log)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual((reading["node"], "last_event" in reading), ("gke-kube-agents-prow-default-pool-eb220b2a-ru4s", False))

    def test_an_absent_or_broken_podinfo_or_log_leaves_the_cause_out(self):
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})})
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual((reading["passed"], {"node", "last_event", "last_line"} & set(reading)), (False, set()))
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, podinfo="not json", log="   \n\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertFalse({"node", "last_event", "last_line"} & set(reading))
        # No report: the last line stands in, cut to its limit.
        long = "e" * 300
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, log=long)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual((len(reading["last_line"]), reading["last_line"][-1]), (periodics.LAST_LINE_MAX_CHARS, periodics.LAST_LINE_ELLIPSIS))

    def test_the_quoted_line_is_the_error_not_the_scripts_own_summary(self):
        # The daily's tail: the ERROR line above the stdout summary the report already carries.
        log = "ERROR: 31 project(s) not reconciled: kube-agents-evals-1 ...\nreconciled 40 project(s): 0 applied, 31 refused or failed, 9 not reached\n"
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log=log)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "ERROR: 31 project(s) not reconciled: kube-agents-evals-1 ...")
        # A summary-only tail with a report: nothing to quote beyond what the report says.
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log="reconciled 40 project(s): 0 applied, 31 refused or failed\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertNotIn("last_line", reading)
        # A backtick in the line would end the Chat code span.
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, log="fatal: cannot read `x`\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "fatal: cannot read 'x'")

    def test_a_tail_cut_inside_a_character_keeps_its_lines(self):
        # tofu's box drawing in the reconcile log, cut by the range inside the character.
        tail = "│ Error: x\n".encode("utf-8")
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)})
        # The range starts on the character's last byte: a strict decode raises here.
        objects[f"{periodics.LOGS_ROOT}/{DAILY.job}/100/{periodics.BUILD_LOG}"] = b"\x82 earlier line\n" + tail
        gcloud = FakeGcloud(objects)
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY, SWEEP), runner=gcloud)
        self.assertEqual(readings[DAILY.job]["last_line"], "│ Error: x")

    def test_a_cause_read_that_times_out_costs_the_cause_not_the_fetch(self):
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, podinfo=PODINFO, log="fatal: x\n")
        objects.update(archive(SWEEP.job, {"300": (finished(NOW - timedelta(minutes=5), passed=False), {"closed": 0, "failed": 1})}, log="ERROR: y\n"))
        root = f"{periodics.LOGS_ROOT}/{DAILY.job}/100"
        gcloud = FakeGcloud(objects, hanging={f"{root}/{periodics.BUILD_LOG}", f"{root}/{periodics.PODINFO}"})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY, SWEEP), runner=gcloud)
        self.assertEqual((readings[DAILY.job]["passed"], {"node", "last_line"} & set(readings[DAILY.job])), (False, set()))
        self.assertEqual(readings[SWEEP.job]["last_line"], "ERROR: y", "the job after it is still read, cause included")

    def test_prows_entrypoint_line_is_not_the_cause_unless_nothing_else_is(self):
        timeout = '{"component":"entrypoint","file":"sigs.k8s.io/prow/pkg/entrypoint/run.go:169","func":"sigs.k8s.io/prow/pkg/entrypoint.Options.ExecuteProcess","level":"error","message":"Process did not finish before 8h0m0s timeout","severity":"error","time":"2026-09-22T08:00:37Z"}'
        grace = '{"component":"entrypoint","file":"sigs.k8s.io/prow/pkg/entrypoint/run.go:264","func":"sigs.k8s.io/prow/pkg/entrypoint.gracefullyTerminate","level":"error","message":"Process gracefully exited before 5m0s grace period","severity":"error","time":"2026-09-22T08:03:38Z"}'
        # The script's own ERROR line wins over the entrypoint's lines after it.
        log = f"ERROR: terminated (SIGINT) after 12 project(s)\n{timeout}\n{grace}\n"
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log=log)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "ERROR: terminated (SIGINT) after 12 project(s)")
        # Entrypoint lines only: the first one's message, the timeout, not the grace-period line.
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log=f"sweeping kube-agents-evals-9\n{timeout}\n{grace}\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "Process did not finish before 8h0m0s timeout")

    def test_the_fragment_at_the_start_of_a_full_tail_is_never_quoted(self):
        # The cut lands inside a marker-bearing line; only routine lines follow.
        head, fault, routine = "x" * 5000 + "\n", "  kube-agents-evals-3: HTTP 403 Forbidden: permission denied\n", "sweeping kube-agents-evals-4\n" * 140
        log = head + fault + routine
        cut = len(log) - periodics.BUILD_LOG_TAIL_BYTES
        self.assertTrue(len(head) < cut < len(head) + len(fault), "the fixture's cut lands inside the 403 line")
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log=log)
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertNotIn("last_line", reading)
        # A tail shorter than the range keeps its first line whole.
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), {"exit": "failed"})}, log="fatal: short\nsweeping\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "fatal: short")

    def test_an_error_line_is_one_that_starts_or_ends_like_an_error(self):
        def quoted(log, report={"exit": "failed"}):
            objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), report)}, log=log)
            with tempfile.TemporaryDirectory() as tmp:
                return periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job].get("last_line")
        # A branch name, a count, or a word mid-line is not an error.
        self.assertIsNone(quoted("closed #12 (agent/fix-imagepull-error)\nunchanged (no errors)\npermission denied on one project, retrying\nswept 3 project(s)\n"))
        for line in ("ERROR: 31 project(s) not reconciled", "fatal: could not read Username", "URLError: <urlopen error x>", "urllib.error.HTTPError: HTTP Error 401: Unauthorized", "subprocess.CalledProcessError: Command '['git']' returned 128", "/bin/sh: python3: not found", "kube-agents-evals-3: HTTP 403 Forbidden: permission denied", "Killed", "gcloud: request timed out"):
            with self.subTest(line=line):
                self.assertEqual(quoted(f"sweeping kube-agents-evals-1\n{line}\nswept 3 project(s)\n"), periodics.quotable(line))
        self.assertEqual(quoted("x: HTTP 403 Forbidden: permission denied\nERROR: later\n"), "ERROR: later", "the last such line")
        # A traceback names its exception, not its header, with or without a report.
        traceback = "Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nurllib.error.HTTPError: HTTP Error 401: Unauthorized\n"
        self.assertEqual(quoted(traceback), "urllib.error.HTTPError: HTTP Error 401: Unauthorized")
        self.assertEqual(quoted(traceback, report=None), "urllib.error.HTTPError: HTTP Error 401: Unauthorized")

    def test_the_quoted_line_is_scrubbed_before_it_leaves_the_bucket(self):
        # Shapes only: each fixture is a prefix plus filler, built here so no
        # token-shaped literal sits in the source for a scanner to flag.
        fake = lambda prefix, n=12: prefix + "x" * n
        cases = {
            f"URLError: <urlopen error https://user:{fake('ghp_')}@github.com/x>": "URLError: ‹urlopen error https://[redacted]@github.com/x›",
            f"ERROR: token {fake('ghp_')} rejected": "ERROR: token [redacted] rejected",
            f"ERROR: {fake('github_pat_')} rejected": "ERROR: [redacted] rejected",
            f"ERROR: {fake('glpat-')} rejected": "ERROR: [redacted] rejected",
            f"fatal: Authorization: Bearer {fake('eyJ')}": "fatal: Authorization: Bearer [redacted]",
            f"ERROR: private_token={fake('')} refused": "ERROR: private_token=[redacted] refused",
            "ERROR: password: example": "ERROR: password: [redacted]",
            "fatal: -----BEGIN PRIVATE KEY----- MIIE": "fatal: [redacted key]",
            "fatal: see <users/all> and `x`": "fatal: see ‹users/all› and 'x'",
            f"ERROR: token {fake('ya29.')} expired": "ERROR: token [redacted] expired",
            f"ERROR: key {fake('AIza', 35)} rejected": "ERROR: key [redacted] rejected",
            'fatal: {"password": "example"}': 'fatal: {"password": [redacted]',
            f"fatal: Authorization: token {fake('', 40)}": "fatal: Authorization: token [redacted]",
            f"ERROR: client_secret={fake('')} refused": "ERROR: client_secret=[redacted] refused",
            f"ERROR: --token={fake('')} refused": "ERROR: --token=[redacted] refused",
            "ERROR: secret: example": "ERROR: secret: [redacted]",
            "ERROR: token expired, run gcloud auth login": "ERROR: token expired, run gcloud auth login",
        }
        for raw, clean in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(periodics.quotable(raw), clean)
        # Control characters and ANSI colour are dropped before the lines are read.
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, log="\x1b[31mERROR:\x1b[0m bad\x07 thing\n")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_line"], "ERROR: bad thing")

    def test_a_read_that_exits_non_zero_with_partial_output_quotes_nothing(self):
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, log="fatal: whole line\n")
        root = f"{periodics.LOGS_ROOT}/{DAILY.job}/100"
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects, partial={f"{root}/{periodics.BUILD_LOG}"}))[DAILY.job]
        self.assertNotIn("last_line", reading)

    def test_a_podinfo_of_the_wrong_shape_leaves_the_cause_out(self):
        for shape in ({"pod": "x"}, {"pod": [1]}, {"pod": {"spec": 5}}, {"events": 5}, {"events": ["x", {"reason": 3}]}):
            with self.subTest(shape=shape):
                objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, podinfo=shape, log="fatal: y\n")
                with tempfile.TemporaryDirectory() as tmp:
                    readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY, SWEEP), runner=FakeGcloud(objects))
                self.assertEqual((readings[DAILY.job]["last_line"], "node" in readings[DAILY.job], "last_event" in readings[DAILY.job]), ("fatal: y", False, False))

    def test_a_warning_pod_event_is_found_wherever_prow_listed_it(self):
        unsorted = dict(PODINFO, events=[{"type": "Normal", "reason": "Scheduled"}, {"type": "Warning", "reason": "OOMKilling"}, {"type": "Normal", "reason": "Started"}, {"type": "Normal", "reason": "FailedScheduling"}])
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)}, podinfo=unsorted, log="x")
        with tempfile.TemporaryDirectory() as tmp:
            reading = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))[DAILY.job]
        self.assertEqual(reading["last_event"], "OOMKilling")

    def test_the_sweeps_gitlab_report_is_read_as_an_extra_and_its_absence_is_fine(self):
        github = {"schema_version": 1, "mode": "pool", "exit": "failed", "projects": 3, "failed": 1, "closed": 2, "outcomes": {"kube-agents-evals-3": {"error": "left 1 branch(es): stray"}}, "error": "1 project(s) not fully swept: kube-agents-evals-3"}
        gitlab = {"schema_version": 1, "forge": "gitlab", "mode": "pool", "exit": "failed", "projects": 3, "failed": 0, "closed": 1, "outcomes": {}, "error": "token due", "gitlab_tokens": [{"name": "kube-agents-evals-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2026-11-01", "days_left": 25, "active": True, "warn": True, "urgent": False}]}
        objects = archive(SWEEP.job, {"100": (finished(NOW - timedelta(minutes=5), passed=False), github)})
        objects[f"{periodics.LOGS_ROOT}/{SWEEP.job}/100/{periodics.ARTIFACTS_DIR}/{periodics.GITLAB_SWEEP_ARTIFACT}"] = json.dumps(gitlab)
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects))
        reading = readings[SWEEP.job]
        self.assertEqual(reading["artifact"], github)
        self.assertEqual(reading["extra_artifacts"], {periodics.GITLAB_SWEEP_ARTIFACT: gitlab})
        # Without the GitLab report the reading has no extras key and no warning is logged.
        logged = []
        objects = archive(SWEEP.job, {"100": (finished(NOW - timedelta(minutes=5), passed=False), github)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects), log=lambda *a, **k: logged.append(a))
        self.assertNotIn("extra_artifacts", readings[SWEEP.job])
        self.assertEqual(logged, [])
        # A GitLab report that fails to read for a reason other than NotFound
        # follows the main report's rule: on a failed build the tick is blind
        # on the job (the note is posted once, so it goes out whole or not
        # yet); on a passed build the reading stands.
        gitlab_path = f"{periodics.LOGS_ROOT}/{SWEEP.job}/100/{periodics.ARTIFACTS_DIR}/{periodics.GITLAB_SWEEP_ARTIFACT}"
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects, denied=(gitlab_path,)), log=lambda *a, **k: logged.append(a))
        self.assertNotIn(SWEEP.job, readings, "blind on the job this tick")
        self.assertEqual(len(logged), 1)
        objects = archive(SWEEP.job, {"100": (finished(NOW - timedelta(minutes=5), passed=True), github)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects, denied=(gitlab_path,)), log=lambda *a, **k: None)
        self.assertIn(SWEEP.job, readings, "a passed build's reading stands without it")

    def test_a_running_newest_build_falls_back_to_the_one_before_it(self):
        objects = archive(POST.job, {"101": (None, None), "100": (finished(NOW - timedelta(minutes=50)), None), "99": (finished(NOW - timedelta(hours=2)), None)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(POST,), runner=FakeGcloud(objects))
        self.assertEqual(readings[POST.job]["build"], "100")
        self.assertIsNone(readings[POST.job]["artifact"], "the postsubmit wrote no artifact for that build")

    def test_the_prefix_is_listed_only_when_the_newest_build_has_not_finished(self):
        # One listing per job per tick over a prefix that only grows, and the
        # newest build has finished most of the time: it is not made then.
        objects = archive(SWEEP.job, {"8": (finished(NOW - timedelta(minutes=3)), None), "7": (finished(NOW - timedelta(minutes=13)), None)})
        gcloud = FakeGcloud(objects)
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=gcloud)
        self.assertEqual(readings[SWEEP.job]["build"], "8")
        self.assertEqual([c[2] for c in gcloud.calls], ["cat", "cat", "cat", "cat"], "pointer, finished.json, the report and the GitLab report; no ls")

    def test_an_aborted_newest_build_is_walked_past_not_reported_as_failed(self):
        # Prow's sidecar writes finished.json with result ABORTED when it
        # stops a pod (a drained node, a plank abort): not a run of the job.
        aborted = {"timestamp": epoch(NOW - timedelta(minutes=30)), "passed": False, "result": "ABORTED"}
        objects = archive(DAILY.job, {"101": (aborted, None), "100": (finished(NOW - timedelta(days=1)), None)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))
        self.assertEqual((readings[DAILY.job]["build"], readings[DAILY.job]["passed"]), ("100", True))
        self.assertEqual(periodics.assess(readings, NOW, {}), {})
        # Every build aborted: nothing to read, no note.
        only_aborted = archive(DAILY.job, {"101": (aborted, None)})
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(only_aborted)), {})

    def test_a_job_that_never_ran_or_whose_pointer_is_denied_writes_nothing(self):
        objects = archive(SWEEP.job, {"7": (finished(NOW - timedelta(minutes=5)), None)})
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            (out / f"{POST.job}.json").write_text("stale from last tick")
            readings = periodics.fetch(out, watched=(SWEEP, POST), runner=FakeGcloud(objects))
            self.assertEqual(sorted(readings), [SWEEP.job])
            self.assertFalse((out / f"{POST.job}.json").exists(), "last tick's file does not survive a job with no build")
            warnings = []
            denied = FakeGcloud(objects, denied={f"{periodics.LOGS_ROOT}/{SWEEP.job}/{periodics.POINTER}"})
            readings = periodics.fetch(out, watched=(SWEEP,), runner=denied, log=lambda *a, **k: warnings.append(a[0]))
        self.assertEqual(readings, {})
        self.assertEqual(len(warnings), 1, "a denied pointer is said, a NotFound is not")
        self.assertIn("build pointer", warnings[0])

    def test_a_finished_json_that_cannot_be_read_is_a_blind_tick_not_an_older_build(self):
        # A 503 on the newest finished build must not walk back to last
        # week's and report that: nothing is written, with a warning.
        objects = archive(DAILY.job, {"101": (finished(NOW - timedelta(days=1)), None), "100": (finished(NOW - timedelta(days=8, hours=1)), None)})
        denied = FakeGcloud(objects, denied={f"{periodics.LOGS_ROOT}/{DAILY.job}/101/{periodics.FINISHED}"})
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=denied, log=lambda *a, **k: warnings.append(a[0]))
        self.assertEqual(readings, {})
        self.assertEqual(len(warnings), 1)
        self.assertIn("101/finished.json", warnings[0])

    def test_a_build_id_containing_404_in_an_error_is_not_read_as_absent(self):
        # gcloud echoes the failing URL; a 503 on .../1404/finished.json is
        # not a NotFound, and the walk must not report the build before it.
        objects = archive(DAILY.job, {"1404": (finished(NOW - timedelta(hours=1), passed=False), None), "1400": (finished(NOW - timedelta(days=1)), None)})
        class Flaky(FakeGcloud):
            def __call__(self, cmd, **kwargs):
                if cmd[3].endswith("/1404/finished.json"):
                    return subprocess.CompletedProcess(cmd, 1, "", f"ERROR: (gcloud.storage.cat) HTTPError 503: Backend error reading {cmd[3]}")
                return super().__call__(cmd, **kwargs)
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=Flaky(objects), log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertEqual(len(warnings), 1)
        self.assertTrue(periodics._not_found("ERROR: (gcloud.storage.cat) The following URLs matched no objects or files:\ngs://x/y"))
        self.assertTrue(periodics._not_found("ERROR: (gcloud.storage.cat) gs://x not found: 404."))
        self.assertFalse(periodics._not_found("ERROR: (gcloud.storage.cat) HTTPError 503: on gs://kube-agents-prow/logs/j/2097891568546404123/started.json"))

    def test_a_present_but_unparseable_finished_json_is_a_blind_tick(self):
        # An empty or truncated object is not "still running": walking past it
        # would report the build before as the latest finished run.
        root = f"{periodics.LOGS_ROOT}/{DAILY.job}"
        objects = archive(DAILY.job, {"101": (None, None), "100": (finished(NOW - timedelta(days=1), passed=True), None)})
        objects[f"{root}/101/{periodics.FINISHED}"] = ""
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects), log=lambda *a, **k: warnings.append(a[0]))
        self.assertEqual(readings, {})
        self.assertEqual(len(warnings), 1)
        self.assertIn("101/finished.json: not JSON", warnings[0])
        objects[f"{root}/101/{periodics.FINISHED}"] = "[]"
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects), log=lambda *a, **k: None), {})

    def test_an_absurd_timestamp_is_no_finish_time_not_a_crash(self):
        objects = archive(POST.job, {"5": ({"timestamp": 10**20, "passed": True, "result": "SUCCESS"}, None)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(POST,), runner=FakeGcloud(objects))
        self.assertIsNone(readings[POST.job]["finished_at"])
        self.assertEqual(periodics.assess(readings, NOW, {})[POST.job]["verdict"], periodics.VERDICT_STALE)

    def test_load_readings_skips_a_file_it_cannot_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            (out / f"{SWEEP.job}.json").write_text("{not json")
            (out / f"{POST.job}.json").write_text(json.dumps({"job": POST.job, "build": "1", "finished_at": NOW.isoformat(), "passed": True, "result": "SUCCESS"}))
            self.assertEqual(sorted(periodics.load_readings(out)), [POST.job])
        self.assertEqual(periodics.load_readings(None), {})


    def test_a_listed_build_is_read_under_the_name_that_was_listed(self):
        # A non-canonical decimal name is Prow's to never write; if one is
        # there, it is read as listed rather than rebuilt through int().
        objects = archive(DAILY.job, {"200": (None, None), "0099": (finished(NOW - timedelta(hours=1), passed=False), None)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects))
        self.assertEqual(readings[DAILY.job]["build"], "0099")

    def test_a_passed_builds_unreadable_report_keeps_the_reading(self):
        # The report of a passed build is only the recovery's summary: a read
        # that fails for a reason other than NotFound warns and the reading
        # stands without it, where a failed build's would blind the tick.
        root = f"{periodics.LOGS_ROOT}/{DAILY.job}"
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=True), {"summary": {"applied": 1}})})
        denied = FakeGcloud(objects, denied={f"{root}/100/{periodics.ARTIFACTS_DIR}/{periodics.RECONCILE_ARTIFACT}"})
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=denied, log=lambda *a, **k: warnings.append(a[0]))
        self.assertEqual((readings[DAILY.job]["build"], readings[DAILY.job]["artifact"]), ("100", None))
        self.assertEqual(len(warnings), 1)

    def test_a_missing_bucket_is_warned_not_read_as_never_ran(self):
        class NoBucket:
            def __call__(self, cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, "", f"ERROR: (gcloud.storage.cat) gs://{cmd[3].split('/')[2]} not found: 404.")
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=NoBucket(), log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertEqual(len(warnings), 1)
        self.assertIn("log bucket does not exist", warnings[0])

class AssessTest(unittest.TestCase):
    def reading(self, periodic, when, passed=True, artifact=None, build="100"):
        reading = {"job": periodic.job, "build": build, "finished_at": when.isoformat(timespec="seconds"), "passed": passed, "result": "SUCCESS" if passed else "FAILURE"}
        if periodic.artifact:
            reading["artifact"] = artifact
        return reading

    def test_a_passed_fresh_build_is_no_note(self):
        readings = {SWEEP.job: self.reading(SWEEP, NOW - timedelta(minutes=5)), DAILY.job: self.reading(DAILY, NOW - timedelta(days=1)), POST.job: self.reading(POST, NOW - timedelta(days=40))}
        self.assertEqual(periodics.assess(readings, NOW, {}), {})

    def test_a_failed_build_is_a_note_naming_the_refused_projects(self):
        artifact = {"dry_run": False, "outcomes": {"kube-agents-evals-3": {"outcome": "refused", "detail": "not a create or an in-place update: delete google_container_cluster.seeded_b"}, "kube-agents-evals-4": {"outcome": "applied", "detail": "2 to add"}}, "error": "1 project(s) not reconciled: kube-agents-evals-3"}
        readings = {DAILY.job: self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact=artifact)}
        notes = periodics.assess(readings, NOW, {})
        note = notes[DAILY.job]
        self.assertEqual((note["verdict"], note["build"], note["since"], note["dry_run"]), (periodics.VERDICT_FAILED, "100", NOW.isoformat(timespec="seconds"), False))
        self.assertEqual(note["detail"], ["kube-agents-evals-3: refused (not a create or an in-place update: delete google_container_cluster.seeded_b); next: a code change, or an entry in bench/tf/fleet/reconcile-allow.json", "run: 1 project(s) not reconciled: kube-agents-evals-3"])
        self.assertEqual(note["history_url"], f"{periodics.JOB_HISTORY_ROOT}/{DAILY.job}")
        self.assertIn("build 100 failed", periodics.evidence(note))
        # The next tick keeps the episode's start.
        later = periodics.assess(readings, NOW + timedelta(hours=1), notes)
        self.assertEqual(later[DAILY.job]["since"], note["since"])

    def test_a_failed_note_carries_how_the_build_died_and_the_evidence_says_it(self):
        reading = dict(self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"exit": "failed"}), node="gke-kube-agents-prow-default-pool-eb220b2a-ru4s", last_event="NodeNotReady", last_line="/bin/sh: python3: not found")
        note = periodics.assess({DAILY.job: reading}, NOW, {})[DAILY.job]
        self.assertEqual((note["node"], note["last_event"], note["last_line"]), (reading["node"], "NodeNotReady", "/bin/sh: python3: not found"))
        self.assertTrue(periodics.evidence(note).endswith("(log `/bin/sh: python3: not found`, node `gke-kube-agents-prow-default-pool-eb220b2a-ru4s`, pod event NodeNotReady)"), periodics.evidence(note))
        self.assertIsNone(periodics.cause_text(self.reading(DAILY, NOW, passed=False)))
        # A stale verdict carries none, whatever the reading says.
        stale = periodics.assess({DAILY.job: dict(reading, finished_at=(NOW - timedelta(days=3)).isoformat(timespec="seconds"))}, NOW, {})[DAILY.job]
        self.assertEqual((stale["verdict"], "last_line" in stale), (periodics.VERDICT_STALE, False))

    def test_the_gitlab_pass_rides_in_the_sweeps_note_and_summary(self):
        github = {"dry_run": False, "exit": "ok", "projects": 3, "failed": 0, "closed": 0, "outcomes": {}}
        gitlab = {"forge": "gitlab", "exit": "failed", "projects": 3, "failed": 1, "closed": 2, "outcomes": {"kube-agents-evals-5": {"closed": 1, "error": "left 1 merge request(s) open: !4"}}, "error": "1 project(s) not fully swept: kube-agents-evals-5; ledger token due", "gitlab_tokens": [
            {"name": "kube-agents-evals-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2027-10-05", "days_left": 363, "active": True, "warn": False, "urgent": False},
            {"name": "kube-agents-evals-ledger", "secret": "kube-agents-prow/gitlab-ledger-token", "expires_at": "2026-11-01", "days_left": 25, "active": True, "warn": True, "urgent": False},
        ]}
        reading = self.reading(SWEEP, NOW - timedelta(minutes=5), passed=False, artifact=github)
        reading["extra_artifacts"] = {periodics.GITLAB_SWEEP_ARTIFACT: gitlab}
        streaks = {SWEEP.job: {"build": "100", "projects": {}, "runs": periodics.SWEEP_RUN_ALERT_AFTER}}
        note = periodics.assess({SWEEP.job: reading}, NOW, {}, streaks=streaks)[SWEEP.job]
        self.assertEqual(note["detail"], [
            "gitlab kube-agents-evals-5: left 1 merge request(s) open: !4",
            "gitlab token kube-agents-prow/gitlab-ledger-token: expires 2026-11-01, in 25 day(s); rotate it (docs/ci-pool-projects.md 5.6)",
            "gitlab run: 1 project(s) not fully swept: kube-agents-evals-5; ledger token due",
        ])
        self.assertEqual(note["summary"], "the run failed after closing 0 pull request(s) across 3 project(s); GitLab: closed 2 merge request(s) across 3 project(s), 1 failed, 1 token(s) to rotate")
        self.assertIn("gitlab token kube-agents-prow/gitlab-ledger-token", periodics.evidence(note))
        # A dead token is named by its error line, and runs() carries the GitLab clause for the recovery message.
        gitlab["gitlab_tokens"][1] = {"name": "gitlab-ledger-token", "secret": "kube-agents-prow/gitlab-ledger-token", "active": False, "warn": True, "urgent": True, "error": "the token in kube-agents-prow/gitlab-ledger-token no longer authenticates (HTTP 401)"}
        note = periodics.assess({SWEEP.job: reading}, NOW, {}, streaks=streaks)[SWEEP.job]
        self.assertIn("gitlab token kube-agents-prow/gitlab-ledger-token: the token in kube-agents-prow/gitlab-ledger-token no longer authenticates (HTTP 401)", note["detail"])
        self.assertIn("GitLab: closed 2 merge request(s)", periodics.runs({SWEEP.job: reading})[SWEEP.job]["summary"])
        # Past DETAIL_LIMIT failed projects the cap line is marked as the pass's, so the thresholded detail keeps it.
        gitlab["outcomes"] = {f"kube-agents-evals-{n}": {"closed": 0, "error": "left 1 merge request(s) open"} for n in range(periodics.DETAIL_LIMIT + 2)}
        note = periodics.assess({SWEEP.job: reading}, NOW, {}, streaks=streaks)[SWEEP.job]
        self.assertIn("gitlab: and 2 more", note["detail"])

    def test_a_passed_sweep_whose_gitlab_report_names_a_due_token_is_a_token_note(self):
        """The sweep stays green on a due token (a month of red would read as
        failed projects), so the note is where the token is said; a failed
        build keeps its FAILED note, whose detail carries the same line."""
        github = {"dry_run": False, "exit": "ok", "projects": 3, "failed": 0, "closed": 0, "outcomes": {}}
        due = {"name": "kube-agents-evals-ledger", "secret": "kube-agents-prow/gitlab-ledger-token", "expires_at": "2026-11-01", "days_left": 25, "active": True, "warn": True, "urgent": False}
        gitlab = {"forge": "gitlab", "exit": "ok", "projects": 3, "failed": 0, "closed": 1, "outcomes": {}, "gitlab_tokens": [dict(due, name="kube-agents-evals-agent", secret="kube-agents-prow/gitlab-agent-token", days_left=300, warn=False), due]}
        reading = self.reading(SWEEP, NOW - timedelta(minutes=5), passed=True, artifact=github)
        reading["extra_artifacts"] = {periodics.GITLAB_SWEEP_ARTIFACT: gitlab}
        note = periodics.assess({SWEEP.job: reading}, NOW, {})[SWEEP.job]
        self.assertEqual((note["verdict"], note["result"], note["summary"]), ("TOKEN", "SUCCESS", "the run passed; 1 token(s) to rotate"))
        self.assertEqual(note["detail"], ["gitlab token kube-agents-prow/gitlab-ledger-token: expires 2026-11-01, in 25 day(s); rotate it (docs/ci-pool-projects.md 5.6)"])
        self.assertEqual((note["absence"], note["effect"], note["runbook"]), (periodics.TOKEN_ABSENCE, periodics.TOKEN_EFFECT, periodics.TOKEN_RUNBOOK))
        self.assertEqual(note["place"], SWEEP.place)
        self.assertIn("build 100 passed at", periodics.evidence(note), "a TOKEN note is a build that passed")
        # runs() says whether the report was read and names no token: False here,
        # True once rotated, None when the report was absent or unreadable.
        self.assertIs(periodics.runs({SWEEP.job: reading})[SWEEP.job]["tokens_current"], False)
        unread = dict(reading); unread.pop("extra_artifacts")
        self.assertIsNone(periodics.runs({SWEEP.job: unread})[SWEEP.job]["tokens_current"])
        broken = dict(reading, extra_artifacts={periodics.GITLAB_SWEEP_ARTIFACT: {"error": periodics.REPORT_UNREADABLE}})
        self.assertIsNone(periodics.runs({SWEEP.job: broken})[SWEEP.job]["tokens_current"])
        # A dead token is the same note; no token due is no note; a failed build is FAILED, not TOKEN.
        gitlab["gitlab_tokens"][1] = dict(due, active=False, error="the token in kube-agents-prow/gitlab-ledger-token no longer authenticates (HTTP 401)")
        self.assertIn("no longer authenticates", periodics.assess({SWEEP.job: reading}, NOW, {})[SWEEP.job]["detail"][0])
        gitlab["gitlab_tokens"][1] = dict(due, days_left=300, warn=False)
        self.assertEqual(periodics.assess({SWEEP.job: reading}, NOW, {}), {})
        self.assertIs(periodics.runs({SWEEP.job: reading})[SWEEP.job]["tokens_current"], True)
        gitlab["gitlab_tokens"][1] = due
        reading["passed"] = False
        streaks = {SWEEP.job: {"build": "100", "projects": {}, "runs": periodics.SWEEP_RUN_ALERT_AFTER}}
        self.assertEqual(periodics.assess({SWEEP.job: reading}, NOW, {}, streaks=streaks)[SWEEP.job]["verdict"], "FAILED")

    def test_a_job_past_its_stale_window_is_stale_whatever_its_last_verdict(self):
        readings = {DAILY.job: self.reading(DAILY, NOW - timedelta(hours=37)), POST.job: self.reading(POST, NOW - timedelta(days=30))}
        notes = periodics.assess(readings, NOW, {})
        self.assertEqual(sorted(notes), [DAILY.job], "a postsubmit has no cadence, so no age makes it stale")
        self.assertEqual(notes[DAILY.job]["verdict"], periodics.VERDICT_STALE)
        self.assertIn("no finished run since", periodics.evidence(notes[DAILY.job]))
        fresh = {DAILY.job: self.reading(DAILY, NOW - timedelta(hours=35))}
        self.assertEqual(periodics.assess(fresh, NOW, {}), {})

    def test_a_failed_postsubmit_is_retired_once_a_later_daily_has_dealt_with_its_projects(self):
        # The postsubmit has no window to retire it. A later daily that
        # reached the projects it failed on is the recovery (a pass, or a run
        # that failed elsewhere and applied them); one that passed without
        # reaching them is not; one that failed on a build that owes a hand
        # step, without reaching them, is the current story about the fleet,
        # so the older failure is not news beside it.
        failed = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"fleet_tree": "t1", "summary": {"refused": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "lock"}}})
        reached = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "t1", "summary": {"converged": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "converged", "detail": ""}}})
        decided = periodics.superseded_jobs({POST.job: failed, DAILY.job: reached})
        # The run the recovery was decided on rides with it: what the clear
        # cites, whether or not the tick that sends it read the daily.
        by = {key: periodics.runs({DAILY.job: reached})[DAILY.job][key] for key in ("build", "finished_at", "summary", "passed")}
        self.assertEqual(decided, {POST.job: {"build": "100", "recovery": True, "by": by}})
        self.assertEqual(by["build"], "100")
        self.assertEqual(periodics.assess({POST.job: failed, DAILY.job: reached}, NOW, {}, superseded=decided), {})
        # Reached at another fleet tree is no recovery: a daily that applied
        # evals-9 from the main it started on, before the merge the postsubmit
        # failed on, says nothing about that merge; neither does a report
        # with no tree.
        other_tree = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "t0", "summary": {"converged": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "converged", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: other_tree}), {})
        no_tree = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"summary": {"converged": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "converged", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: no_tree}), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "lock"}}}), DAILY.job: reached}), {})
        missed = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "t1", "summary": {"converged": 34, "not_reached": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "not_reached", "detail": "busy"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: missed}), {})
        self.assertIn(POST.job, periodics.assess({POST.job: failed, DAILY.job: missed}, NOW, {}, superseded={}))
        # A project a whole pass no longer lists has left the pool (a stray
        # registration removed, as the note's own next step says): dealt
        # with. A pass that is not whole says nothing about it.
        gone = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "t1", "mode": "all", "visited": 1, "mapped": 1, "summary": {"converged": 1}, "outcomes": {"kube-agents-evals-3": {"outcome": "converged", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: gone})[POST.job]["recovery"], True)
        partial = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "t1", "mode": "all", "visited": 1, "mapped": 2, "summary": {"converged": 1}, "outcomes": {"kube-agents-evals-3": {"outcome": "converged", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: partial}), {})
        # A failed build that names no project (the pool busy for its whole
        # budget, a Boskos fault before the walk) reached nothing: only a
        # whole pass at its tree recovers it, not any pass that reached
        # something.
        nameless = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"fleet_tree": "t1", "outcomes": {}})
        self.assertEqual(periodics.superseded_jobs({POST.job: nameless, DAILY.job: reached}), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: nameless, DAILY.job: partial}), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: nameless, DAILY.job: gone})[POST.job]["recovery"], True)
        # A failed build whose report is unreadable names no project because
        # nothing can be read: no later pass recovers it, a later failed
        # daily still silences it.
        unread = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"error": periodics.REPORT_UNREADABLE})
        self.assertEqual(periodics.superseded_jobs({POST.job: unread, DAILY.job: reached}), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: self.reading(POST, NOW - timedelta(days=2), passed=False, artifact=None), DAILY.job: reached}), {})
        # A failed daily that is itself news silences the older note but is no recovery.
        daily_failed = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"summary": {"failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "Error acquiring the state lock: ID 1"}}})
        decided = periodics.superseded_jobs({POST.job: failed, DAILY.job: daily_failed})
        self.assertEqual(decided, {POST.job: {"build": "100", "recovery": False}})
        notes = periodics.assess({POST.job: failed, DAILY.job: daily_failed}, NOW, {}, superseded=decided)
        self.assertEqual(sorted(notes), [DAILY.job], "the daily's own note is the current story")
        # A failed daily the next run retries writes no note of its own, so it
        # silences nothing: the postsubmit's hand step stays in the notes.
        daily_retry = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"summary": {"failed": 1, "not_reached": 1}, "outcomes": {"kube-agents-evals-2": {"outcome": "failed", "detail": "ZONE_RESOURCE_POOL_EXHAUSTED"}, "kube-agents-evals-9": {"outcome": "not_reached", "detail": "busy"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: daily_retry}), {})
        refused = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"fleet_tree": "t1", "summary": {"refused": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "refused", "detail": "delete x"}}})
        readings = {POST.job: refused, DAILY.job: daily_retry}
        self.assertEqual(sorted(periodics.assess(readings, NOW, {}, streaks=periodics.streaks(readings, None), superseded=periodics.superseded_jobs(readings))), [POST.job])
        # A daily that failed elsewhere but reached and applied the project at
        # the same tree is the recovery, cited like a pass; one in which the
        # project failed again, or was not held, is not, whatever else it did.
        applied_elsewhere_failed = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, build="200", artifact={"fleet_tree": "t1", "summary": {"applied": 1, "failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": "2 to add"}, "kube-agents-evals-2": {"outcome": "failed", "detail": "ZONE_RESOURCE_POOL_EXHAUSTED"}}})
        decided = periodics.superseded_jobs({POST.job: refused, DAILY.job: applied_elsewhere_failed})
        self.assertEqual((decided[POST.job]["recovery"], decided[POST.job]["by"]["build"], decided[POST.job]["by"]["passed"]), (True, "200", False))
        self.assertEqual(periodics.assess({POST.job: refused, DAILY.job: applied_elsewhere_failed}, NOW, {}, streaks=periodics.streaks({POST.job: refused, DAILY.job: applied_elsewhere_failed}, None), superseded=decided), {})
        failed_again = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"fleet_tree": "t1", "summary": {"failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "ZONE_RESOURCE_POOL_EXHAUSTED"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: refused, DAILY.job: failed_again}), {})
        other_tree_failed = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"fleet_tree": "t0", "summary": {"applied": 1, "failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}, "kube-agents-evals-2": {"outcome": "failed", "detail": "x"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: refused, DAILY.job: other_tree_failed}), {})
        # A failed run that applied the project while owing a hand step elsewhere recovers rather than silences.
        locked_elsewhere = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"fleet_tree": "t1", "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}, "kube-agents-evals-2": {"outcome": "failed", "detail": "Error acquiring the state lock: ID 1"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: refused, DAILY.job: locked_elsewhere})[POST.job]["recovery"], True)
        # A failed build naming no project still needs a whole pass that passed.
        whole_failed = self.reading(DAILY, NOW - timedelta(hours=1), passed=False, artifact={"fleet_tree": "t1", "mode": "all", "visited": 2, "mapped": 2, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}, "kube-agents-evals-2": {"outcome": "failed", "detail": "x"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: nameless, DAILY.job: whole_failed}), {})
        # A silence carried from a daily that was news ends on the next daily
        # that is not: the carried map is not kept over a retry-shaped failure.
        silenced = periodics.superseded_jobs({POST.job: refused, DAILY.job: daily_failed})
        self.assertEqual(silenced, {POST.job: {"build": "100", "recovery": False}})
        self.assertEqual(periodics.superseded_jobs(readings, silenced), {})
        self.assertEqual(sorted(periodics.assess(readings, NOW, {}, streaks=periodics.streaks(readings, None), superseded=periodics.superseded_jobs(readings, silenced))), [POST.job])
        earlier_daily = self.reading(DAILY, NOW - timedelta(days=3), artifact={"fleet_tree": "t1", "outcomes": {"kube-agents-evals-9": {"outcome": "converged", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: earlier_daily}), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed}), {})
        # Sticky for the same failed build: a tick blind to the daily, or a
        # later failing daily, does not re-open a retired failure as news;
        # a new failed build is decided afresh.
        carried = {POST.job: {"build": "100", "recovery": True}}
        self.assertEqual(periodics.superseded_jobs({POST.job: failed}, carried), carried)
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: daily_failed}, carried), carried)
        self.assertEqual(periodics.assess({POST.job: failed}, NOW, {}, superseded=carried), {})
        newer = self.reading(POST, NOW - timedelta(hours=2), passed=False, build="101", artifact={"outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "lock"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: newer}, carried), {})
        # A tick blind to the postsubmit itself (its pointer, finished.json or
        # report unreadable) carries the entry unchanged; a reading that shows
        # the build passed, or a newer one, is what ends it.
        self.assertEqual(periodics.superseded_jobs({}, carried), carried)
        self.assertEqual(periodics.superseded_jobs({DAILY.job: daily_failed}, carried), carried)
        passed_post = self.reading(POST, NOW - timedelta(hours=1), passed=True, build="102")
        self.assertEqual(periodics.superseded_jobs({POST.job: passed_post}, carried), {})
        # And a carried silence becomes a recovery once a later daily reaches the projects.
        silenced = {POST.job: {"build": "100", "recovery": False}}
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: reached}, silenced), {POST.job: {"build": "100", "recovery": True, "by": by}})
        self.assertEqual(periodics.superseded_jobs({POST.job: unread, DAILY.job: daily_failed}), {POST.job: {"build": "100", "recovery": False}})
        # A silence ends when the daily that cast it passes without reaching
        # the projects: its own note clears, and the failure it hid is open
        # again (not news: the told key still holds). A failed daily keeps it.
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: missed}, silenced), {})
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: daily_failed}, silenced), silenced)
        # `by` rides through a tick blind to the daily and through a later
        # failed daily; a recovery never cites a run other than its own.
        with_by = {POST.job: {"build": "100", "recovery": True, "by": {"build": "9", "finished_at": "2026-09-14T08:40:00+00:00", "summary": "35 visited: 35 converged"}}}
        self.assertEqual(periodics.superseded_jobs({POST.job: failed}, with_by), with_by)
        self.assertEqual(periodics.superseded_jobs({POST.job: failed, DAILY.job: daily_failed}, with_by), with_by)

    def test_a_failure_written_before_the_input_hash_is_recovered_by_a_hashed_daily_that_reached_it(self):
        # Trees of different kinds are not compared. The report of a build
        # written before the input hash carries a 40-hex git tree id, every
        # later one the 64-hex hash; no later daily could ever match the
        # old one, so the reach check decides alone (the 2026-10-08 postsubmit
        # failure, otherwise orange until the next stack merge).
        git_id, input_hash = "d" * 40, "7" * 64
        old_kind = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"fleet_tree": git_id, "summary": {"failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "forbidden"}}})
        new_kind = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": input_hash, "summary": {"applied": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: old_kind, DAILY.job: new_kind})[POST.job]["recovery"], True)
        new_kind_missed = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": input_hash, "summary": {"applied": 34, "not_reached": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "not_reached", "detail": "busy"}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: old_kind, DAILY.job: new_kind_missed}), {})
        new_failed = self.reading(POST, NOW - timedelta(days=2), passed=False, artifact={"fleet_tree": input_hash, "summary": {"failed": 1}, "outcomes": {"kube-agents-evals-9": {"outcome": "failed", "detail": "forbidden"}}})
        # Only the input hash earns the exemption: a daily whose tree is
        # neither shape says nothing.
        odd = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "unknown", "summary": {"applied": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: old_kind, DAILY.job: odd}), {})
        # The other way round, an old-kind daily against a new-kind failure,
        # is a daily from before the merge the failure applied: no recovery.
        old_daily = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": git_id, "summary": {"applied": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: new_failed, DAILY.job: old_daily}), {})
        # Same kind, different tree, stays what it was: no recovery.
        other_hash = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"fleet_tree": "8" * 64, "summary": {"applied": 35}, "outcomes": {"kube-agents-evals-9": {"outcome": "applied", "detail": ""}}})
        self.assertEqual(periodics.superseded_jobs({POST.job: new_failed, DAILY.job: other_hash}), {})

    def test_a_postsubmit_build_with_no_finish_time_is_still_said_without_a_window(self):
        readings = {POST.job: {"job": POST.job, "build": "9", "finished_at": None, "passed": True, "result": "SUCCESS", "artifact": None}}
        note = periodics.assess(readings, NOW, {})[POST.job]
        self.assertEqual((note["verdict"], note["stale_after_h"]), (periodics.VERDICT_STALE, None))
        self.assertIn("finished.json does not give", periodics.evidence(note))
        self.assertNotIn("None", periodics.evidence(note))

    def test_the_reconcile_summary_reads_the_visited_count_and_plain_words(self):
        artifact = {"visited": 35, "summary": {"applied": 2, "converged": 31, "unchanged": 0, "planned": 0, "busy": 0, "refused": 0, "failed": 0, "interrupted": 0, "not_reached": 2}}
        self.assertEqual(periodics.run_summary(DAILY, artifact, passed=True), "35 visited: 2 applied, 31 converged, 2 not reached")
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {"applied": 3, "unchanged": 9}}, passed=True), "3 applied, 9 unchanged")
        self.assertEqual(periodics.run_summary(DAILY, {"visited": 0, "summary": {"not_reached": 35}}, passed=True), "0 visited: 35 not reached")

    def test_the_reconcile_detail_names_the_next_step_the_not_reached_and_the_unused_allowlist(self):
        artifact = {
            "outcomes": {
                "kube-agents-evals-3": {"outcome": "refused", "detail": "1 refused: delete x", "allowlist_unused": ["google_compute_disk.gone"]},
                "kube-agents-evals-4": {"outcome": "failed", "detail": "tofu apply exited 1: boom", "allowlist_unused": ["google_compute_disk.gone"]},
                "kube-agents-evals-5": {"outcome": "interrupted", "detail": "terminated (signal 15) while tofu ran; ... the next run tells whether it needs force-unlock"},
                "kube-agents-evals-6": {"outcome": "not_reached", "detail": "not started: 100s left in the run's budget, under the 3600s per-project ceiling; the next run takes it"},
                "kube-agents-evals-7": {"outcome": "not_reached", "detail": "not started: 100s left in the run's budget, under the 3600s per-project ceiling; the next run takes it"},
                "kube-agents-evals-8": {"outcome": "converged", "detail": "re-stamp", "allowlist_unused": ["google_compute_disk.gone"]},
            },
            "error": "2 project(s) not reconciled: kube-agents-evals-3, kube-agents-evals-4",
        }
        artifact["visited"] = 6
        artifact["mapped"] = 6
        artifact["mode"] = "all"
        lines = periodics.reconcile_detail(artifact)
        self.assertEqual(lines[0], "kube-agents-evals-3: refused (1 refused: delete x); next: a code change, or an entry in bench/tf/fleet/reconcile-allow.json")
        self.assertEqual(lines[1], "kube-agents-evals-4: failed (tofu apply exited 1: boom); next: nothing by hand, the next run retries it")
        # A failure the next run cannot clear names its hand step.
        stray = {"outcomes": {"kube-agents-evals-99": {"outcome": "failed", "detail": "not a mapped pool project (gitops_repo_for_project in hack/ci-deploy.sh)"}}}
        self.assertTrue(periodics.reconcile_detail(stray)[0].endswith(periodics.RECONCILE_NEXT_STEP_UNMAPPED))
        no_tofu = {"outcomes": {"p": {"outcome": "failed", "detail": "could not run tofu (FileNotFoundError: [Errno 2] No such file or directory: 'tofu')"}}}
        self.assertTrue(periodics.reconcile_detail(no_tofu)[0].endswith(periodics.RECONCILE_NEXT_STEP_RUNNER))
        # tofu's own lock error counts as locked too, and a non-string detail does not crash the tick.
        locked = {"outcomes": {"p": {"outcome": "failed", "detail": "tofu plan exited 1: Error acquiring the state lock: ConditionNotMet ... Lock Info: ID 1234"}}}
        self.assertTrue(periodics.reconcile_detail(locked)[0].endswith(periodics.RECONCILE_NEXT_STEP_LOCKED))
        # The 600-character tail the writer keeps can cut the header; the
        # Lock Info block and the trailer survive it.
        for tail in ("...  Lock Info:\n  ID: 1234\n  Path: gs://p-tf-state/seeded-fleet/default.tflock", "... OpenTofu acquires a state lock to protect the state from being written by multiple users at the same time."):
            cut = {"outcomes": {"p": {"outcome": "failed", "detail": "tofu plan exited 1: " + tail}}}
            self.assertTrue(periodics.reconcile_detail(cut)[0].endswith(periodics.RECONCILE_NEXT_STEP_LOCKED), tail)
        odd = {"outcomes": {"p": {"outcome": "failed", "detail": 1}, "q": {"outcome": "refused", "detail": True}}}
        self.assertEqual(len(periodics.reconcile_detail(odd)), 2)
        # A ceiling cut is not yet a lock: the runbook says force-unlock only
        # once the next run fails on it, and that run's message carries the
        # lock ID the command needs.
        ceiling = {"outcomes": {"p": {"outcome": "failed", "detail": "did not finish within 3600s; tofu was interrupted, and killed if it did not stop within 120s, which leaves the state locked; the next run tells whether it needs force-unlock"}}}
        self.assertEqual(periodics.reconcile_detail(ceiling), ["p: failed (did not finish within 3600s; tofu was interrupted, and killed if it did not stop within 120s, which leaves the state locked; the next run tells whether it needs force-unlock); next: the next run retries it, and force-unlocks only if it fails on the lock"])
        self.assertEqual(lines[2], "kube-agents-evals-5: interrupted (terminated (signal 15) while tofu ran; ... the next run tells whether it needs force-unlock); next: the next run retries it, and force-unlocks only if it fails on the lock")
        self.assertEqual(lines[3], "2 not reached (not started: 100s left in the run's budget, under the 3600s per-project ceiling; the next run takes it)")
        # The interrupted project carries no allowlist verdict, so this run
        # says nothing about the entry the others did not need.
        self.assertEqual(lines[4], "run: 2 project(s) not reconciled: kube-agents-evals-3, kube-agents-evals-4")
        self.assertEqual(len(lines), 5)

    def test_an_allowlist_entry_some_project_still_needed_is_not_called_unused(self):
        artifact = {"outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}, "p2": {"outcome": "applied", "detail": "", "allowlist_unused": []}}}
        self.assertEqual(periodics.reconcile_detail(artifact), [])
        # A project whose plan was never read carries no verdict, and a run
        # that did not reach every mapped project says nothing about the
        # allowlist: the projects it missed are the ones that may still need
        # the entry.
        artifact = {"mode": "all", "visited": 1, "mapped": 2, "outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}, "p2": {"outcome": "busy", "detail": ""}}}
        self.assertEqual(periodics.reconcile_detail(artifact), [])
        # A visited project whose plan was never read (failed at init) carries
        # no verdict, and that is the project that may still need the entry.
        artifact = {"mode": "all", "visited": 2, "mapped": 2, "outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}, "p2": {"outcome": "failed", "detail": "init"}}}
        self.assertFalse(any(line.startswith("allowlist:") for line in periodics.reconcile_detail(artifact)))
        artifact = {"mode": "all", "visited": 2, "mapped": 2, "outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}, "p2": {"outcome": "converged", "detail": "", "allowlist_unused": ["a"]}}}
        self.assertEqual(periodics.reconcile_detail(artifact), ["allowlist: 1 entry no plan needed, remove it: a"])
        # A drifted or named run's `mapped` is its own list, not the pool: no claim.
        for mode in ("drifted", "project"):
            artifact["mode"] = mode
            self.assertEqual(periodics.reconcile_detail(artifact), [], mode)
        self.assertEqual(periodics.reconcile_detail({"mode": "all", "outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}}}), [], "no visited/mapped counts, no claim")
        # A foreign artifact with non-string entries must not kill the tick:
        # a list that is not all strings is no verdict at all.
        for odd in ([["a"]], ["a", 1], [{"x": 1}]):
            artifact = {"mode": "all", "visited": 2, "mapped": 2, "outcomes": {"p1": {"outcome": "applied", "detail": "", "allowlist_unused": odd}, "p2": {"outcome": "applied", "detail": "", "allowlist_unused": ["a"]}}}
            self.assertEqual(periodics.reconcile_detail(artifact), [], odd)

    def test_the_failed_markers_are_the_words_the_script_writes(self):
        # The reader classifies a `failed` by words of the writer's reasons.
        # Nothing else holds the two files together: a reason reworded in
        # hack/fleet_reconcile.py and not here would restore "nothing by
        # hand" beside a detail that names a hand step.
        spec = importlib.util.spec_from_file_location("fleet_reconcile_markers", REPO / "hack" / "fleet_reconcile.py")
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        self.assertIn(periodics.RECONCILE_UNMAPPED_MARKER, script.REASON_UNMAPPED)
        self.assertIn(periodics.RECONCILE_CEILING_MARKER, script.REASON_CEILING)
        self.assertIn(periodics.RECONCILE_CEILING_MARKER, script.REASON_INTERRUPTED)
        self.assertIn(periodics.RECONCILE_RUNNER_MARKER, script.REASON_RUNNER)
        # And the ceiling words are not an instruction the runbook forbids yet.
        self.assertNotIn(": tofu force-unlock", script.REASON_CEILING + script.REASON_INTERRUPTED)

    def test_runs_carry_whether_the_build_was_a_dry_run(self):
        reading = self.reading(DAILY, NOW - timedelta(hours=1), artifact={"dry_run": True, "summary": {"planned": 3}})
        self.assertEqual(periodics.runs({DAILY.job: reading})[DAILY.job]["dry_run"], True)

    def test_no_reading_writes_no_note(self):
        self.assertEqual(periodics.assess({}, NOW, {DAILY.job: {"since": "x"}}), {})

    def test_the_detail_is_capped_on_projects_and_the_run_line_follows(self):
        outcomes = {f"kube-agents-evals-{i}": {"outcome": "failed", "detail": "x"} for i in range(1, 9)}
        lines = periodics.reconcile_detail({"outcomes": outcomes, "error": "8 project(s) not reconciled"})
        self.assertEqual(len(lines), periodics.DETAIL_LIMIT + 2)
        self.assertEqual(lines[periodics.DETAIL_LIMIT], f"and {8 - periodics.DETAIL_LIMIT} more")
        self.assertEqual(lines[-1], "run: 8 project(s) not reconciled")

    def test_a_pointer_or_listing_of_digit_lookalikes_is_not_a_build(self):
        # str.isdigit admits what int rejects; the reader keys on isdecimal.
        root = f"{periodics.LOGS_ROOT}/{SWEEP.job}"
        objects = archive(SWEEP.job, {"8": (finished(NOW - timedelta(minutes=3)), None)})
        objects[f"{root}/{periodics.POINTER}"] = "\u00b2\n"
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects), log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertIn("not a build id", warnings[0])
        objects = archive(SWEEP.job, {"9": (None, None), "8": (finished(NOW - timedelta(minutes=13)), None)})
        objects[f"{root}/\u2460/started.json"] = "{}"
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects))
        self.assertEqual(readings[SWEEP.job]["build"], "8")

    def test_an_unreadable_artifact_is_a_blind_tick_and_a_cut_one_is_said(self):
        root = f"{periodics.LOGS_ROOT}/{DAILY.job}"
        report = {"outcomes": {"kube-agents-evals-3": {"outcome": "refused", "detail": "x"}}}
        objects = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), report)})
        denied = FakeGcloud(objects, denied={f"{root}/100/{periodics.ARTIFACTS_DIR}/{periodics.RECONCILE_ARTIFACT}"})
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=denied, log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertEqual(len(warnings), 1)
        # Present but cut short: no later tick can read it either, so the
        # failure is a reading whose detail says the report was unreadable.
        objects[f"{root}/100/{periodics.ARTIFACTS_DIR}/{periodics.RECONCILE_ARTIFACT}"] = '{"outcomes": {'
        warnings.clear()
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(objects), log=lambda *a, **k: warnings.append(a[0]))
        self.assertIn("not a JSON object", warnings[0])
        self.assertEqual(periodics.reconcile_detail(readings[DAILY.job]["artifact"]), [f"run: {periodics.REPORT_UNREADABLE}"])
        # A passed build's report is read too: the recovery message says what the run did.
        passed = FakeGcloud(archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=True), report)}))
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=passed)
        self.assertEqual(readings[DAILY.job]["artifact"], report)
        # A run that wrote no artifact is a reading without one.
        absent = archive(DAILY.job, {"100": (finished(NOW - timedelta(hours=1), passed=False), None)})
        with tempfile.TemporaryDirectory() as tmp:
            readings = periodics.fetch(pathlib.Path(tmp), watched=(DAILY,), runner=FakeGcloud(absent))
        self.assertIsNone(readings[DAILY.job]["artifact"])

    def test_a_stale_note_without_a_finish_time_says_the_window_cannot_be_measured(self):
        readings = {DAILY.job: {"job": DAILY.job, "build": "5", "finished_at": None, "passed": True, "result": "SUCCESS"}}
        note = periodics.assess(readings, NOW, {})[DAILY.job]
        self.assertEqual(note["verdict"], periodics.VERDICT_STALE)
        self.assertIn("cannot be measured", periodics.evidence(note))
        self.assertNotIn("finished nothing", periodics.evidence(note))

    def test_a_listing_that_fails_and_a_bad_pointer_are_said(self):
        root = f"{periodics.LOGS_ROOT}/{SWEEP.job}"
        objects = archive(SWEEP.job, {"9": (None, None), "8": (finished(NOW - timedelta(minutes=13)), None)})
        warnings = []
        denied = FakeGcloud(objects, denied={f"{root}/"})
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=denied, log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertEqual(len(warnings), 1)
        self.assertIn("could not list", warnings[0])
        objects[f"{root}/{periodics.POINTER}"] = "\n"
        warnings.clear()
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(periodics.fetch(pathlib.Path(tmp), watched=(SWEEP,), runner=FakeGcloud(objects), log=lambda *a, **k: warnings.append(a[0])), {})
        self.assertIn("not a build id", warnings[0])

    def test_streaks_count_consecutive_failed_checks_per_project_and_per_run(self):
        def reading(build, passed, outcomes):
            return {"job": SWEEP.job, "build": build, "finished_at": NOW.isoformat(timespec="seconds"), "passed": passed, "result": "SUCCESS" if passed else "FAILURE",
                    "artifact": {"projects": len(outcomes), "closed": 0, "failed": 0, "left_for_next_run": 0, "outcomes": outcomes}}
        fail = {"error": "HTTP 401 Unauthorized: owner mismatch"}
        ok = {"closed": 1}
        one = periodics.streaks({SWEEP.job: reading("1", False, {"kube-agents-evals-3": fail, "kube-agents-evals-4": ok})}, None)
        self.assertEqual(one[SWEEP.job], {"build": "1", "projects": {"kube-agents-evals-3": 1}, "runs": 1})
        # The same build read again on the next check counts nothing twice.
        self.assertEqual(periodics.streaks({SWEEP.job: reading("1", False, {"kube-agents-evals-3": fail})}, one)[SWEEP.job], one[SWEEP.job])
        # A new failed build: evals-3 again (2), evals-5 (1); evals-4, not reached, had nothing to keep.
        two = periodics.streaks({SWEEP.job: reading("2", False, {"kube-agents-evals-3": fail, "kube-agents-evals-5": fail})}, one)
        self.assertEqual(two[SWEEP.job], {"build": "2", "projects": {"kube-agents-evals-3": 2, "kube-agents-evals-5": 1}, "runs": 2})
        # A failed build that did not reach evals-5 (busy) keeps its count.
        three = periodics.streaks({SWEEP.job: reading("3", False, {"kube-agents-evals-3": fail})}, two)
        self.assertEqual(three[SWEEP.job]["projects"], {"kube-agents-evals-3": 3, "kube-agents-evals-5": 1})
        # A failed build in which evals-5 succeeded drops its count while another project fails the run.
        dropped = periodics.streaks({SWEEP.job: reading("3b", False, {"kube-agents-evals-3": fail, "kube-agents-evals-5": ok})}, three)
        self.assertEqual(dropped[SWEEP.job]["projects"], {"kube-agents-evals-3": 4})
        # A clean build clears every count: a project it did not reach was busy, not failing.
        four = periodics.streaks({SWEEP.job: reading("4", True, {"kube-agents-evals-3": ok})}, three)
        self.assertEqual(four[SWEEP.job], {"build": "4", "projects": {}, "runs": 0})
        # No reading keeps everything.
        self.assertEqual(periodics.streaks({}, three)[SWEEP.job], three[SWEEP.job])

    def test_a_single_failed_sweep_check_is_not_news_and_two_in_a_row_are(self):
        def reading(build, passed, outcomes):
            return {"job": SWEEP.job, "build": build, "finished_at": NOW.isoformat(timespec="seconds"), "passed": passed, "result": "SUCCESS" if passed else "FAILURE",
                    "artifact": {"projects": len(outcomes), "closed": 0, "failed": sum(1 for o in outcomes.values() if "error" in o), "left_for_next_run": 0, "outcomes": outcomes}}
        fail = {"error": "HTTP 401 Unauthorized: owner mismatch request by x, currently owned by "}
        readings = {SWEEP.job: reading("1", False, {"kube-agents-evals-3": fail})}
        streaks = periodics.streaks(readings, None)
        self.assertEqual(periodics.assess(readings, NOW, None, streaks=streaks), {}, "one flap is not news")
        # The second consecutive failed check is; a project that failed in both leads the detail with its count.
        readings = {SWEEP.job: reading("2", False, {"kube-agents-evals-3": fail, "kube-agents-evals-4": fail})}
        streaks = periodics.streaks(readings, streaks)
        note = periodics.assess(readings, NOW, None, streaks=streaks)[SWEEP.job]
        self.assertEqual(note["detail"], [
            "kube-agents-evals-3: failed in 2 consecutive checks (HTTP 401 Unauthorized: owner mismatch request by x, currently owned by )",
            "kube-agents-evals-4: HTTP 401 Unauthorized: owner mismatch request by x, currently owned by ",
        ])
        # A project with an old count that this build did not reach is not named as persisting.
        readings = {SWEEP.job: reading("3", False, {"kube-agents-evals-4": fail})}
        streaks = periodics.streaks(readings, streaks)
        self.assertEqual(periodics.assess(readings, NOW, None, streaks=streaks)[SWEEP.job]["detail"][0], "kube-agents-evals-4: failed in 2 consecutive checks (HTTP 401 Unauthorized: owner mismatch request by x, currently owned by )")
        # The cap bounds the merged list, and the run's own lines follow it.
        many = {f"kube-agents-evals-{n}": fail for n in range(10, 22)}
        readings = {SWEEP.job: dict(reading("4", False, many), artifact=dict(reading("4", False, many)["artifact"], left_for_next_run=7))}
        streaks = periodics.streaks(readings, streaks)
        detail = periodics.assess(readings, NOW, None, streaks=streaks)[SWEEP.job]["detail"]
        self.assertEqual(detail[periodics.DETAIL_LIMIT], "and 7 more")
        self.assertEqual(detail[-1], "7 write(s) left for the next run (the run's write budget)")
        self.assertEqual(len(detail), periodics.DETAIL_LIMIT + 2)
        # A reconcile's first failed build is news, with its own lines untouched:
        # the daily runs once a day, so waiting for a second would hold it a day.
        self.assertEqual({DAILY.run_alert_after, periodics.WATCHED_BY_JOB[periodics.RECONCILE_POSTSUBMIT_JOB].run_alert_after}, {periodics.FIRST_FAILURE})
        weekly = {"job": DAILY.job, "build": "7", "finished_at": NOW.isoformat(timespec="seconds"), "passed": False, "result": "FAILURE",
                  "artifact": {"outcomes": {"kube-agents-evals-3": {"outcome": "refused", "detail": "delete x"}}}}
        streaks = periodics.streaks({DAILY.job: weekly}, None)
        self.assertEqual(periodics.assess({DAILY.job: weekly}, NOW, None, streaks=streaks)[DAILY.job]["detail"], [f"kube-agents-evals-3: refused (delete x); next: {periodics.RECONCILE_NEXT_STEP['refused']}"])
        # Without streaks (a caller that has none), a failed build is a note as before.
        self.assertIn(SWEEP.job, periodics.assess({SWEEP.job: reading("1", False, {"kube-agents-evals-3": fail})}, NOW, None))

    def test_a_reconcile_failure_the_next_run_retries_is_news_once_a_project_fails_twice(self):
        def reading(build, outcomes, **report):
            return {"job": DAILY.job, "build": build, "finished_at": NOW.isoformat(timespec="seconds"), "passed": False, "result": "FAILURE",
                    "artifact": dict({"exit": "failed", "mode": "all", "outcomes": outcomes, "error": "%d project(s) not reconciled" % len(outcomes)}, **report)}
        token = {"outcome": "failed", "detail": "tofu apply exit 1: Error: Invalid credentials (plan token expired)"}
        stockout = {"outcome": "failed", "detail": "tofu apply exit 1: ZONE_RESOURCE_POOL_EXHAUSTED"}
        self.assertEqual({p.job for p in periodics.WATCHED if p.actionable_or_persistent}, {DAILY.job, POST.job})
        # Run 1: one project's failure the next run retries is not news, but it is counted.
        readings = {DAILY.job: reading("1", {"kube-agents-evals-40": token, "kube-agents-evals-2": {"outcome": "applied", "detail": "2 to add"}})}
        streaks = periodics.streaks(readings, None)
        self.assertEqual(periodics.assess(readings, NOW, None, streaks=streaks), {})
        self.assertEqual(streaks[DAILY.job]["projects"], {"kube-agents-evals-40": 1})
        # Run 2 failing a different project, evals-40 applied: still not news.
        readings = {DAILY.job: reading("2", {"kube-agents-evals-2": stockout, "kube-agents-evals-40": {"outcome": "applied", "detail": "1 to add"}})}
        streaks = periodics.streaks(readings, streaks)
        self.assertEqual(periodics.assess(readings, NOW, None, streaks=streaks), {})
        # Run 3 failing evals-2 again: news, led by the project and its count.
        readings = {DAILY.job: reading("3", {"kube-agents-evals-2": stockout, "kube-agents-evals-40": token})}
        streaks = periodics.streaks(readings, streaks)
        note = periodics.assess(readings, NOW, None, streaks=streaks)[DAILY.job]
        self.assertEqual(note["detail"][0], f"kube-agents-evals-2: failed in 2 consecutive checks (failed (tofu apply exit 1: ZONE_RESOURCE_POOL_EXHAUSTED)); next: {periodics.RECONCILE_NEXT_STEP['failed']}")
        self.assertEqual(note["detail"][1], f"kube-agents-evals-40: failed (tofu apply exit 1: Error: Invalid credentials (plan token expired)); next: {periodics.RECONCILE_NEXT_STEP['failed']}")
        # A hand step beside a persisting project keeps its own next step.
        locked = {"outcome": "failed", "detail": "Error acquiring the state lock: ID 1"}
        both = periodics.assess({DAILY.job: reading("3", {"kube-agents-evals-2": stockout, "kube-agents-evals-3": locked})}, NOW, None, streaks=streaks)[DAILY.job]
        self.assertEqual(both["detail"][1], f"kube-agents-evals-3: failed (Error acquiring the state lock: ID 1); next: {periodics.RECONCILE_NEXT_STEP_LOCKED}")
        self.assertEqual(note["detail"][-1], "run: 2 project(s) not reconciled")
        # A clean run clears the counts; the next one-off is silent again.
        streaks = periodics.streaks({DAILY.job: dict(reading("4", {}), passed=True)}, streaks)
        readings = {DAILY.job: reading("5", {"kube-agents-evals-2": stockout})}
        streaks = periodics.streaks(readings, streaks)
        self.assertEqual(periodics.assess(readings, NOW, None, streaks=streaks), {})
        # A project a failed run listed as busy or not reached keeps its count:
        # the reconcile's report names every mapped project, unlike the sweep's.
        held = {"outcome": "not_reached", "detail": "not free in Boskos before the run's budget ran out"}
        streaks = periodics.streaks({DAILY.job: reading("5b", {"kube-agents-evals-2": held, "kube-agents-evals-40": token})}, streaks)
        self.assertEqual(streaks[DAILY.job]["projects"], {"kube-agents-evals-2": 1, "kube-agents-evals-40": 1})
        readings = {DAILY.job: reading("5c", {"kube-agents-evals-2": stockout, "kube-agents-evals-40": {"outcome": "busy", "detail": "leased"}})}
        streaks = periodics.streaks(readings, streaks)
        self.assertEqual(streaks[DAILY.job]["projects"], {"kube-agents-evals-2": 2, "kube-agents-evals-40": 1})
        self.assertIn(DAILY.job, periodics.assess(readings, NOW, None, streaks=streaks))
        # Shapes that owe a hand step are news on their first build, with the report's own lines.
        first = periodics.streaks({DAILY.job: reading("6", {})}, None)
        for name, outcomes, report in (
            ("refused", {"kube-agents-evals-3": {"outcome": "refused", "detail": "delete x"}}, {}),
            ("locked", {"kube-agents-evals-3": {"outcome": "failed", "detail": "Error acquiring the state lock: ID 1"}}, {}),
            ("unmapped", {"kube-agents-evals-99": {"outcome": "failed", "detail": "not a mapped pool project"}}, {}),
            ("runner", {"kube-agents-evals-3": {"outcome": "failed", "detail": "could not run tofu (No such file)"}}, {}),
            ("no project reached", {"kube-agents-evals-3": {"outcome": "not_reached", "detail": "Boskos unreachable"}}, {"visited": 0}),
            ("main check", {"kube-agents-evals-3": stockout}, {"main_check_error": "git fetch failed"}),
            ("unreadable", None, None),
        ):
            with self.subTest(name):
                r = reading("6", outcomes, **report) if outcomes is not None else dict(reading("6", {}), artifact={"error": periodics.REPORT_UNREADABLE})
                self.assertIn(DAILY.job, periodics.assess({DAILY.job: r}, NOW, None, streaks=first), name)
        self.assertEqual(periodics.assess({DAILY.job: reading("6", {"kube-agents-evals-3": {"outcome": "refused", "detail": "delete x"}})}, NOW, None, streaks=first)[DAILY.job]["detail"][0],
                         f"kube-agents-evals-3: refused (delete x); next: {periodics.RECONCILE_NEXT_STEP['refused']}")
        # A run that wrote no report, and a tick with no counts to carry, note a one-off as before.
        self.assertIn(DAILY.job, periodics.assess({DAILY.job: dict(reading("6", {}), artifact=None)}, NOW, None, streaks=first))
        self.assertIn(DAILY.job, periodics.assess({DAILY.job: reading("1", {"kube-agents-evals-40": token})}, NOW, None))


class WorkflowWiring(unittest.TestCase):
    def test_the_15_minute_tick_fetches_the_readings_and_hands_them_to_health(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        steps = jobs["refresh-and-adjudicate"]["steps"]
        names = [step.get("name") for step in steps]
        fetch = next(step for step in steps if "periodics.py fetch" in step.get("run", ""))
        self.assertTrue(fetch.get("continue-on-error"), "a failed fetch never fails the tick")
        self.assertTrue(fetch.get("timeout-minutes"), "a hung read cannot eat the verdict's half of the job")
        self.assertIn("--out-dir work/periodics", fetch["run"])
        adjudicate = next(step for step in steps if step.get("name") == "Adjudicate")
        self.assertIn("--periodics-dir work/periodics", adjudicate["run"])
        self.assertLess(names.index(fetch["name"]), names.index("Adjudicate"))

    def test_the_sweeps_report_gives_the_detail_and_the_summary(self):
        report = {"projects": 11, "closed": 0, "failed": 11, "left_for_next_run": 0, "ended_early": "GitHub refused PATCH twice (HTTP 403 Forbidden: secondary rate limit)",
                  "outcomes": {"kube-agents-evals-%d" % n: {"error": "HTTP 403 Forbidden: secondary rate limit"} for n in range(2, 13)}}
        lines = periodics.sweep_detail(report)
        self.assertEqual(lines[0], "kube-agents-evals-10: HTTP 403 Forbidden: secondary rate limit")
        self.assertEqual(lines[periodics.DETAIL_LIMIT], "and 6 more")
        self.assertEqual(lines[-1], "run ended early: GitHub refused PATCH twice (HTTP 403 Forbidden: secondary rate limit)")
        self.assertEqual(periodics.run_summary(SWEEP, report, passed=False), "failed in 11 of 11 project(s)")
        partial = {"projects": 1, "closed": 2, "failed": 1, "left_for_next_run": 0, "outcomes": {"kube-agents-evals-7": {"closed": 2, "error": "GitHub refused PATCH twice"}}}
        self.assertEqual(periodics.run_summary(SWEEP, partial, passed=False), "failed in 1 of 1 project(s) after closing 2 pull request(s)")
        drained = {"projects": 12, "closed": 241, "failed": 0, "left_for_next_run": 30, "ended_early": None, "outcomes": {}}
        self.assertEqual(periodics.run_summary(SWEEP, drained, passed=True), "closed 241 pull request(s) across 12 project(s), 30 write(s) left for the next run")
        stopped = {"projects": 1, "closed": 0, "failed": 1, "left_for_next_run": 0, "ended_early": "GitHub refused PATCH twice", "skipped": ["kube-agents-evals-3", "kube-agents-evals-4"], "outcomes": {"kube-agents-evals-2": {"error": "GitHub refused PATCH twice"}}}
        self.assertEqual(periodics.run_summary(SWEEP, stopped, passed=False), "failed in 1 of 1 project(s), 2 not swept")
        self.assertIn("2 project(s) not swept after the run stopped: kube-agents-evals-3, kube-agents-evals-4", periodics.sweep_detail(stopped))
        killed = {"exit": "terminated", "projects": 2, "closed": 7, "failed": 0, "left_for_next_run": 0, "outcomes": {}}
        self.assertEqual(periodics.run_summary(SWEEP, killed, passed=False), "terminated after closing 7 pull request(s) across 2 project(s)")
        # Failed above the project level (Boskos unreachable, the mapping): not the success wording.
        above = {"exit": "failed", "projects": 7, "closed": 7, "failed": 0, "left_for_next_run": 0, "error": "could not reach a service (OSError: ...)", "outcomes": {}}
        self.assertEqual(periodics.run_summary(SWEEP, above, passed=False), "the run failed after closing 7 pull request(s) across 7 project(s)")
        self.assertEqual(periodics.sweep_detail(above), ["run: could not reach a service (OSError: ...)"])
        self.assertEqual(periodics.sweep_detail(drained), ["30 write(s) left for the next run (the run's write budget)"])
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {"applied": 3, "unchanged": 9, "refused": 0}}, passed=True), "3 applied, 9 unchanged")
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {}}, passed=True), "nothing to do")
        # A failed reconcile build never reads as success: the named failures
        # lead, or the run failed above the projects.
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {"unchanged": 9, "refused": 3, "failed": 1}}, passed=False), "3 refused, 1 failed, 9 unchanged")
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {"unchanged": 9}}, passed=False), "the run failed after 9 unchanged")
        self.assertEqual(periodics.run_summary(DAILY, {"summary": {}}, passed=False), "the run failed before reaching a project")
        self.assertIsNone(periodics.run_summary(DAILY, None, passed=True))

    def test_a_failed_sweep_note_carries_its_report_and_a_passed_one_its_summary(self):
        report = {"projects": 3, "closed": 1, "failed": 2, "left_for_next_run": 0, "ended_early": None, "outcomes": {"kube-agents-evals-2": {"error": "HTTP 403 Forbidden: x"}, "kube-agents-evals-3": {"closed": 1}, "kube-agents-evals-4": {"error": "HTTP 502 Bad Gateway"}}}
        failed = {"job": SWEEP.job, "build": "100", "finished_at": (NOW - timedelta(minutes=5)).isoformat(timespec="seconds"), "passed": False, "result": "FAILURE", "artifact": report}
        notes = periodics.assess({SWEEP.job: failed}, NOW, None)
        note = notes[SWEEP.job]
        self.assertEqual(note["summary"], "failed in 2 of 3 project(s) after closing 1 pull request(s)")
        self.assertEqual(note["detail"], ["kube-agents-evals-2: HTTP 403 Forbidden: x", "kube-agents-evals-4: HTTP 502 Bad Gateway"])
        self.assertEqual((note["place"], note["absence"]), ("Eval GitOps repos", "leftover pull requests from eval runs are not being cleaned up"))
        self.assertTrue(note["runbook"].endswith("#55-the-repository-reset-and-the-sweep-behind-it"))
        passed = {"job": SWEEP.job, "build": "100", "finished_at": NOW.isoformat(timespec="seconds"), "passed": True, "result": "SUCCESS", "artifact": {"projects": 12, "closed": 241, "failed": 0, "left_for_next_run": 0, "outcomes": {}}}
        runs = periodics.runs({SWEEP.job: passed})
        self.assertEqual(runs[SWEEP.job], {"build": "100", "finished_at": NOW.isoformat(timespec="seconds"), "passed": True, "summary": "closed 241 pull request(s) across 12 project(s)", "dry_run": False, "tokens_current": None})

    def test_every_watched_job_has_its_words_and_a_runbook_section_that_exists(self):
        headings = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "ci-pool-projects.md").read_text().splitlines()
        # GitHub's anchor: lowercase, spaces to hyphens, punctuation dropped
        # except hyphens and underscores; lines inside fenced code are not headings.
        slugs = set()
        fenced = False
        for line in headings:
            if line.startswith("```"):
                fenced = not fenced
                continue
            if not fenced and line.startswith("#"):
                text = line.lstrip("#").strip().lower()
                slugs.add("".join(ch for ch in text.replace(" ", "-") if ch.isalnum() or ch in "-_"))
        for periodic in periodics.WATCHED:
            for field in ("place", "absence", "presence", "does", "effect", "runbook"):
                self.assertTrue(getattr(periodic, field), f"{periodic.job} has no {field}")
            self.assertTrue(periodic.runbook.startswith(periodics.RUNBOOK_ROOT + "docs/ci-pool-projects.md#"), periodic.runbook)
            self.assertIn(periodic.runbook.split("#", 1)[1], slugs, f"{periodic.job}'s runbook anchor names no heading")

    def test_the_watched_jobs_are_the_periodics_and_the_postsubmit(self):
        # The names are the Prow job names in oss-test-infra, which nothing here
        # can check; a rename there is a rename here.
        self.assertEqual(
            [p.job for p in periodics.WATCHED],
            ["ci-kube-agents-pull-sweep", "ci-kube-agents-fleet-reconcile-daily", "post-kube-agents-fleet-reconcile",
             *LANE_JOB_NAMES, "ci-kube-agents-validated-capabilities-publish", "ci-kube-agents-eval-replay-lane",
             "ci-kube-agents-replay-rerecord"],
        )
        # The publish job runs weekly after the lane and reads the lane's bucket: late, or red, on the lane's terms.
        publish = periodics.WATCHED_BY_JOB[periodics.VALIDATED_CAPABILITIES_PUBLISH_JOB]
        lane_slice = periodics.WATCHED_BY_JOB["ci-kube-agents-validated-capabilities-1"]
        self.assertEqual(publish.stale_after, timedelta(days=8))
        self.assertEqual(publish.stale_after, lane_slice.stale_after)
        self.assertEqual(publish.logs_root, periodics.EVAL_NIGHTLY_LOGS_ROOT)
        for periodic in periodics.WATCHED:
            self.assertTrue(periodic.stale_after is None or periodic.stale_after >= timedelta(hours=1))
        self.assertIsNone(POST.stale_after, "a job that runs on merges has no cadence to be late against")
        # The hourly and weekly jobs are gone from Prow (oss-test-infra #2715):
        # no entry, so their last builds print no run line and hold no note.
        self.assertNotIn("ci-kube-agents-fleet-reconcile", periodics.WATCHED_BY_JOB)
        self.assertNotIn("ci-kube-agents-fleet-reconcile-all", periodics.WATCHED_BY_JOB)
        # The lane's first slice had this name before it took the program's.
        self.assertNotIn("ci-kube-agents-certification-1", periodics.WATCHED_BY_JOB)
        self.assertEqual(set(periodics.RECONCILE_RUN_WORDS), {DAILY.job, POST.job})
        self.assertEqual(DAILY.stale_after, timedelta(hours=36))
        # Twice the hourly cron: one missed fire is not stale, two are.
        self.assertEqual(SWEEP.stale_after, timedelta(hours=2))

    def test_main_names_what_it_wrote(self):
        objects = archive(SWEEP.job, {"7": (finished(NOW - timedelta(minutes=5)), None)})
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch("sys.stdout", new_callable=lambda: __import__("io").StringIO()) as out:
            rc = periodics.main(["fetch", "--out-dir", tmp, "--job", SWEEP.job, "--job", POST.job], runner=FakeGcloud(objects))
        self.assertEqual(rc, 0)
        self.assertIn(f"{SWEEP.job}: build 7 SUCCESS", out.getvalue())
        self.assertIn(f"{POST.job}: no finished build", out.getvalue())
        self.assertEqual(periodics.main(["fetch", "--out-dir", "/nonexistent", "--job", "nope"]), 2)


if __name__ == "__main__":
    unittest.main()
