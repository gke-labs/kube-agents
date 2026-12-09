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
# A Markdown heading of any level ends the subsection.
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
EXIT_CVE = 1


def known_issues(body: str) -> str:
    """The text of every `### Known Issues` subsection in body, up to the next heading."""
    out, inside = [], False
    for line in body.splitlines():
        if HEADING_RE.match(line):
            inside = line.strip().rstrip("#").strip() == KNOWN_ISSUES_HEADING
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
            "Known Issues is for functional or operational regressions only; a Critical CVE with no "
            "upstream fix goes in scripts/release/openvex_statements.json, and others are not listed "
            "(SECURITY.md, .agents/rules/third_party_cves.md)."
        )
        return EXIT_CVE
    print("Known Issues names no CVE.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
