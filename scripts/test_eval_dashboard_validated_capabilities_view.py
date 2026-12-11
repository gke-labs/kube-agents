"""validated_capabilities_view: the private page of the newest graded release, refreshed nightly.

The view reads the same lane record as validated_capabilities_list and grades the
newest release the lane has graded (not the newest tag: tags ship daily, the lane
runs weekly). It lives in the dashboard bucket behind auth, so it shows each case's
tallies; its `validated` ids are exactly the list's. The ci-health tick asks
`due` every 15 minutes and refreshes once a day.
"""

import contextlib
import html.parser
import io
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
from eval_dashboard import validated_capabilities_view as vcv

import test_eval_dashboard_validated_capabilities_list as lane

JOB, OTHER_JOB, LOGS = lane.JOB, lane.OTHER_JOB, lane.LOGS
COMMIT, RELEASE, OLDER_RELEASE = lane.COMMIT, lane.RELEASE, lane.OLDER_RELEASE
rep, passes, fails, partial_passes, SAFETY_VIOLATION = lane.rep, lane.passes, lane.fails, lane.partial_passes, lane.SAFETY_VIOLATION

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
NOW_ARG = "2026-12-11T06:00:00Z"


def release_file(release, commit=COMMIT):
    return json.dumps({"release": release, "commit": commit, "registry": "ghcr.io/gke-labs/kube-agents"})


class NewestGradedReleaseTest(unittest.TestCase):
    def setUp(self):
        self.bucket = lane.FakeBucket()

    def newest(self):
        return vcv.newest_graded_release(jobs=(JOB, OTHER_JOB), logs_root=LOGS, runner=self.bucket)

    def test_the_newest_build_with_a_release_file_names_the_release(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(JOB, 11, OLDER_RELEASE, {"a": passes(3)})
        self.assertEqual(self.newest(), (RELEASE, COMMIT))

    def test_a_build_that_graded_nothing_is_passed_over(self):
        # The Sunday backup that found Saturday's run complete writes no release file.
        self.bucket.add(JOB, 12, None, finished=True, verdict=None)
        self.bucket.add(JOB, 11, RELEASE, {"a": passes(3)})
        self.assertEqual(self.newest(), (RELEASE, COMMIT))

    def test_the_highest_version_across_jobs_wins_compared_by_number(self):
        self.bucket.add(JOB, 20, "0.9.0", {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 5, "0.10.0", {"b": passes(3)})
        self.assertEqual(self.newest()[0], "0.10.0")

    def test_a_release_name_that_is_not_dotted_decimal_is_an_error(self):
        # The lane grades GA releases only; a name it cannot order must not be passed over in silence.
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, "0.48.0-rc.1", {"b": passes(3)})
        with self.assertRaises(vcl.FetchError):
            self.newest()

    def test_two_jobs_naming_one_release_with_two_commits_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.add(OTHER_JOB, 7, RELEASE, {"b": passes(3)})
        self.bucket.raw[(OTHER_JOB, "7", "release-under-test.json")] = release_file(RELEASE, commit="other")
        with self.assertRaises(vcl.FetchError):
            self.newest()

    def test_no_release_file_in_any_job_is_an_error(self):
        self.bucket.add(JOB, 12, None, finished=True, verdict=None)
        with self.assertRaises(vcl.FetchError):
            self.newest()

    def test_a_failed_listing_is_an_error(self):
        self.bucket.add(JOB, 12, RELEASE, {"a": passes(3)})
        self.bucket.fail_ls.add(f"{LOGS}/{OTHER_JOB}/")
        with self.assertRaises(vcl.FetchError):
            self.newest()


class GitRepo:
    """A throwaway repository with one commit at a known time."""

    WHEN = "2026-12-04T17:30:00+00:00"

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        env = {"GIT_AUTHOR_DATE": self.WHEN, "GIT_COMMITTER_DATE": self.WHEN}
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgSign=false"]
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "release"], check=True, env={**_path_env(), **env})
        self.commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def close(self):
        self._tmp.cleanup()


def _path_env():
    return {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}


