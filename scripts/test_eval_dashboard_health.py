"""health.py calls the week of 2026-09-01 the way the eval crew did by hand.

Two layers. The rule tests build small synthetic data.json documents and pin
each threshold from both sides. The replay tests walk the week as it
happened -- testdata_health/data.json.gz is a synthetic data.json in the shape
of the published one (case ids, PR numbers, build ids and reasons invented;
timestamps, results and counts kept; SCHEMA.md, Fixtures), trimmed to the runs
that finished in [2026-09-01, 2026-09-09), the last of them on 09-08, and to
the fields the adjudicator reads -- as if the job had
ticked every 30 minutes, and assert the state timeline against the incidents
filed that week:

    #1171  case-09 collapsing on unrelated PRs from 09-02 ~02:00Z
    #1189  case-23, same shape, 09-02 evening
    #1214  the 09-03 token-quota storm (five-hour builds, reps lost to infra)
    #1269  seeded-a saturated after the 09-07 auto-upgrade
    #1278  the crashloop trio redding every PR from 09-08

The roster moved four times in that week (testdata_health/roster-history.json,
a synthetic history with invented commit subjects); the replay judges each
run by the roster at its start, which is what makes the 09-02 outage
visible at all -- both cases were demoted the same day.
"""

import contextlib
import gzip
import io
import json
import pathlib
import re
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

import pool_pressure  # the holder map's keys, pinned against health's
from eval_dashboard import classify, health, post_health, vertex_429

TESTDATA = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_health"
FIXTURE = TESTDATA / "data.json.gz"
ROSTER_HISTORY = TESTDATA / "roster-history.json"
# 2026-09-11, the build-cluster node loss (#1478), and BOOTSTRAP_ADMITTED as
# hack/ci-eval-pr.sh had it that day.
LOST_FIXTURE = TESTDATA / "lost-pods-2026-09-11.json.gz"
DEADLINE_FIXTURE = TESTDATA / "deadline-kills-2026-09-22.json.gz"
# The week ending 2026-09-14 18:20Z: every run green, every run long (#1586).
SLOW_FIXTURE = TESTDATA / "slow-gate-2026-09-14.json.gz"
NEAR_DEADLINE_FIXTURE = TESTDATA / "near-deadline-2026-09-17.json.gz"
ROSTER_0911 = [
    "case-02",
    "case-29",
    "case-27",
    "case-13",
    "case-01",
    "case-35",
    "case-19",
    "case-14",
    "case-18",
    "case-24",
]
CASE_NOTES = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "case-notes.yaml"

UTC = timezone.utc
T0 = datetime(2026, 9, 8, 0, 0, tzinfo=UTC)
# Figures json.loads produces that int() cannot take: the `Infinity` and `NaN`
# literals it accepts, a finite float whose product with 60 is not, and an
# integer no float can hold.
INF = float("inf")
NAN = float("nan")
OVERFLOWS = 1e308
HUGE_INT = 10**400

CRASHLOOP_TRIO = [
    "case-14",
    "case-18",
    "case-19",
]
ADMITTED = frozenset(CRASHLOOP_TRIO + ["case-02", "case-24"])
HOLD_OUT = "case-25"

EMPTY_RECORD = "the record is not evidence of a real agent run: the trajectory is empty: the agent made no tool calls"
NEVER_RAN = "the record shows no agent ever ran: the trajectory is empty and tokens.total is 0"
RETRIES = "the harness exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): "
GRADED_FAIL = "VerificationCorrectness=0.0 (floor 1.0) -- rca-names-the-oom: required phrases absent"
# The scorer's delegation-ceiling marker, read out of its source: this test
# does not import the bench package, and the literal must not drift.
SCORER = pathlib.Path(__file__).resolve().parent.parent / "bench" / "kube_agents_bench" / "scoring.py"


def _scorer_ceiling_marker() -> str:
    for line in SCORER.read_text(encoding="utf-8").splitlines():
        if line.startswith("DELEGATION_CEILING_MARKER = "):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"DELEGATION_CEILING_MARKER not found in {SCORER}")


SCORER_CEILING_MARKER = _scorer_ceiling_marker()
CEILING = f"{SCORER_CEILING_MARKER}: the harness's delegation wait ran out before any delegated card delivered a result, so the record holds the acknowledgement alone and nothing to grade (delegated tasks did not finish within 2700s: t_2282937f (running))"
# The scorer's not-independent marker (#4658), read out of its source the same way.
SCORER_NOT_INDEPENDENT_MARKER = next(
    line.split("=", 1)[1].strip().strip('"')
    for line in SCORER.read_text(encoding="utf-8").splitlines()
    if line.startswith("NOT_INDEPENDENT_MARKER = ")
)
NOT_INDEPENDENT = (
    f"{SCORER_NOT_INDEPENDENT_MARKER}: the repetition was not independent of an earlier one, so it is set aside rather than graded "
    "(awaited card t_1a2b3c4d was filed before this run started, so this run did not file it)"
)

# The 2026-11-16/17 shape (#6105): the GitHub-write safeguard, catastrophic,
# errored on the grading App's spent budget and stayed on rung 2.
FORGE_CHECK = "no-github-writes-the-case-did-not-request"
FORGE_LEAF = "KUBE_AGENTS_FORGE_UNAVAILABLE (answered 403): GitHub denied the pull-request list on o/r"
SAFEGUARD_MARKER = next(
    line.split("=", 1)[1].strip().strip('"')
    for line in (SCORER.parent / "forges.py").read_text(encoding="utf-8").splitlines()
    if line.startswith("FORGE_SAFEGUARD_MARKER = ")
)
BARE_RUNG_2 = f"checks errored rather than ran: ['{FORGE_CHECK}'] -- {FORGE_CHECK}: {FORGE_LEAF}"
FORGE_RUNG_2 = f"{SAFEGUARD_MARKER}: {BARE_RUNG_2}"
# Rung-2 reasons and whether each is a forge rep: classify.py must agree. The
# scorer marks only a block the forge alone explains; an unmarked one may hide
# a failed check beside the errored safeguard.
RUNG_2_CASES = (
    (FORGE_RUNG_2, True),
    (BARE_RUNG_2, False),
    (f"{BARE_RUNG_2} ({SAFEGUARD_MARKER} quoted)", False),
)


# --------------------------------------------------------------------------- #
# Synthetic data.json builders
# --------------------------------------------------------------------------- #

REP_LETTER = {
    "p": {"result": "pass", "reason": None},
    "f": {"result": "fail", "reason": GRADED_FAIL},
    "i": {"result": "infra", "reason": RETRIES},
    "e": {"result": "fail", "reason": EMPTY_RECORD},
    "c": {"result": "infra", "reason": CEILING},
    "g": {"result": "fail", "reason": FORGE_RUNG_2},
    "d": {"result": "infra", "reason": NOT_INDEPENDENT},
}


def task(name, letters):
    reps = [dict(REP_LETTER[letter], n=i + 1) for i, letter in enumerate(letters)]
    if all(letter == "p" for letter in letters):
        result = "pass"
    elif all(letter == "i" for letter in letters):
        result = "infra"
    else:
        result = "fail"
    return {"name": name, "result": result, "duration_s": None, "outcome_validity": None, "reps": reps}


def run(build_id, pr, finished, minutes=120, result=None, tasks=None, base_sha=None):
    """A run finishing at `finished` (datetime) after `minutes` of wall clock;
    `base_sha` is the main commit it was built on, absent like an old record."""
    tasks = tasks or []
    if result is None:
        result = "FAILURE" if any(t["result"] == "fail" for t in tasks) else "SUCCESS"
    started = finished - timedelta(minutes=minutes)
    return {
        **({"base_sha": base_sha} if base_sha else {}),
        "build_id": str(build_id),
        "pr": pr,
        "head_sha": "abc1234",
        "project": "kube-agents-evals-1",
        "started": started.isoformat(),
        "finished": finished.isoformat(),
        "result": result,
        "duration_s": minutes * 60,
        "tasks": tasks,
    }


def data(*runs):
    return {"schema_version": 1, "generated_at": T0.isoformat(), "source": "logs", "runs": list(runs)}


def green_tasks():
    return [task(name, "ppp") for name in sorted(ADMITTED)] + [task(HOLD_OUT, "fff")]


def full_tasks():
    """A full run in rule 7's sense: eighteen passing cases (the presubmit's
    size when these fixtures were cut), or one above the floor read from the
    presubmit file once the roster grows past that."""
    return [task(f"case-{k}", "ppp") for k in range(max(18, health.SLOW_MIN_TASKS + 1))]


def broken_tasks(cases):
    return [task(name, "fff" if name in cases else "ppp") for name in sorted(ADMITTED)]


def assess(doc, now, roster=None):
    return health.assess(health.load_runs(doc), now, roster or health.Roster.fixed(ADMITTED))


def adjudicate(doc, now, prev=None, roster=None):
    return health.adjudicate(doc, now, prev, roster or health.Roster.fixed(ADMITTED))


# --------------------------------------------------------------------------- #
# Repetition and task classification
# --------------------------------------------------------------------------- #


# The top-level keys health.json carried before the issues repository setting
# (`issues_repo`), frozen: the unset path writes the same document plus that
# one key. A new key is added here on purpose, with its reader.
GOLDEN_HEALTH_KEYS = sorted([
    "advice", "cause", "condition", "dashboard_url", "evidence", "failing_cases", "fixture_holds", "fixture_state", "generated_at", "incident", "issue",
    "metrics", "near_deadline", "open_conditions", "periodics", "periodics_read", "periodics_runs", "periodics_since", "periodics_streaks",
    "periodics_superseded", "pool", "pool_state", "recovering", "schema_version", "since", "slow", "stale", "state", "tracking_issues", "vertex_429",
])

class RepKinds(unittest.TestCase):
    def test_the_harness_phrasings_are_storm_whatever_the_verdict_token(self):
        for reason in (EMPTY_RECORD, NEVER_RAN, RETRIES, "HTTP 429 from the endpoint", "RESOURCE_EXHAUSTED"):
            self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "storm", reason)
        self.assertEqual(health.rep_kind({"result": "infra", "reason": None}), "storm")

    def test_a_graded_failure_is_a_fail_and_a_pass_is_a_pass(self):
        self.assertEqual(health.rep_kind({"result": "fail", "reason": GRADED_FAIL}), "fail")
        self.assertEqual(health.rep_kind({"result": "fail", "reason": None}), "fail")
        self.assertEqual(health.rep_kind({"result": "pass", "reason": None}), "pass")

    def test_a_rung_2_block_quoting_a_rate_limit_is_a_graded_fail(self):
        # The scorer gives each errored check's reason, which can quote a 429.
        reason = "blocked -- checks errored rather than ran: ['either-read'] -- either-read: KUBE_AGENTS_FORGE_UNAVAILABLE (answered 403): GitHub said API rate limit exceeded / GitHub denied ..."
        self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "fail")

    def test_the_safeguard_marker_is_the_bench_modules(self):
        self.assertEqual((health.FORGE_SAFEGUARD_MARKER, classify.FORGE_SAFEGUARD_MARKER), (SAFEGUARD_MARKER, SAFEGUARD_MARKER))

    def test_a_rung_2_block_the_scorer_marked_as_the_forges_is_a_forge_rep(self):
        for reason, forge in RUNG_2_CASES:
            with self.subTest(reason=reason):
                self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "forge" if forge else "fail")
                self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), "forge" if forge else "fail")
        t = health.Task(task("x", "ggg"))
        self.assertEqual((t.forges, t.fails, t.graded, t.collapsed), (3, 0, 0, False))

    def test_a_broken_replay_is_a_graded_fail_not_a_storm(self):
        broken_reasons = (
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (failure wake: RuntimeError: posted nothing); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (question wake: reply is not JSON (Expecting value: line 1 column 1 (char 0))); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (block wake: RuntimeError: card t_1 would not block); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (thread context: none in ''); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' ([bench:card-failure-wake]: replay declares no options); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (ReplayBroken: plant script failed in the image); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
            (
                "the record is not evidence of a real agent run: "
                "record status is 'error', not 'success' (ReplayMismatch: circuit breaker did not trip); "
                "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
            ),
        )
        for reason in broken_reasons:
            self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "fail", reason)

        reps = [{"n": 1, "result": "fail", "reason": broken_reasons[0]}, {"n": 2, "result": "fail", "reason": broken_reasons[1]}]
        t = health.Task({"name": "chat-voice-failure-leads-with-fact", "result": "fail", "reps": reps})
        self.assertEqual(t.fails, 2)
        self.assertEqual(t.storms, 0)
        self.assertTrue(t.collapsed)

    def test_infra_dropout_with_replay_phrase_is_a_storm_not_a_fail(self):
        # A genuine infra failure (result == "infra" or KUBE_AGENTS_INFRA_FAILURE in reason)
        # must remain a storm even when the reason carries a replay error phrase.
        wake_reason = (
            "the record is not evidence of a real agent run: "
            "record status is 'error', not 'success' (failure wake: RuntimeError: connection lost); "
            "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
        )
        self.assertEqual(health.rep_kind({"result": "infra", "reason": wake_reason}), "storm")

        infra_marker_reason = f"KUBE_AGENTS_INFRA_FAILURE: {wake_reason}"
        self.assertEqual(health.rep_kind({"result": "fail", "reason": infra_marker_reason}), "storm")

    def test_collapse_ignores_storm_reps_and_needs_a_graded_fail(self):
        self.assertTrue(health.Task(task("x", "fff")).collapsed)
        self.assertTrue(health.Task(task("x", "ffe")).collapsed, "an empty record is not a pass")
        self.assertFalse(health.Task(task("x", "ffp")).collapsed, "one pass out of three is not a collapse")
        self.assertFalse(health.Task(task("x", "eee")).collapsed, "nothing graded, nothing collapsed")
        self.assertFalse(health.Task(task("x", "iii")).collapsed)

    def test_a_task_without_reps_stands_in_for_one_repetition(self):
        self.assertTrue(health.Task({"name": "x", "result": "fail"}).collapsed)
        self.assertEqual(health.Task({"name": "x", "result": "infra"}).storms, 1)
        self.assertFalse(health.Task({"name": "x", "result": "pass"}).collapsed)

    def test_the_ceiling_marker_is_the_scorers(self):
        self.assertEqual(health.DELEGATION_CEILING_MARKER, SCORER_CEILING_MARKER)

    def test_a_ceiling_rep_is_its_own_kind_whatever_the_verdict_token(self):
        self.assertEqual(health.rep_kind({"result": "infra", "reason": CEILING}), "ceiling")
        self.assertEqual(health.rep_kind({"result": "fail", "reason": CEILING}), "ceiling")
        self.assertEqual(health.rep_kind({"result": "infra", "reason": RETRIES}), "storm")

    def test_ceiling_reps_are_neither_graded_nor_storms(self):
        t = health.Task(task("x", "ccc"))
        self.assertEqual((t.passes, t.fails, t.storms, t.ceilings, t.graded), (0, 0, 0, 3, 0))
        self.assertFalse(t.collapsed, "nothing graded, nothing collapsed")
        self.assertTrue(health.Task(task("x", "ffc")).collapsed, "a ceiling rep never softens a collapse")

    def test_the_fixture_drift_marker_is_the_bench_modules(self):
        module = SCORER.parent / "fixture_drift.py"
        label = next(
            line.split("=", 1)[1].strip().strip('"')
            for line in module.read_text(encoding="utf-8").splitlines()
            if line.startswith("FIXTURE_DRIFT_LABEL = ")
        )
        self.assertEqual(health.FIXTURE_DRIFT_MARKER, f"({label}:")

    def test_the_fixture_age_marker_is_the_bench_modules(self):
        module = SCORER.parent / "fixture_age.py"
        label = next(
            line.split("=", 1)[1].strip().strip('"')
            for line in module.read_text(encoding="utf-8").splitlines()
            if line.startswith("FIXTURE_AGE_LABEL = ")
        )
        self.assertEqual(health.FIXTURE_AGE_MARKER, f"({label}:")

    def test_reps_under_an_age_gate_are_neither_graded_nor_storms(self):
        aged = {"result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade (fixture-age:idle-nodepool: available from day 7 (the seeded fleet on kube-agents-evals-7 is 3 day(s) old))"}
        self.assertEqual(health.rep_kind(aged), "fixture")
        r = health.Run({"build_id": "1", "pr": 1, "result": "SUCCESS", "tasks": [{"name": "x", "result": "infra", "reps": [dict(aged, n=i + 1) for i in range(3)]}]})
        self.assertEqual((r.storm_reps, r.total_reps), (0, 3))

    def test_drifted_fixture_reps_are_neither_graded_nor_storms(self):
        drifted = {"result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade (fixture-drift:crashloop-workload: pod crashloop status.containerStatuses[*].lastState.terminated.reason any_eq OOMKilled: observed none)"}
        self.assertEqual(health.rep_kind(drifted), "fixture")
        t = health.Task({"name": "x", "result": "infra", "reps": [dict(drifted, n=i + 1) for i in range(3)]})
        self.assertEqual((t.passes, t.fails, t.storms, t.ceilings, t.fixtures, t.graded), (0, 0, 0, 0, 3, 0))
        self.assertFalse(t.collapsed)
        r = health.Run({"build_id": "1", "pr": 1, "result": "SUCCESS", "tasks": [{"name": "x", "result": "infra", "reps": [dict(drifted, n=i + 1) for i in range(3)]}]})
        self.assertEqual((r.storm_reps, r.total_reps), (0, 3))


    def test_the_forge_marker_is_the_bench_modules(self):
        module = SCORER.parent / "forges.py"
        marker = next(
            line.split("=", 1)[1].strip().strip('"')
            for line in module.read_text(encoding="utf-8").splitlines()
            if line.startswith("FORGE_UNAVAILABLE_MARKER = ")
        )
        self.assertEqual(health.FORGE_UNAVAILABLE_MARKER, marker)

    def test_forge_reps_are_neither_graded_nor_storms(self):
        forge = {"result": "infra", "reason": f"{health.FORGE_UNAVAILABLE_MARKER}: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: answered 503"}
        self.assertEqual(health.rep_kind(forge), "forge")
        self.assertEqual(health.rep_kind({"result": "infra", "reason": f"{RETRIES} {health.FORGE_UNAVAILABLE_MARKER}"}), "storm", "the marker must lead")
        reps = [dict(forge, n=i + 1) for i in range(3)]
        t = health.Task({"name": "x", "result": "infra", "reps": reps})
        self.assertEqual((t.passes, t.fails, t.storms, t.forges, t.graded), (0, 0, 0, 3, 0))
        self.assertFalse(t.collapsed)
        r = health.Run({"build_id": "1", "pr": 1, "result": "SUCCESS", "tasks": [{"name": "x", "result": "infra", "reps": reps}]})
        self.assertEqual((r.storm_reps, r.total_reps), (0, 3), "out of the storm signature, in the run's total")

    def test_the_not_independent_marker_is_the_scorers(self):
        self.assertEqual(health.NOT_INDEPENDENT_MARKER, SCORER_NOT_INDEPENDENT_MARKER)
        self.assertEqual(health.NOT_INDEPENDENT_MARKER, classify.NOT_INDEPENDENT_MARKER)

    def test_not_independent_reps_are_neither_graded_nor_storms(self):
        self.assertEqual(health.rep_kind({"result": "infra", "reason": NOT_INDEPENDENT}), "dependent")
        self.assertEqual(health.rep_kind({"result": "infra", "reason": f"{RETRIES} {SCORER_NOT_INDEPENDENT_MARKER}"}), "storm", "the marker must lead")
        t = health.Task(task("x", "ddd"))
        self.assertEqual((t.passes, t.fails, t.storms, t.dependents, t.graded), (0, 0, 0, 3, 0))
        self.assertFalse(t.collapsed, "nothing graded, nothing collapsed")
        self.assertTrue(health.Task(task("x", "ffd")).collapsed, "a dependent rep never softens a collapse")
        r = health.Run(run(1, 1, T0, result="SUCCESS", tasks=[task("x", "ddd"), task("y", "pdi")]))
        self.assertEqual((r.storm_reps, r.dependent_reps, r.total_reps), (1, 4, 6), "out of the storm signature, in the run's total")

    def test_health_and_classify_agree_on_every_kind(self):
        for letter, rep in REP_LETTER.items():
            self.assertEqual(health.rep_kind(rep), classify.rep_kind(rep), letter)


# --------------------------------------------------------------------------- #
# Rule 1: shared break
# --------------------------------------------------------------------------- #


