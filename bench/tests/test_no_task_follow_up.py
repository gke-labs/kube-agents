"""A follow-up message the door answers with no task: the gateway's own answer, or anything else.

The gateway answers ``no-task`` for many things: a typed ``Confirm proposal
<code>`` it settled or refused, a steer onto a task the relay still holds, a
notice that a task is still running, a transient "not started" refusal. Only
the first is the gateway answering the message itself, and only a known
answer counts as one: a confirm refusal or default commit line from
``confirm.go`` (``inject_transport.CONFIRM_ANSWERS``), or a line shown both as
an edit and a post, which is how ``settleProposal`` answers a text card.
``_send_follow_up_turn`` keeps that as the turn's answer and retries anything
else, then calls it infrastructure, as before.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import harness, option_click, pushed_report
from kube_agents_bench import inject_transport as inject

GATEWAY = Path(__file__).resolve().parents[2] / "a2a" / "gateway"
CONVERSATION = "inject:devops-bench-abc/schedule-tool-creates-through-the-confirm/1"
GONE = inject.CONFIRM_ANSWERS[0]
NOT_YOURS = inject.CONFIRM_ANSWERS[2]
DONE = "✅ Done."
COMMIT_LINE = "✅ Created schedule eval-nightly-nodes."


def _no_task(*texts: str, settled: tuple[str, ...] = ()) -> AgentResult:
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
            "settled_lines": list(settled),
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


def _assert_retried_then_infra(reply, failure, sent):
    assert reply is None
    assert sent == ["/reply", "/reply-2", "/reply-3"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "was absorbed as a steer 3 times" in failure.errors[0]


# --- the gateway's own answers: kept once ----------------------------------

ANSWERS = {
    "confirm-gone": (_no_task(GONE), GONE),
    "not-yours": (_no_task(NOT_YOURS), NOT_YOURS),
    "default-commit": (_no_task(DONE, settled=(DONE,)), DONE),
    "hook-commit-line": (_no_task(COMMIT_LINE, settled=(COMMIT_LINE,)), COMMIT_LINE),
}


@pytest.mark.parametrize("answer,note", list(ANSWERS.values()), ids=list(ANSWERS))
def test_a_known_gateway_answer_is_the_turns_answer(monkeypatch, answer, note):
    reply, failure, sent = _send(monkeypatch, [answer])
    assert failure is None
    assert sent == ["/reply"], "the gateway's own answer is not retried"
    assert reply.output == note
    assert reply.metadata["final_message"] == note
    assert reply.trajectory[-1] == inject.answered_without_task_entry(CONVERSATION, note)
    assert not any(harness.INFRA_FAILURE_MARKER in e for e in reply.errors)
    assert reply.errors == [], "the door's 'started no task' line is not an error of an answered turn"
    # It ran no task: the metadata says so, with nothing left of the refusal.
    assert reply.metadata["outcome"] == inject.OUTCOME_ANSWERED_WITHOUT_TASK
    assert not {"refusal", "refusal_error", "settled_lines"} & set(reply.metadata)
    assert reply.metadata["terminal_state"] is None
    assert harness._turn_session_pod(reply, CONVERSATION) == ""


def test_a_line_shown_as_edit_and_post_is_said_once(monkeypatch):
    """settleProposal edits the card and posts the same line: the answer carries it once."""
    reply, _, _ = _send(monkeypatch, [_no_task(COMMIT_LINE, COMMIT_LINE, settled=(COMMIT_LINE,))])
    assert reply.output == COMMIT_LINE


def test_the_answer_reaches_the_merged_record(monkeypatch):
    """A caller merges the answered turn like any reply: the graded answer is the gateway's note."""
    reply, _, _ = _send(monkeypatch, [_no_task(COMMIT_LINE, settled=(COMMIT_LINE,))])
    merged = pushed_report.fold_turns(_opening(), reply, [])
    assert merged.output == COMMIT_LINE
    assert merged.metadata["final_message"] == COMMIT_LINE
    assert merged.trajectory[-1]["name"] == inject.ANSWERED_WITHOUT_TASK_ENTRY


