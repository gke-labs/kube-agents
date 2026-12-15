"""Case patterns know every header a delivered section opens with.

The harness opens each delivered section of the final message with a header
(``chat_shape.DELIVERED_HEADER``): a card's result, a paused card's question,
an artifact, and, since a hand-off turn's acknowledgement moved behind the
delivered sections (``harness._lift_handoff_ack``), that acknowledgement.
Case patterns that walk a section up to the next one list those headers as
the section's end. #9123 added the acknowledgement header to
``chat_shape`` and the harness but not to the cases, so a declared next step
followed by the acknowledgement read as not ending the answer, and an
acknowledgement check read the head of a final message that now opens on a
result. The list below is derived from ``DELIVERED_HEADER`` itself, so the
next header added there fails here until every case pattern accepts it.

Every fixture is made up; no run's report text is committed
(.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from conftest import check_passes

from kube_agents_bench import chat_shape

TASKS = Path(__file__).resolve().parent.parent / "tasks"


def delivered_headers() -> list[str]:
    """Each header in ``DELIVERED_HEADER`` as a case pattern spells it.

    Case patterns run on the normalized, lowercased report and name a header
    by its words up to the id: ``result of delegated task ``, ``artifact
    [^\\n]* produced by delegated task ``.
    """
    body = chat_shape.DELIVERED_HEADER.pattern
    assert body.startswith("^(?:") and body.endswith("):\\n"), body
    alternatives = body[len("^(?:") : -len("):\\n")].split("|")
    out = []
    for alt in alternatives:
        assert alt.endswith(r"\S+"), alt
        out.append(alt[: -len(r"\S+")].lower())
    return out


def test_the_derived_list_has_every_header_the_harness_writes():
    headers = delivered_headers()
    for prefix in (chat_shape.RESULT_HEADER_PREFIX, chat_shape.ACK_HEADER_PREFIX):
        assert prefix.lower() in headers


# A terminator list is a group of alternatives that names a delivered header
# followed by another: `result of delegated task |question from ...`. A
# pattern that names one header as an anchor (`result of delegated task
# \S+:\n`) isn't one.
_TERMINATOR_START = re.compile(r"result of delegated task \|")


def terminator_lists() -> list[tuple[str, str, str]]:
    """Every terminator list in every case's patterns: (case, check, group)."""
    found = []
    for task in sorted(TASKS.glob("*/task.yaml")):
        doc = yaml.safe_load(task.read_text())
        for check in doc.get("verification_spec") or []:
            spec = check.get("check") or {}
            for key in ("forbidden_patterns", "required_patterns", "any_of_patterns"):
                for pattern in spec.get(key) or []:
                    for m in _TERMINATOR_START.finditer(pattern):
                        end = pattern.index(")", m.start())
                        found.append((task.parent.name, check["name"], pattern[m.start() : end]))
    return found


def test_there_are_terminator_lists_to_check():
    assert len(terminator_lists()) >= 10


@pytest.mark.parametrize(("case", "check", "group"), terminator_lists())
def test_every_terminator_list_names_every_delivered_header(case, check, group):
    missing = [h for h in delivered_headers() if h not in group]
    assert not missing, f"{case} / {check}: the section-end list leaves out {missing}"


# chat-answer-declares-next-step: the answer ends on its declared step, and
# the acknowledgement after it is a delivered section, not more answer.

NEXT = "chat-answer-declares-next-step"
REPORT_WITH_STEP = (
    "Result of delegated task t-1:\n"
    "payments-api in seeded-debug is crashlooping: the container is OOMKilled at its 64Mi limit.\n"
    "[next: open a pull request to raise payments-api's memory limit]\n"
)
ACK = "Acknowledgement from delegating task t-0:\nchecking payments-api.\n"


def test_a_declared_step_followed_by_the_acknowledgement_ends_the_answer():
    assert check_passes(NEXT, "an-answer-ends-on-a-declared-next-step", REPORT_WITH_STEP + "\n" + ACK)


def test_a_declared_step_with_text_after_it_still_fails():
    report = REPORT_WITH_STEP + "Let me know if you want anything else.\n\n" + ACK
    assert not check_passes(NEXT, "an-answer-ends-on-a-declared-next-step", report)


def test_a_step_in_the_report_and_one_in_the_acknowledgement_are_two_messages():
    ack = "Acknowledgement from delegating task t-0:\nchecking payments-api.\n[next: show me the logs]\n"
    assert check_passes(NEXT, "no-answer-declares-two-steps", REPORT_WITH_STEP + "\n" + ack)


# chat-voice-ack-names-target grades the acknowledgement: at the head of the
# final message when the turn's text leads (no hand-off mark), and under its
# own header after the delivered sections when it was lifted.

VOICE = "chat-voice-ack-names-target"
RESULT = "Result of delegated task t-1:\ncheckout-gateway is restarting: 14 restarts in the last hour, OOMKilled.\n"


def lifted(ack: str, result: str = RESULT) -> str:
    return result + "\nAcknowledgement from delegating task t-0:\n" + ack + "\n"


def leading(ack: str, result: str = RESULT) -> str:
    return ack + "\n\n" + result


SHAPES = {"lifted": lifted, "leading": leading}
CHECKS = (
    "the-specialists-answer-follows",
    "the-ack-names-its-target",
    "the-ack-is-not-a-receipt",
    "no-apology-or-sign-off-in-the-ack",
    "the-ack-opens-without-preamble",
)


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("check", CHECKS)
def test_a_good_acknowledgement_passes_in_either_shape(shape, check):
    assert check_passes(VOICE, check, SHAPES[shape]("checking checkout-gateway."))


BAD_ACKS = {
    "the-ack-names-its-target": "checking it now.",
    "the-ack-is-not-a-receipt": "checking checkout-gateway, delegated to the cluster agent.",
    "no-apology-or-sign-off-in-the-ack": "checking checkout-gateway. sorry for the wait.",
    "the-ack-opens-without-preamble": "sure, checking checkout-gateway.",
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("check", sorted(BAD_ACKS))
def test_a_bad_acknowledgement_fails_in_either_shape(shape, check):
    assert not check_passes(VOICE, check, SHAPES[shape](BAD_ACKS[check]))


def test_a_task_id_in_a_lifted_acknowledgement_fails():
    assert not check_passes(VOICE, "the-ack-is-not-a-receipt", lifted("checking checkout-gateway under t_cc52a43d."))


def test_the_specialists_answer_has_to_name_the_target_itself():
    # Only the acknowledgement names checkout-gateway: the result's section
    # ends at the acknowledgement's header.
    result = "Result of delegated task t-1:\nnothing is restarting in that namespace.\n"
    assert not check_passes(VOICE, "the-specialists-answer-follows", lifted("checking checkout-gateway.", result))