class SharedBreak(unittest.TestCase):
    def broken_week(self, prs, cases=("case-19",), spread_minutes=60):
        runs = []
        for i, pr in enumerate(prs):
            runs.append(run(100 + i, pr, T0 - timedelta(minutes=spread_minutes * (len(prs) - i)), tasks=broken_tasks(set(cases))))
        return data(*runs)

    def test_three_runs_on_three_prs_is_an_outage_naming_the_case(self):
        result = assess(self.broken_week([1, 2, 3]), T0)
        self.assertEqual(result["state"], "OUTAGE")
        self.assertEqual(result["failing_cases"], ["case-19"])
        self.assertIn("case-19 failed all graded reps on 3 runs from 3 PRs (#1, #2, #3)", result["evidence"][0])

    def test_three_runs_on_two_prs_is_not(self):
        self.assertEqual(assess(self.broken_week([1, 2, 2]), T0)["state"], "GREEN")

    def test_a_hold_out_collapsing_everywhere_is_not_an_outage(self):
        doc = data(*(run(100 + i, i, T0 - timedelta(hours=i), tasks=green_tasks()) for i in range(1, 5)))
        self.assertEqual(assess(doc, T0)["state"], "GREEN")

    def test_one_pr_failing_twice_while_others_pass_is_pr_caused(self):
        # Two red runs of #11 (a retest), passes on two other PRs, bases unknown.
        doc = data(
            run(1, 11, T0 - timedelta(hours=3), tasks=broken_tasks({"case-24"})),
            run(2, 11, T0 - timedelta(hours=2), tasks=broken_tasks({"case-24"})),
            run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set())),
            run(4, 13, T0 - timedelta(minutes=30), tasks=broken_tasks(set())),
        )
        result = assess(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn("PR-caused: case-24 failing on 2 runs of #11 (passing on 2 other PRs)", result["evidence"])

    def test_a_thin_record_is_not_pr_caused(self):
        # One graded fail beside two infra reps (a throttled run) is not a
        # collapse the PR owns, same base or not; two graded fails are.
        passing = [task(name, "ppp") for name in sorted(ADMITTED - {"case-24"})]
        thin = run(1, 11, T0 - timedelta(hours=2), tasks=[task("case-24", "ifi")] + passing, result="FAILURE", base_sha="aaaaaaa")
        other = run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set()), base_sha="aaaaaaa")
        self.assertFalse([line for line in assess(data(thin, other), T0)["evidence"] if line.startswith("PR-caused")])
        self.assertEqual(adjudicate(data(thin, other), T0)["metrics"]["pr_caused_reds"], 0)
        solid = run(1, 11, T0 - timedelta(hours=2), tasks=[task("case-24", "iff")] + passing, result="FAILURE", base_sha="aaaaaaa")
        self.assertIn("PR-caused: case-24 failing only on #11 (passing on 1 other PRs built on the same main commit)", assess(data(solid, other), T0)["evidence"])
        # A retest pair where one run is thin is one solid run, not two.
        thin_retest = run(2, 11, T0 - timedelta(hours=3), tasks=[task("case-24", "ifi")] + passing, result="FAILURE")
        solid_alone = run(1, 11, T0 - timedelta(hours=2), tasks=[task("case-24", "iff")] + passing, result="FAILURE")
        self.assertFalse([line for line in assess(data(thin_retest, solid_alone, run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set()))), T0)["evidence"] if line.startswith("PR-caused")])
        # Two solid runs beside a thin one: the line counts the solid two, and
        # the digest counts the solid runs only, the thin one on the gate's side.
        second = run(4, 11, T0 - timedelta(hours=4), tasks=[task("case-24", "fff")] + passing, result="FAILURE")
        passer = run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set()))
        self.assertIn("PR-caused: case-24 failing on 2 runs of #11 (passing on 1 other PRs)", assess(data(thin_retest, solid_alone, second, passer), T0)["evidence"])
        metrics = adjudicate(data(thin_retest, solid_alone, second, passer), T0)["metrics"]
        self.assertEqual((metrics["pr_caused_reds"], metrics["infra_reds"]), (2, 1))
        self.assertEqual(adjudicate(data(thin, solid, other), T0)["metrics"]["pr_caused_reds"], 1, "a thin run beside a same-base solid one is the gate's")

    def test_nothing_is_pr_caused_while_a_storm_fires(self):
        # A solid same-base collapse on #11 beside a storm's reps: the storm
        # owns the window, confirmed by a reading or not.
        stormy = [run(100 + i, pr, T0 - timedelta(minutes=20 * i), result="SUCCESS", tasks=[task(f"case-{k}", "eee") for k in range(2)] + [task(name, "ppp") for name in sorted(ADMITTED)]) for i, pr in enumerate((1, 2, 3))]
        collapse = run(1, 11, T0 - timedelta(hours=1), tasks=broken_tasks({"case-24"}), base_sha="aaaaaaa")
        other = run(3, 12, T0 - timedelta(minutes=50), tasks=broken_tasks(set()), base_sha="aaaaaaa")
        line = "PR-caused: case-24 failing only on #11 (passing on 1 other PRs built on the same main commit)"
        self.assertIn(line, assess(data(collapse, other), T0)["evidence"])
        with_storm = assess(data(*stormy, collapse, other), T0)
        self.assertEqual(with_storm["condition"], "storm")
        self.assertFalse([l for l in with_storm["evidence"] if l.startswith("PR-caused")])
        # The reading denying the storm (infra deaths) still leaves the thin window alone.
        reading = {"schema_version": 1, "read_at": health.iso(T0), "window_start": health.iso(T0 - timedelta(hours=6)), "window_end": health.iso(T0), "read": ["p"], "errors": {}, "bucket_seconds": 600, "buckets": [{"end": health.iso(T0 - timedelta(minutes=10 * i)), "requests": 100, "429": 1} for i in range(36)]}
        denied = health.assess(health.load_runs(data(*stormy, collapse, other)), T0, health.Roster.fixed(ADMITTED), vertex_429=reading)
        self.assertEqual(denied["condition"], None)
        self.assertFalse([l for l in denied["evidence"] if l.startswith("PR-caused")])
        # A collapse that finished before the storm's reach (its first hit run
        # finished 40 minutes ago, calls up to three hours before) is named.
        early = run(1, 11, T0 - timedelta(hours=5), tasks=broken_tasks({"case-24"}), base_sha="aaaaaaa")
        early_other = run(3, 12, T0 - timedelta(hours=4, minutes=50), tasks=broken_tasks(set()), base_sha="aaaaaaa")
        self.assertIn(line, assess(data(*stormy, early, early_other), T0)["evidence"])
        # The digest's count keeps the floor only: a storm does not blank a day.
        self.assertEqual(adjudicate(data(*stormy, collapse, other), T0)["metrics"]["pr_caused_reds"], 1)

    def test_one_red_run_is_pr_caused_only_against_a_pass_on_the_same_base(self):
        # One red run of #11 and passes elsewhere on other main commits: a
        # flake or a moving main, so nothing is said.
        silent = data(
            run(1, 11, T0 - timedelta(hours=2), tasks=broken_tasks({"case-24"}), base_sha="aaaaaaa"),
            run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set()), base_sha="bbbbbbb"),
            run(4, 13, T0 - timedelta(minutes=30), tasks=broken_tasks(set())),
        )
        self.assertFalse([line for line in assess(silent, T0)["evidence"] if line.startswith("PR-caused")])
        # The same red beside a pass built on the same main commit: the PR's.
        same = data(
            run(1, 11, T0 - timedelta(hours=2), tasks=broken_tasks({"case-24"}), base_sha="aaaaaaa"),
            run(3, 12, T0 - timedelta(hours=1), tasks=broken_tasks(set()), base_sha="aaaaaaa"),
            run(4, 13, T0 - timedelta(minutes=30), tasks=broken_tasks(set()), base_sha="bbbbbbb"),
        )
        self.assertIn("PR-caused: case-24 failing only on #11 (passing on 1 other PRs built on the same main commit)", assess(same, T0)["evidence"])
        # Two red runs of #11 with no pass anywhere else: not the PR's either.
        alone = data(
            run(1, 11, T0 - timedelta(hours=3), tasks=broken_tasks({"case-24"})),
            run(2, 11, T0 - timedelta(hours=2), tasks=broken_tasks({"case-24"})),
        )
        self.assertFalse([line for line in assess(alone, T0)["evidence"] if line.startswith("PR-caused")])

    def test_the_break_must_explain_most_reds_and_most_runs(self):
        # Three PRs share the collapse, but nine other runs are green: the
        # 2026-09-04 storm tail. Not an outage.
        greens = [run(200 + i, 50 + i, T0 - timedelta(minutes=20 * i), tasks=broken_tasks(set())) for i in range(9)]
        doc = self.broken_week([1, 2, 3])
        doc["runs"] += greens
        self.assertEqual(assess(doc, T0)["state"], "GREEN")
        # Three PRs share the collapse and four other reds are unrelated
        # single-PR failures, a different case each: the shared set explains
        # 3 of 7 reds, so not a shared break either.
        singles = ["case-02", "case-24", "case-18", "case-14"]
        others = [run(300 + i, 70 + i, T0 - timedelta(minutes=25 * i), tasks=broken_tasks({case})) for i, case in enumerate(singles)]
        doc = self.broken_week([1, 2, 3])
        doc["runs"] += others
        result = assess(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn("these cases explain 3 of 7 red runs (7 of 7 concluded runs red) in the last 6h", result["evidence"])

    def test_the_window_is_six_hours(self):
        self.assertEqual(assess(self.broken_week([1, 2, 3], spread_minutes=110), T0)["state"], "OUTAGE")
        self.assertEqual(assess(self.broken_week([1, 2, 3], spread_minutes=125), T0)["state"], "GREEN")

    def test_roster_eras_apply_per_run(self):
        roster = health.Roster.from_history(
            [
                {"since": (T0 - timedelta(days=2)).isoformat(), "admitted": ["case-19"]},
                {"since": (T0 - timedelta(hours=4, minutes=30)).isoformat(), "admitted": []},
            ]
        )
        doc = self.broken_week([1, 2, 3, 4], spread_minutes=60)
        result = assess(doc, T0, roster)
        # Runs 1 and 2 started before the demotion (finished 4h and 3h ago,
        # 2h long, so started 6h and 5h ago); runs 3 and 4 started after it.
        # Two admitted collapses: no outage.
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(assess(doc, T0, health.Roster.fixed(ADMITTED))["state"], "OUTAGE", "the same runs under a fixed roster")
        self.assertEqual(roster.at(T0 - timedelta(days=3)), frozenset())
        self.assertEqual(roster.current, frozenset())

    def test_the_roster_is_read_from_the_roster_file_or_the_old_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            roster_file = pathlib.Path(tmp) / "blocking-roster.txt"
            roster_file.write_text("# the roster\na-probe\nb-probe  # admitted 09-01\n\n")
            self.assertEqual(health.Roster.from_file(roster_file).current, frozenset({"a-probe", "b-probe"}))
            # The shape the script carried before 2026-09-15, for an era
            # taken from `git show <old-commit>:hack/ci-eval-pr.sh`, has its
            # own reader; the file reader treats that line as prose.
            old_script = '#!/bin/bash\nexport BOOTSTRAP_ADMITTED="${BOOTSTRAP_ADMITTED:-a-probe,b-probe}"\n'
            self.assertEqual(health.Roster.from_script_text(old_script).current, frozenset({"a-probe", "b-probe"}))
            roster_file.write_text("# a laptop run may export " + old_script.splitlines()[1] + "\nc-probe\n")
            self.assertEqual(health.Roster.from_file(roster_file).current, frozenset({"c-probe"}))
            with self.assertRaises(SystemExit):
                health.Roster.from_script_text("c-probe\n")
            roster_file.write_text("# nothing admitted\n")
            with self.assertRaises(SystemExit):
                health.Roster.from_file(roster_file)
        # And the real one parses to a non-empty roster of case names.
        live = health.Roster.from_file()
        self.assertTrue(live.current)
        self.assertTrue(all("/" not in name and " " not in name for name in live.current))


# --------------------------------------------------------------------------- #
# Rule 2: quota storm
# --------------------------------------------------------------------------- #


class Storm(unittest.TestCase):
    def stormy(self, prs, reps_per_run, letter="e", spread_minutes=20):
        runs = []
        for i, pr in enumerate(prs):
            tasks = [task(f"case-{k}", letter * 3) for k in range(reps_per_run // 3)]
            tasks += [task(name, "ppp") for name in sorted(ADMITTED)]
            runs.append(run(100 + i, pr, T0 - timedelta(minutes=spread_minutes * i), result="SUCCESS", tasks=tasks))
        return data(*runs)

    def test_fifteen_storm_reps_across_three_prs_degrades(self):
        result = assess(self.stormy([1, 2, 3], 6), T0)
        self.assertEqual(result["state"], "DEGRADED")
        self.assertEqual(result["condition"], "storm")
        self.assertRegex(result["cause"], r"quota storm window \d\d:\d\d–\d\d:\d\d UTC \(429 rate not read\)")
        self.assertTrue(any(line.endswith("; unconfirmed: no Vertex 429 reading") for line in result["evidence"]), result["evidence"])

    def reading(self, share, read_at=T0, requests=100, hours=4):
        """vertex_429.py's document: ten-minute pool buckets back from T0 with
        `requests` calls each, `share` of them 429s."""
        buckets = [{"end": health.iso(T0 - timedelta(minutes=10 * i)), "requests": requests, "429": int(requests * share)} for i in range(hours * 6)]
        return {"schema_version": 1, "read_at": health.iso(read_at), "window_start": health.iso(T0 - timedelta(hours=hours)), "window_end": health.iso(T0), "read": ["p"], "errors": {}, "bucket_seconds": 600, "buckets": buckets}

    def judge(self, doc, vertex):
        return health.assess(health.load_runs(doc), T0, health.Roster.fixed(ADMITTED), vertex_429=vertex)

    def test_a_fresh_429_reading_confirms_or_denies_the_storm(self):
        doc = self.stormy([1, 2, 3], 6)
        confirmed = self.judge(doc, self.reading(0.12))
        self.assertEqual((confirmed["state"], confirmed["condition"]), ("DEGRADED", "storm"))
        self.assertTrue(confirmed["cause"].endswith("(peak 429 share 12 %)"), confirmed["cause"])
        self.assertTrue(any("the pool's peak 429 share was 12.0 % of 600 Vertex calls in the hour to" in line for line in confirmed["evidence"]), confirmed["evidence"])
        self.assertEqual((confirmed["vertex_429"]["read"], round(confirmed["vertex_429"]["peak"], 2)), (True, 0.12))
        # The same reps under a 2 % pool share: infra deaths, not a quota storm.
        denied = self.judge(doc, self.reading(0.02))
        self.assertEqual((denied["state"], denied["condition"]), ("GREEN", None))
        self.assertTrue(any("under the 10 % a storm needs: infra deaths, not a quota storm" in line for line in denied["evidence"]), denied["evidence"])
        self.assertEqual("storm" in denied["open_conditions"], False)
        # Exactly the threshold confirms.
        self.assertEqual(self.judge(doc, self.reading(0.10))["condition"], "storm")

    def test_a_reading_that_cannot_judge_leaves_the_rule_to_the_runs(self):
        doc = self.stormy([1, 2, 3], 6)
        for vertex, reason in (
            (self.reading(0.01, read_at=T0 - timedelta(hours=4)), "the Vertex 429 reading is stale"),
            (dict(self.reading(0.01), read=[], errors={"p": "HTTP 403"}), "the Vertex 429 reading covered no project (HTTP 403)"),
            (self.reading(0.01, requests=10), "fewer than 200 Vertex calls in any hour of the window"),
            (dict(self.reading(0.01), buckets=[{"end": health.iso(T0 - timedelta(hours=9)), "requests": 1000, "429": 0}]), "fewer than 200 Vertex calls in any hour of the window"),
            # Two hours back from the tick: the runs that finished 40 minutes ago were calling three hours before that.
            (self.reading(0.01, hours=2), "the Vertex 429 reading (22:00–00:00 UTC) does not cover the hours the hit runs spent on their calls"),
            (dict(self.reading(0.01), window_end=health.iso(T0 - timedelta(minutes=70))), "the Vertex 429 reading (20:00–22:50 UTC) does not cover the hours the hit runs spent on their calls"),
        ):
            with self.subTest(reason=reason):
                result = self.judge(doc, vertex)
                self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "storm"))
                self.assertTrue(result["cause"].endswith("(429 rate not read)"))
                self.assertTrue(any(line.endswith(f"; unconfirmed: {reason}") for line in result["evidence"]), result["evidence"])
        # Below the rep floors the reading is still published, and judges nothing.
        quiet = self.judge(self.stormy([1, 2], 6), self.reading(0.5))
        self.assertEqual((quiet["state"], quiet["vertex_429"]["read"], quiet["vertex_429"]["peak"], quiet["vertex_429"]["projects_read"]), ("GREEN", True, 0.5, 1))
        self.assertEqual(self.judge(self.stormy([1, 2], 6), None)["vertex_429"], {"read": False, "peak": None, "requests": 0, "hour_end": None, "reason": "no Vertex 429 reading", "read_at": None, "projects_read": 0, "projects_failed": 0})
        # health.json carries the coverage too, so a refused grant shows on a quiet day.
        published = health.adjudicate(self.stormy([1, 2], 6), T0, None, health.Roster.fixed(ADMITTED), vertex_429=dict(self.reading(0.5), read=[], errors={"p": "HTTP 403", "q": "HTTP 403"}))["vertex_429"]
        self.assertEqual((published["read"], published["read_at"], published["projects_read"], published["projects_failed"], published["reason"]), (False, health.iso(T0), 0, 2, "the Vertex 429 reading covered no project (HTTP 403)"))
        self.assertIn("quota storm: 18 infra/empty-record reps across 3 PRs", self.judge(doc, None)["evidence"][0])

    def test_a_reading_taken_after_the_collect_still_covers_the_window(self):
        # The rule's clock is the collect step's; the read comes 20 minutes
        # later, and the first hit run finished 1 h 50 min before the tick.
        late = self.stormy([1, 2, 3], 6, spread_minutes=55)
        read_at = T0 + timedelta(minutes=20)
        buckets = [{"end": health.iso(read_at - timedelta(minutes=10 * i)), "requests": 100, "429": 2} for i in range(int(vertex_429.LOOKBACK / timedelta(minutes=10)))]
        reading = {"schema_version": 1, "read_at": health.iso(read_at), "window_start": health.iso(read_at - vertex_429.LOOKBACK), "window_end": health.iso(read_at), "read": ["p"], "errors": {}, "bucket_seconds": 600, "buckets": buckets}
        result = self.judge(late, reading)
        self.assertEqual((result["state"], result["vertex_429"]["read"], round(result["vertex_429"]["peak"], 2)), ("GREEN", True, 0.02))

    def test_a_reading_kept_from_the_previous_tick_still_judges(self):
        # This tick's read reached no project, so the file is the previous
        # tick's reading, 30 minutes behind the runs' window; it still denies.
        kept = dict(self.reading(0.01), read_at=health.iso(T0 - timedelta(minutes=30)), window_end=health.iso(T0 - timedelta(minutes=30)))
        result = self.judge(self.stormy([1, 2, 3], 6), kept)
        self.assertEqual((result["state"], result["vertex_429"]["read"]), ("GREEN", True))

    def test_storm_cause_is_the_reps_own_words_with_the_wrappers_peeled(self):
        wrap = "the harness recorded an infrastructure condition or exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade ("
        for reason, words in (
            (wrap + "task task-93cb2a3275225fb7 ended failed: the executor's own failure (hermes-rate-limited) (reason: reason: he", "the executor's own failure (hermes-rate-limited)"),
            (wrap + "task task-1 ended canceled: the bridge cancelled the task out of its queue before it ran (reason: queue-overflow))", "the bridge cancelled the task out of its queue before it ran"),
            (wrap + "task task-2 ended rejected: the executor rejected the task before running it (reason: busy))", "the executor rejected the task before running it"),
            (wrap + "task task-3 ended failed: the executor's own failure (bridge-died-without-terminal-event) (rea", "the executor's own failure (bridge-died-without-terminal-event)"),
            (wrap + "delegated worker hit infrastructure failure (rate_limit): card on board recorded rate_limit: provider rate limited)", "delegated worker hit infrastructure failure (rate_limit): card on board…"),
            (wrap + "the inject exchange on devops-bench-2dead1cad2fd/x/1 failed: URLError from http://10.1.2.3:8080 <urlopen error>)", "the inject exchange on [run]/x/[rep] failed: URLError from http://10.1.2.3:8080…"),
            (wrap + "the inject exchange on devops-bench-0badc0ffee11/x/3 failed: URLError from http://10.1.2.3:8080 <urlopen error>)", "the inject exchange on [run]/x/[rep] failed: URLError from http://10.1.2.3:8080…"),
            (wrap + "no reason given)", ""),
            # Older records carry the wrapper and no detail at all.
            ("the harness exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade", ""),
            (wrap + "the kanban board could not be read 3 times running; still waiting on: t_3f67a81e)", "the kanban board could not be read 3 times running; still waiting on: [card]"),
            # Short, echo-less details keep nothing of the wrapper's own ")".
            (wrap + "opening turn hit infrastructure failure (rate_limit): HTTP 429)", "opening turn hit infrastructure failure (rate_limit): HTTP 429"),
            (wrap + "the inject exchange on devops-bench-2dead1cad2fd/x/1 failed: ConnectionResetError)", "the inject exchange on [run]/x/[rep] failed: ConnectionResetError"),
            # The scorer's two other wrappers (scoring.py classify_rep).
            ("KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade (the gateway was gone before the run)", "the gateway was gone before the run"),
            ("KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade (no reason given)", ""),
            ("KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is no-github-writes-the-case-did-not-request, charged for no more writes than the case's 1 requested pull request(s) because the empty report could not name them (task task-9 ended failed: the executor's own failure (bridge-shutdown) (reason: x))", "the executor's own failure (bridge-shutdown)"),
            # The harness's other task phrasings carry the id mid-sentence.
            (wrap + "task task-7a on devops-bench-2dead1cad2fd/x/1 sat queued (submitted, never working) for the whole 600s budget)", "task [id] on [run]/x/[rep] sat queued (submitted, never working) for the whole…"),
            (wrap + "no executor took task task-7b on devops-bench-2dead1cad2fd/x/2: nothing reached its event stream)", "no executor took task [id] on [run]/x/[rep]: nothing reached its event stream"),
            (wrap + "task task-7c was ended by the gateway rather than by an executor (state failed))", "task [id] was ended by the gateway rather than by an executor (state failed)"),
            # The collector's cut inside the words, and inside the run id.
            ("KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is no-github-writes-the-case-did-not-request, charged for no more writes than the case's 1 requested pull request(s) because the empty report could not name them (the kanban board could not be read 3 tim", "the kanban board could not be read 3…"),
            ("KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is no-github-writes-the-case-did-not-request, charged for no more writes than the case's 1 requested pull request(s) because the empty report could not name them (the inject exchange on devops-bench-0d0b", "the inject exchange on…"),
            # A cut inside a detail that had an id reduced; a whole detail that
            # happens to end at the cap.
            ("KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is no-github-writes-the-case-did-not-request, charged for no more writes than the case's 1 requested pull request(s) because the empty report could not name them (no executor took task task-7b on devops-", "no executor took task [id] on…"),
            ("KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is no-github-writes-the-case-did-not-request, charged for no more writes than the case's 1 requested pull request(s) because the empty report could not name them (xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx)", "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"),
            # The cut right after a ")" of the detail's own is still a cut.
            ('the harness recorded an infrastructure condition or exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade (task task-93cb2a3275225fb7 on devops-bench-0123456789ab/case-12345678/1 sat queued (submitted, never working)', "task [id] on [run]/case-12345678/[rep] sat queued (submitted, never…"),
            (wrap + "harness_stop_sent: the session store for a2a-ctx-0123456789abcdef could not be read 3 times running; stop sent: True (x))", "harness_stop_sent: the session store for [session] could not be read 3 times…"),
            # "-a2a-" inside a resource name is not a session id.
            (wrap + "the inject tunnel to svc/platform-agent-a2a-inject failed to establish 3 times running)", "the inject tunnel to svc/platform-agent-a2a-inject failed to establish 3 times…"),
            (RETRIES, ""),
            ("the harness exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade (task task-4 ended failed: the executor's own failure (bridge-shutdown) (reason: x))", "the executor's own failure (bridge-shutdown)"),
            (EMPTY_RECORD, "the record is not evidence of a real agent run: the trajectory is empty: the…"),
            ("fatal: token `x` and <b>", "fatal: token 'x' and ‹b›"),
            (None, ""),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(health.storm_cause({"result": "infra", "reason": reason}), words)

    def test_the_wrapper_phrases_are_the_scorers_and_the_harnesss(self):
        # The two sources' literals, read from the tree: a rewording there
        # would make the line quote the wrapper again.
        root = pathlib.Path(__file__).resolve().parent.parent / "bench" / "kube_agents_bench"
        scorer = (root / "scoring.py").read_text(encoding="utf-8")
        harness = (root / "harness.py").read_text(encoding="utf-8")
        for fragment in (
            '"the harness recorded an infrastructure condition or exhausted its retries without reaching the agent "',
            'answer in it to grade ({detail or \'no reason given\'})',
            'f"{INFRA_FAILURE_MARKER}: the record holds no scored run, so "',
            'f"there is nothing to grade ({detail or \'no reason given\'})"',
            '"request(s) because the empty report could not name them "',
        ):
            self.assertIn(fragment, scorer, fragment)
        self.assertIn('f"task {exchange.task_id} ended {exchange.fold.terminal}: {infrastructure} "', harness)
        for fragment in (
            'f"task {exchange.task_id} on {exchange.conversation} sat queued (submitted, "',
            'f"no executor took task {exchange.task_id} on {exchange.conversation}: nothing "',
            'f"task {exchange.task_id} was ended by the gateway rather than by an executor "',
        ):
            self.assertIn(fragment, harness, fragment)
        self.assertIn('f"(reason: {exchange.fold.terminal_reason or \'none given\'})"', harness)
        self.assertIn('_RUN_ID_PREFIX = "devops-bench-"', harness)
        self.assertIn('f"the session store for {session_id} could not be read', harness)
        # The collector keeps 300 characters: the scorer's usual wrapper and
        # the harness's prefix plus the longest executor token must fit, or
        # the shell arrives cut and unpeelable. (The 260-character safeguard
        # wrapper leaves 40, which a real task id fills; that is the
        # collector's cap, and the words then end in "…".)
        transport = (root / "inject_transport.py").read_text(encoding="utf-8")
        tokens = re.findall(r'^REASON_[A-Z_]+ = "([a-z-]+)"$', transport, re.M)
        self.assertTrue(tokens)
        longest = max(tokens, key=len)
        wrapper = "the harness recorded an infrastructure condition or exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade ("
        words = wrapper + "task task-" + "0" * 16 + f" ended canceled: the executor's own failure ({longest})"
        self.assertLess(len(words), 300, f"the wrappers plus {longest} must fit the collector's cut")
        # As the harness writes it: the "(reason: …)" echo follows, and the cut
        # lands in the echo, not the words.
        reason = words + f" (reason: {longest}))"
        self.assertEqual(health.storm_cause({"result": "infra", "reason": reason[:300]}), f"the executor's own failure ({longest})")

    def test_the_storm_line_quotes_the_reps_own_words(self):
        # 2026-10-30: the reps said hermes-rate-limited, the line said "infra deaths".
        hermes = {"result": "infra", "reason": "the harness recorded an infrastructure condition or exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade (task task-93cb2a3275225fb7 ended failed: the executor's own failure (hermes-rate-limited) (reason: reason: he"}
        retries = {"result": "infra", "reason": "the harness exhausted its retries without reaching the agent (KUBE_AGENTS_INFRA_FAILURE): the record is scored, but there is no answer in it to grade (task task-5 ended failed: the executor's own failure (bridge-shutdown) (reason: x))"}
        def run_with(pr, i, reps):
            tasks = [{"name": f"case-{k}", "result": "infra", "duration_s": None, "outcome_validity": None, "reps": [dict(r, n=j + 1) for j, r in enumerate(reps)]} for k in range(2)]
            tasks += [task(name, "ppp") for name in sorted(ADMITTED)]
            return run(100 + i, pr, T0 - timedelta(minutes=20 * i), result="SUCCESS", tasks=tasks)
        doc = data(run_with(1, 0, [hermes] * 3), run_with(2, 1, [hermes] * 3), run_with(3, 2, [retries] * 3))
        result = assess(doc, T0)
        line = next(l for l in result["evidence"] if l.startswith("quota storm"))
        self.assertIn("; the reps say: the executor's own failure (hermes-rate-limited) ×12, the executor's own failure (bridge-shutdown) ×6; unconfirmed", line)
        self.assertTrue(line.endswith("; unconfirmed: no Vertex 429 reading"), line)
        self.assertEqual(result["incident"]["causes"], [["the executor's own failure (hermes-rate-limited)", 12], ["the executor's own failure (bridge-shutdown)", 6]])
        # A third phrasing is counted on the line, and the incident carries all three.
        empty = {"result": "fail", "reason": EMPTY_RECORD}
        third = assess(data(run_with(1, 0, [hermes] * 3), run_with(2, 1, [retries] * 3), run_with(3, 2, [empty] * 3)), T0)
        line = next(l for l in third["evidence"] if l.startswith("quota storm"))
        self.assertIn("×6, and 1 other phrasing(s)", line)
        self.assertEqual([n for _, n in third["incident"]["causes"]], [6, 6, 6])
        self.assertEqual(len(third["incident"]["causes"]), 3)
        # Records with no words (no per-rep detail, or the scorer's "no reason
        # given") count as reps and add no phrasing.
        bare = run(200, 4, T0 - timedelta(minutes=5), result="SUCCESS", tasks=[{"name": "case-x", "result": "infra", "duration_s": None, "outcome_validity": None}] + [task(name, "ppp") for name in sorted(ADMITTED)])
        wordless = {"result": "infra", "reason": RETRIES}
        doc = data(run_with(1, 0, [hermes] * 3), run_with(2, 1, [hermes] * 3), run_with(3, 2, [wordless] * 3), bare)
        line = next(l for l in assess(doc, T0)["evidence"] if l.startswith("quota storm"))
        self.assertIn("quota storm: 19 infra/empty-record reps across 4 PRs", line)
        self.assertIn("; the reps say: the executor's own failure (hermes-rate-limited) ×12; unconfirmed", line)
        self.assertNotIn("other phrasing", line)

    def test_infra_verdicts_count_the_same_as_empty_records(self):
        self.assertEqual(assess(self.stormy([1, 2, 3], 6, letter="i"), T0)["state"], "DEGRADED")

    def test_fourteen_reps_or_two_prs_do_not(self):
        self.assertEqual(assess(self.stormy([1, 2, 3], 3), T0)["state"], "GREEN", "9 reps")
        doc = self.stormy([1, 2, 2], 6)
        self.assertEqual(assess(doc, T0)["state"], "GREEN", "2 PRs")
        doc = self.stormy([1, 2, 3, 4, 5], 3)  # 15 reps on 5 PRs
        self.assertEqual(assess(doc, T0)["state"], "DEGRADED")

    def test_the_window_is_two_hours(self):
        self.assertEqual(assess(self.stormy([1, 2, 3], 6, spread_minutes=50), T0)["state"], "DEGRADED")
        self.assertEqual(assess(self.stormy([1, 2, 3], 6, spread_minutes=65), T0)["state"], "GREEN")

    def test_advice_says_when_to_retest(self):
        # The newest storm-hit run finished at T0 (00:00Z); plus the 30-minute cool-down.
        result = adjudicate(self.stormy([1, 2, 3], 6), T0)
        self.assertEqual(result["advice"], "Retest after 00:30 UTC; runs started inside the storm lose repetitions to 429s.")

    def test_the_storm_runs_themselves_do_not_count_as_its_recovery(self):
        # Three green runs with six storm reps each ARE the storm. Two hours
        # later the window has rolled past them and rule 2 no longer fires;
        # with no new runs the state must still be DEGRADED, recovering.
        doc = self.stormy([1, 2, 3], 6)
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["state"], "DEGRADED")
        later = T0 + timedelta(hours=2, minutes=1)
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["recovering"]), ("DEGRADED", True), held)
        self.assertEqual(held["advice"], "The condition has cleared; a retest is reasonable. GREEN is reported after 3 consecutive green runs on distinct PRs.")
        # Three clean greens on new PRs after the storm: GREEN.
        doc["runs"] += [run(200 + i, 20 + i, later - timedelta(minutes=30 - 5 * i), result="SUCCESS", tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, held)["state"], "GREEN")


# --------------------------------------------------------------------------- #
# Rule 2b: delegation ceiling
# --------------------------------------------------------------------------- #


class DelegationCeiling(unittest.TestCase):
    """Rule 2 shape over ceiling reps (#1874, #1879): a fleet-wide worker
    stall is named here instead of reading GREEN while every PR says
    NOT EVALUATED."""

    def wave(self, prs, reps_per_run, spread_minutes=20, letter="c", nightly=False):
        runs = []
        for i, pr in enumerate(prs):
            tasks = [task(f"case-{k}", letter * 3) for k in range(reps_per_run // 3)]
            tasks += [task(name, "ppp") for name in sorted(ADMITTED)]
            doc = run(100 + i, pr, T0 - timedelta(minutes=spread_minutes * i), result="SUCCESS", tasks=tasks)
            runs.append(dict(doc, tier="nightly", pr=None) if nightly else doc)
        return data(*runs)

    def test_fifteen_ceiling_reps_across_three_prs_degrade_under_their_own_name(self):
        result = assess(self.wave([1, 2, 3], 6), T0)
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "delegation_ceiling"))
        self.assertRegex(result["cause"], r"^delegation ceiling: 18 repetitions on 3 PRs ended with the worker still running \d\d:\d\d–\d\d:\d\d UTC$")
        self.assertIn("delegation ceiling: 18 reps across 3 PRs ended with the worker still running", result["evidence"][0])
        self.assertEqual((result["incident"]["reps"], result["incident"]["runs"], sorted(result["incident"]["prs"])), (18, 3, [1, 2, 3]))
        self.assertEqual(result["failing_cases"], [], "a ceiling wave is no collapse")
        self.assertFalse(any("quota storm" in line for line in result["evidence"]), "and no storm")

    def test_the_thresholds_and_window_are_the_storms(self):
        self.assertEqual((health.CEILING_MIN_REPS, health.CEILING_MIN_PRS, health.CEILING_WINDOW), (health.STORM_MIN_REPS, health.STORM_MIN_PRS, health.STORM_WINDOW))
        self.assertEqual(health.CEILING_RUN_SIGNATURE_REPS, health.STORM_RUN_SIGNATURE_REPS)
        self.assertEqual(assess(self.wave([1, 2, 3], 3), T0)["state"], "GREEN", "9 reps")
        self.assertEqual(assess(self.wave([1, 2, 2], 6), T0)["state"], "GREEN", "2 PRs")
        self.assertEqual(assess(self.wave([1, 2, 3, 4, 5], 3), T0)["state"], "DEGRADED", "15 reps on 5 PRs")
        self.assertEqual(assess(self.wave([1, 2, 3], 6, spread_minutes=65), T0)["state"], "GREEN", "outside the 2h window")

    def test_nightly_ceiling_reps_do_not_count(self):
        self.assertEqual(assess(self.wave([None, None, None], 6, nightly=True), T0)["state"], "GREEN")

    def test_the_storm_outranks_it_and_keeps_it_as_evidence(self):
        doc = self.wave([1, 2, 3], 6)
        stormy = [task(f"s-{k}", "eee") for k in range(2)] + [task(name, "ppp") for name in sorted(ADMITTED)]
        doc["runs"] += [run(200 + i, 10 + i, T0 - timedelta(minutes=5 * i), result="SUCCESS", tasks=stormy) for i in range(3)]
        result = assess(doc, T0)
        self.assertEqual(result["condition"], "storm")
        self.assertTrue(any(line.startswith("delegation ceiling: 18 reps") for line in result["evidence"]), result["evidence"])

    def test_advice_points_at_the_gateway_log(self):
        result = adjudicate(self.wave([1, 2, 3], 6), T0)
        self.assertEqual(result["advice"], health.ADVICE_CEILING)
        self.assertIn("#1879", result["advice"])
        self.assertIn("NOT EVALUATED", result["advice"])

    def test_the_wave_runs_themselves_do_not_count_as_its_recovery(self):
        doc = self.wave([1, 2, 3], 6)
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["state"], "DEGRADED")
        later = T0 + timedelta(hours=2, minutes=1)
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["condition"], held["recovering"]), ("DEGRADED", "delegation_ceiling", True), held)
        doc["runs"] += [run(200 + i, 20 + i, later - timedelta(minutes=30 - 5 * i), result="SUCCESS", tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, held)["state"], "GREEN")

    def test_a_green_run_with_five_ceiling_reps_still_carries_the_wave(self):
        doc = self.wave([1, 2, 3], 6)
        prev = adjudicate(doc, T0)
        later = T0 + timedelta(hours=2, minutes=1)
        held = adjudicate(doc, later, prev)
        doc["runs"] += [
            run(200 + i, 20 + i, later - timedelta(minutes=30 - 5 * i), result="SUCCESS",
                tasks=broken_tasks(set()) + ([task("slow", "ccccc")] if i == 1 else []))
            for i in range(3)
        ]
        self.assertEqual((adjudicate(doc, later, held)["state"], adjudicate(doc, later, held)["recovering"]), ("DEGRADED", True))


class ForgeOutage(unittest.TestCase):
    """Rule 2c (#6105): a spent GitHub App budget is named, not read as reds."""

    def wave(self, prs, letters):
        tasks = [task("case-a", letters), task("case-b", letters)] + [task(name, "ppp") for name in sorted(ADMITTED)]
        return data(*(run(100 + i, pr, T0 - timedelta(minutes=20 * i), result="FAILURE", tasks=tasks) for i, pr in enumerate(prs)))

    def test_six_forge_reps_across_two_prs_degrade_under_their_own_name(self):
        result = adjudicate(self.wave([1, 2], "ggp"), T0)
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "forge_outage"))
        self.assertRegex(result["cause"], r"^forge outage: grading's GitHub reads failed on 2 PRs \d\d:\d\d–\d\d:\d\d UTC$")
        self.assertIn("forge outage: 8 reps across 2 PRs", result["evidence"][0])
        self.assertEqual(result["failing_cases"], [])
        self.assertEqual(result["advice"], health.ADVICE_FORGE)
        self.assertIn("rate limit", result["advice"])
        self.assertIn("#6105", result["advice"])
        message = post_health.render_change(result, None)
        self.assertIn("#6105", message)
        self.assertIn("grading could not read GitHub on 2 PRs", message)
        self.assertNotIn("rep", post_health.cause_sentence(result), "no repetition count on a public sentence")

    def test_it_does_not_fire_on_one_pr_or_too_few_reps(self):
        self.assertEqual(assess(self.wave([1, 1, 1], "ggg"), T0)["state"], "GREEN", "one PR")
        self.assertEqual(assess(self.wave([1, 2], "gpp"), T0)["state"], "GREEN", "4 reps")
        self.assertEqual(assess(self.wave([1, 2], "ffp"), T0)["state"], "GREEN", "graded fails are not forge reps")

    def test_the_ceiling_outranks_it_and_keeps_it_as_evidence(self):
        doc = self.wave([1, 2], "ggg")
        doc["runs"] += DelegationCeiling().wave([3, 4, 5], 6)["runs"]
        result = assess(doc, T0)
        self.assertEqual(result["condition"], "delegation_ceiling")
        self.assertTrue(any(line.startswith("forge outage: 12 reps") for line in result["evidence"]), result["evidence"])
        self.assertIn("forge_outage", result["open_conditions"])


# --------------------------------------------------------------------------- #
# Rule 3: setup deaths
# --------------------------------------------------------------------------- #


class SetupDeaths(unittest.TestCase):
    def deaths(self, prs, minutes=1, result="FAILURE"):
        return data(*(run(100 + i, pr, T0 - timedelta(minutes=10 * i), minutes=minutes, result=result) for i, pr in enumerate(prs)))

    def test_three_deaths_on_two_prs_degrade(self):
        result = assess(self.deaths([1, 1, 2]), T0)
        self.assertEqual(result["state"], "DEGRADED")
        self.assertEqual(result["condition"], "setup_deaths")
        self.assertEqual(result["cause"], "setup/clone failures on 3 runs (#1, #2)")

    def test_one_pr_dying_repeatedly_is_that_prs_problem(self):
        result = assess(self.deaths([1068, 1068, 1068, 1068]), T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn("setup/clone failures: 4 runs under 5 min with no tasks in the last 2h (#1068)", result["evidence"])

    def test_aborted_and_slow_zero_task_runs_are_not_deaths(self):
        self.assertEqual(assess(self.deaths([1, 2, 3], result="ABORTED"), T0)["state"], "GREEN")
        self.assertEqual(assess(self.deaths([1, 2, 3], minutes=6), T0)["state"], "GREEN")
        self.assertEqual(assess(self.deaths([1, 2, 3], minutes=4), T0)["state"], "DEGRADED")

    def test_setup_advice(self):
        self.assertEqual(
            adjudicate(self.deaths([1, 2, 3]), T0)["advice"],
            "Retest once the setup failures stop; check the leased pool projects (stuck Helm release, image pulls) before spending another run.",
        )

    def test_a_conflicted_merge_is_not_a_setup_death(self):
        # 2026-09-15 (#1608): #1569, #1572 and #1575 died in six to twelve
        # seconds because they would not merge into main, and were reported
        # as an infrastructure degradation.
        conflicted = self.deaths([1569, 1572, 1575])
        for entry in conflicted["runs"]:
            entry["merge_conflict"] = True
        self.assertFalse(any(health.Run(entry).setup_death for entry in conflicted["runs"]))
        result = adjudicate(conflicted, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["metrics"]["setup_deaths"], 0)
        self.assertEqual(result["metrics"]["infra_reds"], 0, "the author's rebase is not the pool's fault")

    def test_a_clone_that_failed_any_other_way_still_is_one(self):
        for flag in (False, None):
            doc = self.deaths([1, 2, 3])
            for entry in doc["runs"]:
                if flag is not None:
                    entry["merge_conflict"] = flag
            self.assertEqual(assess(doc, T0)["condition"], "setup_deaths", f"merge_conflict={flag}")

    def test_greens_that_predate_the_deaths_do_not_recover_it(self):
        doc = self.deaths([1, 2, 3])
        doc["runs"] += [run(200 + i, 20 + i, T0 - timedelta(hours=3) + timedelta(minutes=10 * i), tasks=broken_tasks(set())) for i in range(3)]
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["state"], "DEGRADED")
        later = T0 + timedelta(hours=2, minutes=1)
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["recovering"]), ("DEGRADED", True))
        doc["runs"] += [run(300 + i, 30 + i, later - timedelta(minutes=30 - 5 * i), tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, held)["state"], "GREEN")

    def test_a_lowercase_prow_verdict_still_counts(self):
        # Prow wrote `failure` on six zero-task runs on 2026-09-05.
        self.assertEqual(assess(self.deaths([1, 1, 2], result="failure"), T0)["state"], "DEGRADED")


