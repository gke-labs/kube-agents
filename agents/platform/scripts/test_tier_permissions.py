"""tier_permissions: the broker's reading of the operator's tier-permissions.json."""

from __future__ import annotations

import base64
import json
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
# Inputs both readers must refuse: each a "json" text or "base64" bytes.
MALFORMED_FIXTURE = Path(__file__).parent / "testdata" / "malformed-tier-permissions.json"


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

    def test_malformed_files_are_refused(self):
        # kube-proxy's TestTheTierTableIsReadStrictly reads the same inputs and
        # refuses each, so the two readers agree on every one of them.
        cases = json.loads(MALFORMED_FIXTURE.read_text(encoding="utf-8"))
        self.assertGreater(len(cases), 40)
        for case in cases:
            raw = base64.b64decode(case["base64"]) if "base64" in case else case["json"].encode("utf-8")
            with self.subTest(case["why"]), self.assertRaises(ValueError):
                tier_permissions.parse_tier_names(raw)

    def test_json_constants_are_refused_as_json(self):
        # Every value has its type checked too, which would refuse a float, so
        # this checks the parse itself refuses the constants, as Go's does.
        for constant in ("NaN", "Infinity", "-Infinity"):
            raw = ('{"tiers":[{"name":"read","hash":%s}]}' % constant).encode()
            with self.subTest(constant), self.assertRaisesRegex(ValueError, f"^{constant} isn't JSON$"):
                tier_permissions.parse_tier_names(raw)

    def test_every_field_of_the_operators_shape_parses(self):
        raw = (
            b'{"tiers":[{"name":"a","hash":"h","error":"e","kubernetes":{"rules":[{"apiGroups":[""],'
            b'"resources":["pods"],"resourceNames":["web"],"verbs":["get"]}]}},{"name":"b"}]}'
        )
        self.assertEqual(frozenset({"a", "b"}), tier_permissions.parse_tier_names(raw))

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
