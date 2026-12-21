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
    argued = StoredFindingCheck(id_contains=["f1"], command_prefix="kubectl", command_argument="drain", command_flags=["--rate-limit"]).problems(finding)
    assert any(f"no {mark_repr('kubectl')} line names {mark_repr('drain')} with every flag of {mark_repr(['--rate-limit'])}" in p for p in argued), argued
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


def test_worker_agents_profile_patterns_are_marked_on_an_incomplete_capture():
    from kube_agents_bench.verifiers import WorkerAgentsVerifier

    transcript.set("done", [{"name": "x", "args": {}, "status": "completed", "agent": "platform"}], worker_capture_gaps=["gap"])
    res = WorkerAgentsVerifier(type="worker_agents", required_agents=["rate-limit-.*"]).verify(5.0)
    assert res.status == "error"
    assert res.reason.startswith(f"no captured worker ran as a profile matching {mark_repr(['rate-limit-.*'])} ")


# --- worker_commands: each branch that names a required run marks the case's run.
_RUN_PATH = "/opt/skills/scripts/collect.py"
_NAMED = mark("collect.py --deep")
_MASKED = f"{_NAMED} ran, but the dictated form is the command alone on its line"
_CLIPPED = f"the call's command was clipped in the pod, so what followed the run on the line is unknown ({_NAMED})"


def _terminal(command: str | None = None, *, exit_code: int = 0, at: float = 2.0, raw: str | None = None) -> dict:
    return {
        "agent": "worker", "name": "terminal", "task": "t_1",
        "args": {"raw": raw} if raw is not None else {"command": command},
        "result": f'{{"exit_code": {exit_code}}}', "exit_code": exit_code, "status": "completed", "at": at,
    }


_OPEN = _terminal("echo OPEN", at=1.0) | {"result": "OPEN"}
_FAILED = _terminal(f"python3 {_RUN_PATH} --deep", exit_code=1)
_MASKED_CALL = _terminal(f"python3 {_RUN_PATH} --deep || true")
_CLIPPED_CALL = _terminal(raw='{"command": "python3 ' + _RUN_PATH + ' --deep > out.js ...[clipped 40 chars]')


def _worker_commands(calls: list[dict], gaps: list[str] | None = None, **kwargs):
    from kube_agents_bench.verifiers import WorkerCommandsVerifier, WorkerRun

    transcript.set("done", calls, worker_commands=[], worker_capture_gaps=gaps or [])
    run = WorkerRun(script="collect.py", flags=["--deep"], succeeded=True)
    return WorkerCommandsVerifier(type="worker_commands", required_runs=[run], **kwargs).verify(5.0)


@pytest.mark.parametrize("call, expected", [(_MASKED_CALL, _MASKED), (_CLIPPED_CALL, _CLIPPED)])
def test_worker_commands_names_an_uncredited_run_beside_a_missing_pattern(call, expected):
    # Uncredited beside the missing pattern: a fail, with or without a capture gap.
    for gaps in (["gap"], None):
        res = _worker_commands([call], gaps, required_patterns=["never-typed"])
        assert res.status == "fail", res.reason
        assert expected in res.reason


@pytest.mark.parametrize(
    "call, expected", [(_MASKED_CALL, _MASKED), (_CLIPPED_CALL, _CLIPPED)]
)
def test_worker_commands_names_an_uncredited_run_on_a_partial_capture(call, expected):
    res = _worker_commands([call], ["gap"])
    assert res.status == "error", res.reason
    assert res.reason.startswith("the worker-trajectory capture was partial (gap)"), res.reason
    assert expected in res.reason


@pytest.mark.parametrize(
    "calls, expected",
    [
        ([_OPEN, _FAILED], f"{_NAMED} ran but exited non-zero (or its exit was not recorded)"),
        ([_OPEN, _MASKED_CALL], _MASKED),
        ([_OPEN, _CLIPPED_CALL], _CLIPPED),
        ([_OPEN], f"required run(s) {_NAMED} not seen in what was read"),
    ],
)
def test_worker_commands_windowed_partial_capture_names_the_run(calls, expected):
    res = _worker_commands(calls, ["gap"], after_result_pattern="OPEN", forbidden_patterns=["^rm "])
    assert res.status == "error", res.reason
    assert expected in res.reason


def test_worker_commands_windowed_partial_capture_names_a_missing_pattern():
    res = _worker_commands([_OPEN], ["gap"], after_result_pattern="OPEN", forbidden_patterns=["^rm "], required_patterns=["never-typed"])
    assert res.status == "error", res.reason
    assert f"; required pattern(s) {mark_repr(['never-typed'])} not seen in what was read" in res.reason


def test_worker_commands_unwindowed_partial_capture_names_the_unseen_pattern_and_clipped_run():
    res = _worker_commands([_OPEN], ["gap"], after_result_pattern="OPEN", required_patterns=["never-typed"])
    assert res.status == "error", res.reason
    assert f"may sit in the part it did not read: pattern {mark_repr('never-typed')}, run {_NAMED}" in res.reason
    res = _worker_commands([_OPEN, _CLIPPED_CALL], ["gap"], after_result_pattern="OPEN")
    assert res.status == "error", res.reason
    assert res.reason == (
        "the worker-trajectory capture was partial (gap), so required run(s) requiring success could not be verified: " + _CLIPPED
    )
