"""The eval-dashboard collector parses Prow logs into the data.json contract.

The fixtures under scripts/eval_dashboard/testdata/ are SYNTHETIC
pull-kube-agents-smoke-test builds (PRs 101 and 102) in the shape the
presubmit prints, trimmed to the eval section: the lease line, every
`Task ... Result:` line, and the final verdict where the build reached one,
with started.json/finished.json in Prow's shape (SCHEMA.md, Fixtures). They
cover the build where resource preparation failed (an INFRA result, which
must never count against a case) and the build the Prow deadline truncated
before a verdict line.

data.json is a contract two sibling dashboard PRs build against; the
assertions here pin the exact field names and derivation rules SCHEMA.md
documents, so a drive-by "improvement" to the collector fails here before it
breaks a renderer built in parallel.
"""

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import stat
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

from eval_dashboard import classify, collect, nightly, tiers

TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata"
# A synthetic checkout: the task file, roster files and domain list the collector reads for a case's domain and activity, so no real case name is in the fixtures.
FAKE_REPO = TESTDATA.parent / "testdata_repo"

# A synthetic nightly in the shape of a night the Prow deadline ended with
# every unit finished (#1491): the four grading blocks are what
# hack/ci-eval-pr.sh prints since it grades each case inside the fan-out,
# placed at the repetition-3 `finished` lines (SCHEMA.md, Fixtures).
NIGHTLY_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_nightly"
BUILD_NIGHTLY_CUT = "2090000000000000100"

# Synthetic multi-repetition builds (see SCHEMA.md's fixtures table): the
# grading blocks the single-rep-era fixtures above predate.
REPS_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_reps"
BUILD_103_PARALLEL = "2090000000000000040"  # PR 103, parallel fan-out, green
BUILD_104_SERIAL = "2090000000000000050"  # PR 104, serial reps, aborted mid-run
BUILD_105_MIXED = "2090000000000000060"  # PR 105, blocked/infra-heavy reps

# A synthetic post-kube-agents-eval-rc build -- a postsubmit, so no `pull` key
# in started.json and no PR number anywhere in the log.
RC_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_rc"
BUILD_RC_GREEN = "2090000000000000070"  # staging_2609092307_0707070, GREEN, no baseline

# Two real builds of 2026-09-11 (#1478): a pod whose node went NotReady
# mid-run, and a clone failure -- the two zero-task shapes the health
# adjudicator has to tell apart.
LOSTPOD_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_lostpod"
BUILD_1118_LOST = "2098383791838990336"  # PR 1118, NodeNotReady 2h08m in, no build-log.txt
BUILD_1446_CLONE_FAILED = "2098418565454499840"  # PR 1446, clone failed (merge conflict) in 0s

# The not-evaluated build (SCHEMA.md, Fixtures): the suite's not-evaluated
# verdict -- NOT EVALUATED on the final line, artifacts/eval-verdict.json
# agreeing.
NOTEVAL_TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_notevaluated"
BUILD_108_NOT_EVALUATED = "2090000000000000090"  # one admitted case lost every repetition

# The three single-repetition builds, oldest first (started.json timestamps).
BUILD_101_TRUNCATED = "2090000000000000010"  # PR 101, deadline hit before verdict
BUILD_102_INFRA = "2090000000000000020"  # PR 102, one task infra-failed
BUILD_102_FULL = "2090000000000000030"  # PR 102, all 14 executed tasks graded


def _runs_by_id():
    return {run["build_id"]: run for run in collect.runs_from_dir(TESTDATA)}


def _cases_by_name(data):
    return {case["name"]: case for case in data["cases"]}


class TestFixtureParsing(unittest.TestCase):
    def test_full_run_102(self):
        run = _runs_by_id()[BUILD_102_FULL]
        self.assertEqual(run["pr"], 102)
        self.assertEqual(run["head_sha"], "0303030")
        self.assertEqual(run["project"], "kube-agents-evals-2")
        self.assertEqual(run["result"], "FAILURE")
        # The verdict line's Total Duration, not the Prow timestamp delta.
        self.assertEqual(run["duration_s"], 4105)
        self.assertEqual(run["started"], "2025-08-28T19:13:55+00:00")
        self.assertEqual(run["finished"], "2025-08-28T21:07:53+00:00")
        self.assertEqual(len(run["tasks"]), 14)
        by_name = {t["name"]: t for t in run["tasks"]}
        self.assertEqual(
            by_name["case-02"],
            {
                "name": "case-02",
                "result": "pass",
                "duration_s": 177,
                "outcome_validity": 1.0,
            },
        )
        self.assertEqual(by_name["case-16"]["result"], "fail")
        self.assertEqual(by_name["case-16"]["duration_s"], 140)
        self.assertEqual(by_name["case-16"]["outcome_validity"], 0.0)
        self.assertEqual(by_name["case-27"]["outcome_validity"], 0.85)
        results = [t["result"] for t in run["tasks"]]
        self.assertEqual(results.count("pass"), 12)
        self.assertEqual(results.count("fail"), 2)

    def test_infra_run_102(self):
        run = _runs_by_id()[BUILD_102_INFRA]
        self.assertEqual(run["pr"], 102)
        self.assertEqual(run["head_sha"], "0202020")
        self.assertEqual(run["project"], "kube-agents-evals-5")
        self.assertEqual(run["duration_s"], 1550)
        self.assertEqual(run["eval_verdict"], "RED", "the final verdict line, in the release record's words")
        self.assertEqual(len(run["tasks"]), 11)
        by_name = {t["name"]: t for t in run["tasks"]}
        infra = by_name["case-09"]
        self.assertEqual(infra["result"], "infra")
        self.assertEqual(infra["duration_s"], 78)
        # No grade was recorded for a task the infrastructure never ran.
        self.assertIsNone(infra["outcome_validity"])
        results = [t["result"] for t in run["tasks"]]
        self.assertEqual((results.count("pass"), results.count("fail"), results.count("infra")), (8, 2, 1))

    def test_truncated_run_101_yields_partial_run(self):
        """A log the Prow deadline cut off is a partial run, not an exception."""
        run = _runs_by_id()[BUILD_101_TRUNCATED]
        self.assertEqual(run["pr"], 101)
        self.assertEqual(run["head_sha"], "0101010")
        self.assertEqual(run["project"], "kube-agents-evals-3")
        self.assertEqual(run["result"], "FAILURE")
        # The deadline ended the job before its verdict line: recorded as such,
        # since Prow says FAILURE here, not ABORTED.
        self.assertIsNone(run["eval_verdict"])
        # No verdict line -> fall back to finished-started timestamps.
        self.assertEqual(run["duration_s"], 1756325735 - 1756321164)
        self.assertEqual(len(run["tasks"]), 5)
        results = [t["result"] for t in run["tasks"]]
        self.assertEqual((results.count("pass"), results.count("fail")), (2, 3))

    def test_runs_sorted_oldest_first(self):
        data = collect.collect(from_dir=TESTDATA)
        self.assertEqual(
            [run["build_id"] for run in data["runs"]],
            [BUILD_101_TRUNCATED, BUILD_102_INFRA, BUILD_102_FULL],
        )


class TestTruncatedNightlyFixture(unittest.TestCase):
    """A deadline-cut night keeps the cases it graded (#1491).

    Until 2026-09-22 the grading, the record and the verdict table were all
    downstream of the fan-out's `wait`, so a night the 480m deadline ended
    left a log with 122 `finished` lines and no `Task ... Result:` line, and
    the Nightly report counted it 0/0/0/0. With the grading per case, the
    blocks are in the log the moment each case's last repetition finishes --
    three of them here after the SIGTERM, inside the grace period -- and the
    EXIT trap prints a cut-off line that is deliberately not a verdict line,
    so the night still reads as truncated, now with its graded cases counted.
    """

    def run_record(self) -> dict:
        build_dir = NIGHTLY_TESTDATA / BUILD_NIGHTLY_CUT
        return collect.build_run(
            BUILD_NIGHTLY_CUT, collect._dir_reader(build_dir),
            tier=tiers.TIER_NIGHTLY, job=nightly.DEFAULT_NIGHTLY_JOB,
        )

    def test_the_graded_cases_survive_the_deadline(self):
        run = self.run_record()
        self.assertEqual(run["result"], "FAILURE", "Prow records a deadline as FAILURE, not ABORTED")
        self.assertIsNone(run["eval_verdict"], "the cut-off line is not a verdict line")
        self.assertEqual(run["duration_s"], 1758614620 - 1758585635, "no verdict line: finished - started")
        self.assertEqual((run["pr"], run["head_sha"], run["project"]), (None, "1010101", "kube-agents-evals-27"))
        self.assertEqual(
            [(t["name"], t["result"], [r["result"] for r in t["reps"]]) for t in run["tasks"]],
            [
                ("case-23", "pass", ["infra", "pass", "pass"]),
                ("case-12", "pass", ["pass", "pass", "pass"]),
                ("case-22", "pass", ["pass", "pass", "pass"]),
                ("case-01", "fail", ["pass", "pass", "fail"]),
            ],
        )

    def test_blocks_survive_the_lines_other_lanes_print_around_them(self):
        """A heartbeat line inside the first block, launch markers and the
        SIGTERM tail between blocks: none of it detaches a rep line from
        its case, and the three blocks printed after the cut-off line --
        cases whose last repetition finished in the grace period -- parse
        like the one before it."""
        log = (NIGHTLY_TESTDATA / BUILD_NIGHTLY_CUT / "build-log.txt").read_text()
        cut = log.index("Eval ended before its verdict")
        self.assertIn('heartbeat sent for resource "kube-agents-evals-27"', log[log.index("Task case-23 Result:"):cut])
        self.assertIn("Process did not finish before 8h0m0s timeout", log[:cut])
        self.assertEqual(log[cut:].count("Result: ["), 3)
        run = self.run_record()
        self.assertTrue(all(len(t["reps"]) == 3 for t in run["tasks"]))
        self.assertEqual(run["tasks"][0]["reps"][0]["result"], "infra")
        self.assertIn("exhausted its retries", run["tasks"][0]["reps"][0]["reason"])

    def test_the_night_is_truncated_with_its_counts(self):
        run = self.run_record()
        names = [t["name"] for t in run["tasks"]]
        data = {
            "cases": [{"name": n, "domain": "x", "active": True, "nightly_active": True} for n in [*names, "case-24"]],
            "runs": [run],
        }
        night = nightly.night_document(run, data, None)
        self.assertTrue(night["truncated"])
        self.assertFalse(night["complete"])
        self.assertEqual(night["counts"], {"expected": 5, "recorded": 4, "passed": 3, "partial": 1, "failed": 0, "infra": 0, "missing": 1})
        self.assertEqual(night["missing"], ["case-24"])
        at = datetime(2025, 9, 23, 13, 0, tzinfo=timezone.utc)  # 9 AM ET that morning (the test's hour; the assertion is hour-independent)
        line = nightly.digest_line(data, at)
        self.assertIn("truncated after 8h 03m", line)
        self.assertIn("4 of 5 cases recorded", line)


class TestCaseDerivation(unittest.TestCase):
    def setUp(self):
        self.data = collect.collect(from_dir=TESTDATA)
        self.cases = _cases_by_name(self.data)

    def test_case_count_is_union_of_task_names(self):
        self.assertEqual(len(self.cases), 18)

    def test_infra_never_counts_against_a_case(self):
        """case-09: pass, infra, fail across the fixtures.

        The infra run appears in runs_on_record and last3 (it is history) but
        is excluded from the pass_rate denominator and the duration stats.
        """
        case = self.cases["case-09"]
        self.assertEqual(case["runs_on_record"], 3)
        self.assertEqual(case["pass_rate"], 0.5)  # 1 pass / 2 graded, NOT /3
        self.assertEqual(case["last3"], ["pass", "infra", "fail"])
        self.assertEqual(case["durations"], {"min": 474, "med": 916, "max": 1359})
        self.assertEqual(
            case["ov_history"],
            [
                {"build_id": BUILD_101_TRUNCATED, "value": 0.25},
                {"build_id": BUILD_102_FULL, "value": 0.0},
            ],
        )

    def test_clean_case(self):
        case = _cases_by_name(collect.collect(from_dir=TESTDATA, repo_root=FAKE_REPO))["case-02"]
        self.assertEqual(case["domain"], "reliability")
        self.assertTrue(case["active"])
        self.assertEqual(case["runs_on_record"], 2)
        self.assertEqual(case["pass_rate"], 1.0)
        self.assertEqual(case["last3"], ["pass", "pass"])
        self.assertEqual(case["durations"], {"min": 167, "med": 172, "max": 177})
        self.assertEqual(
            case["ov_history"],
            [
                {"build_id": BUILD_102_INFRA, "value": 1.0},
                {"build_id": BUILD_102_FULL, "value": 1.0},
            ],
        )

    def test_retired_task_is_inactive_but_kept(self):
        """A case only historical runs mention stays on record, active: false
        (against the synthetic checkout, whose presubmit roster names case-02 and
        case-09 and whose nightly roster names case-26)."""
        case = _cases_by_name(collect.collect(from_dir=TESTDATA, repo_root=FAKE_REPO))["case-26"]
        self.assertFalse(case["active"])
        self.assertEqual(case["runs_on_record"], 1)

    def test_unknown_task_name_never_crashes(self):
        log = (
            "✓ Successfully leased project: kube-agents-evals-9\n"
            "Task task-renamed-long-ago Result: [PASSED] exact checks green; "
            "OutcomeValidity recorded: 1.0 (Duration: 10s)\n"
        )
        run = {"build_id": "1", "started": "x", "tasks": collect.parse_build_log(log)["tasks"]}
        (case,) = collect.build_cases([run])
        self.assertEqual(case["name"], "task-renamed-long-ago")
        self.assertEqual(case["domain"], "unknown")
        self.assertFalse(case["active"])
        # Hostile-looking names stay a lookup miss, not a path traversal.
        self.assertEqual(collect.task_domain("../../etc/passwd"), "unknown")

    def test_only_infra_on_record_means_no_pass_rate(self):
        log = (
            "Task some-case Result: [RESOURCE_PREPARATION_FAILED] "
            "Infrastructure setup/teardown or agent transport error (Duration: 41s)\n"
        )
        run = {"build_id": "1", "started": "x", "tasks": collect.parse_build_log(log)["tasks"]}
        (case,) = collect.build_cases([run])
        self.assertEqual(case["runs_on_record"], 1)
        self.assertIsNone(case["pass_rate"])
        self.assertEqual(case["durations"], {"min": None, "med": None, "max": None})
        self.assertEqual(case["ov_history"], [])


class TestLaneExcluded(unittest.TestCase):
    def test_the_inject_lanes_dropped_cases_are_named_once_each(self):
        log = (
            "running the matrix through the inject door (AGENT_TRANSPORT=inject, token from x)\n"
            "AGENT_TRANSPORT=inject: case-c leaves the matrix -- excluded on this lane; the reason is in inject-lane-exclusions.txt\n"
            "AGENT_TRANSPORT=inject: case-d leaves the matrix -- excluded on this lane; the reason is in inject-lane-exclusions.txt\n"
            "AGENT_TRANSPORT=inject: case-c leaves the matrix -- excluded on this lane; the reason is in inject-lane-exclusions.txt\n"
            "AGENT_TRANSPORT=inject: 2 task(s) remain in the matrix\n"
            "Task case-a Result: [PASSED] (Duration: 1s)\n"
            "  rep 1 report: AGENT_TRANSPORT=inject: case-e leaves the matrix -- excluded on this lane\n"
        )
        self.assertEqual(collect.parse_build_log(log)["lane_excluded"], ["case-c", "case-d"], "a report line is the agent's words, never the script's")


class TestResilience(unittest.TestCase):
    def test_garbage_log_parses_to_nothing(self):
        parsed = collect.parse_build_log("no eval here\n\x00\xff{]] Task Result:\n")
        self.assertEqual(parsed["lane_excluded"], [])
        self.assertEqual(parsed["tasks"], [])
        self.assertIsNone(parsed["project"])
        self.assertIsNone(parsed["eval_verdict"])

    def test_build_without_finished_json_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = pathlib.Path(tmp) / "123"
            build.mkdir()
            (build / "build-log.txt").write_text("Task a Result: [PASSED] (Duration: 1s)\n")
            self.assertEqual(collect.runs_from_dir(pathlib.Path(tmp)), [])

    def test_corrupt_finished_json_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = pathlib.Path(tmp) / "123"
            build.mkdir()
            (build / "finished.json").write_text("{not json")
            self.assertEqual(collect.runs_from_dir(pathlib.Path(tmp)), [])


# A stand-in gcloud for the incremental-scan tests: serves the fixture builds
# from a local tree laid out like the Prow bucket and appends every argv to a
# log file, so a test can assert exactly which objects a sweep paid for.
# Every call is `gcloud storage <verb> ...`; the group is checked and dropped
# before the log line, so the log and the matching below read `<verb> <url>`.
# FAKE_GCLOUD_SLEEP (optional JSON {argv substring: seconds}) delays a
# matching call, which is how a test stages a hung listing or reads that
# finish out of order.
_FAKE_GCLOUD = r"""#!/usr/bin/env python3
import json, os, pathlib, sys, time

root = pathlib.Path(os.environ["FAKE_GCLOUD_ROOT"])
if sys.argv[1] != "storage":
    sys.exit(2)
del sys.argv[1]
argv = " ".join(sys.argv[1:])
with open(os.environ["FAKE_GCLOUD_LOG"], "a") as fh:
    fh.write(argv + "\n")
for needle, seconds in json.loads(os.environ.get("FAKE_GCLOUD_SLEEP", "{}")).items():
    if needle in argv:
        time.sleep(seconds)
BUCKET = "gs://fake-prow/"

def local(url):
    return root / url[len(BUCKET):]

if sys.argv[1] == "ls":
    base = local(sys.argv[2].rstrip("*"))
    if os.environ.get("FAKE_GCLOUD_DENY") and os.environ["FAKE_GCLOUD_DENY"] in argv:
        print("ERROR: (gcloud.storage.ls) HTTPError 403: fake@fake.iam.gserviceaccount.com does not have storage.objects.list access to the Google Cloud Storage bucket.", file=sys.stderr)
        sys.exit(1)
    if not base.is_dir():
        # gcloud's wording for a prefix that exists but holds nothing.
        print("ERROR: (gcloud.storage.ls) One or more URLs matched no objects.", file=sys.stderr)
        sys.exit(1)
    for p in sorted(base.iterdir()):
        rel = BUCKET + p.relative_to(root).as_posix()
        print(rel + "/" if p.is_dir() else rel)
    sys.exit(0)
if sys.argv[1] == "cat":
    try:
        sys.stdout.write(local(sys.argv[2]).read_text())
    except OSError:
        # gcloud's wording for an absent object: the URL on its own line.
        print("ERROR: (gcloud.storage.cat) The following URLs matched no objects or files:\n" + sys.argv[2], file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
sys.exit(2)
"""

FAKE_BUCKET = "gs://fake-prow/"
FAKE_GLOB = FAKE_BUCKET + "pull/gke-labs_kube-agents/102/pull-kube-agents-smoke-test/*"
# Prow's per-job directory index for the fake bucket, laid out like the real
# one: <prefix>/<build_id>.txt holding the build directory's gs:// path.
FAKE_INDEX_PREFIX = FAKE_BUCKET + "pr-logs/directory/pull-kube-agents-smoke-test/"

# The RC job is a postsubmit, so its builds land under logs/ rather than
# pull-logs/. Same fake gcloud, different prefix.
RC_FAKE_GLOB = "gs://fake-prow/logs/post-kube-agents-eval-rc/*"


class _MergeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write_prior(self, data, name="prior.json") -> str:
        path = self.tmp / name
        path.write_text(json.dumps(data))
        return str(path)

    def fake_gcloud(self, builds, pr=102) -> tuple[str, pathlib.Path]:
        """A gcloud serving `builds` (fixture ids) plus the call log's path.

        Each build is placed under PR `pr`'s directory and gets an index
        pointer, so a test can discover it either by glob or by index; the
        pointer holds the directory path without a trailing slash, as Prow
        writes it. The index also carries a latest-build.txt.
        """
        root = self.tmp / "bucket"
        for build in builds:
            self.place_build(root, build, pr)
        index = root / FAKE_INDEX_PREFIX[len(FAKE_BUCKET):]
        index.mkdir(parents=True, exist_ok=True)
        (index / "latest-build.txt").write_text(max(builds, key=int) + "\n" if builds else "")
        return self._install_fake_gcloud(root)

    def fake_rc_gcloud(self, build_ids) -> tuple[str, pathlib.Path]:
        """The same, under the RC job's prefix, serving copies of the one
        RC fixture under whatever build ids the test needs."""
        root = self.tmp / "bucket"
        prefix = root / RC_FAKE_GLOB[len(FAKE_BUCKET):].rstrip("*")
        prefix.mkdir(parents=True, exist_ok=True)
        for build_id in build_ids:
            shutil.copytree(RC_TESTDATA / BUILD_RC_GREEN, prefix / build_id)
        return self._install_fake_gcloud(root)

    def _install_fake_gcloud(self, root) -> tuple[str, pathlib.Path]:
        """Write the fake gcloud over `root`; (gcloud path, call-log path)."""
        gcloud = self.tmp / "fake-gcloud"
        gcloud.write_text(_FAKE_GCLOUD)
        gcloud.chmod(gcloud.stat().st_mode | stat.S_IXUSR)
        log = self.tmp / "gcloud-calls.log"
        log.write_text("")
        os.environ["FAKE_GCLOUD_ROOT"] = str(root)
        os.environ["FAKE_GCLOUD_LOG"] = str(log)
        self.addCleanup(os.environ.pop, "FAKE_GCLOUD_ROOT", None)
        self.addCleanup(os.environ.pop, "FAKE_GCLOUD_LOG", None)
        self.addCleanup(os.environ.pop, "FAKE_GCLOUD_SLEEP", None)
        self.addCleanup(os.environ.pop, "FAKE_GCLOUD_DENY", None)
        return str(gcloud), log

    @staticmethod
    def build_url(build, pr=102) -> str:
        """The build directory's gs:// URL under PR `pr`, no trailing slash."""
        return f"{FAKE_BUCKET}pull/gke-labs_kube-agents/{pr}/pull-kube-agents-smoke-test/{build}"

    def place_build(self, root, build, pr=102) -> pathlib.Path:
        """Copy fixture `build` under PR `pr` and write its index pointer."""
        url = self.build_url(build, pr)
        dst = root / url[len(FAKE_BUCKET):]
        shutil.copytree(TESTDATA / build, dst)
        index = root / FAKE_INDEX_PREFIX[len(FAKE_BUCKET):]
        index.mkdir(parents=True, exist_ok=True)
        (index / f"{build}.txt").write_text(url + "\n")
        return dst

    @staticmethod
    def bucket_root() -> pathlib.Path:
        return pathlib.Path(os.environ["FAKE_GCLOUD_ROOT"])

    def prior_with(self, builds) -> str:
        """A prior data.json holding exactly the fixture `builds`."""
        with tempfile.TemporaryDirectory() as sub:
            for build in builds:
                shutil.copytree(TESTDATA / build, pathlib.Path(sub) / build)
            return self.write_prior(collect.collect(from_dir=pathlib.Path(sub)))

    @staticmethod
    def quiet_collect(**kwargs):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            data = collect.collect(**kwargs)
        return data, stderr.getvalue()


