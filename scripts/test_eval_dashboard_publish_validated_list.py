"""publish_validated_list: the validated list for the release the lane graded last, or nothing."""

import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from eval_dashboard import publish_validated_list as pvl
from eval_dashboard import validated_capabilities_list as vcl

import test_eval_dashboard_validated_capabilities_list as lane
from test_eval_dashboard_validated_capabilities_list import (
    COMMIT,
    JOB,
    LAST_WEEK,
    LOGS,
    NOT_BEFORE,
    OTHER_JOB,
    SATURDAY,
    VERDICT_PARTIAL,
    fails,
    passes,
)

RELEASE = "0.10.0"
# Older than RELEASE by version, newer as a string: the release published is chosen by version.
OLDER_RELEASE = "0.9.0"


class FakeGit:
    """git show -s --format=%cI <commit> in a checkout: answers the commit's time, or fails."""

    def __init__(self, when=NOT_BEFORE.isoformat(), fail=False):
        self.when = when
        self.fail = fail
        self.calls = []

    def __call__(self, cmd, **_):
        self.calls.append(cmd)
        if self.fail:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr=f"fatal: bad object {cmd[-1]}\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=self.when + "\n", stderr="")


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.bucket = lane.FakeBucket()
        self.git = FakeGit()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.out = root / "artifacts" / "validated-capabilities.json"
        self.out.parent.mkdir()
        self.repo = root / "checkout"
        self.repo.mkdir()
        # Every temporary directory publish (and what it calls) makes lands here, so a leftover shows.
        self.scratch = root / "scratch"
        self.scratch.mkdir()
        for patch in (
            mock.patch.object(vcl, "LANE_JOBS", (JOB, OTHER_JOB)),
            mock.patch.object(vcl, "LOGS_ROOT", LOGS),
            mock.patch.object(tempfile, "tempdir", str(self.scratch)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def publish(self):
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr):
            return pvl.main(["--out", str(self.out), "--repo-root", str(self.repo)], runner=self.bucket, git_runner=self.git)

    def assertNothingWritten(self):
        self.assertEqual(list(self.out.parent.iterdir()), [])
        self.assertTrue(self.stderr.getvalue().startswith("error: "), self.stderr.getvalue())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_the_newest_graded_release_is_published_with_its_commit(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10), "b": passes(7) + fails(3)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"c": passes(10)})
        self.assertEqual(self.publish(), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual(doc, {"schema": 1, "release": RELEASE, "commit": COMMIT, "graded_release": RELEASE, "cases": ["a", "c"]})
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_the_commit_time_is_read_from_the_checkout_named(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.assertEqual(self.publish(), 0)
        self.assertEqual(len(self.git.calls), 1)
        self.assertEqual(self.git.calls[0][:3], ["git", "-C", str(self.repo)])
        self.assertEqual(self.git.calls[0][-1], COMMIT)

    def test_builds_from_before_the_releases_commit_are_not_counted(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(5)})
        # Started before the commit existed: fetch stops here, so its five passes do not reach the bar.
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(5)}, started=LAST_WEEK)
        self.assertEqual(self.publish(), 0)
        self.assertEqual(json.loads(self.out.read_text())["cases"], [])

    def test_the_newer_release_by_version_is_published_while_a_job_is_still_on_the_older(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, OLDER_RELEASE, {"b": passes(10)})
        self.assertEqual(self.publish(), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual((doc["release"], doc["graded_release"], doc["cases"]), (RELEASE, RELEASE, ["a"]))

    def test_a_build_of_the_release_that_did_not_finish_grading_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, verdict=VERDICT_PARTIAL)
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"b": passes(10)})
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()

    def test_a_lane_with_no_build_naming_a_release_writes_nothing(self):
        self.bucket.add(JOB, 12, None, verdict=None)
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        self.assertEqual(self.git.calls, [])

    def test_a_commit_missing_from_the_checkout_writes_nothing(self):
        self.git.fail = True
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()

    def test_a_failed_copy_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"b": passes(10)})
        self.bucket.fail_cp.add(f"{LOGS}/{OTHER_JOB}/22/artifacts/case-b.json")
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()

    def test_a_failed_listing_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()


if __name__ == "__main__":
    unittest.main()
