"""Tests for automation_rules, the parser for the customer's `.kube-agents/automation.yaml`."""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import automation_rules as ar

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "gitops-repo" / ar.RULES_FILE

GOOD = """\
version: 1
automerge:
  allow:
    - fix: no-pdb
      environments: [dev, staging]
  deny:
    - fix: "*"
      environments: [prod]
"""


def _tree(text: str | None) -> Path:
    root = Path(tempfile.mkdtemp())
    if text is not None:
        (root / ".kube-agents").mkdir()
        (root / ar.RULES_FILE).write_text(text, encoding="utf-8")
    return root


class TestParse(unittest.TestCase):
    def test_good_file(self):
        rules = ar.parse(GOOD)
        self.assertEqual(rules.status, ar.LOADED, rules.error)
        self.assertEqual(rules.allow, (ar.Rule("no-pdb", ("dev", "staging")),))
        self.assertEqual(rules.deny, (ar.Rule("*", ("prod",)),))
        self.assertEqual(rules.warnings, ())

    def test_example_file_parses_and_allows_only_dev(self):
        rules = ar.parse(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(rules.status, ar.LOADED, rules.error)
        self.assertEqual(rules.warnings, ())
        self.assertTrue(ar.decide(rules, "no-pdb", "dev").allowed)
        self.assertFalse(ar.decide(rules, "no-pdb", "prod").allowed)

    def test_version_only_allows_nothing(self):
        rules = ar.parse("version: 1\n")
        self.assertEqual(rules.status, ar.LOADED)
        self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)

    def test_refusals(self):
        # Each refuses the whole file, never the one rule.
        cases = {
            "empty": "",
            "not a mapping": "- a\n",
            "no version": "automerge: {}\n",
            "wrong version": "version: 2\n",
            "bool version": "version: true\n",
            "string version": "version: '1'\n",
            "unknown top key": "version: 1\nautomerge: {}\nextra: 1\n",
            "unknown automerge key": "version: 1\nautomerge: {maybe: []}\n",
            "allow not a list": "version: 1\nautomerge: {allow: {fix: no-pdb}}\n",
            "rule missing environments": "version: 1\nautomerge: {allow: [{fix: no-pdb}]}\n",
            "rule unknown key": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [dev], when: x}]}\n",
            "empty environments": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: []}]}\n",
            "environment not a string": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [1]}]}\n",
            "uppercase environment": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [Dev]}]}\n",
            "wildcard fix in allow": "version: 1\nautomerge: {allow: [{fix: '*', environments: [dev]}]}\n",
            "wildcard env in allow": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: ['*']}]}\n",
            "bad fix spelling": "version: 1\nautomerge: {allow: [{fix: No_PDB, environments: [dev]}]}\n",
            "not yaml": "version: [1\n",
            "duplicate key": "version: 1\nautomerge: {deny: [{fix: '*', environments: [prod]}]}\nautomerge: {}\n",
            "nested duplicate key": "version: 1\nautomerge: {allow: [], allow: [{fix: no-pdb, environments: [dev]}]}\n",
            "merge key": "version: 1\nautomerge:\n  deny: &d [{fix: '*', environments: [prod]}]\n  allow: [{<<: {fix: no-pdb}, environments: [dev]}]\n",
            "trailing newline in environment": "version: 1\nautomerge:\n  deny: [{fix: '*', environments: [\"prod\\n\"]}]\n",
            "block scalar environment": "version: 1\nautomerge:\n  deny:\n    - fix: '*'\n      environments:\n        - |\n          prod\n",
            "trailing newline in fix": "version: 1\nautomerge: {deny: [{fix: \"no-pdb\\n\", environments: [prod]}]}\n",
            "unhashable key": "version: 1\n? [a]\n: 1\n",
            "unsafe tag": "version: !!python/object/apply:os.system ['true']\n",
            "too large": "version: 1\n#" + "x" * ar.MAX_FILE_BYTES + "\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                rules = ar.parse(text)
                self.assertEqual(rules.status, ar.INVALID)
                self.assertTrue(rules.error)
                self.assertEqual((rules.allow, rules.deny), ((), ()))
                self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)

    def test_a_key_too_large_to_print_refuses_the_file(self):
        huge = ":".join(["59"] * 2600)
        for text in (f"version: 1\n? {huge}\n: x\n", f"version: 1\nautomerge:\n  ? {huge}\n  : x\n"):
            self.assertEqual(ar.parse(text).status, ar.INVALID)

    def test_merge_key_named_in_error(self):
        rules = ar.parse("version: 1\nautomerge: {allow: [{<<: {fix: no-pdb}, environments: [dev]}]}\n")
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("merge keys", rules.error)

    def test_bad_deny_rule_does_not_leave_allow_in_force(self):
        text = (
            "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n"
            "  deny: [{fix: no-pdb, environment: [dev]}]\n"
        )
        rules = ar.parse(text)
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("automerge.deny[0]", rules.error)
        self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)

    def test_unknown_fix_type_refuses_the_file(self):
        rules = ar.parse("version: 1\nautomerge: {allow: [{fix: no-pbd, environments: [dev]}]}\n")
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("no-pbd", rules.error)
        self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)
        self.assertFalse(ar.decide(rules, "no-pbd", "dev").allowed)

    def test_misspelt_deny_fix_does_not_leave_allow_in_force(self):
        text = (
            "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: [dev, prod]\n"
            "  deny:\n    - fix: no-pbd\n      environments: [prod]\n"
        )
        rules = ar.parse(text)
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("automerge.deny[0].fix", rules.error)
        self.assertFalse(ar.decide(rules, "no-pdb", "prod").allowed)
        self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)

    def test_a_wildcard_deny_still_parses(self):
        rules = ar.parse("version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [dev]}], deny: [{fix: '*', environments: [prod]}]}\n")
        self.assertEqual(rules.status, ar.LOADED)


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.rules = ar.parse(GOOD)

    def test_allowed(self):
        decision = ar.decide(self.rules, "no-pdb", "dev")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, "allowed by automerge.allow[0]")

    def test_default_deny(self):
        self.assertFalse(ar.decide(self.rules, "no-pdb", "qa").allowed)
        self.assertFalse(ar.decide(self.rules, "unbound-sa-automount", "dev").allowed)

    def test_deny_beats_allow(self):
        rules = ar.parse(
            "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n"
            "  deny: [{fix: no-pdb, environments: ['*']}]\n"
        )
        decision = ar.decide(rules, "no-pdb", "dev")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "denied by automerge.deny[0]")

    def test_unknown_environment_denied(self):
        decision = ar.decide(self.rules, "no-pdb", ar.UNKNOWN_ENVIRONMENT)
        self.assertFalse(decision.allowed)
        self.assertIn("no environment label", decision.reason)

    def test_status_reasons(self):
        self.assertIn("off", ar.decide(ar.Rules(ar.SWITCH_OFF), "no-pdb", "dev").reason)
        self.assertIn("no .kube-agents", ar.decide(ar.Rules(ar.ABSENT), "no-pdb", "dev").reason)
        refused = ar.decide(ar.Rules(ar.INVALID, error="boom"), "no-pdb", "dev")
        self.assertFalse(refused.allowed)
        self.assertIn("boom", refused.reason)


