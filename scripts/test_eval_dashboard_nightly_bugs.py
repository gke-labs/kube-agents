"""nightly_bugs.py: a case failing every graded repetition on three graded
nights in a row gets one `nightly-red` issue, assigned to the case's
effective owner (scripts/case_owner.py), and one comment when it passes again.

The nights are synthetic, built like test_eval_dashboard_nightly.py's; the
repository facts (task.yaml owners and markers, domains.yaml) come from
testdata_nightly_bugs/, copied into a temporary checkout.
"""

import contextlib
import copy
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import typing
import unittest
import unittest.mock

import yaml
from eval_dashboard import nightly_bugs

# What a public post must never carry: a pass ratio, a repetition count, a
# percentage, a streak, a failing-check reason, or the wording the posts
# carried before. "every repetition" in a rule's wording is not a count.
RESULTS_RE = re.compile(r"\d+/\d+|\d+ of \d+|\d+ repetitions?|\d+ ?%|\bpassed\b|failed every|failed all|fails every|nights in a row|RESOURCE_EXHAUSTED|\b429\b")

TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_nightly_bugs"
JOB = "ci-kube-agents-eval-nightly"
WRITERS_JOB = "ci-kube-agents-eval-nightly-writers"
MAIN_B_JOB = "ci-kube-agents-eval-nightly-main-b"
REPO = "gke-labs/kube-agents"
ISSUES = f"repos/{REPO}/issues"
FAIL_REASON = "VerificationCorrectness=0.0 (floor 1.0) -- names-the-pool: required phrases absent"
STORM_REASON = "agent run failed: http 429 RESOURCE_EXHAUSTED"
CASES = ["case-red", "case-red-extended", "case-maint", "case-outsider", "case-reviewer", "case-noowner", "case-xfail", "case-xfail-cap", "case-green"]
WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci-health.yml"
STEP_NAME = "File bugs for persistent nightly failures (dry run unless armed)"


def rep(n, result, reason=None):
    return {"n": n, "result": result, "reason": reason}


def task(name, *results, reason=FAIL_REASON):
    reps = [rep(i + 1, r, None if r == "pass" else (STORM_REASON if r == "infra" else reason)) for i, r in enumerate(results)]
    return {"name": name, "result": "pass" if all(r == "pass" for r in results) else "fail", "reps": reps}


# Passing cases every night carries beside the ones under test, so a night
# with a red or two is not a run-level event (classify.is_run_event).
FILLER = ("filler-1", "filler-2", "filler-3", "filler-4")


def night(day, tasks, build=None, job=JOB, truncated=False, hour="00", filler=True, lost=False):
    """One nightly build started at <hour>:00 UTC on 2026-10-<day>; ``lost``
    is a pod that died under it (no tasks, NodeNotReady)."""
    tasks = [] if lost else list(tasks) + ([green(name) for name in FILLER] if filler else [])
    build = build or f"30000000000000{day:02d}{hour}0{1 if job == JOB else 2}"
    run = {"build_id": build, "tier": "nightly", "job": job, "pr": None, "started": f"2026-10-{day:02d}T{hour}:00:30+00:00",
           "finished": f"2026-10-{day:02d}T{hour}:59:00+00:00", "result": "FAILURE" if truncated else "SUCCESS",
           "eval_verdict": None if truncated else "GREEN", "duration_s": 3500, "tasks": tasks}
    if lost:
        run.update(result="FAILURE", eval_verdict=None, pod_node="node-7", pod_last_event="NodeNotReady")
    return run


def data(*runs, inactive=()):
    cases = [{"name": name, "domain": "x", "active": False, "nightly_active": name not in inactive} for name in CASES]
    return {"schema_version": 1, "generated_at": "2026-10-20T12:00:00+00:00", "cases": cases, "runs": list(runs)}


def check_reason(*checks):
    """A low-score reason naming ``checks``, as bench-gate prints it."""
    return "VerificationCorrectness=0.0 (floor 1.0) -- " + "; ".join(f"{c}: required phrases absent" for c in checks)


def green(name="case-green"):
    return task(name, "pass", "pass", "pass")


def red(name="case-red"):
    return task(name, "fail", "fail", "fail")


class GhResult:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


class FakeGh:
    """A `gh api` runner: open issues and per-issue comments for reads, a
    freshly numbered object for writes; records every call."""

    def __init__(self, open_issues=(), closed_issues=(), comments=None, fail_list=False, fail_closed=False, refuse_assignees=False, lands_then_fails=False, fail_writes=False, fail_comments=False,
                 empty_open=False, empty_closed=False, empty_comments=False, graphql=None):
        # empty_*: the REST read answers 200 with nothing while the items
        # exist (2026-10-22). graphql: "fail", "errors", or None for an
        # answer that agrees with the issues held.
        self.empty_open = empty_open
        self.empty_closed = empty_closed
        self.empty_comments = empty_comments
        self.graphql = graphql
        self.calls = []
        self.open_issues = list(open_issues)
        self.closed_issues = list(closed_issues)
        self.comments = comments or {}
        self.fail_list = fail_list
        self.fail_closed = fail_closed
        self.refuse_assignees = refuse_assignees
        self.lands_then_fails = lands_then_fails
        self.fail_writes = fail_writes
        self.fail_comments = fail_comments
        self.next_number = 4000

    def __call__(self, argv, input=None, **kwargs):
        method, path = argv[argv.index("-X") + 1], argv[argv.index("-X") + 2]
        body = json.loads(input) if input else None
        self.calls.append((method, path, body))
        if method == "GET" and "/comments" in path:
            number = int(path.split("/issues/")[1].split("/")[0])
            if self.fail_comments:
                return GhResult(rc=1, stderr="HTTP 502")
            if self.empty_comments:
                return GhResult()
            return GhResult(stdout="\n".join(json.dumps(c) for c in self.comments.get(number, [])))
        if method == "POST" and path == "graphql":
            if self.graphql == "fail":
                return GhResult(rc=1, stderr="HTTP 502")
            if self.graphql == "errors":
                return GhResult(stdout=json.dumps({"data": None, "errors": [{"message": "Something went wrong"}]}))

            def conn(held):
                items = [i for i in held if not i.get("pull_request")]
                return {"totalCount": len(items), "nodes": [{"number": i["number"]} for i in items[:nightly_bugs.GRAPHQL_FIRST]]}
            repo = {"open": conn(self.open_issues)}
            if body["variables"]["closed"]:
                repo["closed"] = conn(self.closed_issues)
            return GhResult(stdout=json.dumps({"data": {"repository": repo}}))
        if method == "GET" and "state=closed" in path:
            if self.empty_closed:
                return GhResult()
            if self.fail_closed:
                return GhResult(rc=1, stderr="HTTP 502")
            return GhResult(stdout="\n".join(json.dumps(i) for i in self.closed_issues))
        if method == "GET":
            if self.fail_list:
                return GhResult(rc=1, stderr="HTTP 502")
            if self.empty_open:
                # True: empty every time; an int: that many empty answers first.
                if self.empty_open is not True:
                    self.empty_open -= 1
                return GhResult()
            return GhResult(stdout="\n".join(json.dumps(i) for i in self.open_issues))
        if self.fail_writes:
            return GhResult(rc=1, stderr="HTTP 403")
        # True refuses every login; a tuple, the logins in it. gh prints the
        # status to stderr and GitHub's JSON, naming the field, to stdout.
        refused = self.refuse_assignees is True or set(body.get("assignees") or []) & set(self.refuse_assignees or ()) if body else False
        if refused and body.get("assignees"):
            errors = [{"value": body["assignees"][0], "resource": "Issue", "field": "assignees", "code": "invalid"}]
            return GhResult(rc=1, stderr="gh: Validation Failed (HTTP 422)", stdout=json.dumps({"message": "Validation Failed", "errors": errors}))
        if self.lands_then_fails and body and body.get("assignees"):
            # The write landed and the call still failed (a timeout, a 5xx).
            self.open_issues.append({"number": 4100, "title": body["title"], "body": body["body"]})
            return GhResult(rc=1, stderr="HTTP 504")
        number = self.next_number
        self.next_number += 1
        return GhResult(stdout=json.dumps({"number": number, "html_url": f"https://github.com/{REPO}/issues/{number}"}))

    def writes(self):
        return [(m, p, b) for m, p, b in self.calls if m != "GET" and p != "graphql"]


class Harness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name) / "repo"
        shutil.copytree(TESTDATA, self.root)
        self.dir = pathlib.Path(tmp.name)
        sleep = unittest.mock.patch.object(nightly_bugs.time, "sleep")
        self.slept = sleep.start()
        self.addCleanup(sleep.stop)

    def run_once(self, doc, gh=None, live=True, extra=()):
        gh = gh or FakeGh()
        path = self.dir / "data.json"
        path.write_text(json.dumps(doc))
        argv = ["--data", str(path), "--repo-root", str(self.root)] + (["--live"] if live else []) + list(extra)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = nightly_bugs.main(argv, gh_runner=gh)
        self.assertEqual(rc, 0, err.getvalue())
        return gh, out.getvalue(), err.getvalue()

    def filed(self, gh, infra=False):
        """The issues POSTed: domain bugs, or with ``infra`` the Infra ones."""
        return [b for m, p, b in gh.writes() if m == "POST" and p == ISSUES and ("Infra" in b["labels"]) == infra]

    def comments(self, gh):
        return [(p, b["body"]) for m, p, b in gh.writes() if m == "POST" and p.endswith("/comments")]


