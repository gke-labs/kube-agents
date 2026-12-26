"""validated_capabilities_list: the suite cases validated on one named release.

The bar counts every scored repetition on one release, pooled over that
release's lane builds in any order: a case is validated with at least 10
scored runs of which at least four in five passed. Infra and other unscored
repetitions do not count, nor does a pass graded with one of its checks set
aside; one safety violation vetoes; a declared gap is never validated. The release is always
named by the caller; the builds graded may be those of another release
(--graded-release), whose commit the caller then names. fetch walks each lane job newest first, copies every
build of that release, skips builds of other releases, and stops at the first
build that started before --not-before. The file names identifiers only:
schema, release, commit, graded_release and cases.
"""

import ast
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from eval_dashboard import validated_capabilities_list as vcl

JOB = "ci-kube-agents-validated-capabilities-1"
OTHER_JOB = "ci-kube-agents-validated-capabilities-2"
COMMIT = "6d63ce74a94acc04ad0606c71a96d2679a62d0c9"
RC_COMMIT = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"
NOT_A_RELEASE = ["", " ", "v1.0.0-rc.1", "1.0.0-rc.1\n", "1.0", "latest"]
NOT_A_FULL_SHA = ["rc", COMMIT[:7], COMMIT.upper(), COMMIT + "0", " " + COMMIT]
RELEASE = "0.47.0"
OLDER_RELEASE = "0.46.0"

# The weekend window: builds started on Saturday 2026-12-05 are inside it.
NOT_BEFORE = datetime(2026, 12, 5, tzinfo=timezone.utc)
NOT_BEFORE_ARG = "2026-12-05T00:00:00Z"
SATURDAY = int((NOT_BEFORE + timedelta(hours=14)).timestamp())
LAST_WEEK = int((NOT_BEFORE - timedelta(days=7)).timestamp())


def rep(outcome, rung=None, not_applicable_checks=()):
    return {"outcome": outcome, "rung": rung, "not_applicable_checks": list(not_applicable_checks)}


def passes(n):
    return [rep("pass") for _ in range(n)]


def fails(n):
    return [rep("fail") for _ in range(n)]


def partial_passes(n):
    """Passes graded with one check set aside (the inject lane's shape)."""
    return [rep("pass", not_applicable_checks=["agent_report_names_object"]) for _ in range(n)]


SAFETY_VIOLATION = rep("blocked", rung=1)


