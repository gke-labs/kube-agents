"""Tests for automerge_switch_proposal: the switch's branch, its texts and its edit of the rules file.

Each text is held whole: a caller that builds the pull request from this
module opens the one these tests spell out.
"""

import unittest

import automation_rules as ar
import automerge_switch_proposal as proposal

ALLOWS = "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: [dev]\n"
DENIES = "version: 1\nautomerge:\n  deny:\n    - fix: no-pdb\n      environments: [dev]\n"
EMPTY = "version: 1\n"
SWITCH_DENY = (
    "    # Added by kube-agents: auto-merge turned off on the dial.\n"
    '    - fix: "no-pdb"\n'
    '      environments: ["dev"]\n'
)
UNNOTED_DENY = '    - fix: "no-pdb"\n      environments: ["dev"]\n'
ALLOW_ADDED = '  allow:\n    - fix: "no-pdb"\n      environments: ["dev"]\n'
ABSENT = ar.Rules(status=ar.ABSENT)


def edit(text, on, kind="no-pdb", environment="dev"):
    """`edited` as a caller with only the file's text calls it."""
    return proposal.edited(ABSENT if text is None else ar.parse(text), text, kind, environment, on)


class TestBranch(unittest.TestCase):
    def test_the_name_is_the_prefix_the_three_fields_and_a_utc_stamp(self):
        self.assertEqual(proposal.branch_name("on", "no-pdb", "dev", 0), "platform-agent/automerge-switch-on-no-pdb-dev-19700101000000")
        self.assertEqual(
            proposal.branch_name("off", "no-pdb", "dev-eu", 1798502400),
            "platform-agent/automerge-switch-off-no-pdb-dev-eu-20261229000000",
        )

    def test_a_built_name_matches_its_own_switch_and_no_other(self):
        name = proposal.branch_name("on", "no-pdb", "dev", 1798502400)
        self.assertTrue(proposal.is_switch_branch(name, "on", "no-pdb", "dev"))
        for state, kind, environment in (("off", "no-pdb", "dev"), ("on", "other", "dev"), ("on", "no-pdb", "prod")):
            with self.subTest(state=state, kind=kind, environment=environment):
                self.assertFalse(proposal.is_switch_branch(name, state, kind, environment))

    def test_the_match_is_the_whole_name(self):
        # An environment may contain "-": the branch of dev-eu is not a branch of dev.
        for source in (
            proposal.branch_name("on", "no-pdb", "dev-eu", 0),
            "platform-agent/automerge-switch-on-no-pdb-dev-1",
            "platform-agent/automerge-switch-on-no-pdb-dev-202612290000000",
            "x/platform-agent/automerge-switch-on-no-pdb-dev-20261229000000",
            "platform-agent/automerge-switch-on-no-pdb-dev-20261229000000\n",
        ):
            with self.subTest(source=source):
                self.assertFalse(proposal.is_switch_branch(source, "on", "no-pdb", "dev"))

    def test_a_field_is_matched_as_text_not_as_a_pattern(self):
        self.assertFalse(proposal.is_switch_branch("platform-agent/automerge-switch-on-noXpdb-dev-20261229000000", "on", "no.pdb", "dev"))


class TestWording(unittest.TestCase):
    def test_turning_on(self):
        self.assertEqual(
            proposal.wording("no-pdb", "dev", True),
            (
                "Auto-merge disruption-budget fixes in dev",
                "chore(kube-agents): auto-merge no-pdb fixes in dev",
                "Opened by kube-agents' per-kind auto-merge switch. Merging this pull request changes "
                "`.kube-agents/automation.yaml` so that it allows kube-agents' `no-pdb` fixes on clusters labelled "
                "`dev`: your pipeline may then merge them without a review, while `KUBEAGENTS_AUTOMERGE` is `on`. "
                "kube-agents never merges anything itself. Check with your install's admins that they meant to turn "
                "this on.\n\nClose this pull request to leave it off.",
            ),
        )

    def test_turning_off(self):
        self.assertEqual(
            proposal.wording("no-pdb", "dev", False),
            (
                "Stop auto-merging disruption-budget fixes in dev",
                "chore(kube-agents): stop auto-merging no-pdb fixes in dev",
                "Opened by kube-agents' per-kind auto-merge switch. Merging this pull request adds one deny rule to "
                "`.kube-agents/automation.yaml`, which outranks any allow rule, so your pipeline stops merging "
                "kube-agents' `no-pdb` fixes on clusters labelled `dev` without a review.",
            ),
        )

    def test_a_kind_without_a_recipe_name_is_named_by_its_kind(self):
        self.assertEqual(proposal.wording("some-kind", "staging", True)[0], "Auto-merge some-kind fixes in staging")
        self.assertEqual(proposal.wording("some-kind", "staging", False)[0], "Stop auto-merging some-kind fixes in staging")


class TestWords(unittest.TestCase):
    def test_turning_on_is_offered_in_dev_only(self):
        self.assertEqual(proposal.ON_ENVIRONMENTS, frozenset({"dev"}))

    def test_the_state_words(self):
        self.assertEqual((proposal.ON, proposal.OFF, proposal.PROPOSED, proposal.BLOCKED), ("on", "off", "proposed", "blocked"))


