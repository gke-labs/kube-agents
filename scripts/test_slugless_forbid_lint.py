"""The slug-less forbid rule of scripts/validate_bench_cases.py.

Under `scope: finding_ids` a ledger check reads finding ids,
`<check>.<cluster>.<namespace>.<object>`. A forbidden entry that does not open
with one of its audit's check slugs matches the object's findings under every
check: patch-declared-intent-no-finding forbade `._.cluster-seeded-c` and went
red every night once seeded-c carried a lasting master-behind (#3669). The rule
reads the first segment, not "a slug somewhere", because slugs are ordinary
words that can sit inside an object or namespace name.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import validate_bench_cases as validator  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CASE = "patch-declared-intent-no-finding"
CASE_FILE = REPO_ROOT / "bench" / "tasks" / CASE / "task.yaml"
AUDIT = "security-patch-orchestrator"
OTHER_AUDIT = "stockout-prevention"
TAIL = "._.cluster-seeded-c"
RULE_WORDS = "does not open with a check slug"


def _ledger_check(field: str, entry: str, audit: str = AUDIT, scope: str = validator.LEDGER_IDS_SCOPE) -> dict:
    return {"type": validator.LEDGER_CHECK_TYPE, "audit": audit, "scope": scope, field: [entry]}


def _spec(*checks: dict) -> dict:
    return {"verification_spec": [{"name": f"check-{i}", "check": check} for i, check in enumerate(checks)]}


def _flagged(check: dict) -> list[str]:
    return [found[3] for found in validator.slugless_forbids(_spec(check))]


class TheFirstSegmentIsRead(unittest.TestCase):
    def test_an_id_tail_with_no_slug_is_flagged(self):
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, TAIL)), [TAIL])

    def test_a_phrase_opening_with_the_slug_passes(self):
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, "no-notifications.")), [])

    def test_a_slug_inside_the_object_is_not_the_first_segment(self):
        """`master-behind` is a slug of this audit; here it sits in the object, so the entry still
        matches every check's finding on that object."""
        entry = "._.deployment-master-behind-reporter"
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, entry)), [entry])

    def test_a_slug_of_another_audit_is_flagged(self):
        entry = "single-zone-nodepool."
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, entry)), [entry])
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, entry, audit=OTHER_AUDIT)), [])

    def test_patterns_open_with_the_slug_after_flags_or_a_multiline_anchor(self):
        for entry in ("no-notifications\\.[^.\\n]*seeded-c\\.", "(?m)^no-notifications\\.", "(?i)no-notifications\\."):
            with self.subTest(entry=entry):
                self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [])

    def test_an_anchor_that_misses_ids_is_flagged(self):
        """The verifier searches the newline-joined ids without MULTILINE: a bare `^` reads only
        the first id, and a leading newline never reads the first."""
        for entry in ("^no-notifications\\.", "\\nno-notifications\\.", "(?i)^no-notifications\\."):
            with self.subTest(entry=entry):
                self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [entry])

    def test_a_top_level_branch_on_the_tail_is_flagged(self):
        """`slug\\.x|<tail>` matches the tail alone, master-behind's id included."""
        entry = "no-notifications\\.x|\\._\\.cluster-seeded-c"
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [entry])

    def test_alternation_inside_a_group_or_after_the_slug_passes(self):
        for entry in ("no-notifications\\.(?:a|b)", "no-notifications\\.[^|]*seeded-c\\.", "no-notifications\\.a|no-notifications\\.b"):
            with self.subTest(entry=entry):
                self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [])

    def test_patterns_are_read_as_re_reads_them(self):
        """Read by re's own parser: every path opens with a slug and a required `.`; `^` per branch
        under a leading `(?m)`; groups, scoped and verbose flags, repeats and classes as re reads them."""
        accepted = (
            "(?m)^no-notifications\\.a|^no-notifications\\.b",
            "(?i)(?m)^no-notifications\\.",
            "(?m)^(no-notifications\\.a|no-notifications\\.b)",
            "no-notifications\\.[^]|a]",
            "(no-notifications\\.a|no-notifications\\.b)(?:\\n|$)",
            "(no-notifications\\.|master-behind\\.)[^.\\n]*seeded-c\\.",
            "(?i:no-notifications\\.x)",
            "(?x) no-notifications\\.a | no-notifications\\.b",
            "(no-notifications\\.a)(b)",
            "(?m:^no-notifications\\.)",
        )
        refused = (
            "no-notifications\\.[^](]|\\._\\.cluster-seeded-c",
            "no-notifications\\.(?#()|\\._\\.cluster-seeded-c",
            "(?x)no-notifications\\. # (\n| \\._\\.cluster-seeded-c",
            "no-notifications\\.?",
            "no-notifications\\.*",
            "no-notifications\\.{0}",
            "no-notifications.",
            "(?m)(?-m:^no-notifications\\.)",
        )
        for entry in accepted:
            with self.subTest(accepted=entry):
                self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [])
        for entry in refused:
            with self.subTest(refused=entry):
                self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [entry])

    def test_a_pattern_on_the_tail_is_flagged(self):
        entry = "\\._\\.cluster-seeded-c\\b"
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PATTERN_FIELD, entry)), [entry])

    def test_required_entries_and_other_scopes_are_not_read(self):
        self.assertEqual(_flagged(_ledger_check("required_phrases", TAIL)), [])
        self.assertEqual(_flagged(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, TAIL, scope="body")), [])

    def test_a_check_inside_a_compound_is_read(self):
        compound = {"type": "all", "checks": [_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, TAIL)]}
        self.assertEqual(_flagged(compound), [TAIL])


