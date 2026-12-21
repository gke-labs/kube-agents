"""Marks around the parts of a graded reason that a case wrote (#9885).

A verifier's reason quotes what the case expected (phrase and pattern lists, check
slugs, finding-id sets, command patterns) beside what the agent did. The eval
dashboard reads the reason for the harness's storm wording, and a case can expect
that wording itself (`rate-limit-per-minute`, a check named `apiserver-429-rate-limit`),
which is not a storm. Each producer wraps what the case wrote in OPEN ... CLOSE (the
list of what is wrapped is in scripts/eval_dashboard/SCHEMA.md, `case_spans`), and
the dashboard's collector (scripts/eval_dashboard/collect.py) turns the marks into
`case_spans` on the reason with the marks taken out, so the storm read skips those
spans without parsing them. Its label parsing stays for reasons written before the
marks, and for a re-grade of an old run, whose stored verifier text is unmarked.

The dashboard grades a repetition from the build log's `rep N:` line, and nothing beside
the reason says which part of it the case wrote, so the marks travel in the text.
The dashboard does not import this module: its copy of the two characters
(scripts/eval_dashboard/storm_text.py) is held to these by bench/tests/test_case_spans.py.

The marks stay in every other place the reason is printed: the build log, the per-case
JSON and the suite summary. The dashboard shows the reason without them.

What the marks can and cannot do: a reply the agent wrote and a verifier echoes can
contain the characters. The collector reads an OPEN to its first CLOSE, or to the end
when a trim cut the CLOSE off, and leaves a mark that encloses nothing in the text as it
is, so a forged mark can only hide more text from the storm read: a storm the agent's
own text names can then count as a graded fail, never as a pass, and a graded fail never
reads as a storm because of a mark.
"""

from __future__ import annotations

from typing import Any

# Mathematical white square brackets: readable in a build log, and in no reason the
# harness writes otherwise.
OPEN = "⟦"
CLOSE = "⟧"
# What a mark character inside the case's own text is written as, so a case cannot
# close its own span early or open a second one.
_ESCAPES = {OPEN: "[", CLOSE: "]"}


def _escaped(text: str) -> str:
    return "".join(_ESCAPES.get(ch, ch) for ch in text)


def mark(text: str) -> str:
    """`text`, which the case wrote, between the marks."""
    return f"{OPEN}{_escaped(text)}{CLOSE}"


def mark_repr(value: Any) -> str:
    """`repr(value)` between the marks: how a verifier quotes a case's list or string."""
    return mark(repr(value))

