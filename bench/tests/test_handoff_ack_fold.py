"""A platform turn's hand-off acknowledgement is progress, not the answer (#8908).

The inject door is driven as Discord is, and on Discord, as on Slack, a turn
that hands the ask to kanban cards posts its acknowledgement ("reviewing
inference-gpu.") and the card's report follows as its own post. That is the
product's shape, and it stays. What this pins is the grader's reading of it:
with the door's hand-off mark on the turn's terminal, the turn's own text is
moved behind the delivered report once one arrives, so the answer opens on the
report and nothing the turn said is dropped. With no mark, or no report,
nothing changes.
"""

from __future__ import annotations

from kube_agents_bench import chat_shape, harness, verifiers
from kube_agents_bench import inject_transport as inject
from devops_bench.agents import AgentResult

ACK = "reviewing inference-gpu."
REPORT = "Result of delegated task card-1:\n**inference-gpu is pending on a full L4 pool.**"


ACK_SECTION = f"Acknowledgement from delegating task root:\n{ACK}"


def _fold(*, cards: bool | None, route: str = "platform", state: str = "completed") -> inject.Fold:
    fold = inject.Fold("root")
    fold.apply({"seq": 1, "kind": inject.ENTRY_TASK, "taskId": "root"})
    fold.apply({"seq": 2, "kind": inject.ENTRY_POST, "text": ACK, "messageId": "m-2"})
    terminal = {"seq": 3, "kind": inject.ENTRY_TERMINAL, "taskId": "root", "state": state, "source": "executor"}
    if cards is not None:
        terminal[inject.ENTRY_CARDS_FIELD] = cards
    fold.apply(terminal)
    fold.route = route
    return fold


def _result(text: str) -> AgentResult:
    result = AgentResult(output=text, trajectory=[])
    result.metadata["final_message"] = text
    return result


def test_the_door_mark_is_read_off_the_turns_own_terminal() -> None:
    assert _fold(cards=True).handed_to_cards is True
    assert _fold(cards=False).handed_to_cards is False
    assert _fold(cards=None).handed_to_cards is False
    # Another task's terminal carries no mark for this one.
    fold = _fold(cards=None)
    fold.apply({"seq": 4, "kind": inject.ENTRY_TERMINAL, "taskId": "other", "state": "completed", inject.ENTRY_CARDS_FIELD: True})
    assert fold.handed_to_cards is False


def test_a_marked_acknowledgement_follows_the_report_once_one_is_delivered() -> None:
    result = _result(f"{ACK}\n\n{REPORT}")
    harness._lift_handoff_ack(result, _fold(cards=True), profile=False)
    assert result.metadata["final_message"] == f"{REPORT}\n\n{ACK_SECTION}"
    assert result.output == f"{REPORT}\n\n{ACK_SECTION}"


def test_the_moved_acknowledgement_is_its_own_section_no_parser_reads_as_the_report() -> None:
    """Under its own header, the acknowledgement ends the report's section: the
    answer, the delivered results and the message count read as they did with
    the acknowledgement ahead."""
    before = f"{ACK}\n\n{REPORT}"
    result = _result(before)
    harness._lift_handoff_ack(result, _fold(cards=True), profile=False)
    after = result.metadata["final_message"]
    assert chat_shape.answer_text(after) == chat_shape.answer_text(before)
    assert chat_shape.bot_messages(after) == chat_shape.bot_messages(before) == 2
    assert verifiers._delivered_results(after) == verifiers._delivered_results(before)


def test_a_marked_turn_that_did_not_complete_keeps_its_text() -> None:
    """The mark rides only a completed terminal; a failed or canceled chain's
    text leads as before."""
    for state in ("failed", "canceled"):
        text = f"{ACK}\n\n{REPORT}"
        result = _result(text)
        harness._lift_handoff_ack(result, _fold(cards=True, state=state), profile=False)
        assert result.metadata["final_message"] == text


def test_a_turn_that_answered_and_filed_a_card_keeps_what_it_said() -> None:
    """The mark means the turn filed cards, not that it said nothing else: a
    turn that answered and filed a card still has its answer graded, behind
    the report."""
    said = "inference-gpu is Pending: the L4 pool is at its max size. I filed a card to check quota."
    fold = inject.Fold("root")
    fold.apply({"seq": 1, "kind": inject.ENTRY_TASK, "taskId": "root"})
    fold.apply({"seq": 2, "kind": inject.ENTRY_POST, "text": said, "messageId": "m-2"})
    fold.apply({"seq": 3, "kind": inject.ENTRY_TERMINAL, "taskId": "root", "state": "completed", inject.ENTRY_CARDS_FIELD: True})
    fold.route = "platform"
    result = _result(f"{said}\n\n{REPORT}")
    harness._lift_handoff_ack(result, fold, profile=False)
    assert said in result.metadata["final_message"]
    assert result.metadata["final_message"].startswith(REPORT)


def test_a_question_alone_is_not_a_report_to_open_on() -> None:
    """A card that paused on a question delivers no report: the turn's text
    stays first."""
    question = "Question from delegated task card-1:\nwhich project?"
    result = _result(f"{ACK}\n\n{question}")
    harness._lift_handoff_ack(result, _fold(cards=True), profile=False)
    assert result.metadata["final_message"] == f"{ACK}\n\n{question}"


def test_an_unmarked_turn_keeps_its_text() -> None:
    for cards in (False, None):
        text = f"{ACK}\n\n{REPORT}"
        result = _result(text)
        harness._lift_handoff_ack(result, _fold(cards=cards), profile=False)
        assert result.metadata["final_message"] == text
        assert result.output == text


def test_a_marked_turn_whose_report_never_arrived_keeps_its_acknowledgement() -> None:
    """No delivered report: the acknowledgement stays the whole graded text, so
    a check that wants the answer still fails on it, rather than passing on an
    empty text."""
    result = _result(ACK)
    harness._lift_handoff_ack(result, _fold(cards=True), profile=False)
    assert result.metadata["final_message"] == ACK
    assert result.output == ACK


def test_the_session_route_and_a_profile_turn_are_left_to_their_own_folds() -> None:
    for fold, profile in ((_fold(cards=True, route=inject.ROUTE_SESSION), False), (_fold(cards=True), True)):
        text = f"{ACK}\n\n{REPORT}"
        result = _result(text)
        harness._lift_handoff_ack(result, fold, profile=profile)
        assert result.metadata["final_message"] == text


def test_text_that_is_not_the_turns_posts_is_left_alone() -> None:
    """A deliverable adopted from the stream, or a router that wrote more
    than its posts, is not the acknowledgement this lifts."""
    text = f"something else entirely\n\n{REPORT}"
    result = _result(text)
    harness._lift_handoff_ack(result, _fold(cards=True), profile=False)
    assert result.metadata["final_message"] == text
