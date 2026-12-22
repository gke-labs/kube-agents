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
# that quote a case's expectations under other wording are not covered here. A producer
# that marks what a case wrote (`case_spans` below, #9885) has it skipped without any
# parsing; this parsing still runs on every graded reason, marked or not. A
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

# The marks a producer puts around what a case wrote in a reason (#9885). The
# collector reads them off the build log into `case_spans` (split_marks) and takes
# them out of the reason it keeps. A bench that writes them must use these two
# characters.
CASE_SPAN_OPEN = "\u27e6"
CASE_SPAN_CLOSE = "\u27e7"
# What a dropped span becomes in the text the storm wording is read in. It is a
# word, so text on either side never joins into a pattern (`rate.?limit` allows one
# character between its words), and it still reads as a check name. No storm
# pattern can overlap either of its ends: no pattern ends in a prefix of it or
# starts with a suffix of it, so it can't finish wording text before it began or
# start wording text after it ends (`case-text` once joined a following
# `rajectory is empty`), and none holds it whole. test_eval_dashboard_classify
# holds this for every storm pattern, so a new pattern that would overlap it
# fails there.
DROPPED_SPAN = "case-words"


def split_marks(text: str) -> tuple[str, list[list[int]]]:
    """`text` without the case-span marks, and the [start, end) spans the marks
    enclosed, on the text without them. A mark opens at an OPEN and closes at the
    first CLOSE after it; one with no CLOSE (a trim cut it) runs to the end. Only a
    mark that encloses text is taken out: a CLOSE with no OPEN before it, and an OPEN
    with nothing but OPENs before its CLOSE, stay in the text as they are, so taking a
    mark out never joins the text on either side of it into storm wording
    (`http\u27e7 429` stays apart). An OPEN inside a span is dropped from it. Both
    look-aheads only move forward, so the pass takes time and memory linear in the line,
    and a long run of marks in text an agent wrote cannot stall the collector."""
    n = len(text)
    out: list[str] = []
    spans: list[list[int]] = []
    length = 0
    next_close = -1  # the first CLOSE at or after the cursor, once looked up
    next_other = -1  # the first character that is not an OPEN at or after the cursor
    i = 0
    while i < n:
        ch = text[i]
        if ch == CASE_SPAN_OPEN:
            if next_close <= i:
                found = text.find(CASE_SPAN_CLOSE, i + 1)
                next_close = n if found == -1 else found
            if next_other <= i:
                k = i + 1
                while k < n and text[k] == CASE_SPAN_OPEN:
                    k += 1
                next_other = k
            if next_other < next_close:
                inner = text[i + 1 : next_close].replace(CASE_SPAN_OPEN, "")
                out.append(inner)
                spans.append([length, length + len(inner)])
                length += len(inner)
                i = next_close + 1
                continue
        out.append(ch)
        length += 1
        i += 1
    return "".join(out), spans


def clip_spans(spans, limit: int) -> list[list[int]]:
    """The well-formed spans that fall inside the first `limit` characters, cut at it,
    overlapping ones merged. Anything else in the field is ignored."""
    return [[a, b] for a, b in _valid_spans(spans, limit)]


def drop_spans(text: str, spans: list[list[int]] | None) -> str:
    """`text` with each case span replaced by DROPPED_SPAN. A span that does not
    fit the text (a record edited by hand, or cut without its spans) is cut at its end."""
    for a, b in sorted(_valid_spans(spans, len(text)), reverse=True):
        text = text[:a] + DROPPED_SPAN + text[b:]
    return text


def _valid_spans(spans, length: int) -> list[tuple[int, int]]:
    """The [start, end) pairs of `spans` that fall inside `length` characters, cut at it,
    sorted, and merged where they overlap or touch, so replacing them one by one never
    leaves part of a span behind. A non-list field and an entry that is not two ints
    are ignored."""
    if not isinstance(spans, (list, tuple)):
        return []
    valid = []
    for span in spans:
        if isinstance(span, (list, tuple)) and len(span) == 2 and all(isinstance(v, int) and not isinstance(v, bool) for v in span):
            a, b = max(0, span[0]), min(length, span[1])
            if a < b:
                valid.append((a, b))
    merged: list[tuple[int, int]] = []
    for a, b in sorted(valid):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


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


def _expectation_ranges(text: str, detail: int) -> list[tuple[int, int]]:
    """The [start, end) ranges of the check names and expectation lists the label
    parsing finds in a graded reason's detail, which starts at `detail`."""
    spans: list[tuple[int, int]] = []
    at: int | None = detail
    while at is not None and at < len(text):
        found, cursor = _expectation_spans(text, at)
        spans.extend(found)
        at = None if cursor is None else _next_clause(text, cursor)
    return spans


def _drop_expectations(text: str, detail: int) -> str:
    for start, end in sorted(_expectation_ranges(text, detail), reverse=True):
        text = text[:start] + "''" + text[end:]
    return text


def storm_text(reason: str, case_spans: list[list[int]] | None = None) -> str:
    """The reason the storm wording is read in.

    With no case spans (every reason written before the marks): without a stored-report
    miss's id note, and, in a graded reason, without the check names and expectation lists
    the label parsing finds, as before the marks.

    With case spans (#9885): the same id note and the same label parsing, on the same text
    without the note, so neither a mark an agent forged nor the note's ids can move a clause
    or literal boundary out of the parsing's sight. What it finds, mapped back onto the
    reason, the note and every span are then replaced together by DROPPED_SPAN, a word no
    storm pattern matches, holds or overlaps at either end. The spans only add to what the no-spans path takes out, so a
    reason that reads as a storm without them can stop reading as one, and never the
    reverse."""
    spans = _valid_spans(case_spans, len(reason))
    if not spans:
        text = STORED_IDS_NOTE_RE.sub("", reason)
        graded = GRADED_REASON_RE.match(text)
        return _drop_expectations(text, graded.end()) if graded else text
    notes = [m.span() for m in STORED_IDS_NOTE_RE.finditer(reason)]
    # The reason without its notes, and where each of its characters sits in the reason.
    kept: list[str] = []
    where: list[int] = []
    at = 0
    for a, b in notes + [(len(reason), len(reason))]:
        kept.append(reason[at:a])
        where.extend(range(at, a))
        at = b
    text = "".join(kept)
    ranges = [list(span) for span in spans] + [list(span) for span in notes]
    graded = GRADED_REASON_RE.match(text)
    if graded:
        for a, b in _expectation_ranges(text, graded.end()):
            if a < b:
                ranges.append([where[a], where[b - 1] + 1])
    return drop_spans(reason, ranges)
