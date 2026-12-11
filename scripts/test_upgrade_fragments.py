"""Tests for the upgrade-table fragments (docs/upgrade-pending/, #8356): the check, the relabel and the
site's renderer, on the small git repository the check's tests build.

    python3 -m unittest scripts.test_upgrade_fragments
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_upgrade_table_releases as check  # noqa: E402
import merge_gate  # noqa: E402
import render_upgrade_pending as render  # noqa: E402
from test_check_upgrade_table_releases import FRESH_TAG_AGE, PAGE, TRACES, Repo, row  # noqa: E402
from test_relabel_upgrade_table_pending import page, relabel  # noqa: E402

FRAGMENTS = "docs/upgrade-pending"
REPO_ROOT = Path(__file__).resolve().parent.parent
# hack/ci-revalidate.sh's own definition, read as test_smoke_skip_paths reads its sources.
INERT_PATHS_LINE = "readonly REVALIDATION_INERT_PATHS="
# A run of the check's tests' own pull-request base: origin/main at the commit given.
BASE_REF = "refs/remotes/origin/main"


def fragment_text(change: str, meets: str = "x") -> str:
    return f'change: "{change}"\nmeets: "{meets}"\n'


def write_fragment(repo: Repo, slug: str, change: str, meets: str = "x", extra: str = "") -> Path:
    path = repo.root / FRAGMENTS / f"{slug}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(fragment_text(change, meets) + extra, encoding="utf-8")
    return path


def drop_row(repo: Repo, change: str) -> None:
    repo.rows = [r for r in repo.rows if f"| {change} |" not in r]
    repo.write_page()


def in_repo(repo: Repo, call):
    """`call()` run in-process with `repo` as the working directory, the check's caches cleared after."""
    before = os.getcwd()
    os.chdir(repo.root)
    try:
        return call()
    finally:
        os.chdir(before)
        for cached in (check.tag_changes, check.row_commits, check.page_diff):
            cached.cache_clear()


def staged(repo: Repo) -> str:
    return repo.git("diff", "--cached", "--name-status")


class FragmentCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name))
        self.repo.commit("start", row=row("0.9.0", "an old change"))
        self.repo.tag("0.9.0")

    def add_fragment(self, slug: str, change: str, **kwargs: str) -> str:
        write_fragment(self.repo, slug, change, **kwargs)
        return self.repo.commit(f"feat: {slug}")

    def test_an_unshipped_fragment_passes(self):
        self.add_fragment("change-f", "change f")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_fragment_a_release_contains_fails_a_push_once_the_grace_window_passes(self):
        added = self.add_fragment("change-f", "change f")
        self.repo.tag("1.0.0")  # the fixture's clock is years back: past the window
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f'{FRAGMENTS}/change-f.yaml: the fragment "change f" is still pending, but 1.0.0 contains '
                      f"{added[:12]}, the commit that added it", err)
        self.assertNotIn("warning:", err)

    def test_a_fragment_a_fresh_release_contains_warns_a_push(self):
        added = self.add_fragment("change-f", "change f")
        self.repo.git("tag", "-a", "1.0.0", "-m", "1.0.0", at=int(time.time()) - FRESH_TAG_AGE)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 0)
        self.assertIn(f"warning: {FRAGMENTS}/change-f.yaml: the fragment \"change f\" is still pending, but 1.0.0 "
                      f"contains {added[:12]}", err)
        self.assertIn("the release job's relabel pull request is expected", err)

    def test_a_shipped_fragment_warns_a_pull_request_that_leaves_it_alone_and_fails_one_that_edits_it(self):
        self.add_fragment("change-f", "change f")
        self.repo.tag("1.0.0")
        self.repo.pull_request(page=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="pull_request")
        self.assertEqual(code, 0)
        self.assertIn(f"warning: {FRAGMENTS}/change-f.yaml: the fragment", err)
        self.assertIn("this change does not edit these fragments", err)
        self.repo.git("update-ref", BASE_REF, "HEAD")
        write_fragment(self.repo, "change-f", "change f", meets="reworded")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertNotIn("warning:", err)

    def test_the_grace_for_a_fresh_release_applies_to_a_push_alone(self):
        """A release tagged under 48 hours ago contains the fragment: a push warns while the relabel is in
        review, but a pull request or merge group that edits the fragment fails, and one that leaves it alone
        gets the untouched warning, not the grace."""
        added = self.add_fragment("change-f", "change f")
        self.repo.git("tag", "-a", "1.0.0", "-m", "1.0.0", at=int(time.time()) - FRESH_TAG_AGE)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 0)
        self.assertIn("the release job's relabel pull request is expected", err)
        write_fragment(self.repo, "change-f", "change f", meets="reworded")
        self.repo.commit("docs: edit f", code=False)
        event = Path(self.tmp.name) / "event.json"
        for name, payload in (("pull_request", {"pull_request": {"base": {"sha": added}}}),
                              ("merge_group", {"merge_group": {"base_sha": added}})):
            with self.subTest(event=name, fragment="edited"):
                event.write_text(json.dumps(payload), encoding="utf-8")
                code, err = self.repo.check(GITHUB_EVENT_NAME=name, GITHUB_EVENT_PATH=str(event))
                self.assertEqual(code, 1)
                self.assertNotIn("warning:", err)
                self.assertIn('the fragment "change f" is still pending, but 1.0.0 contains', err)
        edited = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.commit("feat: other code")
        for name, payload in (("pull_request", {"pull_request": {"base": {"sha": edited}}}),
                              ("merge_group", {"merge_group": {"base_sha": edited}})):
            with self.subTest(event=name, fragment="left alone"):
                event.write_text(json.dumps(payload), encoding="utf-8")
                code, err = self.repo.check(GITHUB_EVENT_NAME=name, GITHUB_EVENT_PATH=str(event))
                self.assertEqual(code, 0)
                self.assertIn("this change does not edit these fragments", err)
                self.assertNotIn("the release job's relabel pull request is expected", err)

    def test_a_fragment_cherry_picked_into_a_release_fails_and_names_it(self):
        base = self.repo.commit("feat: before the branch point")
        self.add_fragment("change-p", "change p")
        self.repo.git("checkout", "-q", "-b", "release", base)
        self.add_fragment("change-p", "change p")  # the cherry-pick
        self.repo.tag("1.0.0")
        self.repo.git("checkout", "-q", "main")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("but 1.0.0 contains its change text in its own tree", err)

    def test_a_fragment_counts_as_shipped_by_a_release_whose_own_table_holds_its_text(self):
        """A release whose tree holds the change text as a table row (an older table, where unshipped rows
        said `pending`) contains the fragment, though it lacks the commit that added the fragment."""
        row_commit = self.repo.commit("feat: m", row=row("pending", "change m"))
        drop_row(self.repo, "change m")
        write_fragment(self.repo, "change-m", "change m")
        self.repo.commit("docs: the row as a fragment", code=False)
        self.repo.tag("1.0.0", row_commit)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("1.0.0 contains its change text in its own tree", err)

    def test_a_reused_slug_is_traced_to_the_commit_that_added_it_again(self):
        self.add_fragment("fix", "change one")
        self.repo.tag("1.0.0")
        (self.repo.root / FRAGMENTS / "fix.yaml").unlink()
        self.repo.commit("docs: relabel", row=row("1.0.0", "change one"), code=False)
        self.repo.trace(f"{self.repo.git('rev-parse', 'HEAD~1').strip()} change one")
        self.repo.commit("docs: trace", code=False)
        self.add_fragment("fix", "change two")
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_fragment_git_guesses_is_a_rename_of_a_shipped_one_is_not_shipped(self):
        """Delete a shipped fragment and add a similar one in one commit: git's rename guess must not give the
        new fragment the old one's commit."""
        meets = "Every install with a bus of more than one server, after the operator restarts it once"
        self.add_fragment("a", "change one", meets=meets)
        self.repo.tag("1.0.0")
        (self.repo.root / FRAGMENTS / "a.yaml").unlink()
        write_fragment(self.repo, "b", "change two", meets=meets)
        self.repo.commit("docs: replace a with b", code=False)
        guessed = self.repo.git("show", "-M", "--name-status", "--format=", "HEAD")
        self.assertTrue(guessed.startswith("R"), guessed)  # the repro needs git to guess a rename
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))
        self.assertEqual(relabel(self.repo), (0, "", ""))

    def test_whitespace_does_not_hide_a_duplicate_or_a_shipped_text(self):
        self.assertEqual(check.text_key("#12:  a   change "), "a change")
        self.repo.commit("feat: d", row=row("9.9.9", "change  d"))  # no 9.9.9 tag: the label isn't read
        write_fragment(self.repo, "change-d", "change d")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn('the change text "change d" is also a row of the table', err)

    def test_a_number_prefix_is_kept_in_what_is_written_and_ignored_in_comparisons(self):
        rows, _ = render.rendered({f"{FRAGMENTS}/a.yaml": fragment_text("#1234: change n")})
        self.assertEqual(rows, "| pending | #1234: change n | x |\n")
        self.repo.commit("feat: n", row=row("9.9.9", "change n"))
        write_fragment(self.repo, "change-n", "#1234: change n")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn("is also a row of the table", err)

    def test_removing_a_fragment_a_release_contains_fails_a_pull_request(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("1.0.0")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn(f'{FRAGMENTS}/change-q.yaml: this change removes the fragment "change q", which 1.0.0 already '
                      "contains", err)

    def test_removing_a_fragment_an_open_candidate_contains_fails(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("1.0.0", "HEAD~1")
        self.repo.tag("staging_2611100000_abc1234")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        write_fragment(self.repo, "change-q", "change q, reworded")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('removes the fragment "change q", which the release candidate staging_2611100000_abc1234 '
                      "already contains", err)

    def _removed_fragment(self) -> tuple[int, str]:
        """Remove the fragment "change q", with origin/main at the commit that has it."""
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        return self.repo.check()

    def test_a_candidate_a_release_contains_gives_the_release_message(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("staging_2611100000_abc1234")
        self.repo.tag("1.0.0")
        code, err = self._removed_fragment()
        self.assertEqual(code, 1)
        self.assertIn('removes the fragment "change q", which 1.0.0 already contains', err)
        self.assertNotIn("release candidate", err)

    def test_removing_a_fragment_no_candidate_contains_passes(self):
        self.repo.tag("staging_2611100000_abc1234")  # cut before the fragment was written
        self.add_fragment("change-q", "change q")
        self.assertEqual(self._removed_fragment(), (0, ""))

    def test_a_tag_that_only_looks_like_a_candidate_is_ignored(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("staging_manual")  # matches the glob, not the pipeline's shape
        self.assertEqual(self._removed_fragment(), (0, ""))

    def test_a_candidate_tag_off_main_is_ignored(self):
        base = self.repo.commit("feat: before the branch point")
        self.add_fragment("change-q", "change q")
        self.repo.git("checkout", "-q", "-b", "elsewhere", base)
        self.add_fragment("change-q", "change q")
        self.repo.tag("staging_2611100000_abc1234")  # not on main: not a candidate the pipeline made
        self.repo.git("checkout", "-q", "main")
        self.assertEqual(self._removed_fragment(), (0, ""))

    def test_a_released_candidate_that_held_an_earlier_copy_of_the_fragment_is_not_open(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("staging_2611100000_abc1234")  # holds the fragment, and 1.0.0 ships it below
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        self.repo.commit("revert: q")
        self.repo.tag("1.0.0")  # contains the candidate, but not the fragment
        self.add_fragment("change-q", "change q")
        self.assertEqual(self._removed_fragment(), (0, ""))

    def test_a_push_does_not_read_a_removed_fragment(self):
        self.add_fragment("change-q", "change q")
        self.repo.tag("1.0.0")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        self.repo.commit("docs: drop q", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))  # the stated limit: no base

    def test_removing_an_unshipped_fragment_passes(self):
        self.add_fragment("change-q", "change q")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_change_text_the_table_already_has_fails(self):
        self.repo.commit("feat: d", row=row("9.9.9", "change d"))
        write_fragment(self.repo, "change-d", "change d")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f'{FRAGMENTS}/change-d.yaml: the change text "change d" is also a row of the table', err)

    def test_two_fragments_with_one_change_text_fail(self):
        write_fragment(self.repo, "a", "change d")
        write_fragment(self.repo, "b", "change  d")  # whitespace collapses: the same text
        self.repo.commit("feat: d")
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f'{FRAGMENTS}/b.yaml: the change text "change d" is also {FRAGMENTS}/a.yaml\'s', err)

    def test_a_new_fragment_that_duplicates_an_untouched_one_fails_a_pull_request(self):
        """The collision is charged to both fragments, so a change that adds either one fails, whichever
        sorts first."""
        self.add_fragment("z", "change d")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        write_fragment(self.repo, "a", "change d")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn(f'{FRAGMENTS}/z.yaml: the change text "change d" is also {FRAGMENTS}/a.yaml\'s', err)
        self.assertNotIn("warning:", err)

    def move_into_table(self, slug: str, change: str, release: str) -> None:
        """What the relabel does to one fragment: a released row, a trace entry, the file gone."""
        commit = self.repo.git("log", "-1", "--format=%H", "--", f"{FRAGMENTS}/{slug}.yaml").strip()
        (self.repo.root / FRAGMENTS / f"{slug}.yaml").unlink()
        self.repo.rows.insert(0, row(release, change))
        self.repo.write_page()
        traces = self.repo.root / TRACES
        existing = traces.read_text(encoding="utf-8") if traces.exists() else ""
        traces.parent.mkdir(parents=True, exist_ok=True)
        traces.write_text(existing + f"{commit} {change}\n", encoding="utf-8")

    def test_a_fragment_moved_into_the_table_does_not_excuse_removing_another_shipped_fragment(self):
        write_fragment(self.repo, "change-a", "change a")
        write_fragment(self.repo, "change-b", "change b")
        self.repo.commit("feat: a and b")
        self.repo.tag("1.0.0")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        self.move_into_table("change-a", "change a", "1.0.0")
        self.assertEqual(self.repo.check()[0], 0)  # the move alone passes (b, untouched, only warns)
        (self.repo.root / FRAGMENTS / "change-b.yaml").unlink()
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('this change removes the fragment "change b", which 1.0.0 already contains', err)

    def test_one_recorded_reword_excuses_one_removed_fragment(self):
        write_fragment(self.repo, "change-e", "change e")
        write_fragment(self.repo, "change-f", "change f")
        shipped = self.repo.commit("feat: e and f")
        self.repo.tag("1.0.0")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-e.yaml").unlink()
        (self.repo.root / FRAGMENTS / "change-f.yaml").unlink()
        self.repo.rows.insert(0, row("1.0.0", "change e, reworded"))
        self.repo.write_page()
        self.repo.trace(f"{shipped} change e, reworded")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertEqual(err.count("this change removes the"), 1, err)
        self.assertIn('removes the fragment "change f"', err)

    def test_an_untraced_row_of_that_release_does_not_excuse_a_removal(self):
        """Only a row with a trace entry is a recorded reword. A new row labelled with the release that passes
        the label check another way (the release's own table holds it) excuses no removed fragment."""
        base = self.add_fragment("change-q", "change q")
        self.repo.git("checkout", "-q", "-b", "release", base)
        self.repo.commit("docs: r on the release branch", row=row("1.0.0", "change r"), code=False)
        self.repo.tag("1.0.0")
        self.repo.git("checkout", "-q", "main")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        self.repo.write_page()  # the row "change r", labelled 1.0.0, with no trace entry
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertNotIn('"change r" is labelled', err)  # the row itself passes
        self.assertIn('this change removes the fragment "change q", which 1.0.0 already contains', err)

    def test_a_recorded_reword_labelled_with_a_later_release_does_not_excuse_a_removal(self):
        shipped = self.add_fragment("change-q", "change q")
        self.repo.tag("1.0.0")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        (self.repo.root / FRAGMENTS / "change-q.yaml").unlink()
        self.repo.rows.insert(0, row("2.0.0", "change q2"))  # no tag yet, so the release-row check reads nothing
        self.repo.write_page()
        self.repo.trace(f"{shipped} change q2")
        code, err = self.repo.check()
        self.assertEqual(code, 1)
        self.assertIn('this change removes the fragment "change q", which 1.0.0 already contains', err)

    def test_malformed_fragments_are_reported(self):
        long = " ".join(["word"] * (check.CELL_WORD_LIMIT + 1))
        cases = {
            "Bad_Slug.yaml": (fragment_text("c"), "is named <slug>.yaml"),
            "notes.yml": (fragment_text("c"), "is named <slug>.yaml"),
            "unknown.yaml": (fragment_text("c") + "release: 1.0.0\n", "unknown key release"),
            "missing.yaml": ('change: "c"\n', "`meets` is missing or not text"),
            "long.yaml": (fragment_text("c", long), f"`meets` is {check.CELL_WORD_LIMIT + 1} words"),
            "pipe.yaml": (fragment_text("a | b"), "`change` holds a `|`"),
            "origin.yaml": (fragment_text("c") + f'origin: "{"a" * 40}"\n',
                            "`origin` is no longer used; a fragment's adding commit is its origin"),
            "list.yaml": ("- c\n", "a fragment is a YAML mapping"),
            "broken.yaml": ('change: "c\n', "not valid YAML"),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name=name):
                fragment, problems = check.parse_fragment(f"{FRAGMENTS}/{name}", text)
                self.assertIsNone(fragment)
                self.assertTrue(any(expected in problem for problem in problems), problems)
        fragment, problems = check.parse_fragment(f"{FRAGMENTS}/good-1.yaml", fragment_text("c", "m"))
        self.assertEqual((fragment, problems), (check.Fragment(f"{FRAGMENTS}/good-1.yaml", "c", "m"), []))

    def test_a_malformed_fragment_fails_the_check_and_the_readme_is_not_one(self):
        (self.repo.root / FRAGMENTS).mkdir(parents=True)
        (self.repo.root / FRAGMENTS / "README.md").write_text("# Fragments\n", encoding="utf-8")
        (self.repo.root / FRAGMENTS / "bad.yaml").write_text(fragment_text("c") + "extra: 1\n", encoding="utf-8")
        self.repo.commit("docs: a bad fragment", code=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"{FRAGMENTS}/bad.yaml: unknown key extra", err)
        self.assertNotIn("README", err)

    def test_an_origin_key_fails_even_naming_a_commit_in_this_history(self):
        """`origin` was for the one-time move of `pending` table rows into fragments; a fragment's adding
        commit is now its only origin, so the key fails however well-formed it is."""
        shipped = self.repo.commit("feat: o")
        write_fragment(self.repo, "change-o", "change o", extra=f'origin: "{shipped}"\n')
        self.repo.commit("docs: o", code=False)
        code, err = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(code, 1)
        self.assertIn(f"{FRAGMENTS}/change-o.yaml: `origin` is no longer used; a fragment's adding commit is its "
                      "origin, so remove the key", err)
        self.assertNotIn("unknown key", err)
        self.assertEqual(relabel(self.repo), (0, "", ""))  # nor does the relabel move it

    def test_a_repo_with_no_fragment_checks_as_before(self):
        """The README alone, or no directory at all, changes nothing: the same failure, word for word."""
        self.repo.mislabel()
        before = self.repo.check(GITHUB_EVENT_NAME="push")
        self.assertEqual(before[0], 1)
        (self.repo.root / FRAGMENTS).mkdir(parents=True)
        (self.repo.root / FRAGMENTS / "README.md").write_text("# Fragments\n", encoding="utf-8")
        self.repo.commit("docs: the fragments README", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), before)


class FragmentRelabelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name))
        self.repo.commit("start", row=row("0.9.0", "an old change"))
        self.repo.tag("0.9.0")

    def table(self) -> list[tuple[str, str]]:
        lines = [line for line in page(self.repo).splitlines() if line.startswith("| ") and line.endswith(" |")]
        return [(line.split("|")[1].strip(), line.split("|")[2].strip()) for line in lines[2:]]

    def test_relabel_against_a_release_cut_after_the_migration_moves_only_what_it_contains(self):
        write_fragment(self.repo, "change-f", "change f")
        shipped = self.repo.commit("feat: f")
        self.repo.tag("1.0.0")
        write_fragment(self.repo, "change-g", "change g")
        self.repo.commit("feat: g")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out, err), (0, "1.0.0\tchange f\n", ""))
        self.assertEqual(self.table(), [("1.0.0", "change f"), ("0.9.0", "an old change")])
        self.assertTrue((self.repo.root / FRAGMENTS / "change-g.yaml").exists())
        self.assertIn(f"{shipped} change f\n", (self.repo.root / TRACES).read_text(encoding="utf-8"))
        status = staged(self.repo)
        self.assertIn(f"D\t{FRAGMENTS}/change-f.yaml", status)
        self.assertIn(f"M\t{PAGE}", status)
        self.assertIn(f"A\t{TRACES}", status)
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_relabel_with_table_rows_and_fragments_together_keeps_newest_first(self):
        self.repo.commit("feat: a", row=row("1.0.0", "change a"))
        write_fragment(self.repo, "change-z", "change z")
        write_fragment(self.repo, "change-b", "change b")
        self.repo.commit("feat: b and z")
        self.repo.tag("1.0.0")
        write_fragment(self.repo, "change-c", "change c")
        self.repo.commit("feat: c")
        self.repo.tag("1.1.0")
        write_fragment(self.repo, "change-e", "change e")
        self.repo.commit("feat: e")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "1.0.0\tchange b\n1.1.0\tchange c\n1.0.0\tchange z\n")
        self.assertEqual(self.table(), [("1.1.0", "change c"), ("1.0.0", "change b"), ("1.0.0", "change z"),
                                        ("1.0.0", "change a"), ("0.9.0", "an old change")])
        self.assertEqual(sorted(p.name for p in (self.repo.root / FRAGMENTS).iterdir()), ["change-e.yaml"])
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_cherry_picked_fragment_is_traced_to_the_cherry_pick(self):
        base = self.repo.commit("feat: before the branch point")
        write_fragment(self.repo, "change-p", "change p")
        self.repo.commit("feat: p")
        self.repo.git("checkout", "-q", "-b", "release", base)
        write_fragment(self.repo, "change-p", "change p")
        picked = self.repo.commit("feat: p, cherry-picked")
        self.repo.tag("1.0.0")
        self.repo.git("checkout", "-q", "main")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out, err), (0, "1.0.0\tchange p\n", ""))
        self.assertIn(f"{picked} change p\n", (self.repo.root / TRACES).read_text(encoding="utf-8"))
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_a_cherry_picked_row_with_double_spaces_is_traced_by_its_own_text(self):
        """The release holds the change as a table row spaced differently from the fragment: found by
        text_key, traced by the row's own text."""
        base = self.repo.commit("feat: before the branch point")
        write_fragment(self.repo, "change-d", "change d")
        self.repo.commit("feat: d")
        self.repo.git("checkout", "-q", "-b", "release", base)
        picked = self.repo.commit("feat: d, cherry-picked", row=row("pending", "change  d"))
        self.repo.tag("1.0.0")
        self.repo.git("checkout", "-q", "main")
        self.repo.rows = [r for r in self.repo.rows if "change  d" not in r]
        code, out, err = relabel(self.repo)
        self.assertEqual((code, out, err), (0, "1.0.0\tchange d\n", ""))
        self.assertIn(f"{picked} change d\n", (self.repo.root / TRACES).read_text(encoding="utf-8"))
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_every_path_the_relabel_changes_skips_the_smoke_and_revalidation(self):
        """A relabel pull request must merge inside the 48-hour window, so nothing it writes may need the
        smoke test: the merge gate's skip list and the revalidation's inert paths cover all of it."""
        write_fragment(self.repo, "change-f", "change f")
        self.repo.commit("feat: f")
        self.repo.tag("1.0.0")
        self.assertEqual(relabel(self.repo)[0], 0)
        changed = self.repo.git("diff", "--cached", "--name-only").split()
        self.assertEqual(sorted(changed), sorted([PAGE, TRACES, f"{FRAGMENTS}/change-f.yaml"]))
        script = (REPO_ROOT / "hack" / "ci-revalidate.sh").read_text(encoding="utf-8")
        line = next(line for line in script.splitlines() if line.startswith(INERT_PATHS_LINE))
        inert = re.compile(line[len(INERT_PATHS_LINE):].strip("'"))
        for path in changed:
            with self.subTest(path=path):
                self.assertTrue(merge_gate.SMOKE_SKIP_RE.search(path), path)
                self.assertTrue(inert.search(path), path)

    def test_the_relabels_move_passes_the_removal_rule_on_its_pull_request(self):
        write_fragment(self.repo, "change-f", "change f")
        self.repo.commit("feat: f")
        self.repo.tag("1.0.0")
        self.repo.git("update-ref", BASE_REF, "HEAD")
        relabel(self.repo)
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(), (0, ""))

    def test_a_moved_fragment_keeps_its_number_prefix(self):
        write_fragment(self.repo, "change-n", "#1234: change n")
        added = self.repo.commit("feat: n")
        self.repo.tag("1.0.0")
        code, out, err = relabel(self.repo)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("| 1.0.0 | #1234: change n | x |", page(self.repo))
        self.assertIn(f"{added} #1234: change n\n", (self.repo.root / TRACES).read_text(encoding="utf-8"))
        self.repo.commit("docs: relabel", code=False)
        self.assertEqual(self.repo.check(GITHUB_EVENT_NAME="push"), (0, ""))

    def test_nothing_shipped_changes_nothing_and_stages_nothing(self):
        write_fragment(self.repo, "change-f", "change f")
        self.repo.commit("feat: f")
        self.assertEqual(relabel(self.repo), (0, "", ""))
        self.assertEqual(staged(self.repo), "")
        self.assertFalse((self.repo.root / TRACES).exists())


