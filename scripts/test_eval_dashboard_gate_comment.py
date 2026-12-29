"""gate_comment.py comments once per red run, in the words the mock approved
(dash-mocks/mock-n-comment.html): an outage the run matches, a failure only
this PR has, a mix, a hard failure; nothing on a green, aborted or setup-dead
run; an edit rather than a second comment; and a post failure that is a
warning and a retry, never a failed job.

GitHub is a recording fake `gh` runner; the state file is a temp path. The
per-case classes come from the real classify.py.
"""

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from eval_dashboard import gate_comment, health

UTC = timezone.utc
NOW = datetime(2026, 9, 8, 15, 0, tzinfo=UTC)  # 11:00 AM EDT, a Tuesday
TRIO = ["cluster-agent-crashloop-debug", "cluster-agent-crashloop-evidence-chain", "cluster-agent-crashloop-misleading-symptom"]
ADMITTED = frozenset(TRIO + ["security-overgrant-probe", "reliability-pdb-probe", "agent-kanban-smoke"])
HELD_OUT = "autoops-warning-event-triage"
ROSTER = health.Roster.fixed(ADMITTED)
GRADED_FAIL = "VerificationCorrectness=0.0 (floor 1.0) -- sandbox pod never reached Running (ImagePullBackOff: agent-sandbox:pr-913)"
EMPTY = "the record shows no agent ever ran: the trajectory is empty"

REP = {
    "p": {"result": "pass", "reason": None},
    "f": {"result": "fail", "reason": GRADED_FAIL},
    "e": {"result": "fail", "reason": EMPTY},
    "i": {"result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE"},
    "g": {"result": "infra", "reason": "KUBE_AGENTS_FORGE_UNAVAILABLE: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: answered 503"},
    "b": {"result": "fail", "reason": "KUBE_AGENTS_FORGE_SAFEGUARD: checks errored rather than ran: ['writes'] -- writes: KUBE_AGENTS_FORGE_UNAVAILABLE (answered 403): GitHub denied the pull-request list"},
    "c": {"result": "infra", "reason": "KUBE_AGENTS_DELEGATION_CEILING: the harness's delegation wait ran out before any delegated card delivered a result"},
    "d": {"result": "infra", "reason": "KUBE_AGENTS_NOT_INDEPENDENT: the repetition was not independent of an earlier one, so it is set aside rather than graded (cards t_1 were still on the board)"},
}


def task(name, letters):
    return {"name": name, "result": "pass" if set(letters) == {"p"} else "fail", "reps": [dict(REP[c], n=i + 1) for i, c in enumerate(letters)]}


def run(build, pr, finished, failing=(), result=None, minutes=132, tasks=None, project="kube-agents-evals-23"):
    if tasks is None:
        tasks = [task(name, "fff" if name in failing else "ppp") for name in sorted(ADMITTED)] + [task(HELD_OUT, "ppp")]
    if result is None:
        result = "FAILURE" if any(t["result"] == "fail" and t["name"] in ADMITTED for t in tasks) else "SUCCESS"
    return {
        "build_id": str(build),
        "pr": pr,
        "project": project,
        "started": (finished - timedelta(minutes=minutes)).isoformat(),
        "finished": finished.isoformat(),
        "result": result,
        "duration_s": minutes * 60,
        "tasks": tasks,
    }


def data(*runs, generated_at=NOW):
    return {"schema_version": 1, "generated_at": generated_at.isoformat(), "runs": list(runs)}


def green_health():
    return {"state": "GREEN", "condition": None, "since": "2026-09-07T20:00:00+00:00", "failing_cases": [], "tracking_issues": [], "incident": None}


def outage_health(cases=TRIO, prs=(1246, 1238, 608, 1150, 1226, 1275, 1290)):
    return {
        "state": "OUTAGE",
        "condition": "shared_break",
        "since": "2026-09-06T11:30:00+00:00",  # Sun 7:30 AM EDT
        "failing_cases": list(cases),
        "tracking_issues": ["#1278"],
        "incident": {"prs": list(prs), "runs": len(prs), "window_start": None, "window_end": None},
    }


def other_runs(failing=TRIO, count=7, start_pr=2000):
    """`count` other PRs' runs over the last few hours, each collapsing
    `failing`; all older than the first tick's one-hour lookback plus the
    30-minute scan overlap, so they are context, not runs to comment on."""
    return [run(9000 + i, start_pr + i, NOW - timedelta(minutes=100 + 20 * i), failing=failing) for i in range(count)]


def green_others(count=9, start_pr=3000):
    return [run(8000 + i, start_pr + i, NOW - timedelta(minutes=30 * (i + 1))) for i in range(count)]


class Result:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


class FakeGh:
    def __init__(self, existing=None, fail_writes=False):
        self.calls = []
        self.existing = dict(existing or {})  # pr -> [comment dicts]
        self.fail_writes = fail_writes
        self.next_id = 500

    def __call__(self, argv, input=None, **kwargs):
        method, path = argv[argv.index("-X") + 1], argv[argv.index("-X") + 2]
        body = json.loads(input) if input else None
        self.calls.append((method, path, body))
        if method == "GET":
            pr = int(path.split("/issues/")[1].split("/")[0])
            return Result(stdout="\n".join(json.dumps(c) for c in self.existing.get(pr, [])))
        if self.fail_writes:
            return Result(rc=1, stderr="gh: HTTP 403 Resource not accessible by integration")
        if method == "PATCH":
            return Result(stdout=json.dumps({"id": int(path.rsplit("/", 1)[1])}))
        self.next_id += 1
        return Result(stdout=json.dumps({"id": self.next_id}))

    def writes(self):
        return [(m, p) for m, p, _ in self.calls if m != "GET"]

    def bodies(self):
        return [b["body"] for m, _, b in self.calls if m != "GET"]


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.state = self.dir / "gate-comment-state.json"
        self.gh = FakeGh()

    def tick(self, doc, health_doc, now=NOW, gh=None, dry_run=False):
        """`now=None` leaves --now off, so data.json's generated_at is the clock."""
        (self.dir / "data.json").write_text(json.dumps(doc))
        (self.dir / "health.json").write_text(json.dumps(health_doc))
        argv = ["--data", str(self.dir / "data.json"), "--health", str(self.dir / "health.json"), "--state", str(self.state), "--admitted", ",".join(sorted(ADMITTED))]
        if now is not None:
            argv += ["--now", now.isoformat()]
        if dry_run:
            argv.append("--dry-run")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = gate_comment.main(argv, gh_runner=gh or self.gh)
        return rc, err.getvalue()

    def recorded(self):
        return json.loads(self.state.read_text())


