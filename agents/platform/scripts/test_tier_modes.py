"""The tiers-file reader, held to the Go reader by the shared fixtures."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import tier_modes  # noqa: E402

# Loaded by a2a/capability's TestTierFileFixtures too: one copy, the contract
# between the two readers.
FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "capability" / "testdata" / "tier_file_fixtures.json"


class TiersFileCase(unittest.TestCase):
    """A temporary tiers file named by A2A_TIERS_FILE for each test."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "tiers.json")
        env = patch.dict(os.environ, {tier_modes.TIERS_FILE_ENV: self.path})
        env.start()
        self.addCleanup(env.stop)

    def write(self, content: bytes | str) -> None:
        if isinstance(content, str):
            content = content.encode("utf-8")
        # A fresh file each time, as the kubelet's symlink swap gives one.
        tmp = self.path + ".new"
        with open(tmp, "wb") as f:
            f.write(content)
        os.replace(tmp, self.path)


class ParityTest(TiersFileCase):
    """Every fixture case gives every tier it lists the mode Go gives it."""

    def test_every_case_classifies_as_go_does(self):
        doc = json.loads(FIXTURES.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(doc["cases"]), 30)
        for case in doc["cases"]:
            with self.subTest(case=case["name"]):
                if os.path.exists(self.path):
                    os.remove(self.path)
                if not case.get("missing"):
                    if "file_base64" in case:
                        self.write(base64.b64decode(case["file_base64"]))
                    else:
                        self.write(case["file"])
                self.assertTrue(case["modes"])
                for tier, want in case["modes"].items():
                    self.assertEqual(want, tier_modes.tier_mode(tier), f"tier {tier!r}")


class TierModeTest(TiersFileCase):
    def test_the_built_ins_answer_with_no_file(self):
        with patch.dict(os.environ, {tier_modes.TIERS_FILE_ENV: ""}):
            self.assertEqual("unattended", tier_modes.tier_mode("unattended"))
            self.assertEqual("interactive", tier_modes.tier_mode("read"))
            self.assertIsNone(tier_modes.tier_mode("nightly"))
            self.assertIsNone(tier_modes.tier_mode("platform"))
        os.environ.pop(tier_modes.TIERS_FILE_ENV)
        self.assertEqual("unattended", tier_modes.tier_mode("unattended"))
        self.assertIsNone(tier_modes.tier_mode("nightly"))

    def test_a_non_string_tier_has_no_mode(self):
        self.write('{"tiers":[{"name":"nightly","mode":"unattended"}]}')
        for tier in (None, 1, b"nightly", ["nightly"]):
            with self.subTest(tier=tier):
                self.assertIsNone(tier_modes.tier_mode(tier))

    def test_an_edit_is_picked_up(self):
        self.write('{"tiers":[{"name":"nightly","mode":"unattended"}]}')
        self.assertEqual("unattended", tier_modes.tier_mode("nightly"))
        self.write('{"tiers":[{"name":"oncall","mode":"interactive"}]}')
        self.assertIsNone(tier_modes.tier_mode("nightly"))
        self.assertEqual("interactive", tier_modes.tier_mode("oncall"))
        self.write("not json")
        self.assertIsNone(tier_modes.tier_mode("oncall"))
        os.remove(self.path)
        self.assertIsNone(tier_modes.tier_mode("oncall"))
        self.assertEqual("unattended", tier_modes.tier_mode("unattended"))

    def test_an_unchanged_file_is_read_once(self):
        self.write('{"tiers":[{"name":"nightly","mode":"unattended"}]}')
        real_open = open
        reads = []

        def counting_open(path, *args, **kwargs):
            if path == self.path:
                reads.append(path)
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", counting_open):
            for _ in range(5):
                self.assertEqual("unattended", tier_modes.tier_mode("nightly"))
        self.assertLessEqual(len(reads), 1)

    def test_an_unreadable_file_is_the_built_ins(self):
        os.mkdir(self.path)
        self.assertIsNone(tier_modes.tier_mode("nightly"))
        self.assertEqual("unattended", tier_modes.tier_mode("unattended"))


class ParseTest(unittest.TestCase):
    def test_load_tiers_never_returns_a_built_in_or_legacy_tier(self):
        modes = tier_modes.load_tiers(
            [("read", "unattended"), ("unattended", "interactive"), ("platform", "interactive"), ("nightly", "unattended")]
        )
        self.assertEqual({"nightly": "unattended"}, modes)

    def test_a_refused_file_raises(self):
        for raw in (b"", b"[]", b'{"tiers":[]}{}', b'{"x":1}', b'{"tiers":[{"name":1}]}', b'{"tiers":Infinity}'):
            with self.subTest(raw=raw), self.assertRaises(tier_modes.TierFileError):
                tier_modes.parse_tier_file(raw)


if __name__ == "__main__":
    unittest.main()
