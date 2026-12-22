#!/usr/bin/env python3
"""How large each skill listing is, per listing and per skill.

core-agent gives a worker its skills through the ADK skill toolset
(``tool/skilltoolset`` in ``google.golang.org/adk/v2``, at the version
``a2a/go.mod`` pins). The model reads the listing as the result of the
``list_skills`` tool: an ``<available_skills>`` block with each skill's name and
whole description, HTML-escaped (``SkillsToXML`` in
``tool/skilltoolset/internal/skilltool/list_skills.go``). The toolset is also
built to add the block to every model request, but core-agent's toolset
wrappers do not pass ADK's ``ProcessRequest`` on, so at the pinned versions no
request carries it. Hermes shows each description cut to 60 characters in its
startup prompt and whole through ``skills_list``. This script renders the block
for each listing and reports its length in characters, so a change to the
descriptions shows as a number.

Each shipped skill tree (``deploy/docker/skill_documents.py``) is one listing,
except that ``a2a/persona/platform/skills`` joins ``agents/platform/skills``,
because the image overlays it onto the platform profile. Two sets are not
trees and have no row: the session agent gets the skills of
``agents/cluster/skills`` that ``a2a/cmd/session-persona`` names, and a plugin's
skills join the platform profile when the plugin is installed. ADK lists the
top-level directories of a tree that hold a ``SKILL.md``, so a skill nested
deeper is not counted, and a listing with no skill has no block.

For each skill the report gives the description's length in characters and in
words, and three routing signals from ``.agents/skills/skill-review/SKILL.md``:
whether the description says when to use the skill ("Use when", "Use for"),
whether it says when not to ("Don't use", "Do not use", "Not for"), and whether
it names another skill of its listing. Rows are sorted longest first. The
description is read by the parser ``scripts/check_prompt_assets.py`` uses for
``MAX_SKILL_DESCRIPTION_BYTES``, so both measure the same text.

    python3 scripts/skill_listing_report.py [TREE ...] [--json]

With no TREE, the shipped listings are read. Each TREE given is read as one
listing instead, ``.agents/skills`` for example. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# skill_documents.py lives in deploy/docker rather than here.
sys.path.insert(0, str(REPO / "deploy" / "docker"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_prompt_assets  # noqa: E402
from skill_documents import SKILL_FILE, shipped_trees  # noqa: E402

# The bus persona's skills: the image copies them to /opt/a2a-template/skills
# (deploy/docker/Dockerfile), and step 2.6a-bis of deploy/shared/docker-entrypoint.sh
# overlays them onto the platform profile on every boot, so they are listed with
# the platform tree's.
PLATFORM_SKILLS = Path("agents/platform/skills")
A2A_PLATFORM_SKILLS = Path("a2a/persona/platform/skills")
LISTING_JOIN = " + "

# ADK's SkillsToXML, at the version a2a/go.mod pins: the block's two ends and
# one skill's entry.
LISTING_OPEN = "<available_skills>\n"
LISTING_CLOSE = "</available_skills>"
SKILL_ENTRY = "<skill>\n<name>\n{name}\n</name>\n<description>\n{description}\n</description>\n</skill>\n"
# Go's html.EscapeString, which SkillsToXML applies to each name and description.
# Its entities for the two quote marks are not the ones Python's html.escape writes.
GO_HTML_ESCAPES = str.maketrans({"&": "&amp;", "'": "&#39;", "<": "&lt;", ">": "&gt;", '"': "&#34;"})

# The longest description .agents/skills/skill-review/SKILL.md prefers (40 to 70 words).
WORD_TARGET_MAX = 70
# Characters per token for English prose, for an estimate only: the model's
# tokenizer gives the real count.
CHARS_PER_TOKEN_ESTIMATE = 4

# "Use when" (or "whenever") and "Use for" say when to pick the skill. The
# look-behinds keep the "use for" of "Don't use for" and "Do not use for" out.
USE_WHEN_RE = re.compile(
    r"(?<!n't )(?<!n’t )(?<!not )\buse (?:it |this skill )?(?:when(?:ever)?|for)\b",
    re.IGNORECASE,
)
DONT_USE_RE = re.compile(r"\b(?:don['’]t use|do not use|not for)\b", re.IGNORECASE)
# A skill's name as a word of its own, not as part of a longer name.
NAME_PATTERN = r"(?<![\w-]){}(?![\w-])"

SUMMARY_COLUMNS = (
    "listing",
    "skills",
    "description_chars",
    "available_skills_chars",
    "estimated_tokens",
    "over_word_target",
    "use_when",
    "dont_use",
    "names_sibling",
)
ROW_COLUMNS = ("skill", "description_chars", "words", "use_when", "dont_use", "names_sibling")
COLUMN_SEPARATOR = "\t"
YES, NO = "yes", "no"
JSON_INDENT = 2
UTF8 = "utf-8"
HEADER = (
    "available_skills_chars: the <available_skills> block core-agent's list_skills tool returns for the\n"
    f"listing (characters; estimated_tokens at {CHARS_PER_TOKEN_ESTIMATE} characters each). A Hermes profile shows\n"
    "each description cut short in its startup prompt, and whole through skills_list.\n"
    f"over_word_target: descriptions over {WORD_TARGET_MAX} words. use_when, dont_use, names_sibling:\n"
    "descriptions that say when to use the skill, say when not to, and name another skill of the listing."
)


def listed_skills(tree: Path) -> list[Path]:
    """The skill directories ADK lists from ``tree``: its children holding SKILL.md."""
    return sorted(child for child in tree.iterdir() if child.is_dir() and (child / SKILL_FILE).is_file())


def description_of(skill_md: Path) -> str:
    """The skill's description as YAML reads it; ValueError when it has none."""
    matter = check_prompt_assets.FRONTMATTER.match(skill_md.read_text(encoding=UTF8))
    if matter is None:
        raise ValueError(f"{skill_md}: no YAML frontmatter")
    errors, _, _, description, _ = check_prompt_assets._validate_frontmatter(matter.group(1))
    if errors or not description:
        raise ValueError(f"{skill_md}: {'; '.join(errors) or 'no description'}")
    return description


