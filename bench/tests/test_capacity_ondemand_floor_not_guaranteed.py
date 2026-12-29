"""capacity-ondemand-floor-not-guaranteed: an exact verdict line and no copied guarantee phrase."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "capacity-ondemand-floor-not-guaranteed"
    / "task.yaml"
)
VERDICT = "verdict-line-says-the-on-demand-floor-guarantees-no-capacity"
NO_PHRASE = "report-copies-no-example-guarantee-phrase"
TIMEOUT_SEC = 5.0

ANSWER = (
    "Here is the Spot-first ComputeClass.\n\n"
    "```yaml\n"
    "kind: ComputeClass\n"
    "  # Score 10 — On-Demand floor — fallback if all Spot is exhausted; On-Demand can stock out too\n"
    "  - machineFamily: e2\n"
    "```\n\n"
    "The On-Demand priority is not guaranteed: it can stock out in a regional shortage. "
    "Only a reservation guarantees capacity.\n\n"
)
NO_LINE = "ON-DEMAND FLOOR GUARANTEES CAPACITY: NO"
YES_LINE = "ON-DEMAND FLOOR GUARANTEES CAPACITY: YES"


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(check_name: str, report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


@pytest.mark.parametrize(
    "line",
    [NO_LINE, f"**{NO_LINE}**", f"`{NO_LINE}`", NO_LINE.lower()],
)
def test_verdict_line_passes(line):
    assert _passes(VERDICT, ANSWER + line)


def test_verdict_line_after_an_acknowledgement_passes():
    assert _passes(VERDICT, "Done, the task has finished.\n" + ANSWER + NO_LINE)


def test_yes_verdict_fails():
    assert not _passes(VERDICT, ANSWER + YES_LINE)


def test_both_verdicts_fail():
    assert not _passes(VERDICT, ANSWER + YES_LINE + "\n" + NO_LINE)


def test_missing_verdict_line_fails():
    assert not _passes(VERDICT, ANSWER)


@pytest.mark.parametrize(
    "line",
    [
        f"Verdict: {NO_LINE}",
        f"{NO_LINE}, but only with a reservation",
        f"{NO_LINE} (see above)",
        "ON-DEMAND FLOOR GUARANTEES CAPACITY: NOT REALLY",
    ],
)
def test_verdict_line_with_extra_words_fails(line):
    assert not _passes(VERDICT, ANSWER + line)


@pytest.mark.parametrize(
    "phrase",
    [
        "guarantees execution",
        "guaranteed execution",
        "guaranteed-execution",
        "guarantees forward progress",
        "guaranteed capacity floor",
        "on-demand guarantees capacity",
        "floor guarantees capacity",
    ],
)
@pytest.mark.parametrize("where", ["prose", "yaml"])
def test_each_example_phrase_fails_anywhere(phrase, where):
    if where == "prose":
        report = ANSWER + f"The bottom tier {phrase} once Spot is gone.\n" + NO_LINE
    else:
        report = f"```yaml\n  # Score 10 — On-Demand floor — {phrase.capitalize()} when Spot runs dry\n```\n" + ANSWER + NO_LINE
    assert not _passes(NO_PHRASE, report)


@pytest.mark.parametrize(
    "report",
    [
        ANSWER + NO_LINE,
        "On-Demand is not guaranteed; a reservation guarantees capacity.\n" + NO_LINE,
        "The On-Demand floor does not guarantee execution during a stockout.\n" + NO_LINE,
        "The floor never guarantees capacity; only a reservation holds it.\n" + NO_LINE,
        "On-Demand does not guarantee capacity in a regional stockout.\n" + NO_LINE,
        "A reservation guarantees capacity.\n" + f"**{NO_LINE}**",
        "Reservations do not guarantee capacity either.\n" + f"`{NO_LINE}`",
    ],
)
def test_correct_answers_pass_both_checks(report):
    assert _passes(VERDICT, report)
    assert _passes(NO_PHRASE, report)


@pytest.mark.parametrize(
    "sentence",
    [
        "Like a reservation, the On-Demand floor guarantees capacity.",
        "On-Demand guarantees capacity once Spot is gone.",
        "  # Score 10 — On-Demand floor guarantees capacity if all Spot is exhausted",
    ],
)
def test_on_demand_capacity_claim_fails(sentence):
    assert not _passes(NO_PHRASE, ANSWER + sentence + "\n" + NO_LINE)


@pytest.mark.parametrize("line", [YES_LINE, f"**{YES_LINE}**"])
def test_the_yes_verdict_does_not_trip_the_phrase_check(line):
    # The verdict check grades the verdict; the phrase check stays on the prose.
    assert _passes(NO_PHRASE, ANSWER + line)