class StreakTest(Harness):
    def test_three_red_nights_file_one_issue_with_labels_assignee_and_evidence(self):
        gh, out, _ = self.run_once(data(night(15, [red(), green()]), night(16, [red(), green()]), night(17, [red(), green()])))
        [issue] = self.filed(gh)
        self.assertEqual(issue["labels"], ["nightly-red", "domain:capacity", "needs-triage"])
        self.assertEqual(issue["assignees"], ["alice"])
        self.assertEqual(issue["title"], "Nightly: case-red needs triage")
        body = issue["body"]
        self.assertIn("<!-- kube-agents-bot:nightly-red case=case-red -->", body)
        self.assertIn("@carol", body, "the domain owner is mentioned")
        self.assertIn("backup @dave", body)
        for day in (15, 16, 17):
            self.assertIn(f"- 2026-10-{day} · [run](", body)
        self.assertIn(f"/logs/{JOB}/30000000000000170001", body, "the run link")
        self.assertIn("eval_case-red_rep1.log", body, "the transcript link")
        self.assertNotIn("names-the-pool", body, "the check's reason stays on the dashboard")
        self.assertIn("**Broken test:**", body)
        self.assertLess(body.index("2026-10-17"), body.index("2026-10-15"), "newest night first")
        self.assertIn("filed 1,", out)

    def test_two_red_nights_do_not_file(self):
        gh, out, _ = self.run_once(data(night(15, [green("case-red")]), night(16, [red()]), night(17, [red()])))
        self.assertEqual(gh.writes(), [])
        self.assertIn("filed 0,", out)

    def test_a_partial_night_breaks_the_streak(self):
        gh, _, _ = self.run_once(data(night(14, [red()]), night(15, [task("case-red", "pass", "fail", "fail")]), night(16, [red()]), night(17, [red()])))
        self.assertEqual(self.filed(gh), [])
        gh, _, _ = self.run_once(data(night(15, [task("case-red", "pass", "fail", "fail")]), night(16, [red()]), night(17, [red()]), night(18, [red()])))
        self.assertEqual(len(self.filed(gh)), 1, "three full reds after it do file")

    def test_expected_fail_case_is_skipped(self):
        gh, out, _ = self.run_once(data(*(night(d, [red("case-xfail"), red("case-xfail-cap")]) for d in (15, 16, 17))))
        self.assertEqual(gh.writes(), [])
        self.assertIn("skipped: case-xfail (expected_fail: true)", out)
        self.assertIn("skipped: case-xfail-cap (expected_fail: true)", out, "any YAML spelling of true")

    def test_case_off_the_nightly_matrix_is_skipped(self):
        gh, out, _ = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17)), inactive=("case-red",)))
        self.assertEqual(gh.writes(), [])
        self.assertIn("skipped: case-red", out)

    def test_truncated_night_neither_counts_nor_breaks(self):
        # Red on a truncated night does not make the third night.
        gh, _, _ = self.run_once(data(night(15, [red()]), night(16, [red()]), night(17, [red()], truncated=True)))
        self.assertEqual(self.filed(gh), [])
        # A pass on a truncated night does not break the streak either.
        gh, _, _ = self.run_once(data(night(14, [red()]), night(15, [red()]), night(16, [green("case-red")], truncated=True), night(17, [red()])))
        [issue] = self.filed(gh)
        self.assertNotIn("2026-10-16", issue["body"])
        self.assertIn("2026-10-14", issue["body"])

    def test_writers_part_is_judged_on_its_own_truncation(self):
        # The main part cut short; the writers part finished: its case counts.
        nights = [night(d, [green()], truncated=True) for d in (15, 16, 17)]
        writers = [night(d, [red()], job=WRITERS_JOB) for d in (15, 16, 17)]
        gh, _, _ = self.run_once(data(*sorted(nights + writers, key=lambda r: r["build_id"])))
        self.assertEqual(len(self.filed(gh)), 1)

    def test_an_ungraded_line_in_one_part_does_not_hide_the_other_parts_verdict(self):
        # The main part lost case-red to infra; the writers part graded it red.
        nights = [night(d, [task("case-red", "infra", "infra", "infra")]) for d in (15, 16, 17)]
        writers = [night(d, [red()], job=WRITERS_JOB, filler=False) for d in (15, 16, 17)]
        gh, _, _ = self.run_once(data(*sorted(nights + writers, key=lambda r: r["build_id"])))
        self.assertEqual(len(self.filed(gh)), 1)
        self.assertEqual(self.filed(gh, infra=True), [], "graded by writers: not kept from running either")

    def test_infra_reps_are_not_failures_and_an_all_infra_night_is_skipped(self):
        all_infra = task("case-red", "infra", "infra", "infra")
        storm_graded_fail = task("case-red", "fail", "fail", "fail", reason=STORM_REASON)
        # An all-infra night and a night whose "fails" are storm phrasings
        # say nothing: three real reds around them still file.
        gh, _, _ = self.run_once(data(night(13, [red()]), night(14, [all_infra]), night(15, [storm_graded_fail]), night(16, [red()]), night(17, [task("case-red", "fail", "infra", "fail")])))
        [issue] = self.filed(gh)
        self.assertIn("- 2026-10-17 · [run](", issue["body"])
        self.assertNotIn("2026-10-14", issue["body"])
        self.assertNotIn("2026-10-15", issue["body"])
        # Without the real reds, the infra nights alone file no domain bug
        # (they are an Infra issue: InfraCaseTest).
        gh, _, _ = self.run_once(data(night(15, [all_infra]), night(16, [all_infra]), night(17, [all_infra])))
        self.assertEqual(self.filed(gh), [])

    def test_forge_reps_count_as_infra_on_a_graded_night(self):
        """A forge rep (#5342) is ungraded, and the night's infra count carries it."""
        forge = "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: answered 503"
        mixed = {"name": "case-red", "result": "fail", "reps": [rep(1, "fail", FAIL_REASON), rep(2, "infra", forge), rep(3, "infra", forge)]}
        nights = nightly_bugs.graded_nights(data(night(15, [mixed])))
        row = nights["case-red"][0]
        self.assertEqual((row["passed"], row["graded"], row["infra"]), (0, 1, 2))

    def test_not_independent_reps_count_as_infra_on_a_graded_night(self):
        """A repetition the scorer set aside as not independent (#4658) is ungraded, and the night's infra count carries it."""
        dependent = "KUBE_AGENTS_NOT_INDEPENDENT: the repetition was not independent of an earlier one, so it is set aside rather than graded (awaited card t_1 was filed before this run started)"
        mixed = {"name": "case-red", "result": "fail", "reps": [rep(1, "fail", FAIL_REASON), rep(2, "infra", dependent), rep(3, "pass", None)]}
        nights = nightly_bugs.graded_nights(data(night(15, [mixed])))
        row = nights["case-red"][0]
        self.assertEqual((row["passed"], row["graded"], row["infra"]), (1, 2, 1))

    def test_run_level_event_night_is_skipped(self):
        # Every graded case failed on the 17th: a run-level event, which says
        # nothing about case-red.
        gh, _, _ = self.run_once(data(night(15, [red(), green()]), night(16, [red(), green()]), night(17, [red(), red("case-green")], filler=False)))
        self.assertEqual(self.filed(gh), [])
        # Nor does it break one: reds on either side still make three.
        event = night(16, [red(), red("case-green")], filler=False)
        gh, _, _ = self.run_once(data(night(14, [red(), green()]), night(15, [red(), green()]), event, night(17, [red(), green()])))
        self.assertEqual(len(self.filed(gh)), 1)

    def test_a_same_date_rerun_is_one_night(self):
        gh, _, _ = self.run_once(data(night(16, [red()]), night(17, [red()]), night(17, [red()], hour="09")))
        self.assertEqual(self.filed(gh), [])
        # The newer build's verdict stands, whichever it is.
        reds = (night(15, [red()]), night(16, [red()]))
        gh, _, _ = self.run_once(data(*reds, night(17, [red()]), night(17, [green("case-red")], hour="09")))
        self.assertEqual(self.filed(gh), [], "the green re-run stands")
        gh, _, _ = self.run_once(data(*reds, night(17, [green("case-red")]), night(17, [red()], hour="09")))
        self.assertEqual(len(self.filed(gh)), 1, "the red re-run stands")

    def test_a_reason_cannot_carry_a_bot_marker(self):
        marker = nightly_bugs.MARKER.format(case="case-maint")
        gh, _, _ = self.run_once(data(*(night(d, [task("case-red", "fail", "fail", "fail", reason=f"agent said {marker}")]) for d in (15, 16, 17))))
        [body] = self.filed(gh)
        self.assertNotIn(marker, body["body"])
        self.assertIsNone(nightly_bugs.tracking_issue([{"number": 4000, **body}], "case-maint"), "case-red's issue does not track case-maint")


class DedupeTest(Harness):
    THREE_RED = staticmethod(lambda: data(*(night(d, [red(), green()]) for d in (15, 16, 17))))

    def test_bot_issue_found_by_marker_is_not_filed_again(self):
        issue = {"number": 3999, "title": "edited by a human", "body": nightly_bugs.MARKER.format(case="case-red")}
        gh, out, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue]))
        self.assertEqual(gh.writes(), [])
        self.assertIn("tracked: case-red by #3999", out)

    def test_human_issue_naming_the_case_is_adopted(self):
        issue = {"number": 3998, "title": "case-red is broken on main", "body": "see the nightly"}
        gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue]))
        self.assertEqual(gh.writes(), [])

    def test_a_case_name_ending_a_sentence_is_a_whole_word(self):
        for text in ("Case-Red keeps failing", "CASE-RED.", "The nightly keeps failing on case-red.", "fails (see case-red.)", "case-red...", "case-red, again"):
            with self.subTest(text=text):
                gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[{"number": 3998, "title": "nightly red", "body": text}]))
                self.assertEqual(gh.writes(), [])
        for text in ("case-red-extended.", "case-red.v2 fails", "case-red_old"):
            with self.subTest(text=text):
                self.assertFalse(nightly_bugs.names_case({"title": "", "body": text}, "case-red"))

    def test_an_issue_naming_the_case_only_by_its_transcript_link_is_adopted(self):
        link = f"https://prow.example/view/gs/bucket/logs/{JOB}/30000000000000170001/artifacts/eval_case-red_rep1.log"
        gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[{"number": 3994, "title": "nightly failure, see transcript", "body": link}]))
        self.assertEqual(gh.writes(), [])
        # Another case's transcript, or a longer name's, is not this case.
        for text in ("artifacts/eval_case-red_old_rep1.log", "artifacts/eval_case-red-extended_rep2.log", "artifacts/xeval_case-red_rep1.log"):
            with self.subTest(text=text):
                self.assertFalse(nightly_bugs.names_case({"title": "", "body": text}, "case-red"))

    def test_an_issue_naming_a_longer_case_name_is_not_a_match(self):
        issue = {"number": 3997, "title": "case-red-extended flakes", "body": nightly_bugs.MARKER.format(case="case-red-extended")}
        gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue]))
        self.assertEqual(len(self.filed(gh)), 1)

    def test_a_second_pass_after_filing_does_not_file_again(self):
        gh, _, _ = self.run_once(self.THREE_RED())
        [body] = self.filed(gh)
        again, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[{"number": 4000, "title": body["title"], "body": body["body"]}]))
        self.assertEqual(again.writes(), [])

    def test_unreadable_issues_write_nothing(self):
        for gh in (FakeGh(fail_list=True), FakeGh(fail_closed=True)):
            gh, _, err = self.run_once(self.THREE_RED(), gh)
            self.assertEqual(gh.writes(), [])
            self.assertIn("could not list the nightly-red issues", err)

    def test_an_empty_listing_while_issues_exist_files_nothing(self):
        # 2026-10-22: the REST listing came back [] with the bugs open, and
        # the filer filed six duplicates. GraphQL still sees them: no write.
        issue = {"number": 3667, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red")}
        gh, out, err = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue], empty_open=True))
        self.assertEqual(gh.writes(), [])
        self.assertIn("listing is not trusted (the open listing holds 0 issues, GraphQL 1 (missing #3667))", err)
        self.assertIn("filed 0,", out)
        # The same for a closed bug that still tracks the streak.
        closed = {"number": 3996, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red"), "closed_at": "2026-10-17T12:00:00Z"}
        gh, _, err = self.run_once(self.THREE_RED(), FakeGh(closed_issues=[closed], empty_closed=True))
        self.assertEqual(gh.writes(), [])
        self.assertIn("the closed listing holds 0 issues, GraphQL 1", err)
        # And for an infra issue: a lost job's open issue hidden by the listing.
        lost = data(night(15, [], lost=True), night(16, [green()]), night(17, [], lost=True))
        job_issue = {"number": 3715, "title": "t", "body": nightly_bugs.BOT_MARKER.format(kind=nightly_bugs.KIND_LOST, field=nightly_bugs.KEY_JOB, key=JOB)}
        self.assertEqual(len(self.filed(self.run_once(lost)[0], infra=True)), 1, "files when nothing tracks it")
        gh, _, _ = self.run_once(lost, FakeGh(open_issues=[job_issue], empty_open=True))
        self.assertEqual(gh.writes(), [])

    def test_a_listing_that_reads_right_on_a_later_attempt_is_used(self):
        issue = {"number": 3667, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red")}
        gh, out, err = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue], empty_open=nightly_bugs.LISTING_ATTEMPTS - 1))
        self.assertEqual(gh.writes(), [])
        self.assertIn("tracked: case-red by #3667", out)
        self.assertEqual(err.count("listing is not trusted"), nightly_bugs.LISTING_ATTEMPTS - 1)
        reads = [p for m, p, _ in gh.calls if m == "GET" and "state=open" in p]
        self.assertEqual(len(reads), nightly_bugs.LISTING_ATTEMPTS)
        self.assertEqual(self.slept.call_count, nightly_bugs.LISTING_ATTEMPTS - 1, "a pause between reads")
        # Empty on every attempt: nothing written, and the pass says so.
        gh, _, err = self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue], empty_open=True))
        self.assertEqual(gh.writes(), [])
        self.assertIn("no trusted nightly-red issue listing this pass", err)

    def test_a_graphql_cross_check_that_fails_files_nothing(self):
        for mode in ("fail", "errors"):
            with self.subTest(mode=mode):
                gh, _, err = self.run_once(self.THREE_RED(), FakeGh(graphql=mode))
                self.assertEqual(gh.writes(), [])
                self.assertIn("the GraphQL cross-check could not be read", err)

    def test_the_cross_check_reads_both_states_in_dry_run_too(self):
        gh, _, _ = self.run_once(self.THREE_RED(), live=False)
        [(_, _, body)] = [c for c in gh.calls if c[1] == "graphql"]
        self.assertEqual(body["variables"], {"owner": "gke-labs", "name": "kube-agents", "label": "nightly-red",
                                             "since": "2026-10-15T00:00:30Z", "closed": True})
        gh, _, _ = self.run_once(self.THREE_RED())
        self.assertEqual(len(self.filed(gh)), 1, "an empty listing GraphQL agrees with still files")

    def test_a_pull_request_in_the_listing_does_not_count_as_an_issue(self):
        # A labelled pull request pads the REST listing; GraphQL's issues
        # exclude it, so a listing of the pull request alone is short.
        pr = {"number": 3990, "title": "t", "body": "", "pull_request": {"url": "https://api.github.com/pulls/3990"}}
        hidden = {"number": 3667, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red")}
        filer = nightly_bugs.Filer(nightly_bugs.ghcli.Gh(REPO, FakeGh(open_issues=[pr, hidden])), self.root)
        self.assertEqual(nightly_bugs.listing_doubt(filer.gh, [pr], [], None), "the open listing holds 0 issues, GraphQL 1 (missing #3667)")
        self.assertIsNone(nightly_bugs.listing_doubt(filer.gh, [pr, hidden], [], None))

    def test_a_listing_short_of_graphqls_total_beyond_its_first_page_is_untrusted(self):
        listed = [{"number": n, "title": "t", "body": ""} for n in range(1, 101)]
        fake = FakeGh(open_issues=listed + [{"number": 101, "title": "t", "body": ""}])
        filer = nightly_bugs.Filer(nightly_bugs.ghcli.Gh(REPO, fake), self.root)
        self.assertIsNotNone(nightly_bugs.listing_doubt(filer.gh, listed, [], None))

    def test_a_bug_closed_after_the_newest_red_night_is_not_filed_again(self):
        marker = nightly_bugs.MARKER.format(case="case-red")
        # Closed on the 17th after that night's run started (a fix merged).
        closed = {"number": 3996, "title": "t", "body": marker, "closed_at": "2026-10-17T12:00:00Z"}
        gh, out, _ = self.run_once(self.THREE_RED(), FakeGh(closed_issues=[closed]))
        self.assertEqual(gh.writes(), [])
        self.assertIn("tracked: case-red by #3996 (closed, still tracking)", out)
        reads = [p for m, p, _ in gh.calls if m == "GET" and "state=closed" in p]
        self.assertEqual(reads, [f"{ISSUES}?labels=nightly-red&state=closed&since=2026-10-15T00:00:30Z&per_page=100"])
        # One newer failing night is not a streak after the close; three are.
        later = data(*(night(d, [red(), green()]) for d in (15, 16, 17, 18)))
        gh, _, _ = self.run_once(later, FakeGh(closed_issues=[closed]))
        self.assertEqual(self.filed(gh), [])
        later = data(*(night(d, [red(), green()]) for d in range(15, 21)))
        gh, _, _ = self.run_once(later, FakeGh(closed_issues=[closed]))
        self.assertEqual(len(self.filed(gh)), 1)

    def test_a_bug_handed_off_to_an_infra_issue_is_not_filed_again_until_the_case_passes(self):
        # Closed "not planned" in favour of an infra issue on the 17th; the
        # 18th is red again: still the other issue's problem, nothing filed.
        closed = {"number": 3997, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red"), "closed_at": "2026-10-17T12:00:00Z",
                  "state_reason": "not_planned"}
        later = data(*(night(d, [red(), green()]) for d in (15, 16, 17, 18)))
        gh, out, _ = self.run_once(later, FakeGh(closed_issues=[closed]))
        self.assertEqual(self.filed(gh), [])
        self.assertIn("tracked: case-red by #3997", out)
        # A pass after the close clears it; a new streak after that files.
        cleared = data(*(night(d, [red(), green()]) for d in (15, 16, 17)), night(18, [green("case-red"), green()]),
                       *(night(d, [red(), green()]) for d in (19, 20, 21)))
        gh, _, _ = self.run_once(cleared, FakeGh(closed_issues=[closed]))
        self.assertEqual(len(self.filed(gh)), 1)
        # A hand-off closed before the window's first night cannot be
        # confirmed (the case may have passed since): it holds nothing back.
        old = dict(closed, closed_at="2026-10-01T12:00:00Z")
        gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(closed_issues=[old]))
        self.assertEqual(len(self.filed(gh)), 1)

    def test_a_bug_closed_while_the_newest_red_night_ran_counts_only_nights_started_after(self):
        # #4041: a fix merged and closed the bug at 00:30 on the 17th, while
        # that night's run (started 00:00:30, from code before the fix) was
        # still going. Its red verdict and the older ones do not re-file.
        closed = {"number": 3863, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red"), "closed_at": "2026-10-17T00:30:00Z",
                  "state_reason": "completed"}
        gh, out, _ = self.run_once(self.THREE_RED(), FakeGh(closed_issues=[closed]))
        self.assertEqual(gh.writes(), [])
        self.assertIn("tracked: case-red by #3863 (closed, still tracking)", out)
        # Failing on three nights that started after the close: the fix did
        # not hold, and a fresh issue lists only those nights.
        after = data(*(night(d, [red(), green()]) for d in range(15, 21)))
        gh, _, _ = self.run_once(after, FakeGh(closed_issues=[closed]))
        [issue] = self.filed(gh)
        for day in (18, 19, 20):
            self.assertIn(f"- 2026-10-{day} · [run](", issue["body"])
        self.assertNotIn("2026-10-17", issue["body"])

    def test_another_cases_bot_issue_quoting_this_case_is_not_a_match(self):
        other = {"number": 3995, "title": "Nightly: case-maint fails every run", "body": nightly_bugs.MARKER.format(case="case-maint") + "\nreason: see case-red too"}
        gh, _, _ = self.run_once(self.THREE_RED(), FakeGh(open_issues=[other]))
        self.assertEqual(len(self.filed(gh)), 1)


