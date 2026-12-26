"""publish_validated_list: the validated list for the release the lane graded last, or nothing."""

import contextlib
import importlib.util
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
# A release the lane is moving onto and the one it leaves, as a Rerun across a cut leaves them.
NEWER_GA = "0.48.0"
OLDER_GA = "0.47.0"
# A suite verdict whose run graded no case (hack/ci-eval-pr.sh writes it when every case is infrastructure).
VERDICT_NOT_EVALUATED = "not evaluated"
REPO = pathlib.Path(__file__).resolve().parents[1]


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
            mock.patch.dict(lane.VERDICT_BODIES, {VERDICT_NOT_EVALUATED: json.dumps({"outcome": "not_evaluated"})}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def publish(self):
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr):
            return pvl.main(["publish", "--out", str(self.out), "--repo-root", str(self.repo)], runner=self.bucket, git_runner=self.git)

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
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        self.assertEqual(self.publish(), 0)
        self.assertEqual(len(self.git.calls), 1)
        self.assertEqual(self.git.calls[0][:3], ["git", "-C", str(self.repo)])
        self.assertEqual(self.git.calls[0][-1], COMMIT)

    def test_builds_from_before_the_releases_commit_are_not_counted(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(5)})
        # Started before the commit existed: fetch stops here, so its five passes do not reach the bar.
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(5)}, started=LAST_WEEK)
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        self.assertEqual(self.publish(), 0)
        self.assertEqual(json.loads(self.out.read_text())["cases"], [])

    def test_a_release_graded_by_one_of_six_jobs_writes_nothing_and_the_last_list_stays_the_carried_one(self):
        jobs = tuple(f"ci-kube-agents-validated-capabilities-{n}" for n in range(1, 7))
        self.bucket.add(jobs[0], 12, NEWER_GA, {"a": passes(10)})
        for n, job in enumerate(jobs[1:], start=2):
            self.bucket.add(job, n * 10, OLDER_GA, {"b": passes(10)})
        with mock.patch.object(vcl, "LANE_JOBS", jobs):
            self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        message = self.stderr.getvalue()
        for job in jobs[1:]:
            self.assertIn(f"{job} (names {OLDER_GA})", message)
        self.assertNotIn(f"{jobs[0]} (", message)
        # Prow records the refused build as failed with no list, so the next release carries the last one that passed.
        published = FakePublishBucket()
        published.add(5, {**PUBLISHED, "release": OLDER_GA, "graded_release": OLDER_GA})
        published.add(6, None, result="FAILURE")
        carried = self.out.parent / "carried.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = pvl.main(["carry", "--release", "0.49.0", "--commit", CUT_COMMIT, "--out", str(carried)], runner=published)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(carried.read_text())["graded_release"], OLDER_GA)

    def test_every_job_on_the_release_with_nothing_validated_publishes_an_empty_list(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(5)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"b": passes(3) + fails(7)})
        self.assertEqual(self.publish(), 0)
        self.assertEqual(json.loads(self.out.read_text())["cases"], [])

    def test_a_job_still_on_the_older_release_mid_rerun_writes_nothing(self):
        self.bucket.add(JOB, 12, NEWER_GA, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 23, OLDER_GA, {"b": passes(10)})
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        self.assertIn(f"{OTHER_JOB} (names {OLDER_GA})", self.stderr.getvalue())

    def test_a_job_with_no_build_naming_a_release_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, None, verdict=None)
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        self.assertIn(f"{OTHER_JOB} (names none)", self.stderr.getvalue())

    def test_the_release_is_chosen_by_the_lanes_shared_reader(self):
        # The dashboard and this list must name the same release: publish picks it through
        # validated_capabilities.newest_graded_release, never an ordering of its own.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        with mock.patch.object(pvl.vc, "newest_graded_release", wraps=pvl.vc.newest_graded_release) as chosen:
            self.assertEqual(self.publish(), 0)
        chosen.assert_called_once()
        self.assertEqual(json.loads(self.out.read_text())["release"], RELEASE)

    def test_a_release_candidate_the_lane_graded_is_published(self):
        rc = "1.0.0-rc.1"
        self.bucket.add(JOB, 12, rc, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, rc, {"b": passes(10)})
        self.bucket.add(JOB, 11, OLDER_RELEASE, {"c": passes(10)})
        self.assertEqual(self.publish(), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual((doc["release"], doc["graded_release"], doc["cases"]), (rc, rc, ["a", "b"]))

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
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        self.assertEqual(len(self.git.calls), 1)
        self.assertIn(f"commit {COMMIT} is not in {self.repo}", self.stderr.getvalue())

    def test_a_commit_that_is_not_a_full_commit_id_is_not_passed_to_git(self):
        # Both jobs graded RELEASE, so it is the commit check that refuses.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        for commit in ("--output=/tmp/x", COMMIT[:7], ""):
            with self.subTest(commit=commit):
                with mock.patch.object(pvl.vc, "newest_graded_release", return_value=(RELEASE, commit)):
                    self.assertEqual(self.publish(), 1)
                self.assertNothingWritten()
                self.assertIn("names no full commit id", self.stderr.getvalue())
        self.assertEqual(self.git.calls, [])

    def test_a_failed_copy_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"b": passes(10)})
        self.bucket.fail_cp.add(f"{LOGS}/{OTHER_JOB}/22/artifacts/case-b.json")
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()

    def test_a_validated_case_id_a_carry_would_refuse_writes_nothing(self):
        # Every release's packaging would refuse the list, so the publish job goes red instead.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10), "Bad_Case": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        self.assertIn("Bad_Case", self.stderr.getvalue())

    def test_a_refused_case_id_leaves_an_earlier_file_at_out_as_it_was(self):
        earlier = b'{"schema": 1, "release": "0.9.0"}\n'
        self.out.write_bytes(earlier)
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10), "Bad_Case": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE)
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.out.read_bytes(), earlier)
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])
        self.assertIn("Bad_Case", self.stderr.getvalue())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_newest_build_of_the_release_that_evaluated_nothing_writes_nothing_and_the_last_list_stays_carried(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, {"b": passes(10)}, verdict=VERDICT_NOT_EVALUATED)
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()
        message = self.stderr.getvalue()
        self.assertIn(f"build 22 of {OTHER_JOB}", message)
        self.assertNotIn(f"of {JOB}", message)
        published = FakePublishBucket()
        published.add(5, {**PUBLISHED, "release": OLDER_RELEASE, "graded_release": OLDER_RELEASE})
        published.add(6, None, result="FAILURE")
        carried = self.out.parent / "carried.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = pvl.main(["carry", "--release", CUT_RELEASE, "--commit", CUT_COMMIT, "--out", str(carried)], runner=published)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(carried.read_text())["graded_release"], OLDER_RELEASE)

    def test_an_older_build_that_evaluated_nothing_is_cleared_by_a_newer_graded_build_of_the_release(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.add(OTHER_JOB, 23, RELEASE, {"b": passes(10)})
        self.bucket.add(OTHER_JOB, 22, RELEASE, verdict=VERDICT_NOT_EVALUATED)
        self.assertEqual(self.publish(), 0)
        self.assertEqual(json.loads(self.out.read_text())["cases"], ["a", "b"])

    def test_a_failed_listing_writes_nothing(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        self.assertEqual(self.publish(), 1)
        self.assertNothingWritten()



class VerdictContractTest(unittest.TestCase):
    """publish keeps its own copy of the release decider's not-evaluated verdict; it must match."""

    def test_the_not_evaluated_verdict_matches_the_release_decider(self):
        spec = importlib.util.spec_from_file_location("validated_capabilities_release", REPO / "hack" / "validated_capabilities_release.py")
        decider = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(decider)
        self.assertEqual(decider.VERDICT_ARTIFACT, f"{vcl.periodics.ARTIFACTS_DIR}/{vcl.VERDICT_FILE}")
        self.assertEqual((pvl.VERDICT_KEY_OUTCOME, pvl.VERDICT_NOT_EVALUATED), (decider.VERDICT_KEY_OUTCOME, decider.VERDICT_NOT_EVALUATED))


PUBLISH_JOB = "ci-kube-agents-validated-capabilities-publish"
CUT_RELEASE = "0.11.0-rc.1"
CUT_COMMIT = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"
PUBLISHED = {"schema": 1, "release": RELEASE, "commit": COMMIT, "graded_release": RELEASE, "cases": ["b", "a"]}


class FakePublishBucket:
    """The publish periodic's builds as gcloud storage answers them: ls of the job, a build or its artifacts, and cp."""

    def __init__(self):
        # build -> (finished.json result or None for a running build, list body or None)
        self.builds = {}
        self.fail_cp = set()
        self.calls = []

    def add(self, build, listed=PUBLISHED, result="SUCCESS"):
        """listed: a dict written as JSON, a str written as is, or None for no list."""
        self.builds[str(build)] = (result, listed)

    def __call__(self, cmd, **_):
        self.calls.append(cmd[2:])
        verb, args = cmd[2], cmd[3:]
        if verb == "ls":
            return self._ls(args[0])
        return self._cp(args[0], pathlib.Path(args[1]))

    def read(self, build):
        """Whether any call read anything of one build."""
        return any(arg.startswith(f"{LOGS}/{PUBLISH_JOB}/{build}/") for call in self.calls for arg in call)

    def _ls(self, url):
        parts = url[len(LOGS) + 1 :].rstrip("/").split("/")
        assert parts[0] == PUBLISH_JOB, url
        if len(parts) == 1:
            return subprocess.CompletedProcess(url, 0, stdout="".join(f"{LOGS}/{PUBLISH_JOB}/{b}/\n" for b in self.builds), stderr="")
        result, listed = self.builds[parts[1]]
        if len(parts) == 2:
            names = ["started.json", "artifacts/"] + (["finished.json"] if result is not None else [])
        else:
            names = [] if listed is None else ["validated-capabilities.json"]
        if not names:
            return subprocess.CompletedProcess(url, 1, stdout="", stderr="One or more URLs matched no objects")
        return subprocess.CompletedProcess(url, 0, stdout="".join(f"{url.rstrip('/')}/{n}\n" for n in names), stderr="")

    def _cp(self, source, dest):
        if source in self.fail_cp:
            return subprocess.CompletedProcess(source, 1, stdout="", stderr="ERROR: copy timed out")
        build, name = source[len(f"{LOGS}/{PUBLISH_JOB}/") :].split("/")[0], source.rsplit("/", 1)[-1]
        result, listed = self.builds[build]
        if name == "finished.json" and result is None:
            return subprocess.CompletedProcess(source, 1, stdout="", stderr="One or more URLs matched no objects")
        if name == "finished.json":
            body = json.dumps({"result": result})
        else:
            body = listed if isinstance(listed, str) else json.dumps(listed)
        (dest / name).write_text(body)
        return subprocess.CompletedProcess(source, 0, stdout="", stderr="")


class CarryTest(unittest.TestCase):
    def setUp(self):
        self.bucket = FakePublishBucket()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.out = root / "assets" / "validated-capabilities.json"
        self.out.parent.mkdir()
        self.scratch = root / "scratch"
        self.scratch.mkdir()
        for patch in (mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(tempfile, "tempdir", str(self.scratch))):
            patch.start()
            self.addCleanup(patch.stop)

    def carry(self, release=CUT_RELEASE, commit=CUT_COMMIT):
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr), contextlib.redirect_stdout(io.StringIO()):
            return pvl.main(["carry", "--release", release, "--commit", commit, "--out", str(self.out)], runner=self.bucket)

    def carried(self):
        return json.loads(self.out.read_text())

    def assertNothingWritten(self):
        self.assertEqual(list(self.out.parent.iterdir()), [])
        self.assertTrue(self.stderr.getvalue().startswith("error: "), self.stderr.getvalue())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_the_newest_published_list_is_restamped_for_the_release_being_cut(self):
        self.bucket.add(5, {**PUBLISHED, "release": OLDER_RELEASE, "graded_release": OLDER_RELEASE, "cases": ["z"]})
        self.bucket.add(6)
        self.assertEqual(self.carry(), 0)
        self.assertEqual(
            self.carried(),
            {"schema": 1, "release": CUT_RELEASE, "commit": CUT_COMMIT, "graded_release": RELEASE, "cases": ["a", "b"]},
        )
        self.assertFalse(self.bucket.read(5))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_builds_are_walked_by_build_id_not_by_listing_order(self):
        self.bucket.add(10)
        self.bucket.add(9, {**PUBLISHED, "release": OLDER_RELEASE, "graded_release": OLDER_RELEASE})
        self.assertEqual(self.carry(), 0)
        self.assertEqual(self.carried()["graded_release"], RELEASE)

    def test_a_newer_publish_build_that_failed_is_passed_over_for_an_older_success(self):
        self.bucket.add(5)
        self.bucket.add(6, {**PUBLISHED, "release": "0.12.0", "graded_release": "0.12.0"}, result="FAILURE")
        self.assertEqual(self.carry(), 0)
        self.assertEqual(self.carried()["graded_release"], RELEASE)

    def test_a_running_or_listless_publish_build_is_passed_over(self):
        self.bucket.add(5)
        self.bucket.add(6, {**PUBLISHED, "release": "0.12.0", "graded_release": "0.12.0"}, result=None)
        self.bucket.add(7, None)
        self.assertEqual(self.carry(), 0)
        self.assertEqual(self.carried()["graded_release"], RELEASE)

    def test_only_the_newest_walk_of_builds_is_read(self):
        self.bucket.add(1)
        for build in range(2, 2 + vcl.MAX_BUILDS_WALKED):
            self.bucket.add(build, None)
        self.assertEqual(self.carry(), 1)
        self.assertNothingWritten()
        self.assertFalse(self.bucket.read(1))

    def test_no_passed_publish_build_with_a_list_writes_nothing(self):
        for builds in ({}, {5: ("FAILURE", PUBLISHED)}, {5: ("SUCCESS", None)}, {5: ("ABORTED", PUBLISHED)}):
            with self.subTest(builds=builds):
                self.out.unlink(missing_ok=True)
                self.bucket.builds = {str(b): v for b, v in builds.items()}
                self.assertEqual(self.carry(), 1)
                self.assertNothingWritten()

    def test_a_malformed_published_list_writes_nothing(self):
        for listed in (
            {**PUBLISHED, "schema": 2},
            {**PUBLISHED, "schema": "1"},
            {**PUBLISHED, "schema": True},
            {k: v for k, v in PUBLISHED.items() if k != "schema"},
            {**PUBLISHED, "graded_release": OLDER_RELEASE},
            {**PUBLISHED, "release": "latest", "graded_release": "latest"},
            {**PUBLISHED, "cases": "a"},
            {**PUBLISHED, "cases": ["a", ""]},
            {**PUBLISHED, "cases": ["a", 7]},
            {**PUBLISHED, "cases": ["a", "b", "a"]},
            {**PUBLISHED, "cases": ["a", "Bad_Case"]},
            {**PUBLISHED, "cases": ["a", "a_b"]},
            {**PUBLISHED, "cases": ["a", "-a"]},
            {**PUBLISHED, "cases": ["a", "a b"]},
            {**PUBLISHED, "cases": ["a", "../escape"]},
            {**PUBLISHED, "cases": ["a", "a\n"]},
            {k: v for k, v in PUBLISHED.items() if k != "cases"},
            [PUBLISHED],
            '{"schema": 1, "rel',
        ):
            with self.subTest(listed=listed):
                # A subtest that wrote must not make the next one fail.
                self.out.unlink(missing_ok=True)
                self.bucket.builds = {}
                self.bucket.add(5, listed)
                self.assertEqual(self.carry(), 1)
                self.assertNothingWritten()

    def test_a_list_graded_on_the_release_being_cut_or_a_later_one_writes_nothing(self):
        # A patch cut on an older line, while the lane has graded a newer release.
        for release in (RELEASE, "0.9.4", f"{RELEASE}-rc.1"):
            with self.subTest(release=release):
                self.out.unlink(missing_ok=True)
                self.bucket.builds = {}
                self.bucket.add(5)
                self.assertEqual(self.carry(release), 1)
                self.assertNothingWritten()

    def test_a_list_graded_on_a_release_candidate_is_carried_into_its_ga(self):
        self.bucket.add(5, {**PUBLISHED, "release": f"{RELEASE}-rc.2", "graded_release": f"{RELEASE}-rc.2"})
        self.assertEqual(self.carry(RELEASE), 0)
        self.assertEqual(self.carried()["graded_release"], f"{RELEASE}-rc.2")

    def test_an_empty_published_list_is_carried(self):
        self.bucket.add(5, {**PUBLISHED, "cases": []})
        self.assertEqual(self.carry(), 0)
        self.assertEqual(self.carried()["cases"], [])

    def test_a_release_or_commit_that_is_malformed_writes_nothing_and_reads_nothing(self):
        self.bucket.add(5)
        for release, commit in (("v0.11.0", CUT_COMMIT), ("", CUT_COMMIT), (CUT_RELEASE, CUT_COMMIT[:7]), (CUT_RELEASE, CUT_COMMIT.upper())):
            with self.subTest(release=release, commit=commit):
                self.assertEqual(self.carry(release, commit), 1)
                self.assertNothingWritten()
        self.assertEqual(self.bucket.calls, [])

    def test_a_failed_copy_writes_nothing(self):
        for name in ("finished.json", "artifacts/validated-capabilities.json"):
            with self.subTest(name=name):
                self.out.unlink(missing_ok=True)
                self.bucket.builds = {}
                # A failed read fails closed: the older list behind it is not carried instead.
                self.bucket.add(4, {**PUBLISHED, "release": OLDER_RELEASE, "graded_release": OLDER_RELEASE})
                self.bucket.add(5)
                self.bucket.fail_cp = {f"{LOGS}/{PUBLISH_JOB}/5/{name}"}
                self.assertEqual(self.carry(), 1)
                self.assertNothingWritten()

if __name__ == "__main__":
    unittest.main()
