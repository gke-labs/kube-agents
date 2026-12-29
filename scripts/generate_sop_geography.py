#!/usr/bin/env python3
"""Recompute the SOP line numbers each governance cron prompt cites.

Every audit prompt in ``agents/platform/cron/jobs.json`` tells its worker how
long the SOP is ("all N lines of it") and where the checks section sits
("section 2, lines A-B"). The numbers are what stops a model reading the
first screen and reporting a clean fleet it never looked at, and they rot the
moment the SOP is edited. ``test_cron_prompts_cite_the_real_sop_geography`` in
the fleet-audit suite fails on a stale pin; this script is what makes it
current again, so an SOP edit is followed by ``make docs-generate`` rather than
by measuring the file by hand.

Only the pins move: their digits, or with ``--fill`` the placeholders that
stand for them. ``jobs.json`` is hand-maintained and does not survive a
JSON round-trip (key order, one-line prompts, the em dashes), so the roster is
never parsed and re-serialised: each prompt line is located in the raw text and
the two pins are rewritten in place by substitution. Every other byte of the
file is left as it was, and the result is parsed once to prove it is still the
same roster with different numbers.

The section span is measured the way the test measures it: a ``### <n>. ``
heading outside a fenced block opens the section, and it runs to the line
before the next ``### `` heading outside a fence, or to the end of the file. A
``### `` inside a fence is a shell comment or a JSON fragment, and counting it
would shift every span after it in the direction that makes a stale pin look
right. A fence is what CommonMark calls one, in the grammar the fleet-audit
harness's ``strip_fenced_blocks`` parses; the test reads its fences through
that function, and this script carries the same rule because it imports
nothing outside the standard library. The section number and the spelled-out
check count stay authored: the test checks both against the SOP, and a
generator that wrote them would be grading its own work.

A prompt may hold a placeholder in place of each number. The committed roster
then does not change when its SOP does, so two branches that each edit that SOP
do not conflict in the prompt line. Such a prompt gets its numbers in the image
build: ``deploy/docker/Dockerfile`` runs ``--fill`` on the roster it copied,
against the SOPs it copied. A placeholder that ``--fill`` does not replace, or
one with another spelling, is refused in every mode, so it does not reach an
agent as text. ``--fill`` needs ``--roster``: the committed roster keeps its
placeholders.

Usage::

    python3 scripts/generate_sop_geography.py            # rewrite stale pins
    python3 scripts/generate_sop_geography.py --check    # exit 1 if any is stale
    python3 scripts/generate_sop_geography.py --fill --roster R --sop-dir D
                                                         # write the numbers over the placeholders of R

Standard library only, deliberately: this runs in CI and in a bare clone.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROSTER = REPO / "agents/platform/cron/jobs.json"
SOP_DIR = REPO / "agents/platform/governance"

# The three things a prompt says about its SOP. The first names the file the
# other two describe, in the profile-home form the prompt uses; the number
# forms of the two patterns are the geography test's, so the numbers this
# writes are what that reads. A prompt
# that names two governance files is refused rather than measured: the pins
# describe one of them, and neither this script nor the test can tell which.
SOP_REF_RE = re.compile(r"governance/([A-Za-z0-9_-]+\.md)")
# A prompt states its two pins as numbers, or holds a placeholder for each. A
# placeholder is for a prompt whose SOP many pull requests edit: the committed
# roster then does not change with the SOP, and the image build writes the
# numbers (``--fill``). The agent gets numbers in both forms.
TOTAL_PLACEHOLDER = "{sop-line-count}"
SPAN_PLACEHOLDER = "{section-line-range}"
PLACEHOLDER_RE = re.compile("|".join(re.escape(p) for p in (TOTAL_PLACEHOLDER, SPAN_PLACEHOLDER)))
# A name in braces that is still in a prompt after the fill: a placeholder with
# another spelling, which the two patterns below do not take for a pin. No
# prompt of the roster holds such a token for another reason.
BRACE_TOKEN_RE = re.compile(r"\{[A-Za-z0-9_-]+\}")
TOTAL_RE = re.compile(rf"all (\d+|{re.escape(TOTAL_PLACEHOLDER)}) lines of it")
SPAN_RE = re.compile(rf"are section (\d+), lines (\d+-\d+|{re.escape(SPAN_PLACEHOLDER)})")
# A prompt is one line of the roster, so a line carrying the key and an SOP
# reference is the line to rewrite. Anchoring on the key keeps a stray mention
# of an SOP in some other field from being edited.
PROMPT_LINE_RE = re.compile(r'^\s*"prompt":\s*"')
# What the line rule must reach: every parsed prompt that carries a pin. A
# pinned prompt written in a shape the rule does not match (a job object on
# one line, a space before the colon) would otherwise be neither rewritten nor
# compared, and ``--check`` would print ``ok`` over its stale numbers.
PROMPT_KEY_SHAPE = '"prompt": "'
# A fence is CommonMark's, as `strip_fenced_blocks` in the fleet-audit
# harness parses it: it opens on a run of three or more backticks or tildes
# indented at most three spaces, and closes on a run of the same character at
# least as long, indented at most three spaces, with nothing else on the line.
# A toggle on any line starting with ``` reads the inner fence of a
# four-backtick block as its closer, a four-space-indented run as a delimiter
# and a tilde fence as prose, and each exposes lines a heading scan then counts.
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_MAX_INDENT = 3
# How much of a refused prompt line an error quotes: enough to identify the job, not the whole prompt.
ERROR_EXCERPT_CHARS = 120
SECTION_HEADING = "### "


def outside_fences(lines: list[str]):
    """Yield ``(1-indexed line number, text)`` for lines outside fenced blocks.

    The delimiters themselves are inside. An unterminated fence runs to the
    end of the file, as it does in every Markdown renderer.
    """
    fence_char = ""
    fence_len = 0
    for number, line in enumerate(lines, start=1):
        if fence_char:
            run = line.rstrip().lstrip(" ")
            indent = len(line.rstrip()) - len(run)
            if indent <= FENCE_MAX_INDENT and set(run) == {fence_char} and len(run) >= fence_len:
                fence_char = ""
                fence_len = 0
            continue
        opened = FENCE_OPEN_RE.match(line)
        if opened:
            fence_char = opened.group(1)[0]
            fence_len = len(opened.group(1))
            continue
        yield number, line


def section_span(lines: list[str], section: str) -> tuple[int, int]:
    """Return the first and last line of ``### <section>. `` in ``lines``.

    Exactly one heading must carry the number; zero or two is an SOP the prompt
    cannot cite, and the caller reports it rather than picking one.
    """
    starts = [n for n, line in outside_fences(lines) if line.startswith(SECTION_HEADING)]
    heading = f"{SECTION_HEADING}{section}. "
    where = [n for n in starts if lines[n - 1].startswith(heading)]
    if len(where) != 1:
        raise ValueError(f"{len(where)} sections headed {heading!r}; a prompt cites one")
    after = [n for n in starts if n > where[0]]
    return where[0], (after[0] - 1) if after else len(lines)


def rewrite_prompt_line(line: str, sop_dir: Path, fill: bool = False) -> str:
    """Return ``line`` with its two pins recomputed from the SOP it names.

    Without ``fill``, pins that are numbers are recomputed, and pins that are
    placeholders are measured and left as they are, so the committed roster
    keeps its placeholders. With ``fill``, placeholders are replaced by the
    numbers and pins that are numbers are not read. A prompt with one number
    and one placeholder is refused in both modes.

    A prompt line with neither pin is returned unchanged: a prompt that pins
    nothing has nothing to regenerate, and inventing a pin for it is the
    geography test's decision, not this script's. A prompt with one pin but
    not the other, or with a pin and no SOP reference to measure it against,
    is refused: the test fails that roster, and a generator that printed
    ``ok`` over it would be the second gate disagreeing with the first. A
    prompt naming two governance files is refused too, although the test
    passes it as long as one of them is the stream's SOP: measuring the first
    one mentioned would write the other file's numbers into the prompt, and
    ``ok`` over the wrong digits is worse than a refusal the author can read.
    """
    names = sorted(set(SOP_REF_RE.findall(line)))
    total = TOTAL_RE.search(line)
    span = SPAN_RE.search(line)
    if total is None and span is None:
        return line
    if total is None or span is None:
        missing = "length" if total is None else "checks-section span"
        raise ValueError(f"a prompt pins its SOP but states no {missing}: {line.strip()[:ERROR_EXCERPT_CHARS]}")
    placeholders = total.group(1) == TOTAL_PLACEHOLDER
    if placeholders != (span.group(2) == SPAN_PLACEHOLDER):
        raise ValueError(
            f"a prompt states one pin as a number and holds a placeholder for the other; "
            f"use two numbers or two placeholders: {line.strip()[:ERROR_EXCERPT_CHARS]}"
        )
    if fill and not placeholders:
        return line
    if not names:
        raise ValueError(f"a prompt pins an SOP it does not name: {line.strip()[:ERROR_EXCERPT_CHARS]}")
    if len(names) > 1:
        raise ValueError(
            f"a prompt names {len(names)} governance files ({', '.join(names)}) and pins one of them; "
            f"name only the SOP the pins describe: {line.strip()[:ERROR_EXCERPT_CHARS]}"
        )
    sop = sop_dir / names[0]
    if not sop.is_file():
        raise ValueError(f"prompt cites {names[0]}, which is not in {sop_dir}")
    lines = sop.read_text(encoding="utf-8").splitlines()
    section = span.group(1)
    try:
        first, last = section_span(lines, section)
    except ValueError as exc:
        raise ValueError(f"{sop.name}: {exc}") from exc
    if placeholders and not fill:
        return line
    line = TOTAL_RE.sub(f"all {len(lines)} lines of it", line, count=1)
    return SPAN_RE.sub(f"are section {section}, lines {first}-{last}", line, count=1)


def rewrite_roster(text: str, sop_dir: Path = SOP_DIR, fill: bool = False) -> str:
    """Return the roster text with every governance prompt's pins current.

    ``fill`` is passed to ``rewrite_prompt_line``. In both modes the roster is
    refused if a placeholder is in a place that ``fill`` does not replace, or
    if a prompt still holds another name in braces after the fill (a
    placeholder with another spelling): such a roster would give the agent the
    placeholder as text.

    The text is processed line by line and only prompt lines are touched, so
    the returned string differs from ``text`` in the pins of those lines (their
    digits, or with ``fill`` their placeholders) and nowhere else. Two checks follow. The original is parsed and every prompt
    that carries a pin is counted against the pinned lines the line rule
    reached: a pinned prompt in a shape the rule does not match is refused,
    since ``--check`` would otherwise print ``ok`` over numbers it never read.
    Then the result is parsed and compared field by field against the
    original, prompts excepted, so a substitution that broke the JSON or
    reached another field fails here rather than at the next ``hermes cron``.
    """
    out = []
    filled = []
    other_names = []
    reached = 0
    for line in text.split("\n"):
        if PROMPT_LINE_RE.match(line):
            reached += _pins_an_sop(line)
            filled_line = rewrite_prompt_line(line, sop_dir, fill=True)
            filled.append(filled_line)
            other_names += BRACE_TOKEN_RE.findall(filled_line)
            line = rewrite_prompt_line(line, sop_dir, fill=fill)
        else:
            filled.append(line)
        out.append(line)
    new_text = "\n".join(out)
    left = len(PLACEHOLDER_RE.findall("\n".join(filled)))
    if left:
        raise ValueError(
            f"{left} placeholder(s) are in a place that --fill does not replace; a placeholder "
            f"goes only where a prompt states a pin ({TOTAL_PLACEHOLDER!r} and {SPAN_PLACEHOLDER!r})"
        )
    if other_names:
        raise ValueError(
            f"a prompt holds {', '.join(sorted(set(other_names)))} after the fill; a placeholder is spelled "
            f"{TOTAL_PLACEHOLDER} or {SPAN_PLACEHOLDER}, and a prompt holds no other name in braces"
        )
    roster = json.loads(text)
    pinned = sum(_pins_an_sop(job.get("prompt", "")) for job in roster["jobs"])
    if reached != pinned:
        raise ValueError(
            f"{pinned} prompt(s) pin an SOP but {reached} open a line of their own with "
            f"{PROMPT_KEY_SHAPE!r}; the generator rewrites only those, so it cannot vouch for the rest"
        )
    if _without_prompts(roster) != _without_prompts(json.loads(new_text)):
        raise ValueError("rewriting the pins changed something other than a prompt")
    return new_text


def _pins_an_sop(prompt: str) -> bool:
    """Whether ``prompt`` carries either pin.

    The same answer for a raw roster line and for the parsed prompt, since
    neither pattern contains a character JSON escapes.
    """
    return bool(TOTAL_RE.search(prompt) or SPAN_RE.search(prompt))


def _without_prompts(roster: dict) -> list[dict]:
    return [{k: v for k, v in job.items() if k != "prompt"} for job in roster["jobs"]]


def stale_prompts(text: str, new_text: str) -> list[str]:
    """The ids of the jobs whose prompt the rewrite changed."""
    before = {job["id"]: job.get("prompt", "") for job in json.loads(text)["jobs"]}
    after = {job["id"]: job.get("prompt", "") for job in json.loads(new_text)["jobs"]}
    return [job_id for job_id, prompt in before.items() if after[job_id] != prompt]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--check",
        action="store_true",
        help="do not write; exit non-zero if any prompt's pins are stale",
    )
    ap.add_argument(
        "--fill",
        action="store_true",
        help="replace the placeholders with the numbers and leave pins that are numbers as they "
        "are; the image build runs this on its copy of the roster",
    )
    ap.add_argument("--roster", type=Path, help="the roster to read and write (default: the one of this checkout)")
    ap.add_argument("--sop-dir", type=Path, help="the directory of the SOPs (default: the one of this checkout)")
    args = ap.parse_args(argv)
    if args.check and args.fill:
        ap.error("--check and --fill do not go together")
    if args.fill and not args.roster:
        # The committed roster keeps its placeholders: with numbers in it, each
        # SOP edit changes the prompt line again, and two branches conflict there.
        ap.error("--fill needs --roster: it writes the numbers into a copy of the roster, not into the committed one")

    roster = args.roster or ROSTER
    rel = roster.relative_to(REPO) if roster.is_relative_to(REPO) else roster
    text = roster.read_text(encoding="utf-8")
    try:
        new_text = rewrite_roster(text, args.sop_dir or SOP_DIR, fill=args.fill)
    except ValueError as exc:
        print(f"{rel}: {exc}", file=sys.stderr)
        return 1
    stale = stale_prompts(text, new_text)
    if not stale:
        print(f"  ok       {rel} [sop-geography]")
        return 0
    changed = "STALE" if args.check else "filled" if args.fill else "updated"
    for job_id in stale:
        print(f"  {changed}    {rel} [sop-geography: {job_id}]")
    if args.check:
        print(
            "\nStale SOP line numbers. Run `make docs-generate` and commit the result.",
            file=sys.stderr,
        )
        return 1
    roster.write_text(new_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