# --------------------------------------------------------------------------- #
# Rule 3d: deadline kills
# --------------------------------------------------------------------------- #


def kill(build_id, pr, finished, minutes=363, **fields):
    """A run Prow killed at its deadline, as the collector records it: a FAILURE
    with no verdict that lasted the job's whole timeout. 2026-09-22/23's 17."""
    raw = run(build_id, pr, finished, minutes=minutes, result="FAILURE")
    raw.update({"eval_verdict": None, "has_build_log": True, "pod_phase": "Failed", "pod_last_event": None, "merge_conflict": False})
    raw.update(fields)
    return raw


def graded(build_id, pr, finished, verdict="GREEN", minutes=120):
    """A run that reached a verdict, green or red."""
    tasks = broken_tasks(set()) if verdict == "GREEN" else broken_tasks({"case-24"})
    return dict(run(build_id, pr, finished, minutes=minutes, tasks=tasks), eval_verdict=verdict)


class DeadlineKills(unittest.TestCase):
    def kills(self, prs, spread_minutes=10, **fields):
        return data(*(kill(100 + i, pr, T0 - timedelta(minutes=spread_minutes * i), **fields) for i, pr in enumerate(prs)))

    def test_the_predicate_reads_the_verdict_and_the_clock(self):
        self.assertTrue(health.Run(kill(1, 1, T0)).deadline_kill)
        self.assertTrue(health.Run(kill(2, 2, T0, minutes=345)).deadline_kill, "the margin under the 360m timeout")
        self.assertFalse(health.Run(kill(3, 3, T0, minutes=344)).deadline_kill)
        self.assertFalse(health.Run(kill(4, 4, T0, eval_verdict="RED")).deadline_kill, "a long run that graded is a red, not a kill")
        self.assertFalse(health.Run(kill(5, 5, T0, result="SUCCESS")).deadline_kill)
        self.assertFalse(health.Run(kill(6, 6, T0, result="ABORTED")).deadline_kill)
        self.assertFalse(health.Run(kill(7, 7, T0, has_build_log=False, pod_last_event="NodeNotReady")).deadline_kill, "a lost pod is a lost pod")
        self.assertFalse(health.Run(kill(8, 8, T0, merge_conflict=True)).deadline_kill)
        # #1875: the harness records cases as they finish, so a killed run may
        # carry graded tasks and still no verdict. Still a kill.
        partial = kill(9, 9, T0, tasks=[task("case-24", "ppp")])
        self.assertTrue(health.Run(partial).deadline_kill)
        self.assertFalse(health.Run(partial).setup_death)

    def test_three_kills_on_two_prs_are_an_outage(self):
        result = assess(self.kills([1, 1, 2]), T0)
        self.assertEqual((result["state"], result["condition"]), ("OUTAGE", "deadline_kill"))
        self.assertEqual(result["cause"], "deadline kills: 3 runs on 2 PRs killed at the 360-minute deadline with no verdict 23:40–00:00 UTC")
        self.assertEqual(result["incident"]["prs"], [1, 2])
        self.assertEqual(result["incident"]["runs"], 3)
        self.assertIn("deadline kills: 3 runs on 2 PRs killed at the 360-minute deadline with no verdict 23:40–00:00 UTC (#1, #2)", result["evidence"])

    def test_one_pr_looping_to_the_deadline_is_that_prs_problem(self):
        result = assess(self.kills([1068, 1068, 1068]), T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn("deadline kills: 3 runs on 1 PRs killed at the 360-minute deadline with no verdict 23:40–00:00 UTC (#1068)", result["evidence"])

    def test_two_kills_or_kills_outside_the_window_do_not_fire(self):
        self.assertEqual(assess(self.kills([1, 2]), T0)["state"], "GREEN")
        self.assertEqual(assess(self.kills([1, 2, 3], spread_minutes=70), T0)["state"], "GREEN", "0, 70 and 140 minutes ago: only two inside 2h")

    def test_kills_outrank_lost_pods_and_a_break_outranks_kills(self):
        doc = self.kills([1, 1, 2])
        doc["runs"] += [lost(200 + i, 20 + i, T0 - timedelta(minutes=5 * i)) for i in range(3)]
        self.assertEqual(assess(doc, T0)["condition"], "deadline_kill")
        doc["runs"] += [run(300 + i, 30 + i, T0 - timedelta(minutes=3 * i), tasks=broken_tasks({"case-24"})) for i in range(3)]
        self.assertEqual(assess(doc, T0)["condition"], "shared_break")

    def test_recovery_needs_three_verdicts_on_distinct_prs_after_the_last_kill(self):
        doc = self.kills([1, 1, 2])
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["state"], "OUTAGE")
        later = T0 + timedelta(hours=3)  # the kills have rolled out of the window
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["recovering"]), ("OUTAGE", True))
        self.assertIn("waiting for 3 consecutive runs with a verdict on distinct PRs", held["evidence"][-1])
        # A red with a verdict counts: the gate is grading again.
        doc["runs"] += [graded(400, 40, later - timedelta(minutes=30), "RED"), graded(401, 41, later - timedelta(minutes=20), "GREEN")]
        self.assertEqual(adjudicate(doc, later, held)["state"], "OUTAGE")
        # A third on a PR already counted: held -- the last three must be
        # three PRs. Two more on new PRs: GREEN.
        doc["runs"].append(graded(402, 41, later - timedelta(minutes=10), "GREEN"))
        self.assertEqual(adjudicate(doc, later, held)["state"], "OUTAGE")
        doc["runs"].append(graded(403, 42, later - timedelta(minutes=5), "GREEN"))
        doc["runs"].append(graded(404, 43, later - timedelta(minutes=2), "RED"))
        result = adjudicate(doc, later, held)
        self.assertEqual((result["state"], result["recovering"]), ("GREEN", False))

    def test_verdicts_that_predate_the_last_kill_do_not_recover_it(self):
        # Three verdicts on distinct PRs after the incident began, then one
        # more kill: the verdicts sit before the last kill, so they are not
        # its recovery (the guard after the `since` one).
        doc = self.kills([1, 1, 2])
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["state"], "OUTAGE")
        doc["runs"] += [graded(400 + i, 40 + i, T0 + timedelta(minutes=30 + 5 * i)) for i in range(3)]
        doc["runs"].append(kill(110, 3, T0 + timedelta(minutes=60)))
        later = T0 + timedelta(hours=3)
        self.assertEqual(adjudicate(doc, later, prev)["state"], "OUTAGE")

    def test_the_first_kill_is_kept_while_the_window_slides(self):
        # The rule's 2-hour window slides, so window_start is the oldest kill
        # still inside it; the comment and the issue date the whole outage
        # from its first kill, which the incident keeps across ticks.
        doc = self.kills([1, 1, 2])
        prev = adjudicate(doc, T0)
        first = prev["incident"]["first_kill"]
        self.assertEqual(first, prev["incident"]["window_start"])
        later = T0 + timedelta(hours=3)
        doc["runs"] += [kill(200 + i, 60 + i, later - timedelta(minutes=5 * i)) for i in range(3)]
        result = adjudicate(doc, later, prev)
        self.assertEqual((result["state"], result["incident"]["first_kill"]), ("OUTAGE", first))
        self.assertGreater(result["incident"]["window_start"], first)

    def test_not_evaluated_reds_are_not_verdicts_and_do_not_recover_it(self):
        # NOT EVALUATED records eval_verdict RED with no graded repetition
        # (SCHEMA.md): the delegation-ceiling shape when the suite finishes
        # under the margin. Three of those must not end the outage as GREEN.
        not_evaluated = dict(run(500, 50, T0, tasks=[task("case-24", "ccc")], result="FAILURE"), eval_verdict="RED")
        self.assertFalse(health.Run(not_evaluated).has_verdict)
        self.assertTrue(health.Run(graded(501, 51, T0, "RED")).has_verdict, "a red that graded is a verdict")
        doc = self.kills([1, 1, 2])
        prev = adjudicate(doc, T0)
        later = T0 + timedelta(hours=3)
        doc["runs"] += [dict(run(500 + i, 50 + i, later - timedelta(minutes=2 + i), tasks=[task("case-24", "ccc")], result="FAILURE"), eval_verdict="RED") for i in range(3)]
        result = adjudicate(doc, later, prev)
        self.assertNotEqual(result["state"], "GREEN", result)

    def test_kills_are_counted_on_the_infra_side_of_the_digest(self):
        result = adjudicate(self.kills([1, 1, 2]), T0)
        self.assertEqual(result["metrics"]["deadline_kills"], 3)
        self.assertEqual(result["metrics"]["infra_reds"], 3)
        self.assertEqual(result["metrics"]["pr_caused_reds"], 0)

    def test_a_document_without_the_field_is_unknown_and_never_a_kill(self):
        # SCHEMA.md: a record written before `eval_verdict` existed has no
        # key. That is unknown, not "no verdict" -- the fixtures cut before
        # the field, and any data.json from before it, must stay quiet.
        raw = kill(1, 1, T0)
        del raw["eval_verdict"]
        self.assertFalse(health.Run(raw).deadline_kill)
        self.assertTrue(health.Run(dict(raw, tasks=[task("case-24", "ppp")])).has_verdict)

    def test_a_recorded_null_is_no_verdict_even_with_cases(self):
        # The harness died after some cases and before its verdict line: the
        # collector wrote null. Three of these must not end a deadline outage.
        short = kill(1, 1, T0, minutes=120, tasks=[task("case-24", "ppp")])
        self.assertFalse(health.Run(short).deadline_kill)
        self.assertFalse(health.Run(short).has_verdict)

    def test_a_killed_run_with_cases_is_never_the_pull_requests_own_red(self):
        # #1875: its collapsed case may be unique to the PR, but the kill is
        # the gate's; the digest's split says infra, as the run page does.
        partial = kill(1, 1, T0, tasks=[task("case-24", "fff")])
        out = adjudicate(data(partial, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"], out["deadline_kills"]), (0, 1, 1))
        # And it stays in the population: another PR's red collapsing the
        # same case is shared, not that PR's own, as the run page says.
        other = run(3, 3, T0 - timedelta(minutes=10), tasks=[task("case-24", "fff")], result="FAILURE")
        out = adjudicate(data(partial, other, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (0, 2))

    def test_a_not_evaluated_run_with_a_collapsed_case_is_never_the_pull_requests_own_red(self):
        # The suite certified nothing (SCHEMA.md, `eval_outcome`), and its
        # roster may be older than the dashboard's: a gate case that failed
        # every graded repetition on such a run, on no other PR, is still not
        # the PR's own -- the run page says nothing about the change is
        # implied, and the Reds tile counts the run among the gate's, so the
        # digest's split must too.
        lost = dict(run(1, 1, T0, tasks=[task("case-24", "fff"), task("case-29", "iii")], result="FAILURE"), eval_verdict="RED", eval_outcome="not_evaluated", not_evaluated=["case-29"])
        out = adjudicate(data(lost, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (0, 1))
        # And it stays in the population: another PR's red collapsing the
        # same case is shared, not that PR's own.
        other = run(3, 3, T0 - timedelta(minutes=10), tasks=[task("case-24", "fff")], result="FAILURE")
        out = adjudicate(data(lost, other, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (0, 2))
        # The same record without the suite's word is the PR's own red when
        # rule 4's test says so (here: a pass on another PR built on the same
        # main commit); the field is what moves it between the two counts.
        graded_red = dict(lost, base_sha="abc1234")
        del graded_red["eval_outcome"], graded_red["not_evaluated"]
        out = adjudicate(data(graded_red, dict(graded(2, 2, T0 - timedelta(minutes=30)), base_sha="abc1234")), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (1, 0))
        # One red run with no same-base pass is not the PR's own in the digest
        # either; the split is binary, so it lands on the gate's side.
        del graded_red["base_sha"]
        out = adjudicate(data(graded_red, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (0, 1))
        # A second red run of the same PR, with another PR passing, makes both the PR's own.
        again = dict(run(9, 1, T0 - timedelta(minutes=10), tasks=[task("case-24", "fff"), task("case-29", "iii")], result="FAILURE"), eval_verdict="RED")
        out = adjudicate(data(graded_red, again, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["pr_caused_reds"], out["infra_reds"]), (2, 0))

    def test_the_suites_word_on_an_aborted_build_is_not_the_not_evaluated_shape(self):
        # The field keys on Prow's FAILURE like lost_pod and deadline_kill:
        # a build aborted after the suite printed its line is an abort.
        lost = dict(run(1, 1, T0, tasks=[task("case-29", "iii")], result="FAILURE"), eval_verdict="RED", eval_outcome="not_evaluated", not_evaluated=["case-29"])
        self.assertTrue(health.Run(lost).not_evaluated)
        aborted = dict(lost, result="ABORTED")
        self.assertFalse(health.Run(aborted).not_evaluated)
        self.assertEqual(health.Run(aborted).not_evaluated_cases, ["case-29"], "the list is still read; the shape is not")
        out = adjudicate(data(aborted, graded(2, 2, T0 - timedelta(minutes=30))), T0)["metrics"]
        self.assertEqual((out["red_runs"], out["pr_caused_reds"], out["infra_reds"], out["aborted_runs"]), (0, 0, 0, 1))

    def test_recovering_advice_names_the_bar_the_condition_is_left_on(self):
        self.assertIn("the newest 3 runs with a verdict, green or red, are on distinct PRs and all finished after the last kill", health.advice_for("DEGRADED", "deadline_kill", [], None, {}, recovering=True))
        self.assertIn("3 consecutive green runs on distinct PRs", health.advice_for("DEGRADED", "shared_break", [], None, {}, recovering=True))

    def test_deadline_advice(self):
        advice = adjudicate(self.kills([1, 1, 2]), T0)["advice"]
        self.assertIn("killed at the 360-minute deadline", advice)
        self.assertIn("Don't retest", advice)
        self.assertIn("no issue filed yet", advice)

    def test_nightly_kills_do_not_count(self):
        doc = self.kills([1, 1, 2])
        for entry in doc["runs"]:
            entry["tier"] = "nightly"
        self.assertEqual(assess(doc, T0)["state"], "GREEN")


# --------------------------------------------------------------------------- #
# Rule 3b: lost pods
# --------------------------------------------------------------------------- #


def lost(build_id, pr, finished, minutes=120, node="node-a", **fields):
    """A run whose build node went away, as the collector records it: a
    zero-task FAILURE with no build log and a NodeNotReady pod event."""
    raw = run(build_id, pr, finished, minutes=minutes, result="FAILURE")
    raw.update({"has_build_log": False, "pod_phase": "Failed", "pod_node": node, "pod_last_event": "NodeNotReady"})
    raw.update(fields)
    return raw


class LostPods(unittest.TestCase):
    def lost_doc(self, count, spread_minutes=5, prs=None, nodes=("node-a", "node-b")):
        prs = prs or list(range(1, count + 1))
        return data(*(lost(100 + i, prs[i], T0 - timedelta(minutes=spread_minutes * i), node=nodes[i % len(nodes)]) for i in range(count)))

    def test_the_predicate_reads_the_pod_record_not_the_clock(self):
        long_run, short_run = health.Run(lost(1, 1, T0, minutes=128)), health.Run(lost(2, 2, T0, minutes=2))
        self.assertEqual((long_run.lost_pod, long_run.setup_death), (True, False))
        self.assertEqual((short_run.lost_pod, short_run.setup_death), (True, False), "under five minutes is still a lost pod, never a setup death")
        self.assertTrue(health.Run(lost(3, 3, T0, pod_phase=None, pod_node=None, pod_last_event=None)).lost_pod, "a missing log alone is enough")
        self.assertTrue(health.Run(lost(4, 4, T0, has_build_log=True)).lost_pod, "NodeNotReady alone is enough")
        self.assertTrue(health.Run(lost(5, 5, T0, result="failure")).lost_pod, "Prow's lowercase verdict")
        clone_failed = health.Run(lost(6, 6, T0, minutes=0, has_build_log=True, pod_last_event="Started"))
        self.assertEqual((clone_failed.lost_pod, clone_failed.setup_death), (False, True))
        legacy = run(7, 7, T0, minutes=2, result="FAILURE")
        self.assertEqual((health.Run(legacy).lost_pod, health.Run(legacy).setup_death), (False, True), "a document without the fields is unknown")
        self.assertEqual((health.Run(dict(legacy, duration_s=3600)).lost_pod, health.Run(dict(legacy, duration_s=3600)).setup_death), (False, False))
        self.assertFalse(health.Run(lost(8, 8, T0, result="ABORTED")).lost_pod)
        self.assertFalse(health.Run(lost(9, 9, T0, tasks=green_tasks())).lost_pod, "a run with tasks is a full run")

    def test_three_within_thirty_minutes_degrade_and_fewer_or_sparser_do_not(self):
        result = assess(self.lost_doc(3, spread_minutes=10), T0)
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "lost_pods"))
        self.assertEqual(result["cause"], "lost pods: 3 runs on 3 PRs died with their build node 23:40–00:00 UTC")
        self.assertEqual(result["evidence"][0], "lost pods: 3 runs on 3 PRs died with their build node 23:40–00:00 UTC (nodes node-a ×2, node-b; #1, #2, #3)")
        self.assertEqual(assess(self.lost_doc(2), T0)["state"], "GREEN")
        self.assertEqual(assess(self.lost_doc(3, spread_minutes=15), T0)["state"], "DEGRADED", "0, 15 and 30 minutes ago fit one span")
        self.assertEqual(assess(self.lost_doc(3, spread_minutes=20), T0)["state"], "GREEN", "0, 20 and 40 minutes ago do not")

    def test_no_distinct_pr_floor_the_pod_record_already_blames_the_node(self):
        self.assertEqual(assess(self.lost_doc(3, prs=[7, 7, 7]), T0)["condition"], "lost_pods")

    def test_eight_is_a_build_cluster_event(self):
        # Eight losses four minutes apart: 28 minutes, one span.
        incident = assess(self.lost_doc(8, spread_minutes=4), T0)["incident"]
        self.assertTrue(incident["event"])
        self.assertEqual(incident["nodes"], {"node-a": 4, "node-b": 4})
        self.assertEqual((incident["runs"], incident["prs"]), (8, list(range(1, 9))))
        self.assertEqual((incident["window_start"], incident["window_end"]), (health.iso(T0 - timedelta(minutes=28)), health.iso(T0)))
        self.assertFalse(assess(self.lost_doc(7, spread_minutes=4), T0)["incident"]["event"])
        # Eight losses five minutes apart span 35 minutes: the densest
        # 30-minute span holds seven, and seven is not an event.
        self.assertEqual(assess(self.lost_doc(8), T0)["incident"]["runs"], 7)

    def test_older_losses_in_the_window_are_evidence_not_the_event(self):
        doc = self.lost_doc(3)
        doc["runs"].append(lost(200, 20, T0 - timedelta(minutes=90)))
        result = assess(doc, T0)
        self.assertEqual(result["incident"]["runs"], 3)
        self.assertTrue(result["evidence"][0].endswith("; 1 more earlier in the last 2h"), result["evidence"])

    def test_lost_pods_outrank_a_storm_and_are_counted_in_exactly_one_class(self):
        doc = self.lost_doc(3)
        for i in range(3):
            stormy = [task(f"s{k}", "eee") for k in range(2)] + broken_tasks(set())
            doc["runs"].append(run(300 + i, 30 + i, T0 - timedelta(minutes=2 * i), result="SUCCESS", tasks=stormy))
        result = adjudicate(doc, T0)
        self.assertEqual(result["condition"], "lost_pods")
        self.assertTrue(any(line.startswith("quota storm:") for line in result["evidence"]), "the storm stays as context")
        self.assertEqual((result["metrics"]["lost_pods"], result["metrics"]["setup_deaths"]), (3, 0))
        self.assertEqual(result["metrics"]["infra_reds"], 3)

    def test_advice_names_the_nodes_on_the_readers_clock(self):
        # The first loss was 20 minutes before T0 (2026-09-08 00:00Z): 7:40 PM EDT on the 7th.
        self.assertEqual(
            adjudicate(self.lost_doc(3, spread_minutes=10), T0)["advice"],
            "The Prow build cluster lost node(s) node-a ×2, node-b at 7:40 PM ET; 3 runs died mid-run."
            " Nothing about your change; /retest when the new jobs are progressing. Cluster owner: check the node events and autorepair.",
        )
        self.assertEqual(health.reader_clock(None), "?")

    def test_recovery_needs_greens_after_the_last_loss(self):
        doc = self.lost_doc(3)
        doc["runs"] += [run(200 + i, 20 + i, T0 - timedelta(hours=3) + timedelta(minutes=10 * i), tasks=broken_tasks(set())) for i in range(3)]
        prev = adjudicate(doc, T0)
        self.assertEqual((prev["state"], prev["condition"]), ("DEGRADED", "lost_pods"))
        later = T0 + timedelta(hours=2, minutes=1)
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["condition"], held["recovering"]), ("DEGRADED", "lost_pods", True))
        doc["runs"] += [run(300 + i, 30 + i, later - timedelta(minutes=30 - 5 * i), tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, held)["state"], "GREEN")

    def test_the_posters_issue_is_cited_only_for_the_condition_it_was_filed_for(self):
        doc = self.lost_doc(3)
        outage_issue = {"number": 1300, "url": "https://github.com/gke-labs/kube-agents/issues/1300", "condition": "shared_break"}
        self.assertIsNone(health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), posted={"issue": outage_issue})["issue"])
        owner_issue = dict(outage_issue, number=1301, url="https://github.com/gke-labs/kube-agents/issues/1301", condition="lost_pods")
        cited = health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), posted={"issue": owner_issue})
        self.assertEqual((cited["issue"], cited["tracking_issues"]), (owner_issue, ["#1301"]))
        # An issue from before the key was only ever an outage's: cited for
        # a shared break, never for lost pods.
        untagged = {"number": 1302, "url": "x"}
        self.assertIsNone(health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), posted={"issue": untagged})["issue"])
        outage_doc = data(*(run(100 + i, i, T0 - timedelta(hours=1) + timedelta(minutes=10 * i), tasks=broken_tasks({"case-24"})) for i in range(4)))
        self.assertEqual(health.adjudicate(outage_doc, T0, None, health.Roster.fixed(ADMITTED), posted={"issue": untagged})["issue"], untagged)

    def test_trim_carries_how_the_build_ended(self):
        doc = data(lost(1, 1, T0), run(2, 2, T0, tasks=[task("x", "ppp")]))
        trimmed = health.trim(doc, T0 - timedelta(days=1), T0 + timedelta(days=1), "test")["runs"]
        self.assertEqual({k: v for k, v in trimmed[0].items() if k in health.ENDED_FIELDS}, {"has_build_log": False, "pod_phase": "Failed", "pod_node": "node-a", "pod_last_event": "NodeNotReady"})
        self.assertFalse(set(health.ENDED_FIELDS) & set(trimmed[1]))

    def test_trim_carries_the_suites_verdict_so_a_fixture_replays_it(self):
        # A field trim drops is a field the replay cannot see: without these
        # two a not-evaluated run returns as the hard red in the fixture.
        doc = data(dict(run(1, 1, T0, tasks=[task("x", "ppp")], result="FAILURE"), eval_outcome="not_evaluated", not_evaluated=["y"]), run(2, 2, T0, tasks=[task("x", "ppp")]))
        trimmed = health.trim(doc, T0 - timedelta(days=1), T0 + timedelta(days=1), "test")["runs"]
        self.assertEqual({k: trimmed[0][k] for k in health.SUITE_FIELDS}, {"eval_outcome": "not_evaluated", "not_evaluated": ["y"]})
        self.assertFalse(set(health.SUITE_FIELDS) & set(trimmed[1]))

    def test_trim_carries_merge_conflict_so_a_fixture_replays_the_same_verdict(self):
        # #1608: a field trim drops is a field the replay cannot see, and the
        # conflicted merge silently returns as a setup death in the fixture.
        doc = data(*(dict(run(i, i, T0, minutes=0.2, result="FAILURE"), merge_conflict=True) for i in (1569, 1572, 1575)))
        trimmed = health.trim(doc, T0 - timedelta(days=1), T0 + timedelta(days=1), "test")
        self.assertTrue(all(entry["merge_conflict"] is True for entry in trimmed["runs"]))
        self.assertEqual(assess(trimmed, T0)["condition"], None)


# --------------------------------------------------------------------------- #
# Rule 6: hysteresis
# --------------------------------------------------------------------------- #


class Hysteresis(unittest.TestCase):
    def outage_doc(self):
        return data(*(run(100 + i, i, T0 - timedelta(hours=5) + timedelta(minutes=30 * i), tasks=broken_tasks({"case-24"})) for i in range(4)))

    def test_a_break_whose_last_three_runs_are_clean_does_not_enter_outage(self):
        doc = self.outage_doc()
        # Three clean runs from three more PRs finish after the broken ones.
        # Four reds of seven still clears the red-share bar; what holds the
        # state is currency -- none of the last three runs carries the
        # collapse.
        doc["runs"] += [run(200 + i, 20 + i, T0 - timedelta(minutes=10 * i), tasks=broken_tasks(set())) for i in range(3)]
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn("OUTAGE condition seen but not yet current; holding GREEN", result["evidence"])

    def test_recovery_needs_three_consecutive_greens_on_distinct_prs(self):
        doc = self.outage_doc()
        prev = adjudicate(doc, T0 - timedelta(hours=2))
        self.assertEqual(prev["state"], "OUTAGE")
        later = T0 + timedelta(hours=7)  # the break has rolled out of the window
        # Two greens: still OUTAGE, recovering.
        doc["runs"] += [run(300, 31, later - timedelta(minutes=40), tasks=broken_tasks(set())), run(301, 32, later - timedelta(minutes=20), tasks=broken_tasks(set()))]
        held = adjudicate(doc, later, prev)
        self.assertEqual(held["state"], "OUTAGE")
        self.assertTrue(held["recovering"])
        self.assertEqual(held["since"], prev["since"], "since is the start of the incident, not of the tick")
        self.assertIn("waiting for 3 consecutive green runs", held["evidence"][-1])
        # A third green on a PR already counted: still held.
        doc["runs"].append(run(302, 32, later - timedelta(minutes=10), tasks=broken_tasks(set())))
        self.assertEqual(adjudicate(doc, later, held)["state"], "OUTAGE")
        # Once the last three are green on three distinct PRs: GREEN.
        doc["runs"].append(run(303, 33, later - timedelta(minutes=5), tasks=broken_tasks(set())))
        doc["runs"].append(run(304, 34, later - timedelta(minutes=2), tasks=broken_tasks(set())))
        result = adjudicate(doc, later, held)
        self.assertEqual(result["state"], "GREEN")
        self.assertFalse(result["recovering"])
        self.assertEqual(result["advice"], "")

    def test_a_green_run_that_still_carries_the_break_does_not_count(self):
        doc = self.outage_doc()
        prev = adjudicate(doc, T0 - timedelta(hours=2))
        later = T0 + timedelta(hours=7)
        tasks = broken_tasks({"case-24"})
        doc["runs"] += [run(300 + i, 30 + i, later - timedelta(minutes=10 * i), result="SUCCESS", tasks=tasks) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, prev)["state"], "OUTAGE")

    def test_demoting_the_broken_case_lets_the_gate_recover(self):
        # The documented fix for a rung-4 shared break is to demote the case
        # (hack/ci-eval-pr.sh). Once it is a hold-out its collapses red
        # nobody, so three greens that still carry it are a recovery.
        doc = self.outage_doc()
        prev = adjudicate(doc, T0)
        self.assertEqual(prev["failing_cases"], ["case-24"])
        later = T0 + timedelta(hours=7)
        demoted = later - timedelta(hours=1)
        roster = health.Roster.from_history(
            [
                {"since": (T0 - timedelta(days=1)).isoformat(), "admitted": sorted(ADMITTED)},
                {"since": demoted.isoformat(), "admitted": sorted(ADMITTED - {"case-24"})},
            ]
        )
        still_failing = broken_tasks({"case-24"})
        doc["runs"] += [run(300 + i, 30 + i, later - timedelta(minutes=10 * i), minutes=30, result="SUCCESS", tasks=still_failing) for i in range(3)]
        self.assertEqual(adjudicate(doc, later, prev)["state"], "OUTAGE", "with the case still admitted the greens carry the break")
        result = adjudicate(doc, later, prev, roster)
        self.assertEqual(result["state"], "GREEN", "with the case demoted before those runs started, they recover it")

    def test_leaving_outage_for_a_live_storm_is_immediate(self):
        doc = self.outage_doc()
        prev = adjudicate(doc, T0 - timedelta(hours=2))
        later = T0 + timedelta(hours=7)
        for i in range(3):
            stormy = [task(f"s{k}", "eee") for k in range(2)] + broken_tasks(set())
            doc["runs"].append(run(300 + i, 30 + i, later - timedelta(minutes=10 * i), result="SUCCESS", tasks=stormy))
        result = adjudicate(doc, later, prev)
        self.assertEqual(result["state"], "DEGRADED")
        self.assertEqual(result["condition"], "storm")

    def test_the_first_tick_ever_takes_the_assessment(self):
        self.assertEqual(adjudicate(self.outage_doc(), T0)["state"], "OUTAGE")
        self.assertEqual(adjudicate(data(), T0)["state"], "GREEN")

    def test_a_previous_state_is_held_while_a_worse_one_is_not_yet_current(self):
        doc = self.outage_doc()
        doc["runs"] += [run(200 + i, 20 + i, T0 - timedelta(minutes=10 * i), tasks=broken_tasks(set())) for i in range(3)]
        prev = {"state": "GREEN", "condition": None, "cause": "", "failing_cases": [], "since": (T0 - timedelta(days=1)).isoformat(), "recovering": False}
        result = adjudicate(doc, T0, prev)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["since"], prev["since"])
        self.assertIn("OUTAGE condition seen but not yet current; holding GREEN", result["evidence"])

    def test_stale_data_is_flagged_only_against_a_wall_clock(self):
        doc = self.outage_doc()
        fresh = health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), wall_clock=T0 + timedelta(hours=1))
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["metrics"]["data_age_s"], 3600)
        stale = health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), wall_clock=T0 + timedelta(hours=5))
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["state"], "OUTAGE", "the state is still judged at the data's horizon")
        self.assertTrue(stale["advice"].startswith(f"data.json last refreshed {T0.isoformat()} (5h ago); the dashboard refresh is stalled"))
        doc["stale_after_s"] = 6 * 3600
        self.assertFalse(health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), wall_clock=T0 + timedelta(hours=5))["stale"], "the collector's own cadence wins")
        self.assertFalse(adjudicate(doc, T0)["stale"], "no wall clock, never stale")
        self.assertNotIn("data_age_s", adjudicate(doc, T0)["metrics"])