class RenderTest(unittest.TestCase):
    def test_rows_run_in_order_of_their_change_text(self):
        rows, problems = render.rendered({
            f"{FRAGMENTS}/b.yaml": fragment_text("`Zed` turns on", "m z"),
            f"{FRAGMENTS}/a.yaml": fragment_text("the bus moves", "m b"),
            f"{FRAGMENTS}/c.yaml": fragment_text("an Alpha change", "m a"),
        })
        self.assertEqual(problems, [])
        self.assertEqual(rows, "| pending | an Alpha change | m a |\n"
                               "| pending | the bus moves | m b |\n"
                               "| pending | `Zed` turns on | m z |\n")

    def test_no_fragment_renders_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(render.fragment_texts(Path(tmp)), {})
            (Path(tmp) / FRAGMENTS).mkdir(parents=True)
            (Path(tmp) / FRAGMENTS / "README.md").write_text("# Fragments\n", encoding="utf-8")
            self.assertEqual(render.fragment_texts(Path(tmp)), {})
        self.assertEqual(render.rendered({}), ("", []))

    def test_a_malformed_fragment_fails_the_render(self):
        rows, problems = render.rendered({f"{FRAGMENTS}/a.yaml": "change: c\n"})
        self.assertEqual(rows, "")
        self.assertTrue(problems)

    def test_the_script_prints_this_trees_rows_and_exits_cleanly(self):
        # The tree's own fragments, whatever they are, render without error.
        result = subprocess.run([sys.executable, str(Path(render.__file__))], capture_output=True, text=True,
                                env={k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(all(line.startswith("| pending | ") for line in result.stdout.splitlines()))


if __name__ == "__main__":
    unittest.main()