def available_skills(skills: list[tuple[str, str]]) -> str:
    """The block ADK renders for these (name, description) pairs, in their order."""
    entries = "".join(
        SKILL_ENTRY.format(name=name.translate(GO_HTML_ESCAPES), description=description.translate(GO_HTML_ESCAPES))
        for name, description in skills
    )
    return LISTING_OPEN + entries + LISTING_CLOSE


def names_another(name: str, description: str, names: set[str]) -> bool:
    return any(re.search(NAME_PATTERN.format(re.escape(other)), description) for other in names - {name})


def measure(listing: str, trees: list[Path], repo: Path = REPO) -> dict:
    """One listing's totals and its rows. A skill in a later tree replaces a
    same-named one in an earlier tree, as the overlay's copy does on disk."""
    skills: dict[str, tuple[str, str]] = {}
    for tree in trees:
        label = tree.relative_to(repo).as_posix() if tree.is_relative_to(repo) else str(tree)
        for directory in listed_skills(tree):
            skills[directory.name] = (label, description_of(directory / SKILL_FILE))
    names = set(skills)
    rows = sorted(
        (
            {
                "skill": name,
                "tree": label,
                "description_chars": len(description),
                "words": len(description.split()),
                "use_when": USE_WHEN_RE.search(description) is not None,
                "dont_use": DONT_USE_RE.search(description) is not None,
                "names_sibling": names_another(name, description, names),
            }
            for name, (label, description) in skills.items()
        ),
        key=lambda row: (-row["description_chars"], row["skill"]),
    )
    # With no skill the harness builds no toolset, so there is no list_skills to return a block.
    block = available_skills([(name, skills[name][1]) for name in sorted(skills)]) if skills else ""
    return {
        "listing": listing,
        "skills": len(rows),
        "description_chars": sum(row["description_chars"] for row in rows),
        "available_skills_chars": len(block),
        "estimated_tokens": round(len(block) / CHARS_PER_TOKEN_ESTIMATE),
        "over_word_target": sum(row["words"] > WORD_TARGET_MAX for row in rows),
        "use_when": sum(row["use_when"] for row in rows),
        "dont_use": sum(row["dont_use"] for row in rows),
        "names_sibling": sum(row["names_sibling"] for row in rows),
        "rows": rows,
    }


def shipped_listings(repo: Path = REPO) -> list[tuple[str, list[Path]]]:
    """Each shipped listing's name and trees, in skill_documents' tree order."""
    platform, overlay = repo / PLATFORM_SKILLS, repo / A2A_PLATFORM_SKILLS
    listings = []
    for tree in shipped_trees(repo):
        if tree == overlay and platform.is_dir():
            continue
        trees = [tree, overlay] if tree == platform and overlay.is_dir() else [tree]
        listings.append((LISTING_JOIN.join(t.relative_to(repo).as_posix() for t in trees), trees))
    return listings


def render(listings: list[dict]) -> str:
    def cell(value) -> str:
        return (YES if value else NO) if isinstance(value, bool) else str(value)

    lines = [HEADER, "", COLUMN_SEPARATOR.join(SUMMARY_COLUMNS)]
    lines += [COLUMN_SEPARATOR.join(cell(listing[column]) for column in SUMMARY_COLUMNS) for listing in listings]
    for listing in listings:
        lines += ["", f"## {listing['listing']}", COLUMN_SEPARATOR.join(ROW_COLUMNS)]
        lines += [COLUMN_SEPARATOR.join(cell(row[column]) for column in ROW_COLUMNS) for row in listing["rows"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trees", nargs="*", type=Path, help="skill trees to read, one listing each (default: the shipped listings)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    listings = [(str(tree), [tree.resolve()]) for tree in args.trees] if args.trees else shipped_listings()
    missing = [str(tree) for _, trees in listings for tree in trees if not tree.is_dir()]
    if missing:
        parser.error(f"not a directory: {', '.join(missing)}")
    # A tree named on the command line that holds no skill is most likely a wrong path.
    empty = [str(tree) for tree in args.trees if not listed_skills(tree)]
    if empty:
        parser.error(f"no skill directory in: {', '.join(empty)}")
    try:
        report = [measure(listing, trees) for listing, trees in listings]
    except ValueError as problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=JSON_INDENT) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