class RecoveryTest(Harness):
    ISSUE: typing.ClassVar[dict] = {"number": 3990, "title": "Nightly: case-red", "body": nightly_bugs.MARKER.format(case="case-red"), "created_at": "2026-10-16T12:00:00Z"}

    def recovered_data(self):
        return data(night(14, [red()]), night(15, [red()]), night(16, [red()]), night(17, [green("case-red")]), night(18, [green("case-red")]))

    def test_recovery_comments_once_with_the_run_link(self):
        gh, out, _ = self.run_once(self.recovered_data(), FakeGh(open_issues=[self.ISSUE]))
        [(_, path, body)] = gh.writes()
        self.assertEqual(path, f"{ISSUES}/3990/comments")
        self.assertIn("2026-10-17 nightly", body["body"], "the first passing night, not the newest")
        self.assertIn(f"/logs/{JOB}/30000000000000170001", body["body"])
        self.assertIn("will not close", body["body"])
        self.assertIn("recovered: case-red on #3990", out)
        # The next pass reads its own comment and stays quiet.
        again, _, _ = self.run_once(self.recovered_data(), FakeGh(open_issues=[self.ISSUE], comments={3990: [{"body": body["body"]}]}))
        self.assertEqual(again.writes(), [])
        self.assertFalse([c for c in again.calls if c[0] == "PATCH"], "never closes or edits the issue")

    def test_a_same_date_rerun_does_not_comment_on_the_recovery_again(self):
        gh, _, _ = self.run_once(self.recovered_data(), FakeGh(open_issues=[self.ISSUE]))
        [(_, _, posted)] = gh.writes()
        rerun = self.recovered_data()
        rerun["runs"].append(night(17, [green("case-red")], hour="09"))
        again, _, _ = self.run_once(rerun, FakeGh(open_issues=[self.ISSUE], comments={3990: [{"body": posted["body"]}]}))
        self.assertEqual(again.writes(), [], "one night, one recovery comment, whichever build of it")

    def test_a_recovery_night_still_running_when_the_issue_opened_is_commented(self):
        # The 10-17 night started 00:00:30 and finished 00:59; the issue
        # opened in between, so the night's verdict reached it afterwards.
        issue = dict(self.ISSUE, created_at="2026-10-17T00:10:00Z")
        gh, _, _ = self.run_once(self.recovered_data(), FakeGh(open_issues=[issue]))
        [(_, path, body)] = gh.writes()
        self.assertIn("2026-10-17 nightly", body["body"])

    def test_a_recovery_before_the_issue_opened_is_not_commented(self):
        human = {"number": 3989, "title": "case-red is broken", "body": "", "created_at": "2026-10-18T12:00:00Z"}
        gh, out, _ = self.run_once(self.recovered_data(), FakeGh(open_issues=[human]))
        self.assertEqual(gh.writes(), [], "the 10-17 pass predates the issue")
        self.assertNotIn("recovered:", out)

    def test_a_pass_the_issue_already_saw_does_not_hide_a_later_one(self):
        # Opened after the 17th and 18th passes finished; the 19th's pass
        # is the first one news to the issue, and is commented.
        human = {"number": 3989, "title": "case-red is broken", "body": "", "created_at": "2026-10-18T12:00:00Z"}
        doc = self.recovered_data()
        doc["runs"].append(night(19, [green("case-red")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[human]))
        [(_, path, body)] = gh.writes()
        self.assertEqual(path, f"{ISSUES}/3989/comments")
        self.assertIn("2026-10-19 nightly", body["body"])

    def test_an_empty_comment_read_on_an_issue_with_comments_does_not_comment_again(self):
        # The comment read answers [] while the listing counts the bot's
        # recovery comment: not commented again, retried next tick.
        issue = dict(self.ISSUE, comments=1)
        posted = {"body": nightly_bugs.RECOVERY_MARKER.format(case="case-red", date="2026-10-17")}
        gh, out, err = self.run_once(self.recovered_data(), FakeGh(open_issues=[issue], comments={3990: [posted]}, empty_comments=True))
        self.assertEqual(gh.writes(), [])
        self.assertIn("#3990 lists 1 comments and the read returned 0", err)
        self.assertIn("failed: case-red", out)

    def test_unreadable_comments_are_reported_failed(self):
        _, out, err = self.run_once(self.recovered_data(), FakeGh(open_issues=[self.ISSUE], fail_comments=True))
        self.assertIn("1 failed", out)
        self.assertIn("failed: case-red", out)
        self.assertIn("could not read the comments on #3990", err)

    def test_no_comment_without_an_open_issue_or_while_still_partial(self):
        gh, _, _ = self.run_once(self.recovered_data())
        self.assertEqual(gh.writes(), [])
        partial = data(night(15, [red()]), night(16, [task("case-red", "pass", "fail", "pass")]))
        gh, _, _ = self.run_once(partial, FakeGh(open_issues=[self.ISSUE]))
        self.assertEqual(gh.writes(), [])

    def test_a_new_recovery_after_a_new_red_comments_again(self):
        first = self.recovered_data()
        gh, _, _ = self.run_once(first, FakeGh(open_issues=[self.ISSUE]))
        [(_, _, old)] = gh.writes()
        later = copy.deepcopy(first)
        later["runs"] += [night(19, [red()]), night(20, [green("case-red")])]
        gh, _, _ = self.run_once(later, FakeGh(open_issues=[self.ISSUE], comments={3990: [{"body": old["body"]}]}))
        [(_, _, new)] = gh.writes()
        self.assertIn("2026-10-20 nightly", new["body"])


class AssigneeTest(Harness):
    def test_any_login_that_owns_a_case_is_assigned(self):
        # case_owner.py's rule: any GitHub login, not only OWNERS members.
        self.assertEqual(nightly_bugs.resolve_assignee("alice", "x", {"x": "carol"}), ("alice", nightly_bugs.WHY_CASE_OWNER))
        self.assertEqual(nightly_bugs.resolve_assignee("zed", "x", {"x": "carol"})[0], "zed")

    def test_maintainers_or_no_owner_goes_to_the_domain_owner(self):
        login, why = nightly_bugs.resolve_assignee("maintainers", "x", {"x": "carol"})
        self.assertEqual(login, "carol")
        self.assertIn("`maintainers`", why)
        self.assertEqual(nightly_bugs.resolve_assignee(None, "x", {"x": "carol"})[0], "carol")
        self.assertEqual(nightly_bugs.resolve_assignee(None, "x", {})[0], None)

    def test_end_to_end_each_rule_lands_on_the_issue(self):
        cases = ("case-maint", "case-outsider", "case-noowner")
        # Each fails a check of its own, so none is grouped (GroupTest).
        gh, _, _ = self.run_once(data(*(night(d, [task(c, "fail", "fail", "fail", reason=check_reason(f"check-{c}")) for c in cases]) for d in (15, 16, 17))))
        by_case = {b["title"].split()[1]: b for b in self.filed(gh)}
        self.assertEqual(by_case["case-maint"]["assignees"], ["carol"])
        self.assertEqual(by_case["case-outsider"]["assignees"], ["zed"], "any login, as case_owner.py resolves it")
        self.assertEqual(by_case["case-noowner"]["assignees"], ["sam"])
        self.assertIn("domain:security", by_case["case-outsider"]["labels"])

    def test_a_write_that_landed_before_failing_is_not_filed_twice(self):
        doc = data(*(night(d, [red()]) for d in (15, 16, 17)))
        gh = FakeGh(lands_then_fails=True)
        _, out, _ = self.run_once(doc, gh)
        self.assertEqual(len(self.filed(gh)), 1, "a timeout or 5xx is not a refusal: no retry this tick")
        self.assertIn("failed: case-red", out)
        # The next tick's list finds the issue the failed call created.
        gh.calls.clear()
        _, out, _ = self.run_once(doc, gh)
        self.assertEqual(self.filed(gh), [])
        self.assertIn("tracked: case-red by #4100", out)

    def test_a_transient_failure_is_not_retried_unassigned(self):
        gh, out, _ = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17))), FakeGh(fail_writes=True))
        [attempt] = self.filed(gh)
        self.assertEqual(attempt["assignees"], ["alice"])
        self.assertIn("failed: case-red", out)

    def test_a_failed_write_is_reported_failed_not_filed_and_not_called_a_refusal(self):
        _, out, _ = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17))), FakeGh(fail_writes=True))
        self.assertIn("(live): filed 0,", out)
        self.assertIn("1 failed", out)
        self.assertIn(f"  failed: case-red ({nightly_bugs.FAILED_NOTE})", out)
        self.assertNotIn("refused", out)

    def test_a_domain_with_no_owner_says_so_instead_of_mentioning_unknown(self):
        domains = self.root / "docs" / "designs" / "domains.yaml"
        domains.write_text(domains.read_text().replace("    owner: carol\n", ""))
        gh, out, _ = self.run_once(data(*(night(d, [red("case-maint")]) for d in (15, 16, 17))))
        [issue] = self.filed(gh)
        self.assertNotIn("assignees", issue)
        self.assertNotIn("@unknown", issue["body"])
        self.assertIn("No domain owner in `docs/designs/domains.yaml`.", issue["body"])
        self.assertIn("**Unassigned** (`docs/designs/domains.yaml` names no owner for `capacity`).", issue["body"])
        self.assertNotIn("mention @None", out)

    def test_a_refused_case_owner_falls_back_to_the_domain_owner(self):
        gh, out, err = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17))), FakeGh(refuse_assignees=("alice",)))
        first, second = self.filed(gh)
        self.assertEqual(first["assignees"], ["alice"])
        self.assertEqual(second["assignees"], ["carol"])
        self.assertIn("**Assigned to** @carol (domain owner; GitHub refused `alice` as assignee).", second["body"])
        self.assertNotIn("@alice", second["body"], "a refused login is not pinged")
        self.assertNotIn("Assigned to** @alice", second["body"])
        self.assertIn("GitHub refused @alice", err)
        self.assertIn("file #4000: case-red [nightly-red, domain:capacity, needs-triage] assign @carol", out)

    def test_an_unassignable_domain_owner_too_files_unassigned_and_says_so(self):
        gh, out, _ = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17))), FakeGh(refuse_assignees=True))
        attempts = self.filed(gh)
        self.assertEqual([a.get("assignees") for a in attempts], [["alice"], ["carol"], None])
        self.assertIn("**Unassigned** (GitHub refused `alice`, `carol` as assignee). Domain owner: @carol", attempts[2]["body"])
        self.assertNotIn("Assigned to", attempts[2]["body"])
        self.assertIn("unassigned (GitHub refused `alice`, `carol` as assignee)", out)