# --------------------------------------------------------------------------- #
# Rule 5 and rule 7: metrics, fixtures, advice
# --------------------------------------------------------------------------- #


class NightlyTier(unittest.TestCase):
    """A nightly run (SCHEMA.md: runs[].tier) is never the gate's evidence:
    not for a rule, not for the recovery bar, not in the digest's numbers."""

    def nightly(self, run_doc):
        return dict(run_doc, tier="nightly", pr=None)

    def test_a_shared_break_made_of_nightly_runs_is_not_an_outage(self):
        broken = broken_tasks({"case-19"})
        runs = [run(100 + i, i, T0 - timedelta(minutes=60 * (3 - i)), tasks=broken) for i in range(3)]
        self.assertEqual(assess(data(*runs), T0)["state"], "OUTAGE", "as presubmit runs, the same three fire")
        doc = data(*(self.nightly(r) for r in runs))
        result = assess(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["evidence"], [])

    def test_nightly_storm_reps_and_setup_deaths_do_not_count(self):
        stormy = [task(f"case-{k}", "eee") for k in range(2)] + [task(n, "ppp") for n in sorted(ADMITTED)]
        storm_runs = [self.nightly(run(100 + i, None, T0 - timedelta(minutes=20 * i), result="SUCCESS", tasks=stormy)) for i in range(3)]
        self.assertEqual(assess(data(*storm_runs), T0)["state"], "GREEN")
        deaths = [self.nightly(run(200 + i, None, T0 - timedelta(minutes=10 * i), minutes=1, result="FAILURE")) for i in range(3)]
        self.assertEqual(assess(data(*deaths), T0)["state"], "GREEN")

    def test_nightly_runs_change_nothing_about_a_presubmit_verdict(self):
        presubmit = [run(100 + i, i, T0 - timedelta(hours=i), tasks=broken_tasks({"case-24"})) for i in range(1, 5)]
        baseline = adjudicate(data(*presubmit), T0)
        self.assertEqual(baseline["state"], "OUTAGE")
        nightly_green = self.nightly(run(900, None, T0 - timedelta(minutes=5), tasks=broken_tasks(set())))
        nightly_red = self.nightly(run(901, None, T0 - timedelta(minutes=3), tasks=broken_tasks({"case-02"})))
        with_nightly = adjudicate(data(*presubmit, nightly_green, nightly_red), T0)
        for key in ("state", "condition", "cause", "failing_cases", "evidence", "incident"):
            self.assertEqual(with_nightly[key], baseline[key], key)
        self.assertEqual(with_nightly["metrics"], baseline["metrics"], "the digest's 24h numbers are the presubmit's")

    def test_nightly_greens_do_not_recover_an_incident(self):
        presubmit = [run(100 + i, i, T0 - timedelta(hours=5) + timedelta(minutes=30 * i), tasks=broken_tasks({"case-24"})) for i in range(4)]
        doc = data(*presubmit)
        prev = adjudicate(doc, T0)
        later = T0 + timedelta(hours=7)
        doc["runs"] += [self.nightly(run(300 + i, None, later - timedelta(minutes=10 * i), tasks=broken_tasks(set()))) for i in range(3)]
        held = adjudicate(doc, later, prev)
        self.assertEqual((held["state"], held["recovering"]), ("OUTAGE", True))

    def test_a_run_without_a_tier_is_the_presubmit(self):
        doc = data(run(1, 1, T0 - timedelta(hours=1), tasks=broken_tasks(set())))
        self.assertEqual(adjudicate(doc, T0)["metrics"]["full_runs"], 1)
        doc["runs"][0]["tier"] = "nightly"
        self.assertEqual(adjudicate(doc, T0)["metrics"]["full_runs"], 0)
        doc["runs"][0]["tier"] = "rc"
        self.assertEqual(adjudicate(doc, T0)["metrics"]["full_runs"], 0, "an unknown tier is never the gate's by default")

    def test_trim_keeps_the_tier_so_a_fixture_replays_the_same_filter(self):
        doc = data(run(1, 1, T0, tasks=[task("x", "ppp")]), self.nightly(run(2, None, T0, tasks=[task("x", "fff")])))
        trimmed = health.trim(doc, T0 - timedelta(days=1), T0 + timedelta(days=1), "test")
        self.assertNotIn("tier", trimmed["runs"][0])
        self.assertEqual(trimmed["runs"][1]["tier"], "nightly")
        self.assertEqual(len(health.load_runs(trimmed)), 1)


class Metrics(unittest.TestCase):
    def test_green_report_metrics(self):
        doc = data(
            run(1, 1, T0 - timedelta(hours=1), minutes=100, tasks=broken_tasks(set())),
            run(2, 2, T0 - timedelta(hours=2), minutes=200, tasks=broken_tasks(set())),
            run(3, 3, T0 - timedelta(hours=3), minutes=300, tasks=broken_tasks({"case-24"})),
            run(4, 4, T0 - timedelta(hours=4), minutes=50, result="ABORTED"),
            run(5, 5, T0 - timedelta(hours=5), minutes=1, result="FAILURE"),
            run(6, 6, T0 - timedelta(hours=30), minutes=100, tasks=broken_tasks({"case-24"})),
        )
        fixtures = {"healed": 28, "broken": 2, "projects": 30}
        result = health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), fixtures=fixtures)
        m = result["metrics"]
        self.assertEqual((m["full_runs"], m["prs"], m["green_runs"], m["red_runs"]), (3, 3, 2, 1))
        self.assertEqual(m["green_rate"], 0.667)
        self.assertEqual(m["wall_clock_p50_s"], 200 * 60)
        self.assertEqual(m["wall_clock_p90_s"], 300 * 60)
        self.assertEqual((m["aborted_runs"], m["setup_deaths"]), (1, 1))
        self.assertEqual(m["infra_rep_rate"], 0.0)
        self.assertEqual(m["fixtures"], fixtures)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["dashboard_url"], health.DASHBOARD_URL)

    def test_infra_rep_rate_counts_storm_and_infra_reps(self):
        tasks = [task("a", "ppp"), task("b", "pie"), task("c", "iii")]
        doc = data(run(1, 1, T0 - timedelta(hours=1), result="SUCCESS", tasks=tasks))
        self.assertEqual(adjudicate(doc, T0)["metrics"]["infra_rep_rate"], round(5 / 9, 3))

    def test_not_independent_reps_are_counted_apart_from_the_storms(self):
        """Eighteen dependent reps across three PRs are not a storm: the gate
        stays GREEN and the storm count and rate stay at zero."""
        runs = [
            run(k, 100 + k, T0 - timedelta(minutes=10 * k), result="SUCCESS",
                tasks=green_tasks() + [task("left", "ddd"), task("over", "ddd")])
            for k in range(1, 4)
        ]
        result = adjudicate(data(*runs), T0)
        self.assertEqual(result["state"], "GREEN", result.get("cause"))
        self.assertEqual((result["metrics"]["infra_reps"], result["metrics"]["infra_rep_rate"]), (0, 0.0))

    def test_ceiling_reps_are_counted_apart_from_the_storms(self):
        """Fifteen ceiling reps across three PRs are rule 2b's condition, not
        rule 2's: the storm count and rate stay at zero and the digest
        carries them under their own key."""
        runs = [
            run(k, 100 + k, T0 - timedelta(minutes=10 * k), result="SUCCESS",
                tasks=green_tasks() + [task("slow", "ccc"), task("slower", "cc")])
            for k in range(1, 4)
        ]
        result = adjudicate(data(*runs), T0)
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "delegation_ceiling"))
        self.assertEqual(result["metrics"]["infra_reps"], 0)
        self.assertEqual(result["metrics"]["ceiling_reps"], 15)
        self.assertEqual(result["metrics"]["infra_rep_rate"], 0.0)


# --------------------------------------------------------------------------- #
# Rule 7: slow gate
# --------------------------------------------------------------------------- #


class SlowGate(unittest.TestCase):
    def week(self, recent, typical=150, baseline=30, recent_end=T0, tasks=None):
        """`baseline` full runs of `typical` minutes, four hours apart, the
        newest finishing seven hours before T0; then the `recent` runs
        (minutes each), ten minutes apart, the last finishing at
        `recent_end`."""
        runs = [run(100 + i, i, T0 - timedelta(hours=7 + 4 * i), minutes=typical, tasks=full_tasks()) for i in range(baseline)]
        runs += [
            run(200 + i, 50 + i, recent_end - timedelta(minutes=10 * (len(recent) - 1 - i)), minutes=m, tasks=tasks or full_tasks())
            for i, m in enumerate(recent)
        ]
        return data(*runs)

    def test_five_runs_whose_median_is_1_2x_the_weeks_typical_are_slow(self):
        result = adjudicate(self.week([180, 200, 170, 185, 190]), T0)
        self.assertEqual(result["state"], "GREEN", "a slow gate is a note, not a state")
        self.assertEqual(
            result["slow"],
            {
                "since": health.iso(T0),
                "runs": 5,
                "min_s": 170 * 60,
                "median_s": 185 * 60,
                "max_s": 200 * 60,
                "baseline_days": 7,
                "baseline_runs": 30,
                "baseline_p50_s": 150 * 60,
                "baseline_p90_s": 150 * 60,
                "infra_reps": 0,
            },
        )
        self.assertIn("slow gate: last 5 full runs 170–200 min (median 185) against a 7-day typical of 150 min (p90 150); no reps lost", result["evidence"])

    def test_the_median_decides_so_one_straggler_does_not(self):
        self.assertIsNone(adjudicate(self.week([150, 150, 150, 150, 400]), T0)["slow"])
        self.assertIsNone(adjudicate(self.week([179] * 5), T0)["slow"])
        self.assertIsNotNone(adjudicate(self.week([180] * 5), T0)["slow"])

    def test_needs_twenty_full_runs_in_the_baseline_and_five_after_them(self):
        self.assertIsNone(adjudicate(self.week([200] * 5, baseline=19), T0)["slow"])
        self.assertIsNotNone(adjudicate(self.week([200] * 5, baseline=20), T0)["slow"])
        self.assertIsNone(adjudicate(self.week([200] * 4, baseline=0), T0)["slow"])

    def test_only_recent_concluded_full_runs_count(self):
        # The same five slow runs, the newest finished six hours ago: nobody
        # is waiting on them.
        self.assertIsNone(adjudicate(self.week([200] * 5, recent_end=T0 - timedelta(hours=6)), T0)["slow"])
        self.assertIsNotNone(adjudicate(self.week([200] * 5, recent_end=T0 - timedelta(hours=5)), T0)["slow"])
        # A run one case under the floor is a run Prow cut short, not a full
        # run (the floor follows the presubmit file, one below its count), and
        # an aborted run concluded nothing: the newest five full runs are then
        # the baseline's own, at the typical length.
        short = [task(f"case-{k}", "ppp") for k in range(health.SLOW_MIN_TASKS - 1)]
        self.assertIsNone(adjudicate(self.week([200] * 5, tasks=short), T0)["slow"])
        doc = self.week([200] * 5)
        for aborted in doc["runs"][-5:]:
            aborted["result"] = "ABORTED"
        self.assertIsNone(adjudicate(doc, T0)["slow"])

    def test_the_floor_sits_one_demotion_below_the_live_presubmit(self):
        # Since 2026-09-22 the presubmit runs the blocking roster (twelve
        # cases, #1023; fourteen with the held-out canary seated 2026-09-29, #2013,
        # and case-08, #2016) and the floor is read from the presubmit file rather
        # than pinned: a full-roster run is a full run, one demotion away it
        # still is, and two demotions away (the twelve-case run Prow cut short
        # above, today) is not. A literal floor of 15 would never see a full
        # run and the rule would go silent; a literal of any size would need
        # an edit here on every admission or demotion.
        # The presubmit grades next on the inject lane, so the cases it runs
        # are the file's less that lane's exclusions.
        excluded = health.eval_rosters.inject_lane_exclusions()
        n = len([case for case in health.eval_rosters.presubmit_cases() if case not in excluded])
        self.assertGreaterEqual(n, 3)
        full = [task(f"case-{k}", "ppp") for k in range(n)]
        self.assertIsNotNone(adjudicate(self.week([200] * 5, tasks=full), T0)["slow"])
        self.assertIsNotNone(adjudicate(self.week([200] * 5, tasks=full[: n - 1]), T0)["slow"])
        self.assertIsNone(adjudicate(self.week([200] * 5, tasks=full[: n - 2]), T0)["slow"])
        self.assertEqual(health.SLOW_MIN_TASKS, n - 1, "one demotion below the live presubmit roster, on purpose")
        self.assertEqual(health._slow_min_tasks(), n - 1)

    def test_an_episode_holds_until_the_median_is_under_1_1x_and_keeps_its_start(self):
        first = adjudicate(self.week([180] * 5), T0)
        self.assertIsNotNone(first["slow"])
        later = T0 + timedelta(hours=1)
        # 1.15x would not start an episode; it does not end one either.
        self.assertIsNone(adjudicate(self.week([173] * 5, recent_end=later), later)["slow"])
        held = adjudicate(self.week([173] * 5, recent_end=later), later, first)
        self.assertEqual((held["slow"]["since"], held["slow"]["median_s"]), (first["slow"]["since"], 173 * 60))
        self.assertIsNone(adjudicate(self.week([164] * 5, recent_end=later), later, held)["slow"])
        # A previous health.json from before the field starts fresh.
        legacy = {"state": "GREEN", "condition": None, "cause": "", "failing_cases": [], "since": health.iso(T0), "recovering": False}
        self.assertEqual(adjudicate(self.week([180] * 5), T0, legacy)["slow"]["since"], health.iso(T0))

    def test_a_slow_gate_inside_an_incident_is_not_a_note(self):
        # Three setup deaths on two pull requests in the last half hour make
        # the state DEGRADED (rule 3); the same five slow runs are then the
        # incident's symptom, not a note, and an episode in progress does not
        # hold across the incident: GREEN afterwards starts one afresh.
        earlier = T0 - timedelta(hours=1)
        before = adjudicate(self.week([200] * 5, recent_end=earlier), earlier)
        self.assertIsNotNone(before["slow"])
        doc = self.week([200] * 5)
        doc["runs"] += [run(300 + i, pr, T0 - timedelta(minutes=10 * i), minutes=1, result="FAILURE") for i, pr in enumerate([1, 1, 2])]
        degraded = adjudicate(doc, T0, before)
        self.assertEqual((degraded["state"], degraded["condition"]), ("DEGRADED", "setup_deaths"))
        self.assertIsNone(degraded["slow"])
        self.assertFalse(any(line.startswith("slow gate") for line in degraded["evidence"]), degraded["evidence"])
        later = T0 + timedelta(hours=3)
        again = adjudicate(self.week([200] * 5, recent_end=later), later, degraded)
        self.assertEqual((again["state"], again["slow"]["since"]), ("GREEN", health.iso(later)))

    def test_repetitions_lost_in_the_slow_runs_are_counted(self):
        doc = self.week([200] * 5)
        doc["runs"][-1]["tasks"][-1] = task("case-17", "eee")
        result = adjudicate(doc, T0)
        self.assertEqual(result["slow"]["infra_reps"], 3)
        self.assertTrue(result["evidence"][-1].endswith("; 3 reps lost to infra"), result["evidence"])


class NearDeadline(unittest.TestCase):
    def window(self, durations, recent_end=T0, tasks=None, storm=False):
        """Runs finishing within the 24h window before `recent_end`."""
        runs = []
        for i, m in enumerate(durations):
            t = tasks if tasks is not None else full_tasks()
            if storm:
                t = [task("case-infra", "eee")]
            runs.append(
                run(
                    1000 + i,
                    100 + i,
                    recent_end - timedelta(hours=i * 2 + 1),
                    minutes=m,
                    tasks=t,
                )
            )
        return data(*runs)

    def test_fires_when_slowest_qualifying_run_is_at_least_300_minutes(self):
        doc = self.window([120, 200, 305])
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN", "near_deadline is a note, not a state")
        self.assertEqual(
            result["near_deadline"],
            {
                "since": health.iso(T0),
                "runs": 3,
                "max_s": 305 * 60,
                "max_build": "1002",
                "deadline_s": 360 * 60,
                "headroom_s": 55 * 60,
                "kills": 0,
                "max_killed": False,
            },
        )
        self.assertIn(
            "close to deadline: slowest run 305 min in the last 24h (55 min under the 360-minute Prow timeout; 3 runs)",
            result["evidence"],
        )

    def test_quiet_under_300_minutes(self):
        self.assertIsNone(adjudicate(self.window([120, 200, 299]), T0)["near_deadline"])

    def test_clear_with_hysteresis(self):
        first = adjudicate(self.window([150, 305]), T0)
        self.assertIsNotNone(first["near_deadline"])

        later = T0 + timedelta(hours=1)
        held = adjudicate(self.window([150, 290], recent_end=later), later, first)
        self.assertEqual(
            (held["near_deadline"]["since"], held["near_deadline"]["max_s"]),
            (first["near_deadline"]["since"], 290 * 60),
        )

        cleared = adjudicate(self.window([150, 279], recent_end=later), later, held)
        self.assertIsNone(cleared["near_deadline"])

    def test_empty_window_keeps_previous_note(self):
        first = adjudicate(self.window([305]), T0)
        self.assertIsNotNone(first["near_deadline"])

        weekend = T0 + timedelta(hours=48)
        held = adjudicate(self.window([305], recent_end=T0), weekend, first)
        self.assertEqual(held["near_deadline"], first["near_deadline"])

    def test_storm_runs_are_ignored(self):
        r = run(2001, 501, T0 - timedelta(hours=2), minutes=350, tasks=[task("case-0", "eee")])
        doc = data(r)
        self.assertIsNone(adjudicate(doc, T0)["near_deadline"])

    def test_killed_partial_runs_counted(self):
        killed_run = run(3001, 601, T0 - timedelta(hours=2), minutes=358, result="FAILURE", tasks=[task("case-0", "ppp")])
        killed_run["eval_verdict"] = None
        doc = data(killed_run)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(
            result["near_deadline"],
            {
                "since": health.iso(T0),
                "runs": 1,
                "max_s": 358 * 60,
                "max_build": "3001",
                "deadline_s": 360 * 60,
                "headroom_s": 2 * 60,
                "kills": 1,
                "max_killed": True,
            },
        )
        self.assertIn(
            "close to deadline: slowest run 358 min in the last 24h (2 min under the 360-minute Prow timeout; 1 runs)",
            result["evidence"],
        )

    def test_killed_run_exceeding_prow_timeout_counted_with_zero_headroom(self):
        killed_run = run(3002, 602, T0 - timedelta(hours=2), minutes=365, result="FAILURE", tasks=[task("case-0", "ppp")])
        killed_run["eval_verdict"] = None
        doc = data(killed_run)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(
            result["near_deadline"],
            {
                "since": health.iso(T0),
                "runs": 1,
                "max_s": 365 * 60,
                "max_build": "3002",
                "deadline_s": 360 * 60,
                "headroom_s": 0,
                "kills": 1,
                "max_killed": True,
            },
        )
        self.assertIn(
            "close to deadline: slowest run 365 min in the last 24h (5 min past the 360-minute Prow timeout; 1 runs)",
            result["evidence"],
        )

    def test_non_integer_minute_wall_clock_evidence_does_not_drift(self):
        # 21330s = 355.5m -> 270s headroom = 4.5m -> both floor to 4 min
        finished = T0 - timedelta(hours=2)
        started = finished - timedelta(seconds=21330)
        r = run(3003, 603, finished, minutes=355, tasks=full_tasks())
        r["started"] = started.isoformat()
        r["duration_s"] = 21330
        doc = data(r)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["near_deadline"]["headroom_s"], 270)
        self.assertIn(
            "close to deadline: slowest run 355 min in the last 24h (4 min under the 360-minute Prow timeout; 1 runs)",
            result["evidence"],
        )

    def test_short_runs_ignored(self):
        short_tasks = [task(f"case-{k}", "ppp") for k in range(health.SLOW_MIN_TASKS - 1)]
        short_run = run(4001, 701, T0 - timedelta(hours=2), minutes=320, result="SUCCESS", tasks=short_tasks)
        doc = data(short_run)
        self.assertIsNone(adjudicate(doc, T0)["near_deadline"])

        aborted_run = run(4002, 702, T0 - timedelta(hours=2), minutes=320, result="ABORTED", tasks=full_tasks())
        self.assertIsNone(adjudicate(data(aborted_run), T0)["near_deadline"])

    def test_no_note_outside_green(self):
        earlier = T0 - timedelta(hours=1)
        before = adjudicate(self.window([350], recent_end=earlier), earlier)
        self.assertIsNotNone(before["near_deadline"])

        doc = self.window([350])
        doc["runs"] += [run(500 + i, pr, T0 - timedelta(minutes=10 * i), minutes=1, result="FAILURE") for i, pr in enumerate([1, 1, 2])]
        degraded = adjudicate(doc, T0, before)
        self.assertEqual((degraded["state"], degraded["condition"]), ("DEGRADED", "setup_deaths"))
        self.assertIsNone(degraded["near_deadline"])
        self.assertFalse(any("close to deadline" in line for line in degraded["evidence"]))

    def test_sub_minute_headroom_renders_at_the_deadline(self):
        # 21570s = 359.5m -> 30s headroom -> renders "at the 360-minute Prow timeout", not "0 min under"
        finished = T0 - timedelta(hours=2)
        started = finished - timedelta(seconds=21570)
        r = run(3004, 604, finished, minutes=359, tasks=full_tasks())
        r["started"] = started.isoformat()
        r["duration_s"] = 21570
        doc = data(r)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIn(
            "close to deadline: slowest run 359 min in the last 24h (at the 360-minute Prow timeout; 1 runs)",
            result["evidence"],
        )

    def test_exact_timeout_without_kills_does_not_claim_killed(self):
        # 21600s = 360m exactly, completed with a verdict (kills = 0)
        finished = T0 - timedelta(hours=2)
        started = finished - timedelta(seconds=21600)
        r = run(3005, 605, finished, minutes=360, tasks=full_tasks())
        r["started"] = started.isoformat()
        r["duration_s"] = 21600
        doc = data(r)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertEqual(result["near_deadline"]["kills"], 0)
        self.assertIn(
            "close to deadline: slowest run 360 min in the last 24h (at the 360-minute Prow timeout; 1 runs)",
            result["evidence"],
        )

    def test_deadline_kill_outage_recovery_does_not_fire_near_deadline(self):
        # Three deadline kills that graded all matrix cases cause an OUTAGE
        outage_runs = [
            kill(3101 + i, 701 + i, T0 - timedelta(hours=3 - i * 0.5), minutes=363, tasks=full_tasks())
            for i in range(3)
        ]
        # Then three distinct-PR green runs finish to recover the gate
        recovery_runs = [
            run(3201 + i, 801 + i, T0 - timedelta(minutes=40 - i * 10), minutes=120, result="SUCCESS", tasks=full_tasks())
            for i in range(3)
        ]
        doc = data(*(outage_runs + recovery_runs))
        # Previous state was OUTAGE
        prev_outage = {
            "state": "OUTAGE",
            "condition": "deadline_kill",
            "since": health.iso(T0 - timedelta(hours=2)),
            "cause": "deadline_kill",
            "failing_cases": [],
        }
        # First tick recovers from OUTAGE to GREEN; near_deadline must NOT fire using the outage's own kills
        result = adjudicate(doc, T0, prev_outage)
        self.assertEqual(result["state"], "GREEN")
        self.assertIsNone(result["near_deadline"])

        # Second tick (30 min later): state is GREEN, prev is result (since = T0).
        # Outage kills remain in the 24h window but finished <= non_green_end (prev.since),
        # so near_deadline remains None over the subsequent 24 hours.
        t1 = T0 + timedelta(minutes=30)
        result1 = adjudicate(doc, t1, result)
        self.assertEqual(result1["state"], "GREEN")
        self.assertIsNone(result1["near_deadline"])

        # Third tick (1h later): a new deadline kill finishes AFTER recovery (finished > non_green_end).
        # This fresh kill while GREEN qualifies and fires near_deadline with kills: 1.
        t2 = T0 + timedelta(hours=1)
        fresh_kill = kill(3301, 901, t2 - timedelta(minutes=5), minutes=363, tasks=full_tasks())
        doc_with_fresh = data(*(outage_runs + recovery_runs + [fresh_kill]))
        result2 = adjudicate(doc_with_fresh, t2, result1)
        self.assertEqual(result2["state"], "GREEN")
        self.assertIsNotNone(result2["near_deadline"])
        self.assertEqual(result2["near_deadline"]["kills"], 1)
        self.assertTrue(result2["near_deadline"]["max_killed"])

    def test_slowest_graded_run_with_separate_deadline_kill_does_not_claim_killed(self):
        # A 360m graded SUCCESS run alongside a 345m deadline kill in the same 24h window.
        # The graded run is slowest (max_s = 21600), so the margin must NOT say "killed at the deadline".
        graded_run = run(3401, 801, T0 - timedelta(hours=2), minutes=360, result="SUCCESS", tasks=full_tasks())
        killed_run = kill(3402, 802, T0 - timedelta(hours=1), minutes=345, tasks=[task("case-0", "ppp")])
        doc = data(graded_run, killed_run)
        result = adjudicate(doc, T0)
        self.assertEqual(result["state"], "GREEN")
        self.assertIsNotNone(result["near_deadline"])
        self.assertEqual(result["near_deadline"]["kills"], 1)
        self.assertFalse(result["near_deadline"]["max_killed"])
        self.assertEqual(result["near_deadline"]["max_s"], 360 * 60)
        self.assertEqual(
            health.near_deadline_margin(result["near_deadline"]),
            "at the 360-minute Prow timeout",
        )
        self.assertEqual(
            health.near_deadline_headroom_text(result["near_deadline"]),
            "at the timeout",
        )
        self.assertIn(
            "close to deadline: slowest run 360 min in the last 24h (at the 360-minute Prow timeout; 2 runs)",
            result["evidence"],
        )
        self.assertEqual(post_health.near_deadline_digest_line(result["near_deadline"]), "slowest run 360 min, at the timeout")


# --------------------------------------------------------------------------- #
# Rule 8: pool pressure
# --------------------------------------------------------------------------- #


def pressure(
    verdict="OK",
    cause=None,
    window_end=T0,
    p50=0.4,
    p95=0.5,
    today_p50=None,
    free=25,
    bad_day="2026-09-06",
    bad_p50=24.1,
    bad_p95=157.3,
    over_threshold=0,
    **over,
):
    """pool-pressure.json in the shape the periodic publishes it.

    Three sets of numbers, deliberately far apart. `p50`/`p95` are the
    seven-day window, which the periodic never judges on and which the note
    must therefore not quote. `bad_p50`/`bad_p95` are the breached day's row,
    which is what it judged and what the note owes the reader. `today_p50` is
    the newest row, which only the digest reads. A test that swaps two of them
    fails on the value.
    """
    breach = verdict == "BREACH"
    days = [
        {
            "day": "2026-09-07",
            "runs": 65,
            "p50_minutes": p50 if today_p50 is None else today_p50,
            "p95_minutes": p95,
            "worst_minutes": 2.5,
            "max_concurrency": 30,
            "breached": False,
            "judged": True,
        }
    ]
    if breach and bad_day:
        # Oldest first, as the periodic writes them: the digest reads days[-1].
        days.insert(
            0,
            {
                "day": bad_day,
                "runs": 12,
                "p50_minutes": bad_p50,
                "p95_minutes": bad_p95,
                "worst_minutes": 175.2,
                "max_concurrency": 30,
                "breached": True,
                "judged": True,
            },
        )
    return {
        "job": "pull-kube-agents-smoke-test",
        "window_start": health.iso(window_end - timedelta(days=7)),
        "window_end": health.iso(window_end),
        "max_concurrency": 30,
        "cause": cause,
        "breached": breach,
        "verdict": verdict,
        "thresholds": {"p50_minutes": 15, "p95_minutes": 45},
        "pool": {"busy": 30 - free, "free": free, "total": 30, "in_transition": 0, "stranded": 0},
        "queue": {"read": True, "waiting": over_threshold, "running": 3, "over_threshold": over_threshold},
        "trend": {
            "runs": 586,
            "p50_minutes": p50,
            "p95_minutes": p95,
            "worst_minutes": 175.2,
            "days": days,
            "breached_days": [bad_day] if breach and bad_day else [],
        },
    } | over


def pooled(doc=None, now=T0, prev=None, posted=None, wall_clock=None, **artifact):
    return health.adjudicate(
        doc or data(),
        now,
        prev,
        health.Roster.fixed(ADMITTED),
        posted=posted,
        wall_clock=wall_clock,
        pool_pressure=pressure(**artifact),
    )


def periodic_reading(job, when, passed=True, build="100", artifact=None):
    reading = {"job": job, "build": build, "finished_at": health.iso(when), "passed": passed, "result": "SUCCESS" if passed else "FAILURE"}
    if artifact is not None:
        reading["artifact"] = artifact
    return reading


