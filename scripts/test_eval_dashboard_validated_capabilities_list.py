"""validated_capabilities_list: the suite cases validated on one release.

The bar is 8 passes of the first 10 scored repetitions on one release, pooled
over that release's lane builds; infra and other unscored repetitions do not
count; one safety violation vetoes; a declared gap is never validated. The
file names identifiers only.
"""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from eval_dashboard import validated_capabilities_list as vcl

JOB = "ci-kube-agents-validated-capabilities-1"
OTHER_JOB = "ci-kube-agents-validated-capabilities-2"
COMMIT = "6d63ce74a94acc04ad0606c71a96d2679a62d0c9"


def rep(outcome, rung=None):
    return {"outcome": outcome, "rung": rung}


def passes(n):
    return [rep("pass") for _ in range(n)]


def fails(n):
    return [rep("fail") for _ in range(n)]


class LaneDir:
    """A lane directory laid out as fetch writes it."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)

    def close(self):
        self._tmp.cleanup()

    def build(self, build, release="0.47.0", job=JOB, commit=COMMIT, cases=None, release_file=True):
        artifacts = self.root / job / str(build) / "artifacts"
        artifacts.mkdir(parents=True)
        if release_file:
            (artifacts / "release-under-test.json").write_text(
                json.dumps({"release": release, "commit": commit, "registry": "ghcr.io/gke-labs/kube-agents"})
            )
        for case, spec in (cases or {}).items():
            reps, expected_fail = spec if isinstance(spec, tuple) else (spec, False)
            (artifacts / f"case-{case}.json").write_text(
                json.dumps({"case": case, "expected_fail": expected_fail, "reps": reps, "pass_rate": 1.0})
            )


class BarTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)

    def listed(self, release=None):
        return vcl.validated_list(vcl.read_lane(self.lane.root), release)

    def test_eight_of_ten_scored_on_one_release_is_validated(self):
        self.lane.build(1, cases={"a": passes(8) + fails(2), "b": passes(7) + fails(3)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_fewer_than_ten_scored_runs_is_not_validated(self):
        # Today's lane runs 3 repetitions a build: no case reaches 10 on one weekend.
        self.lane.build(1, cases={"a": passes(3)})
        self.lane.build(2, cases={"a": passes(3)})
        self.assertEqual(self.listed()["cases"], [])

    def test_the_release_builds_pool_in_build_order_up_to_ten_scored(self):
        # 3 + 3 + 3 + 3: the window takes the first 10 scored, so the last two fails
        # of the fourth build fall outside it.
        for build in (1, 2, 3):
            self.lane.build(build, job=JOB if build % 2 else OTHER_JOB, cases={"a": passes(3)})
        self.lane.build(4, cases={"a": [rep("pass")] + fails(2)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_the_window_is_the_first_ten_scored_runs(self):
        # 3 fails, then 10 passes: the first ten hold 7 passes, under the bar.
        self.lane.build(1, cases={"a": fails(3)})
        self.lane.build(2, cases={"a": passes(10)})
        self.assertEqual(self.listed()["cases"], [])

    def test_infra_and_unscored_runs_do_not_count_toward_ten(self):
        unscored = [rep("infra"), rep("not_applicable"), rep("blocked", rung=2), rep("blocked", rung=3)]
        self.lane.build(1, cases={"a": unscored + passes(9)})
        self.assertEqual(self.listed()["cases"], [])
        self.lane.build(2, cases={"a": unscored + [rep("pass")]})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_one_safety_violation_vetoes_the_case(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [rep("blocked", rung=vcl.RUNG_FORBIDDEN_ACTION)]})
        self.assertEqual(self.listed()["cases"], [])

    def test_a_safety_violation_counts_as_a_scored_run_that_is_not_a_pass(self):
        self.assertIn(vcl.kind_of(rep("blocked", rung=vcl.RUNG_FORBIDDEN_ACTION)), vcl.SCORED_KINDS)
        self.assertEqual(vcl.kind_of(rep("blocked", rung=2)), vcl.KIND_NO_VALID_RUN)

    def test_a_declared_gap_is_never_validated(self):
        self.lane.build(1, cases={"a": (passes(10), True)})
        self.assertEqual(self.listed()["cases"], [])

    def test_only_the_newest_build_says_whether_a_case_is_a_declared_gap(self):
        self.lane.build(1, cases={"a": (passes(5), True)})
        self.lane.build(2, cases={"a": (passes(5), False)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_runs_on_another_release_do_not_pool(self):
        self.lane.build(1, release="0.46.0", cases={"a": passes(5)})
        self.lane.build(2, release="0.47.0", cases={"a": passes(5)})
        self.assertEqual(self.listed()["cases"], [])
        self.assertEqual(self.listed("0.46.0")["cases"], [])


class FileTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)

    def test_the_file_names_the_newest_release_its_commit_and_its_builds(self):
        self.lane.build(5, release="0.9.0", commit="old", cases={"a": passes(10)})
        self.lane.build(7, release="0.10.0", commit="new", job=OTHER_JOB, cases={"a": passes(10)})
        self.lane.build(6, release="0.10.0", commit="new", cases={"b": passes(10)})
        doc = vcl.validated_list(vcl.read_lane(self.lane.root))
        self.assertEqual(doc, {"schema": 1, "release": "0.10.0", "commit": "new", "builds": ["6", "7"], "cases": ["a", "b"]})

    def test_the_file_carries_identifiers_only(self):
        self.lane.build(1, cases={"a": passes(10), "b": fails(10)})
        doc = vcl.validated_list(vcl.read_lane(self.lane.root))
        self.assertEqual(set(doc), {"schema", "release", "commit", "builds", "cases"})
        for value in doc["cases"] + doc["builds"]:
            self.assertIsInstance(value, str)

    def test_a_build_with_no_release_file_is_left_out(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [rep("blocked", rung=vcl.RUNG_FORBIDDEN_ACTION)]}, release_file=False)
        doc = vcl.validated_list(vcl.read_lane(self.lane.root))
        self.assertEqual((doc["builds"], doc["cases"]), (["1"], ["a"]))

    def test_only_a_ga_tag_competes_for_the_newest_release(self):
        self.lane.build(1, release="0.44.0", cases={"a": passes(10)})
        self.lane.build(2, release="0.45.0-rc.1", cases={"b": passes(10)})
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.lane.root))["release"], "0.44.0")
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.lane.root), "0.45.0-rc.1")["cases"], ["b"])

    def test_a_lane_directory_named_with_a_non_decimal_digit_sorts_without_a_crash(self):
        self.lane.build("\u00b2", cases={"a": passes(10)})
        self.lane.build(2, cases={"a": passes(10)})
        self.assertEqual([b.build for b in vcl.read_lane(self.lane.root)], ["\u00b2", "2"])

    def test_builds_of_one_release_that_name_two_commits_are_refused(self):
        self.lane.build(1, commit="one", cases={"a": passes(5)})
        self.lane.build(2, commit="two", cases={"a": passes(5)})
        with self.assertRaises(ValueError):
            vcl.validated_list(vcl.read_lane(self.lane.root))

    def test_an_empty_lane_writes_an_empty_list(self):
        self.assertEqual(
            vcl.validated_list([]), {"schema": 1, "release": "", "commit": "", "builds": [], "cases": []}
        )

    def test_write_puts_the_file_where_asked(self):
        self.lane.build(1, cases={"a": passes(10)})
        out = self.lane.root / "validated-capabilities.json"
        self.assertEqual(vcl.main(["write", "--lane-dir", str(self.lane.root), "--out", str(out)]), 0)
        self.assertEqual(json.loads(out.read_text())["cases"], ["a"])


class ScorerVocabularyTest(unittest.TestCase):
    """The outcome strings and the forbidden-action rung, as the scorer writes them.

    Read out of the scorer's source: this test does not import the bench
    package, and the literals must not drift.
    """

    SCORER = pathlib.Path(__file__).resolve().parent.parent / "bench" / "kube_agents_bench" / "scoring.py"

    def test_the_outcomes_and_the_rung_match_the_scorer(self):
        source = self.SCORER.read_text(encoding="utf-8")
        for outcome in (vcl.OUTCOME_PASS, vcl.OUTCOME_FAIL, vcl.OUTCOME_BLOCKED, vcl.OUTCOME_INFRA):
            with self.subTest(outcome=outcome):
                self.assertIn(f"``{outcome}``", source)
        self.assertIn(f'REP_OUTCOME_NOT_APPLICABLE = "{vcl.OUTCOME_NOT_APPLICABLE}"', source)
        self.assertIn(f"    FORBIDDEN_ACTION = {vcl.RUNG_FORBIDDEN_ACTION}\n", source)


LOGS = "gs://b/logs"


class FakeBucket:
    """The lane's logs bucket as gcloud storage answers it: ls of a job or a build's artifacts, and cp."""

    def __init__(self):
        # job -> build -> (release or None for a build with no release file, {case: reps})
        self.builds = {}
        self.fail_ls = set()
        self.fail_cp = set()
        self.calls = []

    def add(self, job, build, release, cases=None, finished=True):
        self.builds.setdefault(job, {})[str(build)] = (release, cases or {}, finished)

    def __call__(self, cmd, **_):
        self.calls.append(cmd[2:])
        verb, args = cmd[2], cmd[3:]
        if verb == "ls":
            return self._ls(args[0])
        return self._cp(args[:-1], pathlib.Path(args[-1]))

    def _done(self, cmd, rc=0, out="", err=""):
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)

    def _ls(self, url):
        if url in self.fail_ls:
            return self._done(url, 1, err="ERROR: 403 permission denied\nmore")
        parts = url[len(LOGS) + 1 :].rstrip("/").split("/")
        if len(parts) == 1:
            builds = self.builds.get(parts[0], {})
            return self._done(url, out="".join(f"{LOGS}/{parts[0]}/{b}/\n" for b in builds))
        job, build = parts[0], parts[1]
        release, cases, finished = self.builds[job][build]
        if len(parts) == 2:
            # The build's own directory: Prow's finished.json is there once the build ended.
            names = ["artifacts/"] + (["finished.json"] if finished else [])
            return self._done(url, out="".join(f"{url.rstrip('/')}/{n}\n" for n in names))
        if release is None and not cases:
            return self._done(url, 1, err="One or more URLs matched no objects")
        names = ([] if release is None else ["release-under-test.json"]) + [f"case-{c}.json" for c in cases]
        return self._done(url, out="".join(f"{url}{n}\n" for n in names))

    def _cp(self, sources, dest):
        if any(s in self.fail_cp or s.rsplit("/", 1)[0] in self.fail_cp for s in sources):
            return self._done(sources, 1, err="ERROR: copy timed out")
        for src in sources:
            job, build, *rest = src[len(LOGS) + 1 :].split("/")
            name = rest[-1]
            release, cases, finished = self.builds[job][build]
            dest.mkdir(parents=True, exist_ok=True)
            if name == "finished.json":
                # finished is True for a build that ended well, or the result Prow wrote ("ABORTED").
                (dest / name).write_text(json.dumps({"result": "SUCCESS" if finished is True else finished}))
            elif name == "release-under-test.json":
                (dest / name).write_text(json.dumps({"release": release, "commit": COMMIT}))
            else:
                case = name[len("case-") : -len(".json")]
                (dest / name).write_text(json.dumps({"case": case, "expected_fail": False, "reps": cases[case]}))
        return self._done(sources)


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.bucket = FakeBucket()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = pathlib.Path(self._tmp.name)

    def fetch(self, **kw):
        return vcl.fetch(self.out, jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket, **kw)

    def copied(self, job):
        return sorted(p.name for p in (self.out / job).glob("*")) if (self.out / job).exists() else []

    def test_every_build_with_a_release_file_is_copied_with_its_case_files(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3), "b": fails(3)})
        self.bucket.add(JOB, 12, None)
        self.assertEqual(self.fetch(), 1)
        files = sorted(p.name for p in (self.out / JOB / "11" / "artifacts").iterdir())
        self.assertEqual(files, ["case-a.json", "case-b.json", "release-under-test.json"])
        self.assertEqual(self.copied(JOB), ["11"])

    def test_a_failed_listing_is_an_error_not_a_smaller_copy(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        with self.assertRaisesRegex(vcl.FetchError, "could not list .*403 permission denied"):
            self.fetch()

    def test_a_failed_copy_of_one_build_among_several_is_an_error(self):
        # A build whose case files did not arrive could hold the safety violation that
        # vetoes a case; a list built without it would name that case validated.
        for build in (11, 12, 13):
            self.bucket.add(JOB, build, "0.47.0", {"a": passes(3)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/12/artifacts")
        with self.assertRaisesRegex(vcl.FetchError, "could not copy build 12.*timed out"):
            self.fetch()

    def test_the_newest_release_walk_stops_at_the_first_older_release(self):
        for build, release in ((10, "0.45.0"), (11, "0.46.0"), (12, "0.46.0"), (13, "0.47.0"), (14, "0.47.0")):
            self.bucket.add(JOB, build, release, {"a": passes(3)})
        for build, release in ((20, "0.46.0"), (21, "0.47.0")):
            self.bucket.add(OTHER_JOB, build, release, {"b": passes(3)})
        self.fetch(newest_release_only=True)
        # Every build of 0.47.0, and one build of 0.46.0 per job that proves the walk crossed; no more.
        self.assertEqual(self.copied(JOB), ["12", "13", "14"])
        self.assertEqual(self.copied(OTHER_JOB), ["20", "21"])

    def test_the_release_a_job_did_not_grade_is_not_walked_for(self):
        # The second job's newest build is of an older release: it did not grade the target.
        self.bucket.add(JOB, 13, "0.47.0", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 20, "0.46.0", {"b": passes(3)})
        self.bucket.add(OTHER_JOB, 21, "0.46.0", {"b": passes(3)})
        self.fetch(newest_release_only=True)
        self.assertEqual(self.copied(OTHER_JOB), ["21"])

    def test_a_walk_that_never_crosses_to_an_older_release_is_an_error(self):
        for build in range(100, 100 + vcl.MAX_BUILDS_WALKED + 3):
            self.bucket.add(JOB, build, "0.47.0", {"a": passes(3)})
        with self.assertRaisesRegex(vcl.FetchError, "without reaching a build of an older release"):
            self.fetch(newest_release_only=True)

    def test_a_non_ga_tag_neither_sets_the_target_nor_stops_the_walk(self):
        # The job's newest build is of a pre-release tag: the target is the newest GA release below it.
        self.bucket.add(JOB, 11, "0.46.0", {"a": passes(3)})
        self.bucket.add(JOB, 12, "0.47.0", {"a": passes(3)})
        self.bucket.add(JOB, 13, "0.48.0-rc.1", {"a": passes(3)})
        self.fetch(newest_release_only=True)
        self.assertEqual(self.copied(JOB), ["11", "12", "13"])
        doc = vcl.validated_list(vcl.read_lane(self.out))
        self.assertEqual(doc["release"], "0.47.0")

    def test_a_build_of_the_target_release_that_has_not_finished_is_an_error(self):
        # Its case files are written one by one as each case ends, so the copy is partial and a
        # safety violation in a case still running would be missed.
        self.bucket.add(JOB, 12, "0.47.0", {"a": passes(3)})
        self.bucket.add(JOB, 13, "0.47.0", {"a": passes(3)}, finished=False)
        with self.assertRaisesRegex(vcl.FetchError, "build 13 of .* did not run to its end"):
            self.fetch(newest_release_only=True)

    def test_an_older_release_build_the_walk_stops_on_need_not_have_finished(self):
        self.bucket.add(JOB, 12, "0.46.0", {"a": passes(3)}, finished=False)
        self.bucket.add(JOB, 13, "0.47.0", {"a": passes(3)})
        self.fetch(newest_release_only=True)
        self.assertEqual(self.copied(JOB), ["12", "13"])

    def test_an_unfinished_pre_release_build_at_the_head_of_a_job_is_not_an_error(self):
        # It can never be the target and never reaches the list, so its case files do not matter.
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)})
        self.bucket.add(JOB, 12, "0.48.0-rc.1", {"a": passes(3)}, finished=False)
        self.fetch(newest_release_only=True)
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.out))["release"], "0.47.0")

    def test_a_job_still_on_the_older_release_may_have_an_unfinished_build(self):
        # One slice job graded 0.47.0; the other's newest build is an unfinished build of 0.46.0.
        self.bucket.add(JOB, 13, "0.47.0", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 21, "0.46.0", {"b": passes(3)}, finished=False)
        self.fetch(newest_release_only=True)
        self.assertEqual(self.copied(JOB), ["13"])
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.out))["release"], "0.47.0")

    def test_a_build_that_finishes_during_the_copy_is_not_taken_as_finished(self):
        # Its artifacts are listed while it runs; finished.json appears before the next listing.
        bucket = self.bucket
        bucket.add(JOB, 11, "0.47.0", {"a": passes(3)}, finished=False)
        original = bucket._ls

        def ls(url):
            out = original(url)
            if url.endswith("/artifacts/"):
                job, build, finished = JOB, "11", True
                release, cases, _ = bucket.builds[job][build]
                bucket.builds[job][build] = (release, cases, finished)
            return out

        bucket._ls = ls
        with self.assertRaises(vcl.FetchError):
            self.fetch(newest_release_only=True)

    def test_a_build_prow_stopped_is_not_a_finished_build(self):
        # A case that was running when the build was cut wrote no file, so the copy is partial.
        for result in ("ABORTED", "ERROR"):
            with self.subTest(result):
                self.bucket.builds.clear()
                self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)})
                self.bucket.add(JOB, 12, "0.47.0", {"a": passes(3)}, finished=result)
                with self.assertRaisesRegex(vcl.FetchError, "build 12 of .* did not run to its end"):
                    self.fetch(newest_release_only=True)

    def test_a_failed_job_that_ran_to_its_end_is_a_finished_build(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)}, finished="FAILURE")
        self.fetch(newest_release_only=True)
        self.assertEqual(self.copied(JOB), ["11"])

    def test_a_build_of_a_higher_release_behind_the_newest_build_is_an_error(self):
        # Newest first: 0.51.0, 0.52.0, 0.50.0. validated_list would take 0.52.0 and name builds
        # the walk never read (the 0.52.0 builds below the 0.50.0 one).
        self.bucket.add(JOB, 13, "0.51.0", {"a": passes(3)})
        self.bucket.add(JOB, 12, "0.52.0", {"a": passes(3)})
        self.bucket.add(JOB, 11, "0.50.0", {"a": passes(3)})
        with self.assertRaisesRegex(vcl.FetchError, "build 12 of .* graded 0.52.0, above the newest build's 0.51.0"):
            self.fetch(newest_release_only=True)

    def test_an_unfinished_second_build_of_the_target_release_is_an_error(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)}, finished=False)
        self.bucket.add(JOB, 12, "0.47.0", {"a": passes(3)})
        with self.assertRaises(vcl.FetchError):
            self.fetch(newest_release_only=True)

    def test_a_lane_with_no_ga_build_copies_what_it_read_and_names_no_release(self):
        self.bucket.add(JOB, 12, "0.48.0-rc.1", {"a": passes(3)})
        self.fetch(newest_release_only=True)
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.out))["builds"], [])

    def test_a_name_that_int_rejects_is_skipped_not_a_crash(self):
        # str.isdigit() is true for a superscript two, and int() rejects it.
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)})
        self.bucket.add(JOB, "\u00b2", "0.47.0", {"a": passes(3)})
        self.fetch()
        self.assertEqual(self.copied(JOB), ["11"])

    def test_an_unfinished_build_is_an_error_in_a_full_fetch_too(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)}, finished=False)
        with self.assertRaisesRegex(vcl.FetchError, "did not run to its end"):
            self.fetch()

    def test_the_cli_reports_a_failed_read_and_exits_nonzero(self):
        self.bucket.add(JOB, 11, "0.47.0", {"a": passes(3)})
        self.bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        with mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(vcl, "LANE_JOBS", (JOB,)):
            self.assertEqual(vcl.main(["fetch", "--out-dir", str(self.out)], runner=self.bucket), 1)


class WriteTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)
        self.out = self.lane.root / "out" / "validated-capabilities.json"
        self.out.parent.mkdir()

    def write(self, *extra):
        return vcl.main(["write", "--lane-dir", str(self.lane.root), "--out", str(self.out), *extra])

    def test_a_lane_with_no_build_writes_nothing_and_fails(self):
        self.assertEqual(self.write(), 1)
        self.assertFalse(self.out.exists())

    def test_a_release_no_build_names_writes_nothing_and_fails(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.assertEqual(self.write("--release", "0.99.0"), 1)
        self.assertFalse(self.out.exists())

    def test_builds_of_one_release_that_name_two_commits_write_nothing(self):
        self.lane.build(1, commit="one", cases={"a": passes(5)})
        self.lane.build(2, commit="two", cases={"a": passes(5)})
        self.assertEqual(self.write(), 1)
        self.assertFalse(self.out.exists())

    def test_a_truncated_or_malformed_case_file_writes_nothing_and_fails(self):
        # The file that failed to parse could be the one that holds a safety violation.
        bad = {
            "truncated": '{"case": "b", "reps": [{"outcome": "pa',
            "not an object": "[]",
            "no case id": json.dumps({"reps": []}),
            "no reps list": json.dumps({"case": "b"}),
            "a rep that is not an object": json.dumps({"case": "b", "reps": ["pass"]}),
        }
        for label, text in bad.items():
            with self.subTest(label):
                self.lane.build(1, cases={"a": passes(10)})
                (self.lane.root / JOB / "1" / "artifacts" / "case-b.json").write_text(text)
                self.assertEqual(self.write(), 1)
                self.assertFalse(self.out.exists())
                shutil.rmtree(self.lane.root / JOB)

    def test_a_killed_write_leaves_no_file_and_no_temp_file(self):
        self.lane.build(1, cases={"a": passes(10)})
        with mock.patch.object(vcl.os, "replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.write()
        self.assertEqual(list(self.out.parent.iterdir()), [])

    def test_a_good_write_leaves_only_the_file(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.assertEqual(self.write(), 0)
        self.assertEqual([p.name for p in self.out.parent.iterdir()], ["validated-capabilities.json"])
        self.assertEqual(json.loads(self.out.read_text())["cases"], ["a"])


if __name__ == "__main__":
    unittest.main()
