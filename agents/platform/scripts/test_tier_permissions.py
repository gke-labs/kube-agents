"""tier_permissions: the broker's reading of the operator's tier-permissions.json."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import tier_permissions

# The operator's render, which k8s-operator's TestTheTiersFileIsUnchangedByPermissions
# compares byte for byte.
OPERATOR_FIXTURE = Path(__file__).parent / "testdata" / "operator-tier-permissions.json"


class TierPermissionsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = os.path.join(directory, "tier-permissions.json")
        self.tiers = tier_permissions.TierPermissions(self.path)

    def write(self, text):
        # A new file each time, as a ConfigMap volume swaps its symlink.
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, self.path)

    def test_the_operators_file_parses(self):
        self.assertEqual(frozenset({"auditor", "sre"}), tier_permissions.parse_tier_names(OPERATOR_FIXTURE.read_bytes()))

    def test_bad_shapes_are_refused(self):
        for raw in (
            b"{", b"[]", b"{}", b'{"tiers":{}}', b'{"tiers":[{}]}', b'{"tiers":[{"name":""}]}', b'{"tiers":[1]}',
            b'{"tiers":[],"extra":1}',
            b'{"Tiers":[]}',
            b'{"tiers":[{"name":"x","Name":"y"}]}',
            b'{"tiers":[{"name":"x","name":"y"}]}',
            b'{"tiers":[{"name":"a"},{"name":"a"}]}',
            b'{"tiers":[{"name":"a","kubernetes":{"rules":[{"apigroups":[""]}]}}]}',
            b'{"tiers":[{"name":"a","kubernetes":{"rules":[],"namespaces":[]}}]}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                tier_permissions.parse_tier_names(raw)

    def test_no_path_narrows_nothing(self):
        self.assertFalse(tier_permissions.TierPermissions("").decide("read").refused)
        self.assertFalse(tier_permissions.TierPermissions("").decide(None).refused)

    def test_the_decision_follows_the_file(self):
        self.assertFalse(self.tiers.decide("read").refused, "a missing file narrows nothing")
        self.write("{not json")
        self.assertTrue(self.tiers.decide("oncall").refused, "a bad file with nothing loaded refuses every tier")
        self.write('{"tiers":[{"name":"read","hash":"h","kubernetes":{"rules":[]}}]}')
        self.assertTrue(self.tiers.decide("read").refused)
        self.assertFalse(self.tiers.decide("oncall").refused)
        self.assertTrue(self.tiers.decide(None).refused, "a task naming no tier is refused while any is narrowed")
        with self.assertLogs(tier_permissions.LOGGER, logging.WARNING) as logs:
            self.write("{not json")
            self.assertTrue(self.tiers.decide("read").refused, "a bad file keeps the last good one")
            self.assertFalse(self.tiers.decide("oncall").refused)
        self.assertIn(tier_permissions.FAILED_MESSAGE, logs.output[0])

    def test_a_file_too_deep_to_parse_fails_closed(self):
        # json raises RecursionError, not ValueError, past Python's recursion limit.
        self.write("[" * 200000)
        self.assertTrue(self.tiers.decide("read").refused)
        self.assertTrue(self.tiers.decide("read").refused, "the same bad file must stay refused")

    def test_a_file_that_goes_away_is_logged_once(self):
        self.write('{"tiers":[{"name":"read","hash":"h","kubernetes":{"rules":[]}}]}')
        self.assertTrue(self.tiers.decide("read").refused)
        os.remove(self.path)
        with self.assertLogs(tier_permissions.LOGGER, logging.WARNING) as logs:
            self.assertFalse(self.tiers.decide("read").refused)
            self.assertFalse(self.tiers.decide("read").refused)
            tier_permissions.LOGGER.warning("sentinel")
        removed = [line for line in logs.output if tier_permissions.REMOVED_MESSAGE in line]
        self.assertEqual(1, len(removed), logs.output)


if __name__ == "__main__":
    unittest.main()