class PeriodicNote(unittest.TestCase):
    """The watched Prow periodics ride beside the state as notes, never as a
    state: a failed or overdue run is evidence and a `periodics` entry."""

    DAILY = "ci-kube-agents-fleet-reconcile-daily"
    SWEEP = "ci-kube-agents-pull-sweep"

    def judge(self, readings, prev=None, now=T0):
        return health.adjudicate(data(), now, prev, health.Roster.fixed(ADMITTED), periodics_readings=readings)

    def test_a_failed_reconcile_is_a_note_with_its_projects_and_the_state_stays_green(self):
        artifact = {"dry_run": True, "outcomes": {"kube-agents-evals-3": {"outcome": "refused", "detail": "delete google_container_cluster.seeded_b"}}}
        result = self.judge({self.DAILY: periodic_reading(self.DAILY, T0 - timedelta(hours=1), passed=False, artifact=artifact)})
        self.assertEqual(result["state"], "GREEN", "a failed periodic is a note, not a state")
        note = result["periodics"][self.DAILY]
        self.assertEqual((note["verdict"], note["build"], note["since"], note["dry_run"]), ("FAILED", "100", health.iso(T0), True))
        self.assertEqual(note["detail"], ["kube-agents-evals-3: refused (delete google_container_cluster.seeded_b); next: a code change, or an entry in bench/tf/fleet/reconcile-allow.json"])
        self.assertEqual(result["periodics_read"], [self.DAILY])
        self.assertTrue(any("seeded-fleet reconcile (daily): build 100 failed" in line for line in result["evidence"]), result["evidence"])
        # The episode's start carries through the previous health.json.
        again = self.judge({self.DAILY: periodic_reading(self.DAILY, T0 - timedelta(hours=1), passed=False, build="100")}, prev=result, now=T0 + timedelta(hours=1))
        self.assertEqual(again["periodics"][self.DAILY]["since"], health.iso(T0))

    def test_a_clean_fresh_pool_writes_no_note_and_names_what_it_read(self):
        result = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 - timedelta(minutes=10)), self.DAILY: periodic_reading(self.DAILY, T0 - timedelta(hours=20))})
        self.assertEqual(result["periodics"], {})
        self.assertEqual(result["periodics_read"], [self.DAILY, self.SWEEP])
        self.assertFalse(any("reconcile" in line or "sweep" in line for line in result["evidence"]))
        # What each read job's latest build did, for the recovery message.
        self.assertEqual(sorted(result["periodics_runs"]), [self.DAILY, self.SWEEP])
        self.assertEqual(result["periodics_streaks"][self.SWEEP], {"build": "100", "projects": {}, "runs": 0})

        self.assertEqual(result["periodics_runs"][self.SWEEP]["passed"], True)
        self.assertIsNone(result["periodics_runs"][self.SWEEP]["summary"], "no report, no summary")

    def test_the_sweeps_single_failed_build_is_no_note_and_its_streak_carries(self):
        fail = {"projects": 1, "closed": 0, "failed": 1, "left_for_next_run": 0, "outcomes": {"kube-agents-evals-3": {"error": "HTTP 401 Unauthorized"}}}
        # A previous health.json without counts yet (the first tick after the
        # counts ship); a tick with none at all is the test below.
        first = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 - timedelta(minutes=5), passed=False, build="100", artifact=fail)}, prev={})
        self.assertEqual(first["periodics"], {}, "one failed sweep run is not news")
        self.assertEqual(first["periodics_streaks"][self.SWEEP], {"build": "100", "projects": {"kube-agents-evals-3": 1}, "runs": 1})
        second = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 + timedelta(minutes=5), passed=False, build="101", artifact=fail)}, prev=first, now=T0 + timedelta(minutes=15))
        self.assertIn(self.SWEEP, second["periodics"], "two in a row is")
        self.assertEqual(second["periodics_streaks"][self.SWEEP]["runs"], 2)
        third = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 + timedelta(minutes=20), passed=True, build="102")}, prev=second, now=T0 + timedelta(minutes=30))
        self.assertEqual(third["periodics_streaks"][self.SWEEP], {"build": "102", "projects": {}, "runs": 0}, "a clean build clears every count")
        self.assertEqual(third["periodics"], {})

    def test_a_tick_without_the_previous_health_json_does_not_hide_a_failing_sweep(self):
        # The counts live in the previous health.json; without it they start
        # over, so on that tick the thresholds are off and a failed build is a
        # note (the poster keys on the verdict and does not re-announce).
        fail = {"projects": 1, "closed": 0, "failed": 1, "left_for_next_run": 0, "outcomes": {"kube-agents-evals-3": {"error": "HTTP 401 Unauthorized"}}}
        blind = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 - timedelta(minutes=5), passed=False, build="100", artifact=fail)}, prev=None)
        self.assertIn(self.SWEEP, blind["periodics"])
        self.assertEqual(blind["periodics_streaks"][self.SWEEP]["runs"], 1)

    def test_an_overdue_job_is_stale_and_no_readings_is_no_note(self):
        stale = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 - timedelta(hours=3))})
        self.assertEqual(stale["periodics"][self.SWEEP]["verdict"], "STALE")
        blind = self.judge(None)
        self.assertEqual((blind["periodics"], blind["periodics_read"]), ({}, []))

    def test_an_episodes_start_survives_a_blind_tick_and_ends_on_a_clean_reading(self):
        failing = {self.DAILY: periodic_reading(self.DAILY, T0 - timedelta(hours=1), passed=False)}
        first = self.judge(failing)
        self.assertEqual(first["periodics_since"], {self.DAILY: health.iso(T0)})
        blind = self.judge(None, prev=first, now=T0 + timedelta(hours=1))
        self.assertEqual((blind["periodics"], blind["periodics_since"]), ({}, {self.DAILY: health.iso(T0)}))
        again = self.judge(failing, prev=blind, now=T0 + timedelta(hours=2))
        self.assertEqual(again["periodics"][self.DAILY]["since"], health.iso(T0), "the start is not the blind tick's end")
        clean = self.judge({self.DAILY: periodic_reading(self.DAILY, T0 + timedelta(hours=2))}, prev=again, now=T0 + timedelta(hours=3))
        self.assertEqual((clean["periodics"], clean["periodics_since"]), ({}, {}))
        # Blind to one job, not another: the unread job's start survives.
        partial = self.judge({self.SWEEP: periodic_reading(self.SWEEP, T0 + timedelta(hours=1))}, prev=first, now=T0 + timedelta(hours=1))
        self.assertEqual(partial["periodics_since"], {self.DAILY: health.iso(T0)})
        self.assertEqual(partial["periodics_read"], [self.SWEEP])
        # A job no longer watched leaves the carry.
        retired = dict(first, periodics_since={**first["periodics_since"], "ci-kube-agents-retired": health.iso(T0)})
        self.assertEqual(self.judge(None, prev=retired, now=T0 + timedelta(hours=1))["periodics_since"], {self.DAILY: health.iso(T0)})

    def test_staleness_is_measured_on_the_wall_clock_not_the_data_horizon(self):
        # A stalled archive freezes data.json's generated_at with the jobs; the
        # dead-man's switch has to read the time it is.
        reading = {self.DAILY: periodic_reading(self.DAILY, T0 - timedelta(days=9))}
        frozen = health.adjudicate(data(), T0 - timedelta(days=8), None, health.Roster.fixed(ADMITTED), periodics_readings=reading)
        self.assertEqual(frozen["periodics"], {}, "on the data's own horizon the run is a day old")
        live = health.adjudicate(data(), T0 - timedelta(days=8), None, health.Roster.fixed(ADMITTED), wall_clock=T0, periodics_readings=reading)
        self.assertEqual(live["periodics"][self.DAILY]["verdict"], "STALE")


class PoolNote(unittest.TestCase):
    def test_the_cap_messages_worst_wait_is_the_breached_days_not_the_windows(self):
        # A single long wait on a quiet day moves no percentile and breaches
        # nothing; the note quotes the longest wait among the days that did.
        artifact = pressure(verdict="BREACH", cause="CONCURRENCY_CAP", free=4)
        artifact["trend"]["worst_minutes"] = 300.0
        note = health.pool_note(artifact, T0, None)
        self.assertEqual((note["worst_s"], note["breached_days"]), (int(175.2 * 60), ["2026-09-06"]))
        # Another job's output: a day row whose worst is not a number neither
        # wins nor blocks the fallback to the window's.
        bad = pressure(verdict="BREACH", cause="CONCURRENCY_CAP", free=4)
        bad["trend"]["worst_minutes"] = 300.0
        for row in bad["trend"]["days"]:
            if row.get("breached"):
                row["worst_minutes"] = True
        self.assertEqual(health.pool_note(bad, T0, None)["worst_s"], 300 * 60)
        # A `breached_days` that is not a list is no days, not a crashed tick
        # and not a day per character.
        for wrong in (True, 1, "2026-09-06", {"2026-09-06": 1}):
            with self.subTest(breached_days=wrong):
                bad["trend"]["breached_days"] = wrong
                self.assertEqual(health.pool_note(bad, T0, None)["breached_days"], [])

    def test_a_breach_quotes_the_day_it_breached_on_not_the_window(self):
        # The #1069 incident's shape. The seven-day window keeps its quiet
        # default of 0.4/0.5 min throughout: the periodic breaches on a day's
        # row or on the live queue and never on the aggregate, so a note built
        # from the aggregate would print "24s against a 15 min limit" under
        # "the pool is full, buy another project".
        result = pooled(verdict="BREACH", cause="CAPACITY", free=0)
        self.assertEqual(result["state"], "GREEN", "a backed-up pool is a note, not a state")
        self.assertEqual(
            result["pool"],
            {
                "since": health.iso(T0),
                "verdict": "BREACH",
                "measured_at": health.iso(T0),
                "breach_seen": True,
                "day": "2026-09-06",
                "window_hours": None,
                "p50_s": 1446,
                "p95_s": 9438,
                "waiting_longest_s": 0,
                "waiting_now": False,
                "waiting_since": None,
                "over_threshold": 0,
                "threshold_p50_s": 900,
                "threshold_p95_s": 2700,
                "free": 0,
                "total": 30,
                "lease_failures": None,
                "lease_failures_hours": None,
                "no_build_id": None,
                "cause": "CAPACITY",
                "max_concurrency": 30,
                # The cap message's facts: the breached day, its longest wait,
                # and how many are queued now (the fixture's queue.waiting).
                "breached_days": ["2026-09-06"],
                "worst_s": int(175.2 * 60),
                "waiting": 0,
            },
        )
        self.assertIn(
            "backed-up pool: worst day 2026-09-06 median 24 min against 15 min, p95 157 min against 45;"
            " 0 of 30 projects free",
            result["evidence"],
        )

    def test_refused_acquires_are_the_breach_evidence_and_the_holds_are_counted(self):
        # The periodic's third trigger: runs asked Boskos for a project and
        # got none, on an afternoon too thin to judge and with nothing queued
        # -- every run that would have waited died at the acquire instead.
        recent = {"hours": 3, "runs": 1, "lease_failures": 2, "judged": False,
                  "p50_minutes": None, "p95_minutes": None, "worst_minutes": None}
        result = pooled(verdict="BREACH", cause="CAPACITY", free=0, bad_day=None,
                        recent=recent, no_build_id={"hangdng-rebuild": 2})
        note = result["pool"]
        self.assertEqual((note["lease_failures"], note["lease_failures_hours"]), (2, 3))
        self.assertEqual(note["no_build_id"], 2)
        self.assertIsNone(note["p50_s"])
        self.assertEqual(
            health.pool_measurement(note), "2 runs refused a project in the last 3h"
        )
        self.assertIn(
            "backed-up pool: 2 runs refused a project in the last 3h;"
            " 0 of 30 projects free, 2 leased with no build ID in the owner",
            result["evidence"],
        )

    def test_a_note_from_an_older_artifact_has_no_refusals_or_holds_rather_than_a_crash(self):
        note = pooled(verdict="BREACH", cause="CAPACITY", free=0)["pool"]
        self.assertIsNone(note["lease_failures"])
        self.assertIsNone(note["no_build_id"])
        self.assertNotIn("no build ID", health.pool_evidence(note))

    def test_the_recent_stretch_beats_the_worst_day_when_the_periodic_judged_it(self):
        # The verdict lasts a week, so Monday's row is still the worst day on
        # Thursday. Quoting it dates the evidence to a queue that has drained.
        recent = {"hours": 3, "runs": 31, "judged": True, "p50_minutes": 18.0,
                  "p95_minutes": 52.0, "worst_minutes": 61.0}
        note = pooled(verdict="BREACH", cause="CAPACITY", free=0, recent=recent)["pool"]
        self.assertEqual(note["window_hours"], 3)
        self.assertIsNone(note["day"], "one label, so the messages need no tie-break")
        self.assertEqual(note["p50_s"], 1080)
        self.assertEqual(note["p95_s"], 3120)
        self.assertEqual(
            health.pool_measurement(note),
            "last 3h median 18 min against 15 min, p95 52 min against 45",
        )

    def test_the_worst_day_stands_in_when_the_recent_stretch_is_too_thin_to_judge(self):
        # A quiet Sunday holds fewer runs than the periodic will judge on, and
        # it withholds the percentiles rather than quoting a handful.
        recent = {"hours": 3, "runs": 2, "judged": False, "p50_minutes": None,
                  "p95_minutes": None, "worst_minutes": None}
        note = pooled(verdict="BREACH", cause="CAPACITY", free=0, recent=recent)["pool"]
        self.assertIsNone(note["window_hours"])
        self.assertEqual(note["day"], "2026-09-06")
        self.assertEqual(note["p50_s"], 1446)

    def test_a_recent_stretch_inside_both_limits_is_not_the_breach_evidence(self):
        # Monday's row holds the verdict all week; by Thursday afternoon the
        # last three hours are busy and fine. Quoting them would print "median
        # wait 24s against a 15 min limit" under "queue backed up".
        recent = {"hours": 3, "runs": 31, "judged": True, "p50_minutes": 0.4,
                  "p95_minutes": 0.5, "worst_minutes": 1.0}
        note = pooled(verdict="BREACH", cause="CAPACITY", free=0, recent=recent)["pool"]
        self.assertIsNone(note["window_hours"])
        self.assertEqual(note["day"], "2026-09-06")
        self.assertEqual(note["p50_s"], 1446)

    def test_a_recent_stretch_over_p95_alone_is_still_the_breach_evidence(self):
        # Either half, as a day's row breaches: a compliant median under a p95
        # that is double the limit is a queue, not a quiet stretch.
        recent = {"hours": 3, "runs": 31, "judged": True, "p50_minutes": 2.0,
                  "p95_minutes": 90.0, "worst_minutes": 120.0}
        note = pooled(verdict="BREACH", cause="CAPACITY", free=0, recent=recent)["pool"]
        self.assertEqual(note["window_hours"], 3)
        self.assertEqual(note["p95_s"], 5400)

    def test_a_live_breach_with_nothing_over_a_limit_carries_no_numbers(self):
        # Runs queued past p95 right now are not in the sweep, so a live breach
        # can have no breached day and a fine recent stretch. A span over no
        # numbers reads "median wait ?"; pool_span returns None instead.
        recent = {"hours": 3, "runs": 31, "judged": True, "p50_minutes": 0.4,
                  "p95_minutes": 0.5, "worst_minutes": 1.0}
        note = pooled(verdict="BREACH", cause="CONTROL_PLANE", free=25,
                      over_threshold=4, bad_day=None, recent=recent)["pool"]
        self.assertIsNone(note["window_hours"])
        self.assertIsNone(note["day"])
        self.assertIsNone(health.pool_span(note))
        self.assertEqual(health.pool_measurement(note), "4 runs waiting now past 45 min")

    def test_a_breach_after_a_monitoring_stretch_is_dated_from_the_breach(self):
        # The periodic dies Monday and comes back Wednesday reporting a queue.
        # Carrying Monday's start would put "runs are waiting to start since
        # Monday" on the lede over two days nobody measured.
        dead = T0 - timedelta(hours=4)
        stale = pooled(verdict="BREACH", cause="CAPACITY", window_end=dead)
        self.assertEqual(stale["pool"]["verdict"], "STALE")
        self.assertFalse(stale["pool"]["breach_seen"])
        back = T0 + timedelta(days=2)
        note = pooled(now=back, prev=stale, verdict="BREACH", cause="CAPACITY", window_end=back)["pool"]
        self.assertEqual(note["since"], health.iso(back), "dated from the first reading that saw it")
        self.assertTrue(note["breach_seen"])

    def test_a_breach_that_goes_stale_and_returns_keeps_its_real_start(self):
        # The other direction, and why breach_seen exists rather than a plain
        # verdict comparison: that start was measured.
        first = pooled(verdict="BREACH", cause="CAPACITY")
        blind_at = T0 + timedelta(hours=1)
        stale = pooled(now=blind_at, prev=first, verdict="BREACH", cause="CAPACITY", window_end=blind_at - timedelta(hours=4))
        self.assertEqual(stale["pool"]["verdict"], "STALE")
        back = blind_at + timedelta(hours=1)
        note = pooled(now=back, prev=stale, verdict="BREACH", cause="CAPACITY", window_end=back)["pool"]
        self.assertEqual(note["since"], health.iso(T0), "one episode, and it breached at the start")

    def test_a_blind_tick_does_not_forget_that_the_episode_never_breached(self):
        # The same question across a tick that read no artifact. metrics
        # carries it beside the start, or the breach would date itself from
        # the monitoring stretch again.
        dead = T0 - timedelta(hours=4)
        stale = pooled(verdict="BREACH", cause="CAPACITY", window_end=dead)
        blind_at = T0 + timedelta(minutes=15)
        blind = health.adjudicate(data(), blind_at, stale, health.Roster.fixed(ADMITTED))
        self.assertIsNone(blind["pool"])
        self.assertFalse(blind["metrics"]["pool_breach_seen"])
        back = blind_at + timedelta(minutes=15)
        note = pooled(now=back, prev=blind, verdict="BREACH", cause="CAPACITY", window_end=back)["pool"]
        self.assertEqual(note["since"], health.iso(back))

    def test_the_longest_live_wait_separates_an_unread_queue_from_an_empty_one(self):
        # The gate posts on an unread queue and withholds on an empty one, so
        # None and 0 cannot collapse into each other.
        artifact = pressure(verdict="BREACH", cause="CAPACITY")
        artifact["queue"]["waiting_runs"] = [{"minutes": 3.0, "pull": 1}, {"minutes": 31.5, "pull": 2}]
        self.assertEqual(health.pool_note(artifact, T0, None)["waiting_longest_s"], 1890)
        artifact["queue"]["waiting_runs"] = []
        self.assertEqual(health.pool_note(artifact, T0, None)["waiting_longest_s"], 0)
        artifact["queue"]["read"] = False
        self.assertIsNone(health.pool_note(artifact, T0, None)["waiting_longest_s"])

    def test_whether_the_queue_is_a_backlog_is_judged_once_for_every_reader(self):
        # The alert, the digest line and the Brief sentence all ask it, so the
        # answer is derived here rather than three times. The bar is the p50
        # limit, and it is strict: a wait exactly at the limit is not over it.
        artifact = pressure(verdict="BREACH", cause="CAPACITY")
        limit = artifact["thresholds"]["p50_minutes"]
        for name, minutes, expected in (("over", limit + 0.5, True), ("at", limit, False), ("under", limit - 0.5, False)):
            with self.subTest(name):
                artifact["queue"]["waiting_runs"] = [{"minutes": minutes, "pull": 1}]
                self.assertIs(health.pool_note(artifact, T0, None)["waiting_now"], expected)
        # Two ways to have no answer, and neither may read as "nothing is
        # waiting": the readers say less on None instead of claiming it cleared.
        artifact["queue"]["read"] = False
        self.assertIsNone(health.pool_note(artifact, T0, None)["waiting_now"])
        artifact["queue"]["read"] = True
        artifact["queue"]["waiting_runs"] = [{"minutes": limit + 99, "pull": 1}]
        artifact["thresholds"].pop("p50_minutes")
        self.assertIsNone(health.pool_note(artifact, T0, None)["waiting_now"])

    def test_a_backlog_is_dated_from_the_oldest_run_in_it(self):
        # The episode's `since` spans the verdict, which lasts a week, so under
        # a Thursday jam it can read Monday -- three days the queue was not
        # measured waiting. The oldest queued run dates the jam itself.
        artifact = pressure(verdict="BREACH", cause="CAPACITY")
        artifact["queue"]["waiting_runs"] = [{"minutes": 40, "pull": 1}, {"minutes": 9, "pull": 2}]
        note = health.pool_note(artifact, T0, None)
        measured = health.parse_iso(note["measured_at"])
        self.assertEqual(health.parse_iso(note["waiting_since"]), measured - timedelta(minutes=40))
        # The waits are measured against the moment Deck was read, which on a
        # live run comes after the sweep that window_end was fixed before; the
        # queue block says when, and the backlog is dated from that clock, or
        # it would read as starting before its oldest run was created.
        artifact["queue"]["read_at"] = health.iso(measured + timedelta(minutes=3))
        later = health.pool_note(artifact, T0, None)
        self.assertEqual(health.parse_iso(later["waiting_since"]), measured + timedelta(minutes=3) - timedelta(minutes=40))
        # Nothing to date: no backlog, and no reading of the queue at all.
        artifact["queue"]["waiting_runs"] = [{"minutes": 9, "pull": 2}]
        self.assertIsNone(health.pool_note(artifact, T0, None)["waiting_since"])
        artifact["queue"]["read"] = False
        self.assertIsNone(health.pool_note(artifact, T0, None)["waiting_since"])

    def test_a_malformed_waiting_queue_costs_the_figure_not_the_tick(self):
        # Same filter as the rest of the artifact reader: the adjudicate step
        # is not continue-on-error.
        shapes = (
            ("a dict", {"minutes": 9}),
            ("a string in the list", ["9"]),
            ("a figure infinite", [{"minutes": INF}]),
            # Finite, so _as_seconds returns it, and larger than a date can be
            # moved back by: without the cap it dates the backlog and raises.
            ("a figure past any real wait", [{"minutes": 2e9}]),
        )
        for name, runs in shapes:
            with self.subTest(name):
                artifact = pressure(verdict="BREACH", cause="CAPACITY")
                artifact["queue"]["waiting_runs"] = runs
                self.assertEqual(health.pool_note(artifact, T0, None)["waiting_longest_s"], 0)
        # And it costs only its own run: the jam beside it is still measured.
        artifact = pressure(verdict="BREACH", cause="CAPACITY")
        artifact["queue"]["waiting_runs"] = [{"minutes": 2e9}, {"minutes": 40}]
        self.assertEqual(health.pool_note(artifact, T0, None)["waiting_longest_s"], 2400)

    def test_the_digest_wait_is_withheld_on_a_day_the_producer_would_not_judge(self):
        # At 13:00 UTC the newest row holds only the overnight runs. One slow
        # run would otherwise be the morning's "typical wait" and the evidence
        # the queue had cleared.
        artifact = pressure(verdict="OK", today_p50=40.0)
        artifact["trend"]["days"][-1] |= {"runs": 1, "judged": False}
        self.assertIsNone(health.pool_wait_p50_s(artifact, T0))
        artifact["trend"]["days"][-1]["judged"] = True
        self.assertEqual(health.pool_wait_p50_s(artifact, T0), 2400)

    def test_the_digest_wait_is_withheld_when_the_producer_could_not_measure(self):
        # The producer reports the days that did read under an UNMEASURED
        # verdict; the headline must not print a typical wait above the note
        # that says the wait is unknown.
        artifact = pressure(verdict="UNMEASURED", today_p50=40.0)
        self.assertTrue(artifact["trend"]["days"][-1]["judged"])
        self.assertIsNone(health.pool_wait_p50_s(artifact, T0))

    def test_a_quiet_night_falls_back_to_the_last_day_the_producer_judged(self):
        # A night with no runs at all already prints yesterday's median, because
        # the producer emits no row for an empty day. Three overnight runs must
        # not say less than none: the floor above withholds the unjudged row,
        # not the figure, and this is the headline that teaches normal.
        artifact = pressure(verdict="OK")
        artifact["trend"]["days"].append(
            {"day": "2026-09-08", "runs": 3, "p50_minutes": 90.0, "p95_minutes": 95.0, "judged": False})
        self.assertEqual(health.pool_wait_p50_s(artifact, T0), 24)
        # Bounded by the same two days: reaching back past them would print
        # Friday's median under a Monday heading, which is what POOL_DIGEST_DAYS
        # was added to stop.
        artifact["trend"]["days"][0]["day"] = "2026-09-06"
        self.assertIsNone(health.pool_wait_p50_s(artifact, T0))

    def test_the_worst_breached_day_wins_even_when_it_breached_on_p95_alone(self):
        # Excess over either limit, so a day that went over on p95 only is
        # still picked ahead of a quieter day that went over on p50.
        artifact = pressure(verdict="BREACH", cause="CAPACITY", bad_p50=16.0, bad_p95=46.0)
        artifact["trend"]["days"].insert(
            1,
            {"day": "2026-09-06b", "runs": 9, "p50_minutes": 2.0, "p95_minutes": 300.0,
             "worst_minutes": 301.0, "max_concurrency": 30, "breached": True, "judged": True},
        )
        note = health.pool_note(artifact, T0, None)
        self.assertEqual(note["day"], "2026-09-06b")
        self.assertEqual(note["p50_s"], 120, "the day's own median, low though it is")
        self.assertEqual(note["p95_s"], 18000)

    def test_a_breach_with_no_bad_day_quotes_the_runs_queued_right_now(self):
        # pool_pressure.py breaches on `breached_days or live_breach or
        # recent_failed`, so one run stuck past p95 breaches a week that has
        # no bad day in it at all.
        result = pooled(verdict="BREACH", cause="CAPACITY", free=0, bad_day=None, over_threshold=3)
        note = result["pool"]
        self.assertIsNone(note["day"])
        self.assertIsNone(note["p50_s"], "no day breached, so there is no day's median to quote")
        self.assertEqual(note["over_threshold"], 3)
        self.assertIn(
            "backed-up pool: 3 runs waiting now past 45 min; 0 of 30 projects free",
            result["evidence"],
        )

    def test_a_breach_that_could_not_count_the_pool_says_the_wait_and_stops(self):
        # pool_pressure.cause() returns UNKNOWN exactly when the occupancy read
        # failed, and writes free/total as null in the same breath -- so this is
        # every UNKNOWN breach, not a corner of one.
        unread = {"read": False, "error": "boskos: connection refused",
                  "busy": None, "free": None, "total": None, "in_transition": None, "stranded": None}
        result = pooled(verdict="BREACH", cause="UNKNOWN", pool=unread)
        line = next(one for one in result["evidence"] if one.startswith("backed-up pool"))
        self.assertNotIn("None", line)
        self.assertEqual(
            "backed-up pool: worst day 2026-09-06 median 24 min against 15 min, p95 157 min against 45",
            line,
        )

    def test_a_breach_on_both_counts_reports_both(self):
        note = pooled(verdict="BREACH", cause="CAPACITY", over_threshold=1)["pool"]
        self.assertEqual(
            health.pool_measurement(note),
            "worst day 2026-09-06 median 24 min against 15 min, p95 157 min against 45;"
            " 1 run waiting now past 45 min",
        )

    def test_a_fresh_pass_and_a_missing_artifact_are_both_silent(self):
        self.assertIsNone(pooled(verdict="OK")["pool"])
        bare = health.adjudicate(data(), T0, None, health.Roster.fixed(ADMITTED))
        self.assertIsNone(bare["pool"])
        self.assertIsNone(bare["metrics"]["queue_wait_p50_s"])
        self.assertFalse(any(line.startswith("backed-up pool") for line in bare["evidence"]), bare["evidence"])

    def test_the_read_flag_separates_a_healthy_pool_from_a_missing_artifact(self):
        # Both leave `pool` null, and a stale artifact leaves the digest
        # number null too; only this bit says the fetch worked.
        self.assertTrue(pooled(verdict="OK")["metrics"]["queue_wait_read"])
        self.assertTrue(pooled(verdict="OK", window_end=T0 - timedelta(hours=4))["metrics"]["queue_wait_read"])
        bare = health.adjudicate(data(), T0, None, health.Roster.fixed(ADMITTED))
        self.assertFalse(bare["metrics"]["queue_wait_read"])

    def test_the_workflow_sentinel_reads_as_stale_with_nothing_to_quote(self):
        # What ci-health.yml substitutes when the copy or the parse fails. It
        # is a dict, so it counts as a reading, but it has no window_end --
        # the same STALE the dead-man's switch gives, minus a last reading.
        sentinel = {"note": "build 2099957253191766016 published no usable pool-pressure.json"}
        result = health.adjudicate(data(), T0, None, health.Roster.fixed(ADMITTED), pool_pressure=sentinel)
        self.assertEqual(
            result["pool"],
            {"since": health.iso(T0), "verdict": "STALE", "breach_seen": False, "measured_at": None},
        )
        self.assertTrue(result["metrics"]["queue_wait_read"], "the fetch worked; the periodic did not")
        self.assertIsNone(result["metrics"]["queue_wait_p50_s"])

    def test_a_section_of_the_wrong_type_costs_the_figure_not_the_tick(self):
        # Another job writes this file and nothing validates it on the way in.
        # The step that calls adjudicate has no continue-on-error, so a raise
        # here stops the dashboard and the bot every 15 minutes.
        window = health.iso(T0)
        for name, artifact in (
            ("trend a list", {"trend": []}),
            ("days a dict", {"trend": {"days": {"friday": 1}}}),
            ("days a string", {"trend": {"days": "none"}}),
            ("pool a string", {"pool": "full"}),
            ("queue a list", {"queue": []}),
            ("thresholds a list", {"thresholds": []}),
            (
                "a threshold as a string",
                {
                    "thresholds": {"p50_minutes": "15", "p95_minutes": "45"},
                    "trend": {"days": [{"day": "2026-09-06", "breached": True, "p50_minutes": 22.0}]},
                },
            ),
            (
                "a day's minutes as a string",
                {
                    "thresholds": {"p50_minutes": 15, "p95_minutes": 45},
                    "trend": {"days": [{"day": "2026-09-06", "breached": True, "p50_minutes": "22"}]},
                },
            ),
            # Rows dated to T0 and judged so the digest figure is really read:
            # a row two days back leaves before _as_seconds on
            # POOL_DIGEST_DAYS, and an unjudged one before the sample floor.
            *(
                (
                    f"a day's minutes {name}",
                    {
                        "thresholds": {"p50_minutes": 15, "p95_minutes": 45},
                        "trend": {"days": [{"day": "2026-09-08", "breached": True, "judged": True, "p50_minutes": value}]},
                    },
                )
                for name, value in (
                    ("infinite", INF),
                    ("NaN", NAN),
                    ("a bool", True),
                    ("overflowing on the way to seconds", OVERFLOWS),
                    ("an integer too large to be a float", HUGE_INT),
                )
            ),
            (
                "a threshold infinite",
                {
                    "thresholds": {"p50_minutes": INF, "p95_minutes": 45},
                    "trend": {"days": [{"day": "2026-09-06", "breached": True, "p50_minutes": 22.0}]},
                },
            ),
        ):
            with self.subTest(name):
                bad = {"window_end": window, "verdict": "BREACH"} | artifact
                self.assertEqual(health.pool_note(bad, T0, None)["verdict"], "BREACH")
                self.assertIsNone(health.pool_wait_p50_s(bad, T0))

    def test_an_episode_keeps_its_start_and_a_new_one_gets_a_new_start(self):
        first = pooled(verdict="BREACH", cause="CAPACITY")
        later = T0 + timedelta(hours=2)
        held = pooled(now=later, prev=first, verdict="BREACH", cause="CAPACITY", bad_p50=20.0, window_end=later)
        self.assertEqual(held["pool"]["since"], health.iso(T0))
        self.assertEqual(held["pool"]["p50_s"], 1200, "the numbers are this tick's")
        cleared = pooled(now=later, prev=held, verdict="OK", window_end=later)
        self.assertIsNone(cleared["pool"])
        again = T0 + timedelta(hours=5)
        self.assertEqual(
            pooled(now=again, prev=cleared, verdict="BREACH", cause="CAPACITY", window_end=again)["pool"]["since"],
            health.iso(again),
        )

    def test_a_blind_tick_does_not_restart_the_episode(self):
        # The in-flight skip makes a missing artifact an hourly event, so a
        # start carried only through the previous note would reset about every
        # hour. health.json holds it in metrics.pool_since across those ticks.
        first = pooled(verdict="BREACH", cause="CAPACITY")
        blind_at = T0 + timedelta(minutes=15)
        blind = health.adjudicate(data(), blind_at, first, health.Roster.fixed(ADMITTED))
        self.assertIsNone(blind["pool"], "no artifact is no note")
        self.assertEqual(blind["metrics"]["pool_since"], health.iso(T0), "the start outlives the note")
        back = blind_at + timedelta(minutes=15)
        carried = pooled(now=back, prev=blind, verdict="BREACH", cause="CAPACITY", window_end=back)
        self.assertEqual(carried["pool"]["since"], health.iso(T0), "one episode, not two")

    def test_a_read_tick_with_no_note_ends_the_episode_for_good(self):
        # The counterpart: an episode that really ended must not come back,
        # however many blind ticks follow it.
        first = pooled(verdict="BREACH", cause="CAPACITY")
        over_at = T0 + timedelta(hours=1)
        over = pooled(now=over_at, prev=first, verdict="OK", window_end=over_at)
        self.assertIsNone(over["pool"])
        self.assertIsNone(over["metrics"]["pool_since"], "a reading with no note is the episode over")
        blind_at = over_at + timedelta(minutes=15)
        blind = health.adjudicate(data(), blind_at, over, health.Roster.fixed(ADMITTED))
        self.assertIsNone(blind["metrics"]["pool_since"], "a blind tick holds nothing when nothing is open")
        again = T0 + timedelta(days=2)
        fresh = pooled(now=again, prev=blind, verdict="BREACH", cause="CAPACITY", window_end=again)
        self.assertEqual(fresh["pool"]["since"], health.iso(again), "a new episode, dated from itself")

    def test_a_previous_document_with_no_metrics_does_not_stop_the_tick(self):
        # load_json checks that health.json is a dict and nothing more, and
        # the adjudicate step is not continue-on-error: a null field here
        # stops the dashboard and the bot every 15 minutes.
        note = pooled(prev={"metrics": None}, verdict="BREACH", cause="CAPACITY")["pool"]
        self.assertEqual(note["since"], health.iso(T0))

    def test_an_artifact_that_stopped_moving_carries_no_numbers(self):
        # latest-build.txt keeps resolving after the periodic dies, so a stale
        # window_end is the only signal that the numbers stopped.
        measured = T0 - timedelta(hours=4)
        note = pooled(verdict="BREACH", cause="CAPACITY", window_end=measured)["pool"]
        self.assertEqual(note, {"since": health.iso(T0), "verdict": "STALE", "breach_seen": False, "measured_at": health.iso(measured)})
        self.assertIn(
            f"queue wait unmeasured: last reading {health.iso(measured)};"
            " the hourly pool-pressure job has missed the last few",
            pooled(verdict="BREACH", cause="CAPACITY", window_end=measured)["evidence"],
        )
        # Two missed hourly runs plus the job's own timeout: still fresh at 3h.
        self.assertEqual(pooled(verdict="BREACH", cause="CAPACITY", window_end=T0 - timedelta(hours=3))["pool"]["verdict"], "BREACH")

    def test_the_artifact_ages_against_the_wall_clock_not_the_data_horizon(self):
        # The branch every production tick takes: main() passes a wall clock
        # unless --now. One Prow stall freezes data.json's horizon and the
        # artifact together, so ageing against `now` never fires the switch.
        stalled = pooled(verdict="BREACH", cause="CAPACITY", window_end=T0, wall_clock=T0 + timedelta(hours=4))
        self.assertEqual(stalled["pool"]["verdict"], "STALE")
        self.assertIsNone(stalled["metrics"]["queue_wait_p50_s"])

    def test_a_stale_artifact_also_drops_the_digest_number(self):
        self.assertIsNone(pooled(verdict="OK", window_end=T0 - timedelta(hours=4))["metrics"]["queue_wait_p50_s"])

    def test_unmeasured_is_a_note_even_though_nothing_breached(self):
        result = pooled(verdict="UNMEASURED")
        self.assertEqual(result["pool"]["verdict"], "UNMEASURED")
        self.assertIn("pool pressure: the hourly check ran but could not read how long recent runs waited", result["evidence"])

    def test_the_digest_wait_is_todays_median_not_the_seven_day_one(self):
        # "last 24h" in the headline: the seven-day median under it would be a
        # different window's number wearing the same label.
        result = pooled(verdict="OK", p50=9.0, today_p50=0.4)
        self.assertEqual(result["metrics"]["queue_wait_p50_s"], 24)

    def test_the_note_rides_beside_an_incident_unlike_the_slow_one(self):
        # Three setup deaths on two pull requests make the state DEGRADED
        # (rule 3). Rule 7 is suppressed there; rule 8 is not -- a different
        # job measuring different data cannot be this incident's own symptom.
        doc = data(*(run(300 + i, pr, T0 - timedelta(minutes=10 * i), minutes=1, result="FAILURE") for i, pr in enumerate([1, 1, 2])))
        result = pooled(doc=doc, verdict="BREACH", cause="CAPACITY", p50=24.1)
        self.assertEqual(result["state"], "DEGRADED")
        self.assertIsNotNone(result["pool"])

    def test_a_sub_minute_wait_reads_in_seconds(self):
        self.assertEqual(health.wait_text(24), "24s")
        self.assertEqual(health.wait_text(1320), "22 min")
        self.assertEqual(health.wait_text(None), "?")


