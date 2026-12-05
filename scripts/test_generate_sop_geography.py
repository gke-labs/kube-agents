"""The SOP line-number generator: only the pins move, and they move to the truth.

``generate_sop_geography.py`` rewrites two numbers inside each governance cron
prompt of a hand-maintained JSON file. These cases hold it to the properties
that make that safe: the section is measured the way the geography test
measures it (a ``###`` inside a fence is not a heading, and a fence is what
CommonMark and the fleet-audit harness's ``strip_fenced_blocks`` call one), a
prompt that pins nothing is left alone, nothing outside the digits changes, an
SOP the prompt cannot cite, or names beside a second governance file, is
refused rather than guessed at, a pinned prompt in a shape the line rule does
not reach is refused rather than reported current, and the committed tree is
already current. A prompt may hold a placeholder for each pin: the rewrite
leaves it, ``--fill`` writes the numbers into a copy of the roster, a
placeholder that the fill does not replace or that has another spelling is
refused, and the image build runs the fill after its last copy of the roster.

Run:
  python3 -m unittest discover -s scripts -p 'test_generate_sop_geography.py' -v
"""

from __future__ import annotations

import contextlib
import difflib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

import generate_sop_geography as gen

SOP_NAME = "sample_sop.md"

# A section 2 that opens on line 8 and runs to line 13: the fenced ``### 2.``
# on line 4 is a shell comment and must not count, and the ``### 3.`` on line
# 14 closes it.
SOP = "\n".join(
    [
        "# SOP: Sample",  # 1
        "",  # 2
        "```bash",  # 3
        "### 2. not a heading",  # 4
        "```",  # 5
        "### 1. Enumerate",  # 6
        "text",  # 7
        "### 2. Checks",  # 8
        "",  # 9
        "#### 2.1 A (`a`)",  # 10
        "",  # 11
        "#### 2.2 B (`b`)",  # 12
        "",  # 13
        "### 3. Emit",  # 14
        "done",  # 15
    ]
)
SOP_LINES = 15

ROSTER = """{
  "jobs": [
    {
      "id": "sample-audit",
      "prompt": "Read the SOP at 'governance/sample_sop.md' — all 999 lines of it. Its two checks are section 2, lines 1-2, so read on.",
      "skills": ["fleet-audit"],
      "enabled": true
    },
    {
      "id": "no-pins",
      "prompt": "Read 'governance/sample_sop.md' and do what it says.",
      "skills": [],
      "enabled": false
    }
  ]
}
"""

# The prompts of the committed roster that hold placeholders in place of their numbers.
PLACEHOLDER_JOBS = ("stockout-prevention",)
# The Dockerfile line that copies the roster into the image, and the step that fills it.
ROSTER_COPY = "agents/platform/cron/ /opt/platform-template/cron/"
FILL_STEP = "generate_sop_geography.py --fill"

# The same roster with a placeholder in place of each pin of `sample-audit`.
HELD_ROSTER = ROSTER.replace("all 999 lines of it", "all {sop-line-count} lines of it").replace(
    "section 2, lines 1-2", "section 2, lines {section-line-range}"
)


class RewriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sop_dir = Path(self.tmp.name)
        (self.sop_dir / SOP_NAME).write_text(SOP, encoding="utf-8")

    def test_a_fenced_heading_is_not_a_section(self):
        self.assertEqual((8, 13), gen.section_span(SOP.splitlines(), "2"))

    def test_the_last_section_runs_to_the_end_of_the_file(self):
        self.assertEqual((14, SOP_LINES), gen.section_span(SOP.splitlines(), "3"))

    def outside(self, text):
        return [n for n, _ in gen.outside_fences(text.split("\n"))]

    def test_a_shorter_run_inside_a_longer_fence_does_not_close_it(self):
        # The shape `governance/inventory.md` uses: a ```` block wrapping a
        # ``` one. A toggle on ``` closes at the inner fence, counts the
        # heading on line 3 as a section start, and mis-measures every span
        # after it while `--check` prints ok.
        self.assertEqual([6], self.outside("````\n```\n### 9. inner\n```\n````\n### 1. real"))

    def test_a_tilde_fence_is_a_fence(self):
        self.assertEqual([4], self.outside("~~~\n### 9. inner\n~~~\n### 1. real"))

    def test_a_four_space_indented_run_does_not_close_a_block(self):
        self.assertEqual([5], self.outside("```\n    ```\n### 9. inner\n```\n### 1. real"))

    def test_a_four_space_indented_run_does_not_open_a_block(self):
        self.assertEqual([1, 2], self.outside("    ```\n### 1. real"))

    def test_three_spaces_of_indent_is_still_a_fence(self):
        self.assertEqual([4], self.outside("   ```\n### 9. inner\n   ```\n### 1. real"))

    def test_a_backtick_fence_is_not_closed_by_tildes(self):
        self.assertEqual([5], self.outside("```\n~~~\n### 9. inner\n```\n### 1. real"))

    def test_an_unterminated_fence_runs_to_the_end(self):
        self.assertEqual([1], self.outside("### 1. real\n```\n### 9. inner\n"))

    def test_the_fence_grammar_is_the_harness_grammar(self):
        # The geography test reads its fences through the fleet-audit
        # harness's `strip_fenced_blocks`; this script cannot import it, so
        # hold the copy to the original on every shape above at once.
        harness = Path(__file__).resolve().parents[1] / "agents/platform/skills/fleet-audit/scripts"
        sys.path.insert(0, str(harness))
        try:
            import audit_report
        finally:
            sys.path.remove(str(harness))
        text = "\n".join(
            [
                "### 1. a",
                "````",
                "```",
                "### 9. b",
                "```",
                "````",
                "~~~",
                "### 9. c",
                "~~~",
                "```",
                "    ```",
                "### 9. d",
                "```",
                "    ```",
                "### 2. e",
                "   ```",
                "### 9. f",
                "   ```",
                "```",
                "~~~",
                "### 9. g",
                "```",
                "### 3. h",
                "```",
                "### 9. i",
            ]
        )
        stripped = audit_report.strip_fenced_blocks(text).split("\n")
        expected = [n for n, line in enumerate(stripped, start=1) if line]
        self.assertEqual(expected, self.outside(text))
        self.assertEqual([1, 14, 15, 23], expected)

    def test_only_the_digits_change(self):
        new = gen.rewrite_roster(ROSTER, self.sop_dir)
        self.assertIn(f"all {SOP_LINES} lines of it", new)
        self.assertIn("are section 2, lines 8-13", new)
        # Strip every digit from both and the two texts are the same bytes:
        # nothing moved but the numbers, and only inside the prompt.
        self.assertEqual(re.sub(r"\d", "", ROSTER), re.sub(r"\d", "", new))
        changed = [
            line
            for line in difflib.unified_diff(ROSTER.splitlines(), new.splitlines(), n=0)
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        ]
        self.assertEqual(2, len(changed), changed)
        self.assertTrue(all('"prompt"' in line for line in changed), changed)

    def test_a_prompt_without_pins_is_left_alone(self):
        new = gen.rewrite_roster(ROSTER, self.sop_dir)
        self.assertIn("Read 'governance/sample_sop.md' and do what it says.", new)
        self.assertEqual(["sample-audit"], gen.stale_prompts(ROSTER, new))

    def test_a_current_roster_is_a_no_op(self):
        once = gen.rewrite_roster(ROSTER, self.sop_dir)
        self.assertEqual(once, gen.rewrite_roster(once, self.sop_dir))
        self.assertEqual([], gen.stale_prompts(once, once))

    def test_a_section_the_sop_lacks_is_refused(self):
        roster = ROSTER.replace("section 2, lines 1-2", "section 7, lines 1-2")
        with self.assertRaisesRegex(ValueError, "0 sections headed '### 7. '"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_duplicated_section_is_refused(self):
        (self.sop_dir / SOP_NAME).write_text(SOP + "\n### 2. Again\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "2 sections headed '### 2. '"):
            gen.rewrite_roster(ROSTER, self.sop_dir)

    def test_a_prompt_with_only_a_length_pin_is_refused(self):
        roster = ROSTER.replace(" Its two checks are section 2, lines 1-2, so read on.", "")
        with self.assertRaisesRegex(ValueError, "no checks-section span"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_prompt_with_only_a_span_pin_is_refused(self):
        roster = ROSTER.replace(" — all 999 lines of it.", ".")
        with self.assertRaisesRegex(ValueError, "no length"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_pinned_prompt_that_names_no_sop_is_refused(self):
        roster = ROSTER.replace("'governance/sample_sop.md'", "the SOP")
        with self.assertRaisesRegex(ValueError, "does not name"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_prompt_naming_two_governance_files_is_refused(self):
        # The pins describe one file. Measuring the first one mentioned would
        # write inventory.md's numbers over the SOP's, and the geography test
        # (which only asks that the SOP's name appear) would then fail a
        # roster `--check` had just called current.
        (self.sop_dir / "inventory.md").write_text("# Inventory\n### 2. Other\n", encoding="utf-8")
        roster = ROSTER.replace(
            "Read the SOP at 'governance/sample_sop.md'",
            "Cross-check 'governance/inventory.md', then read the SOP at 'governance/sample_sop.md'",
        )
        with self.assertRaisesRegex(ValueError, r"names 2 governance files \(inventory\.md, sample_sop\.md\)"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_the_same_sop_named_twice_is_one_file(self):
        roster = ROSTER.replace("so read on.", "so read on, and cite 'governance/sample_sop.md' in the report.")
        self.assertIn("are section 2, lines 8-13", gen.rewrite_roster(roster, self.sop_dir))

    def test_a_hyphenated_sop_name_is_measured(self):
        (self.sop_dir / "sample-sop.md").write_text(SOP, encoding="utf-8")
        roster = ROSTER.replace("sample_sop.md", "sample-sop.md")
        self.assertIn(f"all {SOP_LINES} lines of it", gen.rewrite_roster(roster, self.sop_dir))

    def test_a_missing_sop_is_refused(self):
        roster = ROSTER.replace("sample_sop.md", "gone_sop.md")
        with self.assertRaisesRegex(ValueError, "gone_sop.md"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_pinned_job_written_on_one_line_is_refused(self):
        # Valid JSON, the same jobs, but the prompt key no longer opens its
        # line: the line rule never reaches the pin, so the roster is refused
        # rather than reported current.
        roster = ROSTER.replace('"id": "sample-audit",\n      "prompt"', '"id": "sample-audit", "prompt"')
        self.assertNotEqual(ROSTER, roster)
        with self.assertRaisesRegex(ValueError, r"1 prompt\(s\) pin an SOP but 0 open a line"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_a_pinned_prompt_with_a_spaced_colon_is_refused(self):
        roster = ROSTER.replace('"prompt": "Read the SOP', '"prompt" : "Read the SOP')
        self.assertNotEqual(ROSTER, roster)
        with self.assertRaisesRegex(ValueError, r"1 prompt\(s\) pin an SOP but 0 open a line"):
            gen.rewrite_roster(roster, self.sop_dir)

    def test_an_unpinned_prompt_in_another_shape_is_not_counted(self):
        # The count is of pinned prompts only: a prompt with nothing to
        # regenerate may sit wherever its author put it.
        roster = ROSTER.replace('"id": "no-pins",\n      "prompt"', '"id": "no-pins", "prompt"')
        self.assertNotEqual(ROSTER, roster)
        self.assertIn("are section 2, lines 8-13", gen.rewrite_roster(roster, self.sop_dir))


class PlaceholderTest(unittest.TestCase):
    """A prompt may hold a placeholder for each pin; only ``--fill`` writes the numbers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sop_dir = Path(self.tmp.name)
        (self.sop_dir / SOP_NAME).write_text(SOP, encoding="utf-8")

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = gen.main(list(argv))
        return code, out.getvalue()

    def test_the_rewrite_leaves_placeholders_as_they_are(self):
        self.assertEqual(HELD_ROSTER, gen.rewrite_roster(HELD_ROSTER, self.sop_dir))

    def test_the_fill_writes_what_the_rewrite_writes_over_numbers(self):
        filled = gen.rewrite_roster(HELD_ROSTER, self.sop_dir, fill=True)
        self.assertEqual(gen.rewrite_roster(ROSTER, self.sop_dir), filled)
        self.assertIn(f"all {SOP_LINES} lines of it", filled)
        self.assertIn("are section 2, lines 8-13", filled)

    def test_the_fill_does_not_read_a_pin_that_is_a_number(self):
        # The image build fills; it does not correct. A stale number stays for
        # `--check` to report, and an SOP that is not there is not an error.
        self.assertEqual(ROSTER, gen.rewrite_roster(ROSTER, self.sop_dir / "absent", fill=True))

    def test_one_number_and_one_placeholder_is_refused(self):
        half = [
            ROSTER.replace("all 999 lines of it", "all {sop-line-count} lines of it"),
            ROSTER.replace("section 2, lines 1-2", "section 2, lines {section-line-range}"),
        ]
        for roster in half:
            for fill in (False, True):
                with self.subTest(roster=roster[70:130], fill=fill):
                    with self.assertRaisesRegex(ValueError, "one pin as a number"):
                        gen.rewrite_roster(roster, self.sop_dir, fill=fill)

    def test_a_placeholder_that_the_fill_does_not_reach_is_refused(self):
        # A placeholder in a sentence of another shape, or in another field,
        # would reach the agent as text. Both modes refuse it, so `--check`
        # fails before an image build does.
        cases = [
            HELD_ROSTER.replace("and do what it says", "and read {sop-line-count} lines"),
            HELD_ROSTER.replace('"skills": []', '"skills": ["{section-line-range}"]'),
        ]
        for roster in cases:
            self.assertNotEqual(HELD_ROSTER, roster)
            for fill in (False, True):
                with self.subTest(fill=fill):
                    with self.assertRaisesRegex(ValueError, r"1 placeholder\(s\) are in a place"):
                        gen.rewrite_roster(roster, self.sop_dir, fill=fill)

    def test_a_placeholder_prompt_is_measured_without_the_fill(self):
        (self.sop_dir / SOP_NAME).unlink()
        with self.assertRaisesRegex(ValueError, "which is not in"):
            gen.rewrite_roster(HELD_ROSTER, self.sop_dir)

    def test_fill_rewrites_the_roster_it_is_given(self):
        roster = self.sop_dir / "jobs.json"
        roster.write_text(HELD_ROSTER, encoding="utf-8")
        code, out = self.main("--fill", "--roster", str(roster), "--sop-dir", str(self.sop_dir))
        self.assertEqual(0, code, out)
        self.assertIn("filled", out)
        self.assertEqual(gen.rewrite_roster(ROSTER, self.sop_dir), roster.read_text(encoding="utf-8"))

    def test_fill_exits_1_and_writes_nothing_when_a_placeholder_would_stay(self):
        text = HELD_ROSTER.replace("and do what it says", "and read {sop-line-count} lines")
        roster = self.sop_dir / "jobs.json"
        roster.write_text(text, encoding="utf-8")
        code, out = self.main("--fill", "--roster", str(roster), "--sop-dir", str(self.sop_dir))
        self.assertEqual(1, code, out)
        self.assertIn("placeholder(s) are in a place", out)
        self.assertEqual(text, roster.read_text(encoding="utf-8"))

    def test_check_does_not_report_a_placeholder_as_stale(self):
        roster = self.sop_dir / "jobs.json"
        roster.write_text(HELD_ROSTER, encoding="utf-8")
        code, out = self.main("--check", "--roster", str(roster), "--sop-dir", str(self.sop_dir))
        self.assertEqual(0, code, out)
        self.assertEqual(HELD_ROSTER, roster.read_text(encoding="utf-8"))

    def test_check_and_fill_do_not_go_together(self):
        with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stderr(io.StringIO()):
            gen.main(["--check", "--fill"])
        self.assertEqual(2, stopped.exception.code)

    def test_fill_needs_a_roster(self):
        # With no --roster the fill would write the numbers into the committed
        # roster, and every later check would pass over them.
        committed = gen.ROSTER.read_text(encoding="utf-8")
        with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stderr(io.StringIO()):
            gen.main(["--fill"])
        self.assertEqual(2, stopped.exception.code)
        self.assertEqual(committed, gen.ROSTER.read_text(encoding="utf-8"))

    def test_a_placeholder_with_another_spelling_is_refused(self):
        # Neither pattern takes it for a pin, so the line would count as one
        # that pins nothing, and the braces would reach the agent as text.
        cases = [
            HELD_ROSTER.replace("{sop-line-count}", "{sop-lines-count}").replace(
                "{section-line-range}", "{section-lines-range}"
            ),
            HELD_ROSTER.replace("{sop-line-count}", "{SOP-LINE-COUNT}").replace(
                "{section-line-range}", "{SECTION-LINE-RANGE}"
            ),
            ROSTER.replace("and do what it says", "and read all {lines} of it"),
        ]
        for roster in cases:
            for fill in (False, True):
                with self.subTest(roster=roster[70:150], fill=fill):
                    with self.assertRaisesRegex(ValueError, "after the fill"):
                        gen.rewrite_roster(roster, self.sop_dir, fill=fill)


class CommittedTreeTest(unittest.TestCase):
    def test_the_committed_roster_is_current(self):
        """An SOP edit without `make docs-generate` fails here, not at 06:20."""
        text = gen.ROSTER.read_text(encoding="utf-8")
        self.assertEqual([], gen.stale_prompts(text, gen.rewrite_roster(text)))

    def test_every_pinned_prompt_names_an_sop_in_the_governance_directory(self):
        text = gen.ROSTER.read_text(encoding="utf-8")
        pinned = [line for line in text.split("\n") if gen.TOTAL_RE.search(line)]
        self.assertTrue(pinned, "no prompt pins an SOP; this test guards nothing")
        for line in pinned:
            ref = gen.SOP_REF_RE.search(line)
            self.assertIsNotNone(ref, line)
            self.assertTrue((gen.SOP_DIR / ref.group(1)).is_file(), ref.group(1))

    def test_the_fill_of_the_committed_roster_states_each_pin_as_a_number(self):
        """What the image build ships: no prompt gives the agent a placeholder."""
        filled = gen.rewrite_roster(gen.ROSTER.read_text(encoding="utf-8"), fill=True)
        self.assertIsNone(gen.PLACEHOLDER_RE.search(filled))
        self.assertEqual([], gen.stale_prompts(filled, gen.rewrite_roster(filled)))

    def test_the_prompts_with_placeholders_are_the_named_ones(self):
        """Numbers in one of these prompts bring back the merge conflict that the placeholders remove.

        The generator and the geography test accept numbers in every prompt, so
        a rebase that keeps the numbers of its own side passes each other check.
        """
        jobs = json.loads(gen.ROSTER.read_text(encoding="utf-8"))["jobs"]
        held = sorted(job["id"] for job in jobs if gen.PLACEHOLDER_RE.search(job.get("prompt", "")))
        self.assertEqual(sorted(PLACEHOLDER_JOBS), held)

    def test_the_image_build_fills_the_roster_after_its_last_copy(self):
        """The image is the one place that writes the numbers; a build without the fill ships the placeholders.

        The fill comes after the last COPY of the roster, and a later step of
        the build looks for both placeholders in the roster that the image
        ships, so the build stops if an edit removes the fill.
        """
        dockerfile = (gen.REPO / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
        last_copy = dockerfile.rindex(ROSTER_COPY)
        fill = dockerfile.index(FILL_STEP)
        self.assertLess(last_copy, fill)
        for placeholder in (gen.TOTAL_PLACEHOLDER, gen.SPAN_PLACEHOLDER):
            self.assertIn(f"-e '{placeholder}'", dockerfile[fill:])


if __name__ == "__main__":
    unittest.main()