class TestLoad(unittest.TestCase):
    def test_absent(self):
        self.assertEqual(ar.load(_tree(None)).status, ar.ABSENT)

    def test_loaded(self):
        self.assertEqual(ar.load(_tree(GOOD)).status, ar.LOADED)

    def test_not_utf8(self):
        root = _tree(None)
        (root / ".kube-agents").mkdir()
        (root / ar.RULES_FILE).write_bytes(b"version: 1\n\xff\n")
        self.assertEqual(ar.load(root).status, ar.INVALID)

    def test_oversized_file_read_is_capped(self):
        rules = ar.load(_tree("version: 1\n#" + "x" * (ar.MAX_FILE_BYTES * 4) + "\n"))
        self.assertEqual(rules.status, ar.INVALID)

    def test_oversized_multibyte_says_too_large(self):
        # A cap that cuts a character in half must still report the size.
        rules = ar.load(_tree("version: 1\n#" + "\u00e9" * ar.MAX_FILE_BYTES + "\n"))
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("larger than", rules.error)

    def test_symlinked_file_refused(self):
        root = _tree(None)
        (root / ".kube-agents").mkdir()
        outside = Path(tempfile.mkdtemp()) / "rules.yaml"
        outside.write_text(GOOD, encoding="utf-8")
        os.symlink(outside, root / ar.RULES_FILE)
        rules = ar.load(root)
        self.assertEqual(rules.status, ar.INVALID)
        self.assertIn("symbolic link", rules.error)

    def test_symlinked_directory_refused(self):
        root = Path(tempfile.mkdtemp())
        elsewhere = _tree(GOOD) / ".kube-agents"
        os.symlink(elsewhere, root / ".kube-agents")
        self.assertEqual(ar.load(root).status, ar.INVALID)


