#!/usr/bin/env python3
"""Fail when a row of the upgrade page's breaking-changes table names a release that lacks its change.

    python3 scripts/check_upgrade_table_releases.py

The "Breaking changes in recent releases" table labels each row with the release an operator
first meets the change in. A label a pull request writes for the release its author expects next
is often wrong, because a release can be cut from an earlier commit, so a new row says `pending`
and is relabelled after its release ships: the release job opens the pull request that does it
(scripts/release/open_upgrade_relabel_pr.sh), by pending_row_release and labelled_row_problem below. Once a
release is tagged, this check finds the commit that added each row labelled with it (the oldest
commit whose diff adds a release or `pending` row whose change cell is the change text, after the
last commit that removed such a row) and requires the tag to contain that commit, or the tag's own copy of the table to hold the row (a change and its row cherry-picked
to the release branch). A row whose release has no tag yet is not checked. Nor is a row for a
release tagged before the table itself was added: those rows were written afterwards, about
releases that had already shipped. A row no commit can be found for is reported, not passed. The
change text is the row's key: a cell that keeps its text and loses a `#<number>: ` prefix still traces to the row's
first commit, and a cell reworded after its release traces to the rewording commit.

Two kinds of row cannot be traced to a commit their release contains: a shipped row whose change cell
was reworded, and a row added after its release was tagged. TRACES_FILE names, for such a row, the
full commit that shipped its change (on main, or the cherry-pick on a release branch); the check then
requires the release to contain that commit instead. A row whose entry a change adds, edits or removes
counts as a row that change touched. A broken entry (not `<40-character commit> <change text>`, a
second entry for the same row, a commit in neither HEAD's history nor a release's, or text that
matches no row) fails a push to main and a change that edits the page or the file, and is a warning
on any other change.

A `pending` row passes while no release contains it, and fails once one does (its tag contains the
commit that added the row, or its own copy of the table holds the row), naming the first such release
to relabel it with. On a push to main, or a local run with no base to compare with, a row whose first
such release was tagged less than PENDING_GRACE_HOURS ago is a warning instead, while the release job's
relabel pull request is in review; once the window passes it fails. A reworded row traces to the rewording commit, so a change that removes the text of
a `pending` row a release already contains fails: to reword it, label the new text with the release
and name its shipped commit in TRACES_FILE; to drop it, relabel it first and remove it in a later
change. A push to main has no base to compare with, so this part runs on pull requests, merge groups
and local runs only. Each new row with a trace entry excuses one removed row of its release, so a new
late row added in the same change as a removal also excuses it. The rule also reads open release
candidates (the pipeline's `staging_*` tags on main that the newest release does not contain): a change
that removes a `pending` row such a candidate contains fails until that release is tagged, since the
release will ship the old text, and no trace entry excuses it. If a release is cut from an older
candidate than the one that holds the row, that change fails although the row does not ship. A
`pending` row no commit can be found for is reported, as any row is. A Release cell that is neither a
release number nor `pending` fails, so a misspelt label is not skipped. The table's released rows must
run newest first: a row labelled a newer release than a released row above it is reported, since a reader
upgrading reads the top of the table. `pending` rows must run in order of their change text (case,
backticks and a `#<number>: ` prefix aside), so concurrent changes add rows at different places (#6286);
a misplaced row is reported with the row it belongs below.

A change that has not shipped can instead be a fragment, FRAGMENT_DIR/<slug>.yaml, holding the row's
`change` and `meets` cells (#8356); the site build renders each as a `pending` row on top of the table
(scripts/render_upgrade_pending.py), and the release job's relabel moves it into the table as a released
row. A fragment's commit is its `origin`, the commit that added the row it was moved from, or else the
commit that added the file (fragment_commit). A fragment is held to the rules of a `pending` row: it fails
once a release contains it (fragment_release: the release's tag contains that commit, or its own tree holds
the change text, as a fragment or a table row), with the same grace on a push to main and the same warning
on a change that leaves it alone; a change that removes the text of a fragment a release or an open
candidate contains fails (removed_fragment_problems). A fragment whose change text is also a table row's or
another fragment's fails, and so does one that is malformed (fragment_parse_problems): a name that is not
`<slug>.yaml`, a key other than `change`, `meets` and `origin`, a cell over CELL_WORD_LIMIT words or with a
`|`, or an `origin` that is not a full commit in this history. With no fragment, the check reads the table
alone, as it did before fragments.

The check needs the history and the release tags, so it fails on a shallow clone or one with no
release tag rather than pass with nothing to compare.

A wrong label fails only where it can be fixed: on a push to main, and on a pull request or
merge-queue group that adds the row or changes its label or change text. A wrong label on a row the
change did not touch is printed as a warning and the check passes, so a release cut that leaves out a
labelled row does not turn every open pull request red, nor one that edits another part of the page;
main's push run stays red until a pull request relabels the row, except for the grace a fresh release
gives a `pending` row (above). Rows out of order (either rule) are
treated the same way: they fail a push to main and a change that edits the page, and warn on any other. Run locally, the check compares the
page with upstream/main or origin/main, whichever exists; with neither it checks the page as a push to
main does, with no base. A
local run also notes the releases its rows name that have no local tag, which it cannot check.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import cache
from pathlib import Path

UPGRADE_PAGE = "docs/site/src/content/docs/install/upgrade.md"
TABLE_HEADING = "### Breaking changes in recent releases"
# A table row: `| <release> | <change> | ...`. The change cell is the row's stable name.
# A row whose change has not shipped yet is labelled `pending`; it fails once a release contains it.
PENDING = "pending"
ROW = re.compile(rf"^\| (?P<release>\d+\.\d+\.\d+|{PENDING})\s*\| (?P<change>[^|]+?)\s*\|", re.MULTILINE)
# A table line in a diff: `git log -G` lists the commits that add or remove one. A commit counts as
# adding a row only when one of its added lines is a release row (or one still labelled `pending`)
# whose change cell is the change text, after an optional `#<number>: ` prefix that later cells
# dropped. So the same words in prose, in another table or inside a longer cell do not stand in for
# the row, and a row whose cell later lost the prefix still traces to its start.
DIFF_TABLE_LINE = r"^\| "
# A change cell's optional `#<number>: ` prefix, which older cells carried and later ones dropped. Every
# reader of a cell drops it, and surrounding spaces, so one row reads the same everywhere.
CHANGE_PREFIX = re.compile(r"^#\d+:\s*")
TABLE_LINE = re.compile(rf"^\| (?:{PENDING}|\d+\.\d+\.\d+)\s*\|\s*(?:#\d+:\s*)?(?P<change>[^|]+?)\s*\|")
ADDED = "+"
REMOVED = "-"
RELEASE_TAG = re.compile(r"^\d+\.\d+\.\d+$")
# A release candidate: a release is cut from one of these commits on main a day or so before its tag. The
# shape is the release pipeline's own (STAGING_TAG_SHAPE_REGEX in scripts/release/common.sh).
CANDIDATE_TAG = re.compile(r"^staging_[0-9]{10}_[0-9a-f]{7}$")
CANDIDATE_GLOB = "staging_*"
# The table's lines start with this; its first two are the header (first cells RELEASE_HEADER) and the
# separator. The first line after it that does not start with this ends it, and so does a heading.
RELEASE_HEADER = ("Release", "Change")
TABLE_CELL_SEPARATOR = "|"
CELL_PREFIX = "| "
TABLE_HEADER_LINES = 2
HEADING_PREFIX = "#"
EXIT_OK = 0
EXIT_FAILED = 1
# The GitHub Actions events this check reads, and the base each one is compared with.
EVENT_NAME_ENV = "GITHUB_EVENT_NAME"
EVENT_PATH_ENV = "GITHUB_EVENT_PATH"
PULL_REQUEST_EVENT = "pull_request"
MERGE_GROUP_EVENT = "merge_group"
PUSH_EVENT = "push"
# Run outside CI, the page is compared with the first of these that exists.
LOCAL_BASE_REFS = ("upstream/main", "origin/main")
WARNING_PREFIX = "warning: "
# One entry per line, `<full commit> <change text>`; a line whose first non-blank character is `#` is
# a comment. Only a full commit is accepted: a tag name or `HEAD~1` would pass any label, and a short
# hash can turn ambiguous.
TRACES_FILE = "docs/upgrade-table-traces.txt"
TRACE_COMMENT = "#"
TRACE_COMMIT = re.compile(r"^[0-9a-f]{40}$")
PENDING_REWORD_NOTE = (f" To reword a {PENDING} row after its release, label the new text with the release and name "
                       f"its shipped commit in {TRACES_FILE}.")
TRACE_HINT = (f" If this row was reworded after its release shipped, or added after its release was tagged, "
              f"name the commit that shipped it in {TRACES_FILE} instead.")
# A release's relabel pull request needs /ok-to-test, CLA and a reviewer, so a `pending` row a release
# tagged this recently warns a run with no base rather than failing it. The window covers a full review day
# and the next daily release.
PENDING_GRACE_HOURS = 48
SECONDS_PER_HOUR = 3600
GRACE_NOTE = (f"warning: a release tagged under {PENDING_GRACE_HOURS} hours ago contains these {PENDING} rows; "
              "the release job's relabel pull request is expected to relabel them, and they fail once that "
              "window passes.")
WARNING_NOTE = ("warning: this change does not add or relabel these rows, so they do not fail it; "
                f"main's push run fails until a pull request relabels them ({PENDING} rows once their release "
                f"is {PENDING_GRACE_HOURS} hours old).")
FRAGMENT_WARNING_NOTE = ("warning: this change does not edit these fragments, so they do not fail it; main's push "
                         f"run fails on them ({PENDING} ones once their release is {PENDING_GRACE_HOURS} hours old).")
UNTAGGED_NOTE = ("note: rows labelled {releases} are not checked: no such tag is here. If a release is out, "
                 "run `git fetch --tags` and check again.")
# One file per unshipped change, so two pull requests never edit the same lines (#8356). A fragment holds
# the row's two text cells; its Release cell is `pending` until the relabel moves it into the table.
FRAGMENT_DIR = "docs/upgrade-pending"
FRAGMENT_SUFFIX = ".yaml"
FRAGMENT_README = "README.md"
FRAGMENT_SLUG = re.compile(r"^[a-z0-9-]+$")
FRAGMENT_CHANGE = "change"
FRAGMENT_MEETS = "meets"
# The commit that added the table row a fragment was moved from, so a release cut from a candidate older
# than the move still counts as containing it. Only moved rows carry one.
FRAGMENT_ORIGIN = "origin"
FRAGMENT_CELLS = (FRAGMENT_CHANGE, FRAGMENT_MEETS)
FRAGMENT_KEYS = (*FRAGMENT_CELLS, FRAGMENT_ORIGIN)
try:
    from check_docs_prose import CELL_WORD_LIMIT, word_count
except ImportError:  # a copy of this script on its own, as the relabel's tests run it
    CELL_WORD_LIMIT = 120

    def word_count(text: str) -> int:
        return len(re.findall(r"[\w][\w'’./:-]*", text))


@dataclass(frozen=True)
class Row:
    line: int
    release: str
    change: str


@dataclass(frozen=True)
class Fragment:
    """A fragment's cells as written, each with its whitespace collapsed to single spaces so it fits on one
    table line; compared by text_key()."""
    path: str
    change: str
    meets: str
    origin: str | None


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def git_ok(*args: str) -> bool:
    return subprocess.run(["git", *args], capture_output=True).returncode == 0


def rows(text: str) -> list[Row]:
    """The table's rows, each change normalized by change_key() so every reader compares the same text."""
    return [Row(text.count("\n", 0, match.start()) + 1, match["release"], change_key(match["change"]))
            for match in ROW.finditer(text)]


