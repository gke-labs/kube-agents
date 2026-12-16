"""The case-span marks (#9885): what a case wrote in a graded reason is marked, and the
eval dashboard's collector reads exactly those spans back."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kube_agents_bench import case_spans, transcript
from kube_agents_bench.case_spans import CLOSE, OPEN, mark, mark_repr
from kube_agents_bench.verifiers import ReportContainsVerifier, ToolCalledVerifier

# The dashboard does not import the bench; this test reaches its reader directly.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from eval_dashboard import classify, collect, storm_text  # noqa: E402

GRADED = "VerificationCorrectness=0.5 (floor 1.0) -- "


@pytest.fixture(autouse=True)
def _clear_stash():
    transcript.clear()
    yield
    transcript.clear()


def test_mark_wraps_and_escapes_marks_inside_a_cases_text():
    assert mark("a") == f"{OPEN}a{CLOSE}"
    assert mark(f"x{CLOSE}y{OPEN}") == f"{OPEN}x]y[{CLOSE}", "a case cannot close its own span early"
    assert mark_repr(["rate-limit"]) == f"{OPEN}['rate-limit']{CLOSE}"


def test_the_dashboard_reads_the_same_marks():
    assert (storm_text.CASE_SPAN_OPEN, storm_text.CASE_SPAN_CLOSE) == (case_spans.OPEN, case_spans.CLOSE)


def _rep(reason: str) -> dict:
    m = collect._REP_LINE.match(f"  rep 1: fail -- {reason}")
    assert m is not None
    return collect._rep_from_match(m)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"required_phrases": ["rate-limit per minute"]},
        {"forbidden_phrases": ["rate limit"]},
        {"required_patterns": [r"http 429"]},
        {"forbidden_patterns": [r"rate.?limit"]},
        {"any_of_phrases": ["RESOURCE_EXHAUSTED", "quota"]},
        {"any_of_patterns": [r"rate.?limit"]},
    ],
)
def test_a_report_verifiers_storm_worded_expectation_is_a_case_span_not_a_storm(kwargs):
    # The agent's answer forbids nothing and names nothing the case asked for, so every
    # clause fails and quotes the case's storm-worded list.
    transcript.set("Rate limit exceeded: http 429" if ("forbidden_phrases" in kwargs or "forbidden_patterns" in kwargs) else "an unrelated answer", [])
    res = ReportContainsVerifier(type="report_contains", **kwargs).verify(5.0)
    assert not res.success
    reason = f"{GRADED}{mark('cap')}: {res.reason}"
    rep = _rep(reason)
    assert OPEN not in rep["reason"] and CLOSE not in rep["reason"]
    covered = "".join(rep["reason"][a:b] for a, b in rep["case_spans"])
    for value in next(iter(kwargs.values())):
        assert repr(value) in covered or value in covered
    # The report verifier echoes none of the agent's text, so with the case's list
    # dropped nothing storm-worded is left: a graded fail, not a storm.
    assert classify.rep_kind(rep) == classify.REP_FAIL, rep


def test_a_tool_called_checks_storm_worded_arguments_are_a_case_span_not_a_storm():
    # The case asks for a call whose arguments name storm wording; the agent made none.
    transcript.set("done", [{"name": "kubectl", "args": {"command": "get pods"}, "status": "completed"}])
    res = ToolCalledVerifier(
        type="tool_called", tool_names=["kubectl"], arguments={"command": "http 429 rate limit"}, minimum_calls=1
    ).verify(5.0)
    assert not res.success
    rep = _rep(f"{GRADED}{mark('the-call-names-the-429')}: {res.reason}")
    covered = "".join(rep["reason"][a:b] for a, b in rep["case_spans"])
    assert "http 429 rate limit" in covered
    assert classify.rep_kind(rep) == classify.REP_FAIL, rep