class TestReadRules(unittest.TestCase):
    def test_switch_off_never_reads_the_file(self):
        root = _tree(GOOD)
        with mock.patch.object(ar, "load") as load:
            for value in ("off", "", "garbage"):
                with self.subTest(value):
                    self.assertEqual(ar.read_rules(root, automerge=value).status, ar.SWITCH_OFF)
        load.assert_not_called()

    def test_switch_on_or_practice_reads_the_file(self):
        root = _tree(GOOD)
        for value in ("practice", "on"):
            with self.subTest(value):
                self.assertEqual(ar.read_rules(root, automerge=value).status, ar.LOADED)

    def test_default_asks_the_switch_helper(self):
        root = _tree(GOOD)
        for value, status in (("off", ar.SWITCH_OFF), ("practice", ar.LOADED)):
            fake = types.ModuleType("kubeagents_switches")
            fake.switch = mock.Mock(return_value=value)
            with self.subTest(value), mock.patch.dict(sys.modules, {"kubeagents_switches": fake}):
                self.assertEqual(ar.read_rules(root).status, status)
                fake.switch.assert_called_once_with("AUTOMERGE")


class TestRealSwitchHelper(unittest.TestCase):
    def test_reads_the_variable_outside_the_sandbox(self):
        import kubeagents_switches

        root = _tree(GOOD)
        missing = Path(tempfile.mkdtemp()) / "none"
        with mock.patch.object(kubeagents_switches, "SWITCH_DIR", missing):
            with mock.patch.dict(os.environ, {"KUBEAGENTS_AUTOMERGE": "practice"}):
                self.assertEqual(ar.read_rules(root).status, ar.LOADED)
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(ar.read_rules(root).status, ar.SWITCH_OFF)


class TestClusterEnvironment(unittest.TestCase):
    def test_keys_match_fleet_drift(self):
        # The page says the keys are the fleet-drift audit's; hold them together.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
        try:
            import fleet_drift
        finally:
            sys.path.pop(0)
        self.assertEqual(ar.ENV_LABEL_KEYS, fleet_drift.ENV_LABEL_KEYS)

    def test_label_order(self):
        self.assertEqual(ar.cluster_environment({"tier": "t", "env": "dev"}), "dev")
        self.assertEqual(ar.cluster_environment({"environment": "prod", "env": "dev"}), "prod")
        self.assertEqual(ar.cluster_environment({"stage": "qa"}), "qa")

    def test_none(self):
        self.assertEqual(ar.cluster_environment(None), ar.UNKNOWN_ENVIRONMENT)
        self.assertEqual(ar.cluster_environment({"team": "x", "env": ""}), ar.UNKNOWN_ENVIRONMENT)


class TestMain(unittest.TestCase):
    def _run(self, *argv, automerge="practice"):
        fake = types.ModuleType("kubeagents_switches")
        fake.switch = lambda name: automerge
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"kubeagents_switches": fake}), redirect_stdout(out):
            code = ar.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_decision(self):
        code, out = self._run(str(_tree(GOOD)), "--fix", "no-pdb", "--environment", "dev")
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], {"allowed": True, "reason": "allowed by automerge.allow[0]"})

    def test_invalid_exits_nonzero(self):
        code, out = self._run(str(_tree("version: 2\n")))
        self.assertEqual(code, 1)
        self.assertEqual(out["status"], ar.INVALID)

    def test_switch_off(self):
        code, out = self._run(str(_tree(GOOD)), "--fix", "no-pdb", "--environment", "dev", automerge="off")
        self.assertEqual(code, 0)
        self.assertEqual(out["status"], ar.SWITCH_OFF)
        self.assertFalse(out["decision"]["allowed"])


