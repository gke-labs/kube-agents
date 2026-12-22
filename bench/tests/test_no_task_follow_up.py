"""A follow-up message the door answers with no task: a steer, or the gateway's own answer.

The gateway answers ``no-task`` both when a follow-up lands as a steer on a task
the relay still holds and when it answers the message itself without starting a
task: a typed confirm's commit line or refusal, a refused steer. Only the steer
shows the gateway's steer acknowledgement. ``_send_follow_up_turn`` retries the
first and keeps the second as the turn's answer.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import harness, option_click
from kube_agents_bench import inject_transport as inject

GATEWAY = Path(__file__).resolve().parents[2] / "a2a" / "gateway"
CONVERSATION = "inject:devops-bench-abc/schedule-tool-creates-through-the-confirm/1"
REFUSED_NOTE = "That proposal has expired, or it was never made here. Ask again to get a new one."
COMMIT_NOTE = "✅ Created schedule eval-nightly-nodes."


def _no_task(*texts: str) -> AgentResult:
    """A follow-up the door answered no-task, as the inject path returns it."""
    line = f"{inject.refusal_detail(inject.REFUSAL_NO_TASK)}, on {CONVERSATION}: "
    return AgentResult(
        output="",
        trajectory=[],
        tokens={},
        errors=[line],
        metadata={
            "outcome": inject.OUTCOME_NOT_ACCEPTED,
            "refusal": inject.REFUSAL_NO_TASK,
            "conversation": CONVERSATION,
            "answer_texts": list(texts),
            "refusal_error": line,
        },
    )


def _opening() -> AgentResult:
    return AgentResult(
        output="Here is the proposal.",
        trajectory=[],
        tokens={},
        errors=[],
        metadata={"final_message": "Here is the proposal.", "task_id": "task-1", "run_id": "r", "case_id": "c", "repetition": "1"},
    )


def _send(monkeypatch, answers: list[AgentResult]):
    sent: list[str] = []

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append(follow_up.suffix)
        return answers[min(len(sent), len(answers)) - 1]

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    reply, failure = harness.KubeAgentsHarness()._send_follow_up_turn(
        _opening(), CONVERSATION, "Confirm proposal 1A2B3C", "[bench:templated-reply]", "/reply", 0.0
    )
    return reply, failure, sent


@pytest.mark.parametrize("note", [REFUSED_NOTE, COMMIT_NOTE], ids=["refused-confirm", "commit-line"])
def test_a_no_task_answer_without_a_steer_ack_is_the_turns_answer(monkeypatch, note):
    reply, failure, sent = _send(monkeypatch, [_no_task(note)])
    assert failure is None
    assert sent == ["/reply"], "the gateway's own answer is not retried"
    assert reply.output == note
    assert reply.metadata["final_message"] == note
    assert reply.trajectory[-1] == inject.answered_without_task_entry(CONVERSATION, note)
    assert reply.trajectory[-1]["status"] == "completed"
    assert not any(harness.INFRA_FAILURE_MARKER in e for e in reply.errors)
    assert reply.errors == [], "the door's 'started no task' line is not an error of an answered turn"


@pytest.mark.parametrize("ack", inject.STEER_ACKS)
def test_a_no_task_answer_with_a_steer_ack_is_retried_then_infrastructure(monkeypatch, ack):
    answer = _no_task(ack + ("t-9` has shown nothing on its event stream yet" if ack.endswith("`") else ""))
    reply, failure, sent = _send(monkeypatch, [answer])
    assert reply is None
    assert sent == ["/reply", "/reply-2", "/reply-3"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "was absorbed as a steer 3 times" in failure.errors[0]


def test_a_steer_ack_beside_other_text_is_still_a_steer(monkeypatch):
    reply, failure, sent = _send(monkeypatch, [_no_task(REFUSED_NOTE, inject.STEER_ACKS[1])])
    assert reply is None and len(sent) == 3


def test_a_no_task_answer_with_no_text_keeps_todays_retry(monkeypatch):
    """A deduped or silent no-task answer shows nothing: it is read as a steer, as before."""
    answered = AgentResult(
        output="done", trajectory=[], tokens={}, errors=[],
        metadata={"final_message": "done", "task_id": "task-2", "outcome": inject.OUTCOME_TERMINAL},
    )
    reply, failure, sent = _send(monkeypatch, [_no_task(), answered])
    assert failure is None
    assert sent == ["/reply", "/reply-2"]
    assert reply is answered


def test_any_other_refusal_is_still_infrastructure(monkeypatch):
    other = _no_task(REFUSED_NOTE)
    other.metadata["refusal"] = inject.REFUSAL_UNVERIFIED_AUTHOR
    reply, failure, sent = _send(monkeypatch, [other])
    assert reply is None and sent == ["/reply"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def test_shown_texts_skip_relayed_reports_and_other_kinds():
    entries = [
        {"kind": inject.ENTRY_POST, "text": "a"},
        {"kind": inject.ENTRY_EDIT, "text": "b"},
        {"kind": inject.ENTRY_POST, "text": "report", inject.ENTRY_REPORT_FIELD: True},
        {"kind": inject.ENTRY_TASK, "text": "task"},
        "not an entry",
    ]
    assert inject.shown_texts(entries) == ["a", "b"]


# --- the gateway's texts ---------------------------------------------------


def _go_string(source: Path, name: str) -> str:
    """The value of the Go string constant ``name`` in ``source``."""
    found = re.search(rf'^\s*{name}\s*=\s*"([^"]*)"$', source.read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{name} is gone from {source.name}"
    return found.group(1)


def _gateway_acks(source: Path) -> tuple[str, ...]:
    """The gateway's three steer acknowledgements, the format one cut at its first verb."""
    no_first_event = _go_string(source, "steerNoFirstEventAck")
    assert "%s" in no_first_event, "steerNoFirstEventAck no longer takes the task id"
    return (
        _go_string(source, "ackSteerQueued"),
        _go_string(source, "ackSteerSession"),
        no_first_event.split("%s", 1)[0],
    )


def test_the_steer_acks_are_the_gateways():
    """The harness tells a steer from the gateway's own answer by these texts. A
    reworded ack must fail here, not quietly turn steers into graded answers."""
    assert inject.STEER_ACKS == _gateway_acks(GATEWAY / "gateway.go")
    assert option_click.STEER_ACKS is inject.STEER_ACKS


def test_a_reworded_gateway_ack_fails_the_check(tmp_path):
    source = (GATEWAY / "gateway.go").read_text(encoding="utf-8")
    reworded = tmp_path / "gateway.go"
    reworded.write_text(source.replace("✏️ got it, I'll take that next", "✏️ noted, it's next"), encoding="utf-8")
    assert inject.STEER_ACKS != _gateway_acks(reworded)


def test_the_answer_reaches_the_merged_record(monkeypatch):
    """A caller merges the answered turn like any reply: the graded answer is the gateway's note."""
    from kube_agents_bench import pushed_report

    reply, failure, _ = _send(monkeypatch, [_no_task(COMMIT_NOTE)])
    merged = pushed_report.fold_turns(_opening(), reply, [])
    assert merged.output == COMMIT_NOTE
    assert merged.metadata["final_message"] == COMMIT_NOTE
    assert merged.trajectory[-1]["name"] == inject.ANSWERED_WITHOUT_TASK_ENTRY