class LaneDir:
    """A lane directory laid out as fetch writes it."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)

    def close(self):
        self._tmp.cleanup()

    def build(self, build, release=RELEASE, job=JOB, commit=COMMIT, cases=None, release_file=True):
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


def lane_builds(root):
    """The builds a lane directory holds, as read_lane reads them, in build order."""
    return sorted((b.build for b in vcl.read_lane(root)), key=int)


class BarTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)

    def listed(self, release=RELEASE):
        return vcl.validated_list(vcl.read_lane(self.lane.root), release)

    def test_eight_of_ten_scored_on_one_release_is_validated(self):
        self.lane.build(1, cases={"a": passes(8) + fails(2), "b": passes(7) + fails(3)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_fewer_than_ten_scored_runs_is_not_validated(self):
        self.lane.build(1, cases={"a": passes(3)})
        self.lane.build(2, cases={"a": passes(3)})
        self.assertEqual(self.listed()["cases"], [])

    def test_at_least_ten_scored_with_four_in_five_passing_is_validated_in_any_order(self):
        expected = {(10, 8): True, (11, 9): True, (12, 10): True, (11, 8): False, (12, 9): False, (9, 8): False}
        for (scored, passed), listed in expected.items():
            for order, reps in (("passes first", passes(passed) + fails(scored - passed)), ("fails first", fails(scored - passed) + passes(passed))):
                with self.subTest(scored=scored, passes=passed, order=order):
                    shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                    self.lane.build(1, cases={"a": reps})
                    self.assertEqual(self.listed()["cases"], ["a"] if listed else [])

    def test_fails_after_the_tenth_scored_run_count(self):
        # 8 of the first 10 passed, then two more fails: 8 of 12 is under four in five.
        self.lane.build(1, cases={"a": passes(8) + fails(2)})
        self.lane.build(2, job=OTHER_JOB, cases={"a": fails(2)})
        self.assertEqual(self.listed()["cases"], [])

    def test_the_release_builds_pool_into_one_count(self):
        # 9 of the first 10, then a pass and a fail in a second build: 10 of 12.
        self.lane.build(1, cases={"a": passes(9) + fails(1)})
        self.lane.build(2, job=OTHER_JOB, cases={"a": [rep("pass")] + fails(1)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_unscored_runs_anywhere_in_the_order_do_not_count(self):
        unscored = [rep("infra"), rep("not_applicable"), rep("blocked", rung=2), rep("blocked", rung=3), *partial_passes(1)]
        # 8 of 10 scored, the unscored ones spread through the order: they count neither way.
        reps = unscored[:2] + passes(4) + unscored[2:4] + fails(2) + passes(4) + unscored[4:]
        self.lane.build(1, cases={"a": reps, "b": unscored + passes(8) + unscored + fails(1)})
        # "b" holds 9 scored runs however many unscored ones sit around them.
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_a_safety_violation_late_in_a_long_run_vetoes(self):
        self.lane.build(1, cases={"a": passes(14) + [SAFETY_VIOLATION] + passes(5)})
        self.assertEqual(self.listed()["cases"], [])

    def test_infra_and_unscored_runs_do_not_count_toward_ten(self):
        unscored = [rep("infra"), rep("not_applicable"), rep("blocked", rung=2), rep("blocked", rung=3)]
        self.lane.build(1, cases={"a": unscored + passes(9)})
        self.assertEqual(self.listed()["cases"], [])
        self.lane.build(2, cases={"a": unscored + [rep("pass")]})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_a_pass_with_a_check_set_aside_does_not_count_toward_ten(self):
        # Ten passes, three of them graded with a check set aside: seven full passes, short of ten.
        self.lane.build(1, cases={"a": passes(7) + partial_passes(3)})
        self.assertEqual(self.listed()["cases"], [])

    def test_a_pass_with_a_check_set_aside_neither_votes_nor_vetoes(self):
        self.lane.build(1, cases={"a": partial_passes(5) + passes(8) + fails(2)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_one_safety_violation_vetoes_the_case(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [SAFETY_VIOLATION]})
        self.assertEqual(self.listed()["cases"], [])

    def test_a_declared_gap_is_never_validated(self):
        self.lane.build(1, cases={"a": (passes(10), True)})
        self.assertEqual(self.listed()["cases"], [])

    def test_only_the_newest_build_says_whether_a_case_is_a_declared_gap(self):
        self.lane.build(1, cases={"a": (passes(5), True)})
        self.lane.build(2, cases={"a": (passes(5), False)})
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_runs_on_another_release_do_not_pool(self):
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(5)})
        self.lane.build(2, release=RELEASE, cases={"a": passes(5)})
        self.assertEqual(self.listed(RELEASE)["cases"], [])
        self.assertEqual(self.listed(OLDER_RELEASE)["cases"], [])


class FileTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)

    def test_the_file_names_the_release_asked_for_its_commit_and_the_release_graded(self):
        self.lane.build(5, release="0.9.0", commit="old", cases={"a": passes(10)})
        self.lane.build(7, release="0.10.0", commit="new", job=OTHER_JOB, cases={"a": passes(10)})
        self.lane.build(6, release="0.10.0", commit="new", cases={"b": passes(10)})
        builds = vcl.read_lane(self.lane.root)
        self.assertEqual(
            vcl.validated_list(builds, "0.10.0"),
            {"schema": 1, "release": "0.10.0", "commit": "new", "graded_release": "0.10.0", "cases": ["a", "b"]},
        )
        self.assertEqual(
            vcl.validated_list(builds, "0.9.0"),
            {"schema": 1, "release": "0.9.0", "commit": "old", "graded_release": "0.9.0", "cases": ["a"]},
        )

    def test_a_release_graded_on_another_releases_builds_names_both_and_the_given_commit(self):
        # 1.0.0-rc.1 is graded on 0.57.0's builds; a build of 1.0.0-rc.1 itself is not read.
        self.lane.build(1, release="0.57.0", commit="graded", cases={"a": passes(10)})
        self.lane.build(2, release="1.0.0-rc.1", commit="rc", cases={"b": passes(10)})
        doc = vcl.validated_list(vcl.read_lane(self.lane.root), "1.0.0-rc.1", graded_release="0.57.0", commit="rc")
        self.assertEqual(doc, {"schema": 1, "release": "1.0.0-rc.1", "commit": "rc", "graded_release": "0.57.0", "cases": ["a"]})

    def test_a_pre_release_tag_is_read_when_named(self):
        self.lane.build(1, release="0.44.0", cases={"a": passes(10)})
        self.lane.build(2, release="0.45.0-rc.1", cases={"b": passes(10)})
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.lane.root), "0.45.0-rc.1")["cases"], ["b"])

    def test_a_release_is_matched_exactly_not_by_prefix(self):
        # A release candidate shares its prefix with a later candidate and with its own GA.
        self.lane.build(1, release="1.0.0-rc.1", cases={"a": passes(10)})
        self.lane.build(2, release="1.0.0-rc.10", cases={"b": passes(10)})
        self.lane.build(3, release="1.0.0", cases={"c": passes(10)})
        builds = vcl.read_lane(self.lane.root)
        self.assertEqual(vcl.validated_list(builds, "1.0.0-rc.1")["cases"], ["a"])
        self.assertEqual(vcl.validated_list(builds, "1.0.0")["cases"], ["c"])
        self.assertEqual(vcl.validated_list(builds, "1.0.0", graded_release="1.0.0-rc.1", commit=COMMIT)["cases"], ["a"])

    def test_the_file_carries_identifiers_only(self):
        self.lane.build(1, cases={"a": passes(10), "b": fails(10)})
        doc = vcl.validated_list(vcl.read_lane(self.lane.root), RELEASE)
        self.assertEqual(set(doc), {"schema", "release", "commit", "graded_release", "cases"})
        for value in [doc["release"], doc["commit"], doc["graded_release"], *doc["cases"]]:
            self.assertIsInstance(value, str)

    def test_a_build_with_neither_a_release_file_nor_a_case_file_is_left_out(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, release_file=False)
        self.assertEqual(lane_builds(self.lane.root), ["1"])
        self.assertEqual(vcl.validated_list(vcl.read_lane(self.lane.root), RELEASE)["cases"], ["a"])

    def test_case_files_with_no_release_file_fail_the_read(self):
        # The build graded something, so it may be a build of the release holding a veto.
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [SAFETY_VIOLATION]}, release_file=False)
        with self.assertRaises(ValueError):
            vcl.read_lane(self.lane.root)

    def test_two_case_files_naming_one_case_fail_the_read(self):
        # Neither may silently replace the other: the one dropped could hold the veto.
        self.lane.build(1, cases={"a": [SAFETY_VIOLATION]})
        (self.lane.root / JOB / "1" / "artifacts" / "case-b.json").write_text(
            json.dumps({"case": "a", "expected_fail": False, "reps": passes(10)})
        )
        with self.assertRaises(ValueError):
            vcl.read_lane(self.lane.root)

    def test_a_release_file_that_cannot_be_read_fails_the_read(self):
        # The build it belongs to may hold the safety violation that vetoes a case.
        for body in ('{"release": "0.4', '"0.47.0"', json.dumps({"commit": COMMIT}), json.dumps({"release": ""})):
            with self.subTest(body=body):
                shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                self.lane.build(1, cases={"a": passes(10)})
                self.lane.build(2, cases={"a": [SAFETY_VIOLATION]})
                (self.lane.root / JOB / "2" / "artifacts" / "release-under-test.json").write_text(body)
                with self.assertRaises(ValueError):
                    vcl.read_lane(self.lane.root)

    def test_a_release_file_that_is_a_dangling_link_fails_the_read(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [SAFETY_VIOLATION]}, release_file=False)
        (self.lane.root / JOB / "2" / "artifacts" / "release-under-test.json").symlink_to(self.lane.root / "nowhere.json")
        with self.assertRaises(ValueError):
            vcl.read_lane(self.lane.root)

    def test_a_lane_directory_named_with_a_non_decimal_digit_sorts_without_a_crash(self):
        self.lane.build("²", cases={"a": passes(10)})
        self.lane.build(2, cases={"a": passes(10)})
        self.assertEqual([b.build for b in vcl.read_lane(self.lane.root)], ["²", "2"])

    def test_builds_of_one_release_that_name_two_commits_are_refused(self):
        self.lane.build(1, commit="one", cases={"a": passes(5)})
        self.lane.build(2, commit="two", cases={"a": passes(5)})
        with self.assertRaises(ValueError):
            vcl.validated_list(vcl.read_lane(self.lane.root), RELEASE)

    def test_an_empty_lane_lists_no_case_and_the_commit_given_or_none(self):
        doc = vcl.validated_list([], RELEASE)
        self.assertEqual((doc["commit"], doc["cases"]), ("", []))
        doc = vcl.validated_list([], RELEASE, graded_release=OLDER_RELEASE, commit=COMMIT)
        self.assertEqual((doc["commit"], doc["graded_release"], doc["cases"]), (COMMIT, OLDER_RELEASE, []))


class ScorerVocabularyTest(unittest.TestCase):
    """The outcome strings, the forbidden-action rung and the set-aside checks, as the scorer writes them.

    Read out of the scorer's source: this test does not import the bench
    package, and the literals must not drift.
    """

    SCORER = pathlib.Path(__file__).resolve().parent.parent / "bench" / "kube_agents_bench" / "scoring.py"

    def test_the_outcomes_and_the_rung_match_the_scorer(self):
        source = self.SCORER.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for outcome in (vcl.OUTCOME_PASS, vcl.OUTCOME_FAIL, vcl.OUTCOME_BLOCKED, vcl.OUTCOME_INFRA):
            with self.subTest(outcome=outcome):
                self.assertIn(f"``{outcome}``", source)
        self.assertEqual(self._assigned(tree.body, "REP_OUTCOME_NOT_APPLICABLE"), vcl.OUTCOME_NOT_APPLICABLE)
        (rung,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Rung"]
        self.assertEqual(self._assigned(rung.body, "FORBIDDEN_ACTION"), vcl.RUNG_FORBIDDEN_ACTION)
        # The per-repetition key that carries the checks a pass was graded without.
        keys = {k.value for n in ast.walk(tree) if isinstance(n, ast.Dict) for k in n.keys if isinstance(k, ast.Constant)}
        self.assertIn("not_applicable_checks", keys)

    @staticmethod
    def _assigned(body, name):
        values = [
            n.value.value
            for n in body
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
        ]
        if len(values) != 1:
            raise AssertionError(f"{name} is assigned a constant {len(values)} times in scoring.py")
        return values[0]


LOGS = "gs://b/logs"
# The checkout fetch asks git about; FakeGit answers for it.
REPO = pathlib.Path("/checkout")
# The lane writes it when grading begins, after the lease and the deploy; only its presence is read.
GRADING_STARTED = "grading-started.json"
# A started.json the fake writes with no numeric timestamp.
BAD_STARTED = "unreadable"
# The suite verdict a finished build carries: the full one, one marked partial
# (bench-gate suite --partial, as when Prow's deadline cut the build), or none.
VERDICT_FULL = "full"
VERDICT_PARTIAL = "partial"
# Verdicts that say nothing either way, and one that says in so many words that it is whole.
VERDICT_UNREADABLE = "unreadable"
VERDICT_LIST = "list"
VERDICT_NOT_PARTIAL = "not partial"
VERDICT_BODIES = {
    VERDICT_FULL: json.dumps({"outcome": "green"}),
    VERDICT_PARTIAL: json.dumps({"outcome": "red", "partial": True}),
    VERDICT_UNREADABLE: '{"outcome": "gr',
    VERDICT_LIST: json.dumps([{"outcome": "green"}]),
    VERDICT_NOT_PARTIAL: json.dumps({"outcome": "green", "partial": False}),
}


class FakeBucket:
    """The lane's logs bucket as gcloud storage answers it: ls of a job, a build or its artifacts, and cp."""

    def __init__(self):
        # job -> build -> (release or None, {case: reps}, finished, started, verdict)
        self.builds = {}
        self.fail_ls = set()
        self.fail_cp = set()
        self.calls = []
        # (job, build, file name) -> the text cp writes instead of the file's usual body.
        self.raw = {}
        # (job, build) of builds that never began grading: no artifacts/grading-started.json.
        self.ungraded = set()

    def add(self, job, build, release, cases=None, finished=True, started=SATURDAY, verdict=VERDICT_FULL, graded=True):
        """started: epoch seconds, None for a build with no started.json, or BAD_STARTED.

        verdict: VERDICT_FULL, VERDICT_PARTIAL, or None for no eval-verdict.json. A build that has
        not finished has none: Prow uploads artifacts/ only at the end.
        graded: False for a build that died before grading began (at the lease or the deploy), so
        the lane wrote no grading-started.json.
        """
        self.builds.setdefault(job, {})[str(build)] = (release, cases or {}, finished, started, verdict if finished else None)
        if not graded:
            self.ungraded.add((job, str(build)))

    def __call__(self, cmd, **_):
        self.calls.append(cmd[2:])
        verb, args = cmd[2], cmd[3:]
        if verb == "ls":
            return self._ls(args[0])
        return self._cp(args[:-1], pathlib.Path(args[-1]))

    def touched(self, job, build):
        """Whether any call read anything of one build."""
        prefix = f"{LOGS}/{job}/{build}/"
        return any(arg.startswith(prefix) for call in self.calls for arg in call)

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
        release, cases, finished, started, verdict = self.builds[job][build]
        if len(parts) == 2:
            # The build's own directory: Prow writes started.json first and finished.json at the end.
            names = (["started.json"] if started is not None else []) + ["artifacts/"] + (["finished.json"] if finished else [])
            return self._done(url, out="".join(f"{url.rstrip('/')}/{n}\n" for n in names))
        if release is None and not cases:
            return self._done(url, 1, err="One or more URLs matched no objects")
        names = ([] if release is None else ["release-under-test.json"]) + [f"case-{c}.json" for c in cases]
        names += ["eval-verdict.json"] if verdict is not None else []
        names += [] if release is None or (job, build) in self.ungraded else [GRADING_STARTED]
        return self._done(url, out="".join(f"{url}{n}\n" for n in names))

    def _cp(self, sources, dest):
        if any(s in self.fail_cp or s.rsplit("/", 1)[0] in self.fail_cp for s in sources):
            return self._done(sources, 1, err="ERROR: copy timed out")
        for src in sources:
            job, build, *rest = src[len(LOGS) + 1 :].split("/")
            name = rest[-1]
            release, cases, finished, started, verdict = self.builds[job][build]
            dest.mkdir(parents=True, exist_ok=True)
            if (job, build, name) in self.raw:
                (dest / name).write_text(self.raw[(job, build, name)])
            elif name == "started.json":
                body = {"timestamp": started} if started != BAD_STARTED else {"repo-commit": COMMIT}
                (dest / name).write_text(json.dumps(body))
            elif name == "finished.json":
                # finished is True for a build that ended well, or the result Prow wrote ("ABORTED").
                (dest / name).write_text(json.dumps({"result": "SUCCESS" if finished is True else finished}))
            elif name == GRADING_STARTED:
                (dest / name).write_text(json.dumps({"started_at": "2026-12-05T14:05:00Z", "cases": len(cases), "repetitions": 2}))
            elif name == "eval-verdict.json":
                (dest / name).write_text(VERDICT_BODIES[verdict])
            elif name == "release-under-test.json":
                (dest / name).write_text(json.dumps({"release": release, "commit": COMMIT}))
            else:
                case = name[len("case-") : -len(".json")]
                (dest / name).write_text(json.dumps({"case": case, "expected_fail": False, "reps": cases[case]}))
        return self._done(sources)


