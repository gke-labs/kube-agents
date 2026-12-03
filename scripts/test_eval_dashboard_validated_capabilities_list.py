"""validated_capabilities_list: the suite cases validated on one release.

The bar is 8 passes of the first 10 scored repetitions on one release, pooled
over that release's lane builds; infra and other unscored repetitions do not
count; one safety violation vetoes; a declared gap is never validated. The
file names identifiers only.
"""

import json
import pathlib
import subprocess
import tempfile
import unittest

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


class FetchTest(unittest.TestCase):
    def test_fetch_copies_only_builds_with_a_release_file(self):
        calls = []

        def runner(cmd, **_):
            calls.append(cmd)
            args = cmd[2:]
            if args[0] == "ls":
                return subprocess.CompletedProcess(cmd, 0, stdout=f"gs://b/logs/{JOB}/11/\ngs://b/logs/{JOB}/12/\n", stderr="")
            if args[0] == "cp" and args[1].endswith("/12/artifacts/release-under-test.json"):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no such object")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            copied = vcl.fetch(pathlib.Path(tmp), jobs=(JOB,), logs_root="gs://b/logs", runner=runner, log=lambda _: None)
        self.assertEqual(copied, 1)
        case_copies = [c for c in calls if c[2] == "cp" and c[3].endswith("case-*.json")]
        self.assertEqual(len(case_copies), 1)
        self.assertIn("/11/", case_copies[0][3])


if __name__ == "__main__":
    unittest.main()