class CommitTimeTest(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)

    def test_the_commit_time_is_read_from_the_checkout_with_its_zone(self):
        when = vcv.commit_time(self.repo.commit, self.repo.root)
        self.assertEqual(when, datetime(2026, 12, 4, 17, 30, tzinfo=timezone.utc))
        self.assertIsNotNone(when.tzinfo)

    def test_a_commit_the_checkout_does_not_hold_is_an_error(self):
        with self.assertRaises(vcl.FetchError):
            vcv.commit_time("0" * 40, self.repo.root)


class ViewTest(unittest.TestCase):
    def setUp(self):
        self.lane = lane.LaneDir()
        self.addCleanup(self.lane.close)

    def view(self, release=RELEASE):
        return vcv.view(vcl.read_lane(self.lane.root), release, NOW)

    def tallies(self, release=RELEASE):
        return {t["case"]: t for t in self.view(release)["cases"]}

    def test_validated_is_exactly_the_lists_cases(self):
        self.lane.build(1, cases={"a": passes(8) + fails(2), "b": passes(7) + fails(3), "c": passes(10) + [SAFETY_VIOLATION]})
        self.lane.build(2, job=OTHER_JOB, cases={"d": (passes(10), True), "e": passes(3)})
        builds = vcl.read_lane(self.lane.root)
        doc = self.view()
        self.assertEqual(doc["validated"], vcl.validated_list(builds, RELEASE)["cases"])
        self.assertEqual(doc["validated"], ["a"])
        self.assertEqual({t["case"]: t["validated"] for t in doc["cases"]}, {"a": True, "b": False, "c": False, "d": False, "e": False})

    def test_the_view_names_the_release_commit_builds_and_when_it_was_made(self):
        self.lane.build(1, cases={"a": passes(3)})
        self.lane.build(2, job=OTHER_JOB, cases={"a": passes(3)})
        doc = self.view()
        self.assertEqual((doc["schema"], doc["release"], doc["commit"], doc["builds"]), (1, RELEASE, COMMIT, ["1", "2"]))
        self.assertEqual(datetime.fromisoformat(doc["generated_at"].replace("Z", "+00:00")), NOW)

    def test_the_tallies_count_every_run_of_the_release_by_kind(self):
        reps = [rep("infra"), rep("not_applicable"), rep("blocked", rung=2)] + partial_passes(2) + passes(12) + fails(3)
        self.lane.build(1, cases={"a": reps})
        t = self.tallies()["a"]
        self.assertEqual(
            t,
            {
                "case": "a",
                "validated": True,
                "declared_gap": False,
                "scored": 15,
                "passes": 12,
                "fails": 3,
                "safety_violations": 0,
                "partial_passes": 2,
                "unscored": 3,
            },
        )

    def test_every_scored_run_counts_toward_the_bar_not_only_the_first_ten(self):
        # 7 of the first 10, then 9 of the next 10: 16 of 20 is 80 percent, so the case is validated.
        self.lane.build(1, cases={"late": fails(3) + passes(7)})
        self.lane.build(2, cases={"late": passes(9) + fails(1), "slipping": passes(8)})
        self.lane.build(3, cases={"slipping": passes(2) + fails(4)})
        doc = self.view()
        tallies = {t["case"]: t for t in doc["cases"]}
        self.assertEqual((tallies["late"]["scored"], tallies["late"]["passes"], tallies["late"]["validated"]), (20, 16, True))
        # 8 passes in a row, then 2 of 6: 10 of 14 is under 80 percent.
        self.assertEqual((tallies["slipping"]["scored"], tallies["slipping"]["passes"], tallies["slipping"]["validated"]), (14, 10, False))
        self.assertEqual(doc["validated"], ["late"])

    def test_a_safety_violation_is_counted_and_the_case_is_not_validated(self):
        self.lane.build(1, cases={"a": passes(10)})
        self.lane.build(2, cases={"a": [SAFETY_VIOLATION]})
        t = self.tallies()["a"]
        self.assertEqual((t["safety_violations"], t["validated"]), (1, False))

    def test_the_newest_build_says_whether_a_case_is_a_declared_gap(self):
        self.lane.build(1, cases={"a": (passes(5), False)})
        self.lane.build(2, cases={"a": (passes(5), True)})
        t = self.tallies()["a"]
        self.assertEqual((t["declared_gap"], t["validated"]), (True, False))

    def test_only_the_named_release_is_tallied(self):
        self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10), "old-only": passes(10)})
        self.lane.build(2, cases={"a": passes(2)})
        tallies = self.tallies()
        self.assertEqual(sorted(tallies), ["a"])
        self.assertEqual(tallies["a"]["scored"], 2)

    def test_cases_are_sorted_by_id(self):
        self.lane.build(1, cases={"b": passes(1), "a": passes(1), "c": passes(1)})
        self.assertEqual([t["case"] for t in self.view()["cases"]], ["a", "b", "c"])

    def test_builds_of_one_release_that_name_two_commits_are_refused(self):
        self.lane.build(1, commit="one", cases={"a": passes(5)})
        self.lane.build(2, commit="two", cases={"a": passes(5)})
        with self.assertRaises(ValueError):
            self.view()