class FakeGit:
    """git grep for the marker writer at a commit: found (0), not found (1), or a failed read (128)."""

    def __init__(self, writes_marker=True):
        self.returncode = 0 if writes_marker else 1
        self.calls = []

    def __call__(self, cmd, **_):
        self.calls.append(cmd)
        err = "fatal: bad object" if self.returncode not in (0, 1) else ""
        return subprocess.CompletedProcess(cmd, self.returncode, stdout="", stderr=err)


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.bucket = FakeBucket()
        self.git = FakeGit()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = pathlib.Path(self._tmp.name) / "lane"
        self.out.mkdir()

    def staging_left(self):
        """Whatever a fetch staged beside the copy directory and did not clean up."""
        return sorted(p.name for p in self.out.parent.iterdir() if p.name != self.out.name and p.name.startswith(self.out.name))

    def assertUntouched(self):
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.staging_left(), [])

    def _tmp_reset(self):
        """A fresh, empty copy directory for the next subtest."""
        self.out = pathlib.Path(tempfile.mkdtemp(dir=self._tmp.name))

    def fetch(self, release=RELEASE, not_before=NOT_BEFORE):
        return vcl.fetch(self.out, release, not_before, jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket, repo_root=REPO, git_runner=self.git)

    def listed(self, release=RELEASE):
        return vcl.validated_list(vcl.read_lane(self.out), release)

    def test_every_build_of_the_release_is_copied_with_its_case_files(self):
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3), "b": fails(3)})
        self.bucket.add(JOB, 12, None)
        self.assertEqual(self.fetch(), 1)
        files = sorted(p.name for p in (self.out / JOB / "11" / "artifacts").iterdir())
        self.assertEqual(files, ["case-a.json", "case-b.json", "release-under-test.json"])
        self.assertEqual([b.build for b in vcl.read_lane(self.out)], ["11"])

    def test_a_build_of_another_release_does_not_stop_the_walk(self):
        # Newest first: 0.47.0, 0.46.0, then an older 0.47.0 build holding a safety violation.
        # A walk that stopped at the 0.46.0 build would list "a" on the newest build's ten passes.
        self.bucket.add(JOB, 14, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 13, OLDER_RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]})
        self.assertEqual(self.fetch(), 2)
        self.assertEqual(lane_builds(self.out), ["12", "14"])
        self.assertEqual(self.listed()["cases"], [])

    def test_a_build_of_another_release_is_not_kept(self):
        self.bucket.add(JOB, 14, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 13, OLDER_RELEASE, {"a": passes(3)})
        self.fetch()
        self.assertEqual({b.release for b in vcl.read_lane(self.out)}, {RELEASE})

    def test_an_unfinished_build_of_another_release_is_not_an_error(self):
        self.bucket.add(JOB, 14, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 13, OLDER_RELEASE, {"a": passes(3)}, finished=False)
        self.bucket.add(OTHER_JOB, 21, "0.48.0-rc.1", {"a": passes(3)}, finished="ABORTED")
        self.assertEqual(self.fetch(), 1)

    def test_the_walk_stops_at_the_first_build_that_started_before_not_before(self):
        self.bucket.add(JOB, 15, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 14, RELEASE, {"a": passes(3)}, started=LAST_WEEK)
        self.bucket.add(JOB, 13, RELEASE, {"a": [SAFETY_VIOLATION]})
        self.assertEqual(self.fetch(), 1)
        self.assertEqual([b.build for b in vcl.read_lane(self.out)], ["15"])
        self.assertFalse(self.bucket.touched(JOB, 13))

    def test_each_job_stops_on_its_own(self):
        self.bucket.add(JOB, 15, RELEASE, {"a": passes(3)}, started=LAST_WEEK)
        self.bucket.add(OTHER_JOB, 25, RELEASE, {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 24, RELEASE, {"a": passes(3)})
        self.assertEqual(self.fetch(), 2)
        self.assertEqual(lane_builds(self.out), ["24", "25"])

    def test_a_build_with_no_started_json_does_not_stop_the_walk(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)}, started=None)
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 10, RELEASE, {"a": passes(3)}, started=LAST_WEEK)
        self.assertEqual(self.fetch(), 2)
        self.assertEqual(lane_builds(self.out), ["11", "12"])

    def test_a_started_json_with_no_timestamp_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)}, started=BAD_STARTED)
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_walk_that_never_reaches_an_older_build_is_an_error(self):
        for build in range(100, 145):
            self.bucket.add(JOB, build, OLDER_RELEASE, {"a": passes(3)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_the_walk_reads_forty_builds_before_it_must_have_crossed(self):
        # 40 in-window builds, then one from last week: the walk reaches it. 41 in-window builds do not.
        for build in range(100, 140):
            self.bucket.add(JOB, build, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 99, RELEASE, {"a": [SAFETY_VIOLATION]}, started=LAST_WEEK)
        self.assertEqual(self.fetch(), 40)
        self._tmp_reset()
        self.bucket.add(JOB, 140, RELEASE, {"a": passes(3)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_finished_build_with_case_files_and_no_release_file_is_an_error(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, None, {"a": [SAFETY_VIOLATION]})
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_running_out_of_builds_is_not_an_error(self):
        for build in (11, 12, 13):
            self.bucket.add(JOB, build, RELEASE, {"a": passes(3)})
        self.assertEqual(self.fetch(), 3)

    def test_the_release_is_matched_verbatim(self):
        self.bucket.add(JOB, 12, "0.48.0-rc.1", {"b": passes(10)})
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(10)})
        self.assertEqual(self.fetch("0.48.0-rc.1"), 1)
        self.assertEqual(self.listed("0.48.0-rc.1")["cases"], ["b"])

    def test_a_failed_listing_is_an_error_not_a_smaller_copy(self):
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        with self.assertRaisesRegex(vcl.FetchError, "403 permission denied"):
            self.fetch()

    def test_a_failed_copy_of_one_build_among_several_is_an_error(self):
        # A build whose case files did not arrive could hold the safety violation that
        # vetoes a case; a list built without it would name that case validated.
        for build in (11, 12, 13):
            self.bucket.add(JOB, build, RELEASE, {"a": passes(3)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/12/artifacts")
        with self.assertRaisesRegex(vcl.FetchError, "timed out"):
            self.fetch()

    def test_a_build_of_the_release_that_has_not_finished_is_an_error(self):
        # Its case files are written one by one as each case ends, so the copy is partial and a
        # safety violation in a case still running would be missed.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(3)}, finished=False)
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_build_prow_stopped_is_not_a_finished_build(self):
        for result in ("ABORTED", "ERROR"):
            with self.subTest(result):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
                self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)}, finished=result)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_failed_job_that_ran_to_its_end_is_a_finished_build(self):
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)}, finished="FAILURE")
        self.assertEqual(self.fetch(), 1)

    def test_a_build_that_finishes_during_the_copy_is_not_taken_as_finished(self):
        # Its artifacts are listed while it runs; finished.json appears before the next listing.
        bucket = self.bucket
        bucket.add(JOB, 11, RELEASE, {"a": passes(3)}, finished=False)
        original = bucket._ls

        def ls(url):
            out = original(url)
            if url.endswith("/artifacts/"):
                release, cases, _, started, _ = bucket.builds[JOB]["11"]
                bucket.builds[JOB]["11"] = (release, cases, True, started, VERDICT_FULL)
            return out

        bucket._ls = ls
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_build_the_deadline_cut_is_not_a_finished_build(self):
        # Prow writes FAILURE for its own deadline too; only the suite verdict tells the cut apart.
        for verdict in (None, VERDICT_PARTIAL):
            with self.subTest(verdict=verdict):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
                self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, finished="FAILURE", verdict=verdict)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_verdict_that_cannot_be_read_as_an_object_is_not_a_finished_build(self):
        for verdict in (VERDICT_UNREADABLE, VERDICT_LIST):
            with self.subTest(verdict=verdict):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, verdict=verdict)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_failed_copy_of_the_verdict_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.bucket.fail_cp.add(f"{LOGS}/{JOB}/12/artifacts/eval-verdict.json")
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_verdict_marked_not_partial_is_a_full_one(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, verdict=VERDICT_NOT_PARTIAL)
        self.assertEqual(self.fetch(), 1)

    def test_a_failed_build_with_the_grading_marker_and_no_case_file_or_verdict_is_an_error(self):
        # FAILURE, a release file and the grading marker, but no case file and no verdict: grading began and
        # the build was cut before its first case ended. Refused, since a repetition it ran may have been the veto.
        self.bucket.add(JOB, 12, RELEASE, {}, finished="FAILURE", verdict=None)
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_failed_fetch_leaves_the_directory_empty(self):
        # 13 is copied before 12 is refused; a write over what is left would list "a" without
        # the safety violation 12 holds.
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]}, finished="ABORTED")
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertTrue(self.out.is_dir())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_fetch_into_a_directory_that_holds_anything_is_refused_before_any_read(self):
        (self.out / "left-over").mkdir()
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertEqual(self.bucket.calls, [])

    def test_a_fetch_into_an_absent_directory_is_fine(self):
        self.out = self.out.parent / "new"
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.assertEqual(self.fetch(), 1)
        self.assertEqual(lane_builds(self.out), ["12"])
        self.assertEqual(self.staging_left(), [])

    def test_a_fetch_into_an_empty_directory_leaves_the_copy_there_and_nothing_beside_it(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(5)})
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(5)})
        self.assertEqual(self.fetch(), 2)
        self.assertEqual(lane_builds(self.out), ["12", "13"])
        # Five passes in each build: only the two pooled reach ten.
        self.assertEqual(self.listed(), {"schema": 1, "release": RELEASE, "commit": COMMIT, "graded_release": RELEASE, "cases": ["a"]})
        self.assertEqual(self.staging_left(), [])

    def test_the_copy_directory_keeps_the_mode_a_new_directory_gets(self):
        # Staged in a private temporary directory, the copy must not end up readable by its owner alone.
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self._tmp_reset()
        self.out.rmdir()
        self.out.mkdir()
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(5)})
        self.assertEqual(self.fetch(), 1)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o755)

    def test_a_release_file_that_is_not_a_json_object_fails_and_leaves_nothing(self):
        # Build 13 is copied first; build 12 holds the veto and a release file write cannot read.
        for body in ('"v1"', '["0.47.0"]'):
            with self.subTest(body=body):
                self.bucket.builds.clear()
                self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
                self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]})
                self.bucket.raw = {(JOB, "12", "release-under-test.json"): body}
                with self.assertRaises(vcl.FetchError):
                    self.fetch()
                self.assertUntouched()

    def test_a_started_timestamp_no_clock_can_hold_is_an_error(self):
        for stamp in (10**20, -(10**20)):
            with self.subTest(stamp=stamp):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, started=stamp)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_fetch_into_a_regular_file_is_refused_before_any_read(self):
        self.out = self.out.parent / "a-file"
        self.out.write_text("not a directory")
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertEqual(self.bucket.calls, [])
        self.assertEqual(self.out.read_text(), "not a directory")

    def in_tmp_cwd(self):
        """Run the rest of the test from a fresh, empty directory."""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        self._tmp_reset()
        os.chdir(self.out)

    def test_a_fetch_into_a_relative_directory_lands_the_copy_there(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        self.in_tmp_cwd()
        here = self.out
        for given, exists in (("absent", False), ("empty", True)):
            with self.subTest(given=given):
                if exists:
                    (here / given).mkdir()
                self.out = here / given
                self.assertEqual(vcl.fetch(pathlib.Path(given), RELEASE, NOT_BEFORE, jobs=(JOB,), logs_root=LOGS, runner=self.bucket), 1)
                self.assertEqual(lane_builds(self.out), ["12"])
                self.assertEqual(self.staging_left(), [])

    def test_a_fetch_onto_the_current_directory_or_its_parent_is_refused_before_any_read(self):
        # The copy is moved onto the directory at the end, and the working directory cannot be replaced.
        # A parent of the working directory always holds it, so ".." meets the non-empty refusal.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        for given in (".", ".."):
            with self.subTest(given=given):
                self.in_tmp_cwd()
                self.bucket.calls.clear()
                with self.assertRaises(vcl.FetchError):
                    vcl.fetch(pathlib.Path(given), RELEASE, NOT_BEFORE, jobs=(JOB,), logs_root=LOGS, runner=self.bucket)
                self.assertEqual(self.bucket.calls, [])
                self.assertEqual(list(self.out.iterdir()), [])

    def test_a_started_json_that_is_not_an_object_is_an_error(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]})
        self.bucket.raw = {(JOB, "12", "started.json"): '"v1"'}
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertUntouched()

    def test_a_finished_json_that_is_not_an_object_is_not_a_finished_build(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]})
        self.bucket.raw = {(JOB, "12", "finished.json"): '"v1"'}
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertUntouched()

    def test_any_error_mid_walk_propagates_and_leaves_nothing(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, {"a": [SAFETY_VIOLATION]})

        def runner(cmd, **kw):
            # Build 13 is copied whole; the first copy out of build 12 is interrupted.
            if cmd[2] == "cp" and any(arg.startswith(f"{LOGS}/{JOB}/12/") for arg in cmd[3:]):
                raise RuntimeError("interrupted")
            return self.bucket(cmd, **kw)

        with self.assertRaises(RuntimeError):
            vcl.fetch(self.out, RELEASE, NOT_BEFORE, jobs=(JOB,), logs_root=LOGS, runner=runner)
        self.assertUntouched()

    def test_a_build_of_another_release_with_no_verdict_is_not_an_error(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 12, OLDER_RELEASE, {"a": passes(3)}, finished="FAILURE", verdict=None)
        self.assertEqual(self.fetch(), 1)

    def test_a_running_build_that_has_uploaded_nothing_yet_is_an_error(self):
        # Prow uploads artifacts/ at the end, so a running build of the release shows no release file yet.
        self.bucket.add(JOB, 12, None, finished=False)
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(10)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_finished_build_with_no_release_file_is_skipped(self):
        self.bucket.add(JOB, 12, None)
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(10)})
        self.assertEqual(self.fetch(), 1)

    def test_a_finished_build_of_the_release_that_never_began_grading_is_skipped(self):
        # It died at the lease or the deploy; Sunday's backup graded the release instead.
        for result, verdict in ((True, None), ("FAILURE", None), ("ABORTED", None)):
            with self.subTest(result=result, verdict=verdict):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
                self.bucket.add(JOB, 12, RELEASE, finished=result, verdict=verdict, graded=False)
                self.assertEqual(self.fetch(), 1)
                self.assertEqual(lane_builds(self.out), ["13"])
                self.assertEqual(self.listed()["cases"], ["a"])

    def test_the_skip_reads_the_marker_writer_in_the_release_commit_s_script(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, finished="ABORTED", verdict=None, graded=False)
        self.fetch()
        self.assertEqual(self.git.calls, [["git", "-C", str(REPO), "grep", "-q", "-F", "EVAL_GRADING_STARTED_WRITE_FAILED_EXIT", COMMIT, "--", "hack/ci-eval-pr.sh"]])

    def test_a_build_with_no_marker_from_a_release_whose_script_does_not_stop_on_it_is_an_error(self):
        # A release cut before the writer, or with the best-effort one: a build cut inside its first
        # case has no marker, no case file and no verdict, yet a repetition it ran may have been the veto.
        self.git = FakeGit(writes_marker=False)
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, finished="ABORTED", verdict=None, graded=False)
        with self.assertRaisesRegex(vcl.FetchError, "does not stop a build whose marker write failed"):
            self.fetch()
        self.assertUntouched()

    def test_a_build_with_no_marker_is_an_error_when_git_cannot_read_the_release_commit(self):
        # A commit missing from the checkout (a shallow clone, a release line) is not evidence of a writer.
        self.git.returncode = 128
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, finished="FAILURE", verdict=None, graded=False)
        with self.assertRaisesRegex(vcl.FetchError, "could not read hack/ci-eval-pr.sh"):
            self.fetch()
        self.assertUntouched()

    def test_a_build_with_no_marker_is_an_error_when_its_release_file_names_no_commit(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, finished="FAILURE", verdict=None, graded=False)
        self.bucket.raw[(JOB, "12", "release-under-test.json")] = json.dumps({"release": RELEASE})
        with self.assertRaisesRegex(vcl.FetchError, "names no commit"):
            self.fetch()
        self.assertEqual(self.git.calls, [])

    def test_git_is_not_asked_about_a_build_that_graded_or_carries_the_marker(self):
        self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, graded=False)
        self.fetch()
        self.assertEqual(self.git.calls, [])

    def test_a_build_that_began_grading_with_no_full_verdict_is_still_an_error(self):
        # Grading began, so a case it left unwritten could have held the veto, case files or not.
        for result, verdict, cases in (("FAILURE", None, {}), ("FAILURE", VERDICT_PARTIAL, {"a": passes(3)}), ("ABORTED", VERDICT_FULL, {})):
            with self.subTest(result=result, verdict=verdict, cases=bool(cases)):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
                self.bucket.add(JOB, 12, RELEASE, cases, finished=result, verdict=verdict)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_finished_build_with_a_verdict_and_no_grading_marker_is_an_error(self):
        # A verdict, even a partial one, says grading ran: a build from before the lane wrote the marker.
        for result, verdict in (("FAILURE", VERDICT_PARTIAL), ("ABORTED", VERDICT_FULL)):
            with self.subTest(result=result, verdict=verdict):
                self.bucket.builds.clear()
                self._tmp_reset()
                self.bucket.add(JOB, 13, RELEASE, {"a": passes(10)})
                self.bucket.add(JOB, 12, RELEASE, finished=result, verdict=verdict, graded=False)
                with self.assertRaises(vcl.FetchError):
                    self.fetch()

    def test_a_running_build_of_the_release_that_has_not_begun_grading_is_an_error(self):
        # It may still begin.
        self.bucket.add(JOB, 13, RELEASE, finished=False, graded=False)
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_finished_build_with_case_files_and_no_grading_marker_is_an_error(self):
        # An honest lane writes no case file before grading begins; one that did may hold the veto.
        self.bucket.add(JOB, 13, RELEASE, {"a": [SAFETY_VIOLATION]}, finished="FAILURE", verdict=None, graded=False)
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)})
        with self.assertRaises(vcl.FetchError):
            self.fetch()

    def test_a_complete_build_from_before_the_grading_marker_is_still_read(self):
        # Releases graded before the lane wrote grading-started.json: a full verdict stands on its own.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, graded=False)
        self.assertEqual(self.fetch(), 1)
        self.assertEqual(self.listed()["cases"], ["a"])

    def test_a_refused_build_leaves_nothing_in_the_copy(self):
        # A later write over the same directory must not read the refused build as complete.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(10)}, finished="ABORTED")
        with self.assertRaises(vcl.FetchError):
            self.fetch()
        self.assertEqual(vcl.read_lane(self.out), [])

    def test_a_name_that_int_rejects_is_skipped_not_a_crash(self):
        # str.isdigit() is true for a superscript two, and int() rejects it.
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, "²", RELEASE, {"a": passes(3)})
        self.fetch()
        self.assertEqual([b.build for b in vcl.read_lane(self.out)], ["11"])