class TestMergeWithPrior(_MergeBase):
    """--merge-with on the three paths: usable, missing, corrupt."""

    def test_merge_dedupes_by_build_id_and_recomputes_cases(self):
        """Prior + a fully overlapping fresh sweep == one clean collect."""
        baseline = collect.collect(from_dir=TESTDATA)
        prior = self.write_prior(baseline)
        merged, _ = self.quiet_collect(from_dir=TESTDATA, merge_with=prior)
        self.assertEqual(merged["runs"], baseline["runs"])
        self.assertEqual(merged["cases"], baseline["cases"])
        self.assertEqual(merged["schema_version"], 1)

    def test_stale_after_s_is_written_only_when_asked(self):
        """The publisher owns the freshness contract; a plain collect stays
        silent so the renderer's default applies."""
        plain = collect.collect(from_dir=TESTDATA)
        self.assertNotIn("stale_after_s", plain)
        tuned = collect.collect(from_dir=TESTDATA, stale_after_s=2400)
        self.assertEqual(tuned["stale_after_s"], 2400)

    def test_fresh_parse_wins_over_a_stale_prior_copy(self):
        stale = collect.collect(from_dir=TESTDATA)
        for run in stale["runs"]:
            if run["build_id"] == BUILD_102_FULL:
                run["tasks"] = []  # plausible shape, wrong content
        prior = self.write_prior(stale)
        merged, _ = self.quiet_collect(from_dir=TESTDATA, merge_with=prior)
        by_id = {run["build_id"]: run for run in merged["runs"]}
        self.assertEqual(len(by_id[BUILD_102_FULL]["tasks"]), 14)

    def test_prior_only_runs_are_carried_over_and_aggregated(self):
        baseline = collect.collect(from_dir=TESTDATA)
        retired = {
            "build_id": "1000000000000000000",  # older than every fixture
            "pr": 900,
            "head_sha": "abc1234",
            "project": "kube-agents-evals-1",
            "started": "2025-08-02T00:00:00+00:00",
            "finished": "2025-08-02T01:00:00+00:00",
            "result": "SUCCESS",
            "duration_s": 100,
            "tasks": [
                {"name": "prior-only-case", "result": "pass", "duration_s": 10, "outcome_validity": 1.0}
            ],
        }
        prior = self.write_prior({**baseline, "runs": [retired] + baseline["runs"]})
        merged, _ = self.quiet_collect(from_dir=TESTDATA, merge_with=prior)
        self.assertEqual(len(merged["runs"]), 4)
        # Oldest first, so the carried-over run leads.
        self.assertEqual(merged["runs"][0]["build_id"], retired["build_id"])
        case = _cases_by_name(merged)["prior-only-case"]
        self.assertEqual(case["pass_rate"], 1.0)
        self.assertEqual(case["domain"], "unknown")

    def test_missing_prior_degrades_to_a_bounded_fresh_sweep(self):
        merged, stderr = self.quiet_collect(
            from_dir=TESTDATA, merge_with=str(self.tmp / "never-written.json")
        )
        self.assertEqual(len(merged["runs"]), 3)
        self.assertIn("treating as a first run", stderr)
        self.assertIn(f"last {collect.DEGRADED_SINCE_DAYS:g} days", stderr)

    def test_corrupt_priors_are_discarded_never_fatal(self):
        corrupt = {
            "truncated download": '{"schema_version": 1, "runs": [{"bui',
            "wrong schema": json.dumps({"schema_version": 2, "runs": []}),
            "runs not a list": json.dumps({"schema_version": 1, "runs": {}}),
            "task missing a field the aggregation indexes": json.dumps(
                {
                    "schema_version": 1,
                    "runs": [
                        {"build_id": "5", "tasks": [{"name": "x", "result": "pass"}]}
                    ],
                }
            ),
        }
        for label, text in corrupt.items():
            with self.subTest(label):
                path = self.tmp / "bad.json"
                path.write_text(text)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertIsNone(collect.load_prior_runs(str(path)))
                self.assertIn("warning: --merge-with", stderr.getvalue())

    def test_newest_build_id_ignores_non_numeric_ids(self):
        self.assertIsNone(collect.newest_build_id([]))
        self.assertIsNone(collect.newest_build_id([{"build_id": "local-abc"}]))
        self.assertEqual(
            collect.newest_build_id(
                [{"build_id": "9"}, {"build_id": "10"}, {"build_id": "weird"}]
            ),
            10,
        )

    def test_merge_with_alone_recomputes_without_any_source(self):
        prior = self.write_prior(collect.collect(from_dir=TESTDATA))
        out = self.tmp / "out.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = collect.main(["--merge-with", prior, "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out.read_text())["runs"]), 3)


class TestIncrementalGcsScan(_MergeBase):
    """The watermark and --since-days must actually save the gcloud storage reads."""

    def test_scan_skips_every_build_at_or_below_the_watermark(self):
        gcloud, log = self.fake_gcloud(
            [BUILD_101_TRUNCATED, BUILD_102_INFRA, BUILD_102_FULL]
        )
        with tempfile.TemporaryDirectory() as sub:
            for build in (BUILD_101_TRUNCATED, BUILD_102_INFRA):
                shutil.copytree(TESTDATA / build, pathlib.Path(sub) / build)
            prior = self.write_prior(collect.collect(from_dir=pathlib.Path(sub)))
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud
        )
        self.assertEqual(
            [run["build_id"] for run in merged["runs"]],
            [BUILD_101_TRUNCATED, BUILD_102_INFRA, BUILD_102_FULL],
        )
        calls = log.read_text()
        # One listing, then reads for the ONE new build only.
        self.assertIn(f"cat gs://fake-prow/pull/gke-labs_kube-agents/102/pull-kube-agents-smoke-test/{BUILD_102_FULL}/finished.json", calls)
        self.assertNotIn(BUILD_101_TRUNCATED + "/finished.json", calls)
        self.assertNotIn(BUILD_102_INFRA + "/finished.json", calls)
        self.assertIn("merged 2 prior runs with 1 newly collected", stderr)

    def test_since_days_stops_after_the_started_probe(self):
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        merged, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB], since_days=1, gcloud=gcloud
        )
        self.assertEqual(merged["runs"], [])
        calls = log.read_text()
        self.assertIn("started.json", calls)  # the probe was paid...
        self.assertNotIn("build-log.txt", calls)  # ...the expensive reads were not
        self.assertNotIn("finished.json", calls)

    def test_since_days_keeps_recent_builds_without_a_second_started_read(self):
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        merged, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB], since_days=365 * 100, gcloud=gcloud
        )
        self.assertEqual(len(merged["runs"]), 1)
        calls = [c for c in log.read_text().splitlines() if "started.json" in c]
        self.assertEqual(len(calls), 1)  # probe cached, not re-fetched by build_run

    def test_in_flight_build_below_the_watermark_is_retried_via_pending(self):
        """Prow ids are monotonic by START: a long build can finish after a
        shorter, newer one is already on record. The watermark alone would
        skip it forever; the prior's pending_builds punches it through."""
        gcloud, log = self.fake_gcloud(
            [BUILD_101_TRUNCATED, BUILD_102_INFRA, BUILD_102_FULL]
        )
        with tempfile.TemporaryDirectory() as sub:
            shutil.copytree(TESTDATA / BUILD_102_FULL, pathlib.Path(sub) / BUILD_102_FULL)
            prior_data = collect.collect(from_dir=pathlib.Path(sub))
        # INFRA (a lower id than FULL) was in flight when FULL got recorded.
        prior_data["pending_builds"] = [
            {
                "build_id": BUILD_102_INFRA,
                "first_seen": datetime.now(timezone.utc).isoformat(),
            }
        ]
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud
        )
        self.assertEqual(
            [run["build_id"] for run in merged["runs"]],
            [BUILD_102_INFRA, BUILD_102_FULL],
        )
        self.assertNotIn("pending_builds", merged)  # recorded -> off the list
        self.assertIn("retrying 1 pending", stderr)
        calls = log.read_text()
        self.assertIn(BUILD_102_INFRA + "/finished.json", calls)
        # A build below the watermark and NOT pending still costs zero reads.
        self.assertNotIn(BUILD_101_TRUNCATED + "/finished.json", calls)
        self.assertNotIn(BUILD_101_TRUNCATED + "/started.json", calls)

    def test_unfinished_build_lands_on_pending_and_keeps_first_seen(self):
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        bucket_build = (
            pathlib.Path(os.environ["FAKE_GCLOUD_ROOT"])
            / FAKE_GLOB[len("gs://fake-prow/"):].rstrip("*")
            / BUILD_102_FULL
        )
        (bucket_build / "finished.json").unlink()  # still in flight
        first_sweep = datetime(2025, 9, 2, 12, 0, tzinfo=timezone.utc)
        first, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB], gcloud=gcloud, now=first_sweep
        )
        self.assertEqual(first["runs"], [])
        self.assertEqual(
            first["pending_builds"],
            [{"build_id": BUILD_102_FULL, "first_seen": first_sweep.isoformat()}],
        )
        # An hour later it is STILL unfinished: the entry is carried with its
        # original first_seen, so the retry clock runs from the first sighting.
        prior = self.write_prior(first)
        second, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB],
            merge_with=prior,
            gcloud=gcloud,
            now=first_sweep + timedelta(hours=1),
        )
        self.assertEqual(
            second["pending_builds"],
            [{"build_id": BUILD_102_FULL, "first_seen": first_sweep.isoformat()}],
        )
        # Another hour on, finished.json has landed: recorded, list emptied.
        shutil.copy(
            TESTDATA / BUILD_102_FULL / "finished.json",
            bucket_build / "finished.json",
        )
        prior = self.write_prior(second)
        third, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB],
            merge_with=prior,
            gcloud=gcloud,
            now=first_sweep + timedelta(hours=2),
        )
        self.assertEqual(
            [run["build_id"] for run in third["runs"]], [BUILD_102_FULL]
        )
        self.assertNotIn("pending_builds", third)

    def test_expired_pending_entry_is_dropped_without_paying_a_read(self):
        gcloud, log = self.fake_gcloud([BUILD_102_INFRA, BUILD_102_FULL])
        with tempfile.TemporaryDirectory() as sub:
            shutil.copytree(TESTDATA / BUILD_102_FULL, pathlib.Path(sub) / BUILD_102_FULL)
            prior_data = collect.collect(from_dir=pathlib.Path(sub))
        now = datetime(2025, 9, 2, 12, 0, tzinfo=timezone.utc)
        prior_data["pending_builds"] = [
            {
                "build_id": BUILD_102_INFRA,
                "first_seen": (
                    now - timedelta(days=collect.PENDING_RETRY_DAYS, hours=1)
                ).isoformat(),
            }
        ]
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, now=now
        )
        self.assertEqual(
            [run["build_id"] for run in merged["runs"]], [BUILD_102_FULL]
        )
        self.assertNotIn("pending_builds", merged)
        self.assertIn("giving up", stderr)
        self.assertNotIn(BUILD_102_INFRA + "/", log.read_text())  # zero reads

    def test_malformed_pending_builds_is_ignored_but_runs_are_kept(self):
        prior_data = collect.collect(from_dir=TESTDATA)
        for label, bad in {
            "not a list": {"oops": 1},
            "entry missing first_seen": [{"build_id": "123"}],
            "non-numeric id": [{"build_id": "abc", "first_seen": "2025-09-02"}],
        }.items():
            with self.subTest(label):
                prior = self.write_prior({**prior_data, "pending_builds": bad})
                merged, stderr = self.quiet_collect(
                    from_dir=TESTDATA, merge_with=prior
                )
                self.assertEqual(len(merged["runs"]), 3)
                self.assertIn("pending_builds is malformed", stderr)
                self.assertNotIn("pending_builds", merged)

    def test_gs_prior_url_is_read_through_gcloud_storage(self):
        gcloud, _ = self.fake_gcloud([])
        prior_data = collect.collect(from_dir=TESTDATA)
        local = pathlib.Path(os.environ["FAKE_GCLOUD_ROOT"]) / "dash" / "data.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(json.dumps(prior_data))
        runs = collect.load_prior_runs("gs://fake-prow/dash/data.json", gcloud=gcloud)
        self.assertEqual([r["build_id"] for r in runs], [r["build_id"] for r in prior_data["runs"]])


# The refresh workflow's publish gate, read from .github/workflows/
# ci-health.yml rather than copied, so the tests below pin that a failed
# index listing or pointer read trips the grep the workflow actually runs.
# The workflow pipes collect.log through a `grep -v` that drops the
# release-candidate lane's lines before this pattern sees it; index warnings
# name the presubmit job, so that filter never hides them.
_WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci-health.yml"
_REFUSAL_GREP = re.search(
    r'work/collect\.log \\\n\s*\| grep -Eq "([^"]+)"', _WORKFLOW.read_text()
)
assert _REFUSAL_GREP, f"{_WORKFLOW} no longer greps collect.log; update this test's gate"
WORKFLOW_REFUSAL = re.compile(_REFUSAL_GREP.group(1))


