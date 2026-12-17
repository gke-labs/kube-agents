"""Tests for scripts/skill_listing_report.py: what each skill listing puts in front of the model."""

from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import skill_listing_report as slr  # noqa: E402


def _skill(tree: pathlib.Path, name: str, description: str) -> pathlib.Path:
    skill_md = tree / name / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    quoted = json.dumps(description, ensure_ascii=False)
    skill_md.write_text(f"---\nname: {name}\ndescription: {quoted}\n---\n\nBody.\n", encoding="utf-8")
    return skill_md


class SkillListingReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_block_is_the_one_adk_renders(self):
        # The expected text is what SkillsToXML in google.golang.org/adk/v2 v2.8.0 printed
        # for these two skills: Go's entities for the quote marks, not Python's.
        block = slr.available_skills([("a-skill", 'Use for <b> & "x".'), ("b", "Don't.")])
        self.assertEqual(
            block,
            "<available_skills>\n"
            "<skill>\n<name>\na-skill\n</name>\n<description>\nUse for &lt;b&gt; &amp; &#34;x&#34;.\n</description>\n</skill>\n"
            "<skill>\n<name>\nb\n</name>\n<description>\nDon&#39;t.\n</description>\n</skill>\n"
            "</available_skills>",
        )

    def test_a_listing_counts_its_skills_and_sorts_them_longest_first(self):
        tree = self.root / "skills"
        _skill(tree, "short", "Use for pods.")
        _skill(tree, "long", " ".join(["word"] * 71))
        _skill(tree, "mid", "Don't use for nodes; use short.")
        listing = slr.measure("skills", [tree], repo=self.root)
        block = slr.available_skills(
            [("long", " ".join(["word"] * 71)), ("mid", "Don't use for nodes; use short."), ("short", "Use for pods.")]
        )
        self.assertEqual([row["skill"] for row in listing["rows"]], ["long", "mid", "short"])
        self.assertEqual(listing["skills"], 3)
        self.assertEqual(listing["description_chars"], 354 + 31 + 13)
        self.assertEqual(listing["available_skills_chars"], len(block))
        self.assertEqual(listing["estimated_tokens"], round(len(block) / 4))
        self.assertEqual(listing["over_word_target"], 1)
        self.assertEqual((listing["use_when"], listing["dont_use"], listing["names_sibling"]), (1, 1, 1))
        self.assertEqual(listing["rows"][1], {
            "skill": "mid",
            "tree": "skills",
            "description_chars": 31,
            "words": 6,
            "use_when": False,
            "dont_use": True,
            "names_sibling": True,
        })

    def test_only_top_level_directories_holding_skill_md_are_listed(self):
        tree = self.root / "skills"
        _skill(tree, "top", "Top.")
        _skill(tree / "category", "nested", "Nested.")
        (tree / "notes").mkdir()
        (tree / "notes" / "README.md").write_text("Notes.", encoding="utf-8")
        (tree / "loose.md").write_text("Loose.", encoding="utf-8")
        self.assertEqual([directory.name for directory in slr.listed_skills(tree)], ["top"])

    def test_the_a2a_overlay_joins_the_platform_listing(self):
        _skill(self.root / "agents/platform/skills", "fleet-audit", "Platform.")
        _skill(self.root / "agents/platform/skills", "shared", "Old text.")
        _skill(self.root / "a2a/persona/platform/skills", "shared", "New text.")
        _skill(self.root / "agents/cluster/skills", "pod-crashloop-oom", "Cluster.")
        listings = slr.shipped_listings(self.root)
        self.assertEqual(
            [name for name, _ in listings],
            ["agents/cluster/skills", "agents/platform/skills + a2a/persona/platform/skills"],
        )
        platform = slr.measure(*listings[1], repo=self.root)
        self.assertEqual(platform["skills"], 2)
        shared = next(row for row in platform["rows"] if row["skill"] == "shared")
        self.assertEqual((shared["tree"], shared["description_chars"]), ("a2a/persona/platform/skills", 9))

    def test_the_overlay_is_its_own_listing_without_a_platform_tree(self):
        _skill(self.root / "a2a/persona/platform/skills", "a2a-topics", "Bus.")
        self.assertEqual([name for name, _ in slr.shipped_listings(self.root)], ["a2a/persona/platform/skills"])

    def test_the_routing_signals(self):
        cases = {
            "Use when a pod is Pending.": (True, False),
            "Use whenever a cluster is named.": (True, False),
            "Use for CrashLoopBackOff.": (True, False),
            "use this skill when asked.": (True, False),
            "Don't use for upgrades.": (False, True),
            "Don’t use for upgrades.": (False, True),
            "Do not use for upgrades.": (False, True),
            "Not for fleet questions.": (False, True),
            "Reuse format strings when they cannot form one.": (False, False),
            "Use for pods. Don't use for nodes.": (True, True),
        }
        for description, (use_when, dont_use) in cases.items():
            with self.subTest(description=description):
                self.assertEqual(slr.USE_WHEN_RE.search(description) is not None, use_when)
                self.assertEqual(slr.DONT_USE_RE.search(description) is not None, dont_use)

    def test_a_sibling_counts_only_by_its_whole_name(self):
        names = {"fleet-audit", "gke-upgrades"}
        self.assertTrue(slr.names_another("fleet-audit", "Not for upgrades; use gke-upgrades.", names))
        self.assertFalse(slr.names_another("gke-upgrades", "Past runs are in fleet-audit-reports.", names))
        self.assertFalse(slr.names_another("fleet-audit", "fleet-audit publishes the findings.", names))

    def test_a_folded_description_is_measured_as_yaml_reads_it(self):
        skill_md = self.root / "skills" / "folded" / "SKILL.md"
        skill_md.parent.mkdir(parents=True)
        skill_md.write_text(
            "---\nname: folded\ndescription: >-\n  Finds why a pod\n  stays Pending.\n---\n\nBody.\n", encoding="utf-8"
        )
        self.assertEqual(slr.description_of(skill_md), "Finds why a pod stays Pending.")

    def test_a_skill_without_a_description_stops_the_report(self):
        skill_md = self.root / "skills" / "bare" / "SKILL.md"
        skill_md.parent.mkdir(parents=True)
        skill_md.write_text("---\nname: bare\n---\n\nBody.\n", encoding="utf-8")
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            code = slr.main([str(self.root / "skills")])
        self.assertEqual(code, 1)
        self.assertIn("no description", err.getvalue())
        self.assertEqual(out.getvalue(), "")

    def test_a_tree_that_is_not_a_directory_is_refused(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            slr.main([str(self.root / "missing")])

    def test_a_listing_with_no_skill_has_no_block(self):
        tree = self.root / "skills"
        tree.mkdir()
        listing = slr.measure("skills", [tree], repo=self.root)
        self.assertEqual((listing["skills"], listing["available_skills_chars"], listing["estimated_tokens"]), (0, 0, 0))

    def test_a_named_tree_with_no_skill_is_refused(self):
        _skill(self.root / "agents/platform/skills", "fleet-audit", "Platform.")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            slr.main([str(self.root / "agents/platform")])
        self.assertIn("no skill directory", err.getvalue())

    def test_json_and_text_output(self):
        tree = self.root / "skills"
        _skill(tree, "pod-crashloop-oom", "Use for CrashLoopBackOff.")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(slr.main(["--json", str(tree)]), 0)
        (listing,) = json.loads(out.getvalue())
        self.assertEqual((listing["listing"], listing["skills"]), (str(tree), 1))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(slr.main([str(tree)]), 0)
        lines = out.getvalue().splitlines()
        self.assertIn(f"## {tree}", lines)
        self.assertIn("pod-crashloop-oom\t25\t3\tyes\tno\tno", lines)

    def test_every_shipped_listing_is_measured(self):
        listings = slr.shipped_listings()
        names = [name for name, _ in listings]
        self.assertIn("agents/platform/skills + a2a/persona/platform/skills", names)
        self.assertNotIn("a2a/persona/platform/skills", names)
        for name, trees in listings:
            with self.subTest(listing=name):
                self.assertGreater(slr.measure(name, trees)["skills"], 0)


if __name__ == "__main__":
    unittest.main()
