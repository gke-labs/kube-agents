#!/usr/bin/env python3
"""Unit tests for the always-loaded instruction files' context budget.

Run: cd scripts && python3 -m unittest test_context_budget

Import handling is where this check goes wrong quietly, so it is tested rather
than trusted. Charge an import too little -- drop the line, or lose the
recursion into the file it names -- and moving a section out to
``@docs/page.md`` registers as a saving the harness never made. Charge it twice
-- lose the ``seen`` set that ``measure`` shares across the roots, so
CLAUDE.md's ``@AGENTS.md`` re-expands a file already counted -- and the check
starts failing for a reason no pull request caused, whose obvious fix (raise
BUDGET) hides the real size.

The budget assertion at the end is the check itself, run against the real
files, so ``python3 -m unittest`` catches an over-budget tree even where the
Makefile target is not wired in.
"""

import contextlib
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import check_context_budget


def run_main() -> tuple[int, str]:
    """`main()`'s exit code and what it printed, with stdout kept out of the log."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = check_context_budget.main()
    return code, out.getvalue()


class IsImportTest(unittest.TestCase):
    """`is_import` -- what gets excluded from the byte count."""

    def test_bare_import_directive(self):
        self.assertTrue(check_context_budget.is_import("@AGENTS.md\n"))

    def test_indented_import_directive(self):
        self.assertTrue(check_context_budget.is_import("  @AGENTS.md  \n"))

    def test_prose_mentioning_an_at_sign_is_content(self):
        self.assertFalse(check_context_budget.is_import("@AGENTS.md is the entry point\n"))

    def test_email_style_handle_alone_is_not_a_path(self):
        # `@me` has no space either, so only the path shape tells the two apart.
        # It is charged as content, which is the safe direction -- over-counting
        # fails loudly, under-counting hides growth.
        self.assertFalse(check_context_budget.is_import("@me\n"))

    def test_handle_with_a_hyphen_is_not_a_path(self):
        self.assertFalse(check_context_budget.is_import("@platform-agent\n"))

    def test_tab_separated_trailer_is_not_an_import(self):
        self.assertFalse(check_context_budget.is_import("@AGENTS.md\tsee also\n"))

    def test_bare_at_is_not_an_import(self):
        self.assertFalse(check_context_budget.is_import("@\n"))

    def test_ordinary_line(self):
        self.assertFalse(check_context_budget.is_import("- Keep changes scoped.\n"))


class LoadedSizeTest(unittest.TestCase):
    """`loaded_size` -- an import costs what the harness loads for it."""

    def test_content_is_counted_whole(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "AGENTS.md"
            path.write_text("# Title\n\nbody\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(path), len("# Title\n\nbody\n"))

    def test_import_is_charged_the_target_not_the_line(self):
        # The failure this stops: moving a section out to `@docs/page.md` reads
        # as a saving while the harness still loads every character of it.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("a" * 500 + "\n", encoding="utf-8")
            path = root / "CLAUDE.md"
            path.write_text("@AGENTS.md\nrule\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(path), 501 + len("rule\n"))

    def test_import_resolves_relative_to_the_importing_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "page.md").write_text("body\n", encoding="utf-8")
            path = root / "CLAUDE.md"
            path.write_text("@docs/page.md\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(path), len("body\n"))

    def test_missing_target_is_charged_as_text(self):
        # The harness has nothing to expand either, so the line stays on screen.
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "CLAUDE.md"
            path.write_text("@docs/gone.md\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(path), len("@docs/gone.md\n"))

    def test_a_file_reached_twice_is_charged_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shared.md").write_text("x" * 100 + "\n", encoding="utf-8")
            path = root / "CLAUDE.md"
            path.write_text("@shared.md\n@shared.md\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(path), 101)

    def test_an_import_cycle_terminates(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.md").write_text("@b.md\nA\n", encoding="utf-8")
            (root / "b.md").write_text("@a.md\nB\n", encoding="utf-8")
            self.assertEqual(check_context_budget.loaded_size(root / "a.md"), len("A\nB\n"))

    def test_multibyte_utf8_is_charged_in_bytes(self):
        # Antigravity's 24,000-byte per-file rule cap truncates on UTF-8 byte
        # count, not character count, so `—` (3 bytes) and `🔴` (4 bytes) must
        # be charged their UTF-8 byte length rather than 1 char each.
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "AGENTS.md"
            text = "— → 🔴\n"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(
                check_context_budget.loaded_size(path),
                len(text.encode("utf-8")),
            )
            self.assertGreater(
                check_context_budget.loaded_size(path),
                len(text),
            )

    def test_crlf_line_endings_are_charged_two_bytes_per_newline(self):
        # `Path.read_text` translates `\r\n` to `\n` before encoding, under-counting
        # CRLF files on Windows checkouts by 1 byte per line; `loaded_size` must
        # measure exact bytes on disk.
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "AGENTS.md"
            raw = b"line one\r\nline two\r\n"
            path.write_bytes(raw)
            self.assertEqual(check_context_budget.loaded_size(path), len(raw))


class MeasureTest(unittest.TestCase):
    """`measure` -- the roots share one `seen` set, so nothing is double-charged."""

    def test_a_root_imported_by_another_root_is_counted_once(self):
        # This is the real shape: CLAUDE.md's `@AGENTS.md` must not add a second
        # copy of AGENTS.md on top of the one measured as a root in its own right.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("a" * 500 + "\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\nrule\n", encoding="utf-8")
            with mock.patch.object(check_context_budget, "REPO", root):
                sizes = check_context_budget.measure(("AGENTS.md", "CLAUDE.md"))
        self.assertEqual(sizes, {"AGENTS.md": 501, "CLAUDE.md": len("rule\n")})


class MeasureRulesTest(unittest.TestCase):
    """`measure_rules` -- every rule file is measured independently and missing/empty fails."""

    def test_measures_each_rule_file_independently(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rules_dir = root / ".agents" / "rules"
            rules_dir.mkdir(parents=True)
            (root / "shared.md").write_text("x" * 100 + "\n", encoding="utf-8")
            (rules_dir / "a.md").write_text("@../../shared.md\nrule a\n", encoding="utf-8")
            (rules_dir / "b.md").write_text("@../../shared.md\nrule b\n", encoding="utf-8")
            (rules_dir / "notes.txt").write_text("ignored\n", encoding="utf-8")
            with mock.patch.object(check_context_budget, "REPO", root):
                sizes = check_context_budget.measure_rules()
        self.assertEqual(
            sizes,
            {
                ".agents/rules/a.md": 101 + len("rule a\n"),
                ".agents/rules/b.md": 101 + len("rule b\n"),
            },
        )

    def test_missing_rules_dir_raises(self):
        with TemporaryDirectory() as tmp:
            with mock.patch.object(check_context_budget, "REPO", Path(tmp)):
                with self.assertRaises(FileNotFoundError):
                    check_context_budget.measure_rules()

    def test_empty_rules_dir_raises(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".agents" / "rules").mkdir(parents=True)
            with mock.patch.object(check_context_budget, "REPO", root):
                with self.assertRaises(FileNotFoundError):
                    check_context_budget.measure_rules()

    def test_broken_symlink_raises_clean_relative_path(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rules_dir = root / ".agents" / "rules"
            rules_dir.mkdir(parents=True)
            (rules_dir / "dangling.md").symlink_to(rules_dir / "nonexistent.md")
            with mock.patch.object(check_context_budget, "REPO", root):
                with self.assertRaises(FileNotFoundError) as ctx:
                    check_context_budget.measure_rules()
        self.assertEqual(str(ctx.exception), ".agents/rules/dangling.md")


class RealFilesTest(unittest.TestCase):
    """The repository's own files are inside the budget."""

    def test_budget_does_not_exceed_rule_file_byte_cap(self):
        self.assertLessEqual(
            check_context_budget.BUDGET,
            check_context_budget.RULE_FILE_BYTE_CAP,
            f"BUDGET ({check_context_budget.BUDGET}) must not exceed "
            f"RULE_FILE_BYTE_CAP ({check_context_budget.RULE_FILE_BYTE_CAP}): "
            "Antigravity silently truncates any rule file above that limit",
        )

    def test_each_rule_file_within_byte_cap(self):
        rule_sizes = check_context_budget.measure_rules()
        self.assertTrue(rule_sizes, "no rule files measured")
        for rel_path, size in rule_sizes.items():
            with self.subTest(rule=rel_path):
                self.assertLessEqual(
                    size,
                    check_context_budget.RULE_FILE_BYTE_CAP,
                    f"{rel_path} is {size} bytes, "
                    f"exceeding RULE_FILE_BYTE_CAP ({check_context_budget.RULE_FILE_BYTE_CAP})",
                )

    def test_within_budget(self):
        total = sum(check_context_budget.measure().values())
        self.assertLessEqual(
            total,
            check_context_budget.BUDGET,
            f"{total} bytes across {check_context_budget.FILES} exceeds the "
            f"{check_context_budget.BUDGET}-byte budget; see the module docstring "
            "in check_context_budget.py for what to do about it",
        )

    def test_check_passes(self):
        code, output = run_main()
        self.assertEqual(code, 0)
        self.assertIn("under the", output)
        self.assertIn("per-file cap", output)