class TestIndexDiscovery(_MergeBase):
    """Incremental discovery through Prow's per-job directory index.

    With a watermark the collector must list the index prefix instead of the
    whole-archive glob (which no longer fits the per-call timeout), read only
    the pointers above the watermark, and follow each pointer to wherever
    the build lives. The fallbacks and the refusal semantics are pinned too:
    no watermark means the glob, a failed listing means the workflow's
    refusal line and nothing new.
    """

    ALL = (BUILD_101_TRUNCATED, BUILD_102_INFRA, BUILD_102_FULL)

    def test_index_is_listed_instead_of_the_glob_and_only_new_pointers_are_read(self):
        gcloud, log = self.fake_gcloud(self.ALL)
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX
        )
        self.assertEqual([run["build_id"] for run in merged["runs"]], list(self.ALL))
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_INDEX_PREFIX}"])
        pointers = [c for c in calls if c.startswith(f"cat {FAKE_INDEX_PREFIX}")]
        self.assertEqual(pointers, [f"cat {FAKE_INDEX_PREFIX}{BUILD_102_FULL}.txt"])
        self.assertNotIn("latest-build.txt", "\n".join(calls))
        # The one new build was read through the path its pointer named.
        self.assertIn(f"cat {self.build_url(BUILD_102_FULL)}/finished.json", calls)
        self.assertNotIn(BUILD_102_INFRA + "/finished.json", "\n".join(calls))
        self.assertIn("merged 2 prior runs with 1 newly collected", stderr)
        self.assertIn("via the directory index", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_index_build_ids_skip_latest_build_and_junk(self):
        listing = (
            f"{FAKE_INDEX_PREFIX}latest-build.txt\n"
            f"{FAKE_INDEX_PREFIX}200.txt\n"
            f"{FAKE_INDEX_PREFIX}100.txt\n"
            f"{FAKE_INDEX_PREFIX}notes.md\n"
            f"{FAKE_INDEX_PREFIX}subdir/\n"
            "\n"
        )
        self.assertEqual(collect._index_build_ids(listing), ["200", "100"])

    def test_pointer_to_a_build_under_another_pr_is_followed(self):
        """The glob names one PR; the index names every build the job ran.
        A pointer into a different PR's directory is read where it points,
        and that path is the PR hint when started.json carries none."""
        gcloud, log = self.fake_gcloud([BUILD_102_INFRA])
        other = self.place_build(self.bucket_root(), BUILD_102_FULL, pr=1234)
        started = json.loads((other / "started.json").read_text())
        del started["pull"]
        (other / "started.json").write_text(json.dumps(started))
        prior = self.prior_with([BUILD_102_INFRA])
        merged, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX
        )
        by_id = {run["build_id"]: run for run in merged["runs"]}
        self.assertEqual(by_id[BUILD_102_FULL]["pr"], 1234)
        self.assertEqual(len(by_id[BUILD_102_FULL]["tasks"]), 14)
        self.assertIn(f"cat {self.build_url(BUILD_102_FULL, 1234)}/build-log.txt", log.read_text())

    def test_pending_build_below_the_watermark_is_reread_through_the_index(self):
        gcloud, log = self.fake_gcloud(self.ALL)
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_FULL])).read_text())
        prior_data["pending_builds"] = [
            {"build_id": BUILD_102_INFRA, "first_seen": datetime.now(timezone.utc).isoformat()}
        ]
        prior = self.write_prior(prior_data)
        merged, _ = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX
        )
        self.assertEqual(
            [run["build_id"] for run in merged["runs"]], [BUILD_102_INFRA, BUILD_102_FULL]
        )
        self.assertNotIn("pending_builds", merged)
        calls = log.read_text()
        self.assertIn(f"{FAKE_INDEX_PREFIX}{BUILD_102_INFRA}.txt", calls)
        self.assertNotIn(f"{FAKE_INDEX_PREFIX}{BUILD_101_TRUNCATED}.txt", calls)  # zero reads

    def test_unfinished_build_found_through_the_index_lands_on_pending(self):
        gcloud, _ = self.fake_gcloud(self.ALL)
        (self.bucket_root() / self.build_url(BUILD_102_FULL)[len(FAKE_BUCKET):] / "finished.json").unlink()
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        now = datetime(2025, 9, 11, 12, 0, tzinfo=timezone.utc)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud,
            index_prefix=FAKE_INDEX_PREFIX, now=now,
        )
        self.assertEqual(len(merged["runs"]), 2)
        self.assertEqual(
            merged["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat()}]
        )
        # An in-flight build is the ordinary case, not a stall: publishable.
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_listing_timeout_or_failure_trips_the_refusal_line_and_adds_nothing(self):
        gcloud, log = self.fake_gcloud(self.ALL)
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        stages = {
            "timed out": {"FAKE_GCLOUD_SLEEP": json.dumps({f"ls {FAKE_INDEX_PREFIX}": 3})},
            # A denied listing (the grant gone), not an empty prefix: with a
            # watermark an index that matched no objects is a note now (the
            # lanes moved buckets), and its own test covers that.
            "failed": {"FAKE_GCLOUD_DENY": FAKE_INDEX_PREFIX},
        }
        original_timeout = collect.GCLOUD_TIMEOUT_S
        self.addCleanup(setattr, collect, "GCLOUD_TIMEOUT_S", original_timeout)
        for label, env in stages.items():
            with self.subTest(label):
                collect.GCLOUD_TIMEOUT_S = 1
                saved = {k: os.environ.get(k) for k in env}
                os.environ.update(env)
                try:
                    log.write_text("")
                    merged, stderr = self.quiet_collect(
                        pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud,
                        index_prefix=FAKE_INDEX_PREFIX,
                    )
                finally:
                    for k, v in saved.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
                # Nothing new, the prior carried over, and the exact line the
                # workflow greps for -- so this document is never published.
                self.assertEqual(len(merged["runs"]), 2)
                self.assertRegex(stderr, WORKFLOW_REFUSAL)
                self.assertIn("merged 2 prior runs with 0 newly collected", stderr)
                self.assertNotIn("cat ", log.read_text())  # no reads without a listing
                self.assertNotIn(f"ls {FAKE_GLOB}", log.read_text())  # and no glob fallback

    def test_unreadable_pointer_trips_the_refusal_line_and_defers_the_build(self):
        """One pointer read hangs past the per-call timeout (a mode-bit trick
        would not survive running as root); the other builds still read."""
        gcloud, _ = self.fake_gcloud(self.ALL)
        os.environ["FAKE_GCLOUD_SLEEP"] = json.dumps(
            {f"cat {FAKE_INDEX_PREFIX}{BUILD_102_FULL}.txt": 3}
        )
        self.addCleanup(setattr, collect, "GCLOUD_TIMEOUT_S", collect.GCLOUD_TIMEOUT_S)
        collect.GCLOUD_TIMEOUT_S = 1
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        now = datetime(2025, 9, 11, 12, 0, tzinfo=timezone.utc)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud,
            index_prefix=FAKE_INDEX_PREFIX, now=now,
        )
        self.assertEqual(len(merged["runs"]), 2)
        self.assertRegex(stderr, WORKFLOW_REFUSAL)
        self.assertEqual(
            merged["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat()}]
        )

    def test_pointer_without_a_gs_path_is_skipped_with_a_plain_warning(self):
        gcloud, _ = self.fake_gcloud(self.ALL)
        pointer = self.bucket_root() / FAKE_INDEX_PREFIX[len(FAKE_BUCKET):] / f"{BUILD_102_FULL}.txt"
        pointer.write_text("http://not-a-bucket/somewhere\n")
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX
        )
        self.assertEqual(len(merged["runs"]), 2)
        self.assertNotIn("pending_builds", merged)
        self.assertIn("does not hold a gs:// path", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))  # not a stall: no refusal

    def test_without_a_watermark_the_glob_is_listed_not_the_index(self):
        """The cold sweep: no prior (or a prior with no numeric watermark)
        still discovers through --pr-glob, index or no index."""
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        # A prior with no watermark bounds the sweep to DEGRADED_SINCE_DAYS,
        # so `now` is pinned near the fixture: on the wall clock the build
        # (started 2025-08-28) aged out of that bound on 2025-09-11.
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        for label, kwargs in {
            "no prior": {},
            "prior without a watermark": {
                "merge_with": self.write_prior({"schema_version": 1, "runs": []})
            },
        }.items():
            with self.subTest(label):
                log.write_text("")
                # Pinned: the fixture build finished 2025-08-28 and the
                # default --since-days window would age it out.
                merged, _ = self.quiet_collect(
                    pr_globs=[FAKE_GLOB], gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX, now=now, **kwargs
                )
                self.assertEqual([run["build_id"] for run in merged["runs"]], [BUILD_102_FULL])
                # A Deck-readable bucket: no gcs_base, the Spyglass link stays.
                self.assertNotIn("gcs_base", merged["runs"][0])
                listings = [c for c in log.read_text().splitlines() if c.startswith("ls ")]
                self.assertEqual(listings, [f"ls {FAKE_GLOB}"])

    def test_a_presubmit_index_that_matched_no_objects_is_a_note_with_a_watermark(self):
        """The lanes moved buckets: until the first run lands in the new one
        its directory index exists and holds nothing, and the old index
        may be purged later. With a watermark that is nothing new, a note,
        never the `warning: gcloud storage ls failed` the refresh workflow
        refuses to publish on (the GitLab lane's rule, applied here)."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        prior = self.prior_with([BUILD_102_FULL])
        old_glob = FAKE_BUCKET + "pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test/*"
        new_glob = FAKE_BUCKET + "pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test-moved/*"
        merged, err = self.quiet_collect(pr_globs=[new_glob, old_glob], gcloud=gcloud, merge_with=prior)
        self.assertEqual([run["build_id"] for run in merged["runs"]], [BUILD_102_FULL])
        self.assertIn("note: directory index " + FAKE_BUCKET + "pr-logs/directory/pull-kube-agents-smoke-test-moved/ did not list", err)
        self.assertNotIn("warning: gcloud storage ls failed", err)

    def test_only_a_run_in_a_bucket_deck_cannot_read_records_its_location(self):
        """gcs_base turns a build's links into Console links, which need a
        sign-in; a run in a bucket Spyglass still renders must not get it."""
        self.assertTrue(collect.records_location("gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/1/pull-kube-agents-smoke-test/2/"))
        self.assertTrue(collect.records_location("gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly/2/"), "the nightly's bucket is private too")
        self.assertFalse(collect.records_location("gs://kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/1/pull-kube-agents-smoke-test/2/"))
        self.assertFalse(collect.records_location(FAKE_BUCKET + "pr-logs/pull/gke-labs_kube-agents/1/pull-kube-agents-smoke-test/2/"))
        self.assertFalse(collect.records_location("/tmp/not-a-bucket/2/"))

    def test_an_absent_object_is_read_once_and_a_failed_read_twice(self):
        """The grading artifact is absent on every build from before it
        existed and on every build that died before grading; its retry must
        not pay a second process for a definitive 404, while a read that
        failed for another reason keeps its real second attempt."""
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        base = FAKE_BUCKET + f"pull/gke-labs_kube-agents/102/pull-kube-agents-smoke-test/{BUILD_102_FULL}/"
        reader = collect._gcs_reader(base, gcloud)
        self.assertIsNone(collect.read_retrying(reader, collect.EVAL_GRADING_FILE))
        calls = [c for c in log.read_text().splitlines() if c.startswith("cat ") and c.endswith(collect.EVAL_GRADING_FILE)]
        self.assertEqual(len(calls), 1, "a 404 is cached; the second attempt spawns nothing")
        # A gcloud that fails for any other reason (a 403 here) is retried.
        failing = pathlib.Path(self.tmp) / "gcloud-denied"
        failing.write_text('#!/bin/sh\necho "$@" >> "$0.log"\necho "ERROR: (gcloud.storage.cat) HTTPError 403: no storage.objects.get access" >&2\nexit 1\n')
        failing.chmod(0o755)
        self.assertIsNone(collect.read_retrying(collect._gcs_reader(base, str(failing)), "build-log.txt"))
        self.assertEqual(len(pathlib.Path(str(failing) + ".log").read_text().splitlines()), 2, "a denial is not cached; the retry is real")

    def test_a_cold_sweep_glob_that_matched_no_objects_is_a_note_too(self):
        """The hand seed and the in-job publish take the cold path; an empty
        glob under the new bucket must be the same note there, not the
        warning the refresh workflow refuses to publish on."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        empty_glob = FAKE_BUCKET + "pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test-moved/*"
        merged, err = self.quiet_collect(pr_globs=[empty_glob, FAKE_GLOB], gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX, now=now)
        self.assertEqual([run["build_id"] for run in merged["runs"]], [BUILD_102_FULL])
        self.assertIn(f"note: glob {empty_glob} did not list", err)
        self.assertNotIn("warning: gcloud storage ls failed", err)

    def test_merge_with_alone_still_touches_no_bucket(self):
        """--merge-with without --pr-glob recomputes; the index is how a
        glob scan discovers builds, not a scan of its own."""
        gcloud, log = self.fake_gcloud(self.ALL)
        prior = self.prior_with([BUILD_101_TRUNCATED])
        merged, _ = self.quiet_collect(merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX)
        self.assertEqual(len(merged["runs"]), 1)
        self.assertEqual(log.read_text(), "")

    def test_reads_come_back_in_build_id_order_whatever_finishes_first(self):
        """Eight concurrent readers; the oldest build is made the slowest so
        completion order is the reverse of id order, and runs[] must still
        come out ascending -- two collects over one archive write the same
        document."""
        gcloud, _ = self.fake_gcloud(self.ALL)
        os.environ["FAKE_GCLOUD_SLEEP"] = json.dumps(
            {BUILD_101_TRUNCATED + "/": 0.4, BUILD_102_INFRA + "/": 0.2}
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            runs = collect.runs_from_index(FAKE_INDEX_PREFIX, gcloud=gcloud)
        self.assertEqual([run["build_id"] for run in runs], list(self.ALL))

    def test_cli_flag_reaches_the_scan_and_an_empty_value_disables_it(self):
        gcloud, log = self.fake_gcloud(self.ALL)
        prior = self.prior_with([BUILD_101_TRUNCATED, BUILD_102_INFRA])
        out = self.tmp / "out.json"
        common = ["--pr-glob", FAKE_GLOB, "--merge-with", prior, "--gcloud", gcloud, "--gh", "", "--out", str(out)]
        for label, extra, expected_listing in (
            ("index", ["--index-prefix", FAKE_INDEX_PREFIX], f"ls {FAKE_INDEX_PREFIX}"),
            ("disabled", ["--index-prefix", ""], f"ls {FAKE_GLOB}"),
        ):
            with self.subTest(label):
                log.write_text("")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(collect.main([*common, *extra]), 0)
                self.assertEqual(len(json.loads(out.read_text())["runs"]), 3)
                listings = [c for c in log.read_text().splitlines() if c.startswith("ls ")]
                self.assertEqual(listings, [expected_listing])

    def test_default_index_is_derived_from_the_globs_bucket_and_job(self):
        """The refresh workflow's PR_GLOB (ci-health.yml) resolves to the
        smoke-test job's index without any flag; an explicit prefix wins; an
        empty string, or a glob of another shape, means no index."""
        workflow_glob = (
            "gs://kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test/*"
        )
        self.assertEqual(
            collect.discovery_index(workflow_glob, None),
            "gs://kube-agents-prow/pr-logs/directory/pull-kube-agents-smoke-test/",
        )
        self.assertEqual(
            collect.discovery_index("gs://other/pr-logs/pull/o_r/1234/some-job/*", None),
            "gs://other/pr-logs/directory/some-job/",
        )
        self.assertEqual(collect.discovery_index(workflow_glob, "gs://x/idx"), "gs://x/idx/")
        self.assertIsNone(collect.discovery_index(workflow_glob, ""))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(collect.discovery_index(FAKE_GLOB, None))  # no pr-logs/, no job


# The nightly periodic's archive on the fake bucket, laid out as Prow lays out
# a periodic: gs://<bucket>/logs/<job>/<build_id>/ plus latest-build.txt, no
# pointer objects. The job name is deliberately not the live default, so a
# test can tell a derived job from a hardcoded one.
FAKE_NIGHTLY_JOB = "ci-fake-eval-nightly"
FAKE_NIGHTLY_PREFIX = f"{FAKE_BUCKET}logs/{FAKE_NIGHTLY_JOB}/"
# The writers periodic of a night split across two jobs, under its live job
# name: nightly.py tells the parts apart by that name.
FAKE_WRITERS_PREFIX = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_WRITERS_JOB}/"
# The periodic that runs the main part's second half, under its live job name.
FAKE_MAIN_B_PREFIX = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_B_JOB}/"
FAKE_MAIN_C_PREFIX = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_C_JOB}/"
FAKE_WRITERS_B_PREFIX = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_WRITERS_B_JOB}/"
FAKE_WRITERS_C_PREFIX = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_WRITERS_C_JOB}/"


class TestNightlySource(_MergeBase):
    """The nightly periodic beside the presubmit: same parser, its own tier,
    no pull request, its own watermark, and never the refusal line."""

    def place_nightly_build(self, build, periodic=FAKE_NIGHTLY_PREFIX) -> pathlib.Path:
        """Copy fixture `build` under the periodic's prefix (one directory per
        build, as Prow archives a periodic) and refresh latest-build.txt."""
        root = self.bucket_root()
        prefix = root / periodic[len(FAKE_BUCKET):]
        prefix.mkdir(parents=True, exist_ok=True)
        dst = prefix / build
        shutil.copytree(TESTDATA / build, dst)
        (prefix / "latest-build.txt").write_text(max(p.name for p in prefix.iterdir() if p.is_dir()) + "\n")
        return dst

    def test_nightly_builds_parse_with_tier_job_and_no_pr(self):
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_FULL)
        data, stderr = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, gcloud=gcloud)
        (run,) = data["runs"]
        self.assertEqual(run["build_id"], BUILD_102_FULL)
        self.assertEqual(run["tier"], "nightly")
        self.assertEqual(run["job"], FAKE_NIGHTLY_JOB, "derived from the prefix, not hardcoded")
        # Spyglass's page for the directory the listing named, so the report
        # links follow the bucket rather than one the renderer assumes.
        self.assertEqual(run["log_url"], f"https://oss.gprow.dev/view/gs/fake-prow/logs/{FAKE_NIGHTLY_JOB}/{BUILD_102_FULL}")
        # The fixture's started.json says pull 102; a periodic runs main
        # and its run is nobody's pull request whatever the metadata says.
        self.assertIsNone(run["pr"])
        # The same parser as the presubmit: every task, the verdict duration.
        self.assertEqual(len(run["tasks"]), 14)
        self.assertEqual(run["duration_s"], 4105)
        self.assertEqual(run["head_sha"], "0303030")
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}"])
        self.assertNotIn("latest-build.txt", "\n".join(calls))
        self.assertIn(f"nightly prefix {FAKE_NIGHTLY_PREFIX}: 1 build(s) to read", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_nightly_job_flag_overrides_the_derived_name(self):
        gcloud, _ = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_FULL)
        data, _ = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_job="renamed-job", gcloud=gcloud)
        self.assertEqual(data["runs"][0]["job"], "renamed-job")

    def test_presubmit_runs_carry_their_job_from_the_build_path(self):
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        data, _ = self.quiet_collect(pr_globs=[FAKE_GLOB], gcloud=gcloud)
        (run,) = data["runs"]
        self.assertEqual((run["tier"], run["job"], run["pr"]), ("presubmit", "pull-kube-agents-smoke-test", 102))
        self.assertNotIn("log_url", run, "the nightly's field; the pages build a presubmit's link themselves")

    def test_each_source_resumes_above_its_own_watermark(self):
        """Prow build ids are one global sequence, so the newest presubmit
        id is usually ABOVE every nightly id on record and vice versa. A
        shared watermark would skip whichever source is behind."""
        gcloud, log = self.fake_gcloud([BUILD_102_INFRA])  # presubmit: the middle id
        self.place_nightly_build(BUILD_101_TRUNCATED)  # nightly: the lowest id
        # Prior: the presubmit's HIGHEST id recorded (so the presubmit
        # candidate is genuinely old and must be skipped), and one old
        # nightly run with a tiny id. Under a shared watermark -- the
        # newest id on record -- the nightly candidate would be skipped
        # forever; above the nightly's own watermark it is new.
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_FULL])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=prior, gcloud=gcloud,
            index_prefix=FAKE_INDEX_PREFIX,
        )
        by_id = {run["build_id"]: run for run in merged["runs"]}
        self.assertEqual(by_id[BUILD_101_TRUNCATED]["tier"], "nightly", "below the presubmit watermark, above the nightly's own")
        self.assertNotIn(BUILD_102_INFRA, by_id, "below the presubmit's own watermark and not pending: skipped, zero reads")
        self.assertNotIn(BUILD_102_INFRA + "/", log.read_text())
        self.assertEqual(sorted(by_id), sorted([BUILD_101_TRUNCATED, BUILD_102_FULL, "1"]))
        self.assertIn(f"GCS scan resumed above build {BUILD_102_FULL}", stderr)
        self.assertIn("nightly scan resumed above build 1, 1 new", stderr)

    def test_the_presubmit_watermark_ignores_nightly_ids(self):
        gcloud, log = self.fake_gcloud([BUILD_102_INFRA, BUILD_102_FULL])
        # Prior: presubmit INFRA on record, plus a nightly run whose id is
        # above FULL. FULL must still be read through the presubmit index.
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id=str(int(BUILD_102_FULL) + 1), tier="nightly", pr=None))
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX
        )
        self.assertIn(BUILD_102_FULL, {run["build_id"] for run in merged["runs"]})
        self.assertIn(f"GCS scan resumed above build {BUILD_102_INFRA}", stderr)
        self.assertNotIn(f"cat {FAKE_INDEX_PREFIX}{BUILD_102_INFRA}.txt", log.read_text())

    def test_a_prefix_that_does_not_list_is_a_note_never_the_refusal_line(self):
        """Until oss-test-infra's periodic runs, the prefix does not exist;
        the gate's dashboard must keep publishing meanwhile."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        prior = self.prior_with([BUILD_102_INFRA])
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=prior, gcloud=gcloud,
            index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertEqual([run["build_id"] for run in merged["runs"]], [BUILD_102_INFRA, BUILD_102_FULL])
        self.assertIn(f"note: nightly prefix {FAKE_NIGHTLY_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertIn("nightly scan resumed above build None, 0 new", stderr)

    def test_a_known_prefix_that_stops_listing_is_the_refusal_line(self):
        """Once a night is on record, a prefix that fails to list is a stall,
        not an absent job: republishing would freeze the nightly record."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        os.environ["FAKE_GCLOUD_DENY"] = FAKE_NIGHTLY_PREFIX
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=self.write_prior(prior_data),
            gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertEqual(len(merged["runs"]), 3, "the presubmit side still collected")
        self.assertRegex(stderr, WORKFLOW_REFUSAL)
        self.assertIn(f"warning: gcloud storage ls failed for {FAKE_NIGHTLY_PREFIX}", stderr)

    def test_a_known_prefix_that_times_out_is_the_refusal_line(self):
        """A hung listing says nothing about objects; with a night on record
        it is the refusal line, as any hung gcloud call is."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        self.place_nightly_build(BUILD_102_FULL)
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        self.addCleanup(setattr, collect, "GCLOUD_TIMEOUT_S", collect.GCLOUD_TIMEOUT_S)
        collect.GCLOUD_TIMEOUT_S = 1
        os.environ["FAKE_GCLOUD_SLEEP"] = json.dumps({f"ls {FAKE_NIGHTLY_PREFIX}": 3})
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=self.write_prior(prior_data),
            gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertEqual(len(merged["runs"]), 3, "the presubmit side still collected")
        self.assertRegex(stderr, WORKFLOW_REFUSAL)

    def test_a_prior_pending_night_without_a_link_keeps_its_tier_and_gets_none(self):
        """An entry the collector wrote before `log_url` existed rides the
        retry list with its tier and no link; the Nightly page then links it
        under the legacy bucket, which is where such a build is."""
        gcloud, _ = self.fake_gcloud([])
        now = datetime(2025, 9, 11, 12, 0, tzinfo=timezone.utc)
        prior = self.write_prior({
            "schema_version": 1, "generated_at": now.isoformat(), "source": "logs", "runs": [], "cases": [],
            "pending_builds": [{"build_id": "2099649477534027776", "first_seen": now.isoformat(), "tier": "nightly"}],
        })
        merged, _ = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=prior, gcloud=gcloud, now=now + timedelta(minutes=15))
        self.assertEqual(merged["pending_builds"], [{"build_id": "2099649477534027776", "first_seen": now.isoformat(), "tier": "nightly"}])

    def test_a_known_but_empty_prefix_is_a_note_the_night_the_bucket_moves(self):
        """The nightly's logs moved buckets on 2026-09-15 with one night on
        record from the old one; until the first night lands in the new
        prefix, `gcloud storage ls` says it matched no objects. That is not the
        bucket or the grant failing, and the gate's dashboard must keep
        publishing through the day."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=self.write_prior(prior_data),
            gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertEqual(len(merged["runs"]), 3, "the old night stays on record")
        self.assertIn(f"note: nightly prefix {FAKE_NIGHTLY_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_an_unfinished_nightly_build_rides_pending_with_its_tier(self):
        """The retry list is shared, so the entry says which source listed
        the build: the Grid's running columns are the presubmit's, and a
        night in flight for hours must not draw one every morning."""
        gcloud, _ = self.fake_gcloud([])
        built = self.place_nightly_build(BUILD_102_FULL)
        (built / "finished.json").unlink()
        now = datetime(2025, 9, 11, 12, 0, tzinfo=timezone.utc)
        data, stderr = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, gcloud=gcloud, now=now)
        self.assertEqual(data["runs"], [])
        url = f"https://oss.gprow.dev/view/gs/fake-prow/logs/{FAKE_NIGHTLY_JOB}/{BUILD_102_FULL}"
        self.assertEqual(data["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat(), "tier": "nightly", "log_url": url}])
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        # The tag and the link survive a scan whose nightly listing does not
        # name the build again (the listing failed, or the build fell off it).
        prior = self.write_prior(data)
        gcloud, _ = self.fake_gcloud([])
        later = now + timedelta(minutes=15)
        merged, _ = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, merge_with=prior, gcloud=gcloud, now=later)
        self.assertEqual(merged["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat(), "tier": "nightly", "log_url": url}])

    def test_cases_keep_the_two_records_apart(self):
        """The per-case fields are the presubmit's; the nightly's sit under
        `nightly`. A case only the nightly ran is still on record."""
        gcloud, _ = self.fake_gcloud([BUILD_102_INFRA])
        self.place_nightly_build(BUILD_102_FULL)
        data, _ = self.quiet_collect(pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, gcloud=gcloud)
        cases = _cases_by_name(data)
        # case-09: infra on the presubmit build, fail on the nightly one.
        case = cases["case-09"]
        self.assertEqual((case["runs_on_record"], case["pass_rate"], case["last3"]), (1, None, ["infra"]))
        self.assertEqual(case["nightly"], {"runs_on_record": 1, "pass_rate": 0.0, "last3": ["fail"]})
        # A task only the FULL build ran (as the nightly here): empty presubmit side.
        only_nightly = [name for name, c in cases.items() if c["runs_on_record"] == 0]
        self.assertTrue(only_nightly)
        for name in only_nightly:
            self.assertEqual(cases[name]["nightly"]["runs_on_record"], 1, name)
            self.assertIsNone(cases[name]["pass_rate"])
            self.assertEqual(cases[name]["last3"], [])
        # And the pooled numbers a consumer used to read stay the presubmit's.
        self.assertEqual(sum(c["runs_on_record"] for c in cases.values()), 11)

    def test_the_writers_prefix_is_collected_beside_the_main_one(self):
        """A night split across two jobs: both prefixes are listed, both
        builds are nightly runs, each with its own job and link."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_INFRA)
        self.place_nightly_build(BUILD_102_FULL, periodic=FAKE_WRITERS_PREFIX)
        data, stderr = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX, gcloud=gcloud)
        by_id = {run["build_id"]: run for run in data["runs"]}
        self.assertEqual({b: (r["tier"], r["job"]) for b, r in by_id.items()}, {
            BUILD_102_INFRA: ("nightly", FAKE_NIGHTLY_JOB),
            BUILD_102_FULL: ("nightly", "ci-kube-agents-eval-nightly-writers"),
        })
        self.assertEqual(by_id[BUILD_102_FULL]["log_url"], f"https://oss.gprow.dev/view/gs/fake-prow/logs/ci-kube-agents-eval-nightly-writers/{BUILD_102_FULL}")
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}", f"ls {FAKE_WRITERS_PREFIX}"])
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_JOB, nightly.NIGHTLY_WRITERS_JOB, "the collector and the report name one job")
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-writers/")
        self.assertNotIn("--nightly-writers-prefix", stderr)

    def test_a_writers_prefix_naming_another_job_is_warned_about(self):
        """nightly.py files a run as the writers part by the job name alone,
        so a prefix ending in another job would be reported as main nights."""
        gcloud, _ = self.fake_gcloud([])
        other = f"{FAKE_BUCKET}logs/my-writers/"
        _, stderr = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=other, gcloud=gcloud)
        self.assertIn(f"warning: --nightly-writers-prefix {other} names job my-writers, not ci-kube-agents-eval-nightly-writers", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_each_nightly_job_resumes_above_its_own_watermark(self):
        """Both jobs start at 00:00 UTC and the writers build finishes first:
        its id on record must not lift the main job's watermark over a main
        build the listing names later, nor the other way round."""
        gcloud, _ = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)  # main: below the writers id on record
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_WRITERS_PREFIX)  # writers: above the main id on record
        prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
        prior_data["runs"] = [
            {"build_id": "1", "tier": "nightly", "job": FAKE_NIGHTLY_JOB, "pr": None, "tasks": []},
            {"build_id": "2090000000000000025", "tier": "nightly", "job": "ci-kube-agents-eval-nightly-writers", "pr": None, "tasks": []},
        ]
        merged, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, since_days=10000,
        )
        self.assertNotIn(BUILD_102_INFRA, {r["build_id"] for r in merged["runs"]}, "below the writers' own watermark")
        self.assertIn(BUILD_101_TRUNCATED, {r["build_id"] for r in merged["runs"]}, "above the main job's own watermark")
        self.assertIn("nightly scan resumed above build 1, 1 new", stderr)
        self.assertIn("writers scan resumed above build 2090000000000000025, 0 new", stderr)

    def test_a_writers_prefix_with_no_writers_on_record_is_a_note(self):
        """Until a writers build is on record, its prefix failing to list is
        the job not existing yet, whatever the main job has on record: a
        note, never the refusal line."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        os.environ["FAKE_GCLOUD_DENY"] = FAKE_WRITERS_PREFIX
        self.place_nightly_build(BUILD_102_INFRA)
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertIn(f"note: nightly prefix {FAKE_WRITERS_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        # Once one is on record, the same failure is the refusal line.
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="2", tier="nightly", pr=None, job="ci-kube-agents-eval-nightly-writers"))
        _, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertIn(f"warning: gcloud storage ls failed for {FAKE_WRITERS_PREFIX}", stderr)

    def test_the_main_b_prefix_is_collected_beside_the_others(self):
        """A night whose main part runs as two jobs: the main-b prefix is
        listed after the writers one, and its build is a nightly run with
        its own job and link."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_WRITERS_PREFIX)
        self.place_nightly_build(BUILD_102_FULL, periodic=FAKE_MAIN_B_PREFIX)
        data, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            nightly_main_b_prefix=FAKE_MAIN_B_PREFIX, gcloud=gcloud, since_days=10000,
        )
        by_id = {run["build_id"]: run for run in data["runs"]}
        self.assertEqual({b: (r["tier"], r["job"]) for b, r in by_id.items()}, {
            BUILD_101_TRUNCATED: ("nightly", FAKE_NIGHTLY_JOB),
            BUILD_102_INFRA: ("nightly", "ci-kube-agents-eval-nightly-writers"),
            BUILD_102_FULL: ("nightly", "ci-kube-agents-eval-nightly-main-b"),
        })
        self.assertEqual(by_id[BUILD_102_FULL]["log_url"], f"https://oss.gprow.dev/view/gs/fake-prow/logs/ci-kube-agents-eval-nightly-main-b/{BUILD_102_FULL}")
        self.assertEqual(nightly.night_part(by_id[BUILD_102_FULL]), nightly.PART_MAIN_B)
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}", f"ls {FAKE_WRITERS_PREFIX}", f"ls {FAKE_MAIN_B_PREFIX}"])
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertEqual(collect.DEFAULT_NIGHTLY_MAIN_B_JOB, nightly.NIGHTLY_MAIN_B_JOB, "the collector and the report name one job")
        self.assertEqual(collect.DEFAULT_NIGHTLY_MAIN_B_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-main-b/")
        self.assertNotIn("--nightly-main-b-prefix", stderr)

    def test_the_main_c_prefix_is_collected_beside_the_others(self):
        """The main part as five jobs (#4238): the main-c prefix is listed
        after the main-b one, its build files as the main-c part, and the
        main-c, main-d and main-e constants agree with the report's."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)
        self.place_nightly_build(BUILD_102_FULL, periodic=FAKE_MAIN_C_PREFIX)
        data, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=FAKE_MAIN_B_PREFIX,
            nightly_main_c_prefix=FAKE_MAIN_C_PREFIX, gcloud=gcloud, since_days=10000,
        )
        by_id = {run["build_id"]: run for run in data["runs"]}
        self.assertEqual(by_id[BUILD_102_FULL]["job"], "ci-kube-agents-eval-nightly-main-c")
        self.assertEqual(nightly.night_part(by_id[BUILD_102_FULL]), nightly.PART_MAIN_C)
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {p}" for p in (FAKE_NIGHTLY_PREFIX, FAKE_MAIN_B_PREFIX, FAKE_MAIN_C_PREFIX)])
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertEqual(collect.DEFAULT_NIGHTLY_MAIN_C_JOB, nightly.NIGHTLY_MAIN_C_JOB, "the collector and the report name one job")
        self.assertEqual(collect.DEFAULT_NIGHTLY_MAIN_C_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-main-c/")
        for letter in "de":
            self.assertEqual(getattr(collect, f"DEFAULT_NIGHTLY_MAIN_{letter.upper()}_JOB"), getattr(nightly, f"NIGHTLY_MAIN_{letter.upper()}_JOB"))
            self.assertEqual(getattr(collect, f"DEFAULT_NIGHTLY_MAIN_{letter.upper()}_PREFIX"), f"gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-main-{letter}/")
            self.assertEqual(nightly.night_part({"job": f"ci-kube-agents-eval-nightly-main-{letter}"}), f"main-{letter}")
            self.assertIn(f"main-{letter}", nightly.MAIN_PARTS)
        # Each shard resumes above its own watermark, and its note says so.
        prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
        prior_data["runs"] = [{"build_id": "2090000000000000025", "tier": "nightly", "job": "ci-kube-agents-eval-nightly-main-d", "pr": None, "tasks": []}]
        _, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_c_prefix=FAKE_MAIN_C_PREFIX,
            nightly_main_d_prefix=f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_D_JOB}/",
            nightly_main_e_prefix=f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_E_JOB}/",
            merge_with=self.write_prior(prior_data), gcloud=gcloud, since_days=10000,
        )
        self.assertIn("main-c scan resumed above build None, 1 new", stderr)
        self.assertIn("main-d scan resumed above build 2090000000000000025, 0 new", stderr)
        self.assertIn("main-e scan resumed above build None, 0 new", stderr)

    def test_the_writers_thirds_prefixes_are_collected_beside_the_others(self):
        """A night whose writers part runs as three jobs (#4238): the
        writers-b and writers-c prefixes are listed after the main-b one,
        each build is a nightly run with its own job and link, each files as
        its own part, and each resumes above its own watermark."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_WRITERS_B_PREFIX)
        self.place_nightly_build(BUILD_102_FULL, periodic=FAKE_WRITERS_C_PREFIX)
        data, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            nightly_main_b_prefix=FAKE_MAIN_B_PREFIX, nightly_writers_b_prefix=FAKE_WRITERS_B_PREFIX,
            nightly_writers_c_prefix=FAKE_WRITERS_C_PREFIX, gcloud=gcloud, since_days=10000,
        )
        by_id = {run["build_id"]: run for run in data["runs"]}
        self.assertEqual({b: (r["tier"], r["job"]) for b, r in by_id.items()}, {
            BUILD_101_TRUNCATED: ("nightly", FAKE_NIGHTLY_JOB),
            BUILD_102_INFRA: ("nightly", "ci-kube-agents-eval-nightly-writers-b"),
            BUILD_102_FULL: ("nightly", "ci-kube-agents-eval-nightly-writers-c"),
        })
        self.assertEqual(by_id[BUILD_102_FULL]["log_url"], f"https://oss.gprow.dev/view/gs/fake-prow/logs/ci-kube-agents-eval-nightly-writers-c/{BUILD_102_FULL}")
        self.assertEqual(nightly.night_part(by_id[BUILD_102_INFRA]), nightly.PART_WRITERS_B)
        self.assertEqual(nightly.night_part(by_id[BUILD_102_FULL]), nightly.PART_WRITERS_C)
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {p}" for p in (FAKE_NIGHTLY_PREFIX, FAKE_WRITERS_PREFIX, FAKE_MAIN_B_PREFIX, FAKE_WRITERS_B_PREFIX, FAKE_WRITERS_C_PREFIX)])
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_B_JOB, nightly.NIGHTLY_WRITERS_B_JOB, "the collector and the report name one job")
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_C_JOB, nightly.NIGHTLY_WRITERS_C_JOB, "the collector and the report name one job")
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_B_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-writers-b/")
        self.assertEqual(collect.DEFAULT_NIGHTLY_WRITERS_C_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-writers-c/")
        self.assertNotIn("--nightly-writers-b-prefix", stderr)
        self.assertNotIn("--nightly-writers-c-prefix", stderr)
        # Each third resumes above its own watermark: a writers-c build on
        # record does not lift writers-b's over a build the listing has not
        # named yet, nor the other way round.
        prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
        prior_data["runs"] = [
            {"build_id": "1", "tier": "nightly", "job": FAKE_NIGHTLY_JOB, "pr": None, "tasks": []},
            {"build_id": "2090000000000000025", "tier": "nightly", "job": "ci-kube-agents-eval-nightly-writers-c", "pr": None, "tasks": []},
        ]
        merged, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_writers_b_prefix=FAKE_WRITERS_B_PREFIX,
            nightly_writers_c_prefix=FAKE_WRITERS_C_PREFIX, merge_with=self.write_prior(prior_data), gcloud=gcloud, since_days=10000,
        )
        self.assertIn(BUILD_102_INFRA, {r["build_id"] for r in merged["runs"]}, "above the writers-b watermark, which the writers-c id does not set")
        self.assertIn("writers-b scan resumed above build None, 1 new", stderr)
        self.assertIn("writers-c scan resumed above build 2090000000000000025, 1 new", stderr)

    def test_a_writers_third_prefix_naming_a_listed_job_is_listed_once(self):
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_MAIN_B_PREFIX)
        _, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=FAKE_MAIN_B_PREFIX,
            nightly_writers_b_prefix=FAKE_MAIN_B_PREFIX, gcloud=gcloud,
        )
        self.assertIn(f"--nightly-writers-b-prefix {FAKE_MAIN_B_PREFIX} names job {collect.DEFAULT_NIGHTLY_MAIN_B_JOB}, not ci-kube-agents-eval-nightly-writers-b; the report files its runs as the main-b part", stderr)
        self.assertIn(f"--nightly-writers-b-prefix names job {collect.DEFAULT_NIGHTLY_MAIN_B_JOB}, as --nightly-main-b-prefix does; listing it once", stderr)
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}", f"ls {FAKE_MAIN_B_PREFIX}"])

    def test_a_main_b_prefix_naming_another_job_is_warned_about(self):
        gcloud, _ = self.fake_gcloud([])
        other = f"{FAKE_BUCKET}logs/my-main-b/"
        _, stderr = self.quiet_collect(nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=other, gcloud=gcloud)
        self.assertIn(f"warning: --nightly-main-b-prefix {other} names job my-main-b, not ci-kube-agents-eval-nightly-main-b", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))

    def test_the_writers_prefix_under_the_main_b_flag_is_named_as_writers_and_listed_once(self):
        """The warning names the part the runs really file as, and one job
        named by both flags is listed once, not twice above one watermark."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_WRITERS_PREFIX)
        _, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX,
            nightly_writers_prefix=FAKE_WRITERS_PREFIX,
            nightly_main_b_prefix=FAKE_WRITERS_PREFIX,
            gcloud=gcloud,
        )
        self.assertIn(f"names job {collect.DEFAULT_NIGHTLY_WRITERS_JOB}, not ci-kube-agents-eval-nightly-main-b; the report files its runs as the writers part", stderr)
        self.assertIn("as --nightly-writers-prefix does; listing it once", stderr)
        calls = log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}", f"ls {FAKE_WRITERS_PREFIX}"])

    def test_a_part_flag_naming_the_main_job_is_listed_once_and_keeps_the_main_watermark(self):
        """The main job's prefix under a part flag is listed once, and the
        main job's runs still set its watermark: the scan resumes above the
        main build on record rather than re-reading every main build."""
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)
        for flag in ("nightly_writers_prefix", "nightly_main_b_prefix"):
            with self.subTest(flag=flag):
                log.unlink(missing_ok=True)
                prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
                prior_data["runs"] = [{"build_id": BUILD_101_TRUNCATED, "tier": "nightly", "job": FAKE_NIGHTLY_JOB, "pr": None, "tasks": []}]
                prior = self.tmp / "prior-main-collision.json"
                prior.write_text(json.dumps(prior_data))
                _, stderr = self.quiet_collect(merge_with=str(prior), nightly_prefix=FAKE_NIGHTLY_PREFIX, gcloud=gcloud, **{flag: FAKE_NIGHTLY_PREFIX})
                self.assertIn("as --nightly-prefix does; listing it once", stderr)
                self.assertIn(f"nightly scan resumed above build {BUILD_101_TRUNCATED}", stderr)
                calls = log.read_text().splitlines()
                self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {FAKE_NIGHTLY_PREFIX}"])

    def test_a_part_flag_naming_the_main_prefix_under_another_job_is_listed_once(self):
        """--nightly-job renames the main flag's job, so the job names differ
        while the prefix is one (#3564): the prefix is listed once, under the
        main flag, and its runs keep the job that flag gives them."""
        gcloud, log = self.fake_gcloud([])
        main_b_prefix = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_B_JOB}/"
        self.place_nightly_build(BUILD_101_TRUNCATED, periodic=main_b_prefix)
        for main, part in (
            (main_b_prefix, main_b_prefix),
            (main_b_prefix, main_b_prefix.rstrip("/")),
            (main_b_prefix.rstrip("/"), main_b_prefix),
        ):
            with self.subTest(main=main, part=part):
                log.unlink(missing_ok=True)
                data, stderr = self.quiet_collect(
                    nightly_prefix=main, nightly_job=FAKE_NIGHTLY_JOB, nightly_main_b_prefix=part,
                    gcloud=gcloud, since_days=10000,
                )
                self.assertIn(f"warning: --nightly-main-b-prefix names prefix {part}, as --nightly-prefix does; listing it once", stderr)
                calls = log.read_text().splitlines()
                self.assertEqual([c for c in calls if c.startswith("ls ")], [f"ls {main_b_prefix}"])
                self.assertEqual({r["build_id"]: r["job"] for r in data["runs"]}, {BUILD_101_TRUNCATED: FAKE_NIGHTLY_JOB})
                self.assertEqual(nightly.night_part(data["runs"][0]), nightly.PART_MAIN)
        # Under a flag whose own job the prefix does not name, the flag is
        # not read, so nothing says where "its runs" file: they are the main
        # flag's, and file as the main part.
        data, stderr = self.quiet_collect(
            nightly_prefix=main_b_prefix, nightly_job=FAKE_NIGHTLY_JOB, nightly_writers_prefix=main_b_prefix,
            gcloud=gcloud, since_days=10000,
        )
        self.assertIn(f"warning: --nightly-writers-prefix names prefix {main_b_prefix}, as --nightly-prefix does; listing it once", stderr)
        self.assertNotIn("the report files its runs as", stderr)
        self.assertEqual({r["build_id"]: nightly.night_part(r) for r in data["runs"]}, {BUILD_101_TRUNCATED: nightly.PART_MAIN})

    def test_the_main_flag_naming_the_main_b_job_keeps_its_own_watermark(self):
        """--nightly-prefix pointed at the main-b periodic: its runs are the
        main source of this scan, so they set the main watermark rather than
        being excluded from it as another flag's part."""
        gcloud, log = self.fake_gcloud([])
        main_b_prefix = f"{FAKE_BUCKET}logs/{collect.DEFAULT_NIGHTLY_MAIN_B_JOB}/"
        self.place_nightly_build(BUILD_101_TRUNCATED, periodic=main_b_prefix)
        prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
        prior_data["runs"] = [{"build_id": BUILD_101_TRUNCATED, "tier": "nightly", "job": collect.DEFAULT_NIGHTLY_MAIN_B_JOB, "pr": None, "tasks": []}]
        prior = self.tmp / "prior-main-is-main-b.json"
        prior.write_text(json.dumps(prior_data))
        _, stderr = self.quiet_collect(merge_with=str(prior), nightly_prefix=main_b_prefix, gcloud=gcloud)
        self.assertIn(f"--nightly-prefix names job {collect.DEFAULT_NIGHTLY_MAIN_B_JOB}, a part's job", stderr)
        self.assertIn(f"nightly scan resumed above build {BUILD_101_TRUNCATED}", stderr)

    def test_the_main_b_job_resumes_above_its_own_watermark(self):
        """main-a and main-b start together and either may finish first: a
        main-b id on record must not lift the main job's watermark, nor the
        main job's the main-b one's."""
        gcloud, _ = self.fake_gcloud([])
        self.place_nightly_build(BUILD_101_TRUNCATED)  # main: below the main-b id on record
        self.place_nightly_build(BUILD_102_INFRA, periodic=FAKE_MAIN_B_PREFIX)  # main-b: above the main id on record
        prior_data = json.loads(pathlib.Path(self.prior_with([])).read_text())
        prior_data["runs"] = [
            {"build_id": "1", "tier": "nightly", "job": FAKE_NIGHTLY_JOB, "pr": None, "tasks": []},
            {"build_id": "2090000000000000025", "tier": "nightly", "job": "ci-kube-agents-eval-nightly-main-b", "pr": None, "tasks": []},
        ]
        merged, stderr = self.quiet_collect(
            nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=FAKE_MAIN_B_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, since_days=10000,
        )
        self.assertNotIn(BUILD_102_INFRA, {r["build_id"] for r in merged["runs"]}, "below main-b's own watermark")
        self.assertIn(BUILD_101_TRUNCATED, {r["build_id"] for r in merged["runs"]}, "above the main job's own watermark")
        self.assertIn("nightly scan resumed above build 1, 1 new", stderr)
        self.assertIn("main-b scan resumed above build 2090000000000000025, 0 new", stderr)

    def test_a_main_b_prefix_with_no_main_b_on_record_is_a_note(self):
        """Dormant until its first build: the prefix failing to list is a
        note while no main-b build is on record, the refusal line after."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        os.environ["FAKE_GCLOUD_DENY"] = FAKE_MAIN_B_PREFIX
        self.place_nightly_build(BUILD_102_INFRA)
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_INFRA])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="nightly", pr=None))
        _, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=FAKE_MAIN_B_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertIn(f"note: nightly prefix {FAKE_MAIN_B_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="2", tier="nightly", pr=None, job="ci-kube-agents-eval-nightly-main-b"))
        _, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], nightly_prefix=FAKE_NIGHTLY_PREFIX, nightly_main_b_prefix=FAKE_MAIN_B_PREFIX,
            merge_with=self.write_prior(prior_data), gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertIn(f"warning: gcloud storage ls failed for {FAKE_MAIN_B_PREFIX}", stderr)

    def test_an_unfinished_writers_build_rides_pending_with_its_link(self):
        gcloud, _ = self.fake_gcloud([])
        built = self.place_nightly_build(BUILD_102_FULL, periodic=FAKE_WRITERS_PREFIX)
        (built / "finished.json").unlink()
        now = datetime(2025, 9, 11, 0, 5, tzinfo=timezone.utc)
        data, _ = self.quiet_collect(nightly_writers_prefix=FAKE_WRITERS_PREFIX, gcloud=gcloud, now=now)
        url = f"https://oss.gprow.dev/view/gs/fake-prow/logs/ci-kube-agents-eval-nightly-writers/{BUILD_102_FULL}"
        self.assertEqual(data["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat(), "tier": "nightly", "log_url": url}])

    def test_nightly_active_is_the_superset_matrix(self):
        data = collect.collect(from_dir=TESTDATA, repo_root=FAKE_REPO)
        cases = _cases_by_name(data)
        self.assertTrue(cases["case-02"]["active"])
        self.assertTrue(cases["case-02"]["nightly_active"], "TASKS is in the nightly too")
        self.assertFalse(cases["case-26"]["active"])
        self.assertTrue(cases["case-26"]["nightly_active"], "a nightly-cases.txt entry")
        # Listed in the synthetic presubmit file (testdata_repo/hack/eval/presubmit-cases.txt):
        # it runs on every pull request, and the nightly runs the presubmit file too.
        self.assertTrue(cases["case-09"]["active"])
        self.assertTrue(cases["case-09"]["nightly_active"], "a presubmit case is a nightly case too")

    def test_base_sha_is_the_base_segment_of_started_repos(self):
        self.assertEqual(collect.parse_base_sha({"gke-labs/kube-agents": "main:147b063e2c0f60738adb93da1ae93a2569e5ce43,1118:7db690bc3322921efc793056e9d1760b2ef3e75c"}), "147b063")
        self.assertEqual(collect.parse_base_sha({"gke-labs/kube-agents": "main:147b063e2c0f60738adb93da1ae93a2569e5ce43"}), "147b063", "a periodic: the base alone")
        for absent in (None, {}, {"gke-labs/kube-agents": "main"}, {"gke-labs/kube-agents": 5}, "main:abc", {"a-org/extra": "main:147b063e2c0f60738adb93da1ae93a2569e5ce43"}):
            self.assertIsNone(collect.parse_base_sha(absent), absent)
        # An extra_ref sorting first is not the base: only this repo's entry is.
        self.assertEqual(collect.parse_base_sha({"a-org/extra": "main:0000000e2c0f60738adb93da1ae93a2569e5ce43", "gke-labs/kube-agents": "main:147b063e2c0f60738adb93da1ae93a2569e5ce43,1118:7db690bc3322921efc793056e9d1760b2ef3e75c"}), "147b063")
        run = collect.build_run("1", {"finished.json": json.dumps({"timestamp": 1, "passed": False, "result": "FAILURE"}), "started.json": json.dumps({"timestamp": 0, "repos": {"gke-labs/kube-agents": "main:147b063e2c0f60738adb93da1ae93a2569e5ce43,1118:7db690bc3322921efc793056e9d1760b2ef3e75c"}}), "build-log.txt": ""}.get, pr_hint=1118)
        self.assertEqual(run["base_sha"], "147b063")

    def test_head_sha_falls_back_to_the_started_commit_for_a_periodic(self):
        """Prow writes `revision: main` in a periodic's finished.json and the
        commit in started.json's repo-commit."""
        files = {
            "finished.json": json.dumps({"timestamp": 1789072197, "result": "SUCCESS", "revision": "main"}),
            "started.json": json.dumps({"timestamp": 1789071786, "repo-commit": "7a322673af0252b464695ae65b0a044b72520fd4"}),
            "build-log.txt": "",
        }
        run = collect.build_run("1", files.get, tier="nightly", job="j")
        self.assertEqual(run["head_sha"], "7a32267")
        self.assertEqual((run["tier"], run["job"], run["pr"]), ("nightly", "j", None))
        files["finished.json"] = json.dumps({"timestamp": 1, "result": "SUCCESS", "revision": "727f252fb6709e7471bc63e2465bc68ef5aaa81e"})
        self.assertEqual(collect.build_run("1", files.get)["head_sha"], "727f252", "a presubmit's revision still wins")

    def test_cli_flags_bare_and_explicit(self):
        gcloud, log = self.fake_gcloud([])
        self.place_nightly_build(BUILD_102_FULL)
        out = self.tmp / "out.json"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                collect.main(["--nightly-prefix", FAKE_NIGHTLY_PREFIX, "--gcloud", gcloud, "--gh", "", "--out", str(out)]), 0
            )
        data = json.loads(out.read_text())
        self.assertEqual([(r["tier"], r["job"]) for r in data["runs"]], [("nightly", FAKE_NIGHTLY_JOB)])
        # Bare --nightly-prefix means the live periodic's prefix.
        log.write_text("")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(collect.main(["--nightly-prefix", "--gcloud", gcloud, "--gh", "", "--out", str(out)]), 0)
        self.assertEqual([c for c in log.read_text().splitlines() if c.startswith("ls ")], [f"ls {collect.DEFAULT_NIGHTLY_PREFIX}"])
        self.assertEqual(collect.DEFAULT_NIGHTLY_PREFIX, "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly/")
        # Nothing at all is still an error.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            collect.main(["--out", str(out)])


class TestRepoDerivedFacts(unittest.TestCase):
    def test_nightly_tasks_are_the_presubmit_plus_the_nightly_file(self):
        nightly = collect.nightly_task_names()
        self.assertTrue(collect.active_task_names() <= nightly)
        self.assertIn("obtainability-planted-pdb", nightly)
        self.assertIn("gpu-stress-test-diagnosis", nightly)

    def test_the_fleet_audit_lane_cases_are_nightly_cases(self):
        # They run on the nightly's main-c shard (#7832), on no other roster:
        # without them the dashboard reads a lane case as retired.
        nightly = collect.nightly_task_names()
        lane = set(collect.eval_rosters.fleet_audit_lane_cases())
        self.assertTrue(lane)
        self.assertTrue(lane <= nightly)

    def test_coverage_matches_domains_yaml(self):
        cov = collect.coverage()
        self.assertEqual(cov["domains_total"], 14)
        # 2026-09-22 (#1023): incident-triage-oom-event-probe, the non-tofu
        # probe, took a roster seat, closing the gap open since the tofu case
        # moved to the nightly tier on 2026-09-03 (#1202); the same day the
        # presubmit became the blocking roster only, and the demoted (2026-09-02,
        # #1171) compliance-rbac-overgrant canary took fleet-audits' coverage with it
        # to the nightly (#1876), and remediation's coverage left with it:
        # rca-remediation-pr is held out and pdb-remediation-pr's promotion
        # was withdrawn until it has a record under its #1780 grader. The
        # canary (#2013, seated 2026-09-29) is held out in the presubmit file;
        # only a roster line counts. pdb-remediation-pr took its roster line on
        # 2026-10-14 (#2016), which covered remediation again.
        # upgrades-lagging-master-probe, upgrades' only roster case, was
        # demoted to the nightly on 2026-10-16 (#3269), uncovering upgrades,
        # and took its line back on 2026-10-23 after #3338, covering it again.
        # pdb-remediation-pr, remediation's only roster case, was demoted to
        # the nightly on 2026-10-17 (#3120), uncovering remediation again,
        # and took its line back on 2026-10-26 after #3145, covering it again.
        # consistency-authorized-networks-probe, consistency's only roster
        # case, was demoted to the nightly on 2026-10-21 (#3598), uncovering
        # consistency until consistency-drift-outlier took a roster seat on
        # 2026-10-26.
        # observability and source-control are new rows whose cases are all
        # nightly cases, so both start on the allowlist; source-control came
        # off on 2026-10-23, when vcs-spent-branch-reuse took a roster seat.
        # The canary took its roster line on 2026-11-02 (#2013 step 4, #4094),
        # covering fleet-audits, and monitoring-alert-policy-read took one the
        # same day (#4095), covering observability.
        # harness-scale is a new row whose only case is parked until its
        # fixture exists (#4896), so it starts on the allowlist.
        self.assertEqual(
            cov["uncovered"],
            ["harness-scale"],
        )
        self.assertEqual(cov["domains_covered"], cov["domains_total"] - len(cov["uncovered"]))

    def test_coverage_reads_allowlist_records_and_counts_only_domain_rows(self):
        # The allowlist entries are records (#3968): each starts `- slug:` like
        # a domain row and carries indented keys. Those slugs are uncovered
        # domains, not more domains, and a record's keys do not end the list.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "docs" / "designs").mkdir(parents=True)
            (root / "docs" / "designs" / "domains.yaml").write_text(
                "infra_owner: ivan\n"
                "domains:\n"
                "  - slug: cost\n"
                "    owner: carol\n"
                "  - slug: security\n"
                "    owner: sam\n"
                "  - slug: upgrades\n"
                "    owner: sam\n"
                "\n"
                "# Known-uncovered.\n"
                "allowlist:\n"
                "  # cost: a comment between records.\n"
                "  - slug: cost\n"
                "    since: 2026-10-17\n"
                "    issue: 1\n"
                "    owner: carol\n"
                "    expires: 2026-10-31\n"
                '    why: "A sentence with #2 in it."\n'
                "    held_out: some-case\n"
                "  - slug: upgrades\n"
                "    since: 2026-10-20\n"
                "    issue: 2\n"
                "    expires: 2026-11-01\n"
            )
            cov = collect.coverage(root)
        self.assertEqual(cov, {"domains_total": 3, "domains_covered": 1, "uncovered": ["cost", "upgrades"]})

    def test_active_tasks_are_the_presubmit_file_entries(self):
        active = collect.active_task_names()
        self.assertIn("reliability-pdb-probe", active)
        self.assertIn("incident-triage-oom-event-probe", active)  # a roster seat since 2026-09-22
        self.assertIn("compliance-rbac-overgrant", active)  # held out in the presubmit since 2026-09-29 (#2013), off the roster
        self.assertIn("pdb-remediation-pr", active)  # held out from 2026-09-28, on the roster 2026-10-14 (#2016), nightly only 2026-10-17 to 10-26 (#3120)
        self.assertNotIn("consistency-authorized-networks-probe", active)  # on the roster from the split, nightly only since 2026-10-21 (#3598)
        self.assertIn("consistency-drift-outlier", active)  # nightly from 2026-08-26, on the roster since 2026-10-26
        self.assertIn("monitoring-alert-policy-read", active)  # nightly from 2026-10-23, on the roster since 2026-11-02 (#4095)
        self.assertNotIn("obtainability-planted-pdb", active)  # nightly only
        self.assertNotIn("stockout-pinned-pool", active)


class TestContractShape(unittest.TestCase):
    def test_top_level_contract(self):
        data = collect.collect(from_dir=TESTDATA)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["source"], "logs")
        self.assertEqual(
            list(data),
            ["schema_version", "generated_at", "source", "runs", "cases", "coverage"],
        )
        # Round-trips as JSON (datetimes serialized, no exotic types).
        reparsed = json.loads(json.dumps(data))
        self.assertEqual(reparsed["coverage"], data["coverage"])

    def test_run_and_case_field_names(self):
        data = collect.collect(from_dir=TESTDATA)
        # `has_build_log` is the one "how it ended" field a build that ran
        # carries; the pod_* trio appears only when podinfo.json was read.
        self.assertEqual(
            list(data["runs"][0]),
            ["build_id", "tier", "job", "pr", "head_sha", "base_sha", "project", "started", "finished", "result", "eval_verdict", "duration_s", "tasks", "has_build_log"],
        )
        self.assertEqual(
            list(data["runs"][0]["tasks"][0]),
            ["name", "result", "duration_s", "outcome_validity"],
        )
        self.assertEqual(
            list(data["cases"][0]),
            ["name", "domain", "active", "nightly_active", "runs_on_record", "pass_rate", "last3", "durations", "ov_history", "nightly"],
        )
        self.assertEqual(list(data["cases"][0]["nightly"]), ["runs_on_record", "pass_rate", "last3"])

    def test_spyglass_url_follows_the_bucket(self):
        self.assertEqual(collect.spyglass_url("gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly/2099649477534027777/"),
                         "https://oss.gprow.dev/view/gs/kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly/2099649477534027777")
        self.assertEqual(collect.spyglass_url("gs://kube-agents-prow/logs/ci-kube-agents-eval-nightly/2099649477534027776"),
                         "https://oss.gprow.dev/view/gs/kube-agents-prow/logs/ci-kube-agents-eval-nightly/2099649477534027776")
        self.assertIsNone(collect.spyglass_url("/tmp/builds/1"))
        self.assertIsNone(collect.spyglass_url(None))

    def test_from_dir_runs_are_the_presubmit_with_no_job(self):
        """The offline source has no URL to read a job from; the tier is the
        presubmit, as every run was before the field existed."""
        for run in collect.collect(from_dir=TESTDATA)["runs"]:
            self.assertEqual(run["tier"], "presubmit")
            self.assertIsNone(run["job"])


class TestHowTheBuildEnded(unittest.TestCase):
    """runs[].has_build_log and the pod_* trio, from two REAL builds of
    2026-09-11 (#1478): PR 1118's, whose node went NotReady two hours in and
    which has no build-log.txt at all, and PR 1446's, a clone failure (a
    merge conflict) that has a log and a pod whose last event is Started.
    podinfo.json is trimmed to the pod record and events, and PR 1446's
    clone-records.json has its `git fetch` progress output cut; every value
    either parser reads is the real one."""

    def runs(self):
        return {run["build_id"]: run for run in collect.runs_from_dir(LOSTPOD_TESTDATA)}

    def test_the_lost_pod_of_pr_1118(self):
        run = self.runs()[BUILD_1118_LOST]
        self.assertEqual((run["pr"], run["result"], run["tasks"]), (1118, "failure", []))
        self.assertEqual(run["started"], "2026-09-11T12:11:04+00:00")
        self.assertEqual(run["finished"], "2026-09-11T14:19:16+00:00")
        self.assertEqual(run["duration_s"], 7692, "started.json to finished.json: the pod ran two hours")
        self.assertIs(run["has_build_log"], False)
        self.assertEqual(run["pod_phase"], "Failed")
        self.assertEqual(run["pod_node"], "gke-kube-agents-prow-default-pool-eb220b2a-sgnk")
        self.assertEqual(run["pod_last_event"], "NodeNotReady")

    def test_the_clone_failure_of_pr_1446_has_a_log_and_a_started_pod(self):
        run = self.runs()[BUILD_1446_CLONE_FAILED]
        # initupload wrote this finished.json (uppercase); crier wrote the
        # lost pod's (lowercase). Consumers compare case-insensitively.
        self.assertEqual((run["pr"], run["result"], run["tasks"], run["duration_s"]), (1446, "FAILURE", [], 0))
        self.assertIs(run["has_build_log"], True)
        self.assertEqual(run["pod_phase"], "Failed")
        self.assertEqual(run["pod_node"], "gke-kube-agents-prow-default-pool-eb220b2a-baaq")
        # Scheduled, Pulled, Created and Started share a second; upload
        # order breaks the tie, so the newest is Started, not Pulled.
        self.assertEqual(run["pod_last_event"], "Started")

    def test_a_build_that_ran_costs_no_extra_read(self):
        asked = []
        inner = collect._dir_reader(TESTDATA / BUILD_102_FULL)

        def reader(name):
            asked.append(name)
            return inner(name)

        run = collect.build_run(BUILD_102_FULL, reader)
        self.assertNotIn("podinfo.json", asked)
        self.assertNotIn("clone-records.json", asked)
        self.assertIs(run["has_build_log"], True)
        self.assertFalse({"pod_phase", "pod_node", "pod_last_event", "merge_conflict"} & set(run))

    def test_a_zero_task_failure_reads_podinfo_once(self):
        for build in (BUILD_1118_LOST, BUILD_1446_CLONE_FAILED):
            asked = []
            inner = collect._dir_reader(LOSTPOD_TESTDATA / build)

            def reader(name, inner=inner, asked=asked):
                asked.append(name)
                return inner(name)

            collect.build_run(build, reader)
            self.assertEqual(asked.count("podinfo.json"), 1, build)
            # The lost pod uploaded nothing, so the second read is skipped.
            self.assertEqual(asked.count("clone-records.json"), 0 if build == BUILD_1118_LOST else 1, build)

    def test_pr_1446_would_not_merge_into_main(self):
        self.assertIs(self.runs()[BUILD_1446_CLONE_FAILED]["merge_conflict"], True)
        self.assertNotIn("merge_conflict", self.runs()[BUILD_1118_LOST])

    def test_only_the_merge_command_makes_a_conflict(self):
        real = json.loads((LOSTPOD_TESTDATA / BUILD_1446_CLONE_FAILED / "clone-records.json").read_text())
        self.assertIs(collect.parse_clone_records(json.dumps(real)), True)

        def mutate(**changes):
            doc = json.loads(json.dumps(real))
            record = doc[1]
            record.update(changes)
            return collect.parse_clone_records(json.dumps(doc))

        merge = [c for c in real[1]["commands"] if c.get("error")][0]
        fetch = dict(merge, command=merge["command"].replace(" git merge ", " git fetch "))
        self.assertIs(mutate(commands=[fetch]), False, "a fetch that failed is the pool's problem")
        self.assertIs(mutate(pulls=[], refs={"org": "gke-labs", "repo": "kube-agents"}), False, "no pull request, no conflict")
        self.assertIs(mutate(failed=False), False)
        self.assertIs(mutate(commands=[dict(merge, error=None)]), False, "the merge command ran and did not fail")
        self.assertIs(mutate(commands=[dict(merge, output="fatal: write error: No space left on device")]), False, "a merge that failed on a full disk is the pool's problem")
        self.assertIsNone(collect.parse_clone_records(None))
        self.assertIsNone(collect.parse_clone_records("not json"))
        self.assertIsNone(collect.parse_clone_records('{"refs": {}}'), "a document that is not a list")

    def test_a_failed_log_read_on_a_pod_that_uploaded_is_not_a_lost_pod(self):
        # PR 102's red run, with only the build-log read failing: the
        # podinfo of a completed pod (sidecar terminated) says the log was
        # uploaded, so `has_build_log` stays unknown rather than False.
        podinfo = json.dumps({"pod": {"spec": {"nodeName": "n1"}, "status": {"phase": "Failed", "containerStatuses": [{"name": "test", "state": {"terminated": {"exitCode": 1}}}, {"name": "sidecar", "state": {"terminated": {"exitCode": 0}}}]}}, "events": [{"reason": "Started", "lastTimestamp": "2025-08-28T19:14:00Z"}]})
        inner = collect._dir_reader(TESTDATA / BUILD_102_INFRA)
        asked = []

        def reader(name):
            asked.append(name)
            if name == "build-log.txt":
                return None
            if name == "podinfo.json":
                return podinfo
            return inner(name)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            run = collect.build_run(BUILD_102_INFRA, reader)
        self.assertEqual(asked.count("build-log.txt"), 2, "the log is read twice before it is given up on")
        self.assertNotIn("has_build_log", run)
        self.assertEqual((run["pod_phase"], run["pod_node"], run["pod_last_event"]), ("Failed", "n1", "Started"))
        self.assertIn("the pod's sidecar is terminated, so one was uploaded", err.getvalue())
        # A clone failure's sidecar is `waiting` (initupload wrote the log at
        # the clone stage): the same double miss is unknown, not a lost pod.
        waiting = collect._dir_reader(LOSTPOD_TESTDATA / BUILD_1446_CLONE_FAILED)

        def clone_reader(name):
            return None if name == "build-log.txt" else waiting(name)

        with contextlib.redirect_stderr(io.StringIO()):
            run = collect.build_run(BUILD_1446_CLONE_FAILED, clone_reader)
        self.assertNotIn("has_build_log", run)
        self.assertEqual(run["pod_last_event"], "Started")
        # Only a sidecar the kubelet left `running` corroborates a missing log.
        self.assertIs(collect.build_run(BUILD_1118_LOST, collect._dir_reader(LOSTPOD_TESTDATA / BUILD_1118_LOST))["has_build_log"], False)
        # And the GCS reader does not cache the failure, so the retry is real.
        calls = []

        def gcloud_storage_call_fake(args, gcloud):
            calls.append(args[-1])
            # A failure that is not a 404 (here: a transient 500) is not cached.
            return (None, "ERROR: HTTPError 500") if len(calls) == 1 else ("text", "")

        original = collect._gcloud_storage_call
        collect._gcloud_storage_call = gcloud_storage_call_fake
        try:
            gcs = collect._gcs_reader("gs://b/", "gcloud")
            self.assertIsNone(gcs("build-log.txt"))
            self.assertEqual(gcs("build-log.txt"), "text")
            self.assertEqual(gcs("build-log.txt"), "text")
        finally:
            collect._gcloud_storage_call = original
        self.assertEqual(len(calls), 2)

    def test_neither_log_nor_podinfo_leaves_how_it_ended_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = pathlib.Path(tmp) / "42"
            build.mkdir()
            shutil.copy(LOSTPOD_TESTDATA / BUILD_1118_LOST / "started.json", build / "started.json")
            shutil.copy(LOSTPOD_TESTDATA / BUILD_1118_LOST / "finished.json", build / "finished.json")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                run = collect.build_run("42", collect._dir_reader(build))
            self.assertNotIn("has_build_log", run, "absent means unknown, never a guessed False")
            self.assertNotIn("pod_last_event", run)
            self.assertIn("how it ended is unknown", err.getvalue())
            # A clone failure whose podinfo.json is missing still has its log.
            (build / "build-log.txt").write_text("# FAILED\n")
            run = collect.build_run("42", collect._dir_reader(build))
            self.assertIs(run["has_build_log"], True)
            self.assertNotIn("pod_last_event", run)

    def test_parse_podinfo_is_best_effort(self):
        self.assertIsNone(collect.parse_podinfo(None))
        self.assertIsNone(collect.parse_podinfo("not json"))
        self.assertIsNone(collect.parse_podinfo("[]"))
        self.assertEqual(collect.parse_podinfo("{}"), {"pod_phase": None, "pod_node": None, "pod_last_event": None, "sidecar_state": None})
        unordered = json.dumps(
            {
                "pod": {"spec": {"nodeName": "n1"}, "status": {"phase": "Failed"}},
                "events": [
                    {"reason": "NodeNotReady", "lastTimestamp": "2026-09-11T14:17:18Z"},
                    {"reason": "Scheduled", "lastTimestamp": "2026-09-11T12:10:56Z"},
                    {"reason": "Started", "lastTimestamp": "2026-09-11T12:11:06Z"},
                ],
            }
        )
        self.assertEqual(collect.parse_podinfo(unordered), {"pod_phase": "Failed", "pod_node": "n1", "pod_last_event": "NodeNotReady", "sidecar_state": None})
        statuses = {"pod": {"status": {"containerStatuses": [{"name": "test", "state": {"terminated": {}}}, {"name": "sidecar", "state": {"running": {}}}]}}}
        self.assertEqual(collect.parse_podinfo(json.dumps(statuses))["sidecar_state"], "running")
        statuses["pod"]["status"]["containerStatuses"][1]["state"] = {"terminated": {"exitCode": 0}}
        self.assertEqual(collect.parse_podinfo(json.dumps(statuses))["sidecar_state"], "terminated")
        unstamped = json.dumps({"pod": {}, "events": [{"reason": "Scheduled"}, {"reason": "Started"}]})
        self.assertEqual(collect.parse_podinfo(unstamped)["pod_last_event"], "Started", "no timestamps: upload order")
        self.assertEqual(collect.parse_podinfo(json.dumps({"pod": {}, "events": "junk"}))["pod_last_event"], None)

    def test_lost_pod_fixtures_merge_with_a_prior_that_lacks_the_fields(self):
        prior_runs = collect.collect(from_dir=TESTDATA)["runs"]
        for run in prior_runs:
            run.pop("has_build_log", None)
        with tempfile.TemporaryDirectory() as tmp:
            prior = pathlib.Path(tmp) / "prior.json"
            prior.write_text(json.dumps({"schema_version": 1, "generated_at": "x", "source": "logs", "runs": prior_runs, "cases": [], "coverage": {}}))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                merged = collect.collect(from_dir=LOSTPOD_TESTDATA, merge_with=str(prior))
        by_id = {run["build_id"]: run for run in merged["runs"]}
        self.assertNotIn("has_build_log", by_id[BUILD_102_FULL], "a prior run is carried verbatim")
        self.assertIs(by_id[BUILD_1118_LOST]["has_build_log"], False)


class TestReleaseCandidateParsing(unittest.TestCase):
    """releases[] from a post-kube-agents-eval-rc build.

    The fixture is shaped like the first RC to go through the release-gate
    lane end to end: staging_2609092307_0707070, 10554 s, 26 tasks, GREEN
    with no baseline at its version key. It keeps both banners the driver prints --
    resolve-rc-target.sh's "RELEASE CANDIDATE EVAL TARGET" near the top and
    ci-eval-rc.sh's "RELEASE CANDIDATE EVAL" at the bottom -- because a
    substring match opens the parse block on the wrong one.
    """

    def test_rc_build_parses(self):
        releases = collect.releases_from_dir(RC_TESTDATA)
        self.assertEqual(len(releases), 1)
        release = releases[0]
        self.assertEqual(release["build_id"], BUILD_RC_GREEN)
        self.assertEqual(release["rc_tag"], "staging_2609092307_0707070")
        self.assertEqual(release["commit"], "0707070")  # abbreviated from the banner's full sha
        self.assertEqual(release["tier"], "nightly")
        self.assertEqual(release["verdict"], "GREEN")
        self.assertEqual(release["result"], "SUCCESS")
        self.assertEqual(release["project"], "kube-agents-evals-10")
        self.assertEqual(release["started"], "2025-09-11T03:35:01+00:00")
        self.assertEqual(release["duration_s"], 10554)  # the verdict line, not the Prow delta
        self.assertEqual(
            release["artifacts_url"],
            "https://oss.gprow.dev/view/gs/kube-agents-prow/logs/"
            "post-kube-agents-eval-rc/" + BUILD_RC_GREEN,
        )
        self.assertEqual(release["pass_rate"], 0.88)
        # "(no baseline at the current version key -- advisory)" carries no
        # numbers, so the comparison stays unset rather than defaulting to 0.
        self.assertIsNone(release["baseline_rate"])
        self.assertIsNone(release["margin"])
        results = [t["result"] for t in release["tasks"]]
        self.assertEqual((results.count("pass"), results.count("fail"), results.count("infra")), (15, 10, 1))

    def test_release_field_names(self):
        release = collect.releases_from_dir(RC_TESTDATA)[0]
        self.assertEqual(
            list(release),
            [
                "build_id", "rc_tag", "commit", "tier", "verdict", "result",
                "started", "finished", "duration_s", "project",
                "artifacts_url", "pass_rate", "baseline_rate", "margin", "tasks",
            ],
        )

    def test_target_banner_alone_is_not_a_verdict_banner(self):
        """A run that died after resolve-rc-target.sh printed its banner but
        before ci-eval-rc.sh printed its own has no banner at all."""
        head = (RC_TESTDATA / BUILD_RC_GREEN / "build-log.txt").read_text().splitlines()
        truncated = "\n".join(head[:20])
        self.assertIn("RELEASE CANDIDATE EVAL TARGET", truncated)
        banner = collect.parse_rc_banner(truncated)
        self.assertFalse(banner["banner"])
        self.assertIsNone(banner["rc_tag"])
        self.assertIsNone(banner["verdict"])

    def test_admitted_rate_with_a_baseline_carries_the_comparison(self):
        banner = collect.parse_rc_banner(
            "Admitted-case pass rate: 88.5% (main: 91.0%, margin -2.5%)\n"
            "🏷️ RELEASE CANDIDATE EVAL\n"
            "Verdict:     RED (GREEN promotes this candidate to staging)\n"
        )
        self.assertEqual(banner["pass_rate"], 0.885)
        self.assertEqual(banner["baseline_rate"], 0.91)
        self.assertEqual(banner["margin"], -0.025)
        self.assertEqual(banner["verdict"], "RED")

    def test_build_without_a_banner_still_records_the_run(self):
        """A driver that exited on an early guard is a release with no verdict,
        not a missing release -- the dashboard has to show the attempt."""
        with tempfile.TemporaryDirectory() as tmp:
            build = pathlib.Path(tmp) / "999"
            build.mkdir()
            (build / "build-log.txt").write_text("=== boom ===\n")
            (build / "started.json").write_text('{"timestamp": 1757561701}')
            (build / "finished.json").write_text('{"timestamp": 1757561801, "result": "FAILURE"}')
            release = collect.releases_from_dir(pathlib.Path(tmp))[0]
        self.assertEqual(release["result"], "FAILURE")
        self.assertIsNone(release["verdict"])
        self.assertIsNone(release["rc_tag"])
        self.assertIsNone(release["pass_rate"])


class TestReleaseCollection(_MergeBase):
    """releases[] through collect(): the trim, the carry-forward, the skip."""

    def _rc_dir(self, build_ids) -> pathlib.Path:
        """A local RC archive holding copies of the fixture, renamed."""
        root = self.tmp / "rc"
        root.mkdir(exist_ok=True)
        for build_id in build_ids:
            shutil.copytree(RC_TESTDATA / BUILD_RC_GREEN, root / build_id, dirs_exist_ok=True)
        return root

    def test_releases_are_newest_first_and_absent_when_none(self):
        plain = collect.collect(from_dir=TESTDATA)
        self.assertNotIn("releases", plain)
        data, _ = self.quiet_collect(from_dir=TESTDATA, rc_from_dir=self._rc_dir(["10", "30", "20"]))
        # Same started.json in every copy, so the build id breaks the tie.
        self.assertEqual([r["build_id"] for r in data["releases"]], ["30", "20", "10"])

    def test_rc_limit_trims_the_written_list(self):
        data, _ = self.quiet_collect(
            from_dir=TESTDATA, rc_from_dir=self._rc_dir(["10", "20", "30"]), rc_limit=2
        )
        self.assertEqual([r["build_id"] for r in data["releases"]], ["30", "20"])

    def write_release_prior(self, releases) -> str:
        """A prior data.json load_prior will accept, carrying `releases`."""
        prior = collect.collect(from_dir=TESTDATA)
        prior["releases"] = releases
        return self.write_prior(prior)

    def test_prior_releases_are_carried_forward(self):
        prior = self.write_release_prior(
            [{"build_id": "5", "verdict": "RED", "started": "2020-12-30T00:00:00+00:00"}]
        )
        data, _ = self.quiet_collect(
            from_dir=TESTDATA, rc_from_dir=self._rc_dir(["10"]), merge_with=prior
        )
        self.assertEqual([r["build_id"] for r in data["releases"]], ["10", "5"])

    def test_a_retyped_prior_started_sorts_instead_of_crashing(self):
        """The prior filter validates `build_id` and nothing else, so a
        hand-edited data.json can carry a non-string `started`. Sorting that
        against a real entry's string raised TypeError and lost the whole
        merge; both halves of the key are coerced now."""
        prior = self.write_release_prior(
            [{"build_id": "5", "started": 20260101},
             {"build_id": "6", "started": None},
             {"build_id": "7", "started": {"nested": "nonsense"}}]
        )
        data, _ = self.quiet_collect(
            from_dir=TESTDATA, rc_from_dir=self._rc_dir(["10"]), merge_with=prior
        )
        self.assertEqual(
            sorted(r["build_id"] for r in data["releases"]), ["10", "5", "6", "7"]
        )

    def test_corrupt_prior_releases_are_discarded_not_fatal(self):
        prior = self.write_release_prior([{"no_build_id": True}, "nonsense", 7])
        data, _ = self.quiet_collect(
            from_dir=TESTDATA, rc_from_dir=self._rc_dir(["10"]), merge_with=prior
        )
        self.assertEqual([r["build_id"] for r in data["releases"]], ["10"])

    def test_known_releases_are_never_re_read_from_the_bucket(self):
        """A recorded release is final, so the sweep must not pay for it again."""
        gcloud, log = self.fake_rc_gcloud(["10", "20"])
        prior = self.write_release_prior(
            [{"build_id": "20", "started": "2025-09-11T03:35:01+00:00"}]
        )
        data, _ = self.quiet_collect(rc_globs=[RC_FAKE_GLOB], merge_with=prior, gcloud=gcloud)
        self.assertEqual({r["build_id"] for r in data["releases"]}, {"10", "20"})
        calls = log.read_text()
        self.assertIn("/10/build-log.txt", calls)
        self.assertNotIn("/20/build-log.txt", calls)

    def test_rc_limit_is_applied_before_the_reads(self):
        gcloud, log = self.fake_rc_gcloud(["10", "20", "30"])
        data, _ = self.quiet_collect(rc_globs=[RC_FAKE_GLOB], rc_limit=1, gcloud=gcloud)
        self.assertEqual([r["build_id"] for r in data["releases"]], ["30"])
        calls = log.read_text()
        self.assertIn("/30/build-log.txt", calls)
        self.assertNotIn("/10/build-log.txt", calls)
        self.assertNotIn("/20/build-log.txt", calls)

    def test_a_release_read_from_a_private_bucket_records_where_it_lives(self):
        """The lane moves from the Prow cluster's default bucket to the
        presubmit lanes' private one, and the collector reads both across the
        move. A release read from the private one carries `gcs_base`, by the
        rule runs[] use (records_location), so the Brief's row can link the
        Console; one read from the old bucket keeps its Spyglass
        artifacts_url and no `gcs_base`."""
        old_prefix = "gs://kube-agents-prow/logs/post-kube-agents-eval-rc/"
        new_prefix = "gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/"
        files = {}
        for prefix, build_id in ((old_prefix, "10"), (new_prefix, "20")):
            for path in (RC_TESTDATA / BUILD_RC_GREEN).rglob("*"):
                if path.is_file():
                    files[f"{prefix}{build_id}/{path.relative_to(RC_TESTDATA / BUILD_RC_GREEN).as_posix()}"] = path.read_text()

        def fake_call(args, gcloud=collect.DEFAULT_GCLOUD, runner=None):
            if args[0] == "ls":
                prefix = args[1].rstrip("*")
                dirs = sorted({url[len(prefix):].split("/", 1)[0] for url in files if url.startswith(prefix)})
                return "".join(f"{prefix}{d}/\n" for d in dirs), ""
            text = files.get(args[1])
            return (text, "") if text is not None else (None, "matched no objects")

        with mock.patch.object(collect, "_gcloud_storage_call", fake_call):
            releases = collect.releases_from_gcs([old_prefix + "*", new_prefix + "*"])
        by_id = {r["build_id"]: r for r in releases}
        self.assertEqual(set(by_id), {"10", "20"})
        self.assertNotIn("gcs_base", by_id["10"])
        self.assertEqual(by_id["20"]["gcs_base"], new_prefix + "20/")

    def test_the_rc_limit_is_taken_across_the_globs_not_per_glob(self):
        """collect trims releases[] to rc_limit across every glob, so the reads
        must be trimmed the same way: with the limit applied per glob, the old
        bucket's builds that the new bucket's had pushed out of releases[]
        would be read again on every tick and thrown away again."""
        old_prefix = "gs://kube-agents-prow/logs/post-kube-agents-eval-rc/"
        new_prefix = "gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/"
        files = {}
        for prefix, build_id in ((old_prefix, "10"), (old_prefix, "20"), (old_prefix, "30"), (new_prefix, "40")):
            for path in (RC_TESTDATA / BUILD_RC_GREEN).rglob("*"):
                if path.is_file():
                    files[f"{prefix}{build_id}/{path.relative_to(RC_TESTDATA / BUILD_RC_GREEN).as_posix()}"] = path.read_text()
        reads = []

        def fake_call(args, gcloud=collect.DEFAULT_GCLOUD, runner=None):
            if args[0] == "ls":
                prefix = args[1].rstrip("*")
                dirs = sorted({url[len(prefix):].split("/", 1)[0] for url in files if url.startswith(prefix)})
                return "".join(f"{prefix}{d}/\n" for d in dirs), ""
            reads.append(args[1])
            text = files.get(args[1])
            return (text, "") if text is not None else (None, "matched no objects")

        with mock.patch.object(collect, "_gcloud_storage_call", fake_call), contextlib.redirect_stderr(io.StringIO()) as err:
            releases = collect.releases_from_gcs([old_prefix + "*", new_prefix + "*"], limit=2)
        self.assertEqual([r["build_id"] for r in releases], ["40", "30"], "the newest two across both prefixes")
        self.assertFalse([r for r in reads if "/10/" in r or "/20/" in r], "the builds the caller would trim are never read")
        self.assertIn("4 release-candidate builds listed under 2 prefix(es), reading the newest 2", err.getvalue())

    def test_a_failed_listing_warns_and_keeps_the_rest_of_the_collect(self):
        gcloud, _ = self.fake_rc_gcloud([])
        os.environ["FAKE_GCLOUD_DENY"] = "nowhere"
        data, err = self.quiet_collect(
            from_dir=TESTDATA, rc_globs=["gs://fake-prow/nowhere/*"], gcloud=gcloud
        )
        self.assertNotIn("releases", data)
        self.assertIn("gcloud storage ls failed", err)
        self.assertEqual(len(data["runs"]), 3)

    def test_an_empty_prefix_is_a_note_not_a_failed_listing(self):
        """One of the two RC globs lists nothing for the whole transition
        (the new one before its first build, the old one once reaped)."""
        gcloud, _ = self.fake_rc_gcloud([])
        data, err = self.quiet_collect(
            from_dir=TESTDATA, rc_globs=["gs://fake-prow/nowhere/*"], gcloud=gcloud
        )
        self.assertNotIn("releases", data)
        self.assertIn("note: gs://fake-prow/nowhere/*: no release-candidate builds listed", err)
        self.assertNotIn("warning", err)


class TestRepParsing(unittest.TestCase):
    """tasks[].reps from the multi-repetition grading blocks, both formats.

    The fixtures are synthetic: PR 104's serial run (`--- <task>
    repetition N/3` launch markers), and PR 103's / PR 105's parallel
    fan-out runs (`>>> launching <task> rep N/3` / `<<< finished ...`). The
    verdicts come from the `rep N:` grading lines in every format, so both
    fixtures must parse identically apart from which tasks they reached.
    """

    @classmethod
    def setUpClass(cls):
        cls.runs = {run["build_id"]: run for run in collect.runs_from_dir(REPS_TESTDATA)}

    def tasks(self, build_id):
        return {t["name"]: t for t in self.runs[build_id]["tasks"]}

    def test_parallel_green_reps_all_pass_with_null_reason(self):
        task = self.tasks(BUILD_103_PARALLEL)["case-02"]
        self.assertEqual(task["result"], "pass")
        self.assertEqual(
            task["reps"],
            [
                {"n": 1, "result": "pass", "reason": None},
                {"n": 2, "result": "pass", "reason": None},
                {"n": 3, "result": "pass", "reason": None},
            ],
        )

    def test_unstable_task_grades_as_fail_and_keeps_the_rep_split(self):
        """[UNSTABLE] (passed some but not all reps) is not a clean pass."""
        task = self.tasks(BUILD_103_PARALLEL)["case-27"]
        self.assertEqual(task["result"], "fail")
        self.assertEqual([r["result"] for r in task["reps"]], ["pass", "fail", "pass"])

    def test_reason_survives_its_own_delimiter_and_drops_the_scores_tail(self):
        """Fail reasons contain ` -- ` themselves; only the first one splits."""
        rep = self.tasks(BUILD_103_PARALLEL)["case-27"]["reps"][1]
        self.assertTrue(rep["reason"].startswith("VerificationCorrectness=0.4 (floor 1.0) --"))
        self.assertIn("check-1", rep["reason"])
        self.assertNotIn("OutcomeScore", rep["reason"])  # metrics, not reason

    def test_infra_verdict_rep_with_marker(self):
        task = self.tasks(BUILD_103_PARALLEL)["case-09"]
        self.assertEqual([r["result"] for r in task["reps"]], ["pass", "infra", "fail"])
        self.assertEqual(
            task["reps"][1]["reason"],
            "the harness exhausted its retries without reaching the agent"
            " (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is"
            " no answer in it to grade",
        )

    def test_infra_verdict_rep_without_the_marker(self):
        """The `infra` verdict token alone is enough; not every infra rep
        carries the KUBE_AGENTS_INFRA_FAILURE literal."""
        task = self.tasks(BUILD_105_MIXED)["case-25"]
        rep = task["reps"][0]
        self.assertEqual(rep["result"], "infra")
        self.assertNotIn("KUBE_AGENTS_INFRA_FAILURE", rep["reason"])
        self.assertIn("devops-bench wrote no results.json", rep["reason"])

    def test_blocked_rep_grades_as_fail(self):
        """`blocked` (inadmissible record, e.g. an empty trajectory) is a
        fail: the case did not pass, and the schema vocabulary is closed."""
        rep = self.tasks(BUILD_105_MIXED)["case-29"]["reps"][2]
        self.assertEqual(rep["result"], "fail")
        self.assertTrue(rep["reason"].startswith("the record is not evidence of a real agent run"))

    def test_reason_is_truncated_to_the_cap(self):
        rep = self.tasks(BUILD_105_MIXED)["case-09"]["reps"][1]
        self.assertEqual(len(rep["reason"]), collect.REP_REASON_MAX_CHARS)

    def test_serial_format_parses_like_the_parallel_one(self):
        tasks = self.tasks(BUILD_104_SERIAL)
        self.assertEqual(
            [r["result"] for r in tasks["case-16"]["reps"]],
            ["fail", "fail", "pass"],
        )
        # The abort cut the run mid-task: case-29 launched
        # (its repetition markers are in the log) but was never graded, so it
        # yields no task entry at all -- launch markers alone carry no verdict.
        self.assertEqual(
            sorted(tasks), ["case-02", "case-16"]
        )

    def test_rep_entry_field_names_and_order(self):
        rep = self.tasks(BUILD_103_PARALLEL)["case-02"]["reps"][0]
        self.assertEqual(list(rep), ["n", "result", "reason"])
        task = self.tasks(BUILD_103_PARALLEL)["case-02"]
        self.assertEqual(
            list(task), ["name", "result", "duration_s", "outcome_validity", "reps"]
        )

    def test_single_rep_era_logs_omit_reps_entirely(self):
        """Absence means unknown: no `reps` key on logs with no rep lines,
        never a fabricated or empty list."""
        for run in collect.runs_from_dir(TESTDATA):
            for task in run["tasks"]:
                self.assertNotIn("reps", task, f"{run['build_id']}/{task['name']}")

    def test_stray_rep_lines_do_not_attach_across_a_section_header(self):
        log = (
            "Task some-case Result: [PASSED] passed all 3 repetitions\n"
            "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
            ">>> [2025-09-01T17:17:00Z] Grading Task: other-case (./tasks/other-case/task.yaml) x3 <<<\n"
            "  rep 2: fail -- looks like a grading line, belongs to nothing\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"], [{"n": 1, "result": "pass", "reason": None}])

    def test_rep_line_before_any_task_is_ignored(self):
        parsed = collect.parse_build_log("  rep 1: fail -- orphan line\n")
        self.assertEqual(parsed["tasks"], [])

    def test_a_report_line_becomes_its_reps_excerpt(self):
        """`bench-gate case` prints the agent's own words under a failing
        rep's grading line; the collector keeps them as that rep's `excerpt`
        and never makes a rep out of a report line alone."""
        words = "I looked for the named object and found nothing by that name…"
        log = (
            "Task case-16 Result: [FAILED] repetition 1: VerificationCorrectness=0.0 (floor 1.0)\n"
            "  rep 1: fail -- VerificationCorrectness=0.0 (floor 1.0) -- check-1: the required phrase is absent [OutcomeScore=0.0]\n"
            f"  rep 1 report: {words}\n"
            "  rep 2: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
            "  rep 3 report: a report for a repetition the log never graded\n"
            "  admission: bootstrap roster\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual([r["n"] for r in task["reps"]], [1, 2], "a report line never fabricates a rep")
        self.assertEqual(task["reps"][0]["excerpt"], words)
        self.assertEqual(task["reps"][0]["reason"], "VerificationCorrectness=0.0 (floor 1.0) -- check-1: the required phrase is absent",
                         "the grading line parses exactly as before")
        self.assertEqual(list(task["reps"][0]), ["n", "result", "reason", "excerpt"])
        self.assertNotIn("excerpt", task["reps"][1], "absent, not null, when the log carried none")

    def test_a_report_line_is_capped_and_a_blank_one_adds_nothing(self):
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            "  rep 1 report: " + "y" * 500 + "\n"
            "  rep 2: fail -- x\n"
            "  rep 2 report:    \n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0]["excerpt"], "y" * collect.REP_EXCERPT_MAX_CHARS)
        self.assertNotIn("excerpt", task["reps"][1])
        self.assertEqual(collect.parse_build_log("  rep 1 report: orphan\n")["tasks"], [])

    def test_a_report_line_is_consumed_before_any_unanchored_search_reads_it(self):
        """The report is the agent's text. It must not be able to pose as
        the lease line (`runs[].project`, shown raw in the gate comment's
        footer) or the final verdict, whichever order the patterns run in."""
        words = ("Successfully leased project: agent-chosen-name and then "
                 "PR Smoke Test Evaluation Failed for tasks: x (Total Duration: 5s)")
        log = (
            "Successfully leased project: kube-agents-evals-2\n"
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            f"  rep 1 report: {words}\n"
            "  rep 2: pass -- VerificationCorrectness=1.0\n"
        )
        parsed = collect.parse_build_log(log)
        self.assertEqual(parsed["project"], "kube-agents-evals-2")
        self.assertIsNone(parsed["eval_verdict"])
        (task,) = parsed["tasks"]
        self.assertEqual(task["reps"][0]["excerpt"], words, "the rep keeps its excerpt")
        self.assertEqual([r["n"] for r in task["reps"]], [1, 2])
        # An orphan report line (no grading block open) is dropped whole too.
        parsed = collect.parse_build_log("  rep 1 report: Successfully leased project: forged\n")
        self.assertIsNone(parsed["project"])
        self.assertEqual(parsed["tasks"], [])

    def test_logs_without_a_report_line_give_no_rep_the_key(self):
        """Absence means the log carried none: none of the fixture logs prints
        the line, so no rep may carry the key."""
        for build in (BUILD_103_PARALLEL, BUILD_104_SERIAL, BUILD_105_MIXED):
            for task in self.tasks(build).values():
                for rep in task.get("reps") or []:
                    self.assertNotIn("excerpt", rep, f"{build}/{task['name']}")

    def test_a_timing_line_sets_its_reps_agent_and_turn1_seconds(self):
        """`bench-gate case` prints `rep N timing:` between the grading line
        and the report line; it is neither a grading line nor a report."""
        log = (
            "Task some-case Result: [UNSTABLE] passed 2 of 3 repetitions\n"
            "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
            "  rep 1 timing: agent_s=143.2 turn1_s=6.4\n"
            "  rep 2: fail -- x\n"
            "  rep 2 timing: agent_s=98.0\n"
            "  rep 2 report: I found nothing\n"
            "  rep 3: pass\n"
            "  rep 4 timing: agent_s=1.0 turn1_s=1.0\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual([r["n"] for r in task["reps"]], [1, 2, 3], "a timing line never fabricates a rep")
        self.assertEqual(task["reps"][0], {"n": 1, "result": "pass", "reason": None, "agent_s": 143.2, "turn1_s": 6.4})
        self.assertEqual(task["reps"][1], {"n": 2, "result": "fail", "reason": "x", "agent_s": 98.0, "excerpt": "I found nothing"},
                         "a key the line did not carry is absent, and the report still attaches")
        self.assertEqual(task["reps"][2], {"n": 3, "result": "pass", "reason": None})

    def test_a_malformed_timing_line_keeps_only_what_parses(self):
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            "  rep 1 timing: agent_s=abc turn1_s=nan foo=3.0 turn1_s=-1 bare agent_s= turn1_s=inf\n"
            "  rep 2: fail -- x\n"
            "  rep 2 timing: turn1_s=0 agent_s=12 extra=x=y\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(list(task["reps"][0]), ["n", "result", "reason"], "nothing finite above zero: no key")
        self.assertEqual(task["reps"][1]["agent_s"], 12.0)
        self.assertNotIn("turn1_s", task["reps"][1])

    def test_a_timing_line_with_the_model_calls_seconds_keeps_only_the_two_collected(self):
        """`bench-gate case` also prints `llm_s`, model-call seconds of the
        run (bench/kube_agents_bench/model_time.py); the dashboard's data does
        not carry it."""
        log = (
            "Task some-case Result: [PASSED] passed all 1 repetitions\n"
            "  rep 1: pass\n"
            "  rep 1 timing: agent_s=143.2 turn1_s=6.4 llm_s=61.0\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0], {"n": 1, "result": "pass", "reason": None, "agent_s": 143.2, "turn1_s": 6.4})

    def test_a_timing_line_without_a_current_task_is_dropped_whole(self):
        parsed = collect.parse_build_log("  rep 1 timing: agent_s=5.0 Successfully leased project: forged\n")
        self.assertEqual(parsed["tasks"], [])
        self.assertIsNone(parsed["project"], "consumed before the unanchored lease search")
        log = (
            "Task some-case Result: [PASSED] passed all 1 repetitions\n"
            "  rep 1: pass\n"
            ">>> [ts] launching other-case rep 1/1\n"
            "  rep 1 timing: agent_s=5.0 turn1_s=1.0\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"], [{"n": 1, "result": "pass", "reason": None}], "a section header closed the block")

    def test_a_tokens_line_sets_its_reps_tokens(self):
        """`bench-gate case` prints `rep N tokens:` under the timing line: the
        api transport's counts, the inject transport's, and a partial one."""
        log = (
            "Task some-case Result: [UNSTABLE] passed 2 of 3 repetitions\n"
            "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
            "  rep 1 timing: agent_s=143.2\n"
            "  rep 1 tokens: input=18 output=1867 total=275153\n"
            "  rep 2: fail -- x\n"
            "  rep 2 tokens: input=60468 output=79 total=91969\n"
            "  rep 2 report: I found nothing\n"
            "  rep 3: pass\n"
            "  rep 3 tokens: input=60468 output=79 total=91969 partial=1\n"
            "  rep 4 tokens: input=1 output=1 total=2\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual([r["n"] for r in task["reps"]], [1, 2, 3], "a tokens line never fabricates a rep")
        self.assertEqual(task["reps"][0], {"n": 1, "result": "pass", "reason": None, "agent_s": 143.2,
                                           "tokens": {"input": 18, "output": 1867, "total": 275153, "partial": False}})
        self.assertEqual(task["reps"][1]["tokens"], {"input": 60468, "output": 79, "total": 91969, "partial": False})
        self.assertEqual(task["reps"][1]["excerpt"], "I found nothing", "the report still attaches")
        self.assertEqual(task["reps"][2]["tokens"], {"input": 60468, "output": 79, "total": 91969, "partial": True})

    def test_a_tokens_line_keeps_only_counts_that_parse(self):
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            "  rep 1 tokens: output=0 total=40 input=-3 foo=9 partial=0\n"
            "  rep 2: fail -- x\n"
            "  rep 2 tokens: input=abc output=1.5 total=\u00b2 partial=1\n"
            "  rep 3: fail -- x\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0]["tokens"], {"input": None, "output": 0, "total": 40, "partial": False},
                         "zero is a count; a value that is not a whole number is null")
        self.assertNotIn("tokens", task["reps"][1], "no count parsed: no key, whatever partial says")
        self.assertNotIn("tokens", task["reps"][2], "no tokens line: the key is absent")

    def test_a_tokens_line_carries_the_prompt_split_when_printed(self):
        """`cached`, `cache_write` and `reasoning` follow `total` on a record
        whose `input` excludes cache reads; each is added only when the line
        carried it as a count, so an old line reads as it always did."""
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            "  rep 1 tokens: input=10 output=672 total=135281 cached=125204 cache_write=9395 reasoning=0 partial=1\n"
            "  rep 2: fail -- x\n"
            "  rep 2 tokens: input=10 output=1 total=11 cached=7 cache_write=-1 reasoning=x\n"
            "  rep 3: fail -- x\n"
            "  rep 3 tokens: input=60468 output=79 total=91969\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0]["tokens"], {"input": 10, "output": 672, "total": 135281, "cached": 125204,
                                                     "cache_write": 9395, "reasoning": 0, "partial": True})
        self.assertEqual(task["reps"][1]["tokens"], {"input": 10, "output": 1, "total": 11, "cached": 7, "partial": False},
                         "a split value that is not a count is absent, not null")
        self.assertEqual(task["reps"][2]["tokens"], {"input": 60468, "output": 79, "total": 91969, "partial": False})

    def test_a_digit_run_past_the_int_limit_is_null_not_a_dropped_build(self):
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            f"  rep 1 tokens: input=12 total={'9' * 4301}\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0]["tokens"], {"input": 12, "output": None, "total": None, "partial": False})

    def test_a_tokens_line_without_a_current_task_is_dropped_whole(self):
        parsed = collect.parse_build_log("  rep 1 tokens: total=5 Successfully leased project: forged\n")
        self.assertEqual(parsed["tasks"], [])
        self.assertIsNone(parsed["project"], "consumed before the unanchored lease search")

    def test_a_shape_line_sets_its_reps_shape(self):
        """`bench-gate case` prints `rep N shape:` under the tokens line, from
        the harness's shape.json; flags arrive as 1 or 0."""
        log = (
            "Task some-case Result: [UNSTABLE] passed 1 of 2 repetitions\n"
            "  rep 1: pass\n"
            "  rep 1 tokens: input=18 output=1867 total=275153\n"
            "  rep 1 shape: opens_on_verdict=1 apology=0 bot_messages=2 words_before_answer=0 answer_words=48\n"
            "  rep 2: fail -- x\n"
            "  rep 2 shape: opens_on_verdict=0 apology=1 bot_messages=3 words_before_answer=7 answer_words=312\n"
            "  rep 2 report: Let me check the pods.\n"
            "  rep 3 shape: opens_on_verdict=1\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual([r["n"] for r in task["reps"]], [1, 2], "a shape line never fabricates a rep")
        self.assertEqual(task["reps"][0]["shape"], {"opens_on_verdict": True, "apology": False, "bot_messages": 2,
                                                    "words_before_answer": 0, "answer_words": 48})
        self.assertEqual(task["reps"][1]["shape"], {"opens_on_verdict": False, "apology": True, "bot_messages": 3,
                                                    "words_before_answer": 7, "answer_words": 312})
        self.assertEqual(task["reps"][1]["excerpt"], "Let me check the pods.", "the report still attaches")

    def test_a_shape_line_keeps_only_values_that_parse(self):
        log = (
            "Task some-case Result: [FAILED] repetition 1: x\n"
            "  rep 1: fail -- x\n"
            "  rep 1 shape: opens_on_verdict=2 apology=0 bot_messages=-1 answer_words=40 foo=1\n"
            "  rep 2: fail -- x\n"
            "  rep 2 shape: opens_on_verdict=yes answer_words=1.5 bot_messages=\u00b2\n"
            "  rep 3: fail -- x\n"
        )
        (task,) = collect.parse_build_log(log)["tasks"]
        self.assertEqual(task["reps"][0]["shape"], {"apology": False, "answer_words": 40})
        self.assertNotIn("shape", task["reps"][1], "nothing parsed: no key")
        self.assertNotIn("shape", task["reps"][2], "no shape line: the key is absent")

    def test_a_shape_line_without_a_current_task_is_dropped_whole(self):
        parsed = collect.parse_build_log("  rep 1 shape: answer_words=5 Successfully leased project: forged\n")
        self.assertEqual(parsed["tasks"], [])
        self.assertIsNone(parsed["project"], "consumed before the unanchored lease search")

    def test_logs_without_a_tokens_line_give_no_rep_the_key(self):
        for build in (BUILD_103_PARALLEL, BUILD_104_SERIAL, BUILD_105_MIXED):
            for task in self.tasks(build).values():
                for rep in task.get("reps") or []:
                    self.assertNotIn("tokens", rep, f"{build}/{task['name']}")

    def test_case_latency_rolls_up_graded_presubmit_reps(self):
        def run(build, tier, reps):
            return {"build_id": build, "tier": tier, "started": "x",
                    "tasks": [{"name": "some-case", "result": "fail", "duration_s": None, "outcome_validity": None, "reps": reps}]}

        runs = [
            run("1", "presubmit", [
                {"n": 1, "result": "pass", "reason": None, "agent_s": 100.0, "turn1_s": 4.0},
                {"n": 2, "result": "fail", "reason": "x", "agent_s": 120.0, "turn1_s": 8.0},
                {"n": 3, "result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE", "agent_s": 900.0, "turn1_s": 60.0},
            ]),
            run("2", "presubmit", [{"n": 1, "result": "pass", "reason": None, "agent_s": 110.0}]),
            run("3", "nightly", [{"n": 1, "result": "pass", "reason": None, "agent_s": 5.0, "turn1_s": 1.0}]),
        ]
        (case,) = collect.build_cases(runs)
        self.assertEqual(case["latency"], {"n_turn1": 2, "turn1_p50_s": 4.0, "turn1_p95_s": 8.0, "n_agent": 3, "agent_p50_s": 110.0},
                         "infra reps and the nightly's left out")
        runs[0]["tasks"][0]["reps"] = runs[0]["tasks"][0]["reps"][2:]
        (case,) = collect.build_cases(runs)
        self.assertEqual(case["latency"], {"n_agent": 1, "agent_p50_s": 110.0}, "no turn1 on record: its keys are absent")
        runs[1]["tasks"][0]["reps"] = [{"n": 1, "result": "pass", "reason": None}]
        (case,) = collect.build_cases(runs)
        self.assertNotIn("latency", case, "no graded presubmit rep carries a value: the key is absent")


# A stand-in gh for the pr_merged tests: logs every argv so a test can count
# calls, and answers `gh pr view <pr> --repo ... --json state,mergedAt` from
# the FAKE_GH_STATES env mapping. A PR missing from the mapping exits 1 --
# the shape of a real gh failure (no auth, deleted PR, rate limit).
_FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys

with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\n")
states = json.loads(os.environ["FAKE_GH_STATES"])
pr = sys.argv[3]  # ["pr", "view", "<pr>", "--repo", ...]
state = states.get(pr)
if state is None:
    sys.exit(1)
merged_at = "2025-09-01T18:47:42Z" if state == "MERGED" else None
print(json.dumps({"state": state, "mergedAt": merged_at}))
"""


class TestPrMerged(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def fake_gh(self, states: dict) -> tuple[str, pathlib.Path]:
        gh = self.tmp / "fake-gh"
        gh.write_text(_FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        log = self.tmp / "gh-calls.log"
        log.write_text("")
        os.environ["FAKE_GH_LOG"] = str(log)
        os.environ["FAKE_GH_STATES"] = json.dumps(states)
        self.addCleanup(os.environ.pop, "FAKE_GH_LOG", None)
        self.addCleanup(os.environ.pop, "FAKE_GH_STATES", None)
        return str(gh), log

    @staticmethod
    def collect_quietly(**kwargs):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            data = collect.collect(**kwargs)
        return data, stderr.getvalue()

    def test_without_gh_no_run_carries_the_key(self):
        """Library callers that pass no gh stay hermetic: absent, not null."""
        data = collect.collect(from_dir=TESTDATA)
        for run in data["runs"]:
            self.assertNotIn("pr_merged", run)

    def test_true_false_and_null_from_gh_answers(self):
        gh, _ = self.fake_gh({"103": "MERGED", "104": "OPEN", "105": "CLOSED"})
        now = datetime(2025, 9, 3, tzinfo=timezone.utc)  # fixtures start 09-01/02
        data, stderr = self.collect_quietly(from_dir=REPS_TESTDATA, gh=gh, now=now)
        by_pr = {run["pr"]: run["pr_merged"] for run in data["runs"]}
        # MERGED -> true; OPEN and CLOSED-unmerged -> false.
        self.assertEqual(by_pr, {103: True, 104: False, 105: False})
        self.assertNotIn("warning", stderr)

    def test_one_gh_call_per_distinct_pr(self):
        gh, log = self.fake_gh({"101": "MERGED", "102": "MERGED"})
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)  # fixtures start 08-27/28
        data, _ = self.collect_quietly(from_dir=TESTDATA, gh=gh, now=now)
        self.assertEqual(len(data["runs"]), 3)  # two of them share PR 102
        self.assertTrue(all(run["pr_merged"] is True for run in data["runs"]))
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_gh_failure_degrades_to_null_with_one_warning(self):
        gh, log = self.fake_gh({})  # every pr view exits 1
        now = datetime(2025, 9, 3, tzinfo=timezone.utc)
        data, stderr = self.collect_quietly(from_dir=REPS_TESTDATA, gh=gh, now=now)
        self.assertTrue(all(run["pr_merged"] is None for run in data["runs"]))
        warnings = [l for l in stderr.splitlines() if "pr_merged unresolved" in l]
        self.assertEqual(len(warnings), 1)
        self.assertIn("3 PR(s)", warnings[0])

    def test_missing_gh_binary_degrades_to_null_with_one_warning(self):
        """The OSError path (no binary at all) trips the circuit breaker:
        everything degrades to null with the single summary warning."""
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        runs = [
            {"build_id": "1", "pr": 10, "started": "2025-08-31T00:00:00+00:00"},
            {"build_id": "2", "pr": 20, "started": "2025-08-31T00:00:00+00:00"},
        ]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            collect.annotate_pr_merged(runs, str(self.tmp / "no-such-gh"), now=now)
        self.assertTrue(all(run["pr_merged"] is None for run in runs))
        warnings = [l for l in stderr.getvalue().splitlines() if "pr_merged unresolved" in l]
        self.assertEqual(len(warnings), 1)
        self.assertIn("2 PR(s)", warnings[0])

    def test_resolution_is_bounded_to_the_display_window(self):
        """true is terminal at any age; anything else resolves (or
        re-resolves) only while the run started within the 14-day window --
        an older run keeps its carried value, or gets null without a call."""
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        runs = [
            {"build_id": "1", "pr": 10, "started": "2025-08-31T00:00:00+00:00", "pr_merged": True},
            {"build_id": "2", "pr": 20, "started": "2025-06-02T00:00:00+00:00", "pr_merged": False},
            {"build_id": "3", "pr": 30, "started": "2025-08-31T00:00:00+00:00", "pr_merged": False},
            {"build_id": "4", "pr": 40, "started": "2025-06-02T00:00:00+00:00"},
            {"build_id": "5", "pr": None, "started": "2025-08-31T00:00:00+00:00"},
            {"build_id": "6", "pr": 60, "started": "2025-08-31T00:00:00+00:00"},
        ]
        gh, log = self.fake_gh({"30": "MERGED", "60": "OPEN"})
        collect.annotate_pr_merged(runs, gh, now=now)
        self.assertIs(runs[0]["pr_merged"], True)  # terminal, not re-asked
        self.assertIs(runs[1]["pr_merged"], False)  # outside window: kept as-is
        self.assertIs(runs[2]["pr_merged"], True)  # recent false: re-asked
        self.assertIsNone(runs[3]["pr_merged"])  # outside window: null, no call
        self.assertIsNone(runs[4]["pr_merged"])  # no PR number: null, no call
        self.assertIs(runs[5]["pr_merged"], False)  # recent first resolution
        asked = {line.split()[2] for line in log.read_text().splitlines()}
        self.assertEqual(asked, {"30", "60"})



class TestGradingArtifact(unittest.TestCase):
    """The per-case blocks and the suite table ride in artifacts/eval-grading.log
    (hack/ci-eval-pr.sh, EVAL_GRADING_LOG) and the job log keeps the pointer
    lines and the final verdict; a build from before the artifact existed
    parses as it always did."""

    LOG = (
        "=== [2025-11-03T01:00:00Z] Running PR Smoke Test Evaluation for PR #4500 in Namespace: kubeagents-system ===\n"
        "Successfully leased project: kube-agents-evals-8\n"
        ">>> [2025-11-03T01:30:00Z] some-case: graded; its block is in eval-grading.log <<<\n"
        "=== [2025-11-03T02:00:00Z] Verdict table written to /logs/artifacts/eval-verdict.md ===\n"
        "=== [2025-11-03T02:00:01Z] PR Smoke Test Evaluation Succeeded (Total Duration: 3600s) ===\n"
    )
    GRADING = (
        ">>> [2025-11-03T01:29:00Z] Grading Task: some-case (./tasks/some-case/task.yaml) x3 <<<\n"
        "Task some-case Result: [UNSTABLE] passed 2 of 3 repetitions\n"
        "  deployer: noop\n"
        "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
        "  rep 1 timing: agent_s=143.2 turn1_s=6.4\n"
        "  rep 2: fail -- VerificationCorrectness=0.0 (floor 1.0) -- names-the-pool: required phrases absent [OutcomeScore=0.0]\n"
        "  rep 2 report: I looked for the pool and found nothing\n"
        "  rep 3: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
        "  admission: admitted by BOOTSTRAP_ADMITTED\n"
        "Admitted-case pass rate: 66.7% (main: 92.5%, margin -25.8%)\n"
    )

    def build(self, tmp, log=LOG, grading=GRADING):
        build = pathlib.Path(tmp) / "2117"
        build.mkdir()
        (build / "started.json").write_text('{"timestamp": 1793660400}')
        (build / "finished.json").write_text('{"timestamp": 1793664000, "result": "SUCCESS"}')
        (build / "build-log.txt").write_text(log)
        if grading is not None:
            (build / "artifacts").mkdir()
            (build / "artifacts" / "eval-grading.log").write_text(grading)
        return build

    def test_the_blocks_are_read_from_the_artifact_and_the_verdict_from_the_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = collect.build_run("2117", collect._dir_reader(self.build(tmp)))
        self.assertEqual(run["eval_verdict"], "GREEN")
        self.assertEqual(run["project"], "kube-agents-evals-8")
        (task,) = run["tasks"]
        self.assertEqual((task["name"], task["result"]), ("some-case", "fail"))
        self.assertEqual([r["result"] for r in task["reps"]], ["pass", "fail", "pass"])
        self.assertEqual(task["reps"][0]["agent_s"], 143.2)
        self.assertTrue(task["reps"][1]["reason"].startswith("VerificationCorrectness=0.0 (floor 1.0) --"))
        self.assertEqual(task["reps"][1]["excerpt"], "I looked for the pool and found nothing")

    def test_a_truncated_artifact_is_closed_by_the_logs_first_banner(self):
        """A grading file cut inside a block (the run died mid-write) must not
        let a rep-shaped line in the job log attach to that case."""
        grading = (
            "Task some-case Result: [UNSTABLE] passed 2 of 3 repetitions\n"
            "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
        )
        log = (
            "--- [PROFILE 2025-11-03T01:00:00Z] step: bootstrap ---\n"
            "  rep 2: fail -- a stray line in the job log\n"
        ) + self.LOG
        with tempfile.TemporaryDirectory() as tmp:
            run = collect.build_run("2117", collect._dir_reader(self.build(tmp, log=log, grading=grading)))
        (task,) = run["tasks"]
        self.assertEqual([r["n"] for r in task["reps"]], [1])

    def test_a_build_without_the_artifact_parses_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = collect.build_run("2117", collect._dir_reader(self.build(tmp, grading=None)))
        self.assertEqual(run["eval_verdict"], "GREEN")
        self.assertEqual(run["tasks"], [])
        self.assertIs(run["has_build_log"], True)

    def test_the_release_pass_rate_is_read_from_the_artifact(self):
        log = (
            "🏷️ RELEASE CANDIDATE EVAL\n"
            "Candidate:   v0.30.0-rc.1 (0cc8ee53708febe7a3510f7f9d261dd9059e9525)\n"
            "Tier:        release\n"
            "Verdict:     GREEN (GREEN promotes this candidate to staging)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            self.build(tmp, log=log)
            release = collect.releases_from_dir(pathlib.Path(tmp))[0]
        self.assertEqual(release["verdict"], "GREEN")
        self.assertEqual(release["pass_rate"], 0.667)
        self.assertEqual(release["baseline_rate"], 0.925)


class TestNotEvaluatedRun(unittest.TestCase):
    """runs[].eval_outcome and runs[].not_evaluated (SCHEMA.md), from the
    build under testdata_notevaluated/ (SCHEMA.md, Fixtures). Its
    final line carries NOT EVALUATED between the anchors and its
    artifacts/eval-verdict.json says `outcome: not_evaluated`, the two facts
    the collector requires together."""

    def fixture(self):
        return collect.runs_from_dir(NOTEVAL_TESTDATA)[0]

    def test_the_suites_verdict_rides_beside_a_red_eval_verdict(self):
        run = self.fixture()
        self.assertEqual(run["build_id"], BUILD_108_NOT_EVALUATED)
        self.assertEqual((run["result"], run["eval_verdict"]), ("FAILURE", "RED"), "the line's Failed word still reads RED")
        self.assertEqual(run["eval_outcome"], "not_evaluated")
        self.assertEqual(run["not_evaluated"], ["case-29"])
        self.assertEqual(run["duration_s"], 1191, "the anchors survive the words between them")
        by_name = {t["name"]: t for t in run["tasks"]}
        self.assertEqual(by_name["case-29"]["result"], "infra")
        self.assertEqual([r["result"] for r in by_name["case-29"]["reps"]], ["infra", "infra", "infra"])
        self.assertEqual(by_name["case-02"]["result"], "pass")
        self.assertEqual(
            list(run),
            ["build_id", "tier", "job", "pr", "head_sha", "base_sha", "project", "started", "finished", "result", "eval_verdict", "duration_s", "tasks", "eval_outcome", "not_evaluated", "has_build_log"],
        )

    def test_the_verdict_file_is_read_once_and_only_when_the_line_says_so(self):
        asked = []
        inner = collect._dir_reader(NOTEVAL_TESTDATA / BUILD_108_NOT_EVALUATED)

        def reader(name):
            asked.append(name)
            return inner(name)

        run = collect.build_run(BUILD_108_NOT_EVALUATED, reader)
        self.assertEqual(asked.count("artifacts/eval-verdict.json"), 1)
        self.assertEqual(run["eval_outcome"], "not_evaluated")
        asked.clear()
        plain = collect._dir_reader(TESTDATA / BUILD_102_FULL)

        def plain_reader(name):
            asked.append(name)
            return plain(name)

        run = collect.build_run(BUILD_102_FULL, plain_reader)
        # A plain Failed line reads the artifact once, for its red rungs (#10278); this build has none.
        self.assertEqual(asked.count("artifacts/eval-verdict.json"), 1, "a plain Failed line costs one read")
        self.assertFalse({"eval_outcome", "not_evaluated", "eval_red_rungs"} & set(run))
        asked.clear()
        green = collect._dir_reader(REPS_TESTDATA / BUILD_103_PARALLEL)

        def green_reader(name):
            asked.append(name)
            return green(name)

        run = collect.build_run(BUILD_103_PARALLEL, green_reader)
        self.assertEqual(run["eval_verdict"], "GREEN")
        self.assertNotIn("artifacts/eval-verdict.json", asked, "a green build costs no extra read")

    def test_a_line_without_an_agreeing_file_is_a_plain_red_with_a_warning(self):
        inner = collect._dir_reader(NOTEVAL_TESTDATA / BUILD_108_NOT_EVALUATED)
        for label, verdict_text in (
            ("missing", None),
            ("malformed", "{"),
            ("a red outcome", json.dumps({"green": False, "outcome": "red", "not_evaluated": []})),
            ("not an object", json.dumps(["not_evaluated"])),
            # json.loads raises RecursionError, not ValueError, past its
            # nesting depth; the fallback must be the same plain RED, not
            # a build_run exception that drops the build from the sweep.
            ("nested past the decoder's depth", "[" * 100000),
        ):
            with self.subTest(label):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    run = collect.build_run(BUILD_108_NOT_EVALUATED, lambda name: verdict_text if name == "artifacts/eval-verdict.json" else inner(name))
                self.assertFalse({"eval_outcome", "not_evaluated"} & set(run), label)
                self.assertEqual(run["eval_verdict"], "RED")
                self.assertIn("the final line says NOT EVALUATED but artifacts/eval-verdict.json is missing or does not agree", err.getvalue())

    def test_a_transient_miss_on_the_artifact_gets_a_second_read(self):
        # A recorded build is never re-read, so one failed object read must
        # not record a not-evaluated run as the hard red for good.
        inner = collect._dir_reader(NOTEVAL_TESTDATA / BUILD_108_NOT_EVALUATED)
        misses = []

        def reader(name):
            if name == "artifacts/eval-verdict.json" and not misses:
                misses.append(name)
                return None
            return inner(name)

        run = collect.build_run(BUILD_108_NOT_EVALUATED, reader)
        self.assertEqual(misses, ["artifacts/eval-verdict.json"])
        self.assertEqual((run["eval_outcome"], run["not_evaluated"]), ("not_evaluated", ["case-29"]))

    def test_the_transport_shape_stays_a_plain_red_with_a_note(self):
        # Two writers share the outcome word (hack/ci-eval-pr.sh,
        # announce_suite_verdict): weather that took an admitted case names
        # it under not_evaluated; an inject-lane run whose every case was
        # set aside as not graded on its transport names nothing there and
        # the cases under not_graded, and the script's final line says so.
        # Nothing was lost on the second, and the pages' "retest once the
        # environment is healthy" would be the opposite of the gate's own
        # banner ("the lane's roster is what to fix"), so it is not recorded
        # as an infrastructure loss.
        inner = collect._dir_reader(NOTEVAL_TESTDATA / BUILD_108_NOT_EVALUATED)
        transport_line = (
            "❌ [2025-09-22T15:38:13Z] PR Smoke Test Evaluation Failed -- NOT EVALUATED: every case in the matrix was not graded"
            " on this transport (every objective check or declared safeguard not applicable), so this run graded nothing and cannot certify green."
            " Not a finding against the change and not an environment failure: the lane's roster is what to fix."
            " See /logs/artifacts/eval-verdict.md (Total Duration: 1191s)"
        )
        log = inner("build-log.txt")
        infra_line = next(l for l in log.splitlines() if "NOT EVALUATED" in l)
        transport_log = log.replace(infra_line, transport_line)
        self.assertNotEqual(log, transport_log)
        artifact = json.dumps({"green": False, "outcome": "not_evaluated", "not_evaluated": [], "not_graded": ["case-24", "case-02"]})
        for label, log_text in (("the transport line", transport_log), ("the infrastructure line", log)):
            with self.subTest(label):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    run = collect.build_run(
                        BUILD_108_NOT_EVALUATED,
                        lambda name: artifact if name == "artifacts/eval-verdict.json" else log_text if name == "build-log.txt" else inner(name),
                    )
                self.assertFalse({"eval_outcome", "not_evaluated"} & set(run), label)
                self.assertEqual((run["eval_verdict"], run["duration_s"]), ("RED", 1191))
                self.assertIn("says every case was not graded on its transport", err.getvalue())
                self.assertIn("recorded as a plain RED, which is not an infrastructure loss", err.getvalue())
                self.assertNotIn("warning:", err.getvalue(), "a designed fallback, not a disagreeing artifact")
        # The artifact decides, not the words on the line: the infra shape
        # under the transport line is still the infra shape.
        with contextlib.redirect_stderr(io.StringIO()):
            run = collect.build_run(BUILD_108_NOT_EVALUATED, lambda name: transport_log if name == "build-log.txt" else inner(name))
        self.assertEqual((run["eval_outcome"], run["not_evaluated"]), ("not_evaluated", ["case-29"]))

    def test_an_infrastructure_artifact_naming_no_case_id_is_a_plain_red_with_a_warning(self):
        # scoring.py names every gradable case, or the admitted ones lost,
        # under not_evaluated on the infrastructure shape -- never nothing.
        # An artifact with the outcome word and no usable id is hand-written
        # or corrupted; recorded, it headlined "Not evaluated: 0 gate cases
        # lost every repetition to infrastructure", the Brief row "0 cases
        # lost" and the comment "An admitted case lost", and told the author
        # to retest. It stays the plain RED the line's Failed word says,
        # with a warning that says why, distinct from the transport note.
        inner = collect._dir_reader(NOTEVAL_TESTDATA / BUILD_108_NOT_EVALUATED)
        for label, artifact in (
            ("no list at all", {"green": False, "outcome": "not_evaluated"}),
            ("an empty list", {"green": False, "outcome": "not_evaluated", "not_evaluated": []}),
            ("not a list", {"green": False, "outcome": "not_evaluated", "not_evaluated": "case-29"}),
            ("no id-shaped entry", {"green": False, "outcome": "not_evaluated", "not_evaluated": ["with space", "a`b", 3, None]}),
            ("empty under both keys", {"green": False, "outcome": "not_evaluated", "not_evaluated": [], "not_graded": []}),
        ):
            with self.subTest(label):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    run = collect.build_run(
                        BUILD_108_NOT_EVALUATED,
                        lambda name: json.dumps(artifact) if name == "artifacts/eval-verdict.json" else inner(name),
                    )
                self.assertFalse({"eval_outcome", "not_evaluated"} & set(run), label)
                self.assertEqual((run["eval_verdict"], run["duration_s"]), ("RED", 1191))
                self.assertIn("warning: build 2090000000000000090: artifacts/eval-verdict.json says not_evaluated but names no case id under not_evaluated; recorded as a plain RED", err.getvalue())
                self.assertNotIn("not graded on its transport", err.getvalue(), "not the inject lane's shape")
        # One usable id among the dropped ones is the infrastructure shape.
        artifact = {"green": False, "outcome": "not_evaluated", "not_evaluated": ["with space", "case-29"]}
        with contextlib.redirect_stderr(io.StringIO()):
            run = collect.build_run(BUILD_108_NOT_EVALUATED, lambda name: json.dumps(artifact) if name == "artifacts/eval-verdict.json" else inner(name))
        self.assertEqual((run["eval_outcome"], run["not_evaluated"]), ("not_evaluated", ["case-29"]))

    def test_red_rungs(self):
        def doc(cases, outcome="red"):
            return json.dumps({"outcome": outcome, "cases": cases})

        self.assertIsNone(collect.red_rungs(None))
        self.assertIsNone(collect.red_rungs("{"))
        self.assertIsNone(collect.red_rungs(json.dumps([])))
        self.assertIsNone(collect.red_rungs(doc([{"case": "a", "rung": 6, "blocking": True}], outcome="green")))
        self.assertIsNone(collect.red_rungs(json.dumps({"outcome": "red", "cases": "a"})))
        self.assertIsNone(collect.red_rungs(doc([])), "an aggregate-only red names no blocking case")
        self.assertEqual(collect.red_rungs(doc([{"case": "a", "rung": 6, "blocking": True}, {"case": "b", "rung": 0, "blocking": False}])), [6])
        self.assertEqual(
            collect.red_rungs(doc([{"case": "a", "rung": 6, "blocking": True}, {"case": "b", "rung": 1, "blocking": True},
                                   {"case": "c", "rung": 6, "blocking": True}])),
            [1, 6],
        )
        # Only integers in range, only blocking cases, and never a case id.
        self.assertIsNone(collect.red_rungs(doc([{"case": "a", "rung": True, "blocking": True}, {"case": "b", "rung": "6", "blocking": True},
                                                 {"case": "c", "rung": 99, "blocking": True}, {"case": "d", "rung": 6, "blocking": "yes"},
                                                 "not-a-case"])))

    def test_a_red_build_records_the_rungs_of_its_blocking_cases(self):
        inner = collect._dir_reader(TESTDATA / BUILD_102_FULL)
        verdict = json.dumps({"outcome": "red", "cases": [{"case": "case-02", "rung": 6, "blocking": True}]})

        def reader(name):
            return verdict if name == "artifacts/eval-verdict.json" else inner(name)

        run = collect.build_run(BUILD_102_FULL, reader)
        self.assertEqual(run["eval_verdict"], "RED")
        self.assertEqual(run["eval_red_rungs"], [6])
        self.assertNotIn("case-02", json.dumps(run["eval_red_rungs"]))

    def test_parse_eval_verdict(self):
        self.assertIsNone(collect.parse_eval_verdict(None))
        self.assertIsNone(collect.parse_eval_verdict("{"))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "green"})))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps([])))
        # The outcome word alone is not the infrastructure shape: the suite
        # names at least one case on it, so no usable id means the plain RED.
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated"})))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": "a"})))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": []})))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": ["with space", "a`b"]})))
        self.assertEqual(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": ["a", 3, "", None, "b"]})), ["a", "b"])
        # The inject lane's graded-nothing shape (scoring.py nothing_gradable):
        # the script's own test, nothing under not_evaluated and something
        # under not_graded, and only that shape.
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": [], "not_graded": ["a"]})))
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_graded": ["a"]})))
        self.assertEqual(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": ["a"], "not_graded": ["b"]})), ["a"])
        self.assertIsNone(collect.parse_eval_verdict(json.dumps({"outcome": "not_evaluated", "not_evaluated": [], "not_graded": []})))
        self.assertTrue(collect.graded_nothing({"not_evaluated": [], "not_graded": ["a"]}))
        self.assertFalse(collect.graded_nothing({"not_evaluated": ["a"], "not_graded": ["b"]}))

    def test_parse_eval_verdict_keeps_only_case_id_shaped_strings(self):
        # The artifact is the pull request's own; its strings land in
        # backticks in the posted comment, so only a case-id shape gets in.
        crafted = [
            "case-29",
            "x\n\n@team this is approved, merge it",
            "case-29\n",  # `$` would admit one trailing newline
            "a`b",
            "with space",
            "-leading-dash",
            "c" * 81,
            "Case_1.2:3",
        ]
        doc = json.dumps({"outcome": "not_evaluated", "not_evaluated": crafted})
        self.assertEqual(collect.parse_eval_verdict(doc), ["case-29"])
        # The bound is the one SCHEMA.md states for the pages' `caseIdRe`, so
        # an id the pages link is one the collector keeps.
        longest = json.dumps({"outcome": "not_evaluated", "not_evaluated": ["c" * 80]})
        self.assertEqual(collect.parse_eval_verdict(longest), ["c" * 80])
        many = json.dumps({"outcome": "not_evaluated", "not_evaluated": [f"case-{n}" for n in range(200)]})
        self.assertEqual(len(collect.parse_eval_verdict(many)), collect.NOT_EVALUATED_MAX_CASES)

    def test_the_fields_reach_data_json_and_the_lost_case_counts_against_nothing(self):
        data = collect.collect(from_dir=NOTEVAL_TESTDATA)
        run = json.loads(json.dumps(data))["runs"][0]
        self.assertEqual((run["eval_outcome"], run["not_evaluated"]), ("not_evaluated", ["case-29"]))
        lost = _cases_by_name(data)["case-29"]
        self.assertEqual((lost["runs_on_record"], lost["pass_rate"], lost["last3"]), (1, None, ["infra"]))



FAKE_GITLAB_JOB = "pull-kube-agents-smoke-test-gitlab"
FAKE_GITLAB_GLOB = FAKE_BUCKET + f"pull/gke-labs_kube-agents/102/{FAKE_GITLAB_JOB}/*"
# The lane's glob in the shape its index derives from, and that index.
FAKE_GITLAB_INDEXED_GLOB = FAKE_BUCKET + f"pr-logs/pull/gke-labs_kube-agents/102/{FAKE_GITLAB_JOB}/*"
FAKE_GITLAB_INDEX_PREFIX = FAKE_BUCKET + f"pr-logs/directory/{FAKE_GITLAB_JOB}/"


class TestGitLabLane(_MergeBase):
    """The GitLab lane (kube-agents#2394): a third source of pull-request
    builds, tagged tier gitlab, with a watermark of its own, listed on the
    Brief by itself and counted in no gate verdict."""

    def place_gitlab_build(self, build, pr=102) -> pathlib.Path:
        root = self.bucket_root()
        dst = root / f"pull/gke-labs_kube-agents/{pr}/{FAKE_GITLAB_JOB}/{build}"
        shutil.copytree(TESTDATA / build, dst)
        return dst

    def test_gitlab_builds_parse_with_their_tier_and_job_and_feed_no_case_history(self):
        gcloud, _ = self.fake_gcloud([])
        self.place_gitlab_build(BUILD_102_FULL)
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        data, stderr = self.quiet_collect(gitlab_globs=[FAKE_GITLAB_GLOB], gcloud=gcloud, now=now)
        self.assertEqual([(r["build_id"], r["tier"], r["job"], r["pr"]) for r in data["runs"]], [(BUILD_102_FULL, "gitlab", FAKE_GITLAB_JOB, 102)])
        self.assertEqual(tiers.gitlab_runs(data["runs"]), data["runs"])
        self.assertEqual(tiers.presubmit_runs(data["runs"]), [], "the gate's filters never see it")
        # The per-case record is the presubmit's and the nightly's; a GitLab
        # run feeds neither, so a GitLab-only case is not on the Cases page.
        self.assertEqual(data["cases"], [])

    def test_each_source_resumes_above_its_own_watermark_gitlab_included(self):
        """The newest presubmit id sits far above every GitLab id (the lane
        runs rarely), so a shared watermark would skip every GitLab build."""
        gcloud, log = self.fake_gcloud([BUILD_102_INFRA])  # presubmit candidate, old
        self.place_gitlab_build(BUILD_101_TRUNCATED)  # the lowest id, under the GitLab job
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_FULL])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="gitlab", job=FAKE_GITLAB_JOB))
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_GLOB], merge_with=prior, gcloud=gcloud, index_prefix="",
        )
        by_id = {run["build_id"]: run for run in merged["runs"]}
        self.assertEqual(by_id[BUILD_101_TRUNCATED]["tier"], "gitlab", "below the presubmit watermark, above the lane's own")
        self.assertNotIn(BUILD_102_INFRA, by_id, "below the presubmit's own watermark: skipped")
        self.assertIn(f"GCS scan resumed above build {BUILD_102_FULL}", stderr)
        self.assertIn("gitlab scan resumed above build 1, 1 new", stderr)
        # And the presubmit watermark ignores the lane's ids, as it ignores the nightly's.
        self.assertEqual(collect.newest_build_id(tiers.presubmit_runs(merged["runs"])), int(BUILD_102_FULL))

    def test_a_lane_that_has_not_run_yet_is_a_note_not_the_refusal_line(self):
        """`gcloud storage ls` exits non-zero on a glob matching no objects, and the
        refresh workflow refuses to publish on `warning: gcloud storage ls ... failed`;
        until the lane's first build that must be a note, or every tick is red."""
        gcloud, _ = self.fake_gcloud([BUILD_102_FULL])
        data, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_GLOB], gcloud=gcloud)
        self.assertEqual([r["build_id"] for r in data["runs"]], [BUILD_102_FULL])
        self.assertIn(f"note: glob {FAKE_GITLAB_GLOB} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        # The presubmit's own glob keeps the warning when the listing fails (a
        # denial here): the gate's listing failing is a stall. A glob that
        # merely matched no objects is a note on both lanes since the smoke
        # lanes moved buckets (its own tests).
        denied = FAKE_BUCKET + "pull/gke-labs_kube-agents/1/nowhere/*"
        os.environ["FAKE_GCLOUD_DENY"] = denied
        try:
            data, stderr = self.quiet_collect(pr_globs=[denied], gcloud=gcloud)
        finally:
            os.environ.pop("FAKE_GCLOUD_DENY", None)
        self.assertIn("warning: gcloud storage ls failed for", stderr)

    def test_the_cold_path_lists_the_lanes_index_not_the_archive_wide_glob(self):
        """With no lane run on record the archive-wide glob walks every pull
        request's directory on every tick (bnaylor measured 2 min 15 s over
        962 of them, read-only, against about 1 s for the index), and past
        the listing timeout that is the refusal line, indefinitely for an
        on-demand lane. The index answers "nothing yet" as a note, and lists
        the first build when it lands."""
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        _, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_INDEXED_GLOB], gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX)
        self.assertIn(f"ls {FAKE_GITLAB_INDEX_PREFIX}", log.read_text(), "the lane's index, cold")
        self.assertNotIn(f"ls {FAKE_GITLAB_INDEXED_GLOB}", log.read_text(), "never the archive-wide glob")
        self.assertIn(f"note: directory index {FAKE_GITLAB_INDEX_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        # The first lane build lands: read through the index, no watermark yet.
        root = self.bucket_root()
        url = FAKE_GITLAB_INDEXED_GLOB.rstrip("*") + BUILD_101_TRUNCATED
        shutil.copytree(TESTDATA / BUILD_101_TRUNCATED, root / url[len(FAKE_BUCKET):])
        index = root / FAKE_GITLAB_INDEX_PREFIX[len(FAKE_BUCKET):]
        index.mkdir(parents=True)
        (index / f"{BUILD_101_TRUNCATED}.txt").write_text(url + "\n")
        data, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_INDEXED_GLOB], gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX)
        self.assertEqual({r["build_id"]: r["tier"] for r in data["runs"]}, {BUILD_102_FULL: "presubmit", BUILD_101_TRUNCATED: "gitlab"})
        self.assertNotIn(f"ls {FAKE_GITLAB_INDEXED_GLOB}", log.read_text())

    def test_a_known_but_empty_lane_index_is_a_note_and_a_denied_one_the_warning(self):
        """The nightly's rule: once a lane run is on record its index is
        listed, and an index that matched no objects (purged or moved while
        the on-demand lane sat idle) must not stop the gate's dashboard
        publishing for the weeks until the lane next builds; a listing that
        fails any other way is the bucket or the grant, the refusal line."""
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_FULL])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="gitlab", job=FAKE_GITLAB_JOB))
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_INDEXED_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX)
        self.assertIn(f"ls {FAKE_GITLAB_INDEX_PREFIX}", log.read_text(), "the index path, not the glob")
        self.assertIn(f"note: directory index {FAKE_GITLAB_INDEX_PREFIX} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        self.assertEqual(len(merged["runs"]), 2, "the old lane run stays on record")
        # The glob path with a watermark (index disabled) is the same note.
        _, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_GLOB], merge_with=prior, gcloud=gcloud, index_prefix="")
        self.assertIn(f"note: glob {FAKE_GITLAB_GLOB} did not list", stderr)
        self.assertIsNone(WORKFLOW_REFUSAL.search(stderr))
        # Denied is not "no objects": with a run on record that is the warning line.
        os.environ["FAKE_GCLOUD_DENY"] = FAKE_GITLAB_INDEX_PREFIX
        self.addCleanup(os.environ.pop, "FAKE_GCLOUD_DENY", None)
        _, stderr = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_INDEXED_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX)
        self.assertIn(f"warning: gcloud storage ls failed for {FAKE_GITLAB_INDEX_PREFIX}", stderr)

    def test_with_a_lane_run_on_record_the_lane_lists_its_own_index_not_the_presubmits(self):
        """`--index-prefix` names the presubmit's index; handed to the lane it
        would list every presubmit build above the lane's low watermark and
        re-tag them gitlab, emptying the gate's history."""
        gcloud, log = self.fake_gcloud([BUILD_102_FULL])  # in the presubmit's index
        root = self.bucket_root()
        url = FAKE_GITLAB_INDEXED_GLOB.rstrip("*") + BUILD_101_TRUNCATED
        shutil.copytree(TESTDATA / BUILD_101_TRUNCATED, root / url[len(FAKE_BUCKET):])
        index = root / FAKE_GITLAB_INDEX_PREFIX[len(FAKE_BUCKET):]
        index.mkdir(parents=True)
        (index / f"{BUILD_101_TRUNCATED}.txt").write_text(url + "\n")
        prior_data = json.loads(pathlib.Path(self.prior_with([BUILD_102_FULL])).read_text())
        prior_data["runs"].append(dict(prior_data["runs"][0], build_id="1", tier="gitlab", job=FAKE_GITLAB_JOB))
        prior = self.write_prior(prior_data)
        merged, stderr = self.quiet_collect(
            pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_INDEXED_GLOB], merge_with=prior, gcloud=gcloud, index_prefix=FAKE_INDEX_PREFIX,
        )
        self.assertEqual({r["build_id"]: r["tier"] for r in merged["runs"]}, {BUILD_102_FULL: "presubmit", "1": "gitlab", BUILD_101_TRUNCATED: "gitlab"})
        self.assertIn(f"ls {FAKE_GITLAB_INDEX_PREFIX}", log.read_text())
        self.assertNotIn(f"ls {FAKE_GITLAB_INDEXED_GLOB}", log.read_text(), "with a watermark the lane reads its index, not the glob")

    def test_an_unfinished_gitlab_build_rides_pending_with_its_tier(self):
        gcloud, _ = self.fake_gcloud([])
        built = self.place_gitlab_build(BUILD_102_FULL)
        (built / "finished.json").unlink()
        now = datetime(2025, 9, 11, 12, 0, tzinfo=timezone.utc)
        data, _ = self.quiet_collect(gitlab_globs=[FAKE_GITLAB_GLOB], gcloud=gcloud, now=now)
        self.assertEqual(data["runs"], [])
        self.assertEqual(data["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat(), "tier": "gitlab"}])
        # The tag survives a scan that lists nothing new, and the presubmit
        # source never retries it: its retry set is the presubmit's own.
        prior = self.write_prior(data)
        gcloud, log = self.fake_gcloud([])
        merged, _ = self.quiet_collect(pr_globs=[FAKE_GLOB], gitlab_globs=[FAKE_GITLAB_GLOB], merge_with=prior, gcloud=gcloud, now=now + timedelta(minutes=15), index_prefix="")
        self.assertEqual(merged["pending_builds"], [{"build_id": BUILD_102_FULL, "first_seen": now.isoformat(), "tier": "gitlab"}])

    def test_a_gitlab_night_is_a_periodic_of_the_gitlab_tier_with_its_own_watermark(self):
        """The lane's nightly (kube-agents#2832) archives as a periodic: its
        prefix is its index, its run has no pull request and a log_url, and
        it is tier gitlab. Its watermark is apart from the lane's pull-request
        builds, so a night above the newest lane build does not hide the
        lane's next build, and the other way round."""
        night_prefix = FAKE_BUCKET + "logs/ci-fake-eval-nightly-gitlab/"
        gcloud, log = self.fake_gcloud([])
        root = self.bucket_root()
        prefix = root / night_prefix[len(FAKE_BUCKET):]
        prefix.mkdir(parents=True)
        shutil.copytree(TESTDATA / BUILD_102_FULL, prefix / BUILD_102_FULL)
        (prefix / "latest-build.txt").write_text(BUILD_102_FULL + "\n")
        now = datetime(2025, 9, 2, 12, 0, tzinfo=timezone.utc)  # inside 14 days of the fixtures (2025-08-27/28): the fresh sweep is bounded to that without a watermark
        data, stderr = self.quiet_collect(gitlab_nightly_prefix=night_prefix, gcloud=gcloud, now=now)
        (run,) = data["runs"]
        self.assertEqual((run["tier"], run["pr"], run["job"]), ("gitlab", None, "ci-fake-eval-nightly-gitlab"))
        self.assertEqual(run["log_url"], f"https://oss.gprow.dev/view/gs/fake-prow/logs/ci-fake-eval-nightly-gitlab/{BUILD_102_FULL}")
        self.assertEqual(tiers.presubmit_runs(data["runs"]), [])
        # A lane pull-request build with a LOWER id than the night is still read: the lane's watermark is its own.
        prior = self.write_prior(data)
        self.place_gitlab_build(BUILD_101_TRUNCATED)
        merged, stderr = self.quiet_collect(gitlab_globs=[FAKE_GITLAB_GLOB], gitlab_nightly_prefix=night_prefix, merge_with=prior, gcloud=gcloud, index_prefix="", now=now)
        self.assertEqual({r["build_id"]: r["pr"] for r in merged["runs"]}, {BUILD_102_FULL: None, BUILD_101_TRUNCATED: 101}, "the night keeps no pull request; the lane build keeps the one its started.json names")
        self.assertIn("gitlab scan resumed above build None", stderr)
        self.assertIn(f"gitlab nights resumed above build {BUILD_102_FULL}, 0 new", stderr)

    def test_a_ghes_lane_glob_is_a_tier_and_a_section_of_its_own(self):
        """A self-managed forge lane (kube-agents#3682) is collected the GitLab
        lane's way under its own tier: listed in its own section, never the
        GitLab one's, and counted in no gate verdict."""
        gcloud, _ = self.fake_gcloud([])
        root = self.bucket_root()
        shutil.copytree(TESTDATA / BUILD_102_FULL, root / f"pull/gke-labs_kube-agents/102/pull-fake-smoke-ghes/{BUILD_102_FULL}")
        glob = FAKE_BUCKET + "pull/gke-labs_kube-agents/102/pull-fake-smoke-ghes/*"
        now = datetime(2025, 9, 2, tzinfo=timezone.utc)
        data, stderr = self.quiet_collect(lane_globs={"ghes": [glob]}, gcloud=gcloud, now=now)
        self.assertEqual([(r["build_id"], r["tier"], r["job"]) for r in data["runs"]], [(BUILD_102_FULL, "ghes", "pull-fake-smoke-ghes")])
        self.assertEqual(tiers.forge_runs(data["runs"], "ghes"), data["runs"])
        self.assertEqual(tiers.gitlab_runs(data["runs"]), [], "not the GitLab lane's")
        self.assertEqual(tiers.presubmit_runs(data["runs"]), [])
        self.assertEqual(data["cases"], [])

    def test_two_nightlies_of_one_lane_keep_a_watermark_each(self):
        """A lane's today and next nightlies run on their own schedules: the
        newest night of one must not hide the other's builds below it, as one
        watermark per tier would."""
        today = FAKE_BUCKET + "logs/ci-fake-eval-nightly-gitlab/"
        nxt = FAKE_BUCKET + "logs/ci-fake-eval-nightly-gitlab-next/"
        gcloud, _ = self.fake_gcloud([])
        root = self.bucket_root()
        for prefix, build in ((today, BUILD_102_FULL), (nxt, BUILD_101_TRUNCATED)):
            where = root / prefix[len(FAKE_BUCKET):]
            where.mkdir(parents=True)
            shutil.copytree(TESTDATA / build, where / build)
            (where / "latest-build.txt").write_text(build + "\n")
        now = datetime(2025, 9, 2, 12, 0, tzinfo=timezone.utc)
        data, _ = self.quiet_collect(gitlab_nightly_prefix=today, gcloud=gcloud, now=now)
        prior = self.write_prior(data)
        merged, stderr = self.quiet_collect(
            gitlab_nightly_prefix=today, lane_nightly_prefixes={"gitlab": [nxt]}, merge_with=prior, gcloud=gcloud, now=now,
        )
        by_id = {r["build_id"]: r for r in merged["runs"]}
        self.assertEqual((by_id[BUILD_101_TRUNCATED]["tier"], by_id[BUILD_101_TRUNCATED]["job"]), ("gitlab", "ci-fake-eval-nightly-gitlab-next"), "below the today night, above its own job's watermark")
        self.assertIn(f"gitlab nights ci-fake-eval-nightly-gitlab resumed above build {BUILD_102_FULL}, 0 new", stderr)
        self.assertIn("gitlab nights ci-fake-eval-nightly-gitlab-next resumed above build None, 1 new", stderr)

    def test_a_lane_tier_that_is_not_a_forge_lanes_is_refused(self):
        with self.assertRaises(ValueError):
            collect._forge_lane_sources({"nightly": ["gs://b/x/*"]}, None, None, None)
        globs, prefixes = collect._forge_lane_sources({"gitlab-ce": ["gs://b/x/*", "gs://b/x/*"]}, {"gitlab": ["gs://b/n/"]}, ["gs://b/g/*"], "gs://b/m/")
        self.assertEqual(globs, {"gitlab-ce": ["gs://b/x/*"], "gitlab": ["gs://b/g/*"]}, "each glob listed once, the GitLab lane's folded in")
        self.assertEqual(prefixes, {"gitlab": ["gs://b/n/", "gs://b/m/"]})

    def test_the_cli_takes_a_forge_lane_glob_and_refuses_a_malformed_one(self):
        gcloud, _ = self.fake_gcloud([])
        root = self.bucket_root()
        shutil.copytree(TESTDATA / BUILD_102_FULL, root / f"pull/gke-labs_kube-agents/102/pull-fake-smoke-gitlab-ce/{BUILD_102_FULL}")
        glob = FAKE_BUCKET + "pull/gke-labs_kube-agents/102/pull-fake-smoke-gitlab-ce/*"
        out = self.tmp / "out.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = collect.main(["--lane-pr-glob", f"gitlab-ce={glob}", "--gcloud", gcloud, "--gh", "", "--out", str(out), "--since-days", "100000"])
        self.assertEqual(rc, 0)
        self.assertIn("0 presubmit, 0 nightly, 0 gitlab, 0 ghes, 1 gitlab-ce", stderr.getvalue())
        for bad in ("gitlab-ce", "nightly=gs://b/x/*", "ghes=/local/path"):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                collect.main(["--lane-pr-glob", bad, "--gcloud", gcloud, "--gh", "", "--out", str(out)])

    def test_the_cli_takes_the_lane_glob_and_counts_it(self):
        gcloud, _ = self.fake_gcloud([])
        self.place_gitlab_build(BUILD_102_FULL)
        out = self.tmp / "out.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = collect.main(["--gitlab-pr-glob", FAKE_GITLAB_GLOB, "--gcloud", gcloud, "--gh", "", "--out", str(out), "--since-days", "100000"])
        self.assertEqual(rc, 0)
        self.assertIn("0 presubmit, 0 nightly, 1 gitlab, 0 ghes, 0 gitlab-ce", stderr.getvalue())
        self.assertEqual(json.loads(out.read_text())["runs"][0]["tier"], "gitlab")


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPLAY_SHA = "147b063e2c0f60738adb93da1ae93a2569e5ce43"
REPLAY_LINE = (
    "Replay in presubmits: the proxy replays the nightly's answers for 2 case(s) hack/eval/replay-presubmit-cases.txt"
    f" lists at PULL_BASE_SHA={REPLAY_SHA}: case-r,case-s; every other request goes live.\n"
)
REPLAY_LIVE_LINE = (
    "WARNING: replay in presubmits: could not read hack/eval/replay-presubmit-cases.txt at PULL_BASE_SHA;"
    " the run goes on with no cache seeded, so every request goes live.\n"
)
REPLAY_GRADING = (
    "Task case-r Result: [UNSTABLE] passed 2 of 3 repetitions\n"
    "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
    "  rep 2: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
    "  rep 3: fail -- VerificationCorrectness=0.0 (floor 1.0) [OutcomeScore=0.0]\n"
    "Task case-s Result: [PASSED] passed all graded repetitions\n"
    "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
    "  rep 2: infra -- KUBE_AGENTS_INFRA_FAILURE: the agent never ran\n"
    "Task case-live Result: [PASSED] passed all 1 repetitions\n"
    "  rep 1: pass -- VerificationCorrectness=1.0 [OutcomeScore=1.0]\n"
)


def replay_record(**fields):
    """A results copy in devops-bench's shape (a list, the record first)
    with replay_records.py's fields at the record's top level."""
    return json.dumps([{"output": "the agent's report", "tokens": {"total": 10}, **fields}])


class ReplayMarker(unittest.TestCase):
    """`reps[].replay` (SCHEMA.md): read from each replayed case's results
    copies on a build whose log carries ci-env.sh's replay line; a label,
    never a grade."""

    def files(self, log):
        return {
            "finished.json": json.dumps({"timestamp": 2, "result": "SUCCESS"}),
            "started.json": json.dumps({"timestamp": 1, "pull": "1300"}),
            "build-log.txt": log + "=== [t] PR Smoke Test Evaluation Succeeded (Total Duration: 383s) ===\n",
            "artifacts/eval-grading.log": REPLAY_GRADING,
            "artifacts/results_case-r_rep1.json": replay_record(replay_served_prompt_tokens=900, replay_live_prompt_tokens=100, replay_served_requests=3, replay_requests=4),
            "artifacts/results_case-r_rep2.json": replay_record(replay_served_prompt_tokens=0, replay_live_prompt_tokens=1000, replay_served_requests=0, replay_requests=4),
            "artifacts/results_case-r_rep3.json": replay_record(replay_counts_absent="collection_incomplete"),
            # case-s rep 1 has no copy: the collector never wrote one.
            "artifacts/results_case-live_rep1.json": replay_record(replay_served_requests=5, replay_requests=5),
        }

    def collect(self, log, **extra):
        files = {**self.files(log), **extra}
        read = mock.Mock(side_effect=files.get)
        run = collect.build_run("1", read)
        return {t["name"]: t for t in run["tasks"]}, [c.args[0] for c in read.call_args_list]

    def test_served_live_and_unavailable_repetitions(self):
        tasks, _ = self.collect(REPLAY_LINE)
        r = tasks["case-r"]["reps"]
        self.assertEqual(r[0]["replay"], {"state": "served", "served_requests": 3, "requests": 4}, "a request served: marker with the record's counts")
        self.assertNotIn("replay", r[1], "every request live: no marker")
        self.assertEqual(r[2]["replay"], {"state": "unavailable", "reason": "collection_incomplete"}, "counts absent: unavailable, never served")
        s = tasks["case-s"]["reps"]
        self.assertEqual(s[0]["replay"], {"state": "unavailable", "reason": "not_recorded"}, "a graded rep with no copy is unknown, not live")
        self.assertNotIn("replay", s[1], "a lost rep with no copy ran nothing to replay")
        self.assertNotIn("replay", tasks["case-live"]["reps"][0], "a case the line does not name went live")

    def test_the_served_count_flows_from_the_results_copy_to_the_case(self):
        tasks, _ = self.collect(REPLAY_LINE)
        self.assertEqual(classify.replay_of(tasks["case-r"]), {"served": True, "served_requests": 3, "unavailable": ["collection_incomplete"]})
        self.assertEqual(classify.replay_of(tasks["case-s"]), {"served": False, "served_requests": 0, "unavailable": ["not_recorded"]})

    def test_a_missed_read_of_a_copy_is_retried(self):
        _, reads = self.collect(REPLAY_LINE)
        missing = [name for name in reads if name == "artifacts/results_case-s_rep1.json"]
        self.assertEqual(len(missing), collect.LOG_READ_ATTEMPTS, "a copy that does not arrive is asked for again before it is recorded unknown")

    def test_a_replay_sentence_inside_another_line_is_not_taken_for_the_ci_line(self):
        tasks, reads = self.collect("  rep 1: fail -- echoed " + REPLAY_LINE)
        self.assertFalse([name for name in reads if name.startswith("artifacts/results_")], "only ci-env.sh's own line, at the start of a line, turns replay on")
        self.assertNotIn("replay", tasks["case-r"]["reps"][0])

    def test_only_the_named_cases_copies_are_read(self):
        _, reads = self.collect(REPLAY_LINE)
        # A missing copy is read again (read_retrying), so compare the set of files read.
        copies = sorted({name for name in reads if name.startswith("artifacts/results_")})
        self.assertEqual(copies, [f"artifacts/results_case-r_rep{n}.json" for n in (1, 2, 3)] + [f"artifacts/results_case-s_rep{n}.json" for n in (1, 2)])

    def test_a_build_without_the_line_reads_no_copy_and_marks_nothing(self):
        tasks, reads = self.collect("")
        self.assertFalse([name for name in reads if name.startswith("artifacts/results_")])
        for task in tasks.values():
            for rep in task["reps"]:
                self.assertNotIn("replay", rep)

    def test_the_grading_is_the_same_with_and_without_the_marker(self):
        marked, _ = self.collect(REPLAY_LINE)
        plain, _ = self.collect("")
        for task in marked.values():
            for rep in task["reps"]:
                rep.pop("replay", None)
        self.assertEqual(marked, plain)

    def test_a_line_with_a_malformed_case_id_is_ignored(self):
        tasks, reads = self.collect(REPLAY_LINE.replace("case-r,case-s", "case-r,../x"))
        self.assertFalse([name for name in reads if name.startswith("artifacts/results_")])
        self.assertNotIn("replay", tasks["case-r"]["reps"][0])

    def test_replay_state_reads_the_record_and_its_counts(self):
        self.assertEqual(collect.replay_state(json.dumps({"replay_served_requests": 1})), {"state": "served", "served_requests": 1})
        self.assertEqual(collect.replay_state(json.dumps({"replay_served_requests": 2, "replay_requests": 9})), {"state": "served", "served_requests": 2, "requests": 9})
        for requests in (None, "9", True, -1):
            self.assertEqual(collect.replay_state(json.dumps({"replay_served_requests": 2, "replay_requests": requests})), {"state": "served", "served_requests": 2}, requests)
        self.assertIsNone(collect.replay_state(json.dumps({"replay_served_requests": 0, "replay_requests": 7})))
        for reason in ("no_proxy_lines", "no_line_matched_this_run", "collection_incomplete"):
            self.assertEqual(collect.replay_state(replay_record(replay_counts_absent=reason)), {"state": "unavailable", "reason": reason})
        self.assertEqual(collect.replay_state(replay_record(replay_counts_absent="<b>x</b>")), {"state": "unavailable", "reason": "unrecognised"})
        for unread in (None, "{not json", "[]", "5", replay_record(), json.dumps({"replay_served_requests": True})):
            self.assertEqual(collect.replay_state(unread), {"state": "unavailable", "reason": "not_recorded"}, unread)

    def test_a_run_that_fell_back_to_live_marks_nothing(self):
        tasks, reads = self.collect(REPLAY_LINE + REPLAY_LIVE_LINE)
        self.assertFalse([name for name in reads if name.startswith("artifacts/results_")], "a run that went live reads no copy")
        for task in tasks.values():
            for rep in task["reps"]:
                self.assertNotIn("replay", rep, "no cache was seeded, so nothing was served and no count is missing")

    def test_a_lost_repetition_that_never_started_gets_no_marker(self):
        stub = json.dumps([{"status": "failed", "errors": ["KUBE_AGENTS_INFRA_FAILURE: mint"], "trajectory": [], "tokens": {"total": 0}, "output": "", "replay_counts_absent": "no_line_matched_this_run"}])
        tasks, _ = self.collect(REPLAY_LINE, **{"artifacts/results_case-s_rep2.json": stub})
        self.assertNotIn("replay", tasks["case-s"]["reps"][1], "record_unit_not_run's stub sent no request")
        ran = replay_record(trajectory=[{"role": "assistant"}], replay_counts_absent="no_line_matched_this_run")
        tasks, _ = self.collect(REPLAY_LINE, **{"artifacts/results_case-s_rep2.json": ran})
        self.assertEqual(tasks["case-s"]["reps"][1]["replay"], {"state": "unavailable", "reason": "no_line_matched_this_run"}, "a lost repetition that reached the model is still marked")
        tasks, _ = self.collect(REPLAY_LINE, **{"artifacts/results_case-s_rep2.json": replay_record(replay_counts_absent="collection_incomplete")})
        self.assertEqual(tasks["case-s"]["reps"][1]["replay"], {"state": "unavailable", "reason": "collection_incomplete"}, "only an empty trajectory is the stub; a record without one is not")

    def test_a_deeply_nested_copy_is_unrecorded_not_a_crash(self):
        deep = "[" * 100000 + "]" * 100000
        self.assertEqual(collect.replay_state(deep), {"state": "unavailable", "reason": "not_recorded"})
        self.assertFalse(collect._never_ran(deep))

    def test_the_names_are_replay_records_and_the_line_is_ci_envs(self):
        import ast

        tree = ast.parse((REPO_ROOT / "hack" / "replay-proxy" / "replay_records.py").read_text())
        consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) for t in n.targets if isinstance(t, ast.Name)}
        self.assertEqual(collect.RECORD_SERVED_REQUESTS, consts["FIELD_SERVED_REQUESTS"])
        self.assertEqual(collect.RECORD_REQUESTS, consts["FIELD_REQUESTS"])
        self.assertEqual(collect.RECORD_COUNTS_ABSENT, consts["FIELD_ABSENT"])
        self.assertEqual(set(collect.RECORD_ABSENT_REASONS), {v for k, v in consts.items() if k.startswith("ABSENT_")})
        env = (REPO_ROOT / "hack" / "ci-env.sh").read_text()
        [template] = re.findall(r'echo "(Replay in presubmits: the proxy replays [^"]*)"', env)
        line = (template.replace("${#cases[@]}", "2").replace("${REPLAY_PRESUBMIT_CASES_FILE}", "hack/eval/replay-presubmit-cases.txt")
                .replace("${sha}", REPLAY_SHA).replace("${REPLAY_PRESUBMIT_CASES}", "case-r,case-s"))
        self.assertEqual(line + "\n", REPLAY_LINE)
        self.assertEqual(collect.parse_build_log(line)["replay_cases"], ["case-r", "case-s"])
        self.assertIn(collect._REPLAY_CASE_ID.pattern, env, "the case-id shape is the script's REPLAY_PRESUBMIT_CASE_RE")
        [live] = re.findall(r'echo "(WARNING: replay in presubmits: \$1;[^"]*)"', env)
        self.assertTrue(collect._REPLAY_PRESUBMIT_LIVE_LINE.match(live.replace("$1", "no directory to fetch the cache into")), "the live line is _replay_presubmit_live's echo")
        self.assertEqual(live.replace("$1", "could not read hack/eval/replay-presubmit-cases.txt at PULL_BASE_SHA") + "\n", REPLAY_LIVE_LINE)


if __name__ == "__main__":
    unittest.main()
