#!/usr/bin/env python3
"""Move the upgrade table's fragments that a release already contains into the table.

    python3 scripts/relabel_upgrade_table_pending.py

Run from a full clone of main with the release tags fetched. A change that has not shipped is a fragment,
docs/upgrade-pending/<slug>.yaml (#8356). For each fragment a release contains, by the check's own rule
(check_upgrade_table_releases.py's fragment_release), it adds a row labelled with that release to the
"Breaking changes in recent releases" table, deletes the fragment file, and appends `<commit> <change
text>` to TRACES_FILE, so the check traces the row to the commit that shipped it (the commit that added
the fragment, or the commit in the release's own history that added its change) rather than to the
relabel's commit. A move is made only when the check would accept the row it writes. It then puts the
table's rows in newest-first order, which the check also holds the table to. Fragments no release
contains stay where they are.

It edits the working tree, stages (`git add`, `git rm`) every file it changes, so the caller's commit
carries the moves, and prints one line per moved fragment, `<release>\t<change>`, so a caller can say what
changed. It prints nothing when there is nothing to move.

The release job runs it after cutting a tag (scripts/release/open_upgrade_relabel_pr.sh), so main's
`make docs-check-upgrade-releases` is not left failing until someone moves the fragments by hand.

The table is out of Prettier (`prettier-ignore`, #6286), so its columns need not line up.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_upgrade_table_releases as check  # noqa: E402  (beside this file, not an installed module)

LINE_BREAK = "\n"
OUTPUT_SEPARATOR = "\t"


def newest_first(page: str) -> str:
    """`page` with the table's rows in newest-first order, newest release first. The sort is stable, so rows
    of one release keep their order, and each row line goes back into one of the rows' own line positions,
    so nothing else on the page moves. A row not labelled with a release, which the check fails, stays on
    top rather than stop the move. Rows added by hand can put a newer release's row below an older one's
    (#5991)."""
    lines = page.split(LINE_BREAK)
    table = check.table_rows(page)
    positions = [row.line - 1 for row in table]
    by_line = {row.line - 1: row for row in table}

    def key(index: int) -> tuple[int, tuple[int, ...]]:
        release = by_line[index].release
        if not check.RELEASE_TAG.match(release):
            return (0, ())
        return (1, tuple(-part for part in check.version_key(release)))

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
    with check.run_cache(use_ancestry=True):
        problem = check.clone_problem()
        if problem:
            print(f"error: {problem}", file=sys.stderr)
            return check.EXIT_FAILED
        traced, _ = check.traces()
        root = Path(check.git("rev-parse", "--show-toplevel").strip())
        page_path = root / check.UPGRADE_PAGE
        page = page_path.read_text(encoding="utf-8")
        tags = check.release_tags()
        moved, left = moves(check.fragments()[0], tags, traced)
    for note in left:
        print(f"{check.WARNING_PREFIX}{note}", file=sys.stderr)
    if moved:
        page_path.write_text(newest_first(with_moved_rows(page, moved)), encoding="utf-8")
        check.git("add", "--", str(page_path))
        traces_path = root / check.TRACES_FILE
        existing = traces_path.read_text(encoding="utf-8") if traces_path.exists() else ""
        traces_path.parent.mkdir(parents=True, exist_ok=True)
        traces_path.write_text(with_traces(existing, moved), encoding="utf-8")
        check.git("add", "--", str(traces_path))
        for fragment, _, _ in moved:
            check.git("rm", "-q", "--ignore-unmatch", "--", str(root / fragment.path))
            (root / fragment.path).unlink(missing_ok=True)
    for fragment, release, _ in moved:
        print(f"{release}{OUTPUT_SEPARATOR}{fragment.change}")
    return check.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
