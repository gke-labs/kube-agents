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
    # It ran no task: the metadata says so, with nothing left of the refusal.
    assert reply.metadata["outcome"] == inject.OUTCOME_ANSWERED_WITHOUT_TASK
    assert "refusal" not in reply.metadata and "refusal_error" not in reply.metadata
    assert reply.metadata["terminal_state"] is None
    assert harness._turn_session_pod(reply, CONVERSATION) == ""


@pytest.mark.parametrize("ack", inject.STEER_ACKS)
def test_a_no_task_answer_with_a_steer_ack_is_retried_then_infrastructure(monkeypatch, ack):
    answer = _no_task(ack + ("t-9` has shown nothing on its event stream yet" if ack.endswith("`") else ""))
    reply, failure, sent = _send(monkeypatch, [answer])
    assert reply is None
    assert sent == ["/reply", "/reply-2", "/reply-3"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "was absorbed as a steer 3 times" in failure.errors[0]


RUNNING_TASK_TEXTS = {
    "profile-while-running": "not started: a task is still running here; stop it or wait for it before asking an agent profile",
    "confirm-while-running": "not started: a task is still running here; stop it or wait for it before confirming a change",
    "fan-out": "⚠️ 3 delegated tasks are running. Say stop to cancel them.",
    "fan-out-one": "⚠️ 1 delegated task is running. Say stop to cancel it.",
    "delegation": "🚫 not allowed to reach cluster from here",
    "change-requested": inject.RUNNING_TASK_NOTICES[5],
    "not-requester": inject.RUNNING_TASK_NOTICES[6],
    "owner-cleared": inject.RUNNING_TASK_NOTICES[7],
    "tier": "⚠️ not sent: the running task is at tier admin and you're at tier read; ask someone at that tier to pass it on, or ask in a new thread",
    "steer-not-sent": "⚠️ could not send that to the running task; it is still working on the original instruction",
}


@pytest.mark.parametrize("text", list(RUNNING_TASK_TEXTS.values()), ids=list(RUNNING_TASK_TEXTS))
def test_a_notice_that_a_task_is_still_running_is_retried_then_infrastructure(monkeypatch, text):
    """A confirm in the relay-clear window gets a "still running" notice, not a steer ack;
    it is the same race, so it is sent again, and after the attempts it is infrastructure."""
    reply, failure, sent = _send(monkeypatch, [_no_task(text)])
    assert reply is None
    assert sent == ["/reply", "/reply-2", "/reply-3"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def test_a_steer_ack_beside_other_text_is_still_a_steer(monkeypatch):
    reply, failure, sent = _send(monkeypatch, [_no_task(REFUSED_NOTE, inject.STEER_ACKS[1])])
    assert reply is None and len(sent) == 3


def test_a_no_task_answer_with_no_text_keeps_todays_retry(monkeypatch):
    """An answer whose entries show no text (only reports, task entries, empty posts) is read as a steer, as before."""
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


# Each running-task notice: its Go file and constant, in RUNNING_TASK_NOTICES' order.
NOTICE_CONSTANTS = (
    ("profiles.go", "noticeProfileWhileRunning"),
    ("profiles.go", "noticeConfirmWhileRunning"),
    ("fanout.go", "noticeFanOutSteer"),
    ("fanout.go", "noticeFanOutSteerOne"),
    ("delegation.go", "noticeDelegationNotAllowed"),
    ("gateway.go", "noticeSteerChangeRequested"),
    ("gateway.go", "noticeSteerNotRequester"),
    ("gateway.go", "noticeSteerOwnerCleared"),
    ("tier_membership.go", "noticeSteerTierDiffers"),
    ("gateway.go", "noticeSteerNotSent"),
)


def _go_string_any(source: Path, name: str) -> str:
    """As :func:`_go_string`, for a constant declared alone (``const name = "..."``) too."""
    found = re.search(rf'^\s*(?:const\s+)?{name}\s*=\s*"([^"]*)"$', source.read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{name} is gone from {source.name}"
    return found.group(1)


def _longest_fixed_text(value: str) -> str:
    return max(re.split(r"%[sdv]", value), key=len)


def _gateway_notices(root: Path) -> tuple[str, ...]:
    return tuple(_longest_fixed_text(_go_string_any(root / f, name)) for f, name in NOTICE_CONSTANTS)


def test_the_running_task_notices_are_the_gateways():
    """A reworded notice must fail here, not quietly turn a race into a graded answer."""
    assert inject.RUNNING_TASK_NOTICES == _gateway_notices(GATEWAY)


def test_a_reworded_running_task_notice_fails_the_check(tmp_path):
    for f, _ in NOTICE_CONSTANTS:
        (tmp_path / f).write_text((GATEWAY / f).read_text(encoding="utf-8"), encoding="utf-8")
    profiles = tmp_path / "profiles.go"
    profiles.write_text(
        profiles.read_text(encoding="utf-8").replace("before confirming a change", "before you confirm"), encoding="utf-8"
    )
    assert inject.RUNNING_TASK_NOTICES != _gateway_notices(tmp_path)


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


def test_the_door_answers_entries_reach_the_follow_up_result(monkeypatch):
    """The wiring: a real InjectTask's answer entries become the follow-up's answer texts."""
    from kube_agents_bench import pushed_report

    class OfflineTask(inject.InjectTask):
        def preflight(self):
            return inject.Probe(grace_seconds=1.0)

    def request(url, timeout, token, payload=None):
        return {
            "conversation": CONVERSATION,
            "refusal": inject.REFUSAL_NO_TASK,
            "note": "answered without a task",
            "entries": [
                {"seq": 4, "kind": inject.ENTRY_POST, "text": COMMIT_NOTE},
                {"seq": 5, "kind": inject.ENTRY_POST, "text": "a relayed report", inject.ENTRY_REPORT_FIELD: True},
            ],
        }

    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "tok")
    monkeypatch.setenv("AGENT_INJECT_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(inject, "_request", request)
    monkeypatch.setattr(harness.inject, "InjectTask", OfflineTask)
    monkeypatch.setattr(harness, "_inject_identity", lambda: pytest.fail("a follow-up minted a new identity"))
    follow_up = harness._InjectFollowUp(
        conversation=CONVERSATION, run_id="r", case_id="c", repetition="1", suffix=pushed_report.REPLY_SUFFIX,
    )
    got = harness.KubeAgentsHarness()._execute_inject("Confirm proposal 1A2B3C", follow_up=follow_up)
    assert got.metadata["outcome"] == inject.OUTCOME_NOT_ACCEPTED
    assert got.metadata["answer_texts"] == [COMMIT_NOTE]


def test_option_click_reads_the_no_first_event_ack_as_a_steer():
    """option_click shares the acks now, so the third one, the no-first-event ack, counts too."""
    texts = [{"kind": inject.ENTRY_POST, "text": "✏️ steering sent — task `t-9` has shown nothing on its event stream yet"}]
    got = option_click.refused_entry(texts, inject.REFUSAL_NO_TASK, "")
    assert got["args"]["steer_acknowledged"] is True
    assert got["status"] == "error"