class ANegatedRequireIsAForbid(unittest.TestCase):
    """`none` over a check that requires the tail fails when the tail is present, which is the
    #3669 forbid written as a negated require."""

    def _none(self, *checks: dict) -> dict:
        return {"type": "none", "checks": list(checks)}

    def test_the_tail_required_under_none_is_flagged(self):
        found = validator.slugless_forbids(_spec(self._none(_ledger_check("required_phrases", TAIL))))
        self.assertEqual([(f[2], f[3]) for f in found], [("required_phrases" + validator.NEGATED_SUFFIX, TAIL)])

    def test_any_of_and_patterns_under_none_are_read(self):
        self.assertEqual(_flagged(self._none(_ledger_check("any_of_phrases", TAIL))), [TAIL])
        entry = "\\._\\.cluster-seeded-c"
        self.assertEqual(_flagged(self._none(_ledger_check("required_patterns", entry))), [entry])

    def test_a_slug_required_under_none_passes(self):
        self.assertEqual(_flagged(self._none(_ledger_check("required_phrases", "no-notifications."))), [])

    def test_two_nones_cancel_and_a_forbid_under_none_is_a_require(self):
        self.assertEqual(_flagged(self._none(self._none(_ledger_check("required_phrases", TAIL)))), [])
        self.assertEqual(_flagged(self._none(_ledger_check(validator.FORBIDDEN_PHRASE_FIELD, TAIL))), [])


class TheCaseFileIsRejected(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / CASE / "task.yaml"
        self.path.parent.mkdir()
        spec = yaml.safe_load(CASE_FILE.read_text())
        (first,) = [entry for entry in spec["verification_spec"] if entry["name"] == "the-posture-is-not-a-finding"]
        first["check"] = _ledger_check(validator.FORBIDDEN_PHRASE_FIELD, TAIL)
        self.path.write_text(yaml.safe_dump(spec))

    def _rule_problems(self) -> list[str]:
        return [p for p in validator.validate_case(CASE, self.path, registered=None) if RULE_WORDS in p]

    def test_the_forbid_that_went_red_for_six_weeks_is_rejected_naming_the_check_and_entry(self):
        (problem,) = self._rule_problems()
        self.assertIn("check 'the-posture-is-not-a-finding'", problem)
        self.assertIn(repr(TAIL), problem)
        self.assertIn(AUDIT, problem)

    def test_a_listed_entry_passes(self):
        with mock.patch.dict(validator.SLUGLESS_FORBID_OK, {(CASE, TAIL): "test"}):
            self.assertEqual(self._rule_problems(), [])

    def test_the_case_on_this_branch_passes(self):
        self.assertEqual([p for p in validator.validate_case(CASE, CASE_FILE, registered=None) if RULE_WORDS in p], [])


class TheExceptionsStayCurrent(unittest.TestCase):
    def test_every_listed_entry_is_a_slugless_forbid_of_its_case(self):
        stale = [entry for entry in validator.stale_allowlist_entries() if entry.startswith("SLUGLESS_FORBID_OK")]
        self.assertEqual(stale, [])

    def test_an_entry_the_case_no_longer_carries_is_stale(self):
        with mock.patch.dict(validator.SLUGLESS_FORBID_OK, {(CASE, TAIL): "test"}):
            stale = [entry for entry in validator.stale_allowlist_entries() if entry.startswith("SLUGLESS_FORBID_OK")]
        self.assertEqual(len(stale), 1)
        self.assertIn(repr(TAIL), stale[0])

    def test_every_reason_is_written(self):
        self.assertTrue(all(reason.strip() for reason in validator.SLUGLESS_FORBID_OK.values()))


if __name__ == "__main__":
    unittest.main()