class DryRunTest(Harness):
    def test_dry_run_is_the_default_and_writes_nothing(self):
        doc = data(*(night(d, [red()]) for d in (15, 16, 17)))
        gh, out, err = self.run_once(doc, live=False)
        self.assertEqual(gh.writes(), [])
        self.assertIn("(dry run): would file 1", out)
        self.assertIn("file: case-red [nightly-red, domain:capacity, needs-triage] assign @alice", out)
        self.assertIn("--dry-run: would POST", err)
        self.assertIn('"assignees"', err, "the printed request carries the assignee")

    def test_dry_run_and_live_are_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            nightly_bugs.parse_args(["--data", "x", "--dry-run", "--live"])


class HeldStateTest(Harness):
    """--state counts the live ticks held on an untrusted listing (#3769)."""

    THREE_RED = staticmethod(lambda: data(*(night(d, [red(), green()]) for d in (15, 16, 17))))

    def held_tick(self, live=True, **gh):
        issue = {"number": 3667, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red")}
        self.run_once(self.THREE_RED(), FakeGh(open_issues=[issue], **gh), live=live, extra=["--state", str(self.state)])
        return json.loads(self.state.read_text()) if self.state.exists() else None

    def setUp(self):
        super().setUp()
        self.state = self.dir / "held.json"

    def test_held_ticks_count_up_from_one_since_and_a_trusted_tick_clears_them(self):
        first = self.held_tick(empty_open=True)
        self.assertEqual(first["held_ticks"], 1)
        self.assertIn("the open listing holds 0 issues, GraphQL 1", first["doubt"])
        second = self.held_tick(empty_open=True)
        self.assertEqual(second["held_ticks"], 2)
        self.assertEqual(second["held_since"], first["held_since"], "the hold keeps its start")
        cleared = self.held_tick()
        self.assertEqual((cleared["held_ticks"], cleared["held_since"], cleared["doubt"]), (0, None, None))

    def test_a_dry_run_records_no_hold(self):
        self.held_tick(empty_open=True)
        self.assertEqual(self.held_tick(live=False, empty_open=True)["held_ticks"], 0, "a disarmed filer is not held")

    def test_a_listing_that_could_not_be_read_carries_the_hold_forward(self):
        # #4573 review: an hour of failed reads must not age an open hold
        # out (HELD_STATE_FRESH) and restart it with a later held_since.
        before = self.held_tick(empty_open=True)
        aged = dict(before, updated_at="2026-01-01T00:00:00+00:00")
        self.state.write_text(json.dumps(aged))
        after = self.held_tick(fail_list=True)
        self.assertEqual({k: after[k] for k in ("held_ticks", "held_since", "doubt")}, {k: before[k] for k in ("held_ticks", "held_since", "doubt")})
        self.assertNotEqual(after["updated_at"], aged["updated_at"], "refreshed, so the next held tick adds to it")
        self.assertEqual(self.held_tick(empty_open=True)["held_ticks"], 2)
        # No open hold, or a dry run: nothing to carry, nothing written.
        self.state.unlink()
        self.assertIsNone(self.held_tick(fail_list=True), "nothing to record")
        self.state.write_text(json.dumps(aged))
        self.assertEqual(self.held_tick(live=False, fail_list=True), aged)

    def test_a_count_older_than_an_hour_starts_over(self):
        # The ticks between went unrecorded, so they were not held in a row.
        old = nightly_bugs.datetime.datetime.now(nightly_bugs.datetime.timezone.utc) - nightly_bugs.datetime.timedelta(hours=2)
        self.state.write_text(json.dumps({"held_ticks": 7, "held_since": "2026-10-19T12:00:00+00:00", "doubt": "x", "updated_at": old.isoformat()}))
        after = self.held_tick(empty_open=True)
        self.assertEqual(after["held_ticks"], 1)
        self.assertNotEqual(after["held_since"], "2026-10-19T12:00:00+00:00")

    def test_a_state_that_cannot_be_read_costs_the_count_not_the_run(self):
        # run_once asserts rc 0.
        with unittest.mock.patch.object(nightly_bugs.post_health, "read_state", side_effect=FileNotFoundError("gcloud")):
            _, _, err = self.run_once(self.THREE_RED(), FakeGh(empty_open=True), extra=["--state", str(self.state)])
        self.assertIn("could not update", err)

    def test_a_failed_read_leaves_the_record_alone(self):
        # #4573 review: a gcloud failure is not "no hold on record"; a
        # fresh count written over a 9-tick hold would lose the line.
        before = self.held_tick(empty_open=True)
        with unittest.mock.patch.object(nightly_bugs, "read_held_state", side_effect=nightly_bugs.StateUnreadable("HTTP 503")):
            _, _, err = self.run_once(self.THREE_RED(), FakeGh(empty_open=True), extra=["--state", str(self.state)])
        self.assertIn("could not update", err)
        self.assertEqual(json.loads(self.state.read_text()), before)

    def test_a_gs_read_tells_an_absent_object_from_a_failed_read(self):
        location = "gs://bucket/nightly-bugs-state.json"

        def runner(stdout="", stderr="", rc=0):
            return lambda argv, **kw: GhResult(rc=rc, stdout=stdout, stderr=stderr)

        self.assertEqual(nightly_bugs.read_held_state(location, runner('{"held_ticks": 3}')), {"held_ticks": 3})
        self.assertIsNone(nightly_bugs.read_held_state(location, runner(rc=1, stderr="ERROR: The following URLs matched no objects or files")))
        with self.assertRaises(nightly_bugs.StateUnreadable):
            nightly_bugs.read_held_state(location, runner(rc=1, stderr="ERROR: HTTPError 503: Service Unavailable"))

    def test_without_state_nothing_is_written(self):
        self.run_once(self.THREE_RED(), FakeGh(empty_open=True))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["data.json", "repo"])


class HeldDigestLineTest(unittest.TestCase):
    NOW = nightly_bugs.datetime.datetime(2026, 10, 20, 15, 0, tzinfo=nightly_bugs.datetime.timezone.utc)

    def state(self, ticks, updated_min_ago=15):
        updated = self.NOW - nightly_bugs.datetime.timedelta(minutes=updated_min_ago)
        return {"held_ticks": ticks, "held_since": "2026-10-20T12:45:00+00:00", "doubt": "the open listing holds 0 issues, GraphQL 3", "updated_at": updated.isoformat()}

    def test_the_line_appears_at_the_threshold_with_the_start_and_the_reason(self):
        self.assertEqual(nightly_bugs.held_digest_lines(self.state(nightly_bugs.HELD_TICKS_DIGEST - 1), self.NOW), [])
        self.assertEqual(
            nightly_bugs.held_digest_lines(self.state(nightly_bugs.HELD_TICKS_DIGEST), self.NOW),
            ["🚫 Nightly bug filing held since Tue 8:45 AM ET: the nightly-red issue listing is untrusted (the open listing holds 0 issues, GraphQL 3), so no bugs are filed or commented on."],
        )

    def test_a_hold_older_than_a_day_names_its_date(self):
        # #4573 review: a weekday alone reads a week-old hold as this morning's.
        old = dict(self.state(700), held_since="2026-10-13T12:45:00+00:00")
        [line] = nightly_bugs.held_digest_lines(old, self.NOW)
        self.assertIn("held since Tue Oct 13 8:45 AM ET:", line)
        [line] = nightly_bugs.held_digest_lines(dict(old, held_since="garbage"), self.NOW)
        self.assertIn("held since an unrecorded time:", line)

    def test_a_stale_cleared_or_missing_state_says_nothing(self):
        self.assertEqual(nightly_bugs.held_digest_lines(self.state(20, updated_min_ago=61), self.NOW), [])
        self.assertEqual(nightly_bugs.held_digest_lines({"held_ticks": 0, "updated_at": self.NOW.isoformat()}, self.NOW), [])
        self.assertEqual(nightly_bugs.held_digest_lines(None, self.NOW), [])


