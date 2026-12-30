#!/usr/bin/env python3
"""Fail when a release's notes list a CVE under Known Issues (#8899).

The notes of each release open with `## Known Issues & Security`
(`release_vex.py notes`). Its `### Security` part summarises the OpenVEX
statements and names their CVEs; its `### Known Issues` subsection is for
functional or operational regressions only, which maintainers add after the
release (SECURITY.md, `.agents/rules/third_party_cves.md`). Hand-written CVE
lists there go stale within a day, so this fails a body whose Known Issues
subsection names a CVE ID, and passes one with no such subsection.

    python3 scripts/release/check_known_issues.py --body-file notes.md

`.github/workflows/release-notes-check.yml` runs it on every published or
edited release. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# The subsection release_vex.py renders (NOTES_KNOWN_ISSUES_HEADING).
KNOWN_ISSUES_HEADING = "### Known Issues"
# What a heading line says, however it is written: a Markdown heading of any
# level, a line that is bold text alone, or an HTML heading. A maintainer edits
# this subsection by hand, so `## Known issues:` or `**Known Issues**` counts
# too. A line that is none of these is not a heading.
_ATX_RE = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.*?)[ \t#]*$")
_BOLD_RE = re.compile(r"^\s{0,3}(?:\*\*|__)(.+?)(?:\*\*|__)\s*:?\s*$")
_HTML_RE = re.compile(r"^\s{0,3}<h[1-6][^>]*>(.*?)</h[1-6]>\s*$", re.IGNORECASE)
# A fence line as CommonMark reads it: 0-3 spaces, then three or more of one
# fence character, then an info string, which for a backtick fence holds no
# backtick (so ```code``` at a line's start is an inline span, not a fence).
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
# The heading text that opens the subsection, case and trailing punctuation
# aside. `Known Issues & Security`, the section that holds it, is not it.
_KNOWN_ISSUES_TEXT = "known issues"
# Not preceded by a letter or digit, so `foo_CVE-…` counts and `XCVE-…` does not.
CVE_RE = re.compile(r"(?<![A-Za-z0-9])CVE-\d{4}-\d{4,}(?!\d)", re.IGNORECASE)
EXIT_CVE = 1


def _heading_text(line: str) -> str | None:
    """The text of line when it is a heading, else None."""
    for pattern in (_ATX_RE, _BOLD_RE, _HTML_RE):
        match = pattern.match(line)
        if match:
            return match.group(1)
    return None


def known_issues(body: str) -> str:
    """The text of every Known Issues subsection in body, up to the next heading.

    A heading inside a code fence is text, so it does not end the subsection.
    """
    out, inside = [], False
    fence = ""  # the open fence's run of characters, or "" outside one
    for line in body.splitlines():
        match = _FENCE_RE.match(line)
        if match:
            run, info = match.group(1), match.group(2)
            if not fence:
                if not (run[0] == "`" and "`" in info):
                    fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not info.strip():
                # Only the same character, at least as long, with nothing after it, closes a fence.
                fence = ""
            if inside:
                out.append(line)
            continue
        heading = None if fence else _heading_text(line)
        if heading is not None:
            inside = heading.strip().rstrip(":").strip().casefold() == _KNOWN_ISSUES_TEXT
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def cves_in_known_issues(body: str) -> list[str]:
    """The CVE IDs the Known Issues subsection names, upper-cased, in order, once each."""
    seen: list[str] = []
    for match in CVE_RE.finditer(known_issues(body)):
        cve = match.group(0).upper()
        if cve not in seen:
            seen.append(cve)
    return seen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--body-file", required=True, help="the release notes, as Markdown")
    parser.add_argument("--release", default="", help="the release's tag, for the message")
    args = parser.parse_args(argv)
    body = Path(args.body_file).read_text(encoding="utf-8")
    cves = cves_in_known_issues(body)
    if cves:
        where = f"release {args.release}" if args.release else "the release notes"
        print(
            f"::error title=Known Issues lists a CVE::{where} names {', '.join(cves)} under Known Issues. "
            "Known Issues is for functional or operational regressions only; a Critical or High CVE with no "
            "upstream fix goes in scripts/release/openvex_statements.json, and others are not listed "
            "(SECURITY.md, .agents/rules/third_party_cves.md)."
        )
        return EXIT_CVE
    print("Known Issues names no CVE.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
