"""Tests for bench-case-check's shortened-phrase pass (validate_bench_cases.shortened_phrase_misses).

A stored finding id is capped at 100 characters and shortened longest-segment-first.
The pass derives each fixture finding's id as the audit would, for the longest pool
cluster id, and reports a phrase that matches an id only before the shortening.
"""

from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import validate_bench_cases as validator  # noqa: E402

FLEET_VARIABLES = validator.REPO_ROOT / "bench" / "tf" / "fleet" / "variables.tf"
# A shipped stored-report case, rewritten in a temporary copy to plant a cut phrase.
CASE = "fleet-audit-scheduled-obtainability-run-files-the-finding"
CASE_FILE = validator.REPO_ROOT / "bench" / "tasks" / CASE / "task.yaml"
RULE_WORDS = "so the entry never matches a stored report"
CUT = "poddisruptionbudget-pinned-batch-runner"


def _case(check: dict, fixtures: tuple[str, ...] = ("readiness-drain-blocked",)) -> dict:
    return {
        "fixtures": list(fixtures),
        "verification_spec": [{"name": "the-report", "role": "objective", "check": check}],
    }


def _shadow(**fields) -> dict:
    return {
        "type": "shadow_report_stored",
        "audit": "obtainability-audit",
        "stream": "obtainability-audit-canary",
        "required_finding_phrases": ["blocking-pdb."],
        **fields,
    }


class ShortenedPhraseMisses(unittest.TestCase):
    def test_a_phrase_the_shortening_cuts_is_reported(self):
        """The obtainability canary's first phrase: the budget's whole name, which its stored id loses."""
        spec = _case(_shadow(required_finding_phrases=["blocking-pdb.", "poddisruptionbudget-pinned-batch-runner"]))
        misses = validator.shortened_phrase_misses(spec)
        self.assertEqual(len(misses), 1)
        entry, field, text, derived, stored = misses[0]
        self.assertEqual((entry, field, text), ("the-report", "required_finding_phrases", "poddisruptionbudget-pinned-batch-runner"))
        self.assertIn("poddisruptionbudget-pinned-batch-runner", derived)
        self.assertNotIn("poddisruptionbudget-pinned-batch-runner", stored)
        self.assertLessEqual(len(stored), 100)

    def test_a_phrase_the_shortened_id_keeps_passes(self):
        spec = _case(_shadow(required_finding_phrases=["blocking-pdb.", "seeded-upgrade.poddisruptionbudget-pinned"]))
        self.assertEqual(validator.shortened_phrase_misses(spec), [])

    def test_a_forbidden_phrase_is_held_too(self):
        """A cut forbidden phrase is the silent case: it never fires."""
        spec = _case(_shadow(forbidden_finding_phrases=["poddisruptionbudget-pinned-batch-runner"]))
        self.assertEqual([m[1] for m in validator.shortened_phrase_misses(spec)], ["forbidden_finding_phrases"])

    def test_a_fragment_set_must_survive_in_one_stored_id(self):
        cut = _case({"type": "audit_report_stored", "audit": "obtainability-audit", "finding": {"id_contains": ["blocking-pdb.", "pinned-batch-runner"]}})
        self.assertEqual([m[1:3] for m in validator.shortened_phrase_misses(cut)], [("finding.id_contains", "blocking-pdb. + pinned-batch-runner")])
        kept = _case({"type": "audit_report_stored", "audit": "obtainability-audit", "finding": {"id_contains": ["blocking-pdb.", "pinned-batch"]}})
        self.assertEqual(validator.shortened_phrase_misses(kept), [])

    def test_a_phrase_no_fixture_id_holds_is_out_of_reach(self):
        """A stack's plant, or any object no fixture probes: nothing to derive, so nothing reported."""
        spec = _case(_shadow(required_finding_phrases=["blocking-pdb.", "deployment-planted-by-a-stack-with-a-long-name"]))
        self.assertEqual(validator.shortened_phrase_misses(spec), [])

    def test_a_case_without_fixtures_or_stored_report_checks_is_skipped(self):
        self.assertEqual(validator.shortened_phrase_misses(_case(_shadow(), fixtures=())), [])
        other = _case({"type": "report_contains", "required_phrases": ["poddisruptionbudget-pinned-batch-runner"]})
        self.assertEqual(validator.shortened_phrase_misses(other), [])

    def test_a_malformed_case_is_left_to_its_own_rule(self):
        for bad in ({"fixtures": True}, {"fixtures": {"a": 1}}, {"fixtures": ["readiness-drain-blocked"], "verification_spec": "x"}, "not a mapping"):
            self.assertEqual(validator.shortened_phrase_misses(bad), [])

    def test_a_check_nested_under_a_compound_is_read(self):
        nested = {"type": "all", "checks": [_shadow(required_finding_phrases=["poddisruptionbudget-pinned-batch-runner"])]}
        self.assertEqual(len(validator.shortened_phrase_misses(_case(nested))), 1)

    def test_a_selector_probe_is_not_an_object(self):
        """`node?label=value` names nodes by label; no finding's object is that string."""
        spec = _case(
            {"type": "audit_report_stored", "audit": "fleet-wide-cost-analysis", "required_finding_phrases": ["idle-batch-pool"]},
            fixtures=("idle-nodepool",),
        )
        self.assertEqual(validator.shortened_phrase_misses(spec), [])

    def test_every_shipped_case_passes_or_is_listed(self):
        for name, path in sorted(validator.bench_cases().items()):
            spec = validator._load_yaml(path)
            for entry, field, text, _, _ in validator.shortened_phrase_misses(spec):
                self.assertIn((name, text), validator.SHORTENED_PHRASE_OK, f"{name}: {field} {text!r}")