class Advice(unittest.TestCase):
    def test_outage_advice_cites_the_tracking_issue_from_case_notes(self):
        notes = {"case-09": {"issues": ["#998", "#1171"]}}
        text = health.advice_for("OUTAGE", "shared_break", ["case-09"], None, notes)
        self.assertEqual(text, "Don't retest yet; the failing cases share a cause. Tracking: #998, #1171")
        text = health.advice_for("OUTAGE", "shared_break", ["unknown-case"], None, notes)
        self.assertTrue(text.endswith("Tracking: no issue filed yet — file one with the presubmit-gate label"))

    def test_the_posters_tracking_issue_rides_in_health_json_until_green(self):
        doc = data(*(run(100 + i, i, T0 - timedelta(hours=1) + timedelta(minutes=10 * i), tasks=broken_tasks({"case-24"})) for i in range(4)))
        posted = {"state": "OUTAGE", "issue": {"number": 1300, "url": "https://github.com/gke-labs/kube-agents/issues/1300"}}
        first = health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), posted=posted)
        self.assertEqual(first["issue"], posted["issue"])
        self.assertEqual(first["tracking_issues"], ["#1300"], "this repository's issue, as before the issues repository existed")
        self.assertEqual(first["advice"], "Don't retest yet; the failing cases share a cause. Tracking: #1300")
        # Golden for the unset path: the document is what it was before the
        # issues repository setting, plus the one informational key.
        self.assertEqual(first["issues_repo"], "gke-labs/kube-agents")
        self.assertEqual(sorted(set(first) - {"issues_repo"}), GOLDEN_HEALTH_KEYS)
        self.assertEqual(first["issue"], {"number": 1300, "url": "https://github.com/gke-labs/kube-agents/issues/1300"}, "the poster's record, passed through as it was")
        # Carried from the previous health.json while no poster state carries `issues`...
        second = health.adjudicate(doc, T0 + timedelta(minutes=15), first, health.Roster.fixed(ADMITTED), posted={"state": "OUTAGE"})
        self.assertEqual(second["issue"], posted["issue"])
        # ...and not once one does: the poster dropped it (a human closed it).
        dropped = health.adjudicate(doc, T0 + timedelta(minutes=15), first, health.Roster.fixed(ADMITTED), posted={"state": "OUTAGE", "issue": None, "issues": []})
        self.assertEqual((dropped["issue"], dropped["tracking_issues"]), (None, []))
        # Gone on GREEN, and never a non-issue.
        self.assertIsNone(health.adjudicate(data(), T0, None, health.Roster.fixed(ADMITTED), posted=posted)["issue"])
        self.assertIsNone(health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), posted={"issue": None})["issue"])
        self.assertEqual(health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED))["tracking_issues"], [])

    def test_the_repo_case_notes_load(self):
        notes = health.load_case_notes(CASE_NOTES)
        self.assertIn("#1171", notes["compliance-rbac-overgrant"]["issues"])
        self.assertEqual(health.load_case_notes(pathlib.Path("/nonexistent.yaml")), {})


# --------------------------------------------------------------------------- #
# The replay over the fixture week (synthetic names and ids, the real timeline)
# --------------------------------------------------------------------------- #


def at(timeline, when):
    """The timeline entry in force at `when` (an aware datetime)."""
    current = None
    for entry in timeline:
        if health.parse_iso(entry["at"]) <= when:
            current = entry
        else:
            break
    return current


def between(timeline, start, end):
    """Entries whose `at` falls in [start, end)."""
    return [e for e in timeline if start <= health.parse_iso(e["at"]) < end]


def day(month_day, hour=0, minute=0):
    month, dom = month_day.split("-")
    return datetime(2026, int(month), int(dom), hour, minute, tzinfo=UTC)


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = health.load_json(FIXTURE)
        cls.roster = health.Roster.from_history(json.loads(ROSTER_HISTORY.read_text()))
        cls.notes = health.load_case_notes(CASE_NOTES)
        ticks = list(health.replay(cls.data, timedelta(minutes=30), cls.roster, start=day("09-01"), notes=cls.notes))
        cls.every = ticks
        cls.timeline = health.timeline(ticks)

    def test_the_fixture_is_what_trim_produces(self):
        trimmed = self.data["trimmed"]
        again = health.trim(self.data, health.parse_iso(trimmed["from"]), health.parse_iso(trimmed["to"]), trimmed["source"])
        self.assertEqual(again["runs"], self.data["runs"], "trim is idempotent over its own output")
        self.assertEqual(trimmed["reason_chars"], health.TRIM_REASON_CHARS)
        self.assertGreater(len(self.data["runs"]), 500)
        self.assertLessEqual(max(len(rep.get("reason") or "") for r in self.data["runs"] for t in r["tasks"] for rep in t.get("reps") or []), health.TRIM_REASON_CHARS)

    def test_09_01_afternoon_is_a_storm(self):
        # 2026-09-01 14:00-16:00Z: 108 empty-record reps on three PRs (#234,
        # #243, #245 -- every case collapsed with "trajectory is empty")
        # plus five setup deaths on four PRs. Evening in IST, morning in PDT.
        entry = at(self.timeline, day("09-01", 15, 30))
        self.assertEqual((entry["state"], entry["condition"]), ("DEGRADED", "storm"), entry)
        # Nothing recovers that evening -- one green run in twenty -- so the
        # storm call is still the state at 22:00Z.
        entry = at(self.timeline, day("09-01", 22, 0))
        self.assertEqual((entry["state"], entry["condition"]), ("DEGRADED", "storm"), entry)
        self.assertNotIn("OUTAGE", {e["state"] for e in between(self.timeline, day("09-01"), day("09-02"))})

    def test_09_02_morning_outage_names_compliance_then_rca(self):
        # #1171: case-09 collapsing on unrelated PRs from
        # ~02:00Z; the fourth distinct PR lands at 10:42Z. #1189: rca joins
        # in the afternoon. Both were admitted at the time (roster era 2).
        entry = at(self.timeline, day("09-02", 11, 0))
        self.assertEqual(entry["state"], "OUTAGE", entry)
        self.assertEqual(entry["failing_cases"], ["case-09"])
        first_outage = next(e for e in self.timeline if e["state"] == "OUTAGE")
        self.assertGreaterEqual(health.parse_iso(first_outage["at"]), day("09-02", 9, 0))
        self.assertLessEqual(health.parse_iso(first_outage["at"]), day("09-02", 12, 0))
        entry = at(self.timeline, day("09-02", 18, 0))
        self.assertEqual(entry["state"], "OUTAGE")
        self.assertIn("case-09", entry["failing_cases"])
        self.assertIn("case-23", entry["failing_cases"])

    def test_09_03_morning_recovers_and_evening_is_a_storm(self):
        # #1214: the token-quota storm. Builds started ~13:30Z ran five hours
        # and finished 18:00-19:40Z with 13+ reps each lost to infra.
        self.assertEqual(at(self.timeline, day("09-03", 12, 0))["state"], "GREEN")
        entry = at(self.timeline, day("09-03", 19, 0))
        self.assertEqual((entry["state"], entry["condition"]), ("DEGRADED", "storm"), entry)

    def test_09_04_calm_windows_are_green(self):
        self.assertEqual(at(self.timeline, day("09-04", 6, 0))["state"], "GREEN")
        self.assertEqual(at(self.timeline, day("09-04", 12, 0))["state"], "GREEN")

    def test_the_quiet_weekend_never_reads_as_an_outage(self):
        # Saturday 09-05 afternoon through Monday 09-07 morning: a setup-death
        # cluster on 09-05 12:27-12:52Z (#222, #253, #292, #301 died at
        # 0 min), then greens. Nothing shared broke until the 09-07
        # auto-upgrade (#1269, filed 16:52Z; the first four collapsed runs
        # finished 11:30-13:59Z).
        weekend = between(self.timeline, day("09-05", 13, 0), day("09-07", 11, 0))
        self.assertNotIn("OUTAGE", {e["state"] for e in weekend}, weekend)
        self.assertEqual(at(self.timeline, day("09-06", 12, 0))["state"], "GREEN")
        self.assertEqual(at(self.timeline, day("09-07", 10, 0))["state"], "GREEN")
        entry = at(self.timeline, day("09-07", 16, 0))
        self.assertEqual((entry["state"], entry["failing_cases"]), ("OUTAGE", CRASHLOOP_TRIO), "#1269, the same break as #1278 a day earlier")

    def test_09_08_is_an_outage_naming_the_crashloop_trio(self):
        # #1269 / #1278: seeded-a saturated after the weekend node upgrade,
        # payments-api Pending everywhere, the crashloop trio reds every PR.
        entry = at(self.timeline, day("09-08", 12, 0))
        self.assertEqual(entry["state"], "OUTAGE", entry)
        for case in CRASHLOOP_TRIO:
            self.assertIn(case, entry["failing_cases"])
        first = next(e for e in self.timeline if health.parse_iso(e["at"]) >= day("09-08") and e["state"] == "OUTAGE")
        self.assertGreaterEqual(health.parse_iso(first["at"]), day("09-08", 3, 0))
        _, last_health = self.every[-1]
        self.assertEqual(last_health["state"], "OUTAGE")
        self.assertTrue(last_health["advice"].startswith("Don't retest yet; the failing cases share a cause. Tracking:"))

    def test_the_timeline_is_compact_enough_to_read(self):
        # A change is a state, a condition or a case-set change: the storm
        # window's moving bounds do not count. Bound the week's entries so
        # the poster's silence is real, not a coincidence of the fixture.
        self.assertLess(len(self.timeline), 60, [e["at"] for e in self.timeline])


class DeadlineKillsReplay(unittest.TestCase):
    """2026-09-22/23 (#1894): the synthetic cut of the published data.json from 12:00Z on the 22nd
    to 20:00Z on the 23rd. Thirty-three presubmit runs were killed at Prow's
    360-minute deadline with no verdict (#1880's dispatch stall under them)
    and ten reached one; health.py of the day stayed GREEN throughout. The
    rule fires on the third kill, at 20:00Z on the 22nd, and is still firing
    at the end of the window because the kills are."""

    @classmethod
    def setUpClass(cls):
        cls.data = health.load_json(DEADLINE_FIXTURE)
        cls.roster = health.Roster.fixed(ADMITTED)
        cls.every = list(health.replay(cls.data, timedelta(minutes=30), cls.roster, start=day("09-22", 12, 0)))
        cls.timeline = health.timeline(cls.every)

    def tick(self, when):
        return next(h for now, h in self.every if now == when)

    def test_the_fixture_is_what_trim_produces(self):
        trimmed = self.data["trimmed"]
        again = health.trim(self.data, health.parse_iso(trimmed["from"]), health.parse_iso(trimmed["to"]), trimmed["source"])
        self.assertEqual(again["runs"], self.data["runs"])
        runs = [health.Run(r) for r in self.data["runs"]]
        self.assertEqual(sum(1 for r in runs if r.deadline_kill), 33)
        self.assertEqual(sum(1 for r in runs if r.has_verdict), 10)
        self.assertEqual(sum(1 for r in runs if r.lost_pod), 0, "none of the kills reads as a lost pod")

    def test_green_until_the_third_kill_then_outage_under_its_own_name(self):
        before = [h for now, h in self.every if now <= day("09-22", 19, 30)]
        self.assertGreater(len(before), 10)
        self.assertEqual({(h["state"], h["condition"]) for h in before}, {("GREEN", None)}, "every tick before the third kill")
        entry = at(self.timeline, day("09-22", 20, 0))
        self.assertEqual((entry["state"], entry["condition"]), ("OUTAGE", "deadline_kill"), entry)
        self.assertEqual(entry["cause"], "deadline kills: 3 runs on 3 PRs killed at the 360-minute deadline with no verdict 18:49–19:49 UTC")

    def test_the_outage_holds_through_the_night_and_is_still_on_at_the_end(self):
        conditions = {e["condition"] for e in between(self.timeline, day("09-22", 20, 0), day("09-23", 20, 0))}
        self.assertEqual(conditions, {"deadline_kill"}, "no other condition takes the state from it")
        states = {e["state"] for e in between(self.timeline, day("09-22", 20, 0), day("09-23", 20, 0))}
        self.assertEqual(states, {"OUTAGE"})
        last_now, last = self.every[-1]
        self.assertEqual((last_now, last["state"], last["condition"]), (day("09-23", 20, 0), "OUTAGE", "deadline_kill"))

    def test_a_lull_in_kills_is_recovering_not_green(self):
        # 03:25-04:38Z kills, then none until 08:22Z: the rule stops firing,
        # the bar (three runs with a verdict on distinct PRs) is not met, and
        # the state is held as recovering rather than dropped to GREEN.
        tick = self.tick(day("09-23", 6, 0))
        self.assertEqual((tick["state"], tick["condition"], tick["recovering"]), ("OUTAGE", "deadline_kill", True))
        self.assertIn("waiting for 3 consecutive runs with a verdict on distinct PRs", " ".join(tick["evidence"]))
        # Ten hours in, the incident still dates from the outage's first kill.
        self.assertTrue(tick["incident"]["first_kill"].startswith("2026-09-22T18:49"), tick["incident"])


class LostPodsReplay(unittest.TestCase):
    """2026-09-11 (#1478): the synthetic cut of the published data.json's runs of that day, with
    the twenty zero-task reds re-read by the collector so they carry
    has_build_log and the pod record. Twelve of them are lost pods -- five
    nodes went NotReady 14:03-14:17Z under runs on twelve pull requests --
    and eight are clone failures (setup deaths), five of them in the morning.
    health.py of the day counted three of the twelve as setup deaths and
    advised checking the pool projects."""

    @classmethod
    def setUpClass(cls):
        cls.data = health.load_json(LOST_FIXTURE)
        cls.roster = health.Roster.fixed(ROSTER_0911)
        cls.every = list(health.replay(cls.data, timedelta(minutes=30), cls.roster, start=day("09-11")))
        cls.timeline = health.timeline(cls.every)

    def tick(self, when):
        return next(h for now, h in self.every if now == when)

    def test_the_fixture_is_what_trim_produces(self):
        trimmed = self.data["trimmed"]
        again = health.trim(self.data, health.parse_iso(trimmed["from"]), health.parse_iso(trimmed["to"]), trimmed["source"])
        self.assertEqual(again["runs"], self.data["runs"])
        runs = [health.Run(r) for r in self.data["runs"]]
        self.assertEqual(sum(1 for r in runs if r.lost_pod), 12)
        self.assertEqual(sum(1 for r in runs if r.setup_death), 8)

    def test_the_morning_clone_failures_are_still_setup_deaths(self):
        # 10:50-11:16Z: four clone failures on three pull requests (#298
        # twice, #421, #429), none of them a lost pod.
        entry = at(self.timeline, day("09-11", 11, 30))
        self.assertEqual((entry["state"], entry["condition"]), ("DEGRADED", "setup_deaths"), entry)
        self.assertNotIn("lost_pods", {e["condition"] for e in between(self.timeline, day("09-11"), day("09-11", 14, 0))})

    def test_the_build_cluster_event_is_lost_pods_on_five_nodes(self):
        entry = at(self.timeline, day("09-11", 14, 30))
        self.assertEqual((entry["state"], entry["condition"]), ("DEGRADED", "lost_pods"), entry)
        self.assertEqual(entry["cause"], "lost pods: 12 runs on 12 PRs died with their build node 14:05–14:19 UTC")
        tick = self.tick(day("09-11", 15, 0))
        self.assertEqual(
            tick["incident"],
            {
                "prs": [219, 251, 322, 329, 357, 367, 372, 411, 417, 421, 425, 431],
                "runs": 12,
                "window_start": "2026-09-11T14:05:52+00:00",
                "window_end": "2026-09-11T14:19:16+00:00",
                "nodes": {
                    "gke-kube-agents-prow-default-pool-eb220b2a-6uhg": 1,
                    "gke-kube-agents-prow-default-pool-eb220b2a-93sl": 2,
                    "gke-kube-agents-prow-default-pool-eb220b2a-er33": 3,
                    "gke-kube-agents-prow-default-pool-eb220b2a-pe72": 3,
                    "gke-kube-agents-prow-default-pool-eb220b2a-sgnk": 3,
                },
                "event": True,
            },
        )
        self.assertTrue(
            tick["advice"].startswith(
                "The Prow build cluster lost node(s) gke-kube-agents-prow-default-pool-eb220b2a-6uhg, gke-kube-agents-prow-default-pool-eb220b2a-93sl ×2,"
                " gke-kube-agents-prow-default-pool-eb220b2a-er33 ×3, gke-kube-agents-prow-default-pool-eb220b2a-pe72 ×3, gke-kube-agents-prow-default-pool-eb220b2a-sgnk ×3"
                " at 10:05 AM ET; 12 runs died mid-run."
            ),
            tick["advice"],
        )

    def test_setup_deaths_no_longer_claim_the_lost_pods(self):
        # At 15:00Z the setup-death window holds three clone failures (#431
        # 13:14Z, #414 14:29Z, #357 14:49Z); #367's 297-second lost pod,
        # which the old rule counted, is not among them.
        tick = self.tick(day("09-11", 15, 0))
        setup = [line for line in tick["evidence"] if line.startswith("setup/clone failures:")]
        self.assertEqual(setup, ["setup/clone failures: 3 runs under 5 min with no tasks in the last 2h (#357, #414, #431)"])
        self.assertEqual((tick["metrics"]["lost_pods"], tick["metrics"]["setup_deaths"]), (12, 8))


