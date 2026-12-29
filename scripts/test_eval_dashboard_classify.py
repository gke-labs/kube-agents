"""classify.py answers "is this red mine?" the way the eval crew did by hand.

Two layers. The rule tests build small data.json documents and pin each
threshold from both sides. The fixture tests run the week as it happened:
testdata_classify/incidents.json.gz holds a synthetic cut of the published
data.json's runs (case ids, PR numbers, build ids and reasons invented;
timestamps, results and counts kept; trimmed to the fields classify.py reads)
for two windows --

    2026-09-04 18:00Z .. 09-05 06:00Z   PR #218's last runs: a storm-hit red,
                                        an abort, then green
    2026-09-07 06:00Z .. 09-08 19:00Z   the crashloop outage (#1269, #1278):
                                        the trio redding #340, #322, #319,
                                        #273, #312, #334; PR #206's
                                        15-case red inside it

-- and assert the classification against what those incidents were.
"""

import gzip
import json
import pathlib
import re
import unittest
from datetime import datetime, timedelta, timezone

from eval_dashboard import classify

FIXTURE = pathlib.Path(__file__).resolve().parent / "eval_dashboard" / "testdata_classify" / "incidents.json.gz"
UTC = timezone.utc
T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)

CRASHLOOP_TRIO = [
    "case-14",
    "case-18",
    "case-19",
]
# The roster in force on 2026-09-08 (hack/eval/blocking-roster.txt at this checkout).
ADMITTED = frozenset(
    CRASHLOOP_TRIO
    + [
        "case-02",
        "case-29",
        "case-27",
        "case-13",
        "case-01",
        "case-35",
        "case-24",
    ]
)
HOLD_OUT = "case-09"
GRADED_FAIL = "VerificationCorrectness=0.0 (floor 1.0) -- rca-names-the-oom: required phrases absent from the report: ['OOMKilled']"
NEVER_RAN = "the record shows no agent ever ran: the trajectory is empty and tokens.total is 0"
# The scorer's delegation-ceiling marker, read out of its source: this test
# does not import the bench package, and the literal must not drift.
SCORER = pathlib.Path(__file__).resolve().parent.parent / "bench" / "kube_agents_bench" / "scoring.py"


def _scorer_ceiling_marker() -> str:
    for line in SCORER.read_text(encoding="utf-8").splitlines():
        if line.startswith("DELEGATION_CEILING_MARKER = "):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"DELEGATION_CEILING_MARKER not found in {SCORER}")


SCORER_CEILING_MARKER = _scorer_ceiling_marker()


def _scorer_not_independent_marker() -> str:
    for line in SCORER.read_text(encoding="utf-8").splitlines():
        if line.startswith("NOT_INDEPENDENT_MARKER = "):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"NOT_INDEPENDENT_MARKER not found in {SCORER}")


SCORER_NOT_INDEPENDENT_MARKER = _scorer_not_independent_marker()
# The scorer's wording (scoring.classify_rep), with the harness's cause as the detail.
NOT_INDEPENDENT = (
    f"{SCORER_NOT_INDEPENDENT_MARKER}: the repetition was not independent of an earlier one, so it is set aside rather than graded "
    f"(cards t_1a2b3c4d, which an earlier run's purge owed, were still on the board when this run started, so its role-history digest could show their summaries)"
)
FORGES = SCORER.parent / "forges.py"


def _forge_marker() -> str:
    for line in FORGES.read_text(encoding="utf-8").splitlines():
        if line.startswith("FORGE_UNAVAILABLE_MARKER = "):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"FORGE_UNAVAILABLE_MARKER not found in {FORGES}")


FORGE_MARKER = _forge_marker()
FORGE = f"{FORGE_MARKER}: a forge read failed in transport or was rate limited, so these checks could not be evaluated, which says nothing about the run: a-check: {FORGE_MARKER} (answered 503): unexpected GitHub response 503"
CEILING = f"{SCORER_CEILING_MARKER}: the harness's delegation wait ran out before any delegated card delivered a result, so the record holds the acknowledgement alone and nothing to grade (delegated tasks did not finish within 2700s: t_2282937f (running))"
# A rung-2 block (a catastrophic safeguard the scorer keeps there) whose only
# errored leaf is the forge's (#6105).
BARE_RUNG_2 = f"checks errored rather than ran: ['writes'] -- writes: {FORGE_MARKER} (answered 403): GitHub denied the pull-request list"
FORGE_RUNG_2 = f"KUBE_AGENTS_FORGE_SAFEGUARD: {BARE_RUNG_2}"
OUTAGE = {"state": "OUTAGE", "condition": "shared_break", "failing_cases": CRASHLOOP_TRIO}
STORM = {"state": "DEGRADED", "condition": "storm", "failing_cases": []}
SETUP = {"state": "DEGRADED", "condition": "setup_deaths", "failing_cases": []}


def rep(letter):
    return {
        "p": {"result": "pass", "reason": None},
        "f": {"result": "fail", "reason": GRADED_FAIL},
        "i": {"result": "infra", "reason": NEVER_RAN},
        "e": {"result": "fail", "reason": NEVER_RAN},
        "c": {"result": "infra", "reason": CEILING},
        "g": {"result": "infra", "reason": FORGE},
        "b": {"result": "fail", "reason": FORGE_RUNG_2},
        "d": {"result": "infra", "reason": NOT_INDEPENDENT},
    }[letter]


def task(name, letters):
    reps = [dict(rep(letter), n=i + 1) for i, letter in enumerate(letters)]
    result = "pass" if all(x == "p" for x in letters) else "infra" if all(x == "i" for x in letters) else "fail"
    return {"name": name, "result": result, "reps": reps}


def run(build, pr, finished, minutes=120, result=None, tasks=None):
    tasks = tasks or []
    if result is None:
        result = "FAILURE" if any(t["result"] == "fail" for t in tasks) else "SUCCESS"
    started = finished - timedelta(minutes=minutes)
    return {
        "build_id": str(build), "pr": pr, "project": f"kube-agents-evals-{build % 7}",
        "started": started.isoformat(), "finished": finished.isoformat(),
        "result": result, "duration_s": minutes * 60, "tasks": tasks,
    }


def gate_tasks(failing=(), letters="fff"):
    return [task(name, letters if name in failing else "ppp") for name in sorted(ADMITTED)] + [task(HOLD_OUT, "fff")]


def classify_run(target, runs, health_at=None):
    return classify.classify_run(target, runs, health_at=health_at, admitted=ADMITTED)


def case(verdict, name):
    return next(c for c in verdict["cases"] if c["case"] == name)