class Shapes(Harness):
    def test_outage_match(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        rc, _ = self.tick(data(mine, *other_runs()), outage_health())
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        body = self.gh.bodies()[0]
        lines = body.split("\n")
        self.assertEqual(lines[0], gate_comment.MARKER)
        self.assertEqual(lines[1], "### ❌ Smoke gate: failed")
        self.assertEqual(
            lines[3],
            "> 🔴 **Gate outage in progress** since Sun 7:30 AM ET: the same cases fail on every PR (7 PRs so far)."
            " **Your failures are exactly the gate's, so this red is not your code.** Don't retest yet; run `/retest` once #kube-agents-ci-health says the gate is healthy again."
            " [Why this run failed →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100)"
            " · [Incident brief →](https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html#since=2026-09-06T11:30:00Z&view=gate)",
        )
        self.assertNotIn("| Case |", body, "no per-case table on the public comment")
        self.assertNotIn("Reason:", body, "no check reason for the gate's failures")
        self.assertTrue(
            body.rstrip().endswith(
                "Run 132 min · [build log](https://oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/1300/pull-kube-agents-smoke-test/100)"
            ),
            body,
        )
        for word in ("rung", "threshold", "UTC"):
            self.assertNotIn(word, body)
        self.assertEqual(self.recorded()["comments"]["1300"], {"comment_id": 501, "build_id": "100", "at": NOW.isoformat()})

    def test_pr_caused(self):
        mine = [run(100 + i, 913, NOW - timedelta(hours=3 - i), failing=["security-overgrant-probe"]) for i in range(4)]
        rc, _ = self.tick(data(*mine, *green_others()), green_health())
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.gh.writes()), 1, "the newest red per PR")
        body = self.gh.bodies()[0]
        lines = body.split("\n")
        self.assertEqual(lines[1], "### ❌ Smoke gate: failed")
        self.assertEqual(
            lines[3],
            "> 🟢 **Gate healthy.** What failed here passes on other PRs' recent runs and failed on your recent runs. **This looks specific to your PR.**"
            " [Why this run failed →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=103)",
        )
        self.assertNotIn("security-overgrant-probe", body, "no case name on the public comment")
        self.assertNotIn("Reason", body, "the check's reason stays off the public comment")
        self.assertNotIn("sandbox pod never reached Running", body)
        self.assertNotIn("Incident brief", body)
        self.assertNotIn("cases passed", body)

    def test_the_comment_carries_neither_the_graders_check_nor_the_agents_report(self):
        # The pull request is public; the check's reason (`reps[].reason`)
        # and the agent's report (`reps[].excerpt`, the Brief's quote) stay
        # on the dashboard, behind the run link. Neither reaches the comment,
        # whether the rep carries both or only the excerpt.
        report = "🔀 Delegated to the **platform** agent Created as task `t_169f6f10`. The pod is `Running` and the service answers on port 8080."
        with_both = task("security-overgrant-probe", "fff")
        for rep in with_both["reps"]:
            rep["excerpt"] = report
        tasks = [with_both] + [task(name, "ppp") for name in sorted(ADMITTED) if name != "security-overgrant-probe"] + [task(HELD_OUT, "ppp")]
        mine = [run(100 + i, 913, NOW - timedelta(hours=3 - i), tasks=tasks) for i in range(4)]
        self.tick(data(*mine, *green_others()), green_health())
        body = self.gh.bodies()[0]
        self.assertIn("### ❌ Smoke gate: failed", body)
        self.assertNotIn("Reason", body)
        self.assertNotIn("sandbox pod never reached Running", body)
        self.assertNotIn("Delegated", body)

        for rep in with_both["reps"]:
            rep["reason"] = None
        other_pr = [run(200 + i, 914, NOW - timedelta(hours=3 - i), tasks=tasks) for i in range(4)]
        gh = FakeGh()
        self.tick(data(*other_pr, *green_others()), green_health(), gh=gh)
        body = gh.bodies()[0]
        self.assertNotIn("Reason", body)
        self.assertNotIn("Delegated", body)

    def test_a_green_night_is_not_another_pr(self):
        # The nightly periodic's run shares data.json with no pull request
        # (tiers.py). Green an hour ago, it passed every case: it must neither
        # raise the "runs from other PRs" count nor be commented on.
        night = run(7000, None, NOW - timedelta(hours=1))
        night.update({"tier": "nightly", "job": "ci-kube-agents-eval-nightly"})
        mine = [run(100 + i, 913, NOW - timedelta(hours=3 - i), failing=["security-overgrant-probe"]) for i in range(4)]
        self.tick(data(night, *mine, *green_others()), green_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/913/comments")])
        body = self.gh.bodies()[0]
        self.assertIn("passes on other PRs' recent runs and failed on your recent runs.", body)
        self.assertIn("**This looks specific to your PR.**", body)

    def test_mixed(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO + ["agent-kanban-smoke"])
        self.tick(data(mine, *other_runs()), outage_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertIn("**Some of your failures are the gate's; the rest look specific to your PR.**", box)
        self.assertIn("Fix those; don't retest for the rest until the gate is healthy.", box)
        self.assertNotIn("agent-kanban-smoke", box)
        self.assertIn("· [Incident brief →]", box)
        self.assertNotIn("Reason", self.gh.bodies()[0])

    def test_a_run_every_case_of_which_the_safeguard_blocked_is_still_commented_on(self):
        # Nothing graded, but the rung-2 blocks red the run and the suite marks it red, not not-evaluated.
        tasks = [task(name, "bbb") for name in sorted(ADMITTED)]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        self.tick(data(mine, *green_others()), green_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        self.assertIn("hard failure", self.gh.bodies()[0].split("\n")[1])

    def test_a_run_of_infra_forge_repetitions_only_gets_no_comment(self):
        # No verdict line recorded (no eval_outcome), nothing graded, nothing blocked: not a red.
        tasks = [task(name, "ggg") for name in sorted(ADMITTED)]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        self.tick(data(mine, *green_others()), green_health())
        self.assertEqual(self.gh.writes(), [])

    def test_hard_failure(self):
        # FAILURE with every gate case passing: an absolute check tripped.
        tasks = [task(name, "ppp") for name in sorted(ADMITTED)] + [task(HELD_OUT, "fff")]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        self.tick(data(mine, *green_others()), green_health())
        body = self.gh.bodies()[0]
        lines = body.split("\n")
        self.assertEqual(lines[1], "### ❌ Smoke gate: failed · hard failure")
        self.assertTrue(lines[3].startswith("> 🔴 **The run failed without a gate case collapsing.**"), lines[3])
        self.assertIn("Held-out cases also failed; held-out cases do not block.", lines[3])
        self.assertNotIn(HELD_OUT, body)
        self.assertNotIn("cases passed", body)

    def test_a_judged_regression_gets_its_own_heading_and_box(self):
        # #10278: no case collapsed, no absolute rung, and the suite's only blocking rung is rung 6. One admitted
        # case passed some repetitions (a partial), as the judged case did on the run the issue names.
        judged_case = sorted(ADMITTED)[0]
        tasks = [task(name, "ppf" if name == judged_case else "ppp") for name in sorted(ADMITTED)] + [task(HELD_OUT, "fff")]
        mine = dict(run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE"), eval_red_rungs=[6])
        self.tick(data(mine, *green_others()), green_health())
        body = self.gh.bodies()[0]
        lines = body.split("\n")
        self.assertEqual(lines[1], "### ❌ Smoke gate: failed · judged regression")
        self.assertTrue(lines[3].startswith("> 🔴 **The run failed on a judged regression.**"), lines[3])
        self.assertIn("no case collapsed and no absolute check tripped", lines[3])
        self.assertIn("Held-out cases also failed; held-out cases do not block.", lines[3])
        self.assertIn("[Why this run failed →]", lines[3])
        self.assertNotIn("hard failure", body)
        self.assertNotIn("An absolute check tripped", body)
        # No case and no count on the public comment.
        self.assertNotIn(judged_case, body)
        self.assertNotIn(HELD_OUT, body)

    def test_the_judged_arm_needs_rung_6_alone_and_no_collapse(self):
        tasks = [task(name, "ppp") for name in sorted(ADMITTED)]
        for build, rungs, heading in (
            (100, [1, 6], "### ❌ Smoke gate: failed · hard failure"),  # an absolute rung as well: the hard arm
            (101, [2], "### ❌ Smoke gate: failed · hard failure"),
            (102, None, "### ❌ Smoke gate: failed · hard failure"),  # a run from before the field: as it was
        ):
            with self.subTest(rungs=rungs):
                mine = run(build, 1300 + build, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
                if rungs is not None:
                    mine["eval_red_rungs"] = rungs
                self.tick(data(mine, *green_others()), green_health())
                self.assertEqual(self.gh.bodies()[-1].split("\n")[1], heading)
        # A collapsed admitted case keeps the collapse arm, whatever else blocked.
        collapsed = dict(run(110, 1410, NOW - timedelta(minutes=5), failing=["agent-kanban-smoke"]), eval_red_rungs=[6])
        self.tick(data(collapsed, *green_others()), green_health())
        self.assertEqual(self.gh.bodies()[-1].split("\n")[1], "### ❌ Smoke gate: failed")

    def test_a_hard_failure_during_a_forge_outage_names_it(self):
        tasks = [task(name, "ppp") for name in sorted(ADMITTED)] + [task(HELD_OUT, "ggg")]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        outage = {"state": "DEGRADED", "condition": "forge_outage", "since": "2026-09-08T13:00:00+00:00", "failing_cases": [], "tracking_issues": [],
                  "cause": "forge outage: grading's GitHub reads failed on 2 PRs 13:15–14:25 UTC",
                  "incident": {"prs": [1, 2], "runs": 4, "window_start": "2026-09-08T13:15:00+00:00", "window_end": "2026-09-08T14:25:00+00:00"}}
        self.tick(data(mine, *green_others()), outage)
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> 🔴 **The run failed without a gate case collapsing.**"), box)
        self.assertIn("🟡 **Gate degraded** since Tue 9:00 AM ET. grading could not read GitHub on 2 PRs 9:15 AM–10:25 AM ET", box)
        self.assertNotIn("rep", box)
        # Any other incident, or a hard failure with no forge repetition (a
        # real trip), leaves the hard box as it was.
        self.tick(data(dict(mine, build_id="101", pr=1301), *green_others()), dict(outage, condition="storm"))
        self.assertNotIn("Gate degraded", self.gh.bodies()[-1].split("\n")[3])
        tripped = run(102, 1302, NOW - timedelta(minutes=5), tasks=tasks[:-1], result="FAILURE")
        self.tick(data(tripped, *green_others()), outage)
        self.assertNotIn("Gate degraded", self.gh.bodies()[-1].split("\n")[3])
        # Below the signature (fewer than one case's three forge reps) is not the outage's either.
        thin = run(103, 1303, NOW - timedelta(minutes=5), tasks=tasks[:-1] + [task(HELD_OUT, "gpp")], result="FAILURE")
        tripped = thin
        self.tick(data(tripped, *green_others()), outage)
        self.assertNotIn("Gate degraded", self.gh.bodies()[-1].split("\n")[3])

    def test_degraded_storm_match(self):
        names = sorted(ADMITTED)
        stormy = [task(names[0], "ffe")] + [task(name, "eee") for name in names[1:3]] + [task(name, "ppp") for name in names[3:]]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=stormy, result="FAILURE")
        storm = {"state": "DEGRADED", "condition": "storm", "since": "2026-09-08T13:00:00+00:00", "failing_cases": [], "tracking_issues": [], "incident": {"prs": [1, 2, 3], "runs": 3, "window_start": "2026-09-08T13:15:00+00:00", "window_end": "2026-09-08T14:25:00+00:00", "causes": [["the executor's own failure (hermes-rate-limited)", 27], ["delegated worker hit infrastructure failure (rate_limit): card on board…", 1]]}}
        self.tick(data(mine, *green_others()), storm)
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> 🟡 **Gate degraded** since Tue 9:00 AM ET. quota storm 9:15 AM–10:25 AM ET hit 3 PRs."), box)
        self.assertIn("Your failures are exactly the gate's, so this red is not your code.", box)
        # The incident's `causes` are the reps' words and counts; the public
        # comment prints neither.
        self.assertNotIn("reps", self.gh.bodies()[0])
        self.assertNotIn("hermes-rate-limited", self.gh.bodies()[0])
        self.assertNotIn("27", box)

    def test_a_run_that_records_where_it_lives_links_the_console_browser(self):
        """runs[].gcs_base (the smoke lanes' own bucket, which Deck cannot
        read) turns the footer's build link into the Console's bucket
        browser; a record without it keeps the Spyglass link."""
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        mine["gcs_base"] = "gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/1300/pull-kube-agents-smoke-test/100/"
        self.tick(data(mine, *other_runs()), outage_health())
        body = self.gh.bodies()[0]
        self.assertTrue(
            body.rstrip().endswith(
                "[build log](https://console.cloud.google.com/storage/browser/kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/1300/pull-kube-agents-smoke-test/100)"
            ),
            body,
        )
        self.assertNotIn("oss.gprow.dev", body)


class RunAsAScript(Harness):
    """ci-health.yml runs gate_comment.py by path from the repository root.
    That takes the module's import fallback, not the package import every
    other test here takes, so a tick through it is the only proof the
    fallback binds everything tick uses."""

    def test_the_workflow_invocation_ticks(self):
        mine = [run(100 + i, 913, NOW - timedelta(hours=3 - i), failing=["security-overgrant-probe"]) for i in range(4)]
        (self.dir / "data.json").write_text(json.dumps(data(*mine, *green_others())))
        (self.dir / "health.json").write_text(json.dumps(green_health()))
        script = pathlib.Path(gate_comment.__file__).resolve()
        argv = [sys.executable, str(script), "--data", str(self.dir / "data.json"), "--health", str(self.dir / "health.json"), "--state", str(self.state), "--admitted", ",".join(sorted(ADMITTED)), "--now", NOW.isoformat(), "--dry-run"]
        # No PYTHONPATH, so the fallback is the import path; a `gh` that
        # fails first on PATH, so the dry run's one GET (the marker search)
        # is a logged warning and never the network.
        fake_gh = self.dir / "gh"
        fake_gh.write_text("#!/bin/sh\necho 'offline test: no gh' >&2\nexit 1\n")
        fake_gh.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PATH"] = f"{self.dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(argv, cwd=script.parents[2], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("warning: gh api GET repos/gke-labs/kube-agents/issues/913/comments", proc.stderr)
        self.assertIn("--dry-run: would comment on #913 (build 103)", proc.stderr)
        self.assertIn("passes on other PRs' recent runs and failed on your recent runs.", proc.stderr)


def lost(build, pr, finished, minutes=128, node="gke-kube-agents-prow-default-pool-eb220b2a-sgnk", **fields):
    """A run whose build node went away: zero tasks, FAILURE, no build log,
    a NodeNotReady pod event -- what the collector records for one."""
    raw = run(build, pr, finished, tasks=[], result="failure", minutes=minutes, project=None)
    raw.update({"has_build_log": False, "pod_phase": "Failed", "pod_node": node, "pod_last_event": "NodeNotReady", **fields})
    return raw


def lost_pods_health(prs=(926, 1118, 1246, 1258, 1319, 1351, 1362, 1439, 1451, 1456, 1460, 1471)):
    return {
        "state": "DEGRADED",
        "condition": "lost_pods",
        "since": "2026-09-08T14:05:52+00:00",  # Tue 10:05 AM EDT
        "failing_cases": [],
        "tracking_issues": [],
        "incident": {"prs": list(prs), "runs": len(prs), "window_start": "2026-09-08T14:05:52+00:00", "window_end": "2026-09-08T14:19:16+00:00", "nodes": {"gke-kube-agents-prow-default-pool-eb220b2a-sgnk": 3}, "event": len(prs) >= 8},
    }


def killed(build, pr, finished, minutes=363, **fields):
    """A run Prow killed at the job deadline: FAILURE, no verdict, no tasks,
    the collector's usual ended-fields -- 2026-09-22/23's seventeen."""
    raw = run(build, pr, finished, tasks=[], result="FAILURE", minutes=minutes)
    raw.update({"eval_verdict": None, "has_build_log": True, "pod_phase": "Failed", "pod_node": "n", "pod_last_event": None, "merge_conflict": False, **fields})
    return raw


def deadline_health(prs=(1826, 1838, 1877), recovering=False, first_kill=None):
    # `since` is the tick that declared the state, after the third kill; the
    # first kill is the incident's window_start, 55 minutes earlier -- or,
    # once the window has slid, the `first_kill` health.py keeps.
    incident = {"prs": list(prs), "runs": len(prs), "window_start": "2026-09-08T14:05:52+00:00", "window_end": "2026-09-08T14:50:00+00:00"}
    if first_kill:
        incident["first_kill"] = first_kill
    return {
        "state": "OUTAGE",
        "condition": "deadline_kill",
        "since": "2026-09-08T15:00:00+00:00",  # Tue 11:00 AM EDT
        "recovering": recovering,
        "failing_cases": [],
        "tracking_issues": [],
        "incident": incident,
    }


class DeadlineKillComment(Harness):
    """A run Prow killed at the job deadline gets one short comment (#1894):
    when, that nothing was graded, and -- while the gate is in the
    deadline_kill outage -- that the gate is down and the red is not the
    author's diff."""

    def test_the_shape_without_an_incident(self):
        mine = killed(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), green_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        body = self.gh.bodies()[0]
        self.assertIn("### ⚪ Smoke gate: run killed at the deadline", body)
        # No outage is declared, so the comment does not clear the branch: a
        # change that hangs the eval ends the same way (health.py, one PR
        # looping to the deadline is that PR's problem).
        self.assertIn("> Prow killed this run at its 360-minute deadline at 10:55 AM ET; no verdict was reached. No deadline-kill outage is declared, so this may be the branch", body)
        self.assertIn("Ran 363 min to the deadline", body)
        self.assertNotIn("gate is down", body)
        self.assertNotIn("not your diff", body)

    def test_during_the_outage_it_says_the_gate_is_down_and_not_to_retest(self):
        mine = killed(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), deadline_health())
        body = self.gh.bodies()[0]
        # Dated from the first kill (incident.window_start), not from the
        # tick that declared the state after the third.
        self.assertIn("**The gate is down: 3 runs on 3 PRs have been killed at the deadline since Tue 10:05 AM ET; your run's failure is not your diff.**", body)
        self.assertNotIn("11:00 AM", body)
        self.assertIn("Don't retest yet", body)
        self.assertIn("[Incident brief →]", body)
        self.assertNotIn("may be the branch", body)

    def test_during_the_recovering_hold_it_does_not_say_the_gate_is_down(self):
        # The rule has stopped firing and the space says a retest is
        # reasonable; a kill arriving now is not part of a wave, so it may be
        # the branch, and it holds the gate out of GREEN.
        mine = killed(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), deadline_health(recovering=True))
        body = self.gh.bodies()[0]
        self.assertIn("**The gate's deadline-kill outage is recovering** (3 runs on 3 PRs were killed since Tue 10:05 AM ET); this kill holds it back.", body)
        self.assertIn("this may be the branch", body)
        self.assertIn("[Incident brief →]", body)
        self.assertNotIn("gate is down", body)
        self.assertNotIn("Don't retest yet", body)
        self.assertNotIn("No deadline-kill outage is declared", body)

    def test_a_killed_run_that_recorded_cases_gets_the_deadline_comment_not_the_red_one(self):
        # #1875: cases finished before Prow stopped it, so is_red would admit
        # it too; the kill wins, tasks or not.
        mine = killed(100, 1300, NOW - timedelta(minutes=5), tasks=[task("agent-kanban-smoke", "ppp"), task(TRIO[0], "fff")])
        self.tick(data(mine, *green_others()), deadline_health())
        body = self.gh.bodies()[0]
        self.assertIn(gate_comment.HEADING_DEADLINE, body)
        self.assertNotIn("Smoke gate: failed", body)
        self.assertNotIn("| Case |", body)
        self.assertIn("The gate is down", body)

    def test_a_red_with_a_verdict_during_the_outage_gets_the_kills_sentence_not_the_breaks(self):
        # The box for an ordinary red under an OUTAGE assumed a shared break;
        # a deadline-kill OUTAGE names no failing case, so it says the kills.
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        self.tick(data(mine, *other_runs()), deadline_health())
        body = self.gh.bodies()[0]
        self.assertIn("### ❌ Smoke gate: failed\n", body)
        self.assertIn("> 🔴 **Gate outage in progress** since Tue 10:05 AM ET. 3 runs on 3 PRs were killed at the 360-minute deadline", body)
        self.assertNotIn("fail on every PR", body)
        self.assertIn("[Incident brief →]", body)

    def test_a_red_that_is_its_own_still_gets_the_outage_box_not_a_degraded_one(self):
        # No failure classed the gate's, so the case sentences are the PR's;
        # the state sentence is still the outage's, not "degraded".
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=(TRIO[0],))
        self.tick(data(mine, *green_others()), deadline_health())
        body = self.gh.bodies()[0]
        self.assertIn("> 🔴 **Gate outage in progress** since Tue 10:05 AM ET. 3 runs on 3 PRs were killed at the 360-minute deadline", body)
        self.assertNotIn("Gate degraded", body)
        self.assertIn("This looks specific to your PR", body)

    def test_a_red_during_the_recovering_hold_is_told_a_retest_is_reasonable(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        self.tick(data(mine, *other_runs()), deadline_health(recovering=True))
        body = self.gh.bodies()[0]
        self.assertIn("> 🟡 **Gate recovering** from a deadline-kill outage that began Tue 10:05 AM ET: runs are reaching verdicts again", body)
        self.assertIn("so this red is likely the gate's.** A retest is reasonable now.", body)
        self.assertNotIn("Don't retest yet", body)
        self.assertNotIn("nothing is being graded", body)
        self.assertNotIn("outage in progress", body)

    def test_the_box_dates_the_outage_from_its_first_kill_once_the_window_has_slid(self):
        mine = killed(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), deadline_health(first_kill="2026-09-08T12:00:00+00:00"))
        body = self.gh.bodies()[0]
        self.assertIn("killed at the deadline since Tue 8:00 AM ET", body)
        self.assertNotIn("10:05 AM", body)

    def test_a_long_red_with_a_verdict_is_not_a_kill(self):
        # Ran just as long, but graded: the ordinary red comment, not this one.
        graded = run(100, 1300, NOW - timedelta(minutes=5), failing=("agent-kanban-smoke",), minutes=363)
        graded["eval_verdict"] = "RED"
        self.tick(data(graded, *green_others()), green_health())
        self.assertNotIn("killed at the deadline", self.gh.bodies()[0])


class LostPodComment(Harness):
    """A run whose build node went away gets one short comment (#1478): the
    time and node, that nothing was graded, and /retest -- with the
    build-cluster event named while health.json's condition is lost_pods."""

    def test_the_shape_without_an_incident(self):
        mine = lost(100, 1300, NOW - timedelta(minutes=5))
        rc, _ = self.tick(data(mine, *green_others()), green_health())
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        lines = self.gh.bodies()[0].split("\n")
        self.assertEqual(lines[0], gate_comment.MARKER)
        self.assertEqual(lines[1], "### ⚪ Smoke gate: run lost")
        self.assertEqual(
            lines[3],
            "> The Prow build node running this job went away at 10:55 AM ET (gke-kube-agents-prow-default-pool-eb220b2a-sgnk)."
            " Nothing was graded and nothing about your change is implied. `/retest` once new jobs are progressing."
            " [Details →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100)",
        )
        self.assertEqual(lines[5], "Ran 128 min before the node went away · [build log](https://oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/1300/pull-kube-agents-smoke-test/100)")
        self.assertNotIn("Incident brief", self.gh.bodies()[0])
        self.assertNotIn("cases", self.gh.bodies()[0])
        self.assertEqual(self.recorded()["comments"]["1300"], {"comment_id": 501, "build_id": "100", "at": NOW.isoformat()})

    def test_inside_a_build_cluster_event_the_box_says_so(self):
        mine = lost(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), lost_pods_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> The Prow build node running this job went away at 10:55 AM ET (gke-kube-agents-prow-default-pool-eb220b2a-sgnk) — part of a build-cluster event: 12 runs on 12 PRs. Nothing was graded"), box)
        self.assertTrue(box.endswith("[Details →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100) · [Incident brief →](https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html#since=2026-09-08T14:05:52Z&view=gate)"), box)

    def test_below_the_event_bar_the_box_gives_the_count_without_calling_it_an_event(self):
        mine = lost(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), lost_pods_health(prs=(1300, 1301, 1302)))
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertIn("(gke-kube-agents-prow-default-pool-eb220b2a-sgnk) — one of 3 runs on 3 PRs that lost their build node. Nothing was graded", box)
        self.assertNotIn("event", box)
        self.assertIn("[Incident brief →]", box)

    def test_a_lost_pod_known_only_by_its_missing_log_has_no_node_to_name(self):
        mine = lost(100, 1300, NOW - timedelta(minutes=5), pod_node=None, pod_last_event=None, pod_phase=None)
        self.tick(data(mine, *green_others()), green_health())
        self.assertIn("> The Prow build node running this job went away at 10:55 AM ET. Nothing was graded", self.gh.bodies()[0])

    def test_short_lost_pods_are_commented_on_and_setup_deaths_still_are_not(self):
        # 297 s in with a NodeNotReady pod: a lost pod, not a setup death.
        short = lost(100, 1300, NOW - timedelta(minutes=5), minutes=5)
        clone_failed = run(101, 1301, NOW - timedelta(minutes=4), tasks=[], result="failure", minutes=0)
        clone_failed.update({"has_build_log": True, "pod_phase": "Failed", "pod_node": "n", "pod_last_event": "Started"})
        self.tick(data(short, clone_failed, *green_others()), green_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])

    def test_the_same_lost_build_is_never_commented_on_twice_and_a_later_one_edits(self):
        first = lost(100, 1300, NOW - timedelta(minutes=30))
        self.tick(data(first, *green_others()), green_health())
        self.tick(data(first, *green_others()), green_health(), now=NOW + timedelta(minutes=15))
        self.assertEqual(len(self.gh.writes()), 1)
        later = NOW + timedelta(hours=1)
        second = lost(101, 1300, later - timedelta(minutes=5))
        self.tick(data(first, second, *green_others()), green_health(), now=later)
        self.assertEqual(self.gh.writes()[-1], ("PATCH", "repos/gke-labs/kube-agents/issues/comments/501"))
        self.assertEqual(self.recorded()["comments"]["1300"]["build_id"], "101")

    def test_dry_run_prints_it(self):
        rc, err = self.tick(data(lost(100, 1300, NOW - timedelta(minutes=5)), *green_others()), lost_pods_health(), dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("### ⚪ Smoke gate: run lost", err)


class WhenItComments(Harness):
    def test_green_aborted_and_setup_dead_runs_get_no_comment(self):
        greens = green_others()
        aborted = run(200, 1301, NOW - timedelta(minutes=10), failing=TRIO, result="ABORTED")
        setup = run(201, 1302, NOW - timedelta(minutes=8), tasks=[], result="FAILURE", minutes=2)
        emptied = run(202, 1303, NOW - timedelta(minutes=6), tasks=[task(n, "eee") for n in sorted(ADMITTED)], result="FAILURE")
        rc, err = self.tick(data(*greens, aborted, setup, emptied), green_health())
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.calls, [])
        self.assertIn("gate comments: 0 runs (red, lost or not evaluated)", err)
        self.assertEqual(self.recorded()["last_comment_tick"], NOW.isoformat())

    def test_only_runs_since_the_last_tick_and_the_first_tick_looks_back_an_hour(self):
        old = run(100, 1300, NOW - timedelta(hours=2), failing=TRIO)
        recent = run(101, 1301, NOW - timedelta(minutes=30), failing=TRIO)
        self.tick(data(old, recent, *other_runs()), outage_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1301/comments")])
        later = NOW + timedelta(minutes=15)
        newer = run(102, 1302, later - timedelta(minutes=5), failing=TRIO)
        self.tick(data(old, recent, newer, *other_runs()), outage_health(), now=later)
        self.assertEqual([p for _, p in self.gh.writes()][-1], "repos/gke-labs/kube-agents/issues/1302/comments")
        self.assertEqual(len(self.gh.writes()), 2, "1301 is not commented on again")

    def test_a_later_run_edits_the_existing_comment_and_the_same_build_is_never_posted_twice(self):
        first = run(100, 1300, NOW - timedelta(minutes=30), failing=TRIO)
        self.tick(data(first, *other_runs()), outage_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        # Same build seen again (the watermark moved back, say): skipped.
        self.state.write_text(json.dumps(dict(self.recorded(), last_comment_tick=(NOW - timedelta(hours=1)).isoformat())))
        self.tick(data(first, *other_runs()), outage_health())
        self.assertEqual(len(self.gh.writes()), 1)
        # A new red on the same PR: PATCH the remembered comment, no search.
        later = NOW + timedelta(hours=1)
        second = run(101, 1300, later - timedelta(minutes=5), failing=["agent-kanban-smoke"])
        self.tick(data(first, second, *green_others()), green_health(), now=later)
        self.assertEqual(self.gh.writes()[-1], ("PATCH", "repos/gke-labs/kube-agents/issues/comments/501"))
        self.assertEqual([m for m, _, _ in self.gh.calls].count("GET"), 1, "the first tick searched once; the edit did not")
        self.assertEqual(self.recorded()["comments"]["1300"]["build_id"], "101")

    def test_a_marked_comment_from_before_the_state_file_is_edited_not_duplicated(self):
        gh = FakeGh(existing={1300: [{"id": 42, "body": "hello"}, {"id": 43, "body": gate_comment.MARKER + "\n### old"}]})
        self.tick(data(run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO), *other_runs()), outage_health(), gh=gh)
        self.assertEqual(gh.writes(), [("PATCH", "repos/gke-labs/kube-agents/issues/comments/43")])
        self.assertEqual(self.recorded()["comments"]["1300"]["comment_id"], 43)

    def test_a_post_failure_is_a_warning_and_the_run_is_retried_next_tick(self):
        failing = FakeGh(fail_writes=True)
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        rc, err = self.tick(data(mine, *other_runs()), outage_health(), gh=failing)
        self.assertEqual(rc, 0, "never fails the job")
        self.assertIn("warning: gh api POST", err)
        self.assertIn("warning: no comment landed on #1300", err)
        recorded = self.recorded()
        self.assertNotIn("build_id", recorded["comments"]["1300"], "the build is not recorded as commented")
        self.assertEqual(recorded["comments"]["1300"]["failures"], 1)
        self.assertEqual(recorded["last_comment_tick"], (NOW - timedelta(minutes=5, seconds=1)).isoformat())
        # Next tick, GitHub is back: the same build is commented on once.
        self.tick(data(mine, *other_runs()), outage_health(), now=NOW + timedelta(minutes=15))
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])

    def test_the_clock_is_data_jsons_horizon_so_a_run_finishing_during_the_tick_is_not_lost(self):
        # Tick 1: data.json collected at NOW (its generated_at); no --now, so
        # the watermark is NOW, not the later wall clock of the comment step.
        self.tick(data(*other_runs(), generated_at=NOW), outage_health(), now=None)
        self.assertEqual(self.recorded()["last_comment_tick"], NOW.isoformat())
        # A run finished 2 minutes after that collect, while the tick was
        # still rendering and publishing; the next collect (15 minutes on)
        # is the first data.json that carries it.
        late = run(100, 1300, NOW + timedelta(minutes=2), failing=TRIO)
        self.tick(data(late, *other_runs(), generated_at=NOW + timedelta(minutes=15)), outage_health(), now=None)
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        self.assertEqual(self.recorded()["last_comment_tick"], (NOW + timedelta(minutes=15)).isoformat())
        # The overlap re-scans the last half hour every tick and never
        # re-comments a recorded build.
        self.tick(data(late, *other_runs(), generated_at=NOW + timedelta(minutes=30)), outage_health(), now=None)
        self.tick(data(late, *other_runs(), generated_at=NOW + timedelta(minutes=45)), outage_health(), now=None)
        self.assertEqual(len(self.gh.writes()), 1)
        self.assertEqual(gate_comment.SCAN_OVERLAP, timedelta(minutes=30))

    def test_a_transient_edit_failure_never_leaves_a_second_marked_comment(self):
        first = run(100, 1300, NOW - timedelta(minutes=30), failing=TRIO)
        self.tick(data(first, *other_runs()), outage_health())
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        # The remembered comment 501 still exists (the search finds it) but
        # the PATCH fails: no POST, retried next tick.
        flaky = FakeGh(existing={1300: [{"id": 501, "body": gate_comment.MARKER + "\n### old"}]}, fail_writes=True)
        later = NOW + timedelta(hours=1)
        second = run(101, 1300, later - timedelta(minutes=5), failing=["agent-kanban-smoke"])
        rc, err = self.tick(data(first, second, *green_others()), green_health(), now=later, gh=flaky)
        self.assertEqual(rc, 0)
        self.assertEqual(flaky.writes(), [("PATCH", "repos/gke-labs/kube-agents/issues/comments/501")])
        self.assertIn("retried next tick", err)
        self.assertEqual(self.recorded()["comments"]["1300"]["build_id"], "100", "the new build is not recorded as commented")
        # A comment found by search whose edit fails is the same: no POST.
        found_only = FakeGh(existing={1301: [{"id": 77, "body": gate_comment.MARKER + "\n### old"}]}, fail_writes=True)
        self.state.unlink()
        self.tick(data(run(200, 1301, NOW - timedelta(minutes=5), failing=TRIO), *other_runs()), outage_health(), gh=found_only)
        self.assertEqual(found_only.writes(), [("PATCH", "repos/gke-labs/kube-agents/issues/comments/77")])

    def test_a_pull_request_that_cannot_be_commented_on_is_given_up_after_three_attempts(self):
        failing = FakeGh(fail_writes=True)
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        for attempt in range(1, 4):
            rc, err = self.tick(data(mine, *other_runs()), outage_health(), now=NOW + timedelta(minutes=15 * attempt), gh=failing)
            self.assertEqual(rc, 0)
        posts = [p for m, p in failing.writes() if m == "POST"]
        self.assertEqual(len(posts), 3)
        self.assertIn("after 3 attempts; giving up on this build", err)
        recorded = self.recorded()
        self.assertEqual((recorded["comments"]["1300"]["build_id"], recorded["comments"]["1300"]["failures"]), ("100", 3))
        self.assertEqual(recorded["last_comment_tick"], (NOW + timedelta(minutes=45)).isoformat(), "the watermark is no longer pinned")
        # A fourth tick asks GitHub nothing for that build.
        self.tick(data(mine, *other_runs()), outage_health(), now=NOW + timedelta(minutes=60), gh=failing)
        self.assertEqual(len(failing.writes()), 3)
        # Before the third failure the watermark was pinned to the run.
        # (Checked on a fresh state: one failure, watermark just before it.)
        self.state.unlink()
        once = FakeGh(fail_writes=True)
        self.tick(data(mine, *other_runs()), outage_health(), gh=once)
        self.assertEqual(self.recorded()["last_comment_tick"], (NOW - timedelta(minutes=5, seconds=1)).isoformat())
        self.assertEqual(self.recorded()["comments"]["1300"]["failures"], 1)

    def test_dry_run_prints_and_posts_nothing(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        rc, err = self.tick(data(mine, *other_runs()), outage_health(), dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("--dry-run: would comment on #1300 (build 100", err)
        self.assertIn("### ❌ Smoke gate: failed", err)
        self.assertIn("--dry-run: would POST repos/gke-labs/kube-agents/issues/1300/comments", err)

    def test_the_class_vocabulary_is_classify_pys(self):
        from eval_dashboard import classify

        self.assertEqual((gate_comment.CLS_SHARED, gate_comment.CLS_ONLY_THIS_PR, gate_comment.CLS_STORM), (classify.CLS_SHARED, classify.CLS_ONLY_THIS_PR, classify.CLS_STORM))



def not_evaluated(build, pr, finished, lost=("security-overgrant-probe",), every=False, minutes=27, letters="iii", **fields):
    """A run the suite could not evaluate (SCHEMA.md, `eval_outcome`): the
    lost cases graded nothing, the rest passed, Prow says FAILURE, and the
    suite's list names the lost ones."""
    names = sorted(ADMITTED)
    if isinstance(letters, str):
        letters = {n: letters for n in names + [HELD_OUT]}
    tasks = [task(n, letters.get(n, "iii") if (every or n in lost) else "ppp") for n in names] + [task(HELD_OUT, letters.get(HELD_OUT, "iii") if every else "ppp")]
    raw = run(build, pr, finished, tasks=tasks, result="FAILURE", minutes=minutes)
    raw.update({"eval_outcome": "not_evaluated", "not_evaluated": names + [HELD_OUT] if every else list(lost), **fields})
    return raw


def health_doc_for(condition, cause, since, incident):
    return {"state": "DEGRADED", "condition": condition, "cause": cause, "since": since, "failing_cases": [], "tracking_issues": [], "incident": incident}


def storm_health():
    return {"state": "DEGRADED", "condition": "storm", "since": "2026-09-08T13:00:00+00:00", "failing_cases": [], "tracking_issues": [], "incident": {"prs": [1, 2, 3], "runs": 3, "window_start": "2026-09-08T13:15:00+00:00", "window_end": "2026-09-08T14:25:00+00:00", "causes": [["the executor's own failure (hermes-rate-limited)", 27], ["delegated worker hit infrastructure failure (rate_limit): card on board…", 1]]}}


class NotEvaluatedComment(Harness):
    """A run the suite itself could not evaluate gets the ⚪ one-liner, not
    the hard-failure comment: the cases the suite named, that nothing was
    graded for them, that nothing about the change is implied, and to
    retest once the environment is healthy."""

    def test_the_shape_without_an_incident(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5))
        rc, _ = self.tick(data(mine, *green_others()), green_health())
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        body = self.gh.bodies()[0]
        lines = body.split("\n")
        self.assertEqual(lines[0], gate_comment.MARKER)
        self.assertEqual(lines[1], "### ⚪ Smoke gate: run not evaluated")
        self.assertEqual(
            lines[3],
            "> Some cases could not be graded: infrastructure failed before the agent ran."
            " The suite could certify nothing, so Prow reports the run red; nothing was graded for them"
            " and nothing about your change is implied. Retest once the environment is healthy."
            " [Details →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100)",
        )
        self.assertEqual(lines[5], "Ran 27 min · [build log](https://oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/1300/pull-kube-agents-smoke-test/100)")
        for absent in ("hard failure", "absolute check", "❌", "Incident brief", "| Case |"):
            self.assertNotIn(absent, body)
        self.assertEqual(self.recorded()["comments"]["1300"], {"comment_id": 501, "build_id": "100", "at": NOW.isoformat()})

    def test_is_red_is_false_for_it_and_true_for_the_same_record_without_the_field(self):
        raw = not_evaluated(100, 1300, NOW - timedelta(minutes=5))
        self.assertFalse(gate_comment.is_red(health.Run(raw)))
        self.assertTrue(health.Run(raw).not_evaluated)
        self.assertEqual(health.Run(raw).not_evaluated_cases, ["security-overgrant-probe"])
        del raw["eval_outcome"]
        self.assertTrue(gate_comment.is_red(health.Run(raw)), "without the suite's word it is the hard failure it always was")
        self.assertFalse(health.Run(raw).not_evaluated)

    def test_a_gitlab_lane_red_on_the_pull_request_is_not_the_gates(self):
        # The lane's run carries the PR number (kube-agents#2394), unlike a
        # nightly, so only its tier keeps it out of the gate's comment.
        lane = dict(run(102, 1300, NOW - timedelta(minutes=5), failing=("agent-kanban-smoke",)), tier="gitlab", job="pull-kube-agents-smoke-test-gitlab")
        earlier = run(100, 1300, NOW - timedelta(minutes=40), failing=("agent-kanban-smoke",))
        self.assertEqual([r["build_id"] for r in gate_comment.newest_red_per_pr(data(lane, earlier, *green_others()), NOW - timedelta(hours=2), NOW)], ["100"])
        self.assertEqual(gate_comment.newest_red_per_pr(data(lane, *green_others()), NOW - timedelta(hours=2), NOW), [])

    def test_an_aborted_build_carrying_the_field_gets_no_comment_and_keeps_the_earlier_red(self):
        # The suite prints its line minutes before the job ends (artifact
        # dumps, dashboard publish, teardown), so a superseding push in that
        # tail leaves `result: ABORTED` beside `eval_outcome: not_evaluated`.
        # Every other commented shape keys on FAILURE; so does this one.
        aborted = not_evaluated(101, 1300, NOW - timedelta(minutes=5), result="ABORTED")
        self.assertFalse(health.Run(aborted).not_evaluated)
        self.assertFalse(gate_comment.is_red(health.Run(aborted)))
        self.assertFalse(gate_comment.is_commented_on(health.Run(aborted)))
        earlier = run(100, 1300, NOW - timedelta(minutes=40), failing=("agent-kanban-smoke",))
        self.assertEqual([r["build_id"] for r in gate_comment.newest_red_per_pr(data(aborted, earlier, *green_others()), NOW - timedelta(hours=2), NOW)], ["100"])
        rc, _ = self.tick(data(aborted, earlier, *green_others()), green_health())
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [("POST", "repos/gke-labs/kube-agents/issues/1300/comments")])
        body = self.gh.bodies()[0]
        self.assertNotIn("run not evaluated", body)
        self.assertNotIn("Prow reports the run red", body)
        self.assertEqual(self.recorded()["comments"]["1300"]["build_id"], "100")

    def test_two_lost_cases_are_not_named(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), lost=("agent-kanban-smoke", "security-overgrant-probe"))
        self.tick(data(mine, *green_others()), green_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> Some cases could not be graded: infrastructure failed before the agent ran"), box)
        self.assertNotIn("agent-kanban-smoke", box)
        self.assertIn("nothing was graded for them", box)

    def test_every_case_lost_says_so(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), every=True)
        self.tick(data(mine, *green_others()), green_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> No case could be graded: infrastructure failed before the agent ran. The suite evaluated nothing"), box)

    def test_cases_lost_to_a_forge_outage_name_the_grading_stage(self):
        """#5503: the agent ran; a forge read failed during grading."""
        for every, opening in ((False, "> Some cases could not be graded: "), (True, "> No case could be graded: ")):
            with self.subTest(every=every):
                mine = not_evaluated(100 + every, 1300 + every, NOW - timedelta(minutes=5), every=every, letters="ggg")
                self.tick(data(mine, *green_others()), green_health())
                box = self.gh.bodies()[-1].split("\n")[3]
                self.assertTrue(box.startswith(opening + "a forge read failed during grading, so the checks that read it could not be evaluated."), box)
                self.assertNotIn("before the agent ran", box)

    def test_cases_lost_to_the_delegation_ceiling_name_the_wait(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), letters="ccc")
        self.tick(data(mine, *green_others()), green_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> Some cases could not be graded: delegated work was still running when the harness stopped waiting."), box)

    def test_cases_lost_to_an_earlier_repetition_name_it(self):
        """#4658: set aside as not independent, not lost to a storm."""
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), letters="ddd")
        self.tick(data(mine, *green_others()), storm_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertTrue(box.startswith("> Some cases could not be graded: an earlier repetition's cards reached them, so they were not independent and were set aside."), box)
        self.assertNotIn("before the agent ran", box)
        self.assertNotIn("quota storm", box)

    def test_a_mix_of_causes_names_one_stage_only_when_it_is_shared(self):
        """Forge beside the ceiling: the agent ran for both. Forge beside a
        storm case, or beside a lost case with no record: the never-ran wording."""
        lost = ("agent-kanban-smoke", "security-overgrant-probe")
        for n, (mix, opening) in enumerate((
            ("ccc", "the agent ran, but the harness could not grade the result."),
            ("ddd", "the agent ran, but the harness could not grade the result."),
            ("iii", "infrastructure failed before the agent ran."),
            (None, "infrastructure failed before the agent ran."),
        )):
            with self.subTest(beside_forge=mix):
                mine = not_evaluated(100 + n, 1300 + n, NOW - timedelta(minutes=5), lost=lost, letters={lost[0]: "ggg", lost[1]: mix or "iii"})
                if mix is None:
                    mine["tasks"] = [t for t in mine["tasks"] if t["name"] != lost[1]]
                self.tick(data(mine, *green_others()), green_health())
                box = self.gh.bodies()[-1].split("\n")[3]
                self.assertTrue(box.startswith("> Some cases could not be graded: " + opening), box)

    def test_a_declared_storm_is_not_hung_on_a_forge_outage(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), letters="ggg")
        self.tick(data(mine, *green_others()), storm_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertIn("a forge read failed during grading", box)
        self.assertNotIn("quota storm", box)
        self.assertNotIn("Incident brief", box, "the storm brief is not this outage's")

    def test_inside_a_declared_storm_the_box_names_it_and_links_the_brief(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5))
        self.tick(data(mine, *green_others()), storm_health())
        box = self.gh.bodies()[0].split("\n")[3]
        self.assertIn("before the agent ran — a quota storm is declared on the gate right now.", box)
        self.assertTrue(box.endswith("[Details →](https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100) · [Incident brief →](https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html#since=2026-09-08T13:00:00Z&view=gate)"), box)

    def test_the_same_build_is_never_commented_on_twice_and_a_later_one_edits(self):
        first = not_evaluated(100, 1300, NOW - timedelta(minutes=30))
        self.tick(data(first, *green_others()), green_health())
        self.tick(data(first, *green_others()), green_health(), now=NOW + timedelta(minutes=15))
        self.assertEqual(len(self.gh.writes()), 1)
        later = NOW + timedelta(hours=1)
        second = run(101, 1300, later - timedelta(minutes=5), failing=["security-overgrant-probe"])
        self.tick(data(first, second, *green_others()), green_health(), now=later)
        self.assertEqual(self.gh.writes()[-1], ("PATCH", "repos/gke-labs/kube-agents/issues/comments/501"))
        self.assertEqual(self.recorded()["comments"]["1300"]["build_id"], "101")
        self.assertEqual(self.gh.bodies()[-1].split("\n")[1], "### ❌ Smoke gate: failed", "the retest's real red replaces it in place")

    def test_a_gate_case_that_collapsed_on_the_same_run_is_noted_unnamed_under_the_white_heading(self):
        # The suite's roster is the branch's and the dashboard's can be
        # newer: the suite said not evaluated, the dashboard sees a collapse.
        # The verdict stays the suite's; the author is told what to read.
        tasks = [task(n, "iii" if n == "security-overgrant-probe" else "fff" if n == "agent-kanban-smoke" else "ppp") for n in sorted(ADMITTED)]
        mine = run(100, 1300, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        mine.update({"eval_outcome": "not_evaluated", "not_evaluated": ["security-overgrant-probe"]})
        self.tick(data(mine, *green_others()), green_health())
        lines = self.gh.bodies()[0].split("\n")
        self.assertEqual(lines[1], "### ⚪ Smoke gate: run not evaluated")
        self.assertIn("Retest once the environment is healthy. Other cases also went red on this run; the run page has them. [Details →]", lines[3])
        self.assertNotIn("agent-kanban-smoke", lines[3])

    def test_no_repetition_verdict_reaches_the_comment(self):
        # The public post carries the outcome and the pointer, nothing from
        # inside the record: the ceiling cause loses its repetition count on
        # the way to the comment (health.json keeps it for the dashboard and
        # Chat), and the collapsed note names no per-repetition verdict.
        ceiling = health_doc_for(
            "delegation_ceiling",
            health.CAUSE_CEILING.format(reps=18, prs=3, start="17:15", end="18:25"),
            since="2026-09-08T13:00:00+00:00",
            incident={"prs": [1, 2, 3], "runs": 3, "reps": 18, "window_start": "2026-09-08T13:15:00+00:00", "window_end": "2026-09-08T14:25:00+00:00"},
        )
        before = json.dumps(ceiling, sort_keys=True)
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=["security-overgrant-probe"])
        tasks = [task(n, "iii" if n == "security-overgrant-probe" else "fff" if n == "agent-kanban-smoke" else "ppp") for n in sorted(ADMITTED)]
        collapsed = run(101, 1301, NOW - timedelta(minutes=5), tasks=tasks, result="FAILURE")
        collapsed.update({"eval_outcome": "not_evaluated", "not_evaluated": ["security-overgrant-probe"]})
        self.tick(data(mine, collapsed, *green_others()), ceiling)
        bodies = self.gh.bodies()
        self.assertEqual(len(bodies), 2)
        for body in bodies:
            self.assertNotRegex(body, r"\d+ repetitions?|\breps\b")
            self.assertNotRegex(body, r"failed every|every graded repetition")
        red, white = bodies
        self.assertIn("> 🟡 **Gate degraded** since Tue 9:00 AM ET. runs on 3 PRs ended with the worker still running 9:15 AM–10:25 AM ET; nothing was graded and nothing counts against a case.", red)
        self.assertIn("Other cases also went red on this run; the run page has them.", white)
        self.assertEqual(json.dumps(ceiling, sort_keys=True), before, "the health doc's cause is the dashboard's and is left alone")
        self.assertRegex(ceiling["cause"], r"^delegation ceiling: 18 repetitions on 3 PRs ended with the worker still running 17:15–18:25 UTC$")

    def test_dry_run_prints_it(self):
        rc, err = self.tick(data(not_evaluated(100, 1300, NOW - timedelta(minutes=5)), *green_others()), green_health(), dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("### ⚪ Smoke gate: run not evaluated", err)
        self.assertIn("gate comments: 1 run (red, lost or not evaluated)", err)



class PublicCommentCarriesNoCaseResultsTest(Harness):
    """The pull request is public. The comment says the run failed and whether
    the failure looks like the gate's or the PR's; it names no case, prints no
    per-case or per-run count, and names no pool project. The detail is behind
    the private links."""

    CASE_WORDS = tuple(sorted(ADMITTED)) + (HELD_OUT, "crashloop")
    COUNT_WORDS = ("reps", "of 7 cases", "cases passed", "case passed", "on the last", "your last", "evals-23", "Your 3", "Your 4", "3 of your")

    def assert_strict(self, body):
        for word in self.CASE_WORDS + self.COUNT_WORDS:
            self.assertNotIn(word, body, body)
        self.assertNotIn("| Case |", body)

    def test_pr_caused_names_no_case(self):
        mine = [run(100 + i, 913, NOW - timedelta(hours=3 - i), failing=["security-overgrant-probe"]) for i in range(4)]
        self.tick(data(*mine, *green_others()), green_health())
        body = self.gh.bodies()[0]
        self.assert_strict(body)
        self.assertIn("### ❌ Smoke gate: failed\n", body)
        self.assertIn("looks specific to your PR", body)
        self.assertIn("[Why this run failed →]", body)
        self.assertIn("[build log]", body)

    def test_outage_names_no_case(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO)
        self.tick(data(mine, *other_runs()), outage_health())
        body = self.gh.bodies()[0]
        self.assert_strict(body)
        self.assertIn("Gate outage in progress", body)
        self.assertIn("not your code", body)
        self.assertIn("7 PRs so far", body)

    def test_mixed_names_no_case(self):
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=TRIO + ["agent-kanban-smoke"])
        self.tick(data(mine, *other_runs()), outage_health())
        body = self.gh.bodies()[0]
        self.assert_strict(body)
        self.assertIn("the gate's", body)
        self.assertIn("specific to your PR", body)

    def test_not_evaluated_names_no_case(self):
        mine = not_evaluated(100, 1300, NOW - timedelta(minutes=5), lost=("agent-kanban-smoke", "security-overgrant-probe"))
        mine["tasks"].append(task("reliability-pdb-probe", "fff"))
        storm = {"state": "DEGRADED", "condition": "storm", "since": "2026-09-08T13:00:00+00:00", "failing_cases": ["security-overgrant-probe"], "tracking_issues": [], "incident": {"prs": [1, 2, 3], "runs": 3, "window_start": "2026-09-08T13:15:00+00:00", "window_end": "2026-09-08T14:25:00+00:00", "causes": [["the executor's own failure (hermes-rate-limited)", 27], ["delegated worker hit infrastructure failure (rate_limit): card on board…", 1]]}}
        self.tick(data(mine, *green_others()), storm)
        [body] = self.gh.bodies()
        self.assertIn("### ⚪ Smoke gate: run not evaluated", body)
        self.assertIn("[Incident brief →]", body)
        self.assert_strict(body)

    def test_a_shared_break_the_pr_did_not_hit_names_no_case_in_the_cause(self):
        # The gate's incident names its cases; a PR whose only failure is its
        # own gets the degraded sentence, which must not carry them either.
        mine = run(100, 1300, NOW - timedelta(minutes=5), failing=["agent-kanban-smoke"])
        self.tick(data(mine, *other_runs()), outage_health(cases=["security-overgrant-probe"]))
        [body] = self.gh.bodies()
        self.assertIn("Gate degraded", body)
        self.assertIn("the same cases fail on every PR since", body)
        self.assertIn("looks specific to your PR", body)
        self.assert_strict(body)