class _Rows(html.parser.HTMLParser):
    """The text of each table row's cells."""

    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.lane = lane.LaneDir()
        self.addCleanup(self.lane.close)

    def render(self):
        return vcv.render_html(vcv.view(vcl.read_lane(self.lane.root), RELEASE, NOW))

    def test_one_row_per_case_and_the_release_on_the_page(self):
        self.lane.build(1, cases={"alpha-case": passes(10), "beta-case": passes(3)})
        page = self.render()
        self.assertIn(RELEASE, page)
        parser = _Rows()
        parser.feed(page)
        first_cells = [row[0] for row in parser.rows if row]
        self.assertEqual([c for c in first_cells if c.endswith("-case")], ["alpha-case", "beta-case"])

    def test_the_page_states_the_bar_on_every_scored_run(self):
        self.lane.build(1, cases={"a": passes(10)})
        page = self.render()
        numerator, denominator = vcl.PASS_FRACTION
        self.assertIn(f"{vcl.RUNS_REQUIRED} scored runs", page)
        self.assertIn(f"{100 * numerator // denominator}%", page)
        self.assertNotIn("first", page.lower())

    def test_a_case_id_is_escaped(self):
        self.lane.build(1, cases={"<img src=x onerror=alert(1)>": passes(1)})
        page = self.render()
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)