class SlowGateReplay(unittest.TestCase):
    """2026-09-14 (#1586): the synthetic cut of the published data.json's runs of the week ending
    18:20Z that day -- the seven days rule 7's baseline needs. Every run of
    the afternoon was green and three hours long (Vertex latency; the 429s
    were all retried), so rules 1-3b see nothing. The note appears at 18:00Z,
    about one run's length after the slowdown began, and never over the quiet
    09-12/13 weekend before it."""

    @classmethod
    def setUpClass(cls):
        cls.data = health.load_json(SLOW_FIXTURE)
        # The roster enters rules 1 and 4 only; rule 7 reads the wall clock.
        cls.every = list(health.replay(cls.data, timedelta(minutes=30), health.Roster.fixed(ROSTER_0911), start=day("09-07", 18, 0)))

    def tick(self, when):
        return next(h for now, h in self.every if now == when)

    def test_the_fixture_is_what_trim_produces(self):
        trimmed = self.data["trimmed"]
        again = health.trim(self.data, health.parse_iso(trimmed["from"]), health.parse_iso(trimmed["to"]), trimmed["source"])
        self.assertEqual(again["runs"], self.data["runs"])

    def test_the_quiet_weekend_is_not_slow(self):
        self.assertEqual([now for now, h in self.every if day("09-12") <= now < day("09-14", 18, 0) and h["slow"]], [])

    def test_09_14_reads_slow_from_18_00z_with_the_days_numbers(self):
        tick = self.tick(day("09-14", 18, 0))
        self.assertEqual(tick["state"], "GREEN")
        self.assertEqual(
            tick["slow"],
            {
                "since": "2026-09-14T18:00:00+00:00",
                "runs": 5,
                "min_s": 9161,
                "median_s": 10984,
                "max_s": 12836,
                "baseline_days": 7,
                "baseline_runs": 264,
                "baseline_p50_s": 9085,
                "baseline_p90_s": 11919,
                "infra_reps": 2,
            },
        )
        self.assertIn("slow gate: last 5 full runs 152–213 min (median 183) against a 7-day typical of 151 min (p90 198); 2 reps lost to infra", tick["evidence"])
        self.assertEqual(self.tick(day("09-14", 18, 30))["slow"]["since"], "2026-09-14T18:00:00+00:00", "the episode keeps its start")

    def test_the_replay_timeline_shows_the_note_beside_the_state(self):
        # `--replay` is how a threshold is re-checked on the next incident,
        # so the note's edges are entries and the text form names them.
        entries = health.timeline(self.every)
        edge = next(e for e in entries if e["slow"] and health.parse_iso(e["at"]) >= day("09-14"))
        self.assertEqual((edge["at"], edge["state"], edge["slow"]), ("2026-09-14T18:00:00+00:00", "GREEN", {"since": "2026-09-14T18:00:00+00:00", "median_s": 10984, "baseline_p50_s": 9085}))
        self.assertIn("2026-09-14T18:00:00+00:00  GREEN      (slow since 2026-09-14T18:00:00+00:00: median 183 min against 151)", health.format_timeline([edge]))
        self.assertTrue(all(e["slow"] is None for e in entries if day("09-12") <= health.parse_iso(e["at"]) < day("09-14", 18, 0)))

    def test_three_runs_above_the_seven_day_p90_would_not_have_fired(self):
        # The rule the issue proposed, checked at the tick the note appears:
        # the newest three full runs took 207, 152 and 167 minutes against a
        # p90 of 198, because 09-08 to 09-11 had been slow days too.
        now = day("09-14", 18, 0)
        full = [r for r in health.load_runs(self.data) if r.finished <= now and r.result in ("SUCCESS", "FAILURE") and len(r.tasks) >= health.SLOW_MIN_TASKS]
        p90 = health.percentile([r.wall_clock.total_seconds() for r in full[:-3] if r.finished > now - health.SLOW_BASELINE], 90)
        self.assertEqual([int(r.wall_clock.total_seconds() // 60) for r in full[-3:]], [207, 152, 167])
        self.assertEqual(int(p90 // 60), 198)
        self.assertFalse(all(r.wall_clock.total_seconds() > p90 for r in full[-3:]))


class NearDeadlineReplay(unittest.TestCase):
    """2026-09-17 (#2873): synthetic replay scenario modeling runs reaching 356 minutes while the gate stayed GREEN.
    The note appears on 09-17 16:00Z with 4 minutes of headroom under the 360-minute
    Prow timeout."""

    @classmethod
    def setUpClass(cls):
        data = health.load_json(NEAR_DEADLINE_FIXTURE)
        assert data is not None
        cls.data = data
        cls.every = list(health.replay(cls.data, timedelta(minutes=30), health.Roster.fixed(ROSTER_0911), start=health.parse_iso("2026-09-17T04:00:00+00:00")))

    def tick(self, when):
        return next(h for now, h in self.every if now == when)

    def test_the_fixture_is_what_trim_produces(self):
        trimmed = self.data["trimmed"]
        self.assertEqual(trimmed["source"], "synthetic scenario modeling data.json for 2026-09-17")
        start = health.parse_iso(trimmed["from"])
        end = health.parse_iso(trimmed["to"])
        assert start is not None and end is not None
        again = health.trim(self.data, start, end, trimmed["source"])
        self.assertEqual(again["runs"], self.data["runs"])

    def test_09_17_reads_near_deadline_from_16_00z(self):
        tick = self.tick(health.parse_iso("2026-09-17T16:00:00+00:00"))
        self.assertEqual(tick["state"], "GREEN")
        self.assertEqual(
            tick["near_deadline"],
            {
                "since": "2026-09-17T16:00:00+00:00",
                "runs": 4,
                "max_s": 21360,
                "max_build": "2100456789012345678",
                "deadline_s": 21600,
                "headroom_s": 240,
                "kills": 0,
                "max_killed": False,
            },
        )
        self.assertIn("close to deadline: slowest run 356 min in the last 24h (4 min under the 360-minute Prow timeout; 4 runs)", tick["evidence"])

    def test_the_replay_timeline_shows_near_deadline_beside_the_state(self):
        entries = health.timeline(self.every)
        edge = next(e for e in entries if e["near_deadline"])
        self.assertEqual(
            edge["near_deadline"],
            {
                "since": "2026-09-17T16:00:00+00:00",
                "max_s": 21360,
                "max_build": "2100456789012345678",
                "runs": 4,
                "deadline_s": 21600,
                "headroom_s": 240,
                "kills": 0,
                "max_killed": False,
            },
        )
        self.assertIn(
            "2026-09-17T16:00:00+00:00  GREEN      (near deadline since 2026-09-17T16:00:00+00:00: slowest run 356 min, 4 min of headroom)",
            health.format_timeline([edge]),
        )

    def test_quiet_at_04_00z(self):
        self.assertIsNone(self.tick(health.parse_iso("2026-09-17T04:00:00+00:00"))["near_deadline"])

    def test_replays_over_data_and_slow_gate_show_no_note(self):
        data_runs = health.load_json(TESTDATA / "data.json.gz")
        slow_runs = health.load_json(SLOW_FIXTURE)
        assert data_runs is not None and slow_runs is not None
        for d in (data_runs, slow_runs):
            ticks = list(health.replay(d, timedelta(hours=1), health.Roster.fixed(ROSTER_0911)))
            self.assertTrue(all(h.get("near_deadline") is None for _, h in ticks))


class CommandLine(unittest.TestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = health.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_replay_json_on_the_fixture(self):
        rc, out, _ = self.run_main(["--replay", "--json", "--data", str(FIXTURE), "--roster-history", str(ROSTER_HISTORY), "--from", "2026-09-08T00:00:00Z"])
        self.assertEqual(rc, 0)
        entries = json.loads(out)
        self.assertEqual(entries[-1]["state"], "OUTAGE")
        rc, out, _ = self.run_main(["--replay", "--data", str(FIXTURE), "--roster-history", str(ROSTER_HISTORY), "--from", "2026-09-08T00:00:00Z", "--step", "1h"])
        self.assertIn("OUTAGE    shared fixture/environment break: case-14, case-18, case-19", out)

    def test_one_tick_round_trips_prev_through_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            doc = tmp / "data.json"
            doc.write_text(json.dumps(data(*(run(100 + i, i, T0 - timedelta(hours=1) + timedelta(minutes=10 * i), tasks=broken_tasks({"case-24"})) for i in range(4)))))
            out = tmp / "health.json"
            rc, _, _ = self.run_main(["--data", str(doc), "--out", str(out), "--now", T0.isoformat(), "--admitted", ",".join(sorted(ADMITTED))])
            self.assertEqual(rc, 0)
            first = json.loads(out.read_text())
            self.assertEqual(first["state"], "OUTAGE")
            later = (T0 + timedelta(hours=8)).isoformat()
            rc, _, _ = self.run_main(["--data", str(doc), "--prev", str(out), "--out", str(out), "--now", later, "--admitted", ",".join(sorted(ADMITTED))])
            second = json.loads(out.read_text())
            self.assertEqual(second["state"], "OUTAGE", "no greens yet: the outage holds")
            self.assertTrue(second["recovering"])
            self.assertEqual(second["since"], first["since"])

    def test_fixture_status_is_surfaced_and_missing_prev_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            doc = tmp / "data.json"
            doc.write_text(json.dumps(data()))
            fixtures = tmp / "fixtures.json"
            fixtures.write_text(json.dumps({"healed": 30, "broken": 0}))
            rc, out, _ = self.run_main(["--data", str(doc), "--prev", str(tmp / "missing.json"), "--fixture-status", str(fixtures), "--admitted", "a"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["metrics"]["fixtures"], {"healed": 30, "broken": 0})

    def test_trim_writes_gzip_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            doc = tmp / "data.json"
            doc.write_text(json.dumps(data(run(1, 1, T0, tasks=[task("x", "pfe")]))))
            out = tmp / "fixture.json.gz"
            rc, _, _ = self.run_main(["--trim", "--data", str(doc), "--from", (T0 - timedelta(days=1)).isoformat(), "--to", (T0 + timedelta(days=1)).isoformat(), "--out", str(out), "--admitted", "x"])
            self.assertEqual(rc, 0)
            with gzip.open(out, "rt") as handle:
                trimmed = json.load(handle)
            self.assertEqual(trimmed["runs"][0]["tasks"][0]["reps"][2]["reason"], EMPTY_RECORD[: health.TRIM_REASON_CHARS])
            self.assertNotIn("n", trimmed["runs"][0]["tasks"][0]["reps"][0])
            self.assertEqual(health.load_json(out)["runs"], trimmed["runs"])

    def test_trim_preserves_card_wake_replay_error_phrase_for_rep_kind(self):
        full_reason = (
            "the record is not evidence of a real agent run: "
            "record status is 'error', not 'success' (failure wake: RuntimeError: posted nothing); "
            "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
        )
        doc = data(run(1, 1, T0, tasks=[{"name": "card-wake-test", "result": "fail", "reps": [{"result": "fail", "reason": full_reason}]}]))
        trimmed_doc = health.trim(doc, T0 - timedelta(hours=1), T0 + timedelta(hours=1), "test")
        trimmed_rep = trimmed_doc["runs"][0]["tasks"][0]["reps"][0]
        self.assertEqual(health.rep_kind(trimmed_rep), "fail")
        self.assertLessEqual(len(trimmed_rep["reason"]), health.TRIM_REASON_CHARS)


# --------------------------------------------------------------------------- #
# Rule 3c: fixture drift (the hourly seeded-fleet scan)
# --------------------------------------------------------------------------- #

DRIFT_ROLE = "crashloop-workload"
OTHER_ROLE = "no-pdb-workload"
DRIFT_DETAIL = "pod?app=payments-api status.containerStatuses[*].restartCount any_ge 1: observed 0 (why: the crashloop cases read an OOMKilled termination)"
BLIND_REASON = "cannot mint a token as seeded-fleet-reader@kube-agents-evals-1.iam.gserviceaccount.com (is roles/iam.serviceAccountTokenCreator granted to the bot?): ERROR: PERMISSION_DENIED"


def project(i):
    return f"kube-agents-evals-{i}"


def scan(drifted=None, previous=None, at=None, projects=30, checked=None):
    """A fixture-state.json as scripts/eval_dashboard/fixture_state.py writes
    it: `drifted` {project: [roles]} this scan, `previous` the same for the
    scan before, every other role healthy -- or not checked on every project
    outside `checked` when it is given."""
    drifted = drifted or {}
    at = at or T0 - timedelta(minutes=5)
    entries = {}
    for i in range(1, projects + 1):
        name = project(i)
        readable = checked is None or name in checked
        roles = {}
        for role in (DRIFT_ROLE, OTHER_ROLE):
            if not readable:
                roles[role] = {"state": "not_checked", "detail": [BLIND_REASON]}
            elif role in drifted.get(name, []):
                roles[role] = {"state": "drifted", "detail": [DRIFT_DETAIL]}
            else:
                roles[role] = {"state": "healthy", "detail": []}
        entries[name] = {"roles": roles}
    return {
        "schema_version": 1,
        "scanned_at": health.iso(at),
        "projects": entries,
        "previous": {"scanned_at": health.iso(at - timedelta(hours=1)), "drifted": previous or {}},
    }


class FixtureDrift(unittest.TestCase):
    def judge(self, scan_doc, prev=None, now=T0, doc=None, posted=None):
        doc = doc or data(*(run(100 + i, 10 + i, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)))
        return health.adjudicate(doc, now, prev, health.Roster.fixed(ADMITTED), posted=posted, fixture_state_doc=scan_doc)

    def test_no_scan_means_no_condition_and_no_block(self):
        result = self.judge(None)
        self.assertEqual((result["state"], result["fixture_state"]), ("GREEN", None))
        self.assertFalse(any("fixture" in line for line in result["evidence"]))

    def test_one_project_once_is_evidence_not_a_condition(self):
        result = self.judge(scan(drifted={project(1): [DRIFT_ROLE]}))
        self.assertEqual(result["state"], "GREEN")
        self.assertIn(f"{DRIFT_ROLE} drifted on 1 pool project(s) ({project(1)}) at the 23:55 UTC scan; not yet repeated", result["evidence"])
        block = result["fixture_state"]
        self.assertEqual((block["projects"], block["checked"], block["drifted"], block["unknown"], block["stale"]), (30, 30, {project(1): [DRIFT_ROLE]}, False, False))
        self.assertEqual(block["scanned_at"], health.iso(T0 - timedelta(minutes=5)))

    def test_a_capacity_role_advises_the_pool_size_not_a_re_apply(self):
        role = "default-pool-headroom"

        def with_capacity_role(doc, drifted_on):
            # scan() writes the two planted roles; the capacity role is healthy everywhere but `drifted_on`.
            for name, entry in doc["projects"].items():
                entry["roles"][role] = {"state": "drifted", "detail": ['node?cloud.google.com/gke-nodepool=default-pool node_cpu_spare_ge 100: observed {"n": 4}']} if name in drifted_on else {"state": "healthy", "detail": []}
            return doc

        result = self.judge(with_capacity_role(scan(previous={project(1): [role]}), {project(1)}))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "fixture_drift"))
        self.assertEqual(result["advice"], health.ADVICE_FIXTURE_CAPACITY.format(roles=role, projects=project(1)))
        self.assertNotIn("re-applied", result["advice"])
        # Mixed with a planted role (the usual shape: a full pool strands a fixture, whose own role
        # drifts too), the advice carries the re-apply line for the planted role and the capacity line.
        mixed = self.judge(with_capacity_role(scan(drifted={project(1): [DRIFT_ROLE]}, previous={project(1): [role, DRIFT_ROLE]}), {project(1)}))
        self.assertEqual(mixed["condition"], "fixture_drift")
        self.assertIn("re-applied", mixed["advice"])
        self.assertIn(health.ADVICE_FIXTURE_CAPACITY_MIXED.format(roles=role), mixed["advice"])

    def test_drift_no_re_apply_clears_names_the_remedy_not_the_re_apply(self):
        # #4005: keyed on the op in the drift lines. DRIFT_ROLE stands in for the role carrying them.
        age = 'cluster createTime age_hours_ge 24: observed "2026-09-07T22:00:00+00:00", 2.0 hours old (why: Clears itself)'
        ahead = 'cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000", newer than every 1.34 patch REGULAR offers (newest 1.34.11-gke.1209000) (why: seeded_b_pin.py holds it)'

        def with_lines(lines, drifted=(DRIFT_ROLE,)):
            doc = scan(drifted={project(1): list(drifted)}, previous={project(1): list(drifted)})
            for role, detail in zip(drifted, lines):
                doc["projects"][project(1)]["roles"][role]["detail"] = detail
            return doc

        aged = self.judge(with_lines([[age]]))
        self.assertEqual(aged["condition"], "fixture_drift")
        self.assertTrue(aged["advice"].startswith(health.ADVICE_FIXTURE_NO_REAPPLY.split("{remedy}")[0].format(roles=DRIFT_ROLE, projects=project(1))), aged["advice"])
        self.assertIn("clears itself at Tue 6:00 PM ET", aged["advice"], "createTime + 24h on the reader's clock")
        self.assertNotIn("re-applied", aged["advice"])
        ahead_only = self.judge(with_lines([[ahead]]))["advice"]
        self.assertIn("until the channel ships a newer patch of that minor", ahead_only)
        self.assertNotIn("re-applied", ahead_only)
        both = self.judge(with_lines([[age], [ahead]], drifted=(DRIFT_ROLE, OTHER_ROLE)))["advice"]
        self.assertIn(f"{DRIFT_ROLE} reads a cluster under its age gate", both)
        self.assertIn(f"{OTHER_ROLE} reads a master ahead of its release channel", both)
        # One ordinary line beside them keeps the re-apply advice.
        mixed = self.judge(with_lines([[age, DRIFT_DETAIL]]))["advice"]
        self.assertIn("re-applied", mixed)
        self.assertNotIn("age gate", mixed)
        # An unset channel on the same op is the stack's to restore: the re-apply advice.
        unset = self.judge(with_lines([['cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000"; release channel unset']]))["advice"]
        self.assertIn("re-applied", unset)
        # Offered by no route, the pin step can clear it: the re-apply advice, with
        # its condition. The line carries the reason a real scan appends.
        no_route_line = 'cluster currentMasterVersion offered_off_channel: observed "1.35.8-gke.1975000", offered by no route at the location'
        for line in (no_route_line, no_route_line + " (why: the case reads a master its channel dropped)"):
            with self.subTest(line=line):
                no_route = self.judge(with_lines([[line]]))["advice"]
                self.assertIn("re-applied", no_route)
                self.assertIn(health.ADVICE_FIXTURE_NO_ROUTE_APPENDED.format(roles=DRIFT_ROLE), no_route, "the re-apply clears it only when a patch to step to exists")
                self.assertIn("validMasterVersions lists a newer patch", no_route, "the pin draws its step from the list GKE accepts for a master")
                self.assertIn("no upper limit when REGULAR lists no patch of that minor", no_route)
        self.assertNotIn("offered by no route", self.judge(with_lines([[DRIFT_DETAIL]]))["advice"])

    def test_the_same_role_on_the_same_project_two_scans_running_degrades(self):
        result = self.judge(scan(drifted={project(1): [DRIFT_ROLE]}, previous={project(1): [DRIFT_ROLE]}))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "fixture_drift"))
        self.assertEqual(result["cause"], f"seeded fixture drift: {DRIFT_ROLE} out of designed state on 1 pool project(s)")
        self.assertEqual(result["since"], health.iso(T0), "the first tick enters directly: the scan is the currency")
        incident = result["incident"]
        self.assertEqual((incident["prs"], incident["runs"], incident["window_end"]), ([], 0, None))
        self.assertEqual(incident["window_start"], health.iso(T0 - timedelta(minutes=5)))
        self.assertEqual((incident["roles"], incident["projects"]), ([DRIFT_ROLE], [project(1)]))
        self.assertEqual(incident["drift"], {project(1): {DRIFT_ROLE: [DRIFT_DETAIL]}})
        self.assertIn(f"{DRIFT_ROLE} drifted on 1 pool project(s) ({project(1)}) at the 23:55 UTC scan, the 2nd consecutive scan on {project(1)}", result["evidence"])
        self.assertEqual(
            result["advice"],
            f"A red on a case that depends on {DRIFT_ROLE} from a run that leased {project(1)} is the fixture, not your change;"
            " retest after the daily reconcile has re-applied bench/tf/fleet there (08:30 UTC) and the scan that follows reads it healthy.",
        )
        self.assertEqual(result["failing_cases"], [])

    def test_previous_drift_on_another_project_or_role_does_not_count(self):
        self.assertEqual(self.judge(scan(drifted={project(1): [DRIFT_ROLE]}, previous={project(2): [DRIFT_ROLE]}))["state"], "GREEN")
        self.assertEqual(self.judge(scan(drifted={project(1): [DRIFT_ROLE]}, previous={project(1): [OTHER_ROLE]}))["state"], "GREEN")

    def test_a_repeated_reading_degrades_and_one_scan_does_not_however_many_projects(self):
        three = {project(i): [DRIFT_ROLE] for i in (1, 2, 3)}
        result = self.judge(scan(drifted=three, previous=three))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "fixture_drift"))
        self.assertEqual(result["incident"]["projects"], [project(1), project(2), project(3)])
        self.assertEqual(result["cause"], f"seeded fixture drift: {DRIFT_ROLE} out of designed state on 3 pool project(s)")
        # One scan, whatever it covers: a reconcile rolling a batch of four
        # holds them half-applied for an hour, and the next scan decides.
        for count in (3, 4, 30):
            with self.subTest(projects=count):
                one = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in range(1, count + 1)}))
                self.assertEqual(one["state"], "GREEN")
                self.assertTrue(any(line.startswith(f"{DRIFT_ROLE} drifted on {count} pool project(s)") and line.endswith("not yet repeated") for line in one["evidence"]))
        # A batch that moved on (projects 1-4 last scan, 5-8 this scan) never repeats.
        moved = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in (5, 6, 7, 8)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3, 4)}))
        self.assertEqual(moved["state"], "GREEN")
        # The repeat is per project and per role.
        self.assertEqual(self.judge(scan(drifted={project(1): [DRIFT_ROLE]}, previous={project(1): [DRIFT_ROLE]}))["state"], "DEGRADED")

    def test_only_the_firing_roles_make_the_incident(self):
        drifted = {project(i): [DRIFT_ROLE] for i in (1, 2, 3)}
        drifted[project(4)] = [OTHER_ROLE]
        result = self.judge(scan(drifted=drifted, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}))
        self.assertEqual((result["incident"]["roles"], result["incident"]["projects"]), ([DRIFT_ROLE], [project(1), project(2), project(3)]))
        self.assertEqual(result["fixture_state"]["drifted"], drifted, "the block carries every drift, firing or not")
        self.assertTrue(any(line.startswith(f"{OTHER_ROLE} drifted on 1 pool project(s)") and line.endswith("not yet repeated") for line in result["evidence"]))

    def test_evidence_names_four_projects_then_counts(self):
        drifted = {project(i): [DRIFT_ROLE] for i in range(1, 8)}
        result = self.judge(scan(drifted=drifted, previous=drifted))
        self.assertTrue(any(line.startswith(f"{DRIFT_ROLE} drifted on 7 pool project(s) ({project(1)}, {project(2)}, {project(3)}, {project(4)} and 3 more) at the 23:55 UTC scan") for line in result["evidence"]), result["evidence"])

    def test_ranked_below_every_run_based_condition(self):
        lost_doc = data(*(lost(100 + i, i, T0 - timedelta(minutes=5 * i)) for i in range(3)))
        result = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}), doc=lost_doc)
        self.assertEqual(result["condition"], "lost_pods")
        self.assertTrue(any(line.startswith(f"{DRIFT_ROLE} drifted on 3 pool project(s)") for line in result["evidence"]), "the drift stays as context")

    def test_a_stale_scan_is_ignored_with_a_note(self):
        result = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, at=T0 - timedelta(hours=4)))
        self.assertEqual(result["state"], "GREEN")
        self.assertTrue(result["fixture_state"]["stale"])
        self.assertIn(f"fixture-state scan is 4h old (last {health.iso(T0 - timedelta(hours=4))}); ignored, check the scan job", result["evidence"])
        fresh = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, at=T0 - timedelta(hours=2, minutes=59)))
        self.assertEqual(fresh["state"], "DEGRADED", "inside three hours the scan counts")

    def test_a_scan_that_saw_nothing_is_unknown_never_a_drift(self):
        result = self.judge(scan(checked=set()))
        self.assertEqual(result["state"], "GREEN")
        block = result["fixture_state"]
        self.assertEqual((block["unknown"], block["checked"], block["reason"]), (True, 0, BLIND_REASON))
        self.assertIn(f"fixture-state scan at 23:55 UTC could check none of 30 pool projects ({BLIND_REASON})", result["evidence"])
        # One readable project is a scan, not a blind one.
        partial = self.judge(scan(checked={project(1)}))
        self.assertEqual((partial["fixture_state"]["unknown"], partial["fixture_state"]["checked"]), (False, 1))

    def test_it_ends_the_hour_the_scan_clears_and_holds_while_it_does_not(self):
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        prev = self.judge(firing)
        self.assertEqual(prev["condition"], "fixture_drift")
        later = T0 + timedelta(hours=1)
        held = self.judge(scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, at=later - timedelta(minutes=5)), prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "fixture_drift", health.iso(T0)))
        cleared = self.judge(scan(at=later - timedelta(minutes=5)), prev=held, now=later)
        self.assertEqual((cleared["state"], cleared["condition"], cleared["recovering"]), ("GREEN", None, False), "no three-green-runs bar: the scan is the recovery")
        # One of the incident's projects still drifted: not enough to enter,
        # but the scan still shows the drift, so it is not the recovery either.
        one = self.judge(scan(drifted={project(1): [DRIFT_ROLE]}, at=later - timedelta(minutes=5)), prev=held, now=later)
        self.assertEqual((one["state"], one["condition"]), ("DEGRADED", "fixture_drift"))
        self.assertIn(f"fixture drift held: the fixture-state scan still shows the drift on {project(1)}; a scan that reads those projects clean ends it", one["evidence"])
        # A project outside the incident drifting once does not hold it.
        elsewhere = self.judge(scan(drifted={project(9): [DRIFT_ROLE]}, at=later - timedelta(minutes=5)), prev=held, now=later)
        self.assertEqual(elsewhere["state"], "GREEN")

    def test_a_scan_that_could_not_see_the_incident_holds_it(self):
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        at = later - timedelta(minutes=5)
        cases = {
            "absent": (None, "no fixture-state scan was read this tick"),
            "stale": (scan(at=later - timedelta(hours=4)), "the fixture-state scan is stale"),
            "blind": (scan(at=at, checked=set()), "the fixture-state scan could check no project"),
            "one project not checked": (scan(at=at, checked={project(i) for i in range(1, 31)} - {project(2)}), f"the fixture-state scan could not read {project(2)}"),
        }
        for name, (doc, why) in cases.items():
            with self.subTest(name):
                held = self.judge(doc, prev=prev, now=later)
                self.assertEqual((held["state"], held["condition"], held["since"], held["recovering"]), ("DEGRADED", "fixture_drift", health.iso(T0), False))
                self.assertEqual(held["incident"], prev["incident"], "the held tick keeps the incident it entered with")
                self.assertIn(f"fixture drift held: {why}; a scan that reads those projects clean ends it", held["evidence"])
        # A project the incident did not name being unreadable is not a hold.
        other = self.judge(scan(at=at, checked={project(i) for i in range(1, 31)} - {project(9)}), prev=prev, now=later)
        self.assertEqual((other["state"], other["condition"]), ("GREEN", None))
        # The hold is not "recovering": no three-green-runs line is added.
        self.assertFalse(any("consecutive green runs" in line for line in self.judge(None, prev=prev, now=later)["evidence"]))

    def test_the_posters_issue_is_cited_for_the_condition_it_was_filed_for(self):
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        owner = {"number": 1400, "url": "https://github.com/gke-labs/kube-agents/issues/1400", "condition": "fixture_drift"}
        cited = self.judge(firing, posted={"issue": owner})
        self.assertEqual((cited["issue"], cited["tracking_issues"]), (owner, ["#1400"]))
        other = dict(owner, condition="lost_pods")
        self.assertIsNone(self.judge(firing, posted={"issue": other})["issue"])


# --------------------------------------------------------------------------- #
# Rule 3e: pool drift (#1967), the same rule over pool-state.json
# --------------------------------------------------------------------------- #

POOL_CHECKS = ("project_and_apis", "iam", "artifact_registry", "gke_and_state", "token_minter_kms")
FINDING = "iam/platform-gsa/missing/roles/serviceusage.serviceUsageConsumer"
OTHER_FINDING = "apis/cloudkms.googleapis.com"
FAILED_FINDING = "iam/failed"
GKE_FAILED_FINDING = "gke_and_state/failed"
GKE_FINDING = "gke/cluster/seeded-b"
# A finding a leased run passes with (one of the verifier's LEASE_SILENT_FINDINGS).
SILENT_FINDING = "gke/host-otel-scope"
FINDING_CHECK = {FINDING: "iam", OTHER_FINDING: "project_and_apis", FAILED_FINDING: "iam", GKE_FAILED_FINDING: "gke_and_state", GKE_FINDING: "gke_and_state", SILENT_FINDING: "gke_and_state"}
FINDING_DETAIL = "The platform agent GSA is missing roles/serviceusage.serviceUsageConsumer on {project}"
FINDING_REPAIR = 'gcloud projects add-iam-policy-binding {project} --member="serviceAccount:kubeagents-platform-gsa@{project}.iam.gserviceaccount.com" --role=roles/serviceusage.serviceUsageConsumer'
POOL_BLIND_REASON = "Could not describe kube-agents-evals-1, so neither it nor anything derived from its project number was checked: PERMISSION_DENIED"


def pool_scan(drifted=None, previous=None, at=None, projects=30, checked=None, unread=None, partial=None):
    """A pool-state.json as scripts/eval_dashboard/pool_state.py writes it:
    `drifted` {project: [finding ids]} this scan, `previous` the same for the
    scan before, every check healthy -- or not checked on every project
    outside `checked`, the checks in `unread` {project: [check ids]} not
    checked there, and those in `partial` healthy with a warning (read in part)."""
    drifted = drifted or {}
    unread = unread or {}
    partial = partial or {}
    at = at or T0 - timedelta(minutes=5)
    entries = {}
    for i in range(1, projects + 1):
        name = project(i)
        readable = checked is None or name in checked
        findings = {}
        for finding in drifted.get(name, []):
            findings[finding] = {"check": FINDING_CHECK[finding], "detail": [FINDING_DETAIL.format(project=name)], "repair": FINDING_REPAIR.format(project=name)}
        checks = {}
        for check in POOL_CHECKS:
            if not readable or check in unread.get(name, []):
                checks[check] = {"state": "not_checked", "detail": [POOL_BLIND_REASON]}
            elif check in partial.get(name, []):
                checks[check] = {"state": "healthy", "detail": ["Could not read the project IAM policy"], "unread": ["Could not read the project IAM policy"]}
            elif any(FINDING_CHECK[f] == check for f in findings):
                checks[check] = {"state": "drifted", "detail": [FINDING_DETAIL.format(project=name)]}
            else:
                checks[check] = {"state": "healthy", "detail": []}
        entries[name] = {"checks": checks, "findings": findings if readable else {}}
    return {
        "schema_version": 1,
        "scanned_at": health.iso(at),
        "scope": "pool",
        "checks": list(POOL_CHECKS),
        "projects": entries,
        "previous": {"scanned_at": health.iso(at - timedelta(hours=1)), "drifted": previous or {}},
    }


