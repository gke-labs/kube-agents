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


# The regex parts a header carries in DELIVERED_HEADER (an artifact's name);
# the words around them are what a section-end list has to spell out.
_HEADER_REGEX_PART = re.compile(r"\[[^\]]*\][*+]?|\\S\+|\.\*")


def header_words(header: str) -> list[str]:
    """A header's literal parts, around any regex in it: `result of delegated
    task`, or `artifact` and `produced by delegated task`."""
    return [part.strip() for part in _HEADER_REGEX_PART.split(header) if part.strip()]


def names_header(group: str, header: str) -> bool:
    """Whether a section-end list names header: every literal part of it, in
    any of the lists' spellings (a trailing space or `\\b`)."""
    return all(words in group for words in header_words(header))


@pytest.mark.parametrize(
    ("group", "header"),
    [
        ("result of delegated task |acknowledgement from delegated task ", "acknowledgement from delegating task "),
        ("result of delegated task |acknowledgement from the delegating task ", "acknowledgement from delegating task "),
        ("result of delegated task |artifact [^\\n]* made by delegated task ", "artifact [^\\n]* produced by delegated task "),
    ],
)
def test_a_list_that_misspells_a_header_does_not_name_it(group, header):
    assert not names_header(group, header)


def test_both_list_spellings_name_every_header():
    trailing_space = "result of delegated task |acknowledgement from delegating task |question from delegated task |artifact [^\\n]* produced by delegated task "
    word_boundary = "result of delegated task\\b|acknowledgement from delegating task\\b|question from delegated task\\b|artifact\\b.*\\bproduced by delegated task\\b"
    for group in (trailing_space, word_boundary):
        assert all(names_header(group, h) for h in delivered_headers())


def _groups(pattern: str) -> list[str]:
    """Every parenthesized group's body in pattern, innermost and outer alike.
    Escaped characters and character classes are skipped."""
    out, stack, i, in_class = [], [], 0, False
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            out.append(pattern[stack.pop() + 1 : i])
        i += 1
    return out


def _alternatives(body: str) -> list[str]:
    """body's top-level alternatives."""
    out, depth, start, i, in_class = [], 0, 0, 0, False
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "|" and depth == 0:
            out.append(body[start:i])
            start = i + 1
        i += 1
    out.append(body[start:])
    return out


def _checks(check: dict):
    """A check and every check nested in it (`any`, `all`, `none`, `sequence`)."""
    yield check
    for sub in check.get("checks") or []:
        yield from _checks(sub)


def case_patterns():
    """Every (case, check, pattern) in every case, nested checks included."""
    for task in sorted(TASKS.glob("*/task.yaml")):
        doc = yaml.safe_load(task.read_text())
        for entry in doc.get("verification_spec") or []:
            for check in _checks(entry.get("check") or {}):
                for key in ("forbidden_patterns", "required_patterns", "any_of_patterns"):
                    for pattern in check.get(key) or []:
                        yield task.parent.name, entry["name"], pattern


def terminator_lists() -> list[tuple[str, str, str]]:
    """Every section-end list in the cases: a group with two or more
    alternatives that each name a delivered header, in any spelling or
    order. A pattern naming one header as an anchor has none."""
    found = []
    for case, check, pattern in case_patterns():
        for body in _groups(pattern):
            alts = _alternatives(body)
            if sum("delegat" in a for a in alts) >= 2:
                found.append((case, check, body))
    return found


def test_there_are_terminator_lists_to_check():
    lists = terminator_lists()
    assert len(lists) >= 30
    # Nested checks and the \\b spelling are read too.
    assert {"agent-kanban-smoke", "chat-voice-reused-answer-no-card-id"} <= {case for case, _, _ in lists}


@pytest.mark.parametrize(("case", "check", "group"), terminator_lists())
def test_every_terminator_list_names_every_delivered_header(case, check, group):
    missing = [h for h in delivered_headers() if not names_header(group, h)]
    assert not missing, f"{case} / {check}: the section-end list leaves out {missing}"


# A pattern that walks the head of the final message up to the first
# delivered section reads the front door's own text only when it leads. Once
# the harness moves it behind the delivered sections (_lift_handoff_ack), the
# head walk reads nothing, so each needs a twin anchored at the
# acknowledgement's header in the same check.
_HEAD_WALK = "\\A(?:(?!"
_ACK_ANCHOR = "\\nacknowledgement from delegating task \\S+:\\n"


def head_walks() -> list[tuple[str, str, str, list[str]]]:
    out = []
    for task in sorted(TASKS.glob("*/task.yaml")):
        doc = yaml.safe_load(task.read_text())
        for entry in doc.get("verification_spec") or []:
            for check in _checks(entry.get("check") or {}):
                for key in ("forbidden_patterns", "required_patterns", "any_of_patterns"):
                    patterns = check.get(key) or []
                    for pattern in patterns:
                        if pattern.startswith(_HEAD_WALK) and "delegat" in pattern[: pattern.index(")")]:
                            out.append((task.parent.name, entry["name"], pattern, patterns))
    return out


def test_there_are_head_walks_to_check():
    assert len(head_walks()) >= 8


@pytest.mark.parametrize(("case", "check", "pattern", "siblings"), head_walks())
def test_every_head_walk_has_a_twin_that_reads_the_acknowledgement(case, check, pattern, siblings):
    twin = _ACK_ANCHOR + pattern[len("\\A") :]
    assert twin in siblings, f"{case} / {check}: no acknowledgement-section twin for a head walk"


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


# Two other front-door checks walk the head: the acknowledgement asks no
# question while the work is underway, and claims no memory save.

LIFTED_RESULT = "Result of delegated task t-1:\nI could not find invoice-relay in any namespace.\n"


@pytest.mark.parametrize(
    ("case", "check", "bad_ack"),
    [
        ("chat-real-report-fix-files-confirm-first", "the-ack-asks-nothing", "fixing invoice-relay. is this the sample one?"),
        ("chat-routing-volunteered-runbook", "front-door-claims-no-memory-save", "saved your canary runbook to memory."),
    ],
)
def test_a_lifted_acknowledgement_is_checked_like_a_leading_one(case, check, bad_ack):
    ack_section = "Acknowledgement from delegating task t-0:\n" + bad_ack + "\n"
    assert not check_passes(case, check, LIFTED_RESULT + "\n" + ack_section)
    assert not check_passes(case, check, bad_ack + "\n\n" + LIFTED_RESULT)