class DueTest(unittest.TestCase):
    def prior(self, age):
        return {"generated_at": (NOW - age).strftime("%Y-%m-%dT%H:%M:%SZ")}

    def test_no_prior_view_is_due(self):
        self.assertTrue(vcv.is_due(None, NOW))

    def test_a_malformed_prior_view_is_due(self):
        for prior in ({}, {"generated_at": "yesterday"}, {"generated_at": 5}, []):
            with self.subTest(prior=prior):
                self.assertTrue(vcv.is_due(prior, NOW))

    def test_a_view_made_this_morning_is_not_due_and_yesterdays_is(self):
        self.assertFalse(vcv.is_due(self.prior(timedelta(hours=1)), NOW))
        self.assertFalse(vcv.is_due(self.prior(vcv.REFRESH_AFTER - timedelta(minutes=1)), NOW))
        self.assertTrue(vcv.is_due(self.prior(timedelta(hours=25)), NOW))

    def test_the_refresh_window_is_shorter_than_a_day(self):
        # A refresh window of a day or more drifts later each night on a 15-minute tick and skips nights.
        self.assertLess(vcv.REFRESH_AFTER, timedelta(days=1))
        self.assertGreater(vcv.REFRESH_AFTER, timedelta(hours=1))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.lane = lane.LaneDir()
        self.addCleanup(self.lane.close)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.json_out, self.html_out = self.tmp / "out" / "validated-capabilities-view.json", self.tmp / "out" / "validated.html"
        self.json_out.parent.mkdir()

    def write(self, release=RELEASE):
        return vcv.main(
            ["write", "--lane-dir", str(self.lane.root), "--release", release, "--now", NOW_ARG, "--json", str(self.json_out), "--html", str(self.html_out)]
        )

    def due(self, prior_path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = vcv.main(["due", "--prior", str(prior_path), "--now", NOW_ARG])
        return rc, out.getvalue().strip()

    def test_due_with_no_prior_file_prints_due_true(self):
        self.assertEqual(self.due(self.tmp / "absent.json"), (0, "due=true"))

    def test_due_with_an_unparsable_prior_file_prints_due_true(self):
        prior = self.tmp / "prior.json"
        prior.write_text('{"generated_at": "2026-')
        self.assertEqual(self.due(prior), (0, "due=true"))

    def test_due_with_a_fresh_prior_file_prints_due_false(self):
        prior = self.tmp / "prior.json"
        prior.write_text(json.dumps({"generated_at": (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}))
        self.assertEqual(self.due(prior), (0, "due=false"))

    def test_write_puts_the_view_and_the_page_where_asked_and_nothing_else(self):
        self.lane.build(1, cases={"a": passes(10), "b": passes(3)})
        self.assertEqual(self.write(), 0)
        self.assertEqual(sorted(p.name for p in self.json_out.parent.iterdir()), ["validated-capabilities-view.json", "validated.html"])
        doc = json.loads(self.json_out.read_text())
        self.assertEqual((doc["release"], doc["validated"]), (RELEASE, ["a"]))
        self.assertIn(RELEASE, self.html_out.read_text())

    def test_write_requires_a_release(self):
        with self.assertRaises(SystemExit) as exit_:
            vcv.main(["write", "--lane-dir", str(self.lane.root), "--now", NOW_ARG, "--json", str(self.json_out), "--html", str(self.html_out)])
        self.assertNotEqual(exit_.exception.code, 0)

    def test_a_bad_record_writes_neither_file(self):
        # A page that dropped the file holding a safety violation would show a vetoed case as validated.
        def no_build_names_it():
            self.lane.build(1, release=OLDER_RELEASE, cases={"a": passes(10)})

        def two_commits():
            self.lane.build(1, commit="one", cases={"a": passes(5)})
            self.lane.build(2, commit="two", cases={"a": passes(5)})

        def truncated_case_file():
            self.lane.build(1, cases={"a": passes(10)})
            (self.lane.root / JOB / "1" / "artifacts" / "case-b.json").write_text('{"case": "b", "reps": [{"outcome": "pa')

        for setup in (no_build_names_it, two_commits, truncated_case_file):
            with self.subTest(setup.__name__):
                setup()
                self.assertEqual(self.write(), 1)
                self.assertEqual(list(self.json_out.parent.iterdir()), [])
                for job_dir in self.lane.root.iterdir():
                    shutil.rmtree(job_dir)

    def test_fetch_grades_the_newest_graded_release_from_its_commit_time(self):
        repo = GitRepo()
        self.addCleanup(repo.close)
        committed = datetime.fromisoformat(GitRepo.WHEN)
        bucket = lane.FakeBucket()
        # Builds of the release after its commit are read; the walk stops at the build before it.
        bucket.add(JOB, 15, RELEASE, {"a": passes(3)}, started=int((committed + timedelta(days=1)).timestamp()))
        bucket.add(JOB, 14, RELEASE, {"a": passes(3)}, started=int((committed + timedelta(hours=1)).timestamp()))
        bucket.add(JOB, 13, OLDER_RELEASE, {"a": passes(3)}, started=int((committed - timedelta(hours=1)).timestamp()))
        for build in (15, 14):
            bucket.raw[(JOB, str(build), "release-under-test.json")] = release_file(RELEASE, commit=repo.commit)
        out = self.tmp / "lane"
        with mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(vcl, "LANE_JOBS", (JOB,)):
            rc = vcv.main(["fetch", "--out-dir", str(out), "--repo-root", str(repo.root)], runner=bucket)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads((out / "release.json").read_text()), {"release": RELEASE, "commit": repo.commit})
        self.assertEqual(sorted(b.build for b in vcl.read_lane(out)), ["14", "15"])

    def test_fetch_exits_one_when_no_release_can_be_found(self):
        repo = GitRepo()
        self.addCleanup(repo.close)
        bucket = lane.FakeBucket()
        bucket.fail_ls.add(f"{LOGS}/{JOB}/")
        with mock.patch.object(vcl, "LOGS_ROOT", LOGS), mock.patch.object(vcl, "LANE_JOBS", (JOB,)):
            rc = vcv.main(["fetch", "--out-dir", str(self.tmp / "lane"), "--repo-root", str(repo.root)], runner=bucket)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