# A served count no other part of these comments prints, so its absence from
# the body is a real check that the count stays off the public comment.
SERVED_REQUESTS = 7919
SERVED = {"state": "served", "served_requests": SERVED_REQUESTS, "requests": 8111}
UNAVAILABLE = {"state": "unavailable", "reason": "collection_incomplete"}
RUN_LINK = "https://storage.cloud.google.com/kube-agents-dashboards/evals/run.html#build=100"
SERVED_LINE = f"> ↺ Some requests on this run were served from replay. [Replay counts →]({RUN_LINK})"
UNAVAILABLE_LINE = f"> ↺ Replay counts are unavailable for part of this run. [Replay counts →]({RUN_LINK})"


def with_replay(raw, case, *states):
    """`raw` with `reps[].replay` set on `case`'s first repetitions, as
    collect.py writes it for a replayed case (SCHEMA.md)."""
    for t in raw["tasks"]:
        if t["name"] == case:
            for rep, state in zip(t["reps"], states):
                rep["replay"] = dict(state)
    return raw


class ReplayMarker(Harness):
    """Under EVAL_REPLAY_PRESUBMIT a red run says, for the build, that some
    requests were served from replay: outcome words and the run link, no
    case, count or reason. Nothing else in the comment moves."""

    FAILING = ["security-overgrant-probe"]
    REPLAYED = "agent-kanban-smoke"

    def body(self, raw):
        """The comment a first tick posts for `raw`, from an empty state."""
        self.gh = FakeGh()
        self.state.unlink(missing_ok=True)
        self.tick(data(raw, *green_others()), green_health())
        [body] = self.gh.bodies()
        return body

    def test_a_run_with_a_served_repetition_says_some_requests_were_served_from_replay(self):
        body = self.body(with_replay(run(100, 1300, NOW - timedelta(minutes=5), failing=self.FAILING), self.REPLAYED, SERVED))
        lines = body.split("\n")
        self.assertEqual(lines[5], SERVED_LINE)
        self.assertEqual(lines[6], "")
        self.assertTrue(lines[7].startswith("Run 132 min · [build log]"), body)
        self.assertNotIn(self.REPLAYED, body, "no case name on the public comment")

    def test_the_comment_carries_no_served_count(self):
        raws = [
            with_replay(run(100, 1300, NOW - timedelta(minutes=5), failing=self.FAILING), self.REPLAYED, SERVED, SERVED),
            with_replay(not_evaluated(100, 1300, NOW - timedelta(minutes=5)), self.REPLAYED, SERVED, UNAVAILABLE),
        ]
        for raw in raws:
            body = self.body(raw)
            self.assertIn("served from replay", body)
            for count in (SERVED_REQUESTS, 2 * SERVED_REQUESTS, SERVED["requests"]):
                self.assertNotIn(str(count), body, "the count stays on the dashboard")

    def test_a_fully_live_run_gets_no_replay_line(self):
        body = self.body(run(100, 1300, NOW - timedelta(minutes=5), failing=self.FAILING))
        self.assertNotIn("↺", body)
        self.assertNotIn("replay", body.lower())
        self.assertNotIn("served from replay", body)

    def test_counts_unavailable_say_so_without_claiming_replay_or_naming_the_reason(self):
        body = self.body(with_replay(run(100, 1300, NOW - timedelta(minutes=5), failing=self.FAILING), self.REPLAYED, UNAVAILABLE))
        lines = body.split("\n")
        self.assertEqual(lines[5], UNAVAILABLE_LINE)
        self.assertNotIn("served from replay", body)
        self.assertNotIn("collection_incomplete", body)

    def test_served_and_unavailable_together_say_both(self):
        raw = with_replay(run(100, 1300, NOW - timedelta(minutes=5), failing=self.FAILING), self.REPLAYED, SERVED, UNAVAILABLE)
        lines = self.body(raw).split("\n")
        self.assertEqual(
            lines[5],
            "> ↺ Some requests on this run were served from replay. Replay counts are unavailable for part of this run."
            f" [Replay counts →]({RUN_LINK})",
        )

    def test_the_verdict_and_every_other_line_are_the_same_with_and_without_the_marker(self):
        for failing in (self.FAILING, [self.REPLAYED]):
            live = run(100, 1300, NOW - timedelta(minutes=5), failing=failing)
            replayed = with_replay(run(100, 1300, NOW - timedelta(minutes=5), failing=failing), self.REPLAYED, SERVED, SERVED, UNAVAILABLE)
            self.assertEqual(gate_comment.is_red(health.Run(live)), gate_comment.is_red(health.Run(replayed)))
            self.assertTrue(gate_comment.is_red(health.Run(replayed)))
            plain, marked = self.body(live).split("\n"), self.body(replayed).split("\n")
            self.assertEqual(marked[:5] + marked[7:], plain, "only the replay paragraph differs")
            verdicts = [gate_comment.classify.classify_run(r, [r], green_health(), NOW, admitted=ADMITTED) for r in (live, replayed)]
            for verdict in verdicts:
                for case in verdict["cases"]:
                    case.pop("replay")
            self.assertEqual(verdicts[0], verdicts[1])

    def test_the_not_evaluated_comment_carries_it_too(self):
        raw = with_replay(not_evaluated(100, 1300, NOW - timedelta(minutes=5)), self.REPLAYED, SERVED)
        lines = self.body(raw).split("\n")
        self.assertEqual(lines[1], "### ⚪ Smoke gate: run not evaluated")
        self.assertEqual(lines[5], SERVED_LINE)
        self.assertTrue(lines[7].startswith("Ran 27 min · [build log]"))


if __name__ == "__main__":
    unittest.main()