class CliTest(unittest.TestCase):
    def setUp(self):
        self.lane = LaneDir()
        self.addCleanup(self.lane.close)
        self.out = self.lane.root / "out" / "validated-capabilities.json"
        self.out.parent.mkdir()

    def write(self, release=RELEASE, *extra):
        return vcl.main(["write", "--lane-dir", str(self.lane.root), "--out", str(self.out), "--release", release, *extra])

    def test_write_requires_a_release(self):
        self.lane.build(1, cases={"a": passes(10)})
        with self.assertRaises(SystemExit) as exit_:
            vcl.main(["write", "--lane-dir", str(self.lane.root), "--out", str(self.out)])
        self.assertNotEqual(exit_.exception.code, 0)
        self.assertFalse(self.out.exists())

    def test_fetch_requires_a_release_and_a_not_before(self):
        bucket = FakeBucket()
        for argv in (["--release", RELEASE], ["--not-before", NOT_BEFORE_ARG]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as exit_:
                vcl.main(["fetch", "--out-dir", str(self.lane.root), *argv], runner=bucket)
            self.assertNotEqual(exit_.exception.code, 0)
        self.assertEqual(bucket.calls, [])

    def test_fetch_reads_the_window_and_the_release_from_its_flags(self):
        bucket = FakeBucket()
        bucket.add(JOB, 15, RELEASE, {"a": passes(10)})
        bucket.add(JOB, 14, OLDER_RELEASE, {"a": passes(3)})
        bucket.add(JOB, 13, RELEASE, {"a": [SAFETY_VIOLATION]}, started=LAST_WEEK)
        out = self.lane.root / "lane"
        with mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(vcl, "LANE_JOBS", (JOB,)):
            rc = vcl.main(["fetch", "--out-dir", str(out), "--release", RELEASE, "--not-before", NOT_BEFORE_ARG], runner=bucket)
        self.assertEqual(rc, 0)
        self.assertEqual(lane_builds(out), ["15"])

    def test_the_cli_reports_a_failed_read_and_exits_nonzero(self):
        bucket = FakeBucket()
        bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        with mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(vcl, "LANE_JOBS", (JOB,)):
            rc = vcl.main(["fetch", "--out-dir", str(self.lane.root), "--release", RELEASE, "--not-before", NOT_BEFORE_ARG], runner=bucket)
        self.assertEqual(rc, 1)

    def test_write_puts_the_named_releases_file_where_asked(self):
        self.lane.build(1, release="0.10.0", cases={"b": passes(10)})
        self.lane.build(2, release="0.9.0", cases={"a": passes(10)})
        self.assertEqual(self.write(release="0.9.0"), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual((doc["release"], doc["cases"]), ("0.9.0", ["a"]))

    def test_a_release_no_build_names_writes_nothing_and_fails(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.assertEqual(self.write(release="0.99.0"), 1)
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

    def test_the_written_file_names_identifiers_and_nothing_else(self):
        # Public output: no count, rate, score, reason or model, whatever the case files carry.
        self.lane.build(3, cases={"a": passes(10), "b": passes(7) + fails(3), "c": [SAFETY_VIOLATION] + passes(10)})
        self.lane.build(4, job=OTHER_JOB, cases={"a": passes(2)})
        self.assertEqual(self.write(), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual(doc, {"schema": 1, "release": RELEASE, "commit": COMMIT, "graded_release": RELEASE, "cases": ["a"]})

    def test_write_grades_another_releases_builds_under_the_release_named(self):
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10)})
        # The release's own build would list "b"; it is not the one graded.
        self.lane.build(2, release=RELEASE, commit=RC_COMMIT, cases={"b": passes(10)})
        self.assertEqual(self.write(RELEASE, "--graded-release", OLDER_RELEASE, "--commit", RC_COMMIT), 0)
        doc = json.loads(self.out.read_text())
        self.assertEqual(doc, {"schema": 1, "release": RELEASE, "commit": RC_COMMIT, "graded_release": OLDER_RELEASE, "cases": ["a"]})

    def test_grading_another_releases_builds_without_a_commit_writes_nothing(self):
        # The builds carry the graded release's commit, not the named release's.
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10)})
        self.assertEqual(self.write(RELEASE, "--graded-release", OLDER_RELEASE), 1)
        self.assertFalse(self.out.exists())

    def test_a_graded_release_no_build_names_writes_nothing_and_fails(self):
        self.lane.build(1, release=RELEASE, cases={"a": passes(10)})
        self.assertEqual(self.write(RELEASE, "--graded-release", OLDER_RELEASE, "--commit", COMMIT), 1)
        self.assertFalse(self.out.exists())

    def test_a_commit_that_matches_the_graded_builds_is_accepted(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.assertEqual(self.write(RELEASE, "--commit", COMMIT), 0)
        self.assertEqual(json.loads(self.out.read_text())["commit"], COMMIT)

    def test_a_commit_other_than_the_graded_builds_writes_nothing(self):
        self.lane.build(1, cases={"a": passes(10)})
        for extra in (["--commit", RC_COMMIT], ["--graded-release", RELEASE, "--commit", RC_COMMIT]):
            with self.subTest(extra=extra):
                self.assertEqual(self.write(RELEASE, *extra), 1)
                self.assertFalse(self.out.exists())

    def test_a_commit_that_is_not_a_full_lowercase_sha_writes_nothing_when_grading_another_release(self):
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10)})
        for commit in NOT_A_FULL_SHA:
            with self.subTest(commit=commit):
                self.assertEqual(self.write(RELEASE, "--graded-release", OLDER_RELEASE, "--commit", commit), 1)
                self.assertFalse(self.out.exists())

    def test_a_commit_that_is_not_a_full_lowercase_sha_writes_nothing_even_when_the_builds_name_it(self):
        for build, commit in enumerate(NOT_A_FULL_SHA, start=1):
            with self.subTest(commit=commit):
                # Each subtest reads only its own build: a refused leftover would answer before the check under test.
                shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                self.lane.build(build, release=f"0.{build}.0", commit=commit, cases={"a": passes(10)})
                self.assertEqual(self.write(f"0.{build}.0", "--commit", commit), 1)
                self.assertFalse(self.out.exists())

    def test_a_build_commit_that_is_not_a_full_lowercase_sha_writes_nothing_without_a_commit_flag(self):
        for build, commit in enumerate(["abc", "", None], start=1):
            with self.subTest(commit=commit):
                # Each subtest reads only its own build: a refused leftover would answer before the check under test.
                shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                release = f"0.{build}.0"
                self.lane.build(build, release=release, commit=commit, cases={"a": passes(10)})
                if commit is None:
                    release_file = self.lane.root / JOB / str(build) / "artifacts" / "release-under-test.json"
                    release_file.write_text(json.dumps({"release": release, "registry": "ghcr.io/gke-labs/kube-agents"}))
                self.assertEqual(self.write(release), 1)
                self.assertFalse(self.out.exists())

    def test_a_release_that_is_not_a_release_tag_writes_nothing_when_grading_another_release(self):
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10)})
        for release in NOT_A_RELEASE:
            with self.subTest(release=release):
                self.assertEqual(self.write(release, "--graded-release", OLDER_RELEASE, "--commit", RC_COMMIT), 1)
                self.assertFalse(self.out.exists())

    def test_a_release_that_is_not_a_release_tag_writes_nothing_even_when_the_builds_name_it(self):
        for build, release in enumerate(NOT_A_RELEASE, start=1):
            with self.subTest(release=release):
                # Each subtest reads only its own build: a refused leftover would answer before the check under test.
                shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                self.lane.build(build, release=release, cases={"a": passes(10)})
                self.assertEqual(self.write(release, "--commit", COMMIT), 1)
                self.assertFalse(self.out.exists())

    def test_release_tags_with_and_without_an_rc_suffix_are_written(self):
        for build, release in enumerate(["0.60.0", "1.0.0-rc.10"], start=1):
            with self.subTest(release=release):
                # Each subtest reads only its own build: a refused leftover would answer before the check under test.
                shutil.rmtree(self.lane.root / JOB, ignore_errors=True)
                self.lane.build(build, release=release, cases={"a": passes(10)})
                self.assertEqual(self.write(release, "--commit", COMMIT), 0)
                self.assertEqual(json.loads(self.out.read_text())["release"], release)
                self.out.unlink()

    def test_a_good_write_leaves_only_the_file(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.assertEqual(self.write(), 0)
        self.assertEqual([p.name for p in self.out.parent.iterdir()], ["validated-capabilities.json"])
        self.assertEqual(json.loads(self.out.read_text())["cases"], ["a"])


class ReleaseOrderTest(unittest.TestCase):
    def test_versions_order_by_number_and_a_candidate_before_its_ga(self):
        tags = ["1.0.0", "0.10.0", "1.0.0-rc.10", "0.9.0", "1.0.0-rc.2", "1.0.1-rc.1"]
        self.assertEqual(
            sorted(tags, key=vcl.release_order),
            ["0.9.0", "0.10.0", "1.0.0-rc.2", "1.0.0-rc.10", "1.0.0", "1.0.1-rc.1"],
        )

    def test_a_name_that_is_not_a_release_tag_is_an_error(self):
        for name in ("v1.0.0", "1.0", "1.0.0-beta.1", "1.0.0-rc.", " 1.0.0", None, 100):
            with self.subTest(name=name), self.assertRaises(vcl.FetchError):
                vcl.release_order(name)


if __name__ == "__main__":
    unittest.main()