def release_tags() -> set[str]:
    return {tag for tag in git("tag", "--list").split() if RELEASE_TAG.match(tag)}


def open_candidates(tags: set[str]) -> list[str]:
    """The release candidates on this history that the newest release does not contain, oldest first.

    The pipeline tags candidates on main and cuts each release from one, so the newest release contains
    every earlier candidate on main. A candidate tag off main is not one the pipeline made, and is not read.
    """
    newest = max(tags, key=version_key)
    listed = git("tag", "--list", "--merged", "HEAD", "--no-merged", f"refs/tags/{newest}", CANDIDATE_GLOB).split()
    return sorted(tag for tag in listed if CANDIDATE_TAG.match(tag))


def commits_adding(text: str) -> list[str]:
    """The commits in HEAD's history whose diff of the page changes how often `text` occurs, oldest first."""
    return git("log", "--format=%H", "--reverse", "-S", text, "HEAD", "--", UPGRADE_PAGE).split()


def oldest_adding(text: str) -> str | None:
    commits = commits_adding(text)
    return commits[0] if commits else None


@cache
def row_commits(ref: str = "HEAD") -> list[str]:
    """The commits in `ref`'s history whose diff of the page adds or removes a table line, oldest first."""
    return git("log", "--format=%H", "--reverse", "-G", DIFF_TABLE_LINE, ref, "--", UPGRADE_PAGE).split()