class TestEdited(unittest.TestCase):
    def test_on_with_no_file_writes_a_new_one(self):
        self.assertEqual(
            edit(None, True),
            (
                "# Which kube-agents fixes your pipeline may merge without a human review\n"
                "# https://kubeagents.dev/reference/automation-rules/\n"
                "# Nothing else merges unattended.\n"
                "version: 1\nautomerge:\n" + ALLOW_ADDED,
                None,
                "new rules file",
            ),
        )

    def test_on_adds_an_allow_rule(self):
        self.assertEqual(edit(EMPTY, True), ("version: 1\nautomerge:\n" + ALLOW_ADDED, None, "allow rule added"))

    def test_off_adds_a_deny_rule_under_the_switchs_note_and_keeps_the_allow(self):
        self.assertEqual(edit(ALLOWS, False), (ALLOWS + "  deny:\n" + SWITCH_DENY, None, "deny rule added"))

    def test_a_file_that_already_agrees_needs_no_pull_request(self):
        agrees = ".kube-agents/automation.yaml already allows it"
        differs = ".kube-agents/automation.yaml already does not allow it"
        self.assertEqual(edit(ALLOWS, True), (None, "on", agrees))
        for text in (EMPTY, DENIES, None):
            with self.subTest(text=text):
                self.assertEqual(edit(text, False), (None, "off", differs))

    def test_a_refused_file_blocks_with_its_reason(self):
        self.assertEqual(edit("version: 2\n", True), (None, "blocked", ".kube-agents/automation.yaml is refused (version: expected 1)"))
        refused = ar.Rules(status=ar.INVALID, error="larger than 65536 bytes")
        for on in (True, False):
            with self.subTest(on=on):
                self.assertEqual(
                    proposal.edited(refused, None, "no-pdb", "dev", on),
                    (None, "blocked", ".kube-agents/automation.yaml is refused (larger than 65536 bytes)"),
                )

    def test_a_persons_deny_rule_blocks_turning_on(self):
        blocked = (None, "blocked", ".kube-agents/automation.yaml denies no-pdb in dev; a person must remove that rule")
        self.assertEqual(edit(DENIES, True), blocked)
        # Beside the switch's own rule too: taking that one out leaves the person's.
        self.assertEqual(edit(DENIES + SWITCH_DENY, True), blocked)
        # In the form the switch writes, but with no note above it: still a person's.
        self.assertEqual(edit(ALLOWS + "  deny:\n" + UNNOTED_DENY, True), blocked)

    def test_a_take_out_that_would_also_drop_an_allow_rule_blocks(self):
        # The switch's note and rule copied into the allow list: the take-out would remove both.
        text = "version: 1\nautomerge:\n  allow:\n" + SWITCH_DENY + "  deny:\n" + SWITCH_DENY
        self.assertEqual(
            edit(text, True),
            (None, "blocked", ".kube-agents/automation.yaml denies no-pdb in dev; a person must remove that rule"),
        )

    def test_turning_back_on_takes_out_the_switchs_own_deny_rules(self):
        took_out = (ALLOWS + "  deny:\n", None, "switch's deny rule taken out")
        self.assertEqual(edit(ALLOWS + "  deny:\n" + SWITCH_DENY, True), took_out)
        self.assertEqual(edit(ALLOWS + "  deny:\n" + SWITCH_DENY + SWITCH_DENY, True), took_out)

    def test_turning_on_after_an_off_with_no_allow_also_adds_one(self):
        self.assertEqual(
            edit("version: 1\nautomerge:\n  deny:\n" + SWITCH_DENY, True),
            ("version: 1\nautomerge:\n  deny:\n" + ALLOW_ADDED, None, "switch's deny rule taken out, allow rule added"),
        )

    def test_the_line_ends_of_the_file_are_kept(self):
        crlf = ALLOWS.replace("\n", "\r\n")
        off = (crlf + "  deny:\r\n" + SWITCH_DENY.replace("\n", "\r\n"), None, "deny rule added")
        self.assertEqual(edit(crlf, False), off)
        self.assertEqual(edit(off[0], True), (crlf + "  deny:\r\n", None, "switch's deny rule taken out"))

    def test_a_layout_the_edit_cannot_add_to_blocks(self):
        self.assertEqual(
            edit("{version: 1}\n", True),
            (None, "blocked", "cannot add `automerge` to a flow-style .kube-agents/automation.yaml"),
        )

    def test_only_this_switchs_rules_are_taken_out(self):
        other = SWITCH_DENY.replace('"dev"', '"prod"')
        text = ALLOWS + "  deny:\n" + other + SWITCH_DENY
        self.assertEqual(proposal.without_switch_denies(text, "no-pdb", "dev"), (ALLOWS + "  deny:\n" + other, 1))
        self.assertEqual(proposal.without_switch_denies(DENIES, "no-pdb", "dev"), (DENIES, 0))
        # The note alone is not enough, and neither is the rule alone: the kind and the note both count.
        for kept in (UNNOTED_DENY, SWITCH_DENY.replace('"no-pdb"', '"*"')):
            with self.subTest(kept=kept):
                text = ALLOWS + "  deny:\n" + kept
                self.assertEqual(proposal.without_switch_denies(text, "no-pdb", "dev"), (text, 0))


if __name__ == "__main__":
    unittest.main()