class TestWithDeny(unittest.TestCase):
    LAYOUTS = {
        "block deny": GOOD + "# trailing comment\n",
        "no deny": "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments:\n        - dev\n        - qa\n# end\n",
        "empty deny": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny:\n",
        "flow empty deny": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny: []\n",
        "flow deny": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny: [{fix: '*', environments: [prod]}]\n",
        "flow automerge, no newline": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [dev]}]}",
        "deny first, wide dash": "version: 1\nautomerge:\n  deny:\n  -   fix: '*'\n      environments: [prod]\n  allow:\n  - fix: no-pdb\n    environments: [dev]\n",
        "bare dash": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny:\n    -\n      fix: '*'\n      environments: [prod]\n",
        "comment after dash": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny:\n  - # why\n    fix: '*'\n    environments: [prod]\n",
        "flow deny, trailing comma": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny: [{fix: '*', environments: [prod]},]\n",
        "flow automerge, trailing comma": "version: 1\nautomerge: {allow: [{fix: no-pdb, environments: [dev]}],}\n",
        "numeric environment": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: ['1']}]\n",
        "no automerge": "# mine\nversion: 1\n",
        "empty automerge": "version: 1\nautomerge:\n",
    }

    def test_every_layout_gains_exactly_the_deny(self):
        for name, text in self.LAYOUTS.items():
            env = "1" if "numeric" in name else "dev"
            with self.subTest(name):
                before = ar.parse(text)
                out = ar.with_deny(text, "no-pdb", env, "x/pull/7 was still broken")
                after = ar.parse(out)
                self.assertEqual(after.status, ar.LOADED, after.error)
                self.assertFalse(ar.decide(after, "no-pdb", env).allowed)
                self.assertEqual(after.allow, before.allow)
                self.assertEqual(after.deny, before.deny + (ar.Rule("no-pdb", (env,)),))
                # Everything the customer wrote is still there, in order: whole
                # lines in a block file, characters in a flow one.
                kept = iter(out.splitlines() if "flow" not in name else out)
                for piece in text.splitlines() if "flow" not in name else text:
                    self.assertIn(piece, kept)

    def test_note_is_a_comment_in_block_files(self):
        out = ar.with_deny(GOOD, "no-pdb", "dev", "x/pull/7\nwas still broken")
        self.assertIn("    # x/pull/7 was still broken\n    - fix: \"no-pdb\"", out)

    def test_refusals(self):
        for name, text in {
            "invalid file": "version: 2\n",
            "null deny keyword": "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny: ~\n",
        }.items():
            with self.subTest(name), self.assertRaises(ar.RulesError):
                ar.with_deny(text, "no-pdb", "dev")

    def test_an_alias_never_moves_an_allow_rule_into_deny(self):
        # The alias's node keeps its anchor's marks, which point into `allow`.
        for name, text in {
            "no deny": "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: &dev [dev]\n"
                       "    - fix: no-pdb\n      environments: *dev\n",
            "deny ends in an alias": "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: &dev [dev]\n"
                                     "    - fix: no-pdb\n      environments: [qa]\n  deny:\n    - fix: '*'\n      environments: *dev\n",
        }.items():
            with self.subTest(name):
                before = ar.parse(text)
                self.assertEqual(before.status, ar.LOADED, before.error)
                try:
                    out = ar.with_deny(text, "no-pdb", "dev")
                except ar.RulesError:
                    continue
                after = ar.parse(out)
                self.assertEqual(after.allow, before.allow)
                self.assertEqual(after.deny, before.deny + (ar.Rule("no-pdb", ("dev",)),))


class TestWithAllow(unittest.TestCase):
    def test_every_layout_gains_exactly_the_allow(self):
        for name, text in TestWithDeny.LAYOUTS.items():
            with self.subTest(name):
                before = ar.parse(text)
                after = ar.parse(ar.with_allow(text, "no-pdb", "staging"))
                self.assertEqual(after.status, ar.LOADED, after.error)
                self.assertEqual(after.allow, before.allow + (ar.Rule("no-pdb", ("staging",)),))
                self.assertEqual(after.deny, before.deny)

    def test_new_file_allows_exactly_one(self):
        rules = ar.parse(ar.new_file("no-pdb", "dev"))
        self.assertEqual(rules.status, ar.LOADED)
        self.assertEqual(rules.allow, (ar.Rule("no-pdb", ("dev",)),))
        self.assertEqual(rules.deny, ())
        self.assertTrue(ar.decide(rules, "no-pdb", "dev").allowed)

    def test_an_allow_a_deny_overrides_is_refused(self):
        text = "version: 1\nautomerge:\n  deny: [{fix: '*', environments: [dev]}]\n"
        with self.assertRaisesRegex(ar.RulesError, "already denies"):
            ar.with_allow(text, "no-pdb", "dev")

    def test_a_bad_argument_says_why(self):
        with self.assertRaisesRegex(ar.RulesError, "bogus"):
            ar.with_allow("version: 1\n", "bogus", "dev")

    def test_a_layout_that_cannot_take_the_rule_is_one_line(self):
        for section, text in (
            ("allow", "version: 1\nautomerge: ~\n"),
            ("deny", "version: 1\nautomerge:\n  allow: [{fix: no-pdb, environments: [dev]}]\n  deny: ~\n"),
        ):
            with self.subTest(section):
                edit = ar.with_allow if section == "allow" else ar.with_deny
                with self.assertRaises(ar.RulesError) as caught:
                    edit(text, "no-pdb", "qa")
                self.assertIn("this layout", str(caught.exception))
                self.assertNotIn("\n", str(caught.exception))

    def test_every_known_fix_type_has_a_name(self):
        self.assertEqual(set(ar.FIX_TYPE_NAMES), set(ar.KNOWN_FIX_TYPES))

    def test_a_flow_root_without_automerge_is_refused(self):
        with self.assertRaises(ar.RulesError):
            ar.with_allow("{version: 1}\n", "no-pdb", "dev")