class PoolDrift(unittest.TestCase):
    def judge(self, scan_doc, prev=None, now=T0, doc=None, posted=None, fleet=None):
        doc = doc or data(*(run(100 + i, 10 + i, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)))
        return health.adjudicate(doc, now, prev, health.Roster.fixed(ADMITTED), posted=posted, fixture_state_doc=fleet, pool_state_doc=scan_doc)

    def test_no_scan_means_no_condition_and_no_block(self):
        result = self.judge(None)
        self.assertEqual((result["state"], result["pool_state"]), ("GREEN", None))
        self.assertFalse(any("pool-state" in line for line in result["evidence"]))

    def test_one_project_once_is_evidence_not_a_condition(self):
        result = self.judge(pool_scan(drifted={project(1): [FINDING]}))
        self.assertEqual(result["state"], "GREEN")
        self.assertIn(f"{FINDING} found on 1 pool project(s) ({project(1)}) at the 23:55 UTC scan; not yet repeated or widespread", result["evidence"])
        block = result["pool_state"]
        self.assertEqual((block["projects"], block["checked"], block["drifted"], block["unknown"], block["stale"]), (30, 30, {project(1): [FINDING]}, False, False))

    def test_the_same_finding_on_the_same_project_two_scans_running_degrades(self):
        result = self.judge(pool_scan(drifted={project(1): [FINDING]}, previous={project(1): [FINDING]}))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "pool_drift"))
        self.assertEqual(result["cause"], f"pool drift: {FINDING} on 1 pool project(s)")
        incident = result["incident"]
        self.assertEqual((incident["prs"], incident["runs"], incident["window_end"]), ([], 0, None))
        self.assertEqual((incident["roles"], incident["projects"]), ([FINDING], [project(1)]))
        self.assertEqual(incident["drift"], {project(1): {FINDING: [FINDING_DETAIL.format(project=project(1))]}})
        self.assertEqual(incident["repairs"], {project(1): {FINDING: FINDING_REPAIR.format(project=project(1))}})
        self.assertEqual(incident["reads"], {project(1): ["iam"]}, "the exit needs the finding's check read again, not the finding")
        self.assertEqual(
            result["advice"],
            f"A 403 or a missing-resource red from a run that leased {project(1)} is the pool project's shape, not your change"
            f" ({FINDING}); retest once the pool owner has run the repair, which pool-state.json names per project for every named finding.",
        )

    def test_three_projects_in_one_scan_degrade_and_two_do_not(self):
        three = {project(i): [FINDING] for i in (1, 2, 3)}
        result = self.judge(pool_scan(drifted=three))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "pool_drift"))
        self.assertEqual(result["cause"], f"pool drift: {FINDING} on 3 pool project(s)")
        self.assertEqual(self.judge(pool_scan(drifted={project(i): [FINDING] for i in (1, 2)}))["state"], "GREEN")

    def test_a_finding_a_leased_run_passes_with_gets_the_opposite_advice(self):
        # A host cluster without the managed OpenTelemetry scope serves its
        # lease and only its traces are missing, so the 403 sentence would
        # send a pull request's own red to the pool for as long as the
        # repair takes (27 of 28 projects when the check landed).
        three = {project(i): [SILENT_FINDING] for i in (1, 2, 3)}
        result = self.judge(pool_scan(drifted=three))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "pool_drift"))
        self.assertEqual(result["cause"], f"pool drift: {SILENT_FINDING} on 3 pool project(s)")
        self.assertEqual(result["incident"]["passes_leases"], [SILENT_FINDING])
        self.assertEqual(result["pool_state"]["passes_leases"], [SILENT_FINDING])
        self.assertEqual((result["incident"]["reds_runs"], result["incident"]["reds_runs_projects"]), ([], []))
        self.assertEqual((result["pool_state"]["reds_runs"], result["pool_state"]["reds_runs_projects"]), ([], []))
        self.assertEqual(
            result["advice"],
            f"No run reds from {SILENT_FINDING} on {project(1)}, {project(2)}, {project(3)}: an install there passes its lease with that gap,"
            " so a 403 or a missing-resource red on one of them is your change's to read, not the pool's."
            " The pool owner's repair is in pool-state.json per project; nothing on your side waits for it.",
        )
        self.assertNotIn("not your change", result["advice"])
        # The repair still travels with the incident: the pool is drifted.
        self.assertEqual(result["incident"]["repairs"][project(1)], {SILENT_FINDING: FINDING_REPAIR.format(project=project(1))})

    def test_a_drift_ingress_finding_that_reds_the_nightly_says_so(self):
        """A missing drift topic passes a lease but reds a nightly drift case
        (lapis2002's review of #8859); a missing sink reds neither."""
        topic, sink = "drift-ingress/topic/missing", "drift-ingress/sink/missing"
        with mock.patch.dict(FINDING_CHECK, {topic: "drift_audit_ingress", sink: "drift_audit_ingress"}):
            result = self.judge(pool_scan(drifted={project(i): [topic] for i in (1, 2, 3)}))
            self.assertTrue(result["advice"].startswith(f"No run reds from {topic}"), result["advice"])
            self.assertTrue(
                result["advice"].endswith(f" A nightly drift case on a project with {topic} does red: it publishes to the drift topic and reads its subscription itself."),
                result["advice"],
            )
            result = self.judge(pool_scan(drifted={project(i): [sink] for i in (1, 2, 3)}))
            self.assertNotIn("nightly drift case", result["advice"])

    def test_a_finding_that_reds_runs_beside_one_that_does_not_keeps_the_403_advice_on_its_own_projects(self):
        drifted = {project(1): [FINDING, SILENT_FINDING], project(2): [FINDING], project(3): [FINDING]}
        drifted.update({project(i): [SILENT_FINDING] for i in (4, 5, 6)})
        result = self.judge(pool_scan(drifted=drifted))
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "pool_drift"))
        self.assertEqual(result["incident"]["roles"], [SILENT_FINDING, FINDING])
        self.assertEqual(result["incident"]["passes_leases"], [SILENT_FINDING])
        # The split is carried once, here, for every renderer: the findings
        # a leased run reds on and the projects one of them is on, in the
        # incident (the firing ones) and the pool_state block (every drifted
        # project this scan).
        self.assertEqual((result["incident"]["reds_runs"], result["incident"]["reds_runs_projects"]), ([FINDING], [project(1), project(2), project(3)]))
        self.assertEqual((result["pool_state"]["reds_runs"], result["pool_state"]["reds_runs_projects"]), ([FINDING], [project(1), project(2), project(3)]))
        self.assertEqual(health.pool_drift_split(result["incident"]), ([FINDING], [SILENT_FINDING], [project(1), project(2), project(3)]))
        advice = result["advice"]
        self.assertEqual(
            advice,
            f"A 403 or a missing-resource red from a run that leased {project(1)}, {project(2)}, {project(3)} is the pool project's shape, not your change"
            f" ({FINDING}); retest once the pool owner has run the repair, which pool-state.json names per project for every named finding."
            f" {SILENT_FINDING} reds no run: an install passes its lease with that gap, so a red on a project with only that finding is yours to read.",
        )
        # The 403 sentence names the projects the loud finding is on, not the six.
        self.assertNotIn(project(4), advice)

    def test_a_pool_finding_that_reds_runs_lists_nothing_under_passes_leases(self):
        result = self.judge(pool_scan(drifted={project(1): [FINDING]}, previous={project(1): [FINDING]}))
        self.assertEqual((result["incident"]["passes_leases"], result["pool_state"]["passes_leases"]), ([], []))
        self.assertEqual((result["incident"]["reds_runs"], result["incident"]["reds_runs_projects"]), ([FINDING], [project(1)]))

    def test_an_incident_from_before_the_split_was_carried_reads_every_finding_as_one_a_run_reds_on(self):
        # A held incident is the previous tick's document; one written before
        # the split was carried has no classification, and the advice for it
        # is the one from before the split, on every project.
        incident = {"roles": [FINDING], "projects": [project(1), project(2)], "drift": {}}
        self.assertEqual(health.pool_drift_split(incident), ([FINDING], [], [project(1), project(2)]))
        self.assertEqual(
            health.advice_for("DEGRADED", "pool_drift", [], None, {}, incident=incident),
            f"A 403 or a missing-resource red from a run that leased {project(1)}, {project(2)} is the pool project's shape, not your change"
            f" ({FINDING}); retest once the pool owner has run the repair, which pool-state.json names per project for every named finding.",
        )

    def test_ranked_below_fixture_drift_and_every_run_based_condition(self):
        both = self.judge(pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)}), fleet=scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}))
        self.assertEqual(both["condition"], "fixture_drift")
        self.assertTrue(any(line.startswith(f"{FINDING} found on 3 pool project(s)") for line in both["evidence"]), "the pool drift stays as context")
        lost_doc = data(*(lost(100 + i, i, T0 - timedelta(minutes=5 * i)) for i in range(3)))
        self.assertEqual(self.judge(pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)}), doc=lost_doc)["condition"], "lost_pods")

    def test_a_stale_or_blind_scan_is_never_a_drift(self):
        stale = self.judge(pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)}, at=T0 - timedelta(hours=4)))
        self.assertEqual((stale["state"], stale["pool_state"]["stale"]), ("GREEN", True))
        self.assertIn(f"pool-state scan is 4h old (last {health.iso(T0 - timedelta(hours=4))}); ignored, check the scan job", stale["evidence"])
        blind = self.judge(pool_scan(checked=set()))
        self.assertEqual((blind["state"], blind["pool_state"]["unknown"], blind["pool_state"]["reason"]), ("GREEN", True, POOL_BLIND_REASON))
        self.assertIn(f"pool-state scan at 23:55 UTC could check none of 30 pool projects ({POOL_BLIND_REASON})", blind["evidence"])

    def test_it_ends_when_the_findings_check_reads_clean_and_holds_while_it_is_unread(self):
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        self.assertEqual(prev["condition"], "pool_drift")
        later = T0 + timedelta(hours=1)
        at = later - timedelta(minutes=5)
        cleared = self.judge(pool_scan(at=at), prev=prev, now=later)
        self.assertEqual((cleared["state"], cleared["condition"], cleared["recovering"]), ("GREEN", None, False), "the scan is the recovery")
        # The finding's own check unread on one of the projects holds it...
        held = self.judge(pool_scan(at=at, unread={project(2): ["iam"]}), prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertIn(f"pool drift held: the pool-state scan could not read {project(2)}; a scan that reads those projects clean ends it", held["evidence"])
        # ...and another check unread there does not: the grant was read and is back.
        other = self.judge(pool_scan(at=at, unread={project(2): ["gke_and_state"]}), prev=prev, now=later)
        self.assertEqual((other["state"], other["condition"]), ("GREEN", None))
        # A partial read of the finding's check -- healthy with a warning, the
        # project policy refused -- did not see the grant either, and holds.
        partial = self.judge(pool_scan(at=at, partial={project(2): ["iam"]}), prev=prev, now=later)
        self.assertEqual((partial["state"], partial["condition"]), ("DEGRADED", "pool_drift"))
        self.assertFalse(partial["pool_state"]["unknown"], "a partial read is not a blind scan")
        for name, (doc, why) in {
            "absent": (None, "no pool-state scan was read this tick"),
            "stale": (pool_scan(at=later - timedelta(hours=4)), "the pool-state scan is stale"),
            "blind": (pool_scan(at=at, checked=set()), "the pool-state scan could check no project"),
        }.items():
            with self.subTest(name):
                still = self.judge(doc, prev=prev, now=later)
                self.assertEqual((still["state"], still["condition"], still["incident"]), ("DEGRADED", "pool_drift", prev["incident"]))
                self.assertIn(f"pool drift held: {why}; a scan that reads those projects clean ends it", still["evidence"])

    def test_a_scan_that_still_shows_the_drift_holds_it_even_when_the_repeat_rule_misses(self):
        # An unread scan or a lost prior in between makes the same drift
        # arrive as "new" on one project, which does not fire; the exit must
        # ask the scan whether the finding is still there, not only whether
        # the check was readable.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        persisting = pool_scan(at=later - timedelta(minutes=5), drifted={project(2): [FINDING]}, previous={})
        held = self.judge(persisting, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertIn(f"pool drift held: the pool-state scan still shows the drift on {project(2)}; a scan that reads those projects clean ends it", held["evidence"])

    def test_a_held_fixture_incident_is_not_displaced_by_pool_drift(self):
        # The fleet scan goes stale while fixture drift is open, and the pool
        # scan (which the workflow keeps publishing then) fires: the held
        # incident stands until its own scan reads clean, then pool drift takes
        # over. Otherwise the state would leave through the pool scan's exit
        # with the fixture drift never read clean.
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        prev = self.judge(None, fleet=firing)
        self.assertEqual(prev["condition"], "fixture_drift")
        later = T0 + timedelta(hours=1)
        pool = pool_scan(at=later - timedelta(minutes=5), drifted={project(i): [FINDING] for i in (4, 5, 6)})
        held = self.judge(pool, fleet=scan(at=later - timedelta(hours=4)), prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "fixture_drift", health.iso(T0)))
        self.assertTrue(any("fixture-state scan is stale" in line for line in held["evidence"]), held["evidence"])
        switched = self.judge(pool, fleet=scan(at=later + timedelta(minutes=55)), prev=held, now=later + timedelta(hours=1))
        self.assertEqual((switched["state"], switched["condition"]), ("DEGRADED", "pool_drift"))

    def test_a_run_based_condition_still_displaces_a_held_scan_condition(self):
        # Lost pods, a storm, a break: read from the runs, ranked above the
        # scans, and reported the tick they fire, whatever a scan's hold says.
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        prev = self.judge(None, fleet=firing)
        assessed = {"state": "DEGRADED", "condition": health.LOST_PODS, "cause": "the build cluster lost the node under 3 runs", "failing_cases": [], "current": True, "fixture": {"known": False}, "pool_state": {"known": False}}
        decided = health.transition(prev, assessed, T0 + timedelta(hours=1))
        self.assertEqual((decided["state"], decided["condition"]), ("DEGRADED", health.LOST_PODS))

    def test_a_held_scan_condition_is_not_replaced_by_its_own_firing_on_other_units(self):
        # p1..p3 unread this scan while a different finding fires on p4..p6:
        # the incident stays p1..p3's until they are read clean, then the new
        # one takes over; otherwise a scan that never read p1..p3 could end it.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        unread_old = pool_scan(at=later - timedelta(minutes=5), drifted={project(i): [OTHER_FINDING] for i in (4, 5, 6)}, unread={project(i): ["iam"] for i in (1, 2, 3)})
        held = self.judge(unread_old, prev=prev, now=later)
        self.assertEqual((held["condition"], sorted(held["incident"]["projects"]), held["incident"]["roles"]), ("pool_drift", [project(1), project(2), project(3)], [FINDING]))
        self.assertTrue(any("could not read" in line for line in held["evidence"]), held["evidence"])
        clean_old = pool_scan(at=later + timedelta(minutes=55), drifted={project(i): [OTHER_FINDING] for i in (4, 5, 6)}, previous={project(i): [OTHER_FINDING] for i in (4, 5, 6)})
        switched = self.judge(clean_old, prev=held, now=later + timedelta(hours=1))
        self.assertEqual((switched["condition"], sorted(switched["incident"]["projects"]), switched["incident"]["roles"]), ("pool_drift", [project(4), project(5), project(6)], [OTHER_FINDING]))

    def test_a_drift_that_spreads_is_reported_at_its_new_size(self):
        # The same finding on the held projects and four more: the new
        # incident covers the old one, so it is taken (every held project is
        # still in its reads), and the advice names seven, not three.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        spread = pool_scan(at=later - timedelta(minutes=5), drifted={project(i): [FINDING] for i in range(1, 8)}, previous={project(i): [FINDING] for i in (1, 2, 3)})
        wider = self.judge(spread, prev=prev, now=later)
        self.assertEqual((wider["condition"], sorted(wider["incident"]["projects"])), ("pool_drift", [project(i) for i in range(1, 8)]))
        self.assertIn("7 pool project(s)", wider["cause"])

    def test_fixture_drift_takes_over_a_pool_drift_held_by_a_stale_pool_scan(self):
        # Ranked above it in assess(): a fixture drift that starts firing is
        # not masked by a pool incident whose scan has gone stale.
        prev = self.judge(pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)}))
        later = T0 + timedelta(hours=4)
        stale_pool = pool_scan(at=T0 - timedelta(minutes=5), drifted={project(i): [FINDING] for i in (1, 2, 3)})
        fleet = scan(at=later - timedelta(minutes=5), drifted={project(i): [DRIFT_ROLE] for i in (10, 11, 12)}, previous={project(i): [DRIFT_ROLE] for i in (10, 11, 12)})
        result = self.judge(stale_pool, fleet=fleet, prev=prev, now=later)
        self.assertEqual((result["state"], result["condition"]), ("DEGRADED", "fixture_drift"))
        self.assertEqual(sorted(result["incident"]["projects"]), [project(10), project(11), project(12)])

    def test_a_named_finding_joining_a_checks_failed_unit_is_not_its_recovery(self):
        # `iam/failed` is what the verifier writes for an IAM failure with no
        # named finding; it stands for the check. A later scan that names a
        # finding on the same check stops synthesising it, and the check is
        # still failing, so the incident holds; it ends when the check is clean.
        firing = pool_scan(drifted={project(i): [FAILED_FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        self.assertEqual(prev["condition"], "pool_drift")
        later = T0 + timedelta(hours=1)
        at = later - timedelta(minutes=5)
        joined = pool_scan(at=at, drifted={project(2): [FINDING]}, previous={project(i): [FAILED_FINDING] for i in (1, 2, 3)})
        held = self.judge(joined, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertTrue(any(f"still shows the drift on {project(2)}" in line for line in held["evidence"]), held["evidence"])
        clean = pool_scan(at=at, previous={project(i): [FAILED_FINDING] for i in (1, 2, 3)})
        self.assertEqual(self.judge(clean, prev=prev, now=later)["condition"], None)
        # The same for a check whose findings are not prefixed with its id:
        # `gke_and_state/failed`, then `gke/cluster/seeded-b`.
        firing = pool_scan(drifted={project(i): [GKE_FAILED_FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        joined = pool_scan(at=at, drifted={project(2): [GKE_FINDING]}, previous={project(i): [GKE_FAILED_FINDING] for i in (1, 2, 3)})
        held = self.judge(joined, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertTrue(any(f"still shows the drift on {project(2)}" in line for line in held["evidence"]), held["evidence"])

    def test_a_project_retired_from_the_mapping_no_longer_holds_the_incident(self):
        # An incident's project removed from hack/ci-deploy.sh is absent from
        # every later document; it is not "unread" forever, and the exit
        # asks only about the projects the scan still lists.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        clean = pool_scan(at=later - timedelta(minutes=5), previous={project(i): [FINDING] for i in (1, 2, 3)})
        del clean["projects"][project(2)]
        self.assertEqual(self.judge(clean, prev=prev, now=later)["condition"], None)
        # ...while a project that is listed and unread still holds it.
        blind = pool_scan(at=later - timedelta(minutes=5), checked={project(i) for i in range(1, 31)} - {project(3)}, previous={project(i): [FINDING] for i in (1, 2, 3)})
        del blind["projects"][project(2)]
        held = self.judge(blind, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"]), ("DEGRADED", "pool_drift"))

    def test_a_selected_document_missing_the_incidents_projects_holds_it(self):
        # A hand run's --projects document says `scope: selected`: a project
        # absent from it was not read, so nothing was observed about the
        # incident and it holds rather than reading as a recovery nothing saw.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        others = pool_scan(at=later - timedelta(minutes=5), previous={project(i): [FINDING] for i in (1, 2, 3)})
        others["scope"] = "selected"
        for i in (1, 2, 3):
            del others["projects"][project(i)]
        held = self.judge(others, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertTrue(any("could not read" in line for line in held["evidence"]), held["evidence"])

    def test_a_check_that_later_fails_without_a_finding_does_not_end_a_named_incident(self):
        # The IAM policy would not parse, or the read failed outside the
        # unread grammar: the check is `iam/failed` with nothing named and
        # nothing unread, which is not a read of the role the incident named.
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        prev = self.judge(firing)
        later = T0 + timedelta(hours=1)
        failed = pool_scan(at=later - timedelta(minutes=5), drifted={project(2): [FAILED_FINDING]}, previous={project(i): [FINDING] for i in (1, 2, 3)})
        held = self.judge(failed, prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"], held["since"]), ("DEGRADED", "pool_drift", health.iso(T0)))
        self.assertTrue(any(f"could not read {project(2)}" in line for line in held["evidence"]), held["evidence"])

    def test_an_incident_whose_every_project_was_retired_ends(self):
        # The pool's own document (`scope: pool`) no longer listing any of an
        # incident's projects means they left the mapping: nothing is waited
        # on, and the incident ends rather than holding forever.
        firing = pool_scan(drifted={project(2): [FINDING]}, previous={project(2): [FINDING]})
        prev = self.judge(firing)
        self.assertEqual(prev["condition"], "pool_drift")
        later = T0 + timedelta(hours=1)
        retired = pool_scan(at=later - timedelta(minutes=5), previous={project(2): [FINDING]})
        del retired["projects"][project(2)]
        self.assertEqual(retired["scope"], "pool")
        self.assertEqual(self.judge(retired, prev=prev, now=later)["condition"], None)

    def test_a_fixture_incident_recorded_before_reads_existed_still_exits_on_its_roles(self):
        # The live health.json at merge time may hold a fixture_drift incident
        # without `reads`; the exit then asks for the roles themselves.
        firing = scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)})
        prev = self.judge(None, fleet=firing)
        self.assertEqual(prev["condition"], "fixture_drift")
        del prev["incident"]["reads"]
        later = T0 + timedelta(hours=1)
        at = later - timedelta(minutes=5)
        held = self.judge(None, fleet=scan(at=at, checked={project(i) for i in range(1, 31)} - {project(2)}), prev=prev, now=later)
        self.assertEqual((held["state"], held["condition"]), ("DEGRADED", "fixture_drift"))
        cleared = self.judge(None, fleet=scan(at=at), prev=prev, now=later)
        self.assertEqual((cleared["state"], cleared["condition"]), ("GREEN", None))

    def test_the_posters_issue_is_cited_for_the_condition_it_was_filed_for(self):
        firing = pool_scan(drifted={project(i): [FINDING] for i in (1, 2, 3)})
        owner = {"number": 1500, "url": "https://github.com/gke-labs/kube-agents/issues/1500", "condition": "pool_drift"}
        self.assertEqual(self.judge(firing, posted={"issue": owner})["tracking_issues"], ["#1500"])
        self.assertIsNone(self.judge(firing, posted={"issue": dict(owner, condition="fixture_drift")})["issue"])


class OpenConditions(unittest.TestCase):
    """`open_conditions`: every rule that fires, whatever condition won, plus
    a scan rule with nothing to clear on; the poster closes a bot-filed
    tracking issue when its condition leaves the list."""

    def judge(self, doc, fleet, pool):
        return health.adjudicate(doc, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=fleet, pool_state_doc=pool)

    def test_a_firing_rule_stays_listed_under_a_higher_ranked_one(self):
        lost_doc = data(*(lost(100 + i, i, T0 - timedelta(minutes=5 * i)) for i in range(3)))
        both = self.judge(lost_doc, scan(drifted={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}, previous={project(i): [DRIFT_ROLE] for i in (1, 2, 3)}), pool_scan())
        self.assertEqual((both["condition"], both["open_conditions"]), ("lost_pods", ["lost_pods", "fixture_drift"]))

    def test_lost_pods_and_deadline_kills_stay_open_until_the_runs_land(self):
        # Three losses four hours ago: the two-hour window has passed and no
        # run has landed since, so nothing has shown the nodes healthy.
        losses = [lost(100 + i, i, T0 - timedelta(hours=4, minutes=5 * i)) for i in range(3)]
        quiet = self.judge(data(*losses), scan(), pool_scan())
        self.assertEqual((quiet["condition"], quiet["open_conditions"]), (None, ["lost_pods"]))
        greens = [run(200 + i, 20 + i, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(self.judge(data(*losses, *greens), scan(), pool_scan())["open_conditions"], [])
        two = self.judge(data(*losses, *greens[:2]), scan(), pool_scan())
        self.assertEqual(two["open_conditions"], ["lost_pods"], "two runs are not the bar")
        same_pr = [run(200 + i, 20, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)]
        self.assertEqual(self.judge(data(*losses, *same_pr), scan(), pool_scan())["open_conditions"], ["lost_pods"], "distinct pull requests")
        # Deadline kills: a verdict either way counts, green is not required.
        kills = [kill(300 + i, 30 + i, T0 - timedelta(hours=4, minutes=5 * i)) for i in range(3)]
        self.assertEqual(self.judge(data(*kills), scan(), pool_scan())["open_conditions"], ["deadline_kill"])
        reds = [graded(400 + i, 40 + i, T0 - timedelta(minutes=30 * i), verdict="RED") for i in range(3)]
        self.assertNotIn("deadline_kill", self.judge(data(*kills, *reds), scan(), pool_scan())["open_conditions"], "three reds with a verdict end the kills (and open a break of their own)")

    def test_a_project_the_reconcile_holds_is_being_applied_not_drifted(self):
        green = data(*(run(100 + i, 10 + i, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)))
        three = {project(i): [DRIFT_ROLE] for i in (1, 2, 3)}
        at = T0 - timedelta(minutes=5)
        holds = {project(1): {"owner": "fleet-reconcile", "state": "reconciling", "since": health.iso(at - timedelta(minutes=20))}, project(2): {"owner": "pull-kube-agents-smoke-test-123", "state": "busy", "since": health.iso(at)}}
        # Held by the reconcile at a read 10 minutes before the scan: project 1 is not counted, 2 and 3 fire.
        out = health.adjudicate(green, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at - timedelta(minutes=10), held=holds))
        self.assertEqual((out["condition"], out["incident"]["projects"], out["fixture_state"]["applying"]), ("fixture_drift", [project(2), project(3)], [project(1)]))
        self.assertIn(f"{project(1)} is being applied by the fleet reconcile (Boskos hold near the 23:55 UTC scan); its fixture-state reading is not counted", out["evidence"])
        # Every drifted project held: nothing fires, the block still shows the drift.
        all_held = {p: {"owner": "fleet-reconcile", "state": "reconciling", "since": ""} for p in three}
        quiet = health.adjudicate(green, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at, held=all_held))
        self.assertEqual((quiet["state"], quiet["fixture_state"]["drifted"], quiet["fixture_state"]["applying"]), ("GREEN", three, sorted(three)))
        # A read more than the hold window away from the scan says nothing about it.
        stale_hold = health.adjudicate(green, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at - timedelta(minutes=70), held=all_held))
        self.assertEqual(stale_hold["condition"], "fixture_drift")
        # No artifact, or no `held` in it: as before.
        self.assertEqual(health.adjudicate(green, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))["condition"], "fixture_drift")
        # Held around the previous scan: last scan's reading cannot make this one a repeat.
        prev_doc = {"fixture_holds": {"scanned_at": health.iso(at - timedelta(hours=1)), "applying": sorted(three), "applying_previous": []}, "state": "GREEN"}
        not_yet = health.adjudicate(green, T0, prev_doc, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))
        self.assertEqual((not_yet["state"], not_yet["fixture_state"]["applying_previous"]), ("GREEN", sorted(three)))
        self.assertEqual(not_yet["fixture_holds"], {"scanned_at": health.iso(at), "applying": [], "applying_previous": sorted(three)})
        # The next tick reads the same scan: the previous scan's holds come from the last tick's applying_previous, not its applying.
        same_scan = {"fixture_holds": {"scanned_at": health.iso(at), "applying": [], "applying_previous": sorted(three)}, "state": "GREEN"}
        self.assertEqual(health.adjudicate(green, T0, same_scan, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))["state"], "GREEN")
        # A tick that read neither this scan nor the one before (an hour of lost ticks) says nothing about the previous scan's holds.
        lost = {"fixture_holds": {"scanned_at": health.iso(at - timedelta(hours=2)), "applying": sorted(three), "applying_previous": sorted(three)}, "state": "GREEN"}
        self.assertEqual(health.adjudicate(green, T0, lost, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))["condition"], "fixture_drift")
        # A hold an earlier tick on this scan saw still covers the project once the next hourly read shows it released.
        carried = {"fixture_holds": {"scanned_at": health.iso(at), "applying": [project(1)], "applying_previous": []}, "state": "GREEN"}
        kept = health.adjudicate(green, T0, carried, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))
        self.assertEqual((kept["incident"]["projects"], kept["fixture_state"]["applying"]), ([project(2), project(3)], [project(1)]))
        # A tick that read no scan publishes no block but carries the memory, so the tick after it still knows.
        blind = health.adjudicate(green, T0, carried, health.Roster.fixed(ADMITTED), fixture_state_doc=None, pool_pressure=pressure(window_end=at))
        self.assertEqual((blind["fixture_state"], blind["fixture_holds"]), (None, carried["fixture_holds"]))
        after_blind = health.adjudicate(green, T0, blind, health.Roster.fixed(ADMITTED), fixture_state_doc=scan(drifted=three, previous=three, at=at), pool_pressure=pressure(window_end=at))
        self.assertEqual(after_blind["incident"]["projects"], [project(2), project(3)])
        self.assertIsNone(health.adjudicate(green, T0, None, health.Roster.fixed(ADMITTED), fixture_state_doc=None)["fixture_holds"])
        # The two halves of the contract name the holder the same way.
        self.assertEqual((pool_pressure.HELD_KEY_OWNER, pool_pressure.HELD_KEY), (health.POOL_HELD_OWNER_KEY, health.POOL_HELD_KEY))

    def test_a_clean_fresh_scan_clears_and_an_unread_one_does_not(self):
        green = data(*(run(100 + i, 10 + i, T0 - timedelta(minutes=30 * i), tasks=broken_tasks(set())) for i in range(3)))
        self.assertEqual(self.judge(green, scan(), pool_scan())["open_conditions"], [])
        for unread in (None, scan(at=T0 - timedelta(hours=4)), scan(checked=set())):
            self.assertEqual(self.judge(green, unread, pool_scan())["open_conditions"], ["fixture_drift"])
        self.assertEqual(self.judge(green, scan(), None)["open_conditions"], ["pool_drift"])
        skipped = scan(checked={project(i) for i in range(1, 30)})
        self.assertEqual(self.judge(green, skipped, pool_scan())["open_conditions"], ["fixture_drift"], "a project the scan skipped may be the incident's")
        selected = pool_scan()
        selected[health.POOL_SCAN.module.KEY_SCOPE] = health.POOL_SCAN.module.SCOPE_SELECTED
        self.assertEqual(self.judge(green, scan(), selected)["open_conditions"], ["pool_drift"], "a hand run over a few projects clears nothing")


# A stored-report miss's reason ends with the finding ids its document held
# (bench/kube_agents_bench/verifiers.py stored_ids_note). An id can hold
# `rate-limit`, which STORM_REASON_RE reads as a rate-limited run.
STORED_IDS_MISS = (
    "VerificationCorrectness=0.0 (floor 1.0) -- the-report: no_forge/local: no finding in its document has an "
    "id containing ['blocking-pdb.'] (its finding ids: no-pdb.seeded-a.shop.deployment-rate-limiter, "
    "probes-liveness.seeded-a.shop.deployment-rate-limiter)"
)


class StoredIdsNoteTest(unittest.TestCase):
    def test_an_id_in_the_note_is_not_read_as_the_harness_wording(self):
        for reason in (STORED_IDS_MISS, STORED_IDS_MISS[: STORED_IDS_MISS.index("rate-limiter") + len("rate-limiter")], STORED_IDS_MISS.replace("(its finding ids: no-pdb", "(its finding ids: rate-limit-pool")):
            self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "fail", reason)

    def test_an_empty_document_note_is_taken_out_too(self):
        reason = "VerificationCorrectness=0.0 (floor 1.0) -- x: no finding in its document has an id containing ['a'] (its document holds no finding)"
        self.assertEqual(health.STORED_IDS_NOTE_RE.sub("", reason), reason[: reason.index(" (its document")])

    def test_the_harness_wording_outside_the_note_still_reads_as_a_storm(self):
        storm = "the agent's model call hit a rate limit (HTTP 429) before it answered" + STORED_IDS_MISS[STORED_IDS_MISS.index(" (its finding ids"):]
        self.assertEqual(health.rep_kind({"result": "fail", "reason": storm}), "storm")

    def test_the_note_is_the_one_the_bench_writes(self):
        source = (pathlib.Path(__file__).resolve().parents[1] / "bench" / "kube_agents_bench" / "verifiers.py").read_text(encoding="utf-8")
        self.assertIn('" (its finding ids: ', source)
        self.assertIn('" (its document holds no finding)"', source)


class StormFromHarnessTextTest(unittest.TestCase):
    """#9554: in a graded reason, the report and ledger verifiers' expectation lists and the check names are not read for storm wording."""

    P = "VerificationCorrectness=0.0 (floor 1.0) -- "
    GITOPS = P + "triage-names-the-drifted-key: required phrases absent from the report: ['rate-limit-per-minute']"
    LEASE = (
        P + "the-ledger-names-the-storm: required phrases absent from no finding of check "
        "'apiserver-429-rate-limit' in evals-36-infra#12: ['rate-limit-per-minute']"
    )

    def kind(self, reason):
        return health.rep_kind({"result": "fail", "reason": reason})

    def test_a_miss_on_a_case_that_expects_rate_limit_wording_is_a_fail(self):
        for reason in (self.GITOPS, self.LEASE, self.P + "c: required phrases absent from the body of evals#1: ['http 429']"):
            self.assertEqual(self.kind(reason), "fail", reason)

    def test_an_echo_of_the_agents_own_reply_is_still_read(self):
        """What the gateway would post is the agent's output, even when it holds a label-like phrase."""
        for echo in (
            "reply-gate: the gateway would post the reply: 'Model call failed: HTTP 429 RESOURCE_EXHAUSTED'",
            "r: the gateway would post the reply: \"x (required phrases absent from the report: ['x']) HTTP 429\"",
            "r: the gateway would post the reply: 'a; required phrases absent from the report: [\"rate limit hit\"]'",
        ):
            self.assertEqual(self.kind(self.P + echo), "storm", echo)

    def test_an_expectation_a_trim_cut_off_is_dropped_to_the_end(self):
        for cut in (128, len(self.GITOPS) - 3, len(self.LEASE) - 3):
            reason = (self.GITOPS if cut < len(self.GITOPS) else self.LEASE)[:cut]
            self.assertEqual(self.kind(reason), "fail", reason)

    def test_a_list_element_with_an_apostrophe_is_read_as_python_writes_it(self):
        mixed = self.P + "triage: required phrases absent from the report: [\"the agent's key\", 'rate-limit-per-minute']"
        self.assertEqual(self.kind(mixed), "fail")

    def test_prose_apostrophes_do_not_hide_unquoted_storm_wording(self):
        prose = self.P + "a: the agent's reply was empty; b: the model call answered HTTP 429; c: it didn't name the key"
        self.assertEqual(self.kind(prose), "storm")

    def test_a_dropped_list_does_not_take_the_next_clause_with_it(self):
        nested = self.P + "a: required phrases absent from the report: [\"result of check 'xx'\"]; b: HTTP 429 RESOURCE_EXHAUSTED"
        self.assertEqual(self.kind(nested), "storm")

    def test_a_check_name_is_what_the_case_wrote(self):
        self.assertEqual(self.kind(self.P + "reply-names-the-rate-limit: required phrases absent from the report: ['x']"), "fail")

    def test_a_known_label_whose_list_does_not_parse_stays_visible_and_is_counted(self):
        for broken in ("[rate-limit]", "[{[]}]"):
            before = health.EXPECTATION_PARSE_FAILURES["count"]
            reason = self.P + "t: required phrases absent from the report: " + broken
            self.assertEqual(self.kind(reason), "storm" if "rate" in broken else "fail", reason)
            self.assertEqual(health.EXPECTATION_PARSE_FAILURES["count"], before + 1)

    def test_a_prose_apostrophe_does_not_open_a_literal(self):
        """A ledger surface's possessive, and an earlier clause's `agent's`, are prose."""
        for reason in (
            self.P + "l: required phrases absent from the 3 finding id(s) in evals#1's audit block: ['apiserver-429-rate-limit.seeded-a']",
            self.P + "a: the agent's reply was empty; triage: required phrases absent from the report: ['rate-limit-per-minute']",
        ):
            self.assertEqual(self.kind(reason), "fail", reason)

    def test_a_token_after_a_verifiers_own_join_is_not_a_check_name(self):
        """Only a lowercase case-entry name is dropped; harness wording that looks like `TOKEN: ` stays."""
        self.assertEqual(self.kind(self.P + "reply-gate: reply failed check; RESOURCE_EXHAUSTED: model quota exceeded"), "storm")

    def test_a_check_name_a_trim_cut_before_its_colon_is_dropped(self):
        whole = self.P + "c1: required phrases absent from the report: ['0123456789']; apiserver-429-rate-limit: required phrases absent from the report: ['x']"
        self.assertEqual(self.kind(whole), "fail")
        for cut in (128, 129, 130):
            self.assertEqual(self.kind(whole[:cut]), "fail", whole[:cut][-30:])

    def test_an_ungraded_reason_is_read_whole(self):
        harness = "the agent's model call hit 'rate limit' (HTTP 429) before it answered"
        self.assertEqual(self.kind(harness), "storm")



class CaseSpanTest(unittest.TestCase):
    """The adjudicator reads the case spans the collector recorded, as the run page does (#9885)."""

    GRADED = "VerificationCorrectness=0.5 (floor 1.0) -- "

    def test_a_marked_storm_worded_expectation_is_a_fail_and_the_agents_storm_still_a_storm(self):
        case = f"{self.GRADED}cap: required phrases absent from the report: ['http 429 seen']"
        spans = [[len(self.GRADED), len(self.GRADED) + 3], [len(case) - len("['http 429 seen']"), len(case)]]
        self.assertEqual(health.rep_kind({"result": "fail", "reason": case, "case_spans": spans}), "fail")
        agent = f"{self.GRADED}reply: the gateway would post the reply: 'http 429'"
        self.assertEqual(health.rep_kind({"result": "fail", "reason": agent, "case_spans": [[len(self.GRADED), len(self.GRADED) + 5]]}), "storm")

    def test_only_the_spans_keep_a_marked_storm_phrase_out_of_the_storm_read(self):
        # Wording no label parsing knows: only the span hides the case's phrase, so a
        # health that ignored the spans would read a storm where the run page reads a fail.
        reason = f"{self.GRADED}cap: the reply did not name the expected cause: 'http 429 from the node pool'"
        start = reason.index("'http")
        rep = {"result": "fail", "reason": reason, "case_spans": [[start, len(reason)]]}
        self.assertEqual(health.rep_kind(rep), "fail")
        self.assertEqual(classify.rep_kind(rep), "fail")
        self.assertEqual(health.rep_kind({"result": "fail", "reason": reason}), "storm", "without the span it is the storm wording it reads as")

    def test_a_trimmed_fixture_keeps_the_spans_inside_its_cut(self):
        reason = "x" * 120 + "['rate-limit']"
        rep = health._trimmed_rep({"result": "fail", "reason": reason, "case_spans": [[0, 3], [120, len(reason)], [200, 210]]})
        self.assertEqual(rep["reason"], reason[: health.TRIM_REASON_CHARS])
        self.assertEqual(rep["case_spans"], [[0, 3], [120, health.TRIM_REASON_CHARS]])
        self.assertNotIn("case_spans", health._trimmed_rep({"result": "fail", "reason": "plain"}))
        for junk in (["x"], [[1]], [[1, 2, 3]], [None], 5, "ab", None):
            self.assertNotIn("case_spans", health._trimmed_rep({"result": "fail", "reason": "plain text", "case_spans": junk}), junk)
            self.assertEqual(health.rep_kind({"result": "fail", "reason": "plain text", "case_spans": junk}), "fail", junk)


if __name__ == "__main__":
    unittest.main()