class TheCaseFileIsRejected(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / CASE / "task.yaml"
        self.path.parent.mkdir()
        spec = yaml.safe_load(CASE_FILE.read_text())
        spec["fixtures"] = ["readiness-drain-blocked"]
        for entry in spec["verification_spec"]:
            if (entry.get("check") or {}).get("type") == "audit_report_stored":
                entry["check"].pop("finding", None)
                entry["check"]["required_finding_phrases"] = ["blocking-pdb.", CUT]
        self.path.write_text(yaml.safe_dump(spec))

    def _rule_problems(self) -> list[str]:
        return [p for p in validator.validate_case(CASE, self.path, registered=None) if RULE_WORDS in p]

    def test_the_cut_phrase_is_rejected_naming_the_entry_and_the_stored_id(self):
        (problem,) = self._rule_problems()
        self.assertIn(repr(CUT), problem)
        self.assertIn("required_finding_phrases", problem)
        self.assertIn("poddisruptionbudget-pinned-batch-", problem)
        self.assertIn(validator.LONGEST_POOL_PROJECT, problem)

    def test_a_listed_entry_passes(self):
        with mock.patch.dict(validator.SHORTENED_PHRASE_OK, {(CASE, CUT): "test"}):
            self.assertEqual(self._rule_problems(), [])

    def test_the_case_as_shipped_passes(self):
        self.assertEqual([p for p in validator.validate_case(CASE, CASE_FILE, registered=None) if RULE_WORDS in p], [])


class FleetConstants(unittest.TestCase):
    def test_the_zone_and_cluster_prefix_are_the_fleets_defaults(self):
        text = FLEET_VARIABLES.read_text(encoding="utf-8")

        def default(variable: str) -> str:
            match = re.search(r'variable "' + variable + r'"\s*\{.*?default\s*=\s*"([^"]+)"', text, re.S)
            self.assertIsNotNone(match, variable)
            return match.group(1)

        self.assertEqual(validator.FLEET_ZONE, default("zone"))
        self.assertEqual(validator.FLEET_CLUSTER_PREFIX, default("cluster_prefix"))


if __name__ == "__main__":
    unittest.main()