@cache
def page_diff(commit: str) -> list[str]:
    return git("show", "--format=", commit, "--", UPGRADE_PAGE).splitlines()


def holds(diff: list[str], sign: str, change: str) -> bool:
    return any(line.startswith(sign) and (m := TABLE_LINE.match(line[1:])) and m["change"] == change for line in diff)


def row_commit(change: str, ref: str = "HEAD") -> str | None:
    """The oldest commit that adds a table row holding `change` since the last commit that removed it."""
    origin = None
    for commit in row_commits(ref):
        diff = page_diff(commit)
        if holds(diff, ADDED, change):
            origin = origin or commit
        elif holds(diff, REMOVED, change):
            origin = None
    return origin


def first_release_containing(commit: str) -> str | None:
    tags = [tag for tag in git("tag", "--contains", commit).split() if RELEASE_TAG.match(tag)]
    return min(tags, key=version_key) if tags else None


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.split("."))


def shipping_release(change: str, commit: str | None, tags: set[str]) -> tuple[str, bool] | None:
    """The first release, in version order, whose tag contains `commit` or whose own table holds a row with
    `change`, and whether it was the commit; None when no release does."""
    for tag in sorted(tags, key=version_key):
        if commit and git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{tag}"):
            return tag, True
        if any(tagged.change == change for tagged in rows(page_at(tag))):
            return tag, False
    return None


def change_key(change: str) -> str:
    """A change cell's text as the diff reader matches it: no surrounding spaces, no `#<number>: ` prefix."""
    return CHANGE_PREFIX.sub("", change.strip())


def text_key(change: str) -> str:
    """change_key() with runs of whitespace as one space: how a fragment's change text is compared with a
    table row's or another fragment's. A fragment's cells are written with their whitespace collapsed and a
    row's are not, so only this key matches them either way. For comparison only: rows and fragments are
    written as they are."""
    return " ".join(change_key(change).split())


def recorded_rewords(base: str, traced: dict[str, str]) -> list[Row]:
    """The rows this change adds to the table with a TRACES_FILE entry: each is a recorded reword, and excuses
    one removed `pending` row or fragment of its release (removed_pending_problems,
    removed_fragment_problems), which share the one list so a reword excuses one removal in all.

    A row whose text a fragment of the base holds is that fragment moved into the table, not a reword,
    and excuses nothing."""
    base_texts = {row.change for row in rows(page_at(base))}
    moved = {text_key(fragment.change) for fragment in fragments(base)[0]}
    return [row for row in page_rows()
            if row.change not in base_texts and row.change in traced and text_key(row.change) not in moved]


