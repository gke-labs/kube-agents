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


def _graded_fail(reason: str) -> dict:
    """A repetition as the collector records it, the check named `chk`."""
    return _rep(f"{GRADED}{mark('chk')}: {reason}")


def _assert_marked_fail(reason: str, case_text: str) -> None:
    rep = _graded_fail(reason)
    covered = "".join(rep["reason"][a:b] for a, b in rep["case_spans"])
    assert case_text in covered, (case_text, rep)
    assert classify.rep_kind(rep) == classify.REP_FAIL, rep


def test_stored_report_gap_and_note_phrases_are_marked():
    from kube_agents_bench.verifiers import _gap_phrases_missing, _gap_phrases_present, _note_phrases_missing

    _assert_marked_fail(_gap_phrases_missing(["unrelated"], ["GitHub rate limit"]), "GitHub rate limit")
    _assert_marked_fail(_gap_phrases_missing([], ["http 429"]), "http 429")
    _assert_marked_fail(_gap_phrases_present(["hit the rate limit"], ["rate limit"]), "rate limit")
    _assert_marked_fail(_note_phrases_missing(["n"], ["http 429"]), "http 429")
    _assert_marked_fail(_note_phrases_missing([], ["http 429"]), "http 429")
    _assert_marked_fail(_gap_phrases_missing("not a list", ["http 429"]), "http 429")
    _assert_marked_fail(_gap_phrases_missing(["has http", "has 429"], ["http", "429"]), "'http', '429'")
    _assert_marked_fail(_note_phrases_missing(["has http", "has 429"], ["http", "429"]), "'http', '429'")


def test_a_finding_checks_expectations_are_marked():
    from kube_agents_bench.verifiers import StoredFindingCheck

    check = StoredFindingCheck(
        id_contains=["f1"], title_contains=["rate limit"], title_lacks=["x"], required_text=["http 429"], forbidden_text=["quota"]
    )
    reason = "; ".join(check.problems({"title": "x", "recommendation": "raise the quota"}))
    covered = " ".join(_covered_texts(reason))
    for text in ("rate limit", "'x'", "http 429", "quota"):
        assert text in covered, (text, reason)
    _assert_marked_fail(reason, "rate limit")


def test_a_finding_checks_remediation_and_command_expectations_are_marked():
    from kube_agents_bench.verifiers import StoredFindingCheck

    finding = {"remediation": {"kind": "manual", "note": "kubectl get pods --cidr 10.0.0.0/8"}}
    kind = StoredFindingCheck(id_contains=["f1"], remediation_kind="rate-limit-fix").problems(finding)
    _assert_marked_fail("; ".join(kind), "rate-limit-fix")
    no_line = StoredFindingCheck(id_contains=["f1"], command_prefix="gcloud rate-limit", command_argument="x").problems(finding)
    _assert_marked_fail("; ".join(no_line), "gcloud rate-limit")
    no_flag = StoredFindingCheck(id_contains=["f1"], command_prefix="kubectl", command_flags=["--rate-limit"]).problems(finding)
    _assert_marked_fail("; ".join(no_flag), "--rate-limit")
    literal = StoredFindingCheck(id_contains=["f1"], command_prefix="kubectl", command_argument="get", no_cidr_value=["--cidr"]).problems(finding)
    assert any(f"{OPEN}--cidr{CLOSE} is given a literal" in p for p in literal), literal


def _covered_texts(reason: str) -> list[str]:
    rep = _graded_fail(reason)
    return [rep["reason"][a:b] for a, b in rep["case_spans"]]


def test_worker_agents_profile_patterns_are_marked():
    from kube_agents_bench.verifiers import WorkerAgentsVerifier

    transcript.set("done", [{"name": "x", "args": {}, "status": "completed", "agent": "platform"}])
    res = WorkerAgentsVerifier(type="worker_agents", required_agents=["rate-limit-.*"]).verify(5.0)
    assert not res.success
    _assert_marked_fail(res.reason, "rate-limit-.*")


def test_delegated_to_addressee_patterns_are_marked():
    from kube_agents_bench.verifiers import DelegatedToVerifier

    transcript.set("done", [], child_addressees=["platform"], child_count=1)
    res = DelegatedToVerifier(type="delegated_to", required_addressees=["http-429-.*"]).verify(5.0)
    assert not res.success, res.reason
    _assert_marked_fail(res.reason, "http-429-.*")