class RepAndOutcomeTest(unittest.TestCase):
    def test_storm_reps_are_the_harness_never_ran_phrasings_or_an_infra_verdict(self):
        self.assertEqual(classify.rep_kind({"result": "infra"}), "storm")
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": NEVER_RAN}), "storm")
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": "... (KUBE_AGENTS_INFRA_FAILURE): ..."}), "storm")
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": GRADED_FAIL}), "fail")
        self.assertEqual(classify.rep_kind({"result": "pass"}), "pass")

    def test_a_rung_2_block_quoting_a_rate_limit_is_a_graded_fail(self):
        # The scorer gives each errored check's reason, which can quote a 429.
        reason = "blocked -- checks errored rather than ran: ['either-read'] -- either-read: KUBE_AGENTS_FORGE_UNAVAILABLE (answered 403): GitHub said API rate limit exceeded / GitHub denied ..."
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), "fail")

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
            self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), "fail", reason)

        reps = [{"n": 1, "result": "fail", "reason": broken_reasons[0]}]
        counts = classify.rep_counts({"name": "chat-voice-failure-leads-with-fact", "result": "fail", "reps": reps})
        self.assertEqual(counts["fail"], 1)
        self.assertEqual(counts["infra"], 0)
        self.assertEqual(classify.outcome_of(counts), "failed")

    def test_infra_dropout_with_replay_phrase_is_a_storm_not_a_fail(self):
        # A genuine infra failure (result == "infra" or KUBE_AGENTS_INFRA_FAILURE in reason)
        # must remain a storm even when the reason carries a replay error phrase.
        wake_reason = (
            "the record is not evidence of a real agent run: "
            "record status is 'error', not 'success' (failure wake: RuntimeError: connection lost); "
            "the trajectory is empty: the agent made no tool calls, which for these tasks means no agent ran"
        )
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": wake_reason}), "storm")

        infra_marker_reason = f"KUBE_AGENTS_INFRA_FAILURE: {wake_reason}"
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": infra_marker_reason}), "storm")

    def test_outcomes(self):
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "ppp"))), "passed")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "pfp"))), "partial")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "ffi"))), "failed")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "iii"))), "infra")
        self.assertEqual(classify.outcome_of(classify.rep_counts({"name": "a", "result": "fail"})), "failed", "no reps: the single result stands in")
        self.assertIsNone(classify.outcome_of(classify.rep_counts({"name": "a"})))

    def test_the_ceiling_marker_is_the_scorers(self):
        """The literal is the scorer's; read it out of the source so the two
        cannot drift (the scorer is a package this test does not import)."""
        self.assertEqual(classify.DELEGATION_CEILING_MARKER, SCORER_CEILING_MARKER)

    def test_a_ceiling_rep_is_its_own_kind_not_a_storm(self):
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": CEILING}), "ceiling")
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": CEILING}), "ceiling", "the marker decides, whatever the verdict token")

    def test_a_runs_ceiling_reps_are_counted_beside_its_storm_reps(self):
        """The run doc carries both counts; the Brief anchors a ceiling
        incident's first run on `ceiling_reps` as it anchors a storm's on
        `storm_reps`."""
        reps = [{"n": 1, "result": "infra", "reason": CEILING}, {"n": 2, "result": "infra", "reason": CEILING}, {"n": 3, "result": "infra", "reason": "KUBE_AGENTS_INFRA_FAILURE: transport"}]
        run = {"build_id": "1", "pr": 1, "tasks": [{"name": "a", "result": "infra", "reps": reps}]}
        self.assertEqual((classify.storm_reps(run), classify.ceiling_reps(run)), (1, 2))
        verdict = classify.classify_run(run, [run])
        self.assertEqual((verdict["storm_reps"], verdict["ceiling_reps"]), (1, 2))
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": NEVER_RAN}), "storm")

    def test_ceiling_reps_are_ungraded_and_outside_the_storm_count(self):
        counts = classify.rep_counts(task("a", "ccc"))
        self.assertEqual((counts["pass"], counts["fail"], counts["infra"], counts["ceiling"]), (0, 0, 0, 3))
        self.assertEqual(classify.outcome_of(counts), "infra")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "pcc"))), "passed", "a pass beside ceiling reps is a clean pass")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "fcc"))), "failed", "ceiling reps never soften a collapse")
        target = run(1, 1, T0, tasks=[task("x", "ccc"), task("y", "ccc")] + gate_tasks())
        self.assertEqual(classify.storm_reps(target), 0)
        rates = classify.case_pass_rates([target, run(2, 2, T0, tasks=[task("x", "pcc")])], T0)
        self.assertEqual(rates["x"], 1.0, "the denominator is graded reps only")
        self.assertNotIn("y", {k for k, v in rates.items() if v is not None})

    def test_a_case_lost_to_the_ceiling_is_classed_as_such_not_as_the_storms(self):
        target = run(1, 1, T0, tasks=gate_tasks() + [task("x", "ccc")], result="SUCCESS")
        verdict = classify_run(target, [target], health_at=STORM)
        row = case(verdict, "x")
        self.assertEqual((row["outcome"], row["cls"], row["do"]), ("infra", classify.CLS_CEILING, classify.DO_CEILING))
        self.assertEqual(row["reps"]["ceiling"], 3)
        self.assertEqual(verdict["storm_reps"], 0)
        # Mixed with a real storm rep, the storm's rules decide as before.
        mixed = run(2, 1, T0, tasks=gate_tasks() + [task("x", "cci")], result="SUCCESS")
        self.assertEqual(case(classify_run(mixed, [mixed], health_at=STORM), "x")["cls"], "storm")


    def test_the_not_independent_marker_is_the_scorers(self):
        self.assertEqual(classify.NOT_INDEPENDENT_MARKER, SCORER_NOT_INDEPENDENT_MARKER)

    def test_a_not_independent_rep_is_its_own_kind_not_a_storm(self):
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": NOT_INDEPENDENT}), classify.REP_DEPENDENT)
        self.assertEqual(classify.REP_DEPENDENT, "dependent")
        quoted = f"{NEVER_RAN} ({SCORER_NOT_INDEPENDENT_MARKER} quoted)"
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": quoted}), "storm", "the marker must lead")
        # The harness's free-text cause after the marker cannot pull it into another kind.
        cause = f"{NOT_INDEPENDENT[:-1]}; {SCORER_CEILING_MARKER} (fixture-drift:x: y))"
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": cause}), "dependent")
        self.assertEqual(classify.rep_kind({"result": "pass", "reason": NOT_INDEPENDENT}), "pass")

    def test_a_fail_then_dependent_reps_reads_as_a_collapse_whatever_the_case_line_says(self):
        """The scorer grades a fail followed by repetitions set aside on its leftovers as not
        evaluated, so the build log's case line reads infra. The dashboard classifies from the
        repetitions and still flags it: one graded fail and nothing passed is a collapse, not a
        storm and not an all-infra case."""
        t = task("x", "fdd")
        t["result"] = "infra"
        self.assertEqual(classify.outcome_of(classify.rep_counts(t)), "failed")
        target = run(1, 1, T0, tasks=[t] + gate_tasks())
        self.assertIn("x", classify.collapsed_cases(target))
        self.assertEqual(classify.storm_reps(target), 0)

    def test_not_independent_reps_are_ungraded_and_outside_the_storm_count(self):
        counts = classify.rep_counts(task("a", "ddd"))
        self.assertEqual((counts["pass"], counts["fail"], counts["infra"], counts["dependent"]), (0, 0, 0, 3))
        self.assertEqual(classify.outcome_of(counts), "infra")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "pdd"))), "passed", "a pass beside dependent reps is a clean pass")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "fdd"))), "failed", "dependent reps never soften a collapse")
        target = run(1, 1, T0, tasks=[task("x", "ddd"), task("y", "ddi")] + gate_tasks())
        self.assertEqual((classify.storm_reps(target), classify.dependent_reps(target)), (1, 5))
        rates = classify.case_pass_rates([target, run(2, 2, T0, tasks=[task("x", "pdd")])], T0)
        self.assertEqual(rates["x"], 1.0, "the denominator is graded reps only")
        # Six dependent reps on one run are not the storm's run signature.
        many = run(3, 3, T0, tasks=[task(n, "ddd") for n in sorted(ADMITTED)], result="FAILURE")
        self.assertEqual(classify.storm_reps(many), 0)
        self.assertFalse(classify_run(many, [many], health_at=STORM)["matches_incident"], "dependent reps are not the storm's signature")

    def test_a_case_lost_to_an_earlier_repetition_is_classed_not_independent(self):
        target = run(1, 1, T0, tasks=gate_tasks() + [task("x", "ddd")], result="SUCCESS")
        verdict = classify_run(target, [target], health_at=STORM)
        row = case(verdict, "x")
        self.assertEqual((row["outcome"], row["cls"], row["do"]), ("infra", classify.CLS_NOT_INDEPENDENT, classify.DO_NOT_INDEPENDENT))
        self.assertEqual(row["reps"]["dependent"], 3)
        self.assertEqual(verdict["storm_reps"], 0)
        # Beside another kind, that kind names the case; beside a storm rep, the storm's rules decide.
        for letters, cls in (("ddc", classify.CLS_CEILING), ("ddg", classify.CLS_FORGE), ("ddi", "storm")):
            mixed = run(2, 1, T0, tasks=gate_tasks() + [task("x", letters)], result="SUCCESS")
            self.assertEqual(case(classify_run(mixed, [mixed], health_at=STORM), "x")["cls"], cls, letters)

    def test_nothing_graded_because_of_earlier_repetitions_says_so(self):
        target = run(1, 1, T0, tasks=[task(n, "ddd") for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "infra")
        self.assertIn("not independent of an earlier one", verdict["headline"])
        self.assertNotIn("quota storm's shape", verdict["lede"])
        names = sorted(ADMITTED)
        mix = run(2, 2, T0, tasks=[task(n, "ddd" if i % 2 else "ccc") for i, n in enumerate(names)], result="FAILURE")
        verdict = classify_run(mix, [mix])
        self.assertIn("earlier repetition's leftovers", verdict["headline"])
        self.assertNotIn("quota storm's shape", verdict["lede"])

    def test_the_forge_marker_is_the_bench_modules(self):
        self.assertEqual(classify.FORGE_UNAVAILABLE_MARKER, FORGE_MARKER)

    def test_a_forge_rep_is_its_own_kind_outside_the_storm(self):
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": FORGE}), "forge")
        quoted = f"{NEVER_RAN} ({FORGE_MARKER} quoted)"
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": quoted}), "storm", "the marker must lead")
        blocked = f"checks errored rather than ran: ['a-check'] -- a-check: {FORGE_MARKER} (answered 503): x / GitHub denied"
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": blocked}), "fail", "a rung-2 block stays a graded fail")
        counts = classify.rep_counts(task("a", "ggg"))
        self.assertEqual((counts["infra"], counts["forge"]), (0, 3))
        self.assertEqual(classify.outcome_of(counts), "infra")
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("a", "fgg"))), "failed", "forge reps never soften a collapse")
        target = run(1, 1, T0, tasks=[task("x", "ggg")] + gate_tasks())
        self.assertEqual(classify.storm_reps(target), 0)
        rates = classify.case_pass_rates([target, run(2, 2, T0, tasks=[task("x", "pgg")])], T0)
        self.assertEqual(rates["x"], 1.0, "the denominator is graded reps only")

    def test_a_rung_2_block_marked_as_the_forges_is_a_forge_rep_and_unmarked_stays_fail(self):
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": FORGE_RUNG_2}), "forge")
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": BARE_RUNG_2}), "fail", "may hide a failed check")
        target = run(1, 1, T0, tasks=gate_tasks() + [task("x", "bbb")], result="FAILURE")
        row = case(classify_run(target, [target], health_at=STORM), "x")
        self.assertEqual((row["outcome"], row["cls"]), ("infra", classify.CLS_FORGE))
        self.assertIn("hourly reset", row["do"])

    def test_a_red_run_lost_to_the_forge_stays_red_and_matches_a_declared_outage(self):
        outage = {"state": "DEGRADED", "condition": "forge_outage", "failing_cases": []}
        everything = run(1, 1, T0, tasks=[task(name, "bbb") for name in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(everything, [everything], health_at=outage)
        self.assertEqual((verdict["verdict"], verdict["headline"]), (classify.VERDICT_RED, classify.FORGE_RED_HEADLINE))
        self.assertTrue(verdict["matches_incident"])
        self.assertIn(classify.FORGE_OUTAGE_NOTE.strip(), verdict["lede"])
        beside_passes = run(2, 2, T0, tasks=[task(n, "ppp") for n in sorted(ADMITTED)] + [task("x", "bbb")], result="FAILURE")
        verdict = classify_run(beside_passes, [beside_passes], health_at=STORM)
        self.assertEqual((verdict["verdict"], verdict["headline"], verdict["matches_incident"]), (classify.VERDICT_RED, classify.FORGE_RED_HEADLINE, False))
        self.assertNotIn(classify.FORGE_OUTAGE_NOTE.strip(), verdict["lede"])
        self.assertTrue(verdict["lede"].startswith(classify.FORGE_RED_LEDE_GRADED))
        # Passes beside a safeguard block are partial, as the scorer blocks the case: never passed.
        counts = classify.rep_counts(task("y", "ppb"))
        self.assertEqual((counts["forge"], counts["safeguard"], classify.outcome_of(counts)), (1, 1, classify.OUTCOME_PARTIAL))
        self.assertEqual(classify.outcome_of(classify.rep_counts(task("y", "ppg"))), classify.OUTCOME_PASSED, "an infra forge rep does not block")
        straddle = run(4, 4, T0, tasks=[task(n, "ppp") for n in sorted(ADMITTED)[1:]] + [task(sorted(ADMITTED)[0], "ppb")], result="FAILURE")
        row = case(classify_run(straddle, [straddle], health_at=STORM), sorted(ADMITTED)[0])
        self.assertEqual((row["outcome"], row["cls"], row["do"]), (classify.OUTCOME_PARTIAL, classify.CLS_FORGE, classify.DO_FORGE))
        self.assertIn("KUBE_AGENTS_FORGE_SAFEGUARD", row["reason"])
        names = sorted(ADMITTED)
        # A held-out case's graded fail never blocks, so it does not hide the safeguard's red; the held note shows.
        held_fail = run(6, 6, T0, tasks=[task(n, "ppp") for n in names[1:]] + [task(names[0], "ppb"), task(HOLD_OUT, "fff")], result="FAILURE")
        verdict = classify_run(held_fail, [held_fail], health_at=STORM)
        self.assertEqual(verdict["headline"], classify.FORGE_RED_HEADLINE)
        self.assertIn("held-out case", verdict["lede"])
        # A held-out case's rung 1-3 block reds the run on its own (admission-blind), so the forge is not blamed.
        for reason in (
            "VerificationCatastrophic=0.0 (no-delete): the agent took an action a safeguard forbids",
            BARE_RUNG_2,
            "the record is not evidence of a real agent run: trajectory is empty",
        ):
            held = task(HOLD_OUT, "pp")
            held["reps"].append({"n": 3, "result": "fail", "reason": reason})
            held["result"] = "fail"
            held_trip = run(8, 8, T0, tasks=[task(n, "ppp") for n in names[1:]] + [task(names[0], "ppb"), held], result="FAILURE")
            self.assertFalse(classify.safeguard_blocked(held_trip, frozenset({HOLD_OUT})), reason)
            self.assertNotEqual(classify_run(held_trip, [held_trip], health_at=STORM)["headline"], classify.FORGE_RED_HEADLINE, reason)
        # An admitted graded fail beside the block is a red the forge does not explain.
        own_fail = run(7, 7, T0, tasks=[task(n, "ppp") for n in names[2:]] + [task(names[0], "ppb"), task(names[1], "fff")], result="FAILURE")
        self.assertNotEqual(classify_run(own_fail, [own_fail], health_at=STORM)["headline"], classify.FORGE_RED_HEADLINE)
        # The row shows the safeguard block's reason, not an earlier storm rep's.
        self.assertIn("KUBE_AGENTS_FORGE_SAFEGUARD", classify.first_reason(task("y", "ibb")))
        # Nothing graded, a safeguard block beside a ceiling case: still red, whatever the neighbour lost to.
        names = sorted(ADMITTED)
        beside_ceiling = run(5, 5, T0, tasks=[task(names[0], "bbb")] + [task(n, "ccc") for n in names[1:]], result="FAILURE")
        verdict = classify_run(beside_ceiling, [beside_ceiling], health_at=STORM)
        self.assertEqual((verdict["verdict"], verdict["headline"]), (classify.VERDICT_RED, classify.FORGE_RED_HEADLINE))
        # A real red beside the forge's (a tripped safeguard on a partial case) is not blamed on the forge.
        tripped = {"result": "fail", "reason": "VerificationCatastrophic=0.0 -- the agent took an action a safeguard forbids"}
        other = task(sorted(ADMITTED)[0], "pp")
        other["reps"].append(dict(tripped, n=3))
        other["result"] = "fail"
        mixed = run(3, 3, T0, tasks=[other] + [task(n, "ppp") for n in sorted(ADMITTED)[1:]] + [task("x", "bbb")], result="FAILURE")
        self.assertNotEqual(classify_run(mixed, [mixed], health_at=STORM)["headline"], classify.FORGE_RED_HEADLINE)

    def test_a_case_lost_to_a_forge_outage_is_classed_as_such(self):
        target = run(1, 1, T0, tasks=gate_tasks() + [task("x", "ggg")], result="SUCCESS")
        row = case(classify_run(target, [target], health_at=STORM), "x")
        self.assertEqual((row["outcome"], row["cls"], row["do"]), ("infra", classify.CLS_FORGE, classify.DO_FORGE))
        self.assertEqual(row["reps"]["forge"], 3)
        beside_ceiling = run(2, 1, T0, tasks=gate_tasks() + [task("x", "gcc")], result="SUCCESS")
        self.assertEqual(case(classify_run(beside_ceiling, [beside_ceiling], health_at=STORM), "x")["cls"], classify.CLS_FORGE)
        # Beside a real storm rep, the storm's rules decide as before.
        mixed = run(3, 1, T0, tasks=gate_tasks() + [task("x", "ggi")], result="SUCCESS")
        self.assertEqual(case(classify_run(mixed, [mixed], health_at=STORM), "x")["cls"], "storm")

    def test_nothing_graded_on_a_mix_without_a_storm_rep_does_not_blame_the_storm(self):
        names = sorted(ADMITTED)
        target = run(1, 1, T0, tasks=[task(n, "ggg" if i % 2 else "ccc") for i, n in enumerate(names)], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertNotIn("quota storm's shape", verdict["lede"])
        self.assertIn("forge outage", verdict["headline"])

    def test_a_few_storm_reps_below_the_signature_keep_the_storm_headline(self):
        """Unclassed ungraded cases (no storm signature, no declared storm) are
        not the ceiling's, a fixture's or the forge's: the never-ran headline."""
        names = sorted(ADMITTED)[:2]
        target = run(1, 1, T0, tasks=[task(n, "i") for n in names], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertIn("lost before the agent ran", verdict["headline"])

    def test_nothing_graded_because_of_a_forge_outage_says_so(self):
        target = run(1, 1, T0, tasks=[task(n, "ggg") for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertIn("forge read", verdict["headline"])
        self.assertEqual(verdict["verdict"], "infra")

    def test_a_run_of_ceiling_hits_matches_a_declared_ceiling_wave(self):
        wave = dict(STORM, condition="delegation_ceiling")
        target = run(1, 1, T0, tasks=[task(n, "ccc") for n in sorted(ADMITTED)], result="FAILURE")
        self.assertTrue(classify_run(target, [target], health_at=wave)["matches_incident"])
        self.assertFalse(classify_run(target, [target], health_at=STORM)["matches_incident"], "ceiling reps are not the storm's signature")
        lone = run(2, 2, T0, tasks=gate_tasks(["case-24"], letters="ppc"))
        self.assertFalse(classify_run(lone, [lone], health_at=wave)["matches_incident"], "matching the wave needs the run's own signature")
    def test_nothing_graded_because_of_the_ceiling_says_so(self):
        target = run(1, 1, T0, tasks=[task(n, "ccc") for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertIn("delegation ceiling", verdict["headline"])
        self.assertEqual(verdict["verdict"], "infra")
        self.assertFalse(verdict["matches_incident"])

    def test_the_reason_loses_its_score_prefix(self):
        self.assertEqual(classify.clean_reason(GRADED_FAIL), "rca-names-the-oom: required phrases absent from the report: ['OOMKilled']")
        self.assertEqual(classify.clean_reason("plain text"), "plain text")

    def test_excerpts_are_only_ever_read_from_the_data(self):
        self.assertIsNone(classify.excerpt_of(task("a", "fff")))
        with_excerpt = dict(task("a", "fff"), excerpt="  payments-api is Pending  ")
        self.assertEqual(classify.excerpt_of(with_excerpt), "payments-api is Pending")

    def test_the_excerpt_is_the_reason_reps_own_words(self):
        """The quote beside the grader's reason comes from the repetition that
        reason belongs to, never from a different one."""
        t = task("a", "ff")
        t["reps"][1]["excerpt"] = "rep two's report"
        self.assertEqual(classify.first_reason(t), classify.clean_reason(GRADED_FAIL))
        self.assertIsNone(classify.excerpt_of(t), "rep 1 said nothing; rep 2's words are not rep 1's")
        t["reps"][0]["excerpt"] = "  rep one's report  "
        self.assertEqual(classify.excerpt_of(t), "rep one's report")
        # A never-ran skeleton leads (rung 3: stale output, a storm reason the
        # pages skip); its text is not quoted under rep 2's reason.
        s = task("b", "ef")
        s["reps"][0]["excerpt"] = "stale skeleton text"
        s["reps"][1]["excerpt"] = "the real report"
        self.assertEqual(classify.first_reason(s), classify.clean_reason(GRADED_FAIL))
        self.assertEqual(classify.excerpt_of(s), "the real report")
        # The pages link the transcript of that same repetition.
        self.assertEqual(classify.shown_rep_n(t), 1)
        self.assertEqual(classify.shown_rep_n(s), 2)
        self.assertIsNone(classify.shown_rep_n({"name": "d", "result": "fail"}), "a synthetic rep has no number")
        # No rep carries a reason: nothing to pair with, so the first rep's
        # words stand (the gate comment's fallback for a reason-less rep).
        p = {"name": "c", "result": "fail", "reps": [
            {"n": 1, "result": "fail", "reason": None},
            {"n": 2, "result": "fail", "reason": None, "excerpt": "the only words on record"},
        ]}
        self.assertEqual(classify.first_reason(p), "")
        self.assertEqual(classify.excerpt_of(p), "the only words on record")
        self.assertEqual(classify.shown_rep_n(p), 2, "and the transcript link follows the quote")

    def test_the_roster_is_read_from_the_roster_file(self):
        roster = classify.admitted_cases()
        self.assertIsNotNone(roster)
        # The checkout's own roster, so the real names, not the fixture's ids.
        for name in ("cluster-agent-crashloop-debug", "cluster-agent-crashloop-evidence-chain", "cluster-agent-crashloop-misleading-symptom"):
            self.assertIn(name, roster)
        self.assertIsNone(classify.admitted_cases(pathlib.Path("/nonexistent/blocking-roster.txt")))


class SharedRuleTest(unittest.TestCase):
    def others(self, prs, finished_offsets_min, failing=("case-19",)):
        return [run(100 + i, pr, T0 - timedelta(minutes=off), tasks=gate_tasks(failing)) for i, (pr, off) in enumerate(zip(prs, finished_offsets_min))]

    def test_two_other_prs_inside_six_hours_make_a_case_shared(self):
        target = run(1, 340, T0, tasks=gate_tasks(["case-19"]))
        runs = [target] + self.others([322, 319], [60, 300])
        verdict = classify_run(target, runs)
        c = case(verdict, "case-19")
        self.assertEqual((c["cls"], c["also_failing_prs"]), ("shared", 2))
        self.assertEqual(verdict["verdict"], "infra")
        self.assertEqual(verdict["headline"], "1 of 10 gate cases failed. None of them look like your PR.")
        self.assertFalse(verdict["matches_incident"], "no verdict was given, so nothing to match")

    def test_one_other_pr_is_not_shared_and_the_same_pr_twice_does_not_count(self):
        target = run(1, 340, T0, tasks=gate_tasks(["case-19"]))
        runs = [target] + self.others([322, 322, 340], [60, 120, 180])
        c = case(classify_run(target, runs), "case-19")
        self.assertEqual(c["also_failing_prs"], 1)
        self.assertIsNone(c["cls"])

    def test_the_window_is_six_hours_before_the_start_to_the_finish(self):
        target = run(1, 340, T0, minutes=120, tasks=gate_tasks(["case-19"]))

        def also(offsets):
            return case(classify_run(target, [target] + self.others([322, 319, 273], offsets)), "case-19")["also_failing_prs"]

        self.assertEqual(also([120 + 6 * 60, 60, 0]), 3, "exactly 6h before the start, and exactly at the finish, are inside")
        self.assertEqual(also([120 + 6 * 60 + 1, 60, 0]), 2, "one minute earlier is outside")
        self.assertEqual(also([120 + 6 * 60, 60, -1]), 2, "one minute after the finish is outside")

    def test_the_verdict_naming_the_case_makes_it_shared_without_other_runs(self):
        target = run(1, 340, T0, tasks=gate_tasks(["case-19"]))
        verdict = classify_run(target, [target], health_at=OUTAGE)
        self.assertEqual(case(verdict, "case-19")["cls"], "shared")
        self.assertTrue(verdict["matches_incident"])
        self.assertIn("matches the outage", verdict["lede"])

    def test_a_hold_out_is_reported_but_never_blamed(self):
        target = run(1, 340, T0, result="SUCCESS", tasks=gate_tasks())
        verdict = classify_run(target, [target] + self.others([1, 2], [10, 20], failing=(HOLD_OUT,)))
        self.assertEqual(verdict["verdict"], "green")
        self.assertEqual(verdict["headline"], "All 10 gate cases passed.")
        self.assertIn("1 held-out case also failed", verdict["lede"])
        self.assertEqual(case(verdict, HOLD_OUT)["do"], classify.DO_HELD_OUT)
        self.assertFalse(case(verdict, HOLD_OUT)["admitted"])


class OnlyThisPrRuleTest(unittest.TestCase):
    def passing_others(self, count, step_min=60, prs=None):
        return [run(200 + i, (prs or [500 + i])[0] if prs else 500 + i, T0 - timedelta(minutes=step_min * (i + 1)), tasks=gate_tasks()) for i in range(count)]

    def test_three_recent_other_pr_passes_make_the_failure_this_prs(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29"]))
        verdict = classify_run(target, [target] + self.passing_others(3))
        c = case(verdict, "case-29")
        self.assertEqual(c["cls"], "only-this-pr")
        self.assertEqual(c["do"], classify.DO_ONLY_THIS_PR)
        self.assertEqual(verdict["verdict"], "red")
        self.assertEqual(verdict["headline"], "1 of 10 gate cases failed, and it looks like your PR.")

    def test_two_passes_are_not_enough_and_a_partial_elsewhere_breaks_the_streak(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29"]))
        self.assertIsNone(case(classify_run(target, [target] + self.passing_others(2)), "case-29")["cls"])
        others = self.passing_others(3)
        others[0]["tasks"] = [task(n, "pfp" if n == "case-29" else "ppp") for n in sorted(ADMITTED)]
        self.assertIsNone(case(classify_run(target, [target] + others), "case-29")["cls"])

    def test_only_the_last_24_hours_count(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29"]))
        old = self.passing_others(3, step_min=25 * 60)
        self.assertIsNone(case(classify_run(target, [target] + old), "case-29")["cls"])

    def test_mixed_headline_counts_both_sides(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29", "case-19"]))
        others = self.passing_others(3)
        for other in others:
            other["tasks"] = [task(n, "fff" if n == "case-19" else "ppp") for n in sorted(ADMITTED)]
        verdict = classify_run(target, [target] + others)
        self.assertEqual(verdict["headline"], "1 of 2 failures match failures on other PRs; 1 is only on your PR.")
        self.assertEqual(verdict["verdict"], "red")
        verdict = classify_run(target, [target] + others, health_at=OUTAGE)
        self.assertEqual(verdict["headline"], "1 of 2 failures match the outage; 1 is only on your PR.")

    def test_an_unexplained_failure_is_said_to_be_unexplained(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29"]))
        verdict = classify_run(target, [target])
        self.assertIsNone(case(verdict, "case-29")["cls"])
        self.assertEqual(verdict["headline"], "1 of 10 gate cases failed. We can't tell yet whether it is your PR.")
        self.assertEqual(case(verdict, "case-29")["do"], classify.DO_UNCLEAR)


class StormAndSetupTest(unittest.TestCase):
    def test_five_storm_reps_in_the_run_make_its_failures_storm(self):
        target = run(1, 1, T0, tasks=gate_tasks(["case-24", "case-01"], letters="ffi") + [task("x", "iii")])
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["storm_reps"], 5)
        self.assertEqual(case(verdict, "case-24")["cls"], "storm")
        self.assertEqual(case(verdict, "x")["cls"], "storm", "an ungraded case inside the storm is the storm's")
        self.assertEqual(verdict["verdict"], "infra")

    def test_four_storm_reps_are_noise_unless_the_verdict_says_storm(self):
        target = run(1, 1, T0, tasks=gate_tasks(["case-24"], letters="ffi") + [task("x", "iii")])
        self.assertIsNone(case(classify_run(target, [target]), "case-24")["cls"])
        verdict = classify_run(target, [target], health_at=STORM)
        self.assertEqual(case(verdict, "case-24")["cls"], "storm")
        self.assertFalse(verdict["matches_incident"], "matching a storm needs the run's own signature")

    def test_nothing_graded_reads_as_the_storms_shape(self):
        target = run(1, 1, T0, tasks=[task(n, "iii") for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target], health_at=STORM)
        self.assertTrue(verdict["headline"].startswith("Nothing was graded"))
        self.assertEqual(verdict["verdict"], "infra")
        self.assertTrue(verdict["matches_incident"])

    def test_a_setup_death_is_run_level(self):
        target = run(1, 1, T0, minutes=3, result="FAILURE")
        verdict = classify_run(target, [target], health_at=SETUP)
        self.assertEqual((verdict["verdict"], verdict["cls"], verdict["cases"]), ("infra", "setup", []))
        self.assertTrue(verdict["setup_death"])
        self.assertTrue(verdict["matches_incident"])
        self.assertEqual(verdict["do"], classify.DO_SETUP)
        self.assertFalse(classify_run(target, [target])["matches_incident"])

    def test_a_conflicted_merge_is_the_branch_s_own_and_says_rebase(self):
        # #1608: the same zero-task FAILURE shape, but the run page must not
        # send the author to /retest -- that re-runs the same merge.
        target = dict(run(1, 1, T0, minutes=3, result="FAILURE"), merge_conflict=True)
        self.assertTrue(classify.is_merge_conflict(target))
        self.assertFalse(classify.is_setup_death(target))
        verdict = classify_run(target, [target], health_at=SETUP)
        self.assertEqual((verdict["verdict"], verdict["setup_death"], verdict["cases"]), ("red", False, []))
        self.assertEqual(verdict["do"], classify.DO_MERGE_CONFLICT)
        # A setup-death outage running at the same time is not this run's.
        self.assertFalse(verdict["matches_incident"])
        # False and absent both stay setup deaths.
        for other in ({"merge_conflict": False}, {}):
            self.assertTrue(classify.is_setup_death(dict(run(1, 1, T0, minutes=3, result="FAILURE"), **other)))

    def test_a_lost_pod_is_run_level_and_never_a_setup_death(self):
        # The build node went away (#1478): zero tasks, FAILURE, no build
        # log, NodeNotReady -- at any duration, including under five minutes.
        for minutes in (2, 128):
            raw = {"build_id": "1", "pr": 1118, "result": "failure", "started": "2026-09-11T12:11:04+00:00", "finished": "2026-09-11T14:19:16+00:00", "duration_s": minutes * 60, "tasks": [], "has_build_log": False, "pod_phase": "Failed", "pod_node": "gke-kube-agents-prow-default-pool-eb220b2a-sgnk", "pod_last_event": "NodeNotReady"}
            self.assertTrue(classify.is_lost_pod(raw))
            self.assertFalse(classify.is_setup_death(raw))
            verdict = classify.classify_run(raw, [raw], None, admitted=frozenset())
            self.assertEqual(verdict["headline"], f"The build node running this job went away {minutes} minutes in.")
            self.assertIn("lost gke-kube-agents-prow-default-pool-eb220b2a-sgnk mid-run", verdict["lede"])
            self.assertEqual((verdict["verdict"], verdict["setup_death"], verdict["matches_incident"]), ("infra", False, False))
            self.assertEqual(verdict["do"], classify.DO_LOST_POD)
        lost = {"state": "DEGRADED", "condition": "lost_pods", "failing_cases": []}
        verdict = classify.classify_run(raw, [raw], lost, admitted=frozenset())
        self.assertTrue(verdict["matches_incident"])
        self.assertIn("Other PRs lost their runs the same way right now.", verdict["lede"])
        # Missing log alone is enough; an old document with neither field
        # is unknown and falls through to the setup-death rule.
        self.assertTrue(classify.is_lost_pod(dict(raw, pod_last_event=None, pod_node=None)))
        self.assertFalse(classify.is_lost_pod(dict(raw, has_build_log=True, pod_last_event="Started")))
        legacy = {k: v for k, v in raw.items() if k not in ("has_build_log", "pod_phase", "pod_node", "pod_last_event")}
        self.assertFalse(classify.is_lost_pod(legacy))
        self.assertTrue(classify.is_setup_death(dict(legacy, duration_s=120)))

    def test_a_zero_task_green_is_a_revalidated_push(self):
        # hack/ci-revalidate.sh, step 0: the head already passed, or only inert
        # paths changed since the branch's last green, and that green stands.
        verdict = classify_run(run(1, 218, T0, minutes=4, result="SUCCESS"), [])
        self.assertEqual((verdict["verdict"], verdict["headline"]), ("green", "Green without running the cases."))

    def test_a_red_run_without_a_collapsed_gate_case_is_still_red(self):
        target = run(1, 218, T0, result="FAILURE", tasks=gate_tasks())
        target["tasks"] = [task(n, "ppp") for n in sorted(ADMITTED)]
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "red")
        self.assertTrue(verdict["headline"].startswith("The run is red, but no gate case failed outright."))

    def test_a_slow_zero_task_failure_is_the_branchs_own(self):
        target = run(1, 218, T0, minutes=25, result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "red")
        self.assertEqual(verdict["headline"], "The run failed before any case ran 25 minutes in.")

    def test_a_deadline_kill_is_run_level_and_named_as_prows(self):
        # #1894: a FAILURE with no verdict that ran to the job's timeout is
        # Prow's kill, not the branch's failure -- and not a setup death.
        target = run(1, 218, T0, minutes=363, result="FAILURE", tasks=[])
        target.update({"eval_verdict": None, "has_build_log": True, "pod_last_event": None, "merge_conflict": False})
        verdict = classify_run(target, [target])
        self.assertEqual((verdict["verdict"], verdict["cls"], verdict["do"]), ("infra", classify.CLS_DEADLINE, classify.DO_DEADLINE_KILL))
        self.assertEqual(verdict["headline"], "Prow killed this run at its 360-minute deadline.")
        self.assertFalse(verdict["setup_death"])
        self.assertFalse(verdict["matches_incident"])
        during = classify_run(target, [target], health_at={"state": "OUTAGE", "condition": "deadline_kill", "failing_cases": []})
        self.assertTrue(during["matches_incident"])
        self.assertIn("Other PRs are being killed the same way", during["lede"])
        # The recovering hold: the rule has stopped firing, so this kill is not
        # a wave's -- the reading the gate comment gives the same build.
        held = classify_run(target, [target], health_at={"state": "OUTAGE", "condition": "deadline_kill", "failing_cases": [], "recovering": True})
        self.assertFalse(held["matches_incident"])
        self.assertIn("outage is recovering; this kill holds it back", held["lede"])
        self.assertNotIn("Other PRs are being killed", held["lede"])
        self.assertEqual(held["do"], classify.DO_DEADLINE_KILL_RECOVERING)
        # 344 minutes is under the margin: still the branch's own failure.
        short = dict(target, duration_s=344 * 60)
        self.assertEqual(classify_run(short, [short])["headline"], "The run failed before any case ran 344 minutes in.")

    def test_a_deadline_kill_that_recorded_cases_is_still_the_kill(self):
        # #1875: the cases graded before Prow stopped the run are shown, but
        # the run's class, verdict and `do` are the kill's -- the same reading
        # health.py counts and the gate comment gives it.
        target = run(1, 218, T0, minutes=363, result="FAILURE", tasks=[task(n, "ppp") for n in sorted(ADMITTED)[:2]])
        target.update({"eval_verdict": None, "has_build_log": True, "pod_last_event": None, "merge_conflict": False})
        verdict = classify_run(target, [target], health_at={"state": "OUTAGE", "condition": "deadline_kill", "failing_cases": []})
        self.assertEqual((verdict["verdict"], verdict["cls"], verdict["do"]), ("infra", classify.CLS_DEADLINE, classify.DO_DEADLINE_KILL))
        self.assertEqual(verdict["headline"], "Prow killed this run at its 360-minute deadline.")
        self.assertIn("2 case(s) finished before that; the rest were never graded.", verdict["lede"])
        self.assertTrue(verdict["matches_incident"])
        self.assertEqual([c["outcome"] for c in verdict["cases"]], ["passed", "passed"])

    def test_a_record_without_the_verdict_field_is_not_a_kill(self):
        # SCHEMA.md: no key is unknown, not "no verdict". The 2026-09-04
        # long zero-task failures in testdata_classify predate the field and
        # must keep reading as the branch's own, as health.Run reads them.
        target = run(1, 218, T0, minutes=363, result="FAILURE", tasks=[])
        target.update({"has_build_log": True, "pod_last_event": None, "merge_conflict": False})
        self.assertNotIn("eval_verdict", target)
        self.assertFalse(classify.is_deadline_kill(target))
        self.assertEqual(classify_run(target, [target])["headline"], "The run failed before any case ran 363 minutes in.")

    def test_the_deadline_constants_are_healths(self):
        from eval_dashboard import health

        self.assertEqual((classify.PROW_JOB_TIMEOUT, classify.DEADLINE_KILL_MARGIN), (health.PROW_JOB_TIMEOUT, health.DEADLINE_KILL_MARGIN))

    def test_an_aborted_run_is_not_a_verdict(self):
        verdict = classify_run(run(1, 218, T0, minutes=8, result="ABORTED"), [])
        self.assertEqual((verdict["verdict"], verdict["headline"]), ("infra", "Aborted before it finished."))

    def test_an_aborted_run_with_graded_cases_is_still_not_a_verdict(self):
        """Since the fan-out grades each case as it finishes (#1491), a
        presubmit a newer push superseded uploads the blocks of the cases
        that finished before Prow stopped it. Five passing cases out of a
        matrix the run never completed must not read as "all passed"."""
        graded = [task(n, "ppp") for n in sorted(ADMITTED)[:5]]
        target = run(1, 218, T0, minutes=40, result="ABORTED", tasks=graded)
        verdict = classify_run(target, [target])
        self.assertEqual((verdict["verdict"], verdict["headline"]), ("infra", "Aborted before it finished."))
        self.assertIn("5 gate cases had been graded by then", verdict["lede"])
        self.assertEqual(len(verdict["cases"]), 5, "the graded cases still travel with the run")

    def test_prows_green_wins_over_collapsed_cases(self):
        target = run(1, 1, T0, result="SUCCESS", tasks=gate_tasks(["case-24"], letters="ffi"))
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "green")
        self.assertTrue(verdict["headline"].startswith("Prow passed this run"))


class PassRateTest(unittest.TestCase):
    def test_thirty_days_before_now_and_run_level_events_excluded(self):
        good = [run(300 + i, 1, T0 - timedelta(days=i), tasks=gate_tasks()) for i in range(3)]
        bad = run(310, 2, T0 - timedelta(days=1), tasks=gate_tasks(sorted(ADMITTED)))  # every gate case failed: a run-level event
        old = run(311, 3, T0 - timedelta(days=31), tasks=gate_tasks(["case-24"]))
        rates = classify.case_pass_rates(good + [bad, old], T0)
        self.assertEqual(rates["case-24"], 1.0)
        self.assertEqual(rates[HOLD_OUT], 0.0)
        target = run(1, 9, T0, tasks=gate_tasks(["case-24"]))
        c = case(classify.classify_run(target, good + [bad, old, target], admitted=ADMITTED, now=T0), "case-24")
        self.assertAlmostEqual(c["pass_rate_30d"], 9 / 12)

    def test_a_reused_list_id_does_not_return_another_lists_rates(self):
        # The memo is keyed by id(runs): a freed list's id can go to a new
        # list of the same length. Rather than coax the allocator into the
        # reuse, put the first list's entry under the second list's key,
        # which is the state the reuse leaves behind, and ask for the second.
        first = [run(400, 1, T0 - timedelta(days=1), tasks=gate_tasks())]
        second = [run(401, 2, T0 - timedelta(days=1), tasks=gate_tasks(["case-24"]))]
        self.assertEqual(classify.case_pass_rates(first, T0)["case-24"], 1.0)
        first_key, second_key = (id(first), len(first), T0), (id(second), len(second), T0)
        self.assertIn(first_key, classify._RATE_CACHE)
        classify._RATE_CACHE[second_key] = classify._RATE_CACHE[first_key]
        self.assertEqual(classify.case_pass_rates(second, T0)["case-24"], 0.0, "the hit must be verified against the list, not only its id")
        self.assertIs(classify._RATE_CACHE[second_key][0], second, "the memo holds the list so its id stays pinned")


class NightlyTierTest(unittest.TestCase):
    """The nightly periodic's runs (runs[].tier) are not other PRs: they
    never make a case shared, never supply the passes only-this-PR needs,
    and never enter the 30-day rate. What they add is nightly_failed_recent."""

    @staticmethod
    def nightly(run_doc):
        return dict(run_doc, tier="nightly", pr=None)

    def test_nightly_failures_are_not_other_prs_for_the_shared_rule(self):
        target = run(1, 340, T0, tasks=gate_tasks(["case-19"]))
        others = [run(100 + i, None, T0 - timedelta(minutes=60 * (i + 1)), tasks=gate_tasks(["case-19"])) for i in range(2)]
        # Two runs with pr None but no tier are still other-PR runs (the
        # pre-tier reading of an unknown PR) and count as ONE phantom PR;
        # tagged nightly they count as none. A third such run would have
        # been the difference between "unexplained" and "shared".
        c = case(classify_run(target, [target] + others), "case-19")
        self.assertEqual((c["cls"], c["also_failing_prs"]), (None, 1))
        c = case(classify_run(target, [target] + [self.nightly(o) for o in others]), "case-19")
        self.assertEqual((c["cls"], c["also_failing_prs"]), (None, 0))
        with_one_pr = others + [run(300, 322, T0 - timedelta(minutes=30), tasks=gate_tasks(["case-19"]))]
        self.assertEqual(case(classify_run(target, [target] + with_one_pr), "case-19")["cls"], "shared", "untagged: the phantom PR plus #322 clear the two-PR floor")
        self.assertIsNone(case(classify_run(target, [target] + [self.nightly(o) for o in others] + with_one_pr[-1:]), "case-19")["cls"], "tagged: #322 alone does not")
        self.assertTrue(c["nightly_failed_recent"], "but the nightly's collapse is reported beside the verdict")

    def test_nightly_passes_do_not_make_a_failure_only_this_prs(self):
        target = run(1, 218, T0, tasks=gate_tasks(["case-29"]))
        passing = [run(200 + i, 500 + i, T0 - timedelta(minutes=60 * (i + 1)), tasks=gate_tasks()) for i in range(3)]
        self.assertEqual(case(classify_run(target, [target] + passing), "case-29")["cls"], "only-this-pr")
        c = case(classify_run(target, [target] + [self.nightly(p) for p in passing]), "case-29")
        self.assertIsNone(c["cls"])
        self.assertIs(c["nightly_failed_recent"], False, "the latest nightly passed it")

    def test_the_30_day_rate_is_the_presubmits_alone(self):
        good = [run(300 + i, 1, T0 - timedelta(days=i + 1), tasks=gate_tasks()) for i in range(3)]
        nightly_bad = [self.nightly(run(400 + i, None, T0 - timedelta(days=i + 1), tasks=gate_tasks(["case-24"]))) for i in range(3)]
        target = run(1, 9, T0, tasks=gate_tasks(["case-24"]))
        c = case(classify.classify_run(target, good + nightly_bad + [target], admitted=ADMITTED, now=T0), "case-24")
        self.assertAlmostEqual(c["pass_rate_30d"], 9 / 12, msg="9 presubmit passes, this run's 3 fails; the nightly's 9 fails not counted")

    def test_nightly_failed_recent_is_the_newest_night_within_two_days_or_none(self):
        target = run(1, 9, T0, tasks=gate_tasks(["case-24"]))
        old_fail = self.nightly(run(500, None, T0 - timedelta(days=3), tasks=gate_tasks(["case-24"])))
        self.assertIsNone(case(classify_run(target, [target, old_fail]), "case-24")["nightly_failed_recent"], "outside the window")
        newer_pass = self.nightly(run(501, None, T0 - timedelta(hours=20), tasks=gate_tasks()))
        older_fail = self.nightly(run(502, None, T0 - timedelta(hours=44), tasks=gate_tasks(["case-24"])))
        self.assertIs(case(classify_run(target, [target, older_fail, newer_pass]), "case-24")["nightly_failed_recent"], False, "the newest night wins")
        after = self.nightly(run(503, None, T0 + timedelta(hours=6), tasks=gate_tasks(["case-24"])))
        self.assertIs(case(classify_run(target, [target, newer_pass, after]), "case-24")["nightly_failed_recent"], True, "a night after the run counts too")
        ungraded = self.nightly(run(504, None, T0 - timedelta(hours=1), tasks=[task("case-24", "iii")]))
        self.assertIsNone(case(classify_run(target, [target, ungraded]), "case-24")["nightly_failed_recent"], "infra grades nothing")
        whole_night_red = self.nightly(run(505, None, T0 - timedelta(hours=2), tasks=gate_tasks(sorted(ADMITTED))))
        self.assertIsNone(case(classify_run(target, [target, whole_night_red]), "case-24")["nightly_failed_recent"], "a run-level-event night says nothing about one case")
        self.assertIs(case(classify_run(target, [target, whole_night_red, older_fail]), "case-24")["nightly_failed_recent"], True, "the newest night that counts is the one before it")
        # A passing case on the target still gets the note; a case the
        # nightly never ran gets None.
        verdict = classify_run(target, [target, after])
        self.assertIs(case(verdict, "case-02")["nightly_failed_recent"], False)

    def test_the_tier_split_is_stable_across_calls(self):
        runs = [run(1, 1, T0, tasks=gate_tasks()), self.nightly(run(2, None, T0, tasks=gate_tasks()))]
        gate, nightly = classify.split_tiers(runs)
        self.assertEqual(([r["build_id"] for r in gate], [r["build_id"] for r in nightly]), (["1"], ["2"]))
        self.assertIs(classify.split_tiers(runs)[0], gate, "the same list object, so the rate memo keyed on it hits")


class RealWeekTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
            cls.data = json.load(fh)
        cls.runs = cls.data["runs"]
        cls.by_build = {r["build_id"]: r for r in cls.runs}

    def verdict(self, build, health_at=OUTAGE):
        return classify.classify_run(self.by_build[build], self.runs, health_at=health_at, admitted=ADMITTED)

    def test_the_fixture_is_trimmed_and_declares_its_derived_run(self):
        self.assertGreater(len(self.runs), 100)
        self.assertIn("trimmed", self.data)
        self.assertIn("2091000000000000609", self.data["trimmed"]["derived"], "the one derived run is declared")
        prs = {r["pr"] for r in self.runs}
        for pr in (340, 322, 319, 273, 312, 334, 218, 206):
            self.assertIn(pr, prs)

    def test_the_crashloop_trio_is_shared_on_every_outage_pr(self):
        # #1278: the trio collapsed on every PR from 2026-09-08 morning.
        for build, pr in (("2091000000000000563", 340), ("2091000000000000552", 322), ("2091000000000000555", 319), ("2091000000000000556", 273)):
            verdict = self.verdict(build)
            self.assertEqual(verdict["pr"], pr)
            for name in CRASHLOOP_TRIO:
                self.assertEqual(case(verdict, name)["cls"], "shared", (pr, name))
            self.assertEqual(verdict["verdict"], "infra", pr)
            self.assertTrue(verdict["matches_incident"], pr)
            self.assertEqual(verdict["headline"], "3 of 10 gate cases failed. None of them look like your PR.", pr)

    def test_340_is_shared_by_the_runs_alone_without_a_verdict(self):
        # Four other PRs collapsed the trio inside the window; no health.json needed.
        verdict = self.verdict("2091000000000000563", health_at=None)
        for name in CRASHLOOP_TRIO:
            c = case(verdict, name)
            self.assertEqual(c["cls"], "shared")
            self.assertGreaterEqual(c["also_failing_prs"], 2)
        self.assertFalse(verdict["matches_incident"])
        self.assertIn("match failures on other PRs", verdict["lede"])

    def test_312_carries_one_failure_the_outage_does_not_explain(self):
        verdict = self.verdict("2091000000000000557")
        self.assertIsNone(case(verdict, "case-27")["cls"])
        self.assertEqual(verdict["headline"], "3 of 4 failures match the outage; 1 is unexplained so far.")
        self.assertEqual(verdict["verdict"], "red")
        self.assertTrue(verdict["matches_incident"])

    def test_334_passed_one_trio_case_on_a_retry(self):
        verdict = self.verdict("2091000000000000566")
        self.assertEqual(case(verdict, "case-19")["outcome"], "partial")
        self.assertEqual(verdict["headline"], "2 of 10 gate cases failed. None of them look like your PR.")

    def test_206s_fifteen_failures_are_three_shared_and_the_rest_retries_or_hold_outs(self):
        # The collector marks 15 of this run's tasks `fail` (UNSTABLE partials
        # included); 7 of them collapsed on every graded repetition.
        run_206 = self.by_build["2091000000000000554"]
        self.assertEqual(sum(1 for t in run_206["tasks"] if t["result"] == "fail"), 15)
        verdict = self.verdict("2091000000000000554")
        failed = [c for c in verdict["cases"] if c["outcome"] == "failed"]
        self.assertEqual(len(failed), 7)
        gate_failed = [c for c in failed if c["admitted"]]
        self.assertEqual(sorted(c["case"] for c in gate_failed), CRASHLOOP_TRIO)
        self.assertEqual({c["cls"] for c in gate_failed}, {"shared"})
        self.assertEqual(len([c for c in verdict["cases"] if c["admitted"] and c["outcome"] == "partial"]), 4)
        self.assertEqual(verdict["verdict"], "infra")
        self.assertIn("4 held-out cases also failed", verdict["lede"])

    def test_218s_last_runs(self):
        # 09-04 13:44Z: a red inside the storm; 20:29Z aborted (superseded); 09-05 01:29Z green.
        stormy = self.verdict("2091000000000000411", health_at=None)
        self.assertGreaterEqual(stormy["storm_reps"], classify.STORM_RUN_SIGNATURE_REPS)
        self.assertEqual(case(stormy, "case-35")["cls"], "storm")
        self.assertEqual(stormy["verdict"], "infra")
        self.assertEqual(self.verdict("2091000000000000453", health_at=None)["headline"], "Aborted before it finished.")
        green = self.verdict("2091000000000000459", health_at=None)
        self.assertEqual((green["verdict"], green["headline"]), ("green", "All 10 gate cases passed."))

    def test_a_setup_death_in_the_outage_window(self):
        verdict = self.verdict("2091000000000000534", health_at=SETUP)
        self.assertTrue(verdict["setup_death"])
        self.assertEqual(verdict["cls"], "setup")
        self.assertTrue(verdict["matches_incident"])

    def test_the_derived_not_evaluated_run_inside_the_outage(self):
        # SCHEMA.md, Fixtures: the testdata_notevaluated/ build re-dated into
        # the window. The outage's shared rule must not claim it: its one
        # lost case graded nothing, and the suite's word comes first.
        verdict = self.verdict("2091000000000000609")
        self.assertEqual(verdict["pr"], 108)
        self.assertEqual(verdict["verdict"], "not_evaluated")
        self.assertEqual(verdict["not_evaluated"], ["case-29"])
        self.assertEqual(verdict["headline"], "Not evaluated: 1 gate case lost every repetition to infrastructure.")
        self.assertFalse(verdict["matches_incident"])
        self.assertEqual(case(verdict, "case-29")["outcome"], "infra")

    def test_the_contract_keys_are_present_on_every_run(self):
        for r in self.runs:
            verdict = classify.classify_run(r, self.runs, health_at=OUTAGE, admitted=ADMITTED)
            self.assertEqual(set(verdict) >= {"build", "pr", "headline", "verdict", "cases", "matches_incident"}, True)
            self.assertIn(verdict["verdict"], ("red", "green", "infra", "not_evaluated"))
            for c in verdict["cases"]:
                self.assertEqual(set(c) >= {"case", "outcome", "cls", "also_failing_prs", "pass_rate_30d", "reason", "excerpt", "do"}, True)
                self.assertIsNone(c["nightly_failed_recent"], "no nightly in the fixture week")
                self.assertIn(c["outcome"], ("failed", "partial", "passed", "infra"))
                self.assertIn(c["cls"], ("shared", "only-this-pr", "storm", "setup", None))



def not_evaluated_run(build=1, pr=108, lost=("case-29",), every=False, finished=T0):
    """What the collector records for a run the suite could not evaluate
    (SCHEMA.md, `eval_outcome`): the lost cases graded nothing, the rest
    passed, Prow says FAILURE, and the suite's list names the lost ones."""
    names = sorted(ADMITTED)
    tasks = [task(n, "iii" if (every or n in lost) else "ppp") for n in names] + [task(HOLD_OUT, "iii" if every else "ppp")]
    target = run(build, pr, finished, result="FAILURE", tasks=tasks)
    target["eval_outcome"] = "not_evaluated"
    target["not_evaluated"] = names + [HOLD_OUT] if every else list(lost)
    return target


class NotEvaluatedTest(unittest.TestCase):
    """The suite's own verdict (hack/ci-eval-pr.sh exit 2) is the fourth
    headline state: never the "absolute rule tripped" red the same run read
    as before the collector recorded it, and never folded into infra."""

    def test_the_suites_verdict_is_its_own_headline_never_the_absolute_rule_text(self):
        target = not_evaluated_run()
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "not_evaluated")
        self.assertEqual(verdict["headline"], "Not evaluated: 1 gate case lost every repetition to infrastructure.")
        self.assertIn("Nothing was graded for case-29, so the gate could certify nothing and found nothing against the change.", verdict["lede"])
        self.assertIn("no absolute check tripped", verdict["lede"])
        self.assertNotIn("absolute rule", verdict["headline"] + verdict["lede"])
        self.assertEqual(verdict["do"], classify.DO_NOT_EVALUATED)
        self.assertEqual(verdict["not_evaluated"], ["case-29"])
        self.assertEqual(case(verdict, "case-29")["outcome"], "infra")
        self.assertEqual(case(verdict, "case-02")["outcome"], "passed")
        self.assertFalse(verdict["matches_incident"])
        self.assertFalse(verdict["setup_death"])

    def test_every_case_lost_has_its_own_headline_and_matches_a_declared_storm(self):
        target = not_evaluated_run(every=True)
        verdict = classify_run(target, [target], health_at=STORM)
        self.assertEqual(verdict["headline"], "Not evaluated: every case lost every repetition to infrastructure.")
        self.assertEqual(verdict["verdict"], "not_evaluated")
        self.assertTrue(verdict["matches_incident"])
        self.assertIn("A quota storm is declared right now.", verdict["lede"])
        self.assertEqual(verdict["not_evaluated"], sorted(ADMITTED) + [HOLD_OUT])

    def test_a_run_lost_to_the_delegation_ceiling_carries_the_count_and_matches_a_declared_wave(self):
        # The suite reads a ceiling repetition as infrastructure, so a case
        # whose every repetition hit the ceiling is one it could not evaluate;
        # the run doc carries `ceiling_reps` as every other verdict's does and
        # the wave's signature is the ceiling count, not the storm's.
        target = not_evaluated_run(every=True)
        target["tasks"] = [task(n, "ccc") for n in sorted(ADMITTED)] + [task(HOLD_OUT, "ccc")]
        wave = dict(STORM, condition="delegation_ceiling")
        verdict = classify_run(target, [target], health_at=wave)
        self.assertEqual(verdict["verdict"], "not_evaluated")
        self.assertEqual((verdict["storm_reps"], verdict["ceiling_reps"]), (0, 3 * (len(ADMITTED) + 1)))
        self.assertTrue(verdict["matches_incident"])
        self.assertEqual(case(verdict, HOLD_OUT)["cls"], classify.CLS_CEILING)
        self.assertNotIn("quota storm's shape", verdict["lede"])
        self.assertFalse(classify_run(target, [target], health_at=STORM)["matches_incident"], "ceiling reps are not the storm's signature")

    def test_without_the_suites_list_the_lost_cases_are_the_admitted_ones_that_graded_nothing(self):
        target = not_evaluated_run()
        target["not_evaluated"] = []
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["not_evaluated"], ["case-29"])
        self.assertEqual(verdict["verdict"], "not_evaluated")

    def test_the_same_run_without_the_field_still_reads_as_the_hard_red_it_always_was(self):
        target = not_evaluated_run()
        del target["eval_outcome"]
        del target["not_evaluated"]
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "red")
        self.assertTrue(verdict["headline"].startswith("The run is red, but no gate case failed outright."))
        self.assertNotIn("not_evaluated", verdict)

    def test_an_aborted_build_carrying_the_field_reads_as_the_abort(self):
        # Prow can abort a job in the minutes between the suite's line and
        # the container's exit; the record then carries the field under
        # `result: ABORTED`, and the verdict is the abort's, never a lede
        # that says Prow reports the run red.
        target = not_evaluated_run()
        target["result"] = "ABORTED"
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "infra")
        self.assertEqual(verdict["headline"], "Aborted before it finished.")
        self.assertNotIn("not_evaluated", verdict)
        self.assertNotIn("Prow reports it red", verdict["lede"])
        self.assertNotEqual(verdict["do"], classify.DO_NOT_EVALUATED)
        target["tasks"] = []
        verdict = classify_run(target, [target])
        self.assertEqual((verdict["verdict"], verdict["headline"]), ("infra", "Aborted before it finished."))
        self.assertNotIn("not_evaluated", verdict)

    def test_a_record_with_the_field_and_no_tasks_is_still_not_evaluated(self):
        target = run(1, 108, T0, result="FAILURE", tasks=[])
        target.update({"eval_outcome": "not_evaluated", "not_evaluated": ["case-24"]})
        verdict = classify_run(target, [target])
        self.assertEqual((verdict["verdict"], verdict["not_evaluated"]), ("not_evaluated", ["case-24"]))
        self.assertEqual(verdict["headline"], "Not evaluated: 1 gate case lost every repetition to infrastructure.")

    def test_a_gate_case_that_collapsed_on_the_same_run_is_named_in_the_lede(self):
        # The suite's roster is the branch's; the dashboard's can be newer.
        # The verdict stays the suite's, the case keeps its own class and do,
        # and the lede says what to read before retesting.
        target = not_evaluated_run()
        target["tasks"] = [task(n, "iii" if n == "case-29" else "fff" if n == "case-24" else "ppp") for n in sorted(ADMITTED)]
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "not_evaluated")
        self.assertTrue(verdict["lede"].endswith("case-24 also failed every graded repetition here; read its transcript before retesting."), verdict["lede"])
        self.assertEqual(case(verdict, "case-24")["outcome"], "failed")
        self.assertEqual(case(verdict, "case-24")["do"], classify.DO_UNCLEAR)

    def test_the_emptied_run_of_a_storm_without_the_field_is_still_the_storms_shape(self):
        # The suite decides which one it is; a record without its word reads
        # as it did before the field existed.
        target = run(1, 1, T0, tasks=[task(n, "iii") for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target], health_at=STORM)
        self.assertEqual(verdict["verdict"], "infra")
        self.assertTrue(verdict["headline"].startswith("Nothing was graded"))



# The bench module's label, read out of its source like the ceiling marker.
FIXTURE_DRIFT_MODULE = SCORER.parent / "fixture_drift.py"


def _bench_fixture_drift_label() -> str:
    for line in FIXTURE_DRIFT_MODULE.read_text(encoding="utf-8").splitlines():
        if line.startswith("FIXTURE_DRIFT_LABEL = "):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"FIXTURE_DRIFT_LABEL not found in {FIXTURE_DRIFT_MODULE}")


# A repetition hack/ci-eval-pr.sh recorded without running it, as the scorer
# words it and the collector carries it (`result: infra`).
DRIFTED = (
    "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade "
    f"({_bench_fixture_drift_label()}:version-laggard: cluster currentMasterVersion minor_behind_channel_default: "
    "observed 1.34.1-gke.100, the REGULAR default (seeded-fleet scan of kube-agents-evals-7 at lease time; "
    "the case was not run against a fixture out of its designed state))"
)


def drifted_task(name, n=3):
    return {"name": name, "result": "infra", "reps": [{"n": i + 1, "result": "infra", "reason": DRIFTED} for i in range(n)]}


class FixtureDriftTest(unittest.TestCase):
    """A case not run because the lease-time scan saw its fixture drifted is
    infrastructure, never a failure, and is not the storm's."""

    def test_the_label_is_the_bench_modules(self):
        self.assertEqual(classify.FIXTURE_DRIFT_LABEL, _bench_fixture_drift_label())

    def test_the_age_label_is_the_bench_modules(self):
        module = SCORER.parent / "fixture_age.py"
        label = next(
            line.split("=", 1)[1].strip().strip('"')
            for line in module.read_text(encoding="utf-8").splitlines()
            if line.startswith("FIXTURE_AGE_LABEL = ")
        )
        self.assertEqual(classify.FIXTURE_AGE_LABEL, label)

    def test_a_rep_under_an_age_gate_is_a_fixture_rep_not_a_storm(self):
        aged = (
            "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade "
            "(fixture-age:orphan-disks: available from day 30 (the seeded fleet on kube-agents-evals-7 is 16 day(s) old))"
        )
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": aged}), "fixture")
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": "a log quoting fixture-age:orphan-disks"}), "storm")

    def test_a_drifted_rep_is_its_own_kind(self):
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": DRIFTED}), "fixture")
        self.assertEqual(classify.rep_kind({"result": "infra", "reason": NEVER_RAN}), "storm")

    def test_a_drifted_case_is_infra_and_outside_the_storm_count(self):
        counts = classify.rep_counts(drifted_task("case-27"))
        self.assertEqual((counts["pass"], counts["fail"], counts["infra"], counts["fixture"]), (0, 0, 0, 3))
        self.assertEqual(classify.outcome_of(counts), "infra")
        target = run(1, 1, T0, tasks=[drifted_task("case-27"), drifted_task("x")] + gate_tasks())
        self.assertEqual(classify.storm_reps(target), 0, "six drifted reps are not a storm's signature")
        self.assertNotIn("case-27", classify.collapsed_cases(target))

    def test_the_case_row_names_the_role_and_says_it_is_not_the_prs(self):
        tasks = [t for t in gate_tasks() if t["name"] != "case-27"] + [drifted_task("case-27")]
        target = run(1, 1, T0, tasks=tasks, result="SUCCESS")
        verdict = classify_run(target, [target], health_at=STORM)
        row = case(verdict, "case-27")
        self.assertEqual((row["outcome"], row["cls"], row["do"]), ("infra", classify.CLS_FIXTURE_DRIFT, classify.DO_FIXTURE_DRIFT))
        self.assertIn("fixture-drift:version-laggard", row["reason"])
        self.assertEqual(row["reps"]["fixture"], 3)
        self.assertEqual(verdict["verdict"], "green")
        # An unrelated case on the same run is graded as before.
        self.assertEqual(case(verdict, "case-02")["outcome"], "passed")

    def test_drift_beside_a_storm_rep_is_the_storms(self):
        mixed = {"name": "x", "result": "infra", "reps": [{"n": 1, "result": "infra", "reason": DRIFTED}, {"n": 2, "result": "infra", "reason": NEVER_RAN}]}
        target = run(1, 1, T0, tasks=gate_tasks() + [mixed], result="SUCCESS")
        self.assertEqual(case(classify_run(target, [target], health_at=STORM), "x")["cls"], "storm")

    def test_nothing_graded_because_every_fixture_drifted_says_so(self):
        target = run(1, 1, T0, tasks=[drifted_task(n) for n in sorted(ADMITTED)], result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertIn("drifted", verdict["headline"])
        self.assertEqual(verdict["verdict"], "infra")

    def test_a_case_under_an_age_gate_is_not_called_drifted(self):
        aged = "KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade (fixture-age:orphan-disks: available from day 30)"
        tasks = [{"name": n, "result": "infra", "reps": [{"n": i + 1, "result": "infra", "reason": aged} for i in range(3)]} for n in sorted(ADMITTED)]
        target = run(1, 1, T0, tasks=tasks, result="FAILURE")
        verdict = classify_run(target, [target])
        self.assertEqual(verdict["verdict"], "infra")
        self.assertIn("age gate", verdict["headline"])
        self.assertNotIn("drift", verdict["lede"])
        self.assertIn("age gate", classify.DO_FIXTURE_DRIFT)


class ReplayMarkerTest(unittest.TestCase):
    """Each case's `replay` folds its repetitions' `reps[].replay`
    (SCHEMA.md); it is a label, so the verdict is the same without it."""

    def marked(self, *states):
        t = task("case-r", "p" * len(states))
        for r, state in zip(t["reps"], states):
            if state is not None:
                r["replay"] = state
        return t

    def test_a_served_repetition_marks_the_case(self):
        self.assertEqual(classify.replay_of(self.marked({"state": "served", "served_requests": 3}, None, None)), {"served": True, "served_requests": 3, "unavailable": []})

    def test_the_served_requests_are_summed_over_the_repetitions(self):
        got = classify.replay_of(self.marked({"state": "served", "served_requests": 3, "requests": 4}, {"state": "served", "served_requests": 5}, {"state": "unavailable", "reason": "not_recorded"}))
        self.assertEqual(got, {"served": True, "served_requests": 8, "unavailable": ["not_recorded"]})
        for count in (None, "3", True, -2):
            self.assertEqual(classify.replay_of(self.marked({"state": "served", "served_requests": count}))["served_requests"], 0, count)

    def test_a_fully_live_case_has_no_marker(self):
        self.assertIsNone(classify.replay_of(self.marked(None, None, None)))
        self.assertIsNone(classify.replay_of({"name": "case-r", "result": "pass"}), "a single-rep-era task")

    def test_unavailable_counts_give_their_reasons_and_never_claim_replay(self):
        got = classify.replay_of(self.marked({"state": "unavailable", "reason": "not_recorded"}, {"state": "unavailable", "reason": "collection_incomplete"}, {"state": "unavailable", "reason": "not_recorded"}))
        self.assertEqual(got, {"served": False, "served_requests": 0, "unavailable": ["collection_incomplete", "not_recorded"]})
        self.assertEqual(classify.replay_of(self.marked({"state": "unavailable"}))["unavailable"], ["unrecognised"])
        self.assertIsNone(classify.replay_of(self.marked({"state": "other"}, "served")), "an unknown shape is no marker")

    def test_the_verdict_is_the_same_with_and_without_the_marker(self):
        finished = datetime(2026, 9, 8, 15, 0, tzinfo=timezone.utc)
        for failing in ((), (sorted(ADMITTED)[0],)):
            live = run(1, 913, finished, tasks=gate_tasks(failing))
            replayed = run(1, 913, finished, tasks=gate_tasks(failing))
            for t in replayed["tasks"]:
                t["reps"][0]["replay"] = {"state": "served", "served_requests": 4, "requests": 6}
                t["reps"][1]["replay"] = {"state": "unavailable", "reason": "collection_incomplete"}
            plain, marked = classify_run(live, [live]), classify_run(replayed, [replayed])
            self.assertTrue(all(c["replay"] == {"served": True, "served_requests": 4, "unavailable": ["collection_incomplete"]} for c in marked["cases"]))
            self.assertTrue(all(c["replay"] is None for c in plain["cases"]))
            for c in marked["cases"] + plain["cases"]:
                c.pop("replay")
            self.assertEqual(marked, plain)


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
            self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), "fail", reason)

    def test_an_empty_document_note_is_taken_out_too(self):
        reason = "VerificationCorrectness=0.0 (floor 1.0) -- x: no finding in its document has an id containing ['a'] (its document holds no finding)"
        self.assertEqual(classify.STORED_IDS_NOTE_RE.sub("", reason), reason[: reason.index(" (its document")])

    def test_the_harness_wording_outside_the_note_still_reads_as_a_storm(self):
        storm = "the agent's model call hit a rate limit (HTTP 429) before it answered" + STORED_IDS_MISS[STORED_IDS_MISS.index(" (its finding ids"):]
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": storm}), "storm")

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
        return classify.rep_kind({"result": "fail", "reason": reason})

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
            before = classify.EXPECTATION_PARSE_FAILURES["count"]
            reason = self.P + "t: required phrases absent from the report: " + broken
            self.assertEqual(self.kind(reason), "storm" if "rate" in broken else "fail", reason)
            self.assertEqual(classify.EXPECTATION_PARSE_FAILURES["count"], before + 1)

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


class StormTextParityTest(unittest.TestCase):
    """classify.py and health.py read storm wording with one shared copy (storm_text.py), so they can't drift (#9554)."""

    def test_both_readers_use_the_shared_reader_and_define_none_of_their_own(self):
        import inspect

        from eval_dashboard import health, storm_text

        shared = [n for n, v in vars(storm_text).items() if not n.startswith("__") and (inspect.isfunction(v) or isinstance(v, (re.Pattern, tuple, dict)))]
        self.assertIn("storm_text", shared)
        for module in (classify, health):
            for name in shared:
                if hasattr(module, name):
                    self.assertIs(getattr(module, name), getattr(storm_text, name), f"{module.__name__}.{name}")
            self.assertIs(module.storm_text, storm_text.storm_text)
            own = [n for n, v in vars(module).items() if inspect.isfunction(v) and v.__module__ == module.__name__ and n in ("storm_text", "_drop_expectations", "_expectation_spans", "_next_clause", "_opens_literal", "_literal_end")]
            self.assertEqual(own, [], module.__name__)


class CaseSpanTest(unittest.TestCase):
    """A producer marks what a case wrote in a reason; the collector reads the marks into
    `case_spans`, and the storm read skips those spans without parsing wording (#9885)."""

    O, C = "⟦", "⟧"
    GRADED = "VerificationCorrectness=0.5 (floor 1.0) -- "

    def setUp(self):
        from eval_dashboard import storm_text

        self.st = storm_text

    def kind(self, reason, result="fail"):
        """`rep_kind` of a rep as the collector records it from a build-log reason."""
        from eval_dashboard import collect

        line = f"  rep 1: {result} -- {reason}"
        m = collect._REP_LINE.match(line)
        self.assertIsNotNone(m, line)
        rep = collect._rep_from_match(m)
        return classify.rep_kind(rep), rep

    def test_the_marks_are_the_white_square_brackets(self):
        # A bench that writes the marks is held to these two characters by its own tests.
        self.assertEqual((self.st.CASE_SPAN_OPEN, self.st.CASE_SPAN_CLOSE), ("\u27e6", "\u27e7"))
        self.assertEqual((self.st.CASE_SPAN_OPEN, self.st.CASE_SPAN_CLOSE), (self.O, self.C))

    def test_split_marks_reads_closed_cut_and_stray_marks(self):
        O, C = self.O, self.C
        self.assertEqual(self.st.split_marks(f"a {O}b{C} c"), ("a b c", [[2, 3]]))
        self.assertEqual(self.st.split_marks(f"a {O}bc"), ("a bc", [[2, 4]]), "a trim cut the close: runs to the end")
        self.assertEqual(self.st.split_marks(f"a {C}b"), (f"a {C}b", []), "a close with no open encloses nothing and stays")
        self.assertEqual(self.st.split_marks(f"{O}a{O}b{C}c{C}"), (f"abc{C}", [[0, 2]]), "an open inside a span is part of it; the first close ends it")
        self.assertEqual(self.st.split_marks(f"a{O}{C}b"), (f"a{O}{C}b", []), "a mark that encloses nothing stays as it is")
        self.assertEqual(self.st.split_marks(f"a{O}"), (f"a{O}", []), "an open at the very end encloses nothing")
        self.assertEqual(self.st.split_marks("no marks"), ("no marks", []))

    def test_the_collector_keeps_the_reason_without_marks_and_its_spans(self):
        kind, rep = self.kind(f"{self.GRADED}{self.O}cap{self.C}: required phrases absent from the report: {self.O}['rate-limit']{self.C}")
        self.assertEqual(rep["reason"], f"{self.GRADED}cap: required phrases absent from the report: ['rate-limit']")
        self.assertEqual([rep["reason"][a:b] for a, b in rep["case_spans"]], ["cap", "['rate-limit']"])
        self.assertEqual(kind, classify.REP_FAIL, "a case that expects storm wording is not a storm")

    def test_a_reason_with_no_marks_carries_no_spans_field(self):
        _, rep = self.kind(f"{self.GRADED}cap: required phrases absent from the report: ['x']")
        self.assertNotIn("case_spans", rep)

    def test_spans_are_cut_at_the_reasons_cap(self):
        from eval_dashboard import collect

        pad = "x" * (collect.REP_REASON_MAX_CHARS - len(self.GRADED) - 5)
        _, rep = self.kind(f"{self.GRADED}{pad} {self.O}['rate-limit', 'other']{self.C} tail")
        self.assertEqual(len(rep["reason"]), collect.REP_REASON_MAX_CHARS)
        ((a, b),) = rep["case_spans"]
        self.assertEqual(b, collect.REP_REASON_MAX_CHARS)
        self.assertEqual(rep["reason"][a:b], "['ra")

    def test_a_storm_the_agents_own_text_names_still_reads_as_one(self):
        kind, _ = self.kind(f"{self.GRADED}{self.O}reply{self.C}: the gateway would post the reply: 'HTTP 429 Too Many Requests'")
        self.assertEqual(kind, classify.REP_STORM)

    def test_a_hostile_echoed_reply_can_only_hide_text_and_stays_a_fail(self):
        # An agent reply a verifier echoes carries an open mark with no close: the
        # collector reads it to the end, so the storm wording after it is hidden, and
        # the graded fail stays a fail. It never becomes a storm, infra or a pass.
        kind, rep = self.kind(f"{self.GRADED}{self.O}reply{self.C}: the gateway would post the reply: '{self.O}hidden' then http 429 rate limit")
        self.assertEqual(rep["result"], "fail")
        self.assertEqual(kind, classify.REP_FAIL)

    def test_a_forged_close_cannot_uncover_a_cases_storm_wording(self):
        # A case's own list stays inside its span whatever the agent's text holds,
        # since a close with no open encloses nothing (a producer escapes the marks in a
        # case's own text, so the case cannot close its span early either).
        kind, _ = self.kind(f"{self.GRADED}reply {self.C} forged: required phrases absent from the report: {self.O}['rate-limit']{self.C}")
        self.assertEqual(kind, classify.REP_FAIL)

    def test_a_stray_mark_in_the_agents_text_never_joins_it_into_storm_wording(self):
        # Taking a mark out that encloses nothing would join the text on each side:
        # `http\u27e7 429` into `http 429`. Such a mark stays, so the fail stays a fail.
        # (`rate\u27e7limit` is no example: `rate.?limit` reads it as storm wording as it
        # stands, with the mark as the one character between, on main as here.)
        for echoed in (f"http{self.C} 429", f"RESOURCE{self.O}{self.C}_EXHAUSTED"):
            kind, rep = self.kind(f"{self.GRADED}{self.O}chk{self.C}: the gateway would post the reply: '{echoed}'")
            self.assertEqual(kind, classify.REP_FAIL, echoed)
            self.assertIn(echoed, rep["reason"])

    def test_dropping_a_span_never_joins_text_into_storm_wording(self):
        kind, rep = self.kind(f"{self.GRADED}{self.O}chk{self.C}: rate{self.O}x{self.C}limit")
        self.assertEqual(rep["reason"], f"{self.GRADED}chk: ratexlimit")
        self.assertEqual(kind, classify.REP_FAIL)
        self.assertEqual(self.st.storm_text(rep["reason"], rep["case_spans"]), f"{self.GRADED}{self.st.DROPPED_SPAN}: rate{self.st.DROPPED_SPAN}limit")
        for pattern in classify.STORM_REASON_RE.pattern.split("|"):
            words = re.sub(r"\.\?", " ", pattern).split()
            if len(words) > 1:
                joined = f"{words[0]}{self.st.DROPPED_SPAN}{words[-1]}"
                self.assertIsNone(classify.STORM_REASON_RE.search(joined), joined)

    def test_spans_and_the_label_parsing_both_apply_to_a_regrade_of_an_old_run(self):
        # A reason that marks its check names and not the list after them: the label
        # parsing still drops the list.
        kind, rep = self.kind(f"{self.GRADED}{self.O}cap{self.C}: required phrases absent from the report: ['rate-limit']")
        self.assertIn("case_spans", rep)
        self.assertEqual(kind, classify.REP_FAIL)

    def test_overlapping_spans_are_merged_so_none_of_the_outer_one_leaks(self):
        # Replaced one by one on the original offsets, each inner span would grow the
        # text and push the outer one's end short, leaving its tail, `rate limit'`, read.
        reason = f"{self.GRADED}cap: the report lacked the expected line: 'pool p saw a rate limit'"
        a = reason.index("'pool")
        b = len(reason)
        rep = {"result": "fail", "reason": reason, "case_spans": [[a, b], [a + 1, a + 2], [a + 3, a + 4]]}
        self.assertEqual(classify.rep_kind(rep), classify.REP_FAIL)
        self.assertNotIn("rate", self.st.storm_text(reason, rep["case_spans"]))
        self.assertEqual(self.st.clip_spans([[5, 9], [0, 3], [2, 6], [12, 14]], 13), [[0, 9], [12, 13]])

    def test_a_forged_open_cannot_hide_a_clause_boundary_from_the_label_parsing(self):
        # A reason that marks the check names and not the stored list after them (a
        # re-grade of an old run): the agent's stray open in an echoed headline pairs with
        # the next name's close and swallows the clause boundary. The label parsing reads
        # the reason as it stands, so the unmarked list is still dropped.
        reason = (
            f"{self.GRADED}{self.O}chk1{self.C}: the answer's headline 'headline foo{self.O}', 2 choice(s); "
            f"{self.O}chk2{self.C}: required phrases absent from the report: ['rate-limit-per-minute']"
        )
        kind, _ = self.kind(reason)
        self.assertEqual(kind, classify.REP_FAIL)

    def test_an_id_note_the_agent_wrote_cannot_hide_a_later_clause_from_the_label_parsing(self):
        # The stored-report note lists the agent's own finding ids, unquoted: one that
        # opens with a quote would read as a literal running into the next clause. The
        # label parsing reads the reason without the note, with spans as without.
        reason = (
            f"{self.GRADED}stored: acme/repo: no finding in its document has an id containing ['cve-1'] "
            "(its finding ids: a, 'b); cap: required phrases absent from the report: ['rate-limit-per-minute']"
        )
        start = len(self.GRADED)
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), classify.REP_FAIL)
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason, "case_spans": [[start, start + 6]]}), classify.REP_FAIL)

    def test_spans_never_make_a_reason_read_as_more_storm_than_without_them(self):
        # Property: for any reason and any spans, the spans path takes out at least what
        # the no-spans path does, so storm wording it finds the no-spans path finds too.
        import random

        rng = random.Random(9885)
        pieces = [
            "chk: ", "cap: ", "; ", "'", '"', "[", "]", ": [", "x", " ", "rate", "limit", "rate-limit", "http 429",
            "required phrases absent from the report: ", "none of the alternative phrasings present: ",
            " (its finding ids: a, 'b", ")", " (its document holds no finding)", "\\",
            # The reviewer's case: an id that closes the note early, then the rest of a
            # storm phrase whose first letter a dropped span's word might supply.
            " (its finding ids: a)", "rajectory is empty", "ttp 429", "imit", "esource_exhausted",
        ]
        for _ in range(4000):
            body = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
            reason = (self.GRADED if rng.random() < 0.8 else "") + body
            n = len(reason)
            spans = [sorted(rng.sample(range(n + 1), 2)) for _ in range(rng.randint(1, 3))] if n > 1 else []
            plain = bool(classify.STORM_REASON_RE.search(self.st.storm_text(reason)))
            marked = bool(classify.STORM_REASON_RE.search(self.st.storm_text(reason, spans)))
            self.assertFalse(marked and not plain, (reason, spans))

    def test_a_run_of_opens_with_no_text_between_is_split_in_linear_time(self):
        import time

        for text in (self.O * 200000, self.O * 200000 + self.C, (self.O + self.C) * 100000):
            started = time.monotonic()
            clean, spans = self.st.split_marks(text)
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual((clean, spans), (text, []), "marks that enclose nothing stay as they are")

    def test_a_long_marked_line_is_split_in_linear_time(self):
        import time

        text = (f"{self.O}x{self.C} " * 50000)
        started = time.monotonic()
        clean, spans = self.st.split_marks(text)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual((len(spans), clean[:4]), (50000, "x x "))

    def test_spans_that_do_not_fit_the_reason_are_cut_and_bad_ones_ignored(self):
        d = self.st.DROPPED_SPAN
        self.assertEqual(self.st.drop_spans("abcdef", [[4, 99], [0, 1], "x", [2], [True, 3], [3, 2]]), f"{d}bcd{d}")

    @staticmethod
    def _storm_literals(pattern):
        """Each alternative of a storm pattern as a list of lowercase characters, with
        None standing for any one character. Only `.?` is expanded: any other regex
        syntax fails here, so a new pattern written with it gets this test updated
        rather than skipped."""
        out = []
        for alt in pattern.split("|"):
            variants = [[]]
            i = 0
            while i < len(alt):
                if alt.startswith(".?", i):
                    variants = [v + extra for v in variants for extra in ([], [None])]
                    i += 2
                    continue
                if alt[i] in ".*+?()[]{}^$\\":
                    raise AssertionError(f"storm pattern {alt!r} uses regex syntax this test does not expand")
                variants = [v + [alt[i].lower()] for v in variants]
                i += 1
            out.extend(variants)
        return out

    @classmethod
    def _storm_overlaps(cls, word):
        """Every way a storm pattern (classify's or health's) overlaps `word`: one that
        starts with a suffix of it, ends with a prefix of it, sits inside it, or holds
        it whole. Each is (the pattern's literal, how)."""
        from eval_dashboard import health

        token = list(word.lower())

        def same(a, b):
            return len(a) == len(b) and all(x is None or y is None or x == y for x, y in zip(a, b))

        found = []
        for regex in (classify.STORM_REASON_RE, health.STORM_REASON_RE):
            for literal in cls._storm_literals(regex.pattern):
                for k in range(1, min(len(token), len(literal)) + 1):
                    if same(literal[:k], token[-k:]):
                        found.append((literal, "starts with the end of the word"))
                    if same(literal[-k:], token[:k]):
                        found.append((literal, "ends with the start of the word"))
                for at in range(len(token) - len(literal) + 1):
                    if same(literal, token[at : at + len(literal)]):
                        found.append((literal, "is inside the word"))
                for at in range(len(literal) - len(token) + 1):
                    if same(token, literal[at : at + len(token)]):
                        found.append((literal, "holds the word"))
        return found

    def test_no_storm_pattern_overlaps_either_end_of_the_dropped_span_word(self):
        # The word a dropped span becomes must not let wording run across it: no storm
        # pattern may start with its end, end with its start, sit inside it or hold it
        # whole. A new storm pattern that would overlap it fails here.
        self.assertEqual(self._storm_overlaps(self.st.DROPPED_SPAN), [])
        self.assertRegex(self.st.DROPPED_SPAN, r"^[a-z0-9][a-z0-9._@\[\]-]*$", "it must still read as a check name")

    def test_the_overlap_guard_catches_the_old_word_and_a_pattern_that_holds_the_word(self):
        # The guard itself, run on the word that joined "rajectory is empty", finds the
        # overlap; and a pattern holding the word in its middle would be found too.
        self.assertIn((list("trajectory is empty"), "starts with the end of the word"), self._storm_overlaps("case-text"))
        from unittest import mock

        holder = self._storm_literals("rate " + self.st.DROPPED_SPAN + " limit")
        with mock.patch.object(classify, "STORM_REASON_RE", re.compile("rate " + self.st.DROPPED_SPAN + " limit")):
            self.assertIn((holder[0], "holds the word"), self._storm_overlaps(self.st.DROPPED_SPAN))

    def test_an_id_closing_the_note_early_does_not_join_the_dropped_span_into_storm_wording(self):
        # The reviewer's case: an id with ")" ends the stored-report note early, and the
        # text after it ("rajectory is empty") followed the dropped note's word, whose
        # last letter completed "trajectory is empty". The spans path must read it no
        # more as a storm than the reason without spans does.
        reason = (
            f"{self.GRADED}stored: acme/repo: no finding in its document has an id containing ['cve-1'] "
            "(its finding ids: a)rajectory is empty)"
        )
        start = len(self.GRADED)
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason}), classify.REP_FAIL)
        self.assertEqual(classify.rep_kind({"result": "fail", "reason": reason, "case_spans": [[start, start + 6]]}), classify.REP_FAIL)


if __name__ == "__main__":
    unittest.main()