class TestRiskRules(unittest.TestCase):
    def test_parse_max_risk_allow_and_risk_deny_rules(self):
        text = (
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - fix: no-pdb\n"
            "      environments: [dev]\n"
            "    - max_risk: low\n"
            "      environments: [test]\n"
            "    - max_risk: medium\n"
            "      environments: [dev]\n"
            "  deny:\n"
            "    - fix: '*'\n"
            "      environments: [prod]\n"
            "    - risk: medium\n"
            "      environments: [test]\n"
        )
        rules = ar.parse(text)
        self.assertEqual(rules.status, ar.LOADED, rules.error)
        self.assertTrue(ar.has_risk_allow_rules(rules))
        # dev allows low and medium
        self.assertTrue(ar.decide_risk(rules, "low", "dev").allowed)
        self.assertTrue(ar.decide_risk(rules, "medium", "dev").allowed)
        # test allows low, denies medium
        self.assertTrue(ar.decide_risk(rules, "low", "test").allowed)
        self.assertFalse(ar.decide_risk(rules, "medium", "test").allowed)
        # prod denied by wildcard `fix: "*"` and non-dev/test guard
        self.assertFalse(ar.decide_risk(rules, "low", "prod").allowed)
        # high / critical / unknown are NEVER allowed
        for blocked in ("high", "critical", "unknown"):
            self.assertFalse(ar.decide_risk(rules, blocked, "dev").allowed)

    def test_refuses_high_critical_unknown_or_wildcard_in_max_risk_allow(self):
        for bad in ("high", "critical", "unknown", "*", "bogus"):
            with self.subTest(bad=bad):
                rules = ar.parse(f"version: 1\nautomerge:\n  allow:\n    - max_risk: '{bad}'\n      environments: [dev]\n")
                self.assertEqual(rules.status, ar.INVALID)

    def test_refuses_both_fix_and_max_risk_or_neither(self):
        both = "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      max_risk: low\n      environments: [dev]\n"
        neither = "version: 1\nautomerge:\n  allow:\n    - environments: [dev]\n"
        self.assertEqual(ar.parse(both).status, ar.INVALID)
        self.assertEqual(ar.parse(neither).status, ar.INVALID)

    def test_decide_risk_enforces_non_disruptive_easy_revert_effective_and_install_ceiling(self):
        rules = ar.parse("version: 1\nautomerge:\n  allow:\n    - max_risk: medium\n      environments: [dev]\n")
        self.assertTrue(ar.decide_risk(rules, "medium", "dev").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", disruptiveness="disruptive").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", disruptiveness="destructive").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", disruptiveness="unknown").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", revertability="moderate").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", effective_changes=False).allowed)
        self.assertFalse(ar.decide_risk(rules, "medium", "dev", install_max_risk="low").allowed)
        self.assertTrue(ar.decide_risk(rules, "low", "dev", install_max_risk="low").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "dev", install_max_risk="off").allowed)

    def test_install_max_risk_ceiling_fails_closed_on_invalid_values(self):
        self.assertEqual(ar.install_max_risk_ceiling(""), "off")
        self.assertEqual(ar.install_max_risk_ceiling("   "), "off")
        self.assertEqual(ar.install_max_risk_ceiling("low"), "low")
        self.assertEqual(ar.install_max_risk_ceiling("MEDIUM"), "medium")
        self.assertEqual(ar.install_max_risk_ceiling("off"), "off")
        self.assertEqual(ar.install_max_risk_ceiling("high"), "off")
        self.assertEqual(ar.install_max_risk_ceiling("garbage"), "off")

    def test_known_fix_types_remains_recipe_only(self):
        self.assertNotIn("low-risk", ar.KNOWN_FIX_TYPES)

    def test_with_allow_and_with_deny_preserve_existing_max_risk_rules(self):
        text = (
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: low\n"
            "      environments: [dev, test]\n"
            "  deny:\n"
            "    - risk: medium\n"
            "      environments: [test]\n"
        )
        added_allow = ar.with_allow(text, "no-pdb", "dev")
        parsed_allow = ar.parse(added_allow)
        self.assertEqual(parsed_allow.status, ar.LOADED)
        self.assertTrue(ar.decide(parsed_allow, "no-pdb", "dev").allowed)
        self.assertTrue(ar.decide_risk(parsed_allow, "low", "test").allowed)

        added_deny = ar.with_deny(added_allow, "no-pdb", "dev", note="step down after revert")
        parsed_deny = ar.parse(added_deny)
        self.assertEqual(parsed_deny.status, ar.LOADED)
        self.assertFalse(ar.decide(parsed_deny, "no-pdb", "dev").allowed)
        self.assertTrue(ar.decide_risk(parsed_deny, "low", "dev").allowed)

    def test_deny_risk_supports_high_critical_and_wildcard(self):
        text = (
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: medium\n"
            "      environments: [dev]\n"
            "  deny:\n"
            "    - risk: high\n"
            "      environments: [dev]\n"
            "    - risk: critical\n"
            "      environments: [dev]\n"
            "    - risk: '*'\n"
            "      environments: [prod]\n"
        )
        rules = ar.parse(text)
        self.assertEqual(rules.status, ar.LOADED, rules.error)
        self.assertTrue(ar.decide_risk(rules, "medium", "dev").allowed)
        self.assertFalse(ar.decide_risk(rules, "low", "prod").allowed)
        for bad in ("unknown", "bogus"):
            bad_rules = ar.parse(f"version: 1\nautomerge:\n  deny:\n    - risk: {bad}\n      environments: [dev]\n")
            self.assertEqual(bad_rules.status, ar.INVALID)

    def test_decide_risk_classification_mapping_supported_flag_and_environment_validation(self):
        rules = ar.parse("version: 1\nautomerge:\n  allow:\n    - max_risk: medium\n      environments: [dev]\n")
        unsup = ar.decide_risk(rules, "low", "dev", supported=False)
        self.assertFalse(unsup.allowed)
        self.assertIn("unsupported", unsup.reason)

        # Full valid classification dict succeeds
        ok_cls = {
            "risk_level": "low",
            "disruptiveness": "non_disruptive",
            "revertability": "easy",
            "effective_changes": True,
            "supported": True,
        }
        self.assertTrue(ar.decide_risk(rules, None, "dev", classification=ok_cls).allowed)

        # Missing fields in classification dict fail closed
        self.assertFalse(ar.decide_risk(rules, None, "dev", classification={"risk_level": "low"}).allowed)
        self.assertFalse(ar.decide_risk(rules, None, "dev", classification={}).allowed)

        # 4-state disruptiveness & revertability error messages name exact required values
        for d_state in ("disruptive", "destructive", "unknown"):
            dec = ar.decide_risk(rules, "low", "dev", disruptiveness=d_state)
            self.assertFalse(dec.allowed)
            self.assertIn("requires `non_disruptive`", dec.reason)
        for r_state in ("moderate", "difficult", "irreversible", "unknown"):
            dec = ar.decide_risk(rules, "low", "dev", revertability=r_state)
            self.assertFalse(dec.allowed)
            self.assertIn("requires `easy`", dec.reason)

        # Invalid environment strings fail closed
        for bad_env in ("Prod", "dev;rm", " "):
            dec = ar.decide_risk(rules, "low", bad_env)
            self.assertFalse(dec.allowed)

    def test_cli_risk_flags_and_mutual_exclusion(self):
        text = "version: 1\nautomerge:\n  allow:\n    - max_risk: low\n      environments: [test]\n"
        root = _tree(text)
        fake = types.ModuleType("kubeagents_switches")
        fake.switch = lambda name: "on"

        # Unset KUBEAGENTS_AUTOMERGE_MAX_RISK keeps risk-based auto-merge off by default
        buf_unset = io.StringIO()
        clean_env = {k: v for k, v in os.environ.items() if k != ar.INSTALL_MAX_RISK_ENV}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.dict(sys.modules, {"kubeagents_switches": fake}),
            redirect_stdout(buf_unset),
        ):
            rc_unset = ar.main([str(root), "--risk", "low", "--environment", "test"])
        self.assertEqual(rc_unset, 0)
        self.assertFalse(json.loads(buf_unset.getvalue())["decision"]["allowed"])

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {ar.INSTALL_MAX_RISK_ENV: "low"}),
            mock.patch.dict(sys.modules, {"kubeagents_switches": fake}),
            redirect_stdout(buf),
        ):
            code = ar.main([
                str(root),
                "--risk",
                "low",
                "--disruptiveness",
                "non_disruptive",
                "--revertability",
                "easy",
                "--environment",
                "test",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(buf.getvalue())["decision"]["allowed"])

        buf2 = io.StringIO()
        with (
            mock.patch.dict(os.environ, {ar.INSTALL_MAX_RISK_ENV: "low"}),
            mock.patch.dict(sys.modules, {"kubeagents_switches": fake}),
            redirect_stdout(buf2),
        ):
            code2 = ar.main([
                str(root),
                "--risk",
                "low",
                "--disruptiveness",
                "destructive",
                "--revertability",
                "easy",
                "--environment",
                "test",
            ])
        self.assertEqual(code2, 0)
        dec2 = json.loads(buf2.getvalue())["decision"]
        self.assertFalse(dec2["allowed"])
        self.assertIn("requires `non_disruptive`", dec2["reason"])

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit):
            ar.main([str(root), "--fix", "no-pdb", "--risk", "low", "--environment", "test"])

    def test_max_risk_refuses_staging_prod_and_supports_declared_environments(self):
        for non_dev in ("staging", "stage", "stg", "preprod", "uat", "canary", "prod", "production", "prd", "live", "staging-dev", "cluster1"):
            with self.subTest(env=non_dev):
                bad = ar.parse(
                    f"version: 1\nautomerge:\n  allow:\n    - max_risk: low\n      environments: [{non_dev}]\n"
                )
                self.assertEqual(bad.status, ar.INVALID)
                self.assertIn("dev/test", bad.error)
                hand = ar.Rules(status=ar.LOADED, allow=(ar.Rule(max_risk="low", environments=(non_dev,)),))
                self.assertFalse(ar.decide_risk(hand, "low", non_dev).allowed)

        for ok_dev in ("dev", "development", "test", "testing", "qa", "sandbox", "ephemeral", "dev-us", "test_1"):
            with self.subTest(env=ok_dev):
                good = ar.parse(
                    f"version: 1\nautomerge:\n  allow:\n    - max_risk: low\n      environments: [{ok_dev}]\n"
                )
                self.assertEqual(good.status, ar.LOADED, good.error)
                self.assertTrue(ar.decide_risk(good, "low", ok_dev).allowed)

        env_yaml = (
            "version: 1\n"
            "environments:\n"
            "  dev:\n"
            "    paths: ['envs/dev/**', 'apps/*/overlays/dev/**']\n"
            "    branches: [main, dev]\n"
            "  prod:\n"
            "    paths: ['envs/prod/**']\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: medium\n"
            "      environments: [dev]\n"
        )
        rules = ar.parse(env_yaml)
        self.assertEqual(rules.status, ar.LOADED, rules.error)
        self.assertEqual(
            ar.resolve_declared_environment(rules, ["envs/dev/web.yaml", "apps/shop/overlays/dev/ns/hpa.yaml"], "main"),
            ("dev", ""),
        )
        # Wrong target branch or cross-environment paths fail closed
        env_wrong_br, err_br = ar.resolve_declared_environment(rules, ["envs/dev/web.yaml"], "release")
        self.assertEqual(env_wrong_br, "")
        self.assertTrue(err_br)
        env_mixed, err_mixed = ar.resolve_declared_environment(rules, ["envs/dev/web.yaml", "envs/prod/web.yaml"], "main")
        self.assertEqual(env_mixed, "")
        self.assertTrue(err_mixed)

        # Overlapping declared environments fail closed
        overlap = ar.parse(
            "version: 1\nenvironments:\n  dev:\n    paths: ['envs/**']\n  test:\n    paths: ['envs/dev/**']\n"
        )
        self.assertEqual(overlap.status, ar.LOADED)
        ov_env, ov_err = ar.resolve_declared_environment(overlap, ["envs/dev/web.yaml"], "main")
        self.assertEqual(ov_env, "")
        self.assertIn("multiple", ov_err)

        # `with_allow` and `with_deny` preserve declared `environments:`
        with_pdb = ar.with_allow(env_yaml, "no-pdb", "dev")
        parsed_pdb = ar.parse(with_pdb)
        self.assertEqual(parsed_pdb.status, ar.LOADED)
        self.assertEqual(parsed_pdb.environments, rules.environments)

        # Invalid environment bindings refuse the whole file
        for bad_env_yaml in (
            "version: 1\nenvironments:\n  dev: {}\n",
            "version: 1\nenvironments:\n  dev:\n    paths: ['/abs/path/**']\n",
            "version: 1\nenvironments:\n  dev:\n    paths: ['envs/../dev/**']\n",
            "version: 1\nenvironments:\n  dev:\n    branches: [HEAD]\n",
        ):
            self.assertEqual(ar.parse(bad_env_yaml).status, ar.INVALID, bad_env_yaml)


