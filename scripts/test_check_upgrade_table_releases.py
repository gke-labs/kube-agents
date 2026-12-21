"""Tests for check_upgrade_table_releases.py, on a small git repository built per test.

    python3 -m unittest scripts.test_check_upgrade_table_releases
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("check_upgrade_table_releases.py")
PAGE = "docs/site/src/content/docs/install/upgrade.md"
TRACES = "docs/upgrade-table-traces.txt"
HEADING = "### Breaking changes in recent releases\n\n"
# A tag time inside the check's 48-hour grace window for a freshly shipped fragment.
FRESH_TAG_AGE = 3600
HEADER = "| Release | Change | What an existing install meets |\n| --- | --- | --- |\n"


class Repo:
    """A repository whose commits and tags carry the times a test gives them."""

    def __init__(self, root: Path):
        self.root = root
        self.clock = 1_700_000_000
        self.rows: list[str] = []
        self.prose = ""
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")

    def git(self, *args: str, at: int | None = None) -> str:
        env = dict(os.environ)
        if at is not None:
            stamp = f"@{at} +0000"
            env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        return subprocess.run(["git", *args], cwd=self.root, env=env, check=True,
                              capture_output=True, text=True).stdout

    def tick(self) -> int:
        self.clock += 60
        return self.clock

    def write_page(self) -> None:
        page = self.root / PAGE
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("# Upgrade\n\n" + self.prose + HEADING + HEADER + "".join(self.rows), encoding="utf-8")

    def commit(self, message: str, *, row: str | None = None, code: bool = True) -> str:
        if row is not None:
            self.rows.insert(0, row)
            self.write_page()
        if code:
            code_file = self.root / "src" / "change.txt"
            code_file.parent.mkdir(exist_ok=True)
            code_file.write_text(message, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, at=self.tick())
        return self.git("rev-parse", "HEAD").strip()

    def trace(self, *entries: str) -> None:
        traces = self.root / TRACES
        traces.parent.mkdir(parents=True, exist_ok=True)
        traces.write_text("# a comment\n\n" + "".join(f"{entry}\n" for entry in entries), encoding="utf-8")

    def tag(self, name: str, commit: str = "HEAD") -> None:
        self.git("tag", "-a", name, "-m", name, commit, at=self.tick())

    def reword(self, old: str, new: str) -> None:
        self.rows = [r.replace(f"| {old} |", f"| {new} |") for r in self.rows]
        self.write_page()

    def relabel(self, change: str, release: str) -> None:
        self.rows = [f"| {release} | {change} | x |\n" if f"| {change} |" in r else r for r in self.rows]
        self.write_page()

    def check(self, **env: str) -> tuple[int, str]:
        # The run's own GitHub Actions event is not the one under test.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=self.root, capture_output=True, text=True,
                                env={**clean, **env})
        return result.returncode, result.stderr

    def mislabel(self) -> str:
        """A row labelled 1.0.0 that 1.0.0, cut from the commit before it, does not contain."""
        base = self.commit("feat: before the branch point")
        self.commit("fix: b", row=row("1.0.0", "change b"))
        self.tag("1.0.0", base)
        return self.git("rev-parse", "HEAD").strip()

    def pull_request(self, *, page: bool) -> None:
        """Check out the merge commit of a branch that changes the page, or only code."""
        self.git("checkout", "-q", "-b", "feature")
        self.commit("feat: the pull request's change",
                    row=row("9.9.9", "an unreleased change") if page else None)
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "merge")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "feature", at=self.tick())


def row(release: str, change: str) -> str:
    return f"| {release} | {change} | x |\n"


class CheckUpgradeTableReleasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name))
        self.repo.commit("start", row=row("0.9.0", "an old change"))
        self.repo.tag("0.9.0")

    def test_order_reads_the_table_alone_by_version_number_and_allows_a_release_twice(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import check_upgrade_table_releases as check
        def page(*rows_: str, other: str = "") -> str:
            return "# Upgrade\n\n" + HEADING + HEADER + "".join(rows_) + "\n" + other
        # Two rows of one release, and 0.10.0 above 0.9.0 by number (not by string).
        ordered = page(row("0.10.0", "a"), row("0.10.0", "b"), row("0.9.0", "c"))
        self.assertEqual(check.order_problems(ordered), [])
        disordered = page(row("0.9.0", "c"), row("0.10.0", "a"))
        self.assertEqual(len(check.order_problems(disordered)), 1)
        # A version row in another table on the page, after this one, is neither checked (its 0.40.0
        # would sit below 0.9.0) nor counted as the table's.
        other = "## Versions\n\n| Version | Supported |\n| --- | --- |\n| 0.40.0 | yes |\n\n"
        self.assertEqual(check.order_problems(page(row("0.10.0", "a"), row("0.9.0", "c"), other=other)), [])
        self.assertEqual([r.change for r in check.table_rows(page(row("0.9.0", "c"), other=other))], ["c"])

    def test_the_pending_key_drops_a_number_prefix_backticks_and_case(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import check_upgrade_table_releases as check
        self.assertEqual(check.pending_key("#123: The `Foo` change"), "the foo change")

    def test_a_row_the_check_cannot_read_is_reported(self):
        # The table is out of Prettier, so a row without the usual spacing would skip every check.
        sys.path.insert(0, str(SCRIPT.parent))
        import check_upgrade_table_releases as check
        lines = ("# Upgrade\n\n" + HEADING + HEADER + row("1.0.0", "a") + "|1.0.0|zz|y|\n").split("\n")
        with mock.patch.object(check, "working_file_lines", return_value=lines):
            problems = check.release_cell_problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("so the check cannot read it", problems[0])

    def test_a_row_indented_before_its_bar_is_reported(self):
        # #6429: an indented row ends the table, so it and every row below it would skip every check.
        sys.path.insert(0, str(SCRIPT.parent))
        import check_upgrade_table_releases as check
        lines = ("# Upgrade\n\n" + HEADING + HEADER + row("1.0.0", "a") + " " + row("1.0.0", "b")
                 + row("1.0.0", "c")).split("\n")
        with mock.patch.object(check, "working_file_lines", return_value=lines):
            problems = check.release_cell_problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("starts with a space before its", problems[0])
        self.assertIn(f":{lines.index(' ' + row('1.0.0', 'b').rstrip()) + 1}:", problems[0])
        # Prose after the table, or a blank line, ends it without a report.
        for tail in ("\nSome prose.\n", "Some prose.\n", "  indented prose\n"):
            with self.subTest(tail=tail):
                lines = ("# Upgrade\n\n" + HEADING + HEADER + row("1.0.0", "a") + tail).split("\n")
                with mock.patch.object(check, "working_file_lines", return_value=lines):
                    self.assertEqual(check.release_cell_problems(), [])

    def test_a_disorder_already_on_main_warns_a_pull_request_that_leaves_the_page_alone(self):
        self.repo.commit("feat: a", row=row("pending", "change a"))
        self.repo.tag("1.0.0")
        self.repo.commit("feat: b", row=row("pending", "change b"))
        self.repo.tag("1.1.0")
        self.repo.rows = [row("1.0.0", "change a"), row("1.1.0", "change b")] + self.repo.rows[2:]
        self.repo.write_page()
        self.repo.commit("docs: out of order", code=False)
        self.repo.pull_request(page=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 0)
        self.assertIn("warning: ", err)
        self.assertIn("runs newest first", err)

    def test_a_newer_release_row_below_an_older_one_fails(self):
        self.repo.commit("feat: a", row=row("1.0.0", "change a"))
        self.repo.tag("1.0.0")
        self.repo.commit("feat: b", row=row("1.1.0", "change b"))
        self.repo.tag("1.1.0")
        self.repo.rows = [row("1.0.0", "change a"), row("1.1.0", "change b")] + self.repo.rows[2:]
        self.repo.write_page()
        self.repo.commit("docs: out of order", code=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('the row "change b" is labelled 1.1.0 but sits below a 1.0.0 row', err)
        self.repo.rows = [row("1.1.0", "change b"), row("1.0.0", "change a")] + self.repo.rows[2:]
        self.repo.write_page()
        self.repo.commit("docs: in order", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_row_its_release_contains_passes(self):
        self.repo.commit("feat: a", row=row("1.0.0", "change a"))
        self.repo.tag("1.0.0")
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_row_committed_before_the_cut_and_left_out_of_it_fails(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("fix: b", row=row("1.0.0", "change b"))
        self.repo.tag("1.0.0", base)  # cut from the earlier commit, after `change b` merged
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('the row "change b" is labelled 1.0.0, but 1.0.0 does not contain', err)

    def test_the_failure_names_the_release_to_relabel_with(self):
        self.repo.mislabel()
        _, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertIn("No release contains it yet: move it to docs/upgrade-pending/<slug>.yaml, which the "
                      "release job's relabel moves into the table once a release does.", err)
        self.repo.tag("1.1.0")
        self.repo.tag("1.2.0")
        _, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertIn("Relabel it as 1.1.0, the first release that contains it.", err)

    def test_a_code_change_after_the_cut_labelled_with_that_release_fails(self):
        self.repo.tag("1.0.0")
        self.repo.commit("fix: c", row=row("1.0.0", "change c"))
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change c"', err)

    def test_a_reworded_shipped_row_passes_with_a_trace_to_its_first_commit(self):
        first = self.repo.commit("feat: r", row=row("1.0.0", "change r"))
        self.repo.tag("1.0.0")
        self.repo.reword("change r", "change r, reworded")
        self.repo.commit("docs: reword r", code=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("upgrade-table-traces.txt", err)
        self.repo.trace(f"{first}  change r, reworded")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_row_added_after_its_release_passes_with_a_trace_to_the_shipped_change(self):
        shipped = self.repo.commit("feat: l")
        self.repo.tag("1.0.0")
        self.repo.commit("docs: note l", row=row("1.0.0", "change l"), code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push")[0], 1)
        self.repo.trace(f"{shipped} change l")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_trace_to_a_commit_the_release_does_not_contain_fails(self):
        self.repo.tag("1.0.0")
        late = self.repo.commit("feat: l", row=row("1.0.0", "change l"))
        self.repo.trace(f"{late} change l")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"does not contain {late[:12]}, the commit {TRACES} names for it", err)

    def test_a_trace_to_an_unknown_commit_fails(self):
        self.repo.trace("0123456789abcdef0123456789abcdef01234567 an old change")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"{TRACES}:3: 0123456789abcdef0123456789abcdef01234567 is not a commit in this history", err)

    def test_a_trace_to_a_commit_outside_this_history_fails(self):
        self.repo.git("checkout", "-q", "-b", "elsewhere")
        other = self.repo.commit("feat: elsewhere")
        self.repo.git("checkout", "-q", "main")
        self.repo.trace(f"{other} an old change")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"{other} is not a commit in this history or in a release's", err)

    def test_a_trace_to_a_cherry_pick_on_the_release_branch_passes(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("feat: c on main")
        self.repo.git("checkout", "-q", "-b", "release", base)
        picked = self.repo.commit("feat: c, cherry-picked")
        self.repo.tag("1.0.0")
        self.repo.git("checkout", "-q", "main")
        self.repo.commit("docs: note c", row=row("1.0.0", "change c"), code=False)
        self.repo.trace(f"{picked} change c")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_trace_that_is_not_a_full_commit_fails(self):
        self.repo.commit("feat: t", row=row("1.0.0", "change t"))
        self.repo.tag("1.0.0")
        for name in ("1.0.0", "HEAD~1", self.repo.git("rev-parse", "HEAD").strip()[:12]):
            self.repo.trace(f"{name} change t")
            code, err = self.repo.check(GITHUB_EVENT_NAME="push")
            self.assertEqual(code, 1, name)
            self.assertIn("an entry is `<full 40-character commit> <change text>`", err)

    def test_a_second_trace_for_the_same_row_fails(self):
        first = self.repo.commit("feat: d", row=row("1.0.0", "change d"))
        self.repo.tag("1.0.0")
        self.repo.trace(f"{first} change d", f"{first}\tchange d")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('a second entry for "change d"', err)

    def test_a_trace_matches_a_cell_with_extra_spaces(self):
        shipped = self.repo.commit("feat: s")
        self.repo.tag("1.0.0")
        self.repo.commit("docs: note s", row="| 1.0.0 |  change s | x |\n", code=False)
        self.repo.trace(f"{shipped} change s")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_an_indented_comment_is_a_comment(self):
        self.repo.trace("   # an indented comment")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_trace_with_no_change_text_fails(self):
        head = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.trace(head)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("an entry is `<full 40-character commit> <change text>`", err)

    def test_a_trace_whose_row_is_gone_fails(self):
        head = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.trace(f"{head} a row that is not on the page")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('no row of the table has the change text "a row that is not on the page"', err)

    def test_a_broken_trace_only_warns_a_change_that_edits_neither_file(self):
        head = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.trace(f"{head} a row that is not on the page")
        base = self.repo.commit("docs: a broken trace", code=False)
        self.repo.git("update-ref", "refs/remotes/origin/main", base)
        self.repo.commit("feat: a local change")
        code, err = self.repo.check()
        self.assertEqual(code, 0)
        self.assertIn("warning: docs/upgrade-table-traces.txt:3", err)

    def test_a_pull_request_that_edits_only_a_trace_fails_on_the_row(self):
        shipped = self.repo.commit("feat: l")
        self.repo.tag("1.0.0")
        self.repo.commit("docs: note l", row=row("1.0.0", "change l"), code=False)
        self.repo.trace(f"{shipped} change l")
        base = self.repo.commit("docs: trace l", code=False)
        self.repo.git("update-ref", "refs/remotes/origin/main", base)
        late = self.repo.commit("feat: a later change")
        self.repo.trace(f"{late} change l")  # the entry now names a commit 1.0.0 does not contain
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertNotIn("warning:", err)
        (self.repo.root / TRACES).unlink()  # removing the entry is an edit to the row too
        self.assertEqual(self.repo.check()[0], 1)

    def test_a_broken_trace_fails_a_change_that_edits_the_page_or_the_file(self):
        base = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.git("update-ref", "refs/remotes/origin/main", base)
        self.repo.trace(f"{base} a row that is not on the page")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertNotIn("warning:", err)
        broken = self.repo.commit("docs: a broken trace", code=False)  # now in the base
        self.repo.git("update-ref", "refs/remotes/origin/main", broken)
        self.repo.commit("feat: g", row=row("2.0.0", "change g"))  # this change edits only the page
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn("a row that is not on the page", err)

    def test_a_trace_entry_copied_from_a_prefixed_cell_matches_its_row(self):
        shipped = self.repo.commit("feat: j")
        self.repo.tag("1.0.0")
        self.repo.commit("docs: note j", row=row("1.0.0", "#12: change j"), code=False)
        self.repo.trace(f"{shipped} #12: change j")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_second_table_under_the_heading_is_not_read_for_release_cells(self):
        self.repo.commit("feat: a", row=row("1.0.0", "change a"))
        page = self.repo.root / PAGE
        page.write_text(page.read_text(encoding="utf-8") + "\n| Key | Meaning |\n| --- | --- |\n| `K` | a key |\n",
                        encoding="utf-8")
        self.repo.commit("docs: a second table", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))
        self.repo.rows.insert(0, row("Pending", "change m"))  # the real table is still read, first row included
        self.repo.write_page()
        page.write_text(page.read_text(encoding="utf-8") + "\n| Key | Meaning |\n| --- | --- |\n| `K` | a key |\n",
                        encoding="utf-8")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('the Release cell "Pending" is not a release number', err)

    def test_a_table_before_the_breaking_changes_table_does_not_hide_it(self):
        self.repo.rows.insert(0, row("Pending", "change m"))
        self.repo.write_page()
        page = self.repo.root / PAGE
        intro = "| Mode | Meaning |\n| --- | --- |\n| next | x |\n\n"  # under the heading, before the table
        page.write_text(page.read_text(encoding="utf-8").replace(HEADING, HEADING + intro), encoding="utf-8")
        self.repo.commit("feat: m")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('the Release cell "Pending" is not a release number', err)
        self.assertNotIn('"next"', err)

    def test_an_earlier_table_with_a_release_column_does_not_hide_the_table(self):
        self.repo.rows.insert(0, row("Pending", "change m"))
        self.repo.write_page()
        page = self.repo.root / PAGE
        intro = "| Release | Notes |\n| --- | --- |\n| next | x |\n\n"
        page.write_text(page.read_text(encoding="utf-8").replace(HEADING, HEADING + intro), encoding="utf-8")
        self.repo.commit("feat: m")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('the Release cell "Pending" is not a release number', err)
        self.assertNotIn('"next"', err)

    def test_a_renamed_table_header_fails(self):
        page = self.repo.root / PAGE
        page.write_text(page.read_text(encoding="utf-8").replace("| Release | Change |", "| `Release` | Change |"),
                        encoding="utf-8")
        self.repo.commit("docs: rename the header", code=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('no table under "### Breaking changes in recent releases" starts with the header '
                      '"| Release | Change |"', err)

    def test_a_pending_row_after_the_tables_end_fails_too(self):
        """A `| pending | ... |` line below the table is not one of its rows, so release_cell_problems does not
        read it; problems() reports it with the same message, on every run."""
        page = self.repo.root / PAGE
        page.write_text(page.read_text(encoding="utf-8") + "\nSome prose.\n\n| pending | change x | y |\n",
                        encoding="utf-8")
        base = self.repo.commit("docs: a stray row", code=False)
        message = ('the row "change x" is labelled pending in the table; a breaking change that hasn\'t shipped '
                   "goes in docs/upgrade-pending/<slug>.yaml")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(message, err)
        self.repo.git("update-ref", "refs/remotes/origin/main", base)
        self.repo.pull_request(page=False)  # a change that leaves it alone fails too
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 1)
        self.assertIn(message, err)
        self.assertNotIn(f"warning: {PAGE}", err)

    def test_a_misspelt_release_cell_fails(self):
        for cell in ("`pending`", "Pending", "next"):
            self.repo.rows = [r for r in self.repo.rows if "change m" not in r]
            self.repo.commit("feat: m", row=row(cell, "change m"))
            code, err = self.repo.check(GITHUB_EVENT_NAME="push")
            self.assertEqual(code, 1, cell)
            self.assertIn(f'the Release cell "{cell}" is not a release number', err)

    def test_a_pending_table_row_fails_every_run_and_points_at_a_fragment(self):
        """A change that has not shipped is a fragment (#8356): a `pending` row in the table fails a push, a
        pull request that adds it, and one that leaves it alone, whether or not a release contains it."""
        message = ('the row "change p" is labelled pending in the table; a breaking change that hasn\'t shipped '
                   "goes in docs/upgrade-pending/<slug>.yaml (see docs/upgrade-pending/README.md)")
        added = self.repo.commit("feat: p", row=row("pending", "#12: change p"))
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"{PAGE}:", err)
        self.assertIn(message, err)
        self.assertNotIn("warning:", err)
        self.repo.tag("1.0.0")  # shipped or not, the row fails, and it is not named for a relabel
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(message, err)
        self.assertNotIn("Relabel it", err)
        self.repo.git("update-ref", "refs/remotes/origin/main", added)
        self.repo.pull_request(page=False)  # a change that leaves the row alone fails too
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 1)
        self.assertIn(message, err)

    def test_a_wrong_release_label_gets_no_grace(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("fix: b", row=row("1.0.0", "change b"))
        self.repo.git("tag", "-a", "1.0.0", "-m", "1.0.0", base, at=int(time.time()) - FRESH_TAG_AGE)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertNotIn("warning:", err)
        self.assertIn('the row "change b" is labelled 1.0.0, but 1.0.0 does not contain', err)

    def test_a_relabelled_row_passes(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("fix: b", row=row("1.0.0", "change b"))
        self.repo.tag("1.0.0", base)
        self.repo.relabel("change b", "1.1.0")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_row_cherry_picked_to_the_release_branch_passes(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("fix: d", row=row("1.0.1", "change d"))
        self.repo.git("checkout", "-q", "-b", "release/1.0", base)
        self.repo.git("cherry-pick", "-x", "main", at=self.repo.tick())
        self.repo.tag("1.0.1")
        self.repo.git("checkout", "-q", "main")
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_row_for_a_release_tagged_before_the_table_existed_is_not_checked(self):
        root = Path(self.tmp.name) / "older"
        root.mkdir()
        repo = Repo(root)
        repo.commit("feat: before the table")
        repo.tag("0.5.0")
        repo.commit("docs: start the table, listing 0.5.0", row=row("0.5.0", "change e"), code=False)
        self.assertEqual(repo.check(), (0, ""))

    def test_a_documentation_only_row_naming_a_release_cut_before_it_fails(self):
        self.repo.tag("1.0.0")
        self.repo.commit("docs: label the change 1.0.0", row=row("1.0.0", "change e"), code=False)
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change e"', err)

    def test_an_earlier_mention_in_prose_does_not_stand_in_for_the_row(self):
        self.repo.prose = "Later releases: change k is coming.\n\n"
        self.repo.write_page()
        self.repo.commit("docs: mention change k")
        self.repo.tag("1.0.0")
        self.repo.commit("feat: k", row=row("1.0.0", "change k"))
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change k"', err)

    def test_an_earlier_mention_in_another_rows_cell_does_not_stand_in_for_the_row(self):
        self.repo.commit("feat: m", row="| 0.9.0 | change m | change k comes later |\n")
        self.repo.tag("1.0.0")
        self.repo.commit("feat: k", row=row("1.0.0", "change k"))
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change k"', err)

    def test_a_row_moved_from_prose_in_one_commit_traces_to_that_commit(self):
        self.repo.prose = "Later releases: change k is coming.\n\n"
        self.repo.write_page()
        self.repo.commit("docs: mention change k")
        self.repo.prose = ""
        self.repo.commit("feat: k", row=row("1.0.0", "change k"))
        self.repo.tag("1.0.0")
        self.assertEqual(self.repo.check(), (0, ""))

    def test_removing_a_longer_row_that_holds_the_change_text_leaves_the_row_traced(self):
        self.repo.commit("feat: b", row=row("1.0.0", "change b"))
        self.repo.tag("1.0.0")
        self.repo.commit("feat: b2", row=row("1.1.0", "change b extended"))
        self.repo.rows.remove(row("1.1.0", "change b extended"))
        self.repo.write_page()
        self.repo.commit("revert: b2")
        self.assertEqual(self.repo.check(), (0, ""))

    def test_another_tables_second_cell_does_not_stand_in_for_the_row(self):
        self.repo.prose = "| Key | Where to read it |\n| --- | --- |\n| `K` | change k |\n\n"
        self.repo.write_page()
        self.repo.commit("docs: a key table")
        self.repo.tag("1.0.0")
        self.repo.commit("feat: k", row=row("1.0.0", "change k"))
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change k"', err)

    def test_a_row_added_as_pending_and_labelled_after_the_cut_traces_to_its_first_commit(self):
        self.repo.commit("feat: p", row=row("pending", "change p"))
        self.repo.tag("1.0.0")
        self.repo.relabel("change p", "1.0.0")
        self.repo.commit("docs: label the 1.0.0 rows", code=False)
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_row_reverted_before_the_cut_and_relanded_after_it_fails(self):
        self.repo.commit("feat: b", row=row("1.0.0", "change b"))
        self.repo.rows.remove(row("1.0.0", "change b"))
        self.repo.write_page()
        self.repo.commit("revert: b")
        self.repo.tag("1.0.0")
        self.repo.commit("feat: b again", row=row("1.0.0", "change b"))
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change b"', err)

    def test_a_row_whose_cell_later_lost_a_prefix_traces_to_its_first_commit(self):
        self.repo.commit("feat: j", row=row("1.0.0", "#12: change j"))
        self.repo.tag("1.0.0")
        self.repo.reword("#12: change j", "change j")
        self.repo.commit("docs: drop the pull-request prefixes", code=False)
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_documentation_only_row_written_before_the_cut_and_left_out_fails(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.commit("docs: expect f in 1.0.0", row=row("1.0.0", "change f"), code=False)
        self.repo.tag("1.0.0", base)
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('"change f"', err)

    def test_a_row_for_a_release_with_no_tag_is_not_checked(self):
        self.repo.commit("feat: g", row=row("2.0.0", "change g"))
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_local_run_notes_the_releases_it_has_no_tag_for(self):
        self.repo.commit("feat: g", row=row("2.0.0", "change g"))
        code, err = self.repo.check()
        self.assertEqual(code, 0)
        self.assertIn("note: rows labelled 2.0.0 are not checked", err)
        self.assertNotIn("note:", self.repo.check(GITHUB_EVENT_NAME="push")[1])

    def test_the_real_page_has_rows_the_check_reads(self):
        page = (SCRIPT.parents[1] / PAGE).read_text(encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        try:
            import check_upgrade_table_releases as check
        finally:
            sys.path.remove(str(SCRIPT.parent))
        table = page.split(HEADING.strip(), 1)[1].split("\n#", 1)[0]
        lines = [line for line in table.splitlines() if line.startswith("| ") and "---" not in line][1:]
        self.assertTrue(lines, "the breaking-changes table has rows")
        self.assertEqual(len(check.rows(table)), len(lines), "every row of the real table is read")

    def test_a_row_no_commit_adds_is_reported(self):
        self.repo.tag("1.0.0")
        self.repo.rows.insert(0, row("1.0.0", "change h"))
        self.repo.write_page()  # in the working tree only
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('no commit in this history adds the row "change h"', err)

    def test_a_clone_with_no_release_tag_fails(self):
        self.repo.git("tag", "-d", "0.9.0")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn("no release tag", err)

    def test_a_pull_request_that_adds_a_wrong_label_fails(self):
        base = self.repo.commit("feat: before the branch point")
        self.repo.tag("1.0.0", base)
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit("fix: b", row=row("1.0.0", "change b"))
        self.repo.git("checkout", "-q", "main")
        self.repo.git("checkout", "-q", "-b", "merge")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", "feature", at=self.repo.tick())
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 1)
        self.assertIn('"change b"', err)
        self.assertNotIn("warning:", err)

    def test_a_pull_request_that_relabels_a_row_wrongly_fails(self):
        self.repo.mislabel()
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.relabel("change b", "0.9.0")
        self.repo.commit("docs: relabel b", code=False)
        self.repo.git("checkout", "-q", "main")
        self.repo.git("checkout", "-q", "-b", "merge")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", "feature", at=self.repo.tick())
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 1)
        self.assertIn('"change b" is labelled 0.9.0', err)

    def test_a_pull_request_that_changes_another_part_of_the_page_only_warns(self):
        self.repo.mislabel()
        self.repo.pull_request(page=True)
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 0)
        self.assertIn('warning: docs/site/src/content/docs/install/upgrade.md', err)
        self.assertIn("does not add or relabel these rows", err)

    def test_a_pull_request_that_leaves_the_page_alone_only_warns(self):
        self.repo.mislabel()
        self.repo.pull_request(page=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 0)
        self.assertIn('warning: docs/site/src/content/docs/install/upgrade.md', err)
        self.assertIn("main's push run fails until a pull request relabels them.", err)

    def test_a_push_to_main_fails_on_a_wrong_label(self):
        head = self.repo.mislabel()
        # As in CI, origin/main is the pushed commit itself: the page did not change against it.
        self.repo.git("update-ref", "refs/remotes/origin/main", head)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('"change b"', err)

    def test_a_merge_group_that_leaves_the_page_alone_only_warns(self):
        base = self.repo.mislabel()
        self.repo.commit("feat: the group's change")
        event = Path(self.tmp.name) / "event.json"
        event.write_text(json.dumps({"merge_group": {"base_sha": base}}), encoding="utf-8")
        code, err = self.repo.check(GITHUB_EVENT_NAME="merge_group", GITHUB_EVENT_PATH=str(event))
        self.assertEqual((code, "warning:" in err), (0, True))

    def test_a_local_run_compares_with_origin_main(self):
        base = self.repo.mislabel()
        self.repo.git("update-ref", "refs/remotes/origin/main", base)
        self.repo.commit("feat: a local change")
        code, err = self.repo.check()
        self.assertEqual((code, "warning:" in err), (0, True))
        self.repo.relabel("change b", "0.9.0")  # a relabel this change makes: the label fails
        code, _ = self.repo.check()
        self.assertEqual(code, 1)

    def test_a_shallow_clone_fails_even_where_a_wrong_label_would_only_warn(self):
        self.repo.commit("feat: i")
        clone = Path(self.tmp.name) / "shallow-pr"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--no-local", str(self.repo.root), str(clone)],
                       check=True, capture_output=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=clone, capture_output=True, text=True,
                                env={**env, "GITHUB_EVENT_NAME": "pull_request"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("shallow", result.stderr)

    def test_a_shallow_clone_fails(self):
        self.repo.commit("feat: i")
        clone = Path(self.tmp.name) / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--no-local", str(self.repo.root), str(clone)],
                       check=True, capture_output=True)
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=clone, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("shallow", result.stderr)


class BatchingAndCacheIsolationTest(unittest.TestCase):
    """Verify per-run caching never leaks across repo edits or cwd switches, and batched paths match git."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, self.orig_cwd)
        if str(SCRIPT.parent) not in sys.path:
            sys.path.insert(0, str(SCRIPT.parent))
        import check_upgrade_table_releases as check
        self.check = check
        dir_a = Path(self.tmp.name) / "a"
        dir_b = Path(self.tmp.name) / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        self.repo_a = Repo(dir_a)
        self.repo_a.commit("start", row=row("0.9.0", "an old change"))
        self.repo_a.tag("0.9.0")
        self.repo_b = Repo(dir_b)
        self.repo_b.commit("start b", row=row("0.1.0", "repo b change"))
        self.repo_b.tag("0.1.0")

    def _run_main(self, repo: Repo, **env: str) -> tuple[int, str]:
        os.chdir(repo.root)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        clean.update(env)
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(sys, "stderr", stderr):
            code = self.check.main()
        self.assertIsNone(self.check._ACTIVE_CACHE.get())
        return code, stderr.getvalue()

    def test_in_process_calls_do_not_leak_cache_across_edits_or_repos(self):
        self.assertEqual(self._run_main(self.repo_a, GITHUB_EVENT_NAME="push"), (0, ""))
        self.assertEqual(self.check.release_tags(), {"0.9.0"})
        # Mutate repo_a in place: new tag and mislabelled row.
        self.repo_a.mislabel()
        self.assertEqual(self.check.release_tags(), {"0.9.0", "1.0.0"})
        self.assertIsNotNone(self.check.row_commit("change b"))
        self.assertIn("change b", self.check.working_file(PAGE))
        code, err = self._run_main(self.repo_a, GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('"change b"', err)
        # Working-tree edit fixes it without committing.
        self.repo_a.relabel("change b", "1.1.0")
        self.assertEqual(self._run_main(self.repo_a, GITHUB_EVENT_NAME="push"), (0, ""))
        # Switching cwd to another repo sees only that repo's state.
        os.chdir(self.repo_b.root)
        self.assertEqual(self.check.release_tags(), {"0.1.0"})
        self.assertIsNone(self.check.row_commit("change b"))
        self.assertIsNotNone(self.check.row_commit("repo b change"))
        self.assertEqual(self._run_main(self.repo_b, GITHUB_EVENT_NAME="push"), (0, ""))

    def test_branch_sharing_tag_name_annotated_tag_trace_and_blob_tag(self):
        shipped = self.repo_a.commit("feat: a", row=row("1.0.0", "change a"))
        self.repo_a.tag("1.0.0")
        # Create a branch with the same name as tag 1.0.0; tag name must stay `1.0.0`, not `tags/1.0.0`.
        self.repo_a.git("branch", "1.0.0", shipped)
        # Create a lightweight tag and an annotated tag pointing at a blob (non-commit).
        self.repo_a.git("tag", "1.0.1", shipped)
        blob = self.repo_a.git("hash-object", "-w", str(self.repo_a.root / PAGE)).strip()
        self.repo_a.git("tag", "-a", "1.0.2", "-m", "blob tag", blob, at=self.repo_a.tick())
        # Trace using the annotated tag's own OID (git merge-base peels it to the commit).
        tag_oid = self.repo_a.git("rev-parse", "refs/tags/1.0.0").strip()
        self.repo_a.trace(f"{tag_oid} change a")
        os.chdir(self.repo_a.root)
        self.assertEqual(self.check.release_tags(), {"0.9.0", "1.0.0", "1.0.1", "1.0.2"})
        self.assertEqual(self._run_main(self.repo_a, GITHUB_EVENT_NAME="push"), (0, ""))
        # A row labelled with the blob-pointing tag fails closed instead of passing.
        self.repo_a.commit("feat: blob", row=row("1.0.2", "change blob"))
        code, err = self._run_main(self.repo_a, GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("1.0.2 does not contain", err)

    def test_fragment_cherry_pick_beats_later_commit_tag_and_subdir_falls_back(self):
        # Put a directory named like a fragment in an older tag so batch tree parsing takes the fallback path.
        sub = self.repo_a.root / "docs" / "upgrade-pending" / "sub.yaml" / "note.txt"
        sub.parent.mkdir(parents=True, exist_ok=True)
        sub.write_text("not a fragment\n", encoding="utf-8")
        base = self.repo_a.commit("docs: subdir in pending")
        self.repo_a.tag("0.9.1")
        self.repo_a.git("checkout", "-q", "-b", "release", base)
        frag_path = self.repo_a.root / "docs" / "upgrade-pending" / "change-p.yaml"
        frag_path.write_text('change: "change p"\nmeets: "x"\n', encoding="utf-8")
        self.repo_a.commit("feat: cherry-pick p")
        self.repo_a.tag("1.0.0")
        self.repo_a.git("checkout", "-q", "main")
        frag_path.write_text('change: "change p"\nmeets: "x"\n', encoding="utf-8")
        self.repo_a.commit("feat: p on main")
        self.repo_a.tag("1.1.0")
        code, err = self._run_main(self.repo_a, GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("1.0.0 contains its change text in its own tree", err)
        # Standalone fragment_release (outside main, without ancestry bitmask) matches.
        frag = self.check.Fragment("docs/upgrade-pending/change-p.yaml", "change p", "x")
        self.assertEqual(self.check.fragment_release(frag, self.check.release_tags()), ("1.0.0", False))

    def test_batch_edge_cases_and_bounded_git_calls(self):
        # Adjacent empty commit headers stay distinct.
        adjacent = f"\x00{'a' * 40}\t10\n\x00{'b' * 40}\t20\n"
        self.assertEqual(self.check.LOG_COMMIT_RE.findall(adjacent), [("a" * 40, "10"), ("b" * 40, "20")])
        # Incremental line counting in rows() matches naive newline counting.
        sample = "# H\n\n" + HEADING + HEADER + "".join(row(f"1.{i}.0", f"c {i}") for i in range(5))
        expected = [sample.count("\n", 0, m.start()) + 1 for m in self.check.ROW.finditer(sample)]
        self.assertEqual([r.line for r in self.check.rows(sample)], expected)
        # Unknown commit still raises CalledProcessError in first_release_containing().
        os.chdir(self.repo_a.root)
        with self.assertRaises(subprocess.CalledProcessError):
            self.check.first_release_containing("0" * 40)
        with self.check.run_cache(use_ancestry=True):
            with self.assertRaises(subprocess.CalledProcessError):
                self.check.first_release_containing("0" * 40)
        # Exception inside run_cache restores _ACTIVE_CACHE, and chdir mid-scope isolates caches.
        with self.assertRaises(RuntimeError):
            with self.check.run_cache():
                raise RuntimeError("boom")
        self.assertIsNone(self.check._ACTIVE_CACHE.get())
        with self.check.run_cache():
            self.assertEqual(self.check.release_tags(), {"0.9.0"})
            os.chdir(self.repo_b.root)
            self.assertEqual(self.check.release_tags(), {"0.1.0"})
        self.assertIsNone(self.check._ACTIVE_CACHE.get())
        # Git subprocess count stays bounded with 10 tags, 10 rows, and 2 unshipped fragments.
        for i in range(10):
            self.repo_a.commit(f"feat: {i}", row=row(f"1.{i}.0", f"change {i}"))
            self.repo_a.tag(f"1.{i}.0")
        for slug in ("frag-one", "frag-two"):
            p = self.repo_a.root / "docs" / "upgrade-pending" / f"{slug}.yaml"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f'change: "{slug}"\nmeets: "x"\n', encoding="utf-8")
        self.repo_a.commit("docs: two fragments")
        real_run = subprocess.run
        calls: list[list[str]] = []

        def spy(cmd, *args, **kwargs):
            if cmd and cmd[0] == "git":
                calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=spy):
            code, err = self._run_main(self.repo_a, GITHUB_EVENT_NAME="push")
        self.assertEqual((code, err), (0, ""))
        self.assertLessEqual(len(calls), 15, calls)

    def _commit_with_raw_pending(self, repo: Repo, pending_entries: dict[bytes, bytes],
                                 page_bytes: bytes | None = None, parent: str = "HEAD") -> str:
        """Build a commit whose `docs/upgrade-pending/` tree holds raw byte entry names (including non-UTF-8
        or trailing-newline names) without requiring the host filesystem to accept them."""
        def hash_blob(data: bytes) -> bytes:
            return subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=repo.root, input=data, check=True, capture_output=True,
            ).stdout.strip()

        def mktree(entries: list[bytes]) -> bytes:
            return subprocess.run(
                ["git", "mktree", "-z"],
                cwd=repo.root, input=b"".join(e + b"\x00" for e in entries), check=True, capture_output=True,
            ).stdout.strip()

        docs_entries: list[bytes] = []
        if pending_entries:
            pending_tree = mktree([b"100644 blob " + hash_blob(data) + b"\t" + name
                                   for name, data in sorted(pending_entries.items())])
            docs_entries.append(b"040000 tree " + pending_tree + b"\tupgrade-pending")
        if page_bytes is not None:
            install_tree = mktree([b"100644 blob " + hash_blob(page_bytes) + b"\tupgrade.md"])
            docs_sub = mktree([b"040000 tree " + install_tree + b"\tinstall"])
            content_tree = mktree([b"040000 tree " + docs_sub + b"\tdocs"])
            src_tree = mktree([b"040000 tree " + content_tree + b"\tcontent"])
            site_tree = mktree([b"040000 tree " + src_tree + b"\tsrc"])
            docs_entries.append(b"040000 tree " + site_tree + b"\tsite")
        root_tree = mktree([b"040000 tree " + mktree(docs_entries) + b"\tdocs"])
        stamp = f"@{repo.tick()} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        parent_sha = repo.git("rev-parse", parent).strip()
        return subprocess.run(
            ["git", "commit-tree", root_tree.decode(), "-p", parent_sha, "-m", "raw pending tree"],
            cwd=repo.root, env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def test_bare_cr_nul_past_8kb_cannot_forge_commit_header(self):
        early = self.repo_a.commit("feat: before cut")
        self.repo_a.tag("1.0.0", early)
        page = self.repo_a.root / PAGE
        base_bytes = page.read_bytes()
        # Pad past git's 8,000-byte binary-sniff threshold so git emits a text diff containing `\r\x00`.
        forgery = (
            b"\n"
            + b"x" * 8100
            + f"\r\x00{early}\t1\r@@ -0,0 +1,1 @@\r+| 1.0.0 | forged row | x |\n".encode()
        )
        page.write_bytes(base_bytes + forgery)
        late = self.repo_a.commit("docs: add forgery payload", code=False)
        raw_diff = subprocess.run(
            ["git", "show", late, "--", PAGE], cwd=self.repo_a.root, check=True, capture_output=True,
        ).stdout
        self.assertIn(b"@@ ", raw_diff)
        self.assertNotIn(b"Binary files", raw_diff)
        os.chdir(self.repo_a.root)
        with self.check.run_cache(use_ancestry=True) as cache:
            self.assertIsNone(self.check.row_commit("forged row"))
            self.assertNotIn(early, self.check.row_commits())
            self.assertEqual(cache.page_diffs, {})
        # Adding the real row in a subsequent commit must trace to that commit, not to `early`.
        late2 = self.repo_a.commit("docs: add real row", row=row("1.0.0", "forged row"), code=False)
        self.assertEqual(self.check.row_commit("forged row"), late2)
        code, err = self._run_main(self.repo_a, GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"does not contain {late2[:12]}", err)

    def test_non_utf8_tree_entries_and_preload_base_fallbacks(self):
        self.assertIsNone(self.check.UNQUOTED_ENTRY_NAME.match("foo.yaml\n"))
        non_utf8_commit = self._commit_with_raw_pending(self.repo_a, {b"\xffbad.yaml": b'change: "c"\nmeets: "x"\n'})
        self.repo_a.tag("0.9.1", non_utf8_commit)
        trailing_nl_commit = self._commit_with_raw_pending(self.repo_a, {b"trailing.yaml\n": b'change: "c"\nmeets: "x"\n'})
        self.repo_a.tag("0.9.2", trailing_nl_commit)
        valid_commit = self._commit_with_raw_pending(self.repo_a, {b"change-x.yaml": b'change: "change x"\nmeets: "x"\n'})
        self.repo_a.tag("1.0.0", valid_commit)
        os.chdir(self.repo_a.root)
        with self.check.run_cache(use_ancestry=True) as cache:
            self.check._preload_tag_changes(cache, ["0.9.1", "1.0.0"])
            self.assertNotIn("0.9.1", cache.tag_changes)
            self.assertIn("change x", cache.tag_changes["1.0.0"])
            self.assertEqual(self.check.tag_changes("0.9.1"), frozenset())
            # _preload_base skips LINE_FEED in base, missing base, non-UTF-8 entry, and trailing-newline entry.
            self.check._preload_base(cache, "HEAD\nHEAD")
            self.check._preload_base(cache, "0" * 40)
            self.check._preload_base(cache, "refs/tags/0.9.1")
            self.check._preload_base(cache, "refs/tags/0.9.2")
            for ref in ("HEAD\nHEAD", "0" * 40, "refs/tags/0.9.1", "refs/tags/0.9.2"):
                self.assertNotIn(ref, cache.fragment_files)
            self.assertNotIn(("HEAD\nHEAD", PAGE), cache.files)
            self.assertNotIn(("0" * 40, PAGE), cache.files)
            # Direct fragment_files fallback on the non-UTF-8 tag returns cleanly (git ls-tree quotes the name).
            self.assertEqual(len(self.check.fragment_files("refs/tags/0.9.1")), 1)

    def test_invalid_utf8_in_later_tag_does_not_block_earlier_tag_match(self):
        base = self.repo_a.git("rev-parse", "HEAD").strip()
        ok_commit = self._commit_with_raw_pending(
            self.repo_a, {b"change-ok.yaml": b'change: "change ok"\nmeets: "x"\n'}, parent=base,
        )
        self.repo_a.tag("1.0.0", ok_commit)
        bad_frag_commit = self._commit_with_raw_pending(
            self.repo_a, {b"bad-utf8.yaml": b'change: "\xff\xfe"\nmeets: "x"\n'}, parent=base,
        )
        self.repo_a.tag("1.1.0", bad_frag_commit)
        bad_page_commit = self._commit_with_raw_pending(self.repo_a, {}, page_bytes=b"\xff\xfe", parent=base)
        self.repo_a.tag("1.2.0", bad_page_commit)
        os.chdir(self.repo_a.root)
        frag = self.check.Fragment("docs/upgrade-pending/change-ok.yaml", "change ok", "x")
        tags = {"1.0.0", "1.1.0", "1.2.0"}
        self.assertEqual(self.check.fragment_release(frag, tags), ("1.0.0", False))
        with self.check.run_cache(use_ancestry=True):
            self.assertEqual(self.check.fragment_release(frag, tags), ("1.0.0", False))
        # A fragment absent from 1.0.0 still hits the invalid UTF-8 tag and fails closed.
        missing = self.check.Fragment("docs/upgrade-pending/other.yaml", "other", "x")
        with self.assertRaises(UnicodeDecodeError):
            self.check.fragment_release(missing, tags)


if __name__ == "__main__":
    unittest.main()