# --- anything else: retried, then infrastructure, as before ----------------

RETRIED = {
    # Transient "not started" refusals, by where the gateway writes them.
    "cap-wait (spawn.go)": "⚠️ not started: other conversations were starting session workers and this one waited too long — try again in a moment",
    "pod-count (spawn.go)": "⚠️ not started: can't count the running session workers right now — try again in a moment",
    "retireRefusalNotStarted (gateway.go)": "⚠️ not started: could not close the previous task on the bus; try again in a moment",
    # A message that landed while the earlier task was still active.
    "noticeConfirmWhileRunning": "⚠️ not started: a task is still running here; stop it or wait for it before confirming a change",
    "noticeSteerNotSent": "⚠️ could not send that to the running task; it is still working on the original instruction",
    "ackSteerSession": inject.STEER_ACKS[1],
    "steerNoFirstEventAck": inject.STEER_ACKS[2] + "t-9` has shown nothing on its event stream yet",
    # A text nothing in the bench knows.
    "unknown": "something the gateway says that no case has seen",
    # A confirm-shaped line that isn't a settled proposal's (shown once, as a post).
    "commit-line-posted-alone": COMMIT_LINE,
}


@pytest.mark.parametrize("text", list(RETRIED.values()), ids=list(RETRIED))
def test_any_other_no_task_answer_is_retried_then_infrastructure(monkeypatch, text):
    _assert_retried_then_infra(*_send(monkeypatch, [_no_task(text)]))


def test_the_unchecked_line_asks_to_try_again_so_it_is_retried(monkeypatch):
    """proposalUncheckedLine is a confirm answer, but a transient one: not in CONFIRM_ANSWERS."""
    unchecked = _go_string(GATEWAY / "confirm.go", "proposalUncheckedLine")
    assert unchecked not in inject.CONFIRM_ANSWERS
    _assert_retried_then_infra(*_send(monkeypatch, [_no_task(unchecked)]))


def test_a_no_task_answer_with_no_text_keeps_todays_retry(monkeypatch):
    """An answer whose entries show no text (only reports, task entries, empty posts) is retried, as before."""
    answered = AgentResult(
        output="done", trajectory=[], tokens={}, errors=[],
        metadata={"final_message": "done", "task_id": "task-2", "outcome": inject.OUTCOME_TERMINAL},
    )
    reply, failure, sent = _send(monkeypatch, [_no_task(), answered])
    assert failure is None
    assert sent == ["/reply", "/reply-2"]
    assert reply is answered


def test_any_other_refusal_code_is_still_infrastructure(monkeypatch):
    other = _no_task(GONE)
    other.metadata["refusal"] = inject.REFUSAL_UNVERIFIED_AUTHOR
    reply, failure, sent = _send(monkeypatch, [other])
    assert reply is None and sent == ["/reply"]
    assert failure.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


# --- the entries ------------------------------------------------------------


def test_shown_texts_skip_relayed_reports_and_other_kinds():
    entries = [
        {"kind": inject.ENTRY_POST, "text": "a"},
        {"kind": inject.ENTRY_EDIT, "text": "b"},
        {"kind": inject.ENTRY_POST, "text": "report", inject.ENTRY_REPORT_FIELD: True},
        {"kind": inject.ENTRY_TASK, "text": "task"},
        "not an entry",
    ]
    assert inject.shown_texts(entries) == ["a", "b"]