class TestReasonDenyAndHelpers(unittest.TestCase):
    def test_parse_reason_deny_rule_and_summary(self):
        rules = ar.parse(
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: low\n"
            "      environments: [dev]\n"
            "  deny:\n"
            "    - reason: REPLICA_COUNT_CHANGE\n"
            "      environments: [dev]\n"
        )
        self.assertEqual(rules.status, ar.LOADED)
        self.assertEqual(len(rules.deny), 1)
        self.assertEqual(rules.deny[0].reason, "REPLICA_COUNT_CHANGE")
        self.assertEqual(
            rules.deny[0].to_summary_dict(),
            {"reason": "REPLICA_COUNT_CHANGE", "environments": ["dev"]},
        )

    def test_parse_rejects_invalid_reason_deny_and_reason_in_allow(self):
        for bad in (
            "version: 1\nautomerge:\n  deny:\n    - reason: lowercase\n      environments: [dev]\n",
            "version: 1\nautomerge:\n  deny:\n    - reason: '*'\n      environments: [dev]\n",
            "version: 1\nautomerge:\n  deny:\n    - reason: REPLICA_COUNT_CHANGE\n      risk: low\n      environments: [dev]\n",
            "version: 1\nautomerge:\n  allow:\n    - reason: REPLICA_COUNT_CHANGE\n      environments: [dev]\n",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(ar.parse(bad).status, ar.INVALID)

    def test_decide_risk_blocks_only_matching_reason_and_environment(self):
        rules = ar.parse(
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: low\n"
            "      environments: [dev, test]\n"
            "  deny:\n"
            "    - reason: REPLICA_COUNT_CHANGE\n"
            "      environments: [dev]\n"
        )
        # Blocked in dev when REPLICA_COUNT_CHANGE is present
        blocked = ar.decide_risk(
            rules, "low", "dev", reason_codes=["REPLICA_COUNT_CHANGE"]
        )
        self.assertFalse(blocked.allowed)
        self.assertIn("automerge.deny[0]", blocked.reason)
        # Allowed in dev for a different reason at the same risk tier
        other = ar.decide_risk(
            rules, "low", "dev", reason_codes=["RESOURCE_LIMIT_INCREASE"]
        )
        self.assertTrue(other.allowed)
        # Allowed in test for the same reason
        other_env = ar.decide_risk(
            rules, "low", "test", reason_codes=["REPLICA_COUNT_CHANGE"]
        )
        self.assertTrue(other_env.allowed)
        # Also extracts reason codes from classification payload directly
        cls_blocked = ar.decide_risk(
            rules,
            "unknown",
            "dev",
            classification={
                "risk_level": "low",
                "disruptiveness": "non_disruptive",
                "revertability": "easy",
                "effective_changes": True,
                "supported": True,
                "reasons": [{"code": "REPLICA_COUNT_CHANGE"}],
            },
        )
        self.assertFalse(cls_blocked.allowed)
        # Bare string reason_codes does not fail open by iterating characters
        bare_str = ar.decide_risk(rules, "low", "dev", reason_codes="REPLICA_COUNT_CHANGE")
        self.assertFalse(bare_str.allowed)

    def test_with_deny_reason_adds_rule_preserving_comments_and_other_rules(self):
        original = (
            "# customer rules\n"
            "version: 1\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: low\n"
            "      environments: [dev]\n"
        )
        edited = ar.with_deny_reason(
            original,
            "REPLICA_COUNT_CHANGE",
            "dev",
            "Added by kube-agents: https://github.com/acme/fleet/pull/9 was still broken after merge.",
        )
        self.assertIn("# customer rules", edited)
        self.assertIn("reason: \"REPLICA_COUNT_CHANGE\"", edited)
        parsed = ar.parse(edited)
        self.assertEqual(parsed.status, ar.LOADED)
        self.assertEqual(len(parsed.deny), 1)
        self.assertEqual(parsed.deny[0].reason, "REPLICA_COUNT_CHANGE")
        self.assertEqual(parsed.deny[0].environments, ("dev",))
        self.assertFalse(
            ar.decide_risk(parsed, "low", "dev", reason_codes=["REPLICA_COUNT_CHANGE"]).allowed
        )
        self.assertTrue(
            ar.decide_risk(parsed, "low", "dev", reason_codes=["RESOURCE_LIMIT_INCREASE"]).allowed
        )

    def test_risk_kind_and_reason_extraction_helpers(self):
        self.assertEqual(ar.risk_reason_code("risk:REPLICA_COUNT_CHANGE"), "REPLICA_COUNT_CHANGE")
        self.assertTrue(ar.is_risk_kind("risk:REPLICA_COUNT_CHANGE"))
        self.assertEqual(ar.risk_reason_code("risk:pending"), "")
        self.assertFalse(ar.is_risk_kind("risk:pending"))
        self.assertFalse(ar.is_risk_kind("no-pdb"))
        codes = ar.extract_earnable_reason_codes(
            [
                {"code": "DOCUMENTATION_ONLY"},
                {"code": "BLAST_RADIUS_MULTI_FILE"},
                {"code": "REPLICA_COUNT_CHANGE"},
                {"code": "REPLICA_COUNT_CHANGE"},
            ]
        )
        self.assertEqual(codes, ["BLAST_RADIUS_MULTI_FILE", "REPLICA_COUNT_CHANGE"])
        self.assertEqual(ar.primary_risk_reason_code(codes), "REPLICA_COUNT_CHANGE")


if __name__ == "__main__":
    unittest.main()
