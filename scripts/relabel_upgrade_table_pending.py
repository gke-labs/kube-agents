#!/usr/bin/env python3
"""Relabel the upgrade table's `pending` rows that a release already contains.

    python3 scripts/relabel_upgrade_table_pending.py

Run from a full clone of main with the release tags fetched. For each row of the "Breaking changes in
recent releases" table still labelled `pending`, it asks check_upgrade_table_releases.py's own rule
(pending_row_release) which release contains the row, and rewrites the row's Release cell to that
release, so a relabel this script writes is one the check accepts. It then puts the table's rows in
newest-first order (`pending` rows on top), which the check also holds the table to. Rows no release contains stay
`pending`. It edits the page in the working tree and prints one line per relabelled row,
`<release>\t<change>`, so a caller can say what changed. It prints nothing when there is nothing to
relabel.

It also moves each fragment (docs/upgrade-pending/<slug>.yaml, #8356) that a release contains, by the
check's own rule (fragment_release), into the table as a row labelled with that release, placed by the
table's newest-first order; the fragment file is deleted, and `<commit> <change text>` is appended
to TRACES_FILE, so the check traces the row to the commit that shipped it (the fragment's `origin`, else
the commit that added it, or the commit in the release's own history that added its change) rather than
to the relabel's commit. It prints `<release>\t<change>` for each moved fragment too, and stages
(`git add`, `git rm`) every file it changes, so the caller's commit carries the moves.

The release job runs it after cutting a tag (scripts/release/open_upgrade_relabel_pr.sh), so main's
`make docs-check-upgrade-releases` is not left failing until someone relabels the rows by hand.

The new label is padded to the cell's existing width; a label longer than that width is written as
is. The table is out of Prettier (`prettier-ignore`, #6286), so its columns need not line up, and the
`pending` rows left behind stay in the order of their change text.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_upgrade_table_releases as check  # noqa: E402  (beside this file, not an installed module)

# A row's Release cell while it is `pending`: the label and the padding prettier gave the column.
PENDING_CELL = re.compile(rf"^\| (?P<cell>{check.PENDING} *)\|")
CELL_PREFIX = "| "
CELL_SUFFIX = "|"
CELL_PAD = " "
OUTPUT_SEPARATOR = "\t"
LINE_BREAK = "\n"


def relabels(page: str, tags: set[str], traced: dict[str, str]) -> tuple[list[tuple[check.Row, str]], list[str]]:
    """Each `pending` row of `page` that a release contains, with that release, in page order; and why any
    such row is left `pending`.

    A row is relabelled only when the check would accept the new label (labelled_row_problem). The one
    case it would not: a row TRACES_FILE names a main commit for, which reached a release by a cherry-pick
    that release's table holds. The check reads a labelled traced row by its commit alone, so that row is
    left for a person to label and trace.
    """
    found, left = [], []
    for row in check.rows(page):
        if row.release != check.PENDING:
            continue
        shipping = check.pending_row_release(row, tags, traced)
        if shipping is None:
            continue
        labelled = check.Row(row.line, shipping[0], row.change)
        if problem := check.labelled_row_problem(labelled, traced):
            left.append(f"left {check.PENDING}: {problem}")
            continue
        found.append((row, shipping[0]))
    return found, left


def relabelled(page: str, labels: list[tuple[check.Row, str]]) -> str:
    """`page` with each listed row's Release cell set to its release, padded to the cell's width."""
    lines = page.split(LINE_BREAK)
    for row, release in labels:
        index = row.line - 1
        match = PENDING_CELL.match(lines[index])
        if match is None:
            raise ValueError(f"{check.UPGRADE_PAGE}:{row.line}: expected a {check.PENDING} Release cell")
        # At least one space before the cell's closing pipe, as prettier writes it.
        cell = release.ljust(max(len(match["cell"]), len(release) + len(CELL_PAD)))
        lines[index] = CELL_PREFIX + cell + lines[index][match.end() - len(CELL_SUFFIX):]
    return LINE_BREAK.join(lines)


def newest_first(page: str) -> str:
    """`page` with the table's rows in newest-first order: `pending` rows first, then each release's rows,
    newest release first. The sort is stable, so rows of one release keep their order, and each row line
    goes back into one of the rows' own line positions, so nothing else on the page moves. A relabel
    leaves a row where it was added, which can put a newer release's row below an older one's (#5991)."""
    lines = page.split(LINE_BREAK)
    table = check.table_rows(page)
    positions = [row.line - 1 for row in table]
    by_line = {row.line - 1: row for row in table}

    def key(index: int) -> tuple[int, tuple[int, ...]]:
        release = by_line[index].release
        return (0, ()) if release == check.PENDING else (1, tuple(-part for part in check.version_key(release)))

    ordered = sorted(positions, key=key)
    rewritten = list(lines)
    for position, source in zip(positions, ordered):
        rewritten[position] = lines[source]
    return LINE_BREAK.join(rewritten)


def shipped_commit(fragment: check.Fragment, release: str, by_commit: bool) -> str | None:
    """The commit a moved fragment's trace entry names: the fragment's own commit when `release` contains it;
    otherwise the commit in the release's own history that added its change (a cherry-pick), as a fragment
    or as a table row."""
    if by_commit:
        return check.fragment_commit(fragment)
    tag = f"refs/tags/{release}"
    key = check.text_key(fragment.change)
    held = next((path for path, text in check.fragment_files(tag).items()
                 if (parsed := check.parse_fragment(path, text)[0]) and check.text_key(parsed.change) == key), None)
    if held is not None:
        return check.adding_commit(held, tag)
    # The release's row is found by text_key, and traced by its own text: the history holds that text,
    # spacing and all, not the fragment's collapsed one.
    row = next((row for row in check.rows(check.page_at(tag)) if check.text_key(row.change) == key), None)
    return check.row_commit(row.change, tag) if row is not None else None


def moves(found: list[check.Fragment], tags: set[str],
          traced: dict[str, str]) -> tuple[list[tuple[check.Fragment, str, str]], list[str]]:
    """Each fragment a release contains, with that release and the commit its trace entry names; and why any
    such fragment is left where it is.

    A move is made only when the check would accept the row it writes (labelled_row_problem, with the new
    entry). A change text TRACES_FILE already has an entry for is left for a person, since a second entry
    for one row fails the check.
    """
    found_moves, left = [], []
    entries, _ = check.trace_entries(check.working_file(check.TRACES_FILE))
    for fragment in found:
        shipping = check.fragment_release(fragment, tags)
        if shipping is None:
            continue
        release, by_commit = shipping
        commit = shipped_commit(fragment, release, by_commit)
        if commit is None:
            left.append(f"left {fragment.path}: no commit in {release}'s history adds \"{fragment.change}\"")
            continue
        key = check.change_key(fragment.change)
        if key in entries:
            left.append(f"left {fragment.path}: {check.TRACES_FILE} already has an entry for \"{fragment.change}\"")
            continue
        row = check.Row(0, release, key)
        if problem := check.labelled_row_problem(row, {**traced, key: commit}):
            left.append(f"left {fragment.path}: {problem}")
            continue
        found_moves.append((fragment, release, commit))
    return found_moves, left


def with_moved_rows(page: str, moved: list[tuple[check.Fragment, str, str]]) -> str:
    """`page` with a released row for each moved fragment, put at the top of the table's rows; newest_first
    then places them. Rows of one release go in order of their change text. With none, `page` as it is."""
    if not moved:
        return page
    lines = page.split(LINE_BREAK)
    start, table = check.table_lines(lines)
    if start is None or len(table) < check.TABLE_HEADER_LINES:
        raise ValueError(f"{check.UPGRADE_PAGE}: no breaking-changes table to move the fragments into")
    ordered = sorted(moved, key=lambda move: (tuple(-part for part in check.version_key(move[1])),
                                              check.pending_key(move[0].change)))
    at = table[check.TABLE_HEADER_LINES - 1] + 1
    lines[at:at] = [check.fragment_row(release, fragment) for fragment, release, _ in ordered]
    return LINE_BREAK.join(lines)


def with_traces(text: str, moved: list[tuple[check.Fragment, str, str]]) -> str:
    """TRACES_FILE's `text` with an entry for each moved fragment's row."""
    if text and not text.endswith(LINE_BREAK):
        text += LINE_BREAK
    return text + "".join(f"{commit} {fragment.change}{LINE_BREAK}" for fragment, _, commit in moved)


def main() -> int:
    problem = check.clone_problem()
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return check.EXIT_FAILED
    traced, _ = check.traces()
    root = Path(check.git("rev-parse", "--show-toplevel").strip())
    page_path = root / check.UPGRADE_PAGE
    page = page_path.read_text(encoding="utf-8")
    tags = check.release_tags()
    labels, left = relabels(page, tags, traced)
    moved, left_fragments = moves(check.fragments()[0], tags, traced)
    for note in left + left_fragments:
        print(f"{check.WARNING_PREFIX}{note}", file=sys.stderr)
    if labels or moved:
        page_path.write_text(newest_first(with_moved_rows(relabelled(page, labels), moved)), encoding="utf-8")
        check.git("add", "--", str(page_path))
    if moved:
        traces_path = root / check.TRACES_FILE
        existing = traces_path.read_text(encoding="utf-8") if traces_path.exists() else ""
        traces_path.parent.mkdir(parents=True, exist_ok=True)
        traces_path.write_text(with_traces(existing, moved), encoding="utf-8")
        check.git("add", "--", str(traces_path))
        for fragment, _, _ in moved:
            check.git("rm", "-q", "--ignore-unmatch", "--", str(root / fragment.path))
            (root / fragment.path).unlink(missing_ok=True)
    for row, release in labels:
        print(f"{release}{OUTPUT_SEPARATOR}{row.change}")
    for fragment, release, _ in moved:
        print(f"{release}{OUTPUT_SEPARATOR}{fragment.change}")
    return check.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