def test_settled_lines_are_those_shown_as_edit_and_post():
    entries = [
        {"kind": inject.ENTRY_EDIT, "text": COMMIT_LINE},
        {"kind": inject.ENTRY_POST, "text": COMMIT_LINE},
        {"kind": inject.ENTRY_POST, "text": "a post alone"},
        {"kind": inject.ENTRY_EDIT, "text": "an edit alone"},
        {"kind": inject.ENTRY_POST, "text": "relayed", inject.ENTRY_REPORT_FIELD: True},
        {"kind": inject.ENTRY_EDIT, "text": "relayed", inject.ENTRY_REPORT_FIELD: True},
    ]
    assert inject.settled_lines(entries) == [COMMIT_LINE]


class _OfflineTask(inject.InjectTask):
    def preflight(self):
        return inject.Probe(grace_seconds=1.0)


def _follow_up_through_the_door(monkeypatch, entries: list[dict], **body) -> AgentResult:
    def request(url, timeout, token, payload=None):
        return {"conversation": CONVERSATION, "refusal": inject.REFUSAL_NO_TASK, "note": "answered", "entries": entries, **body}

    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "tok")
    monkeypatch.setenv("AGENT_INJECT_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(inject, "_request", request)
    monkeypatch.setattr(harness.inject, "InjectTask", _OfflineTask)
    monkeypatch.setattr(harness, "_inject_identity", lambda: pytest.fail("a follow-up minted a new identity"))
    follow_up = harness._InjectFollowUp(
        conversation=CONVERSATION, run_id="r", case_id="c", repetition="1", suffix=pushed_report.REPLY_SUFFIX,
    )
    return harness.KubeAgentsHarness()._execute_inject("Confirm proposal 1A2B3C", follow_up=follow_up)


def test_the_door_answers_entries_reach_the_follow_up_result(monkeypatch):
    """The wiring: a real InjectTask's answer entries become the follow-up's texts and settled lines,
    each text once, with a relayed report left out."""
    got = _follow_up_through_the_door(
        monkeypatch,
        [
            {"seq": 4, "kind": inject.ENTRY_EDIT, "text": COMMIT_LINE},
            {"seq": 5, "kind": inject.ENTRY_POST, "text": COMMIT_LINE},
            {"seq": 6, "kind": inject.ENTRY_POST, "text": "a relayed report", inject.ENTRY_REPORT_FIELD: True},
        ],
    )
    assert got.metadata["outcome"] == inject.OUTCOME_NOT_ACCEPTED
    assert got.metadata["answer_texts"] == [COMMIT_LINE]
    assert got.metadata["settled_lines"] == [COMMIT_LINE]


# A repeat of the message id answered from the first submission: the door
# hands back every entry from the start of the conversation, here an old
# settled confirm (edit and post) and a confirm refusal from earlier turns.
WHOLE_TRANSCRIPT = [
    {"seq": 1, "kind": inject.ENTRY_EDIT, "text": COMMIT_LINE},
    {"seq": 2, "kind": inject.ENTRY_POST, "text": COMMIT_LINE},
    {"seq": 3, "kind": inject.ENTRY_POST, "text": GONE},
]
DEDUPLICATED = {
    "in-memory": {"deduplicated": True},
    "durable-matched": {"note": inject.INJECT_MATCHED_NOTE + "answered with the task it started, and nothing was started for this one"},
}


@pytest.mark.parametrize("body", list(DEDUPLICATED.values()), ids=list(DEDUPLICATED))
def test_a_deduplicated_answer_keeps_no_entries_as_its_answer(monkeypatch, body):
    got = _follow_up_through_the_door(monkeypatch, WHOLE_TRANSCRIPT, **body)
    assert got.metadata["answer_texts"] == [] and got.metadata["settled_lines"] == []
    assert got.metadata["deduplicated_answer"] is True


@pytest.mark.parametrize("body", list(DEDUPLICATED.values()), ids=list(DEDUPLICATED))
def test_a_deduplicated_no_task_answer_is_retried_then_infrastructure_never_answered(monkeypatch, body):
    """The whole transcript must never grade a typed confirm: even with a confirm line and an
    old edit-and-post pair in it, a deduplicated answer is retried, then infrastructure."""
    door = _follow_up_through_the_door(monkeypatch, WHOLE_TRANSCRIPT, **body)
    _assert_retried_then_infra(*_send(monkeypatch, [door]))


def test_the_harness_does_not_answer_from_a_deduplicated_answer_even_with_texts(monkeypatch):
    """The second guard: a deduplicated answer that still carries texts is not classified."""
    answer = _no_task(GONE, settled=(COMMIT_LINE,))
    answer.metadata["deduplicated_answer"] = True
    _assert_retried_then_infra(*_send(monkeypatch, [answer]))


def test_the_matched_note_is_the_gateways():
    source = (GATEWAY / "inject_recovery.go").read_text(encoding="utf-8")
    found = re.search(r'const injectMatchedNote = "([^"]*)"', source)
    assert found, "injectMatchedNote is gone from inject_recovery.go"
    assert found.group(1) == inject.INJECT_MATCHED_NOTE


# --- the gateway's texts ---------------------------------------------------


def _go_string(source: Path, name: str) -> str:
    """The value of the Go string constant ``name`` in ``source``."""
    found = re.search(rf'^\s*{name}\s*=\s*"([^"]*)"$', source.read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{name} is gone from {source.name}"
    return found.group(1)


def _longest_fixed_text(value: str) -> str:
    return max(re.split(r"%[sdv]", value), key=len)


# Each confirm answer: its constant in confirm.go, in CONFIRM_ANSWERS' order.
CONFIRM_CONSTANTS = (
    "proposalGoneNotice",
    "proposalPressTheCardNotice",
    "proposalNotYoursNotice",
    "proposalLapsedLine",
    "proposalCancelledLine",
    "proposalFailedLine",
)


def _gateway_confirm_answers(confirm_go: Path) -> tuple[str, ...]:
    source = confirm_go.read_text(encoding="utf-8")
    default = re.search(r'line = "(✅[^"]*)"', source)
    assert default, "the confirm hook's default commit line is gone from confirm.go"
    return (*(_longest_fixed_text(_go_string(confirm_go, name)) for name in CONFIRM_CONSTANTS), default.group(1))


def test_the_confirm_answers_are_the_gateways():
    """A reworded answer must fail here, not quietly turn the gateway's answer into a retried race."""
    assert inject.CONFIRM_ANSWERS == _gateway_confirm_answers(GATEWAY / "confirm.go")


def test_a_reworded_confirm_answer_fails_the_check(tmp_path):
    reworded = tmp_path / "confirm.go"
    reworded.write_text(
        (GATEWAY / "confirm.go").read_text(encoding="utf-8").replace("❎ Cancelled. Nothing was changed.", "❎ Cancelled."),
        encoding="utf-8",
    )
    assert inject.CONFIRM_ANSWERS != _gateway_confirm_answers(reworded)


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
    """option_click tells a steer from a refused click by these texts."""
    assert inject.STEER_ACKS == _gateway_acks(GATEWAY / "gateway.go")
    assert option_click.STEER_ACKS is inject.STEER_ACKS


def test_a_reworded_gateway_ack_fails_the_check(tmp_path):
    source = (GATEWAY / "gateway.go").read_text(encoding="utf-8")
    reworded = tmp_path / "gateway.go"
    reworded.write_text(source.replace("✏️ got it, I'll take that next", "✏️ noted, it's next"), encoding="utf-8")
    assert inject.STEER_ACKS != _gateway_acks(reworded)


def test_option_click_reads_the_no_first_event_ack_as_a_steer():
    """option_click shares the acks now, so the third one, the no-first-event ack, counts too."""
    texts = [{"kind": inject.ENTRY_POST, "text": "✏️ steering sent — task `t-9` has shown nothing on its event stream yet"}]
    got = option_click.refused_entry(texts, inject.REFUSAL_NO_TASK, "")
    assert got["args"]["steer_acknowledged"] is True
    assert got["status"] == "error"
