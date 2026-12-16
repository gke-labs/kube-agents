"""How the eval dashboard reads a repetition's reason for storm wording.

One copy, imported by classify.py and health.py, so the run page and the health
adjudicator can't classify the same rep differently (#9554).
"""

from __future__ import annotations

import ast
import re


# The note a stored-report miss appends to its reason: the finding ids the stored
# document held (bench/kube_agents_bench/verifiers.py stored_ids_note). The ids are
# eval-fleet resource names, and one can hold a phrase the patterns below read as
# the harness's own wording (`deployment-rate-limiter` and `rate.?limit`). So those
# patterns read the reason with the note taken out, closed or cut off by a trim.
STORED_IDS_NOTE_RE = re.compile(r" \((?:its finding ids: [^)]*|its document holds no finding)(?:\)|$)")


# What the storm wording is read in: the reason without a stored-report miss's id
# note, and, for a graded reason (one that opens with the score), without the parts
# a case wrote. The scorer joins failed checks as `<check>: <reason>` with "; ", and
# the report and ledger verifiers join their parts with "; "
# (bench/kube_agents_bench/scoring.py, verifiers.py). At each clause start (the
# detail's start, or a "; " outside any quoted literal) this drops the check's name,
# then an expectation list after one of the labels below: the report verifier's
# `<label> the report: [...]`, or the ledger verifier's `<label> <surface>: [...]`,
# with the quoted check slugs in its surface. A case can expect storm wording
# (`rate-limit-per-minute`, a check named `apiserver-429-rate-limit`), which is not
# a storm (#9554). Nothing else is dropped: what a verifier echoes of the agent's own
# output stays, so a reply that relays a model's 429 still reads as one. Other verifiers
# that quote a case's expectations under other wording (stored-report id phrases,
# worker-command patterns, the scorer's not-applicable check list) aren't covered
# here; #9885 has the scorer mark those spans instead. A
# literal a trim cut off runs to the end. One that is closed but doesn't parse is
# left in, so the storm stays visible, and EXPECTATION_PARSE_FAILURES counts it.
GRADED_REASON_RE = re.compile(r"^VerificationCorrectness=\S+ \(floor [^)]*\) -- ")
# A failed check is named by its case entry: lowercase, as every shipped entry name is.
CHECK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._@\[\]-]*: ")
# A check name a trim cut before or inside its ": " (the colon may survive the cut).
CUT_CHECK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._@\[\]-]*:?")
EXPECTATION_LABELS = (
    "required phrases absent from ",
    "forbidden phrases present in ",
    "forbidden patterns matched in ",
    "required patterns absent from ",
    "none of the alternative phrasings present",
    "none of the alternative patterns matched",
)
EXPECTATION_PARSE_FAILURES = {"count": 0}


def _literal_end(text: str, start: int) -> int | None:
    """Where the Python literal at `start` ends (exclusive): a list when it opens with `[`,
    else one string. None when the text ends first (a trim cut it)."""
    opener, depth, quote, i = text[start], 0, None, start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
                if opener != "[":
                    return i + 1
        elif ch in "'\"":
            quote = ch
        elif opener == "[" and ch == "[":
            depth += 1
        elif opener == "[" and ch == "]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _opens_literal(text: str, i: int) -> bool:
    """Whether the quote at `i` opens a Python literal. repr() output in a reason follows a
    space, `[`, `,` or `: `; a quote after a letter or digit is an apostrophe in prose
    (`agent's`, `didn't`, a ledger surface's `<slug>'s block`)."""
    return text[i] in "'\"" and (i == 0 or not text[i - 1].isalnum())


def _next_clause(text: str, at: int) -> int | None:
    """The start of the clause after `at`: past the next "; " outside a quoted literal."""
    i = at
    while i < len(text):
        if _opens_literal(text, i):
            end = _literal_end(text, i)
            if end is None:
                return None
            i = end
            continue
        if text.startswith("; ", i):
            return i + 2
        i += 1
    return None


def _expectation_spans(text: str, at: int) -> tuple[list[tuple[int, int]], int | None]:
    """The spans a case wrote in the clause at `at`, and where the clause's literals end."""
    spans = []
    name = CHECK_NAME_RE.match(text, at)
    if name:
        spans.append((at, name.end() - 2))
        at = name.end()
    elif CUT_CHECK_NAME_RE.fullmatch(text, at):
        # A check name a trim cut before its ": ".
        spans.append((at, len(text)))
        return spans, None
    label = next((lab for lab in EXPECTATION_LABELS if text.startswith(lab, at)), None)
    if label is None:
        return spans, at
    i = at + len(label)
    while i < len(text) and not text.startswith(": [", i):
        if text[i] == ";":
            return spans, i
        if _opens_literal(text, i):
            end = _literal_end(text, i)
            if end is None:
                spans.append((i, len(text)))
                return spans, None
            spans.append((i, end))
            i = end
            continue
        i += 1
    if i >= len(text):
        return spans, None
    start = i + 2
    end = _literal_end(text, start)
    if end is None:
        spans.append((start, len(text)))
        return spans, None
    try:
        value = ast.literal_eval(text[start:end])
    except Exception:
        value = None
    if not isinstance(value, list):
        EXPECTATION_PARSE_FAILURES["count"] += 1
        return spans, end
    spans.append((start, end))
    return spans, end


def _drop_expectations(text: str, detail: int) -> str:
    spans: list[tuple[int, int]] = []
    at: int | None = detail
    while at is not None and at < len(text):
        found, cursor = _expectation_spans(text, at)
        spans.extend(found)
        at = None if cursor is None else _next_clause(text, cursor)
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + "''" + text[end:]
    return text


def storm_text(reason: str) -> str:
    text = STORED_IDS_NOTE_RE.sub("", reason)
    graded = GRADED_REASON_RE.match(text)
    return _drop_expectations(text, graded.end()) if graded else text
