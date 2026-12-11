"""Tests for relabel_upgrade_table_pending.py, on the small git repository the check's tests build.

    python3 -m unittest scripts.test_relabel_upgrade_table_pending
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_check_upgrade_table_releases import PAGE, Repo, row  # noqa: E402

SCRIPT = Path(__file__).resolve().with_name("relabel_upgrade_table_pending.py")
FRAGMENTS = "docs/upgrade-pending"


def relabel(repo: Repo) -> tuple[int, str, str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=repo.root, capture_output=True, text=True, env=clean)
    return result.returncode, result.stdout, result.stderr


def page(repo: Repo) -> str:
    return (repo.root / PAGE).read_text(encoding="utf-8")


def fragment(repo: Repo, slug: str, change: str) -> None:
    """A fragment (docs/upgrade-pending/<slug>.yaml), written to the working tree; the caller commits it."""
    path = repo.root / FRAGMENTS / f"{slug}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'change: "{change}"\nmeets: "x"\n', encoding="utf-8")


class RelabelUpgradeTablePendingTest(unittest.TestCase):
    """The relabel's own behaviour; test_upgrade_fragments.py's FragmentRelabelTest covers the moves in
    depth (traces, cherry-picks, staging)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name))
        self.repo.commit("start", row=row("0.9.0", "an old change"))
        self.repo.tag("0.9.0")

    def test_a_fragment_the_new_tag_contains_is_moved_and_one_it_does_not_stays(self):
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        self.repo.tag("1.0.0")
        fragment(self.repo, "not-yet", "an unshipped change")
        self.repo.commit("feat: not yet")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "1.0.0\ta shipped change\n")
        self.assertIn("| 1.0.0 | a shipped change | x |", page(self.repo))
        self.assertFalse((self.repo.root / FRAGMENTS / "shipped.yaml").exists())
        self.assertTrue((self.repo.root / FRAGMENTS / "not-yet.yaml").exists())

    def test_the_check_accepts_what_the_relabel_writes(self):
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        self.repo.tag("1.0.0")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push")[0], 1)
        relabel(self.repo)
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_nothing_to_relabel_leaves_the_page_alone_and_prints_nothing(self):
        fragment(self.repo, "not-yet", "an unshipped change")
        self.repo.commit("feat: not yet")
        before = page(self.repo)
        self.assertEqual(relabel(self.repo), (0, "", ""))
        self.assertEqual(page(self.repo), before)

    def test_a_pending_table_row_is_not_relabelled(self):
        """A `pending` row in the table fails the check (it belongs in a fragment); the relabel moves
        fragments only, so it leaves the row as it is, shipped or not."""
        self.repo.commit("feat: shipped", row=row("pending", "a shipped change"))
        self.repo.tag("1.0.0")
        before = page(self.repo)
        self.assertEqual(relabel(self.repo), (0, "", ""))
        self.assertEqual(page(self.repo), before)
        self.assertEqual(self.repo.git("diff", "--cached", "--name-only"), "")

    def test_a_pending_table_row_stays_on_top_while_a_shipped_fragment_moves(self):
        """The sort keeps a row with no release number on top rather than fail on it, so a stray `pending` row
        (which the check fails) never stops a release's move."""
        self.repo.commit("feat: stray", row=row("pending", "a stray change"))
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        self.repo.tag("1.0.0")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out, err), (0, "1.0.0\ta shipped change\n", ""))
        table = [line for line in page(self.repo).splitlines() if line.startswith("| ") and "| x |" in line]
        self.assertEqual([(line.split("|")[1].strip(), line.split("|")[2].strip()) for line in table],
                         [("pending", "a stray change"), ("1.0.0", "a shipped change"), ("0.9.0", "an old change")])

    def test_a_fragment_an_earlier_release_already_contains_takes_that_release(self):
        """A fragment a release shipped but nobody moved takes the first release that contains it."""
        fragment(self.repo, "missed", "a missed change")
        self.repo.commit("feat: shipped")
        self.repo.tag("1.0.0")
        self.repo.commit("feat: later")
        self.repo.tag("1.1.0")
        self.assertEqual(relabel(self.repo)[1], "1.0.0\ta missed change\n")

    def test_a_fragment_whose_change_text_already_has_a_trace_entry_stays_with_a_warning(self):
        """A second entry for one row fails the check, so the fragment is left for a person."""
        shipped = self.repo.commit("feat: before")
        fragment(self.repo, "traced", "a traced change")
        self.repo.commit("feat: traced")
        self.repo.tag("1.0.0")
        self.repo.trace(f"{shipped} a traced change")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out), (0, ""))
        self.assertIn(f"left {FRAGMENTS}/traced.yaml: docs/upgrade-table-traces.txt already has an entry", err)
        self.assertTrue((self.repo.root / FRAGMENTS / "traced.yaml").exists())

    def test_moved_rows_go_newest_first(self):
        # Rows added by hand out of order (#5991): 0.11.0 between two 0.10.0 rows and below the first. The
        # sort puts 0.10.0 and 0.11.0 above 0.9.0 by number, not by string, and the two 0.10.0 rows keep
        # their order.
        self.repo.commit("feat: first", row=row("0.10.0", "a first change"))
        self.repo.commit("feat: second", row=row("0.10.0", "a second change"))
        self.repo.tag("0.10.0")
        self.repo.commit("feat: newer", row=row("0.11.0", "a newer change"))
        self.repo.tag("0.11.0")
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        self.repo.tag("0.12.0")
        self.repo.rows = [row("0.10.0", "a first change"), row("0.11.0", "a newer change"),
                          row("0.10.0", "a second change"), row("0.9.0", "an old change")]
        self.repo.write_page()
        self.repo.commit("docs: reorder", code=False)
        code, out, err = relabel(self.repo)
        self.assertEqual((code, err), (0, ""))
        table = [line for line in page(self.repo).splitlines() if line.startswith("| ") and "| x |" in line]
        self.assertEqual([line.split("|")[2].strip() for line in table],
                         ["a shipped change", "a newer change", "a first change", "a second change", "an old change"])
        self.assertEqual([line.split("|")[1].strip() for line in table], ["0.12.0", "0.11.0", "0.10.0", "0.10.0", "0.9.0"])
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_the_sort_moves_only_the_tables_rows(self):
        # Another table above it on the page, with a newer version row the whole-page rows would sort into
        # the breaking-changes table.
        self.repo.prose = "## Versions\n\n| Version | Supported |\n| --- | --- |\n| 0.40.0 | yes |\n\n"
        self.repo.write_page()
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        self.repo.tag("1.0.0")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out, err), (0, "1.0.0\ta shipped change\n", ""))
        text = page(self.repo)
        self.assertIn("| --- | --- |\n| 0.40.0 | yes |\n", text)
        self.assertLess(text.index("| 0.40.0 | yes |"), text.index("### Breaking changes"))

    def test_a_shallow_clone_is_refused(self):
        fragment(self.repo, "shipped", "a shipped change")
        self.repo.commit("feat: shipped")
        shallow = Path(self.tmp.name) / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo.root}", str(shallow)],
                       check=True, capture_output=True)
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=shallow, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("shallow", result.stderr)


if __name__ == "__main__":
    unittest.main()
