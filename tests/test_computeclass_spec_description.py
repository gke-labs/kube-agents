"""Validates that gke-compute-classes permits spec.description (valid on GKE 1.33+).

`agents/platform/skills/gke-compute-classes/SKILL.md` and
`agents/platform/skills/gke-compute-classes/references/compute-class-crd-fields.md`
previously listed `spec.description` as a hallucinated field.
On GKE 1.33+, `description` is a valid top-level spec field on the ComputeClass CRD.

Overlay patch 0011 drops `spec.description` from the hallucinated field lists
and documents it under Top-Level Spec Fields. This test guards against an upstream
skill sync conflict reverting the fix.

Run:
  python3 -m unittest discover -s tests -p 'test_computeclass_spec_description.py' -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "agents/platform/skills/gke-compute-classes"
SKILL_MD = SKILL_DIR / "SKILL.md"
CRD_FIELDS_MD = SKILL_DIR / "references/compute-class-crd-fields.md"


class ComputeClassSpecDescriptionTest(unittest.TestCase):
    def test_skill_md_does_not_forbid_spec_description(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        strict_rule_idx = text.find("STRICT SCHEMA RULE:")
        self.assertNotEqual(strict_rule_idx, -1, "STRICT SCHEMA RULE not found in SKILL.md")
        # Extract the strict schema rule paragraph (up to the next bullet)
        rule_block = text[strict_rule_idx : text.find("*   **", strict_rule_idx + 1)]
        self.assertNotIn(
            "spec.description",
            rule_block,
            "SKILL.md STRICT SCHEMA RULE must not list spec.description as a hallucinated field",
        )
        self.assertIn("transparentHugepageEnabled", rule_block)
        self.assertIn("shutdownGracePeriodSeconds", rule_block)

    def test_crd_fields_md_does_not_list_spec_description_as_hallucination(self):
        text = CRD_FIELDS_MD.read_text(encoding="utf-8")
        hallucinations_idx = text.find("Field Hallucinations")
        self.assertNotEqual(
            hallucinations_idx, -1, "Field Hallucinations not found in compute-class-crd-fields.md"
        )
        section = text[hallucinations_idx : text.find("##", hallucinations_idx)]
        self.assertNotIn(
            "spec.description",
            section,
            "compute-class-crd-fields.md must not list spec.description under Field Hallucinations",
        )
        self.assertIn("transparentHugepageEnabled", section)
        self.assertIn("shutdownGracePeriodSeconds", section)

    def test_crd_fields_md_documents_description_in_top_level_spec_fields(self):
        text = CRD_FIELDS_MD.read_text(encoding="utf-8")
        top_level_idx = text.find("## Top-Level Spec Fields")
        self.assertNotEqual(
            top_level_idx, -1, "Top-Level Spec Fields not found in compute-class-crd-fields.md"
        )
        top_level_section = text[top_level_idx : text.find("## `nodePoolConfig`", top_level_idx)]
        self.assertIn(
            "`description`",
            top_level_section,
            "compute-class-crd-fields.md must document `description` under Top-Level Spec Fields",
        )


if __name__ == "__main__":
    unittest.main()
