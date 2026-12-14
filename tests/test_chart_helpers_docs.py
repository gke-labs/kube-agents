"""The developer notes for charts/kube-agents/templates/_helpers.tpl live in
charts/kube-agents/docs/helpers.md, not in the template, so they don't count
against the 1 MiB limit on the Secret Helm stores each release in (#8800).
This keeps the two in step: every define has a section, every pointer in the
template resolves, the template carries no comment text but pointers, and the
notes stay out of the packaged chart."""

import re
import unittest
from pathlib import Path

CHART = Path(__file__).resolve().parents[1] / "charts" / "kube-agents"
HELPERS = CHART / "templates" / "_helpers.tpl"
DOCS = CHART / "docs" / "helpers.md"

DEFINE = re.compile(r'\{\{-?\s*define\s+"([^"]+)"')
COMMENT = re.compile(r"\{\{-?\s*/\*(.*?)\*/\s*-?\}\}", re.S)
POINTER = re.compile(r"^ doc: docs/helpers\.md#([a-z0-9_-]+) $")
HEADER = "Developer notes for the defines in this file are in"


def anchor(heading: str) -> str:
    """A heading's GitHub anchor."""
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


class HelpersNotesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.template = HELPERS.read_text()
        self.docs = DOCS.read_text()
        self.defines = DEFINE.findall(self.template)
        self.sections = re.findall(r"^## (.+)$", self.docs, re.M)

    def test_every_define_has_a_section_and_every_section_a_define(self) -> None:
        sections = [s for s in self.sections if s != "File header"]
        self.assertEqual(sorted(set(self.defines) - set(sections)), [],
                         "a define in _helpers.tpl has no section in docs/helpers.md: add one, "
                         "with its notes or 'No notes.'")
        self.assertEqual(sorted(set(sections) - set(self.defines)), [],
                         "docs/helpers.md has a section for a define _helpers.tpl no longer has")

    def test_every_pointer_resolves_to_a_section(self) -> None:
        anchors = {anchor(s) for s in self.sections}
        for body in COMMENT.findall(self.template):
            m = POINTER.match(body)
            if m:
                self.assertIn(m.group(1), anchors, f"the pointer #{m.group(1)} names no section")

    def test_the_template_carries_no_comment_text(self) -> None:
        for body in COMMENT.findall(self.template):
            if not body.strip() or POINTER.match(body) or HEADER in body:
                continue
            self.fail("a comment in _helpers.tpl carries text; the chart's stored release "
                      "counts every byte of it, so put the note in docs/helpers.md under its define "
                      f"and leave the comment empty: {body.strip()[:80]!r}")

    def test_the_notes_stay_out_of_the_packaged_chart(self) -> None:
        ignored = (CHART / ".helmignore").read_text().split()
        self.assertIn("docs/", ignored)

    def test_no_markdown_under_the_chart_reaches_the_package(self) -> None:
        # Helm stores every packaged file in each release record, so
        # documentation under the chart is left out of the package: the
        # README at its top, and the docs/ directory. A markdown file anywhere
        # else would be stored (and counted) silently.
        for path in sorted(CHART.rglob("*.md")):
            rel = path.relative_to(CHART).as_posix()
            self.assertTrue(rel == "README.md" or rel.startswith("docs/"),
                            f"{rel} would be packaged into every release record; move it under "
                            "charts/kube-agents/docs/ (left out by .helmignore) or out of the chart")


if __name__ == "__main__":
    unittest.main()