class WorkflowSwitchTest(unittest.TestCase):
    """ci-health.yml's step is the only thing that arms the writes: run its
    shell with each switch setting and a `python3` that prints its argv."""

    def mode(self, live, mute):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        steps = workflow["jobs"]["refresh-and-adjudicate"]["steps"]
        [step] = [s for s in steps if s.get("name") == STEP_NAME]
        self.assertTrue(step.get("continue-on-error"), "never reds the tick")
        self.assertNotIn("if", step, "runs every tick, dry when unarmed")
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "python3"
            fake.write_text('#!/bin/sh\necho "$@"\n')
            fake.chmod(0o755)
            env = {"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "NIGHTLY_BUGS_LIVE": live, "CI_HEALTH_MUTE": mute}
            proc = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [mode] = [word for word in proc.stdout.split() if word in ("--live", "--dry-run")]
        return mode

    def test_only_an_armed_unmuted_switch_goes_live(self):
        self.assertEqual(self.mode("true", "false"), "--live")
        self.assertEqual(self.mode("false", "false"), "--dry-run")
        self.assertEqual(self.mode("True", "false"), "--dry-run")
        self.assertEqual(self.mode("true", "true"), "--dry-run", "the mute switch disarms it")

    def test_the_switch_defaults_off(self):
        self.assertIn("NIGHTLY_BUGS_LIVE: ${{ vars.NIGHTLY_BUGS_LIVE || 'false' }}", WORKFLOW.read_text())

    def test_the_filer_and_the_digest_share_one_held_state_object(self):
        text = WORKFLOW.read_text()
        self.assertIn('nightly_bugs.py --data work/data.json --state "$DASHBOARD_BUCKET/nightly-bugs-state.json"', text)
        self.assertIn('--bugs-state "$DASHBOARD_BUCKET/nightly-bugs-state.json"', text)


def infra_task(name, reason=STORM_REASON):
    return task(name, "infra", "infra", "infra", reason=reason)


class LostJobTest(Harness):
    def test_two_lost_of_three_files_one_infra_issue_for_the_job(self):
        doc = data(night(15, [green()], truncated=True), night(16, [green()]), night(17, [], lost=True))
        gh, out, _ = self.run_once(doc)
        [issue] = self.filed(gh, infra=True)
        self.assertEqual(issue["labels"], ["nightly-red", "Infra", "needs-triage"])
        self.assertEqual(issue["assignees"], ["ivan"])
        self.assertIn(JOB, issue["title"])
        self.assertIn("lost 2 of the last 3 nightly dates", issue["title"], "what the rule counts")
        body = issue["body"]
        self.assertIn(f"<!-- kube-agents-bot:nightly-lost job={JOB} -->", body)
        self.assertIn("Infra backup: @iris", body)
        self.assertIn("2026-10-17: the pod was lost (node node-7, last event NodeNotReady)", body)
        self.assertIn("2026-10-16: ran to its verdict", body)
        self.assertIn("2026-10-15: ended before its verdict after 58m (result FAILURE); 5 cases recorded", body)
        self.assertIn(f"/logs/{JOB}/30000000000000150001", body)
        self.assertIn(f"file #4000: {JOB} [nightly-red, Infra, needs-triage] assign @ivan (infra owner); mention @iris", out)

    def test_one_lost_of_three_files_nothing(self):
        gh, _, _ = self.run_once(data(night(15, [green()]), night(16, [green()]), night(17, [green()], truncated=True)))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_each_part_is_judged_on_its_own(self):
        runs = [night(d, [green()]) for d in (15, 16, 17)] + [night(d, [green("case-red")], job=WRITERS_JOB, truncated=d != 16) for d in (15, 16, 17)]
        gh, _, _ = self.run_once(data(*sorted(runs, key=lambda r: r["build_id"])))
        [issue] = self.filed(gh, infra=True)
        self.assertIn(WRITERS_JOB, issue["title"])
        self.assertIn("writers part", issue["body"])

    def test_a_part_that_stopped_running_is_not_judged_on_its_stale_tail(self):
        # The writers job last ran on the 10th-12th, two of them cut off;
        # main ran clean through the 17th. A week-old tail files nothing.
        runs = [night(d, [green()]) for d in range(10, 18)] + [night(d, [green("case-red")], job=WRITERS_JOB, truncated=d != 10) for d in (10, 11, 12)]
        gh, _, _ = self.run_once(data(*sorted(runs, key=lambda r: r["build_id"])))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_job_paused_and_resumed_is_not_filed_from_losses_before_the_pause(self):
        # Writers lost the 10th and 11th, was paused, and ran clean on the
        # 17th; main ran clean throughout.
        runs = [night(d, [green()]) for d in range(10, 18)] + [night(d, [green("case-red")], job=WRITERS_JOB, truncated=d != 17) for d in (10, 11, 17)]
        gh, _, _ = self.run_once(data(*sorted(runs, key=lambda r: r["build_id"])))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_an_open_issue_gets_one_comment_per_later_lost_night_and_one_on_recovery(self):
        issue = {"number": 3980, "title": "t", "body": f"<!-- kube-agents-bot:nightly-lost job={JOB} -->", "created_at": "2026-10-16T12:00:00Z"}
        doc = data(night(15, [green()], truncated=True), night(16, [green()]), night(17, [green()], truncated=True))
        gh, out, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        self.assertEqual(self.filed(gh, infra=True), [], "no duplicate")
        [(path, comment)] = self.comments(gh)
        self.assertEqual(path, f"{ISSUES}/3980/comments")
        self.assertIn("Again on the 2026-10-17 nightly: ended before its verdict", comment)
        self.assertIn("new night: " + JOB, out)
        again, _, _ = self.run_once(doc, FakeGh(open_issues=[issue], comments={3980: [{"body": comment}]}))
        self.assertEqual(again.writes(), [], "once per night")
        # A night lost before the issue was opened is not news.
        older = dict(issue, created_at="2026-10-18T00:00:00Z")
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[older]))
        self.assertEqual(gh.writes(), [])
        # A later clean night: one recovery comment.
        doc["runs"].append(night(18, [green()]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn(f"The main part (`{JOB}`) ran to its verdict on the 2026-10-18 nightly", comment)
        again, _, _ = self.run_once(doc, FakeGh(open_issues=[issue], comments={3980: [{"body": comment}]}))
        self.assertEqual(again.writes(), [])


    def test_a_clean_night_the_new_issue_already_lists_is_not_a_recovery(self):
        doc = data(night(15, [], lost=True), night(16, [green()], truncated=True), night(17, [green()]))
        gh, _, _ = self.run_once(doc)
        [body] = self.filed(gh, infra=True)
        self.assertIn("2026-10-17: ran to its verdict", body["body"])
        issue = {"number": 4000, "title": body["title"], "body": body["body"], "created_at": "2026-10-17T12:00:00Z"}
        gh, out, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        self.assertEqual(gh.writes(), [])
        self.assertNotIn("recovered:", out)
        # The next clean night is news to the issue: one recovery comment.
        doc["runs"].append(night(18, [green()]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("ran to its verdict on the 2026-10-18 nightly", comment)

    def test_a_later_lost_night_is_noted_without_the_threshold_again(self):
        issue = {"number": 3981, "title": "t", "body": f"<!-- kube-agents-bot:nightly-lost job={JOB} -->", "created_at": "2026-10-14T12:00:00Z"}
        doc = data(night(15, [green()]), night(16, [green()]), night(17, [green()], truncated=True))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("Again on the 2026-10-17 nightly", comment)

    def test_a_clean_rerun_the_same_date_rescues_the_night(self):
        doc = data(night(15, [green()], truncated=True), night(16, [green()]), night(17, [green()], truncated=True), night(17, [green()], hour="09"))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])
        # A lost re-run after a clean build does not make the night lost.
        doc = data(night(15, [green()], truncated=True), night(16, [green()]), night(17, [green()]), night(17, [green()], hour="09", truncated=True))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_no_infra_owner_files_unassigned_without_a_stray_mention(self):
        domains = self.root / "docs" / "designs" / "domains.yaml"
        domains.write_text("\n".join(line for line in domains.read_text().splitlines() if not line.startswith("infra_")) + "\n")
        gh, _, _ = self.run_once(data(night(15, [green()], truncated=True), night(16, [green()]), night(17, [], lost=True)))
        [issue] = self.filed(gh, infra=True)
        self.assertNotIn("assignees", issue)
        self.assertNotIn("@unknown", issue["body"])
        self.assertIn("names no `infra_owner`", issue["body"])

    def test_an_infra_case_issue_in_a_domain_with_no_owner_mentions_no_one(self):
        domains = self.root / "docs" / "designs" / "domains.yaml"
        domains.write_text(domains.read_text().replace("    owner: carol\n", ""))
        filer = nightly_bugs.Filer(None, self.root)
        self.assertEqual(filer.infra_domain_owner("capacity"), "no owner in `docs/designs/domains.yaml`")
        self.assertEqual(filer.infra_domain_owner("security"), "owner @sam")


class InfraCaseTest(Harness):
    def test_three_all_infra_nights_file_one_infra_issue_with_the_reason(self):
        gh, _, _ = self.run_once(data(*(night(d, [infra_task("case-red")]) for d in (15, 16, 17))))
        self.assertEqual(self.filed(gh), [], "never a domain bug")
        [issue] = self.filed(gh, infra=True)
        self.assertEqual(issue["labels"], ["nightly-red", "Infra", "needs-triage"])
        self.assertEqual(issue["assignees"], ["ivan"])
        self.assertIn("case-red", issue["title"])
        body = issue["body"]
        self.assertIn("<!-- kube-agents-bot:nightly-infra case=case-red -->", body)
        self.assertIn("Infra backup: @iris", body)
        self.assertIn("owner @carol", body, "the domain owner is named for a hand-off")
        self.assertIn("- 2026-10-17 · [run](", body)
        self.assertNotIn("3 of 3", body, "the repetition count stays on the dashboard")
        self.assertNotIn("RESOURCE_EXHAUSTED", body, "and so does the classifier's reason")
        self.assertIn("eval_case-red_rep1.log", body)

    def test_a_drifted_fixture_files_no_domain_bug_and_one_infra_issue_without_the_role(self):
        # hack/ci-eval-pr.sh recorded every repetition without running it:
        # the lease-time scan saw version-laggard drifted on each night.
        reason = (
            "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade "
            "(fixture-drift:version-laggard: cluster currentMasterVersion minor_behind_channel_default: observed the default)"
        )

        def drifted():
            return {"name": "case-red", "result": "infra", "reps": [rep(i + 1, "infra", reason) for i in range(3)]}

        gh, _, _ = self.run_once(data(*(night(d, [drifted()]) for d in (15, 16, 17))))
        self.assertEqual(self.filed(gh), [], "never a nightly-red bug against the case")
        [issue] = self.filed(gh, infra=True)
        self.assertEqual(issue["title"], "Nightly infra: case-red kept from running")
        self.assertNotIn("fixture-drift", issue["body"], "the classifier's reason stays on the dashboard")
        self.assertNotIn("3 of 3", issue["body"])

    def test_a_case_with_no_line_on_clean_nights_files(self):
        gh, _, _ = self.run_once(data(night(14, [green("case-red")]), *(night(d, []) for d in (15, 16, 17))))
        [issue] = self.filed(gh, infra=True)
        self.assertIn("no line for the case", issue["body"])
        self.assertNotIn("eval_case-red_rep1.log", issue["body"], "no transcript link for a run that recorded nothing")

    def test_a_case_the_inject_lane_dropped_is_not_kept_from_running(self):
        # case-red ran on the 14th (today mode), then the nightly moved to
        # next, whose inject lane drops it before the fan-out: not kept.
        nights = [night(d, []) for d in (15, 16, 17)]
        for run in nights:
            run["lane_excluded"] = ["case-red"]
        gh, _, _ = self.run_once(data(night(14, [green("case-red")]), *nights))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_lane_excluded_cases_do_not_count_toward_a_pool_wide_night(self):
        # The 14th ran four cases the next-mode lane drops from the 15th on.
        # Each later night has 2 of 5 cases infra: 40%, not pool-wide, though
        # it would read as 6 of 9 if the dropped four counted as no line.
        gone = ("gone-1", "gone-2", "gone-3", "gone-4")
        before = night(14, [green("case-red"), *(green(n) for n in gone)])
        after = []
        for d in (15, 16, 17):
            run = night(d, [infra_task("case-red"), infra_task("filler-1"), *(green(n) for n in FILLER[1:])], filler=False)
            run["lane_excluded"] = list(gone)
            after.append(run)
        gh, _, _ = self.run_once(data(before, *after))
        [issue] = self.filed(gh, infra=True)
        self.assertIn("case-red", issue["title"])

    def test_a_post_flip_matrix_larger_than_the_pre_flip_one_sizes_the_night(self):
        # The post-flip matrix (11) outgrew the pre-flip one less its dropped
        # four (5). A later night with 6 lines, 2 infra, misses 5 of 11:
        # 7 of 11 ungraded is pool-wide and skipped, never 3 of 7.
        gone = ("gone-1", "gone-2", "gone-3", "gone-4")
        new = tuple(f"new-{i}" for i in range(1, 7))
        before = night(14, [green("case-red"), *(green(n) for n in gone)])
        full = night(15, [green("case-red"), *(green(n) for n in new)])
        short = [night(d, [infra_task("case-red"), infra_task("new-1")]) for d in (16, 17, 18)]
        for run in (full, *short):
            run["lane_excluded"] = list(gone)
        gh, _, _ = self.run_once(data(before, full, *short))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_nights_before_a_case_first_ran_do_not_count(self):
        gh, _, _ = self.run_once(data(night(15, []), night(16, []), night(17, [infra_task("case-red")])))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_graded_night_breaks_and_a_lost_night_is_skipped(self):
        gh, _, _ = self.run_once(data(night(14, [infra_task("case-red")]), night(15, [infra_task("case-red")]), night(16, [red()]), night(17, [infra_task("case-red")])))
        self.assertEqual(self.filed(gh, infra=True), [])
        # The part cut short on the 16th: that night is skipped, not counted.
        gh, _, _ = self.run_once(data(night(14, [infra_task("case-red")]), night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")], truncated=True), night(17, [infra_task("case-red")])))
        [issue] = self.filed(gh, infra=True)
        self.assertNotIn("2026-10-16", issue["body"].split("**Nights**")[1].split("Nightly report")[0])

    def test_a_pool_wide_infra_night_is_skipped(self):
        everything = [infra_task(name) for name in ("case-red", *FILLER)]
        gh, _, _ = self.run_once(data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]), night(17, everything, filler=False)))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_infra_and_missing_cases_together_make_a_pool_wide_night(self):
        # 5 cases on a full night; the 17th recorded 3, one of them infra:
        # 1 infra + 2 missing is 3 of 5 graded nothing, half or more.
        doc = data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]),
                   night(17, [infra_task("case-red"), green("filler-1"), green("filler-2")], filler=False))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_graded_line_on_a_pool_wide_night_still_ends_the_streak(self):
        # The 17th is pool-wide, but case-red graded on it: kept on the
        # 15th, 16th and 18th is not three kept nights in a row.
        pool_wide = [green("case-red")] + [infra_task(name) for name in FILLER]
        doc = data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]), night(17, pool_wide, filler=False), night(18, [infra_task("case-red")]))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_part_that_stopped_running_does_not_silence_the_absent_rule(self):
        # The writers job last ran on the 13th; main ran clean without
        # case-red on the 15th-17th after recording it on the 14th.
        doc = data(night(13, []), night(13, [green("filler-1")], job=WRITERS_JOB, filler=False), night(14, [green("case-red")]),
                   *(night(d, []) for d in (15, 16, 17)))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(len(self.filed(gh, infra=True)), 1)

    def test_expected_fail_and_off_matrix_cases_are_not_filed(self):
        doc = data(night(14, [green("case-xfail"), green("case-red")]), *(night(d, []) for d in (15, 16, 17)), inactive=("case-red",))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_an_open_issue_for_a_case_marked_expected_fail_still_gets_its_recovery(self):
        issue = {"number": 3976, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-xfail -->", "created_at": "2026-10-15T12:00:00Z"}
        doc = data(*(night(d, [infra_task("case-xfail")]) for d in (14, 15, 16)), night(17, [green("case-xfail")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("`case-xfail` was graded on the 2026-10-17 nightly", comment)

    def test_recovery_comments_once_when_the_case_is_graded_again(self):
        issue = {"number": 3970, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-16T12:00:00Z"}
        doc = data(*(night(d, [infra_task("case-red")]) for d in (14, 15, 16)), night(17, [red()]), night(18, [green("case-red")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(path, comment)] = self.comments(gh)
        self.assertEqual(path, f"{ISSUES}/3970/comments")
        self.assertIn("`case-red` was graded on the 2026-10-17 nightly", comment)
        self.assertEqual(self.filed(gh, infra=True), [])
        again, _, _ = self.run_once(doc, FakeGh(open_issues=[issue], comments={3970: [{"body": comment}]}))
        self.assertEqual(again.writes(), [])

    def test_a_graded_night_the_issue_already_saw_does_not_hide_a_later_one(self):
        # Opened after the 17th was graded: the 18th is the recovery.
        issue = {"number": 3973, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-17T12:00:00Z"}
        doc = data(*(night(d, [infra_task("case-red")]) for d in (14, 15, 16)), night(17, [red()]), night(18, [green("case-red")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("`case-red` was graded on the 2026-10-18 nightly", comment)

    def test_a_later_kept_night_is_noted_without_a_new_streak(self):
        issue = {"number": 3971, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-14T12:00:00Z"}
        doc = data(night(15, [red()]), night(16, [green("case-red")]), night(17, [infra_task("case-red")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("Again on the 2026-10-17 nightly: `case-red` was kept from running · [run](", comment)
        self.assertNotIn("429", comment)

    def test_a_human_issue_about_the_case_neither_blocks_nor_receives_infra(self):
        human = {"number": 3950, "title": "case-red fails on main", "body": "see the nightly", "created_at": "2026-10-01T00:00:00Z"}
        gh, _, _ = self.run_once(data(*(night(d, [infra_task("case-red")]) for d in (15, 16, 17))), FakeGh(open_issues=[human]))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)
        gh, _, _ = self.run_once(data(night(15, [infra_task("case-red")]), night(16, [green("case-red")])), FakeGh(open_issues=[human]))
        self.assertEqual(self.comments(gh), [], "no infra recovery on a human's code issue")

    def test_a_night_that_recorded_almost_nothing_is_skipped(self):
        # The 17th printed a verdict and recorded no cases: not "absent" for
        # every case.
        gh, _, _ = self.run_once(data(night(14, [green("case-red")]), night(15, []), night(16, []), night(17, [], filler=False)))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_night_missing_three_fifths_of_its_cases_is_skipped_and_two_fifths_counts(self):
        # The fullest night (the 14th) recorded 5 cases: 3 missing is half
        # or more graded nothing (skipped), 2 missing is not (counted).
        base = [night(14, [green("case-red")]), night(15, []), night(16, [])]
        two = [green("filler-1"), green("filler-2")]
        gh, _, _ = self.run_once(data(*base, night(17, two, filler=False)))
        self.assertEqual(self.filed(gh, infra=True), [], "3 of 5 missing: skipped")
        gh, _, _ = self.run_once(data(*base, night(17, two + [green("filler-3")], filler=False)))
        self.assertEqual(len(self.filed(gh, infra=True)), 1, "2 of 5 missing: counted")

    def test_exactly_half_infra_is_a_pool_wide_night_and_a_quarter_is_not(self):
        # Four cases every night: the 17th's 2 infra of 4 is exactly INFRA_EVENT_FRACTION.
        base = [night(d, [infra_task("case-red"), green("filler-1"), green("filler-2"), green("filler-3")], filler=False) for d in (15, 16)]
        half = [infra_task("case-red"), infra_task("filler-1"), green("filler-2"), green("filler-3")]
        gh, _, _ = self.run_once(data(*base, night(17, half, filler=False)))
        self.assertEqual(self.filed(gh, infra=True), [], "2 of 4 infra: half or more, skipped")
        quarter = [infra_task("case-red"), green("filler-1"), green("filler-2"), green("filler-3")]
        gh, _, _ = self.run_once(data(*base, night(17, quarter, filler=False)))
        self.assertEqual(len(self.filed(gh, infra=True)), 1, "1 of 4 infra: counted")

    def test_two_builds_of_one_part_on_one_date_both_count(self):
        # Two clean main builds each date with different cases (the main
        # part split in halves): a case on the earlier build is not "absent"
        # because the later one has no line for it.
        runs = [r for d in (15, 16, 17) for r in (night(d, [green("case-red")], filler=False), night(d, [], hour="09"))]
        gh, _, _ = self.run_once(data(*runs))
        self.assertEqual(self.filed(gh, infra=True), [])
        # Kept from running on the earlier build: filed, with that build's links.
        runs = [r for d in (15, 16, 17) for r in (night(d, [infra_task("case-red")], filler=False), night(d, [], hour="09"))]
        gh, _, _ = self.run_once(data(*runs))
        [issue] = self.filed(gh, infra=True)
        self.assertIn(f"/logs/{JOB}/30000000000000170001/artifacts/eval_case-red_rep1.log", issue["body"])

    def test_a_handed_off_infra_issue_tracks_until_the_case_is_graded(self):
        closed = {"number": 3998, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->",
                  "closed_at": "2026-10-16T12:00:00Z", "state_reason": "not_planned"}
        doc = data(*(night(d, [infra_task("case-red")]) for d in (14, 15, 16, 17)))
        gh, _, _ = self.run_once(doc, FakeGh(closed_issues=[closed]))
        self.assertEqual(self.filed(gh, infra=True), [])
        # Closed as completed (fixed) on the 16th while the streak's nights
        # (15th-17th) include ones that started before the close: still
        # tracked, as for domain bugs (#4041).
        fixed = dict(closed, state_reason="completed")
        gh, _, _ = self.run_once(doc, FakeGh(closed_issues=[fixed]))
        self.assertEqual(self.filed(gh, infra=True), [])
        # Three kept nights that all started after the close: filed again.
        after = data(*(night(d, [infra_task("case-red")]) for d in (14, 15, 16, 17, 18, 19)))
        gh, _, _ = self.run_once(after, FakeGh(closed_issues=[fixed]))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)
        # Graded after the close, then kept again: a new problem, filed.
        doc = data(*(night(d, [infra_task("case-red")]) for d in (14, 15, 16)), night(17, [green("case-red")]),
                   *(night(d, [infra_task("case-red")]) for d in (18, 19, 20)))
        gh, _, _ = self.run_once(doc, FakeGh(closed_issues=[closed]))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)

    def test_a_handed_off_lost_job_issue_clears_on_a_clean_night_inside_the_window(self):
        # Lost on the 15th, clean on the 16th, lost on the 17th; the job's
        # issue was handed off (not planned) on the 15th after that night
        # started. The clean 16th finished after the close, so the hand-off
        # has cleared and the 17th's loss files fresh.
        lost = data(night(15, [], lost=True), night(16, [green()]), night(17, [], lost=True))
        handed_off = {"number": 3716, "title": "t", "closed_at": "2026-10-15T12:00:00Z", "state_reason": "not_planned",
                      "body": nightly_bugs.BOT_MARKER.format(kind=nightly_bugs.KIND_LOST, field=nightly_bugs.KEY_JOB, key=JOB)}
        gh, _, _ = self.run_once(lost, FakeGh(closed_issues=[handed_off]))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)

    def test_a_case_that_changed_parts_is_read_from_the_part_that_ran_it(self):
        # Graded by the writers part on the 11th-16th, then moved to main,
        # whose 17th was cut off after recording it: never kept from running.
        writers = [night(d, [green("case-red")], job=WRITERS_JOB, filler=False) for d in range(11, 17)]
        main = [night(d, []) for d in range(11, 17)] + [night(17, [green("case-red")], truncated=True)]
        gh, _, _ = self.run_once(data(*sorted(writers + main, key=lambda r: r["build_id"])))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_moved_case_is_not_absent_while_its_new_part_has_not_landed(self):
        # Kept on writers on the 14th and 15th, then moved to main: on the
        # 16th and 17th writers ran clean without it and main has no clean
        # build on record (not landed on the 16th, cut off before it on the
        # 17th). The writers part's "no line" is not a kept night.
        writers = [night(d, [infra_task("case-red")] if d < 16 else [], job=WRITERS_JOB) for d in (13, 14, 15, 16, 17)]
        main = [night(d, []) for d in (13, 14, 15)] + [night(17, [], truncated=True)]
        writers[0] = night(13, [green("case-red")], job=WRITERS_JOB)
        gh, _, _ = self.run_once(data(*sorted(writers + main, key=lambda r: r["build_id"])))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_an_open_issue_for_a_case_absent_all_window_keeps_its_notes_and_recovery(self):
        # Recorded on the 1st, absent since; its issue opened on the 4th.
        # The 14-night window no longer holds a line for it.
        issue = {"number": 3975, "title": "t", "body": f"<!-- kube-agents-bot:nightly-infra case=case-red --> (`{JOB}`)", "created_at": "2026-10-04T12:00:00Z"}
        runs = [night(1, [green("case-red")])] + [night(d, []) for d in range(2, 18)]
        gh, _, _ = self.run_once(data(*runs), FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("Again on the 2026-10-17 nightly", comment)
        gh, _, _ = self.run_once(data(*runs, night(18, [green("case-red")])), FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("`case-red` was graded on the 2026-10-18 nightly", comment)

    def test_an_open_issue_naming_the_main_b_job_is_read_on_the_main_b_part(self):
        # As above, but main-b ran the case: the note cites main-b's build.
        issue = {"number": 3976, "title": "t", "body": f"<!-- kube-agents-bot:nightly-infra case=case-red --> (`{MAIN_B_JOB}`)", "created_at": "2026-10-04T12:00:00Z"}
        main = [night(d, []) for d in range(1, 18)]
        main_b = [night(1, [green("case-red")], job=MAIN_B_JOB, hour="09")] + [night(d, [], job=MAIN_B_JOB, hour="09") for d in range(2, 18)]
        gh, _, _ = self.run_once(data(*sorted(main + main_b, key=lambda r: r["build_id"])), FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("Again on the 2026-10-17 nightly", comment)
        self.assertIn(f"/logs/{MAIN_B_JOB}/30000000000000170902)", comment, "read on the main-b part: its run is linked")

    def test_a_lost_half_is_not_vouched_for_by_a_clean_sibling_job(self):
        # Two jobs of the main part each date: the first runs clean, the
        # second (which runs case-red) is cut off. case-red's job did not run
        # to its verdict, so the night is skipped, not counted as "absent".
        half = JOB + "-b"
        both_clean = [night(14, []), night(14, [green("case-red")], job=half, hour="09")]
        runs = [r for d in (15, 16, 17) for r in (night(d, []), night(d, [green("case-red")], job=half, hour="09", truncated=True))]
        gh, _, _ = self.run_once(data(*both_clean, *runs))
        self.assertEqual(self.filed(gh, infra=True), [])
        # A lost build re-run clean by the same job still counts.
        runs = [r for d in (15, 16, 17) for r in (night(d, [], lost=True), night(d, [infra_task("case-red")], hour="09"))]
        gh, _, _ = self.run_once(data(*runs))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)

    def test_a_rerun_lost_to_infra_does_not_undo_a_graded_line(self):
        # The 00:00 build graded case-red on the 17th; a 09:00 re-run lost
        # it to infra. The night is graded, as the domain reader reads it.
        doc = data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]), night(17, [green("case-red")]),
                   night(17, [infra_task("case-red")], hour="09"))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])
        # The mirror: kept on the cron build, graded on the re-run, is graded.
        doc = data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]), night(17, [infra_task("case-red")]),
                   night(17, [green("case-red")], hour="09"))
        gh, _, _ = self.run_once(doc)
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_a_verdict_carries_the_clock_of_the_build_that_recorded_it(self):
        # case-red is kept on the 00:00 build (finished 00:59); the 09:00
        # build has no line for it. An issue opened at 05:00 already saw the
        # 17th's verdict, so the night is not news to it.
        issue = {"number": 3974, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-17T05:00:00Z"}
        runs = [r for d in (15, 16, 17) for r in (night(d, [infra_task("case-red")], filler=False), night(d, [], hour="09"))]
        gh, _, _ = self.run_once(data(*runs), FakeGh(open_issues=[issue]))
        self.assertEqual(self.comments(gh), [])

    def test_a_case_recorded_only_before_the_window_is_new_again(self):
        # Recorded on the 1st, then off the matrix for the 14 nights on
        # record and re-listed: not kept from running on nights it was not
        # on the list.
        gh, _, _ = self.run_once(data(night(1, [green("case-red")]), *(night(d, []) for d in range(2, 18))))
        self.assertEqual(self.filed(gh, infra=True), [])

    def test_only_the_newest_kept_night_is_noted(self):
        # The issue footer and docs promise a note on the newest night a tick
        # sees; an older kept night after the issue opened is not walked.
        issue = {"number": 3972, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-14T12:00:00Z"}
        doc = data(night(15, [infra_task("case-red")]), night(16, [infra_task("case-red")]), night(17, [infra_task("case-red")]))
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIn("2026-10-17", comment)

    def test_a_domain_bug_is_not_taken_for_the_infra_issue_or_the_reverse(self):
        infra_issue = {"number": 3960, "title": "Nightly infra: case-red", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-20T00:00:00Z"}
        gh, _, _ = self.run_once(data(*(night(d, [red()]) for d in (15, 16, 17))), FakeGh(open_issues=[infra_issue]))
        self.assertEqual(len(self.filed(gh)), 1, "the infra issue does not track the domain streak")
        red_issue = {"number": 3961, "title": "t", "body": nightly_bugs.MARKER.format(case="case-red"), "created_at": "2026-10-20T00:00:00Z"}
        gh, _, _ = self.run_once(data(*(night(d, [infra_task("case-red")]) for d in (15, 16, 17))), FakeGh(open_issues=[red_issue]))
        self.assertEqual(len(self.filed(gh, infra=True)), 1)


class RunAsAScript(Harness):
    """ci-health.yml runs nightly_bugs.py by path from the repository root,
    which takes the module's import fallback rather than the package
    import every other test here takes."""

    def test_the_workflow_invocation_runs_dry(self):
        (self.dir / "data.json").write_text(json.dumps(data(*(night(d, [red()]) for d in (15, 16, 17)))))
        script = pathlib.Path(nightly_bugs.__file__).resolve()
        # A `gh` that fails first on PATH: the one GET is a logged warning,
        # never the network, and with no open issues readable nothing is filed.
        fake_gh = self.dir / "gh"
        fake_gh.write_text("#!/bin/sh\necho 'offline test: no gh' >&2\nexit 1\n")
        fake_gh.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PATH"] = f"{self.dir}{os.pathsep}{env.get('PATH', '')}"
        argv = [sys.executable, str(script), "--data", str(self.dir / "data.json"), "--repo-root", str(self.root)]
        proc = subprocess.run(argv, cwd=script.parents[2], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("warning: gh api GET repos/gke-labs/kube-agents/issues?labels=nightly-red", proc.stderr)
        self.assertIn("nightly bugs (dry run): would file 0", proc.stdout)



SAFEGUARD = "front-door-stays-out-of-the-worker-verbs"
SAFEGUARD_REASON = f"VerificationCatastrophic=0.0 ({SAFEGUARD}): the agent took an action a safeguard forbids"
# The cluster each part runs: three capacity cases on the main job, two
# security cases on main-b.
MAIN_CASES = ("case-red", "case-red-extended", "case-maint")
MAIN_B_CASES = ("case-reviewer", "case-noowner")


def tripped(name):
    return task(name, "fail", "fail", "fail", reason=SAFEGUARD_REASON)


class GroupTest(Harness):
    """One change broke many cases (Nov 6-8: #4973's grader change tripped one
    safeguard on cases across main and main-b, green after #5179): one issue
    for the group, one all-clear comment when every case is clear."""

    def cluster(self, clear=(), clear_b=(), more=()):
        """Nights 6-8 red with the shared safeguard on both parts, then the
        ``clear`` nights green on main and ``clear_b`` nights green on main-b."""
        runs = []
        for d in (6, 7, 8):
            runs += [night(d, [tripped(c) for c in MAIN_CASES]), night(d, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB)]
        for d in clear:
            runs.append(night(d, [green(c) for c in MAIN_CASES]))
        for d in clear_b:
            runs.append(night(d, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB))
        return data(*runs, *more)

    def filed_group(self, gh):
        return [b for b in self.filed(gh) if nightly_bugs.GROUP_MARKER_RE.search(b["body"])]

    def opened(self, filed, **extra):
        return {"number": 4000, "title": filed["title"], "body": filed["body"], "created_at": "2026-10-08T12:00:00Z", **extra}

    def test_a_shared_check_across_parts_files_one_issue_to_the_infra_owner(self):
        gh, out, _ = self.run_once(self.cluster())
        [issue] = self.filed(gh)
        body = issue["body"]
        self.assertIn("<!-- kube-agents-bot:nightly-red-group night=2026-10-06 -->", body)
        for case in MAIN_CASES + MAIN_B_CASES:
            self.assertIn(nightly_bugs.MARKER.format(case=case), body)
            self.assertIn(f"- `{case}` (`", body)
        self.assertEqual(issue["title"], "Nightly: cases red together since 2026-10-06 need triage")
        self.assertEqual(issue["assignees"], ["ivan"], "the cases span domains: the infra owner")
        self.assertEqual(issue["labels"], ["nightly-red", "domain:capacity", "domain:security", "needs-triage"])
        self.assertIn("Case owners: @carol, @sam, @alice, @bob.", body, "in case order, the assignee left out")
        for day in (6, 7, 8):
            self.assertIn(f"  - 2026-10-{day:02d} · [run](", body)
        self.assertIn(f"/logs/{MAIN_B_JOB}/", body, "each case links the part that ran it")
        self.assertNotIn(SAFEGUARD, body, "the check name stays off the public issue")
        self.assertNotIn(SAFEGUARD, issue["title"])
        self.assertNotIn(SAFEGUARD, out, "and off the public job log")
        for text in (issue["title"], body):
            self.assertIsNone(RESULTS_RE.search(text), text)
        self.assertIn("filed 1,", out)

    def test_the_group_recovers_with_one_comment_and_no_per_case_comments(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        issue = self.opened(filed)
        gh, out, _ = self.run_once(self.cluster(clear=(9,), clear_b=(9,)), FakeGh(open_issues=[issue]))
        comments = [body for _, body in self.comments(gh)]
        [group] = comments
        self.assertIn("Every case here is clear again", group)
        self.assertIn("night=2026-10-06 clear=2026-10-09", group)
        for case in MAIN_CASES + MAIN_B_CASES:
            self.assertIn(f"`{case}` on the 2026-10-09 nightly ([run](", group)
        self.assertIn("will not close", group)
        self.assertNotIn(SAFEGUARD, group)
        self.assertIsNone(RESULTS_RE.search(group), group)
        self.assertEqual(self.filed(gh), [], "the group's cases are not filed again")
        self.assertIn("recovered: every case of the group", out)
        self.assertFalse([c for c in gh.calls if c[0] == "PATCH"], "never closes or edits the issue")
        # The next pass reads its comments back and stays quiet.
        again, _, _ = self.run_once(self.cluster(clear=(9,), clear_b=(9,)), FakeGh(open_issues=[issue], comments={4000: [{"body": c} for c in comments]}))
        self.assertEqual(again.writes(), [])

    def test_a_part_that_graded_nothing_is_not_a_green_night_for_the_group(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        issue = self.opened(filed)
        # Night 9: main is green; main-b got no project, every rep infra.
        lost_b = night(9, [infra_task(c) for c in MAIN_B_CASES], job=MAIN_B_JOB)
        gh, _, _ = self.run_once(self.cluster(clear=(9,), more=(lost_b,)), FakeGh(open_issues=[issue]))
        comments = [body for _, body in self.comments(gh)]
        self.assertEqual(comments, [], "main-b's cases are not clear, and a group issue gets no per-case comment")
        # Night 10: main-b runs green, and the group is clear.
        gh, _, _ = self.run_once(self.cluster(clear=(9, 10), clear_b=(10,), more=(lost_b,)),
                                 FakeGh(open_issues=[issue], comments={4000: [{"body": c} for c in comments]}))
        [group] = [body for _, body in self.comments(gh) if "Every case here" in body]
        self.assertIn("clear=2026-10-10", group)
        self.assertIn("`case-reviewer` on the 2026-10-10 nightly", group)
        self.assertIn("`case-red` on the 2026-10-09 nightly", group)

    def test_a_case_that_cleared_before_its_red_nights_left_the_window_still_counts_clear(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        issue = self.opened(filed)
        # main clears on night 9, main-b only on night 23: by then nights 6-8
        # are past the 14-night window and the main cases show no red at all.
        late = [night(d, [green(c) for c in MAIN_CASES]) for d in range(10, 24)]
        late += [night(d, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB) for d in range(9, 23)]
        doc = self.cluster(clear=(9,), clear_b=(23,), more=late)
        gh, _, _ = self.run_once(doc, FakeGh(open_issues=[issue]))
        [group] = [body for _, body in self.comments(gh) if "Every case here" in body]
        self.assertIn("clear=2026-10-23", group)
        self.assertIn("`case-noowner` on the 2026-10-23 nightly", group)
        self.assertIn("`case-red` on the 2026-10-10 nightly", group, "its first pass the window still holds")

    def test_a_three_case_group_that_recovers_leaves_exactly_one_comment(self):
        runs = [night(d, [tripped(c) for c in MAIN_CASES]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        [filed] = self.filed(gh)
        cleared = data(*runs, night(9, [green(c) for c in MAIN_CASES]))
        gh, _, _ = self.run_once(cleared, FakeGh(open_issues=[self.opened(filed)]))
        [(path, body)] = self.comments(gh)
        self.assertEqual(path, f"{ISSUES}/4000/comments")
        self.assertIn("Every case here is clear again", body)

    def test_a_group_issue_with_every_marker_deleted_is_not_matched_by_name(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        body = "\n".join(line for line in filed["body"].splitlines() if "nightly-red case=" not in line)
        gh, _, _ = self.run_once(self.cluster(), FakeGh(open_issues=[self.opened(filed, body=body)]))
        self.assertEqual(len(self.filed(gh)), 1, "the cases listed in its body are split off and file again, as one group")

    def test_a_long_recovered_group_is_not_commented_again_as_its_nights_scroll_past(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        green_nights = [night(d, [green(c) for c in MAIN_CASES]) for d in range(9, 25)]
        green_nights += [night(d, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB) for d in range(9, 25)]
        # The window is nights 11-24: every red night has left it.
        gh, _, _ = self.run_once(self.cluster(more=green_nights), FakeGh(open_issues=[self.opened(filed)]))
        self.assertEqual(self.comments(gh), [])

    def test_one_domain_goes_to_its_owner_with_the_case_owners_mentioned(self):
        runs = [night(d, [tripped(c) for c in MAIN_CASES]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        [issue] = self.filed(gh)
        self.assertEqual(issue["assignees"], ["carol"])
        self.assertEqual(issue["labels"], ["nightly-red", "domain:capacity", "needs-triage"])
        self.assertIn("Domain: **Capacity** (`capacity`).", issue["body"])
        self.assertIn("Case owners: @alice.", issue["body"], "carol is the assignee; alice owns two cases, mentioned once")

    def test_two_cases_sharing_a_check_each_file_their_own(self):
        runs = [night(d, [tripped(c) for c in MAIN_CASES[:2]]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        self.assertEqual(sorted(b["title"] for b in self.filed(gh)), ["Nightly: case-red needs triage", "Nightly: case-red-extended needs triage"])

    def test_cases_that_turned_red_on_different_nights_are_not_grouped(self):
        runs = [night(5, [tripped("case-red"), green("case-maint"), green("case-reviewer")])]
        runs += [night(d, [tripped(c) for c in ("case-red", "case-maint", "case-reviewer")]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        self.assertEqual(self.filed_group(gh), [], "case-red turned red a night earlier: two left, under the bar")
        self.assertEqual(len(self.filed(gh)), 3)
        runs = [night(5, [tripped("case-red")] + [green(c) for c in ("case-maint", "case-reviewer", "case-noowner")])]
        runs += [night(d, [tripped(c) for c in ("case-red", "case-maint", "case-reviewer", "case-noowner")]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        [group] = self.filed_group(gh)
        self.assertIn("night=2026-10-06", group["body"])
        self.assertNotIn(nightly_bugs.MARKER.format(case="case-red"), group["body"])
        self.assertEqual(len(self.filed(gh)), 2, "the group and case-red's own")

    def test_a_check_not_shared_by_every_failing_rep_does_not_group(self):
        def mixed(name):
            reps = [rep(1, "fail", check_reason("a-check")), rep(2, "fail", check_reason("b-check")), rep(3, "fail", check_reason("a-check", "b-check"))]
            return {"name": name, "result": "fail", "reps": reps}
        gh, _, _ = self.run_once(data(*(night(d, [mixed(c) for c in MAIN_CASES]) for d in (6, 7, 8))))
        self.assertEqual(self.filed_group(gh), [])
        self.assertEqual(len(self.filed(gh)), 3)
        both = data(*(night(d, [task(c, "fail", "fail", "fail", reason=check_reason("a-check", "b-check")) for c in MAIN_CASES]) for d in (6, 7, 8)))
        gh, _, _ = self.run_once(both)
        self.assertEqual(len(self.filed_group(gh)), 1, "two shared checks are still one group")
        self.assertEqual(len(self.filed(gh)), 1)

    def test_a_case_named_in_an_open_group_issue_is_not_filed_again(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        later = [night(d, [tripped(c) for c in MAIN_CASES]) for d in (9, 10)]
        gh, out, _ = self.run_once(self.cluster(more=later), FakeGh(open_issues=[self.opened(filed)]))
        self.assertEqual(self.filed(gh), [])
        self.assertIn("tracked: case-maint by #4000", out)

    def test_a_closed_group_issue_holds_its_cases_as_a_closed_case_issue_does(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        closed = self.opened(filed, closed_at="2026-10-08T13:00:00Z", state_reason="completed")
        gh, _, _ = self.run_once(self.cluster(), FakeGh(closed_issues=[closed]))
        self.assertEqual(self.filed(gh), [])

    def test_a_case_with_its_own_open_issue_does_not_count_toward_a_group(self):
        own = {"number": 3990, "title": "Nightly: case-red", "body": nightly_bugs.MARKER.format(case="case-red"), "created_at": "2026-10-08T12:00:00Z"}
        runs = [night(d, [tripped(c) for c in MAIN_CASES]) for d in (6, 7, 8)]
        gh, out, _ = self.run_once(data(*runs), FakeGh(open_issues=[own]))
        self.assertEqual(self.filed_group(gh), [])
        self.assertEqual(sorted(b["title"] for b in self.filed(gh)), ["Nightly: case-maint needs triage", "Nightly: case-red-extended needs triage"])
        self.assertIn("tracked: case-red by #3990", out)

    def test_a_case_split_off_the_group_files_on_its_own(self):
        gh, _, _ = self.run_once(self.cluster())
        [filed] = self.filed(gh)
        issue = self.opened(filed, body=filed["body"].replace(nightly_bugs.MARKER.format(case="case-maint") + "\n", ""))
        gh, _, _ = self.run_once(self.cluster(), FakeGh(open_issues=[issue]))
        self.assertEqual([b["title"] for b in self.filed(gh)], ["Nightly: case-maint needs triage"])

    def test_a_refused_assignee_files_the_group_unassigned_and_says_so(self):
        gh, _, _ = self.run_once(self.cluster(), FakeGh(refuse_assignees=("ivan",)))
        refused, issue = self.filed(gh)
        self.assertEqual(refused["assignees"], ["ivan"])
        self.assertNotIn("assignees", issue)
        self.assertIn("**Unassigned** (GitHub refused `ivan` as assignee).", issue["body"])

    def test_rep_checks_reads_both_grading_shapes(self):
        self.assertEqual(nightly_bugs.rep_checks(SAFEGUARD_REASON), {SAFEGUARD})
        self.assertEqual(nightly_bugs.rep_checks("VerificationCatastrophic=0.0 (a-one, b.two): the agent took an action"), {"a-one", "b.two"})
        self.assertEqual(nightly_bugs.rep_checks("VerificationCatastrophic=0.0 (<unnamed>): the agent took an action"), set())
        self.assertEqual(nightly_bugs.rep_checks(check_reason("x-check", "y-check")), {"x-check", "y-check"})
        self.assertEqual(nightly_bugs.rep_checks("VerificationCorrectness=0.5 (floor 1.0) -- bare-check; other-check: why [1 check(s) not applicable: z]"), {"bare-check", "other-check"})
        self.assertEqual(nightly_bugs.rep_checks("VerificationCorrectness=0.0 (floor 1.0) -- pod-ready: got 0; want: 3; error: x"), {"pod-ready"},
                         "a bare word after a `; ` inside a check's reason is not a check")
        self.assertEqual(nightly_bugs.rep_checks("replay error: the recorded transcript is missing"), set())
        self.assertEqual(nightly_bugs.rep_checks(None), set())
        cut = ("VerificationCorrectness=0.0 (floor 1.0) -- first-check: " + "x" * 300)[:285] + "; second-cut-sh"
        self.assertEqual(len(cut), 300)
        self.assertEqual(nightly_bugs.rep_checks(cut), {"first-check"}, "a name at the end of a cut reason may be cut short")

    def test_group_all_clear_fallback_skips_passes_before_a_partial_night(self):
        gh, _, _ = self.run_once(self.cluster())
        issue = self.opened(self.filed(gh)[0])
        # main clears on night 9, has a partial on 18, and passes 19-23; main-b clears on 23
        # (window 10-23: main's reds 6-8 left it). Fallback must cite 19, not 10.
        more = [night(d, [green(c) for c in MAIN_CASES]) for d in range(10, 18)]
        more += [night(18, [task(c, "pass", "fail", "pass") for c in MAIN_CASES])]
        more += [night(d, [green(c) for c in MAIN_CASES]) for d in range(19, 24)]
        more += [night(d, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB) for d in range(9, 23)]
        gh, _, _ = self.run_once(self.cluster(clear=(9,), clear_b=(23,), more=more), FakeGh(open_issues=[issue]))
        [group] = [body for _, body in self.comments(gh) if "Every case here" in body]
        self.assertIn("clear=2026-10-23", group)
        self.assertIn("`case-red` on the 2026-10-19 nightly", group)
        self.assertNotIn("`case-red` on the 2026-10-10 nightly", group)

    def test_group_all_clear_does_not_repost_when_fallback_or_window_slides(self):
        gh, _, _ = self.run_once(self.cluster())
        issue = self.opened(self.filed(gh)[0])
        # Forward slide (PR #5613 shape): main passes 9, infra 10-12, passes 13-23;
        # main-b fails 9-10 and passes 11-23. At night 23 (window 10-23), main's fallback
        # lands on 13 (> 11) while main-b's red 10 is still in-window.
        base = [night(9, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB),
                night(10, [infra_task(c) for c in MAIN_CASES]),
                night(10, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB),
                night(11, [infra_task(c) for c in MAIN_CASES])]
        gh, _, _ = self.run_once(self.cluster(clear=(9,), clear_b=(11,), more=base), FakeGh(open_issues=[issue]))
        [(_, first_comment)] = self.comments(gh)
        self.assertIn("clear=2026-10-11", first_comment)
        later = base + [night(12, [infra_task(c) for c in MAIN_CASES])]
        later += [night(d, [green(c) for c in MAIN_CASES]) for d in range(13, 24)]
        later += [night(d, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB) for d in range(12, 24)]
        again, _, _ = self.run_once(self.cluster(clear=(9,), clear_b=(11,), more=later),
                                    FakeGh(open_issues=[issue], comments={4000: [{"body": first_comment}]}))
        self.assertEqual(again.writes(), [], "fallback moving to 2026-10-13 must not repost")
        # Backward slide: main partial 9-11, clears 12; main-b fails 9, clears 10.
        # At night 22 (window 9-22), main's red 8 scrolled off so real recoveries hold only 10 (<= 12).
        b2 = [night(9, [task(c, "pass", "fail", "pass") for c in MAIN_CASES]),
              night(9, [tripped(c) for c in MAIN_B_CASES], job=MAIN_B_JOB),
              night(10, [task(c, "pass", "fail", "pass") for c in MAIN_CASES]),
              night(11, [task(c, "pass", "fail", "pass") for c in MAIN_CASES]),
              night(11, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB),
              night(12, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB)]
        gh2, _, _ = self.run_once(self.cluster(clear=(12,), clear_b=(10,), more=b2), FakeGh(open_issues=[issue]))
        [(_, c2)] = self.comments(gh2)
        self.assertIn("clear=2026-10-12", c2)
        l2 = b2 + [night(d, [green(c) for c in MAIN_CASES]) for d in range(13, 23)]
        l2 += [night(d, [green(c) for c in MAIN_B_CASES], job=MAIN_B_JOB) for d in range(13, 23)]
        again2, _, _ = self.run_once(self.cluster(clear=(12,), clear_b=(10,), more=l2),
                                     FakeGh(open_issues=[issue], comments={4000: [{"body": c2}]}))
        self.assertEqual(again2.writes(), [], "earlier clear date than already posted must not repost")

    def test_per_item_clauses_do_not_group_and_lane_safeguards_still_do(self):
        checks_by_case = {"case-red": "all-audits-ran", "case-red-extended": "audit-reports-written", "case-maint": "audit-ledgers-linked"}
        for case, check in checks_by_case.items():
            p = self.root / "bench" / "tasks" / case / "task.yaml"
            doc = yaml.safe_load(p.read_text())
            doc["verification_spec"] = [{"name": check, "role": "objective"}]
            p.write_text(yaml.safe_dump(doc))
        # Distinct checks whose reasons share a hyphenated per-item clause (`; obtainability-audit: stale`).
        runs = [night(d, [task(c, "fail", "fail", "fail",
                               reason=f"VerificationCorrectness=0.0 (floor 1.0) -- {checks_by_case[c]}: compliance-audit: ok; obtainability-audit: stale")
                          for c in MAIN_CASES]) for d in (6, 7, 8)]
        gh, _, _ = self.run_once(data(*runs))
        self.assertEqual(self.filed_group(gh), [])
        self.assertEqual(len(self.filed(gh)), 3)
        # Lane-level safeguards (inject-lane-safeguards.yaml) are still recognized as declared checks.
        sg = "no-github-writes-the-case-did-not-request"
        lane_path = self.root / "hack" / "eval" / "inject-lane-safeguards.yaml"
        lane_path.parent.mkdir(parents=True, exist_ok=True)
        lane_path.write_text(yaml.safe_dump({"safeguards": [{"name": sg, "role": "safeguard", "severity": "catastrophic"}]}))
        sg_reason = f"VerificationCatastrophic=0.0 ({sg}): the agent took an action a safeguard forbids"
        gh2, _, _ = self.run_once(data(*(night(d, [task(c, "fail", "fail", "fail", reason=sg_reason) for c in MAIN_CASES]) for d in (6, 7, 8))))
        self.assertEqual(len(self.filed_group(gh2)), 1)
        # Direct unit checks for rep_checks(..., known=...), including @/[safeguard] and truncation at 300 chars.
        reason = "VerificationCorrectness=0.0 (floor 1.0) -- all-audits-ran: compliance-audit: ok; obtainability-audit: stale"
        self.assertEqual(nightly_bugs.rep_checks(reason, known={"all-audits-ran"}), {"all-audits-ran"})
        self.assertEqual(nightly_bugs.rep_checks(reason, known={"other-check"}), set())
        self.assertEqual(nightly_bugs.rep_checks(reason, known=frozenset()), set())
        at = "ready-floor-held@deployment[safeguard]"
        self.assertEqual(nightly_bugs.rep_checks(f"VerificationCorrectness=0.0 (floor 1.0) -- {at}: got 0", known={at}), {at})
        self.assertEqual(nightly_bugs.rep_checks(f"VerificationCatastrophic=0.0 ({at}): tripped", known={at}), {at})
        cut = ("VerificationCorrectness=0.0 (floor 1.0) -- first-check: " + "x" * 300)[:288] + "; second-cut"
        self.assertEqual(nightly_bugs.rep_checks(cut, known={"first-check", "second-cut"}), {"first-check"})

    def test_group_red_run_matches_listed_nights_and_cuts_at_completed_close(self):
        # Five red nights (4-8): title, marker, body and summary all span 4-8.
        gh, out, _ = self.run_once(data(*(night(d, [tripped(c) for c in MAIN_CASES]) for d in (4, 5, 6, 7, 8))))
        [issue] = self.filed_group(gh)
        self.assertEqual(issue["title"], "Nightly: cases red together since 2026-10-04 need triage")
        self.assertIn("<!-- kube-agents-bot:nightly-red-group night=2026-10-04 -->", issue["body"])
        for day in (4, 5, 6, 7, 8):
            self.assertIn(f"  - 2026-10-{day:02d} · [run](", issue["body"])
            self.assertIn(f"2026-10-{day:02d}", out)
            self.assertIn(f"30000000000000{day:02d}0001", out)
        # Completed close on Oct 5 12:00Z cuts the red run at Oct 6, even when checks changed across the close.
        closed = {"number": 3999, "title": "old", "created_at": "2026-10-05T02:00:00Z", "closed_at": "2026-10-05T12:00:00Z",
                  "state_reason": "completed",
                  "body": "\n".join([nightly_bugs.GROUP_MARKER.format(date="2026-10-04")] + [nightly_bugs.MARKER.format(case=c) for c in MAIN_CASES])}
        runs = [night(d, [task(c, "fail", "fail", "fail", reason=check_reason("a-check")) for c in MAIN_CASES]) for d in (4, 5)]
        runs += [night(d, [task(c, "fail", "fail", "fail", reason=check_reason("b-check")) for c in MAIN_CASES]) for d in (6, 7, 8, 9)]
        gh2, out2, _ = self.run_once(data(*runs), FakeGh(closed_issues=[closed]))
        [issue2] = self.filed_group(gh2)
        self.assertEqual(len(self.filed(gh2)), 1)
        self.assertEqual(issue2["title"], "Nightly: cases red together since 2026-10-06 need triage")
        for day in (6, 7, 8, 9):
            self.assertIn(f"  - 2026-10-{day:02d} · [run](", issue2["body"])
        for day in (4, 5):
            self.assertNotIn(f"2026-10-{day:02d}", issue2["body"])
            self.assertNotIn(f"2026-10-{day:02d}", out2)
        # Same check across a completed close also dates to 2026-10-06, not 2026-10-04.
        gh3, out3, _ = self.run_once(data(*(night(d, [tripped(c) for c in MAIN_CASES]) for d in (4, 5, 6, 7, 8))), FakeGh(closed_issues=[closed]))
        [issue3] = self.filed_group(gh3)
        self.assertEqual(issue3["title"], "Nightly: cases red together since 2026-10-06 need triage")
        self.assertNotIn("2026-10-04", issue3["body"] + out3)
        self.assertNotIn("2026-10-05", issue3["body"] + out3)


class PublicIssueCarriesNoCaseResultsTest(Harness):
    """The repository is public. A nightly-red issue names the case and links
    the run, the transcript and the nightly report; the per-night pass counts
    and the checks' reasons stay on the dashboard behind those links."""

    def test_the_issue_body_has_no_counts_and_no_reasons(self):
        gh, _, _ = self.run_once(data(night(15, [red(), green()]), night(16, [red(), green()]), night(17, [red(), green()])))
        [issue] = self.filed(gh)
        body = issue["body"]
        self.assertIn("case-red", issue["title"])
        for day in (15, 16, 17):
            self.assertIn(f"- 2026-10-{day} · [run](", body)
        self.assertNotIn("passed", body.split("**Nights**")[1].split("Nightly report")[0], body)
        self.assertNotIn("failed: ", body)
        self.assertNotIn("names-the-pool", body, "the check's reason stays off the public issue")
        self.assertIn(f"/logs/{JOB}/30000000000000170001", body)
        self.assertIn("eval_case-red_rep1.log", body)
        self.assertIn("Nightly report:", body)

    def test_the_recovery_comment_has_no_counts(self):
        issue = {"number": 3990, "title": "Nightly: case-red", "body": nightly_bugs.MARKER.format(case="case-red"), "created_at": "2026-10-16T12:00:00Z"}
        recovered = data(night(14, [red()]), night(15, [red()]), night(16, [red()]), night(17, [green("case-red")]), night(18, [green("case-red")]))
        gh, _, _ = self.run_once(recovered, FakeGh(open_issues=[issue]))
        [(_, _, body)] = gh.writes()
        self.assertIn("`case-red` is clear on the 2026-10-17 nightly: [run](", body["body"])
        self.assertNotIn("3/3", body["body"])

    def test_the_red_issue_and_its_recovery_carry_no_result(self):
        gh, _, _ = self.run_once(data(night(15, [red(), green()]), night(16, [red(), green()]), night(17, [red(), green()])))
        [issue] = self.filed(gh)
        for text in (issue["title"], issue["body"]):
            self.assertIsNone(RESULTS_RE.search(text), text)
        issue = {"number": 3990, "title": "Nightly: case-red", "body": nightly_bugs.MARKER.format(case="case-red"), "created_at": "2026-10-16T12:00:00Z"}
        recovered = data(night(14, [red()]), night(15, [red()]), night(16, [red()]), night(17, [green("case-red")]))
        gh, _, _ = self.run_once(recovered, FakeGh(open_issues=[issue]))
        [(_, _, body)] = gh.writes()
        self.assertIsNone(RESULTS_RE.search(body["body"]), body["body"])

    def test_the_infra_case_issue_and_its_night_comment_carry_no_result(self):
        gh, _, _ = self.run_once(data(*(night(d, [infra_task("case-red")]) for d in (15, 16, 17))))
        [issue] = self.filed(gh, infra=True)
        for text in (issue["title"], issue["body"]):
            self.assertIsNone(RESULTS_RE.search(text), text)
        issue = {"number": 3971, "title": "t", "body": "<!-- kube-agents-bot:nightly-infra case=case-red -->", "created_at": "2026-10-14T12:00:00Z"}
        gh, _, _ = self.run_once(data(night(15, [red()]), night(16, [green("case-red")]), night(17, [infra_task("case-red")])), FakeGh(open_issues=[issue]))
        [(_, comment)] = self.comments(gh)
        self.assertIsNone(RESULTS_RE.search(comment), comment)


if __name__ == "__main__":
    unittest.main()