def removed_pending_problems(base: str, tags: set[str], traced: dict[str, str],
                             base_traced: dict[str, str], recorded: list[Row] | None = None) -> list[str]:
    """The `pending` rows of the base page that a release, or an open release candidate, already contains
    and that this change removes.

    A reword of such a row would otherwise trace to the rewording commit and pass. The row is excused when
    this change adds a row labelled with that release with a TRACES_FILE entry, which is how a reword is
    recorded; the release-row check then requires the release to contain the entry's commit. Each such row
    excuses one removed row, since the check cannot tell which new row an old one became. `recorded`
    (recorded_rewords) is used up as rows are excused; main() passes the list it then hands to
    removed_fragment_problems.
    """
    found = []
    current = page_rows()
    texts = {row.change for row in current}
    # A row moved into a fragment keeps its text, as the migration to fragments does (#8356).
    fragment_texts = {text_key(fragment.change) for fragment in fragments()[0]}
    base_rows = rows(page_at(base))
    # Rows this change adds with a trace entry: a recorded reword, if one is labelled with the release.
    recorded = recorded_rewords(base, traced) if recorded is None else recorded
    candidates = None  # read once, and only if a removed row is in no release
    for row in base_rows:
        if row.release != PENDING or row.change in texts or text_key(row.change) in fragment_texts:
            continue
        # As for a `pending` row on the page, the base's trace entry names the row's commit if it has one.
        commit = base_traced.get(row.change.strip()) or row_commit(row.change, base)
        shipping = shipping_release(row.change, commit, tags)
        if shipping is None:
            candidates = open_candidates(tags) if candidates is None else candidates
            # Candidates are on main, so the one that holds the row holds the commit that added it.
            candidate = next((tag for tag in candidates
                              if commit and git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{tag}")), None)
            if candidate is not None:
                found.append(f"{UPGRADE_PAGE}: this change removes the {PENDING} row \"{row.change}\", which the "
                             f"release candidate {candidate} already contains, so its release ships the old text. "
                             "Keep the text until that release is tagged; then reword it with the release label and "
                             f"an entry in {TRACES_FILE}, or relabel it first to drop it.")
            continue
        tag, by_commit = shipping
        # Each recorded row excuses one removed row; the release-row check already requires that release
        # to contain the new row's traced commit.
        match = next((new for new in recorded if new.release == tag), None)
        if match is not None:
            recorded.remove(match)
            continue
        shipped = f"its commit ({commit})" if by_commit else f"the commit in {tag} that shipped it"
        found.append(f"{UPGRADE_PAGE}: this change removes the {PENDING} row \"{row.change}\", which {tag} already "
                     f"contains. If you reworded it, label the new row {tag} and name {shipped} for the new text in "
                     f"{TRACES_FILE}. To drop a row an operator met in {tag}, relabel it as {tag} first and remove "
                     "it in a later change.")
    return found


def pending_row_commit(row: Row, traced: dict[str, str]) -> str | None:
    """The commit a `pending` row is traced to: the one TRACES_FILE names for it, or the one that added it."""
    return traced.get(row.change) or row_commit(row.change)


def pending_row_release(row: Row, tags: set[str], traced: dict[str, str]) -> tuple[str, bool] | None:
    """The first release that contains a `pending` row, and whether it was by the row's commit; None while
    no release does.

    A release contains the row when its tag contains the commit that added the row (or the commit
    TRACES_FILE names for it), or when its own copy of the table holds the row (a change and its row
    cherry-picked to the release branch). Every release tag is read, so a `pending` row never passes
    once any release has shipped that commit. The release job's relabel
    (relabel_upgrade_table_pending.py) calls this too, so the relabel and this check apply one rule.
    """
    return shipping_release(row.change, pending_row_commit(row, traced), tags)


def pending_row_problem(row: Row, tags: set[str], traced: dict[str, str]) -> str | None:
    """Why a `pending` row must be relabelled (pending_row_release names the release), or None while no
    release contains it."""
    commit = pending_row_commit(row, traced)
    named = f"the commit {TRACES_FILE} names for it" if row.change in traced else "the commit that added it"
    where = f"{UPGRADE_PAGE}:{row.line}"
    shipping = pending_row_release(row, tags, traced)
    if shipping is not None:
        tag, by_commit = shipping
        shipped = f"{commit[:12]}, {named}" if by_commit else "the row in its own copy of the table"
        return (f"{where}: the row \"{row.change}\" is labelled {PENDING}, but {tag} contains {shipped}. "
                f"Relabel it as {tag}." + PENDING_REWORD_NOTE)
    if commit is None:
        return f"{where}: no commit in this history adds the row \"{row.change}\", so its {PENDING} label cannot be checked"
    return None


def in_grace(row: Row, traced: dict[str, str]) -> bool:
    """Whether `row` is `pending` and the first release containing it was tagged under PENDING_GRACE_HOURS ago."""
    if row.release != PENDING:
        return False
    shipping = pending_row_release(row, release_tags(), traced)
    return shipping is not None and time.time() - tag_time(shipping[0]) < PENDING_GRACE_HOURS * SECONDS_PER_HOUR


def table_lines(lines: list[str]) -> tuple[int | None, list[int]]:
    """The breaking-changes table's heading line and its lines (header rows first), as indexes into `lines`;
    (None, []) with no heading."""
    start = next((i for i, line in enumerate(lines) if line.strip() == TABLE_HEADING), None)
    if start is None:
        return None, []
    # The table starts at its header row (first cells "Release" and "Change") and ends at the first line
    # after it that does not start with `|`, so another table or `|` line under the same heading, before
    # or after it, is not read. A heading with no such table is reported, so a renamed header is not skipped.
    table = []
    for number in range(start + 1, len(lines)):
        line = lines[number]
        if line.startswith(HEADING_PREFIX):
            break
        if not table:
            cells = tuple(cell.strip() for cell in line.split(TABLE_CELL_SEPARATOR)[1:len(RELEASE_HEADER) + 1])
            if line.startswith(TABLE_CELL_SEPARATOR) and cells == RELEASE_HEADER:
                table.append(number)
        elif line.startswith(TABLE_CELL_SEPARATOR):
            table.append(number)
        else:
            break
    return start, table


def table_rows(text: str) -> list[Row]:
    """rows() of the breaking-changes table alone: a `| x.y.z |` line in another table on the page is not one."""
    _, table = table_lines(text.split("\n"))
    body = {number + 1 for number in table[TABLE_HEADER_LINES:]}
    return [row for row in rows(text) if row.line in body]


def release_cell_problems() -> list[str]:
    """The rows of the breaking-changes table whose Release cell is neither a release number nor `pending`."""
    found = []
    lines = working_file_lines()
    start, table = table_lines(lines)
    if start is None:
        return found
    if len(table) < TABLE_HEADER_LINES:
        header = " | ".join(RELEASE_HEADER)
        return [f"{UPGRADE_PAGE}:{start + 1}: no table under \"{TABLE_HEADING}\" starts with the header "
                f"\"| {header} |\", so its Release cells cannot be checked"]
    for number in table[TABLE_HEADER_LINES:]:
        cell = lines[number].split(TABLE_CELL_SEPARATOR)[1].strip()
        if not (RELEASE_TAG.match(cell) or cell == PENDING):
            found.append(f"{UPGRADE_PAGE}:{number + 1}: the Release cell \"{cell}\" is neither a release number "
                         f"nor {PENDING}, so the row cannot be checked")
        elif not ROW.match(lines[number]):
            # The table is out of Prettier (#6286), so its spacing isn't normalised: a row ROW can't read would
            # skip every check, so it is reported rather than passed.
            found.append(f"{UPGRADE_PAGE}:{number + 1}: the row is not written as \"| <release> | <change> | ... |\" "
                         f"with one space after each \"|\", so the check cannot read it")
    # The table ends at the first line that doesn't start with "|" (table_lines). A row indented before its
    # "|" ends it there, and it and every row below it would skip every check, the relabel included (#6429).
    after = table[-1] + 1
    if after < len(lines) and lines[after][:1].isspace() and lines[after].lstrip().startswith(TABLE_CELL_SEPARATOR):
        found.append(f"{UPGRADE_PAGE}:{after + 1}: the row starts with a space before its \"|\", which ends the "
                     f"table there, so the check cannot read it or any row below it")
    return found


def pending_key(change: str) -> str:
    """The order `pending` rows run in: their change text without a `#<number>: ` prefix or backticks,
    case-folded."""
    return CHANGE_PREFIX.sub("", change).replace("`", "").casefold()


def pending_order_problems(rows_: list[Row]) -> list[str]:
    """Where the `pending` rows stop running in order of their change text (pending_key), each with the row
    it belongs below. A new row goes where its text sorts rather than always on top, so two changes open at
    once add their rows at different places and merge cleanly; at the top they conflict (#6286). The rows
    reported are the fewest that, moved, leave the rest in order (those outside the longest run already in
    order), so a row added on top is the one named, not each row it pushed down."""
    pending = [row for row in rows_ if row.release == PENDING]
    keys = [pending_key(row.change) for row in pending]
    # Longest non-decreasing subsequence, kept as indexes: best[i] is its length ending at i.
    best, back = [1] * len(keys), [-1] * len(keys)
    for i in range(len(keys)):
        for j in range(i):
            if keys[j] <= keys[i] and best[j] + 1 > best[i]:
                best[i], back[i] = best[j] + 1, j
    keep: set[int] = set()
    i = max(range(len(keys)), key=lambda k: best[k], default=-1)
    while i >= 0:
        keep.add(i)
        i = back[i]
    found = []
    for i, row in enumerate(pending):
        if i in keep:
            continue
        before = [j for j in keep if keys[j] <= keys[i]]
        where = (f"below the row \"{pending[max(before, key=lambda j: (keys[j], j))].change}\""
                 if before else "to the top of the `pending` rows")
        found.append(f"{UPGRADE_PAGE}:{row.line}: the `pending` row \"{row.change}\" is out of order; `pending` "
                     f"rows run in order of their change text, ignoring case, backticks and a `#<number>: ` "
                     f"prefix, so move it {where}")
    return found


def order_problems(text: str) -> list[str]:
    """Where the table's rows are out of order: each released row labelled a newer release than a released
    row above it, since a reader upgrading to the newest release reads the top of the table and a newer row
    below an older one is one they miss; and each `pending` row out of order (pending_order_problems)."""
    table = table_rows(text)
    found = pending_order_problems(table)
    above: Row | None = None
    for row in table:
        if row.release == PENDING:
            continue
        if above is not None and version_key(row.release) > version_key(above.release):
            found.append(f"{UPGRADE_PAGE}:{row.line}: the row \"{row.change}\" is labelled {row.release} but sits "
                         f"below a {above.release} row (line {above.line}); the table runs newest first, so move it up")
        if above is None or version_key(row.release) <= version_key(above.release):
            above = row
    return found


def commit_time(commit: str) -> int:
    return int(git("log", "-1", "--format=%ct", commit).strip())


def tag_time(tag: str) -> int:
    return int(git("for-each-ref", "--format=%(creatordate:unix)", f"refs/tags/{tag}").strip())


def file_at(ref: str, path: str) -> str:
    result = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


def page_at(tag: str) -> str:
    return file_at(tag, UPGRADE_PAGE)


def working_file(path: str) -> str:
    file = Path(git("rev-parse", "--show-toplevel").strip()) / path
    return file.read_text(encoding="utf-8") if file.exists() else ""


def trace_entries(text: str) -> tuple[dict[str, tuple[int, str]], list[str]]:
    """The well-formed entries of a TRACES_FILE text (change text -> (line, commit)), and the malformed."""
    entries: dict[str, tuple[int, str]] = {}
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(TRACE_COMMENT):
            continue
        where = f"{TRACES_FILE}:{number}"
        parts = stripped.split(None, 1)
        if len(parts) < 2 or not TRACE_COMMIT.match(parts[0]):
            found.append(f"{where}: an entry is `<full 40-character commit> <change text>`")
        elif change_key(parts[1]) in entries:
            found.append(f"{where}: a second entry for \"{change_key(parts[1])}\"; keep one")
        else:
            entries[change_key(parts[1])] = (number, parts[0])
    return entries, found


def traces() -> tuple[dict[str, str], list[str]]:
    """TRACES_FILE's usable entries (a row's change text -> commit), and what is wrong with the file."""
    entries, found = trace_entries(working_file(TRACES_FILE))
    changes = {row.change.strip(): row.change for row in page_rows()}
    tags = release_tags()
    usable: dict[str, str] = {}
    for change, (number, commit) in entries.items():
        where = f"{TRACES_FILE}:{number}"
        if not (git_ok("merge-base", "--is-ancestor", commit, "HEAD")
                or any(git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{tag}") for tag in tags)):
            found.append(f"{where}: {commit} is not a commit in this history or in a release's")
        elif change not in changes:
            found.append(f"{where}: no row of the table has the change text \"{change}\"; remove the entry")
        else:
            usable[changes[change]] = commit
    return usable, found


def clone_problem() -> str | None:
    """Why this clone cannot check anything, or None: it fails the run on every event."""
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        return ("the clone is shallow: fetch the full history (fetch-depth: 0) so the commits that added "
                "the rows can be found")
    if not release_tags():
        return ("no release tag (<major>.<minor>.<patch>) is present: fetch the tags so the rows can be "
                "checked against the releases they name")
    return None


def working_file_lines() -> list[str]:
    page = Path(git("rev-parse", "--show-toplevel").strip()) / UPGRADE_PAGE
    return page.read_text(encoding="utf-8").splitlines()


def page_rows() -> list[Row]:
    # The page as it is in the working tree, so the check reads an edit before it is committed.
    return rows(working_file(UPGRADE_PAGE))


def problems(traced: dict[str, str]) -> list[tuple[Row, str]]:
    tags = release_tags()
    found = []
    table_added = oldest_adding(TABLE_HEADING)
    table_time = commit_time(table_added) if table_added else 0
    for row in page_rows():
        if row.release == PENDING:
            if problem := pending_row_problem(row, tags, traced):
                found.append((row, problem))
            continue
        if row.release not in tags or tag_time(row.release) < table_time:
            continue
        if problem := labelled_row_problem(row, traced):
            found.append((row, problem))
    return found


def labelled_row_problem(row: Row, traced: dict[str, str]) -> str | None:
    """Why a row labelled with a tagged release is wrong, or None when that release contains it.

    The release job's relabel (relabel_upgrade_table_pending.py) asks this of each label it would write,
    and leaves a row `pending` rather than write one this rejects.
    """
    where = f"{UPGRADE_PAGE}:{row.line}"
    if row.change in traced:
        if git_ok("merge-base", "--is-ancestor", traced[row.change], f"refs/tags/{row.release}"):
            return None
        return (f"{where}: the row \"{row.change}\" is labelled {row.release}, but {row.release} "
                f"does not contain {traced[row.change][:12]}, the commit {TRACES_FILE} names for it")
    commit = row_commit(row.change)
    if commit is None:
        return (f"{where}: no commit in this history adds the row \"{row.change}\", so its "
                f"{row.release} label cannot be checked")
    if git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{row.release}"):
        return None
    if any(tagged.change == row.change for tagged in rows(page_at(row.release))):
        return None
    first = first_release_containing(commit)
    label = f"{first}, the first release that contains it" if first else f"{PENDING}: no release contains it yet"
    return (f"{where}: the row \"{row.change}\" is labelled {row.release}, but {row.release} "
            f"does not contain {commit[:12]}, the commit that added it. Relabel it as {label}."
            + TRACE_HINT)


def fragment_files(ref: str | None = None) -> dict[str, str]:
    """The entries of FRAGMENT_DIR (path from the top of the repository -> text), in the working tree, or at
    `ref`; {} with no such directory. A directory in it reads as empty text."""
    if ref is None:
        folder = Path(git("rev-parse", "--show-toplevel").strip()) / FRAGMENT_DIR
        if not folder.is_dir():
            return {}
        return {f"{FRAGMENT_DIR}/{entry.name}": entry.read_text(encoding="utf-8") if entry.is_file() else ""
                for entry in sorted(folder.iterdir())}
    listed = git("ls-tree", "--name-only", ref, "--", f"{FRAGMENT_DIR}/").splitlines()
    return {path: file_at(ref, path) for path in sorted(listed)}


def fragment_row(release: str, fragment: Fragment) -> str:
    """A fragment as a line of the table, labelled `release` (`pending` on the site, a release once moved)."""
    return f"{CELL_PREFIX}{release} {CELL_PREFIX}{fragment.change} {CELL_PREFIX}{fragment.meets} {TABLE_CELL_SEPARATOR}"


def parse_fragment(path: str, text: str) -> tuple[Fragment | None, list[str]]:
    """The fragment a file holds, or None and what is wrong with it."""
    name = Path(path).name
    slug = name[:-len(FRAGMENT_SUFFIX)] if name.endswith(FRAGMENT_SUFFIX) else ""
    if not FRAGMENT_SLUG.match(slug):
        return None, [f"{path}: a fragment is named <slug>{FRAGMENT_SUFFIX}, its slug lowercase letters, digits "
                      f"and hyphens; only fragments and {FRAGMENT_README} belong in {FRAGMENT_DIR}"]
    import yaml  # only a tree with a fragment needs PyYAML

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        return None, [f"{path}: not valid YAML: {' '.join(str(error).split())}"]
    keys = ", ".join(FRAGMENT_KEYS)
    if not isinstance(data, dict):
        return None, [f"{path}: a fragment is a YAML mapping of the keys {keys}"]
    found = []
    unknown = sorted(str(key) for key in data if key not in FRAGMENT_KEYS)
    if unknown:
        found.append(f"{path}: unknown key {', '.join(unknown)}; a fragment holds {keys} only")
    cells = {}
    for key in FRAGMENT_CELLS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            found.append(f"{path}: `{key}` is missing or not text; it is the row's {key} cell")
            continue
        cells[key] = " ".join(value.split())
        if TABLE_CELL_SEPARATOR in cells[key]:
            found.append(f"{path}: `{key}` holds a `{TABLE_CELL_SEPARATOR}`, which would split the table cell; "
                         "reword it")
        if (words := word_count(cells[key])) > CELL_WORD_LIMIT:
            found.append(f"{path}: `{key}` is {words} words; a table cell holds at most {CELL_WORD_LIMIT}")
    origin = data.get(FRAGMENT_ORIGIN)
    if origin is not None and not (isinstance(origin, str) and TRACE_COMMIT.match(origin)):
        found.append(f"{path}: `{FRAGMENT_ORIGIN}` is the full 40-character commit that added the row the "
                     "fragment was moved from, in quotes")
    if found:
        return None, found
    return Fragment(path, cells[FRAGMENT_CHANGE], cells[FRAGMENT_MEETS], origin), []


def fragments(ref: str | None = None) -> tuple[list[Fragment], list[tuple[str, str]]]:
    """The well-formed fragments of the working tree (or of `ref`), and (path, problem) for each malformed one."""
    found, malformed = [], []
    for path, text in fragment_files(ref).items():
        if Path(path).name == FRAGMENT_README:
            continue
        fragment, wrong = parse_fragment(path, text)
        if fragment is not None:
            found.append(fragment)
        malformed.extend((path, problem) for problem in wrong)
    return found, malformed


def adding_commit(path: str, ref: str = "HEAD") -> str | None:
    """The newest commit in `ref`'s history that added `path`; None when none did.

    The newest, not the oldest: the relabel deletes a fragment it moves, so a later change can use the
    same slug again, and the commit that added the earlier file is not this one's. Renames are not
    followed: git guesses them by similarity, and two short fragments look alike, so a new fragment
    added beside a deleted one would take the deleted one's commit."""
    commits = git("log", "--format=%H", "--diff-filter=A", "--no-renames", ref, "--", path).split()
    return commits[0] if commits else None


def fragment_commit(fragment: Fragment, ref: str = "HEAD") -> str | None:
    """The commit a fragment's change shipped in: its `origin` if it has one, else the commit that added it.

    A moved row's origin is the commit that added the row to the table, so a release cut from a candidate
    older than the move, which holds the row but not the fragment, still counts as containing it."""
    return fragment.origin or adding_commit(fragment.path, ref)


@cache
def tag_changes(tag: str) -> frozenset[str]:
    """The change texts a release's own tree holds, its table's rows and its fragments, by text_key()."""
    return frozenset({text_key(row.change) for row in rows(page_at(tag))}
                     | {text_key(f.change) for f in fragments(tag)[0]})


def fragment_release(fragment: Fragment, tags: set[str], ref: str = "HEAD") -> tuple[str, bool] | None:
    """The first release, in version order, that contains a fragment, and whether by its commit
    (fragment_commit); None while no release does.

    A release contains it when its tag contains the fragment's commit, or when its own tree holds the
    change text, as a fragment or a table row (a change cherry-picked to the release branch). The relabel
    (relabel_upgrade_table_pending.py) calls this too, so it moves what this check fails on."""
    commit = fragment_commit(fragment, ref)
    for tag in sorted(tags, key=version_key):
        if commit and git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{tag}"):
            return tag, True
        if text_key(fragment.change) in tag_changes(tag):
            return tag, False
    return None


def fragment_problem(fragment: Fragment, tags: set[str]) -> str | None:
    """Why a fragment must be moved into the table (fragment_release names the release), or None."""
    shipping = fragment_release(fragment, tags)
    if shipping is None:
        return None
    tag, by_commit = shipping
    commit = fragment_commit(fragment) or ""
    named = f"its {FRAGMENT_ORIGIN}" if fragment.origin else "the commit that added it"
    shipped = f"{commit[:12]}, {named}" if by_commit else "its change text in its own tree"
    return (f"{fragment.path}: the fragment \"{fragment.change}\" is still pending, but {tag} contains {shipped}. "
            f"The release job's relabel pull request moves it into the table as a {tag} row; if that pull "
            "request is stuck, whoever owns the release workflow re-runs scripts/release/open_upgrade_relabel_pr.sh.")


def fragment_in_grace(fragment: Fragment, tags: set[str]) -> bool:
    """Whether the first release containing a fragment was tagged under PENDING_GRACE_HOURS ago."""
    shipping = fragment_release(fragment, tags)
    return shipping is not None and time.time() - tag_time(shipping[0]) < PENDING_GRACE_HOURS * SECONDS_PER_HOUR


def duplicate_fragment_problems(found: list[Fragment]) -> list[tuple[tuple[str, ...], str]]:
    """(paths, problem) for each fragment whose change text a table row or an earlier fragment already has: a
    change has one row, and the change text is its key. The paths are every fragment in the collision, so
    a change that edits either one is charged with it."""
    table = {text_key(row.change) for row in table_rows(working_file(UPGRADE_PAGE))}
    seen: dict[str, str] = {}
    problems_ = []
    for fragment in found:
        key = text_key(fragment.change)
        if key in table:
            problems_.append(((fragment.path,), f"{fragment.path}: the change text \"{fragment.change}\" is also a "
                                                f"row of the table in {UPGRADE_PAGE}; a change has one row"))
        elif key in seen:
            problems_.append(((fragment.path, seen[key]), f"{fragment.path}: the change text \"{fragment.change}\" "
                                                          f"is also {seen[key]}'s; a change has one row"))
        else:
            seen[key] = fragment.path
    return problems_


def fragment_findings(base: str | None, tags: set[str]) -> tuple[list[str], list[str], list[str]]:
    """The fragment problems that fail this run, those that only warn it, and those a fresh release graces.

    As for a table row, a problem fails only where it can be fixed: on a push to main (no base), and on a
    change that edits the fragment (or, for a change text the table also has, the page). On a push, a
    fragment a release tagged under PENDING_GRACE_HOURS ago contains warns while the relabel is in review."""
    found, malformed = fragments()
    page_changed = base is None or page_at(base) != working_file(UPGRADE_PAGE)
    failed: list[str] = []
    warned: list[str] = []
    graced: list[str] = []

    def changed(path: str) -> bool:
        return base is None or file_at(base, path) != working_file(path)

    def sort(path: str, problem: str, touched: bool = False) -> None:
        (failed if touched or changed(path) else warned).append(problem)

    for path, problem in malformed:
        sort(path, problem)
    for paths, problem in duplicate_fragment_problems(found):
        sort(paths[0], problem, page_changed or any(changed(path) for path in paths))
    for fragment in found:
        if fragment.origin and not git_ok("merge-base", "--is-ancestor", fragment.origin, "HEAD"):
            sort(fragment.path, f"{fragment.path}: its {FRAGMENT_ORIGIN} {fragment.origin} is not a commit in "
                                "this history")
            continue
        if problem := fragment_problem(fragment, tags):
            if base is None and fragment_in_grace(fragment, tags):
                graced.append(problem)
            else:
                sort(fragment.path, problem)
    return failed, warned, graced


def removed_fragment_problems(base: str, tags: set[str], traced: dict[str, str],
                              recorded: list[Row] | None = None) -> list[str]:
    """The fragments of the base that a release, or an open release candidate, already contains and whose
    change text this change removes, as removed_pending_problems does for a `pending` row.

    The text counts as kept while a fragment or a table row still has it, so the relabel's own move passes.
    A row this change adds labelled with that release, with a TRACES_FILE entry, excuses one such fragment,
    which is how a reword is recorded; `recorded` is the list removed_pending_problems used up first."""
    base_fragments, _ = fragments(base)
    if not base_fragments:
        return []
    current = page_rows()
    texts = {text_key(fragment.change) for fragment in fragments()[0]} | {text_key(row.change) for row in current}
    recorded = recorded_rewords(base, traced) if recorded is None else recorded
    candidates = None  # read once, and only if a removed fragment is in no release
    found = []
    for fragment in base_fragments:
        if text_key(fragment.change) in texts:
            continue
        shipping = fragment_release(fragment, tags, base)
        if shipping is None:
            candidates = open_candidates(tags) if candidates is None else candidates
            commit = fragment_commit(fragment, base)
            candidate = next((tag for tag in candidates
                              if (commit and git_ok("merge-base", "--is-ancestor", commit, f"refs/tags/{tag}"))
                              or text_key(fragment.change) in tag_changes(tag)), None)
            if candidate is not None:
                found.append(f"{fragment.path}: this change removes the fragment \"{fragment.change}\", which the "
                             f"release candidate {candidate} already contains, so its release ships the old text. "
                             "Keep it until that release is tagged and the release job's relabel moves it into "
                             "the table.")
            continue
        tag, _ = shipping
        match = next((new for new in recorded if new.release == tag), None)
        if match is not None:
            recorded.remove(match)
            continue
        found.append(f"{fragment.path}: this change removes the fragment \"{fragment.change}\", which {tag} already "
                     f"contains. Leave it for the release job's relabel, which moves it into the table as a {tag} "
                     f"row, and reword or drop the row in a later change; or reword it now as a {tag} row of the "
                     f"table, with its shipped commit for the new text in {TRACES_FILE}.")
    return found


def comparison_base() -> str | None:
    """The commit this run's page is compared with, or None when every wrong label fails the run (a
    `pending` row a release tagged under PENDING_GRACE_HOURS ago contains only warns)."""
    event = os.environ.get(EVENT_NAME_ENV, "")
    if event == PUSH_EVENT:
        return None
    if event in (PULL_REQUEST_EVENT, MERGE_GROUP_EVENT):
        # A pull request runs on its merge commit, whose first parent is the base it merges into.
        if event == PULL_REQUEST_EVENT and len(git("rev-list", "--parents", "-n", "1", "HEAD").split()) > 2:
            return git("rev-parse", "HEAD^1").strip()
        payload = json.loads(Path(os.environ.get(EVENT_PATH_ENV, "")).read_text(encoding="utf-8"))
        if event == MERGE_GROUP_EVENT:
            return payload["merge_group"]["base_sha"]
        return payload["pull_request"]["base"]["sha"]
    for ref in LOCAL_BASE_REFS:
        if git_ok("rev-parse", "--verify", "-q", ref):
            return git("merge-base", "HEAD", ref).strip()
    return None


def main() -> int:
    unusable = clone_problem()
    if unusable:
        print(unusable, file=sys.stderr)
        return EXIT_FAILED
    if not os.environ.get(EVENT_NAME_ENV):
        untagged = sorted({row.release for row in page_rows()} - release_tags() - {PENDING})
        if untagged:
            print(UNTAGGED_NOTE.format(releases=", ".join(untagged)), file=sys.stderr)
    traced, trace_problems = traces()
    found = problems(traced)
    cells = release_cell_problems()
    base = comparison_base()
    # Rows out of newest-first order fail a push to main and a change that edits the page, and warn on any
    # other: a disorder that reached main some other way doesn't turn every open pull request red.
    order = order_problems(working_file(UPGRADE_PAGE))
    if base is not None and page_at(base) == working_file(UPGRADE_PAGE):
        warned_order, order = order, []
    else:
        warned_order = []
    # The rows the base already had, with the same label, change text and trace entry: this change did not
    # touch them.
    untouched = {(row.release, row.change) for row in rows(page_at(base))} if base is not None else set()
    base_entries = trace_entries(file_at(base, TRACES_FILE))[0] if base is not None else {}
    entries = trace_entries(working_file(TRACES_FILE))[0]
    for row, _ in found:
        if base_entries.get(row.change.strip(), (0, ""))[1] != entries.get(row.change.strip(), (0, ""))[1]:
            untouched.discard((row.release, row.change))
    # With no base, a `pending` row a fresh release shipped warns while its relabel pull request is in review.
    graced = [problem for row, problem in found if base is None and in_grace(row, traced)]
    warned = [problem for row, problem in found if (row.release, row.change) in untouched]
    failed = [problem for row, problem in found
              if (row.release, row.change) not in untouched and problem not in graced]
    for problem in warned:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    if warned:
        print(WARNING_NOTE, file=sys.stderr)
    for problem in graced:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    if graced:
        print(GRACE_NOTE, file=sys.stderr)
    # A broken entry fails a push to main and a change that edits the page or the file, and warns on any other.
    if base is not None and (page_at(base), file_at(base, TRACES_FILE)) == (working_file(UPGRADE_PAGE),
                                                                             working_file(TRACES_FILE)):
        warned_traces, failed_traces = trace_problems, []
    else:
        warned_traces, failed_traces = [], trace_problems
    for problem in warned_traces + warned_order:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    # A change that removes the text of a `pending` row a release or an open candidate already contains
    # fails; a push has no base, so it is not read there.
    base_traced = {change: commit for change, (_, commit) in base_entries.items()}
    # One list of recorded rewords for both removal rules, so a reword excuses one removal in all.
    recorded = recorded_rewords(base, traced) if base is not None else []
    removed = removed_pending_problems(base, release_tags(), traced, base_traced, recorded) if base is not None else []
    # Fragments get the rules of a `pending` row; with no fragment, these are empty and the run is as before.
    fragment_failed, fragment_warned, fragment_graced = fragment_findings(base, release_tags())
    removed_fragments = removed_fragment_problems(base, release_tags(), traced, recorded) if base is not None else []
    for problem in fragment_warned + fragment_graced:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    if fragment_warned:
        print(FRAGMENT_WARNING_NOTE, file=sys.stderr)
    if fragment_graced:
        print(GRACE_NOTE, file=sys.stderr)
    fragment_failed += removed_fragments
    for problem in failed + failed_traces + cells + order + removed + fragment_failed:
        print(problem, file=sys.stderr)
    return EXIT_FAILED if failed or failed_traces or cells or order or removed or fragment_failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