class FailurePathTest(unittest.TestCase):
    """`main()` reports failure loudly.

    Without these, an inverted comparison or a dropped ``return 1`` leaves a
    gate that passes on every input -- and every other test in this file still
    goes green, because they exercise the classifier rather than the verdict.
    """

    def _make_temp_repo(self, root: Path, rule_bytes: int) -> None:
        (root / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
        (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        rules_dir = root / check_context_budget.RULES_DIR
        rules_dir.mkdir(parents=True)
        (rules_dir / "oversized.md").write_bytes(b"a" * rule_bytes)

    def test_over_budget_fails(self):
        with mock.patch.object(check_context_budget, "BUDGET", 100):
            code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("FAIL", output)
        # The remedy is in the message, not just the number: a gate that says
        # only "too big" gets answered by deleting a rule or raising BUDGET past
        # Antigravity's per-file truncation cap.
        self.assertIn("docs/pull-request-workflow.md", output)
        self.assertIn(f"{check_context_budget.RULE_FILE_BYTE_CAP:,} bytes", output)

    def test_small_overage_is_not_reported_as_zero(self):
        real = sum(check_context_budget.measure().values())
        with mock.patch.object(check_context_budget, "BUDGET", real - 200):
            code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("200 over", output)

    def test_missing_file_fails(self):
        with mock.patch.object(check_context_budget, "FILES", ("NOT_A_REAL_FILE.md",)):
            code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("MISSING", output)

    def test_over_cap_rule_file_fails(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_temp_repo(root, check_context_budget.RULE_FILE_BYTE_CAP + 250)
            with mock.patch.object(check_context_budget, "REPO", root):
                code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("FAIL", output)
        self.assertIn(".agents/rules/oversized.md", output)
        self.assertIn("250 over", output)
        self.assertIn(f"{check_context_budget.RULE_FILE_BYTE_CAP:,}-byte per-file cap", output)

    def test_rule_file_at_exact_cap_passes_and_one_byte_over_fails(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_temp_repo(root, check_context_budget.RULE_FILE_BYTE_CAP)
            with mock.patch.object(check_context_budget, "REPO", root):
                at_cap_code, _ = run_main()
            (root / check_context_budget.RULES_DIR / "oversized.md").write_bytes(
                b"a" * (check_context_budget.RULE_FILE_BYTE_CAP + 1)
            )
            with mock.patch.object(check_context_budget, "REPO", root):
                over_cap_code, over_output = run_main()
        self.assertEqual(at_cap_code, 0)
        self.assertEqual(over_cap_code, 1)
        self.assertIn("1 over", over_output)

    def test_missing_rules_dir_fails(self):
        with mock.patch.object(check_context_budget, "RULES_DIR", Path(".agents/no-such-rules")):
            code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("MISSING", output)

    def test_empty_rules_dir_fails(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            (root / check_context_budget.RULES_DIR).mkdir(parents=True)
            with mock.patch.object(check_context_budget, "REPO", root):
                code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("MISSING", output)

    def test_broken_symlink_rule_file_fails_with_clean_path(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_temp_repo(root, 10)
            rules_dir = root / check_context_budget.RULES_DIR
            (rules_dir / "dangling.md").symlink_to(rules_dir / "nonexistent.md")
            with mock.patch.object(check_context_budget, "REPO", root):
                code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("MISSING  .agents/rules/dangling.md -- expected readable rule file(s)", output)
        self.assertNotIn(str(root), output)

    def test_budget_above_rule_cap_fails(self):
        with mock.patch.object(
            check_context_budget, "BUDGET", check_context_budget.RULE_FILE_BYTE_CAP + 1
        ):
            code, output = run_main()
        self.assertEqual(code, 1)
        self.assertIn("FAIL: BUDGET", output)


if __name__ == "__main__":
    unittest.main()
