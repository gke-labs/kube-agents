"""Tests for findings_key: the key derived from the Session KV key, and the three rules of that form."""

import hashlib
import hmac
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import findings_key

KEY = "test-session-kv-key"
# What a derivation with no guard would give for an empty key: a value anyone can compute.
HMAC_OF_AN_EMPTY_KEY = hmac.new(b"", b"kube-agents-findings-key-v1", hashlib.sha256).hexdigest()


class DeriveTest(unittest.TestCase):
    def test_an_empty_key_gives_no_findings_key(self):
        for empty in ("", "   ", "\t\n", None):
            with self.subTest(key=empty):
                self.assertEqual(findings_key.derive(empty), "")

    def test_the_key_is_the_labelled_hmac_of_the_session_kv_key(self):
        expected = hmac.new(KEY.encode("utf-8"), b"kube-agents-findings-key-v1", hashlib.sha256).hexdigest()
        self.assertEqual(findings_key.derive(KEY), expected)

    def test_the_findings_key_is_not_the_session_kv_key(self):
        self.assertNotEqual(findings_key.derive(KEY), KEY)
        self.assertNotIn(KEY, findings_key.derive(KEY))

    def test_the_two_keys_change_together(self):
        self.assertEqual(findings_key.derive(KEY), findings_key.derive(KEY))
        self.assertNotEqual(findings_key.derive(KEY), findings_key.derive(KEY + "-rotated"))

    def test_surrounding_space_is_dropped_as_session_kv_drops_it(self):
        # session_kv_server._expected_api_key strips the variable, so both ends
        # must derive from the stripped value or they would disagree.
        self.assertEqual(findings_key.derive(f"  {KEY}\n"), findings_key.derive(KEY))

    def test_a_non_ascii_key_derives(self):
        self.assertEqual(len(findings_key.derive("clé-ключ")), 64)


class MatchesTest(unittest.TestCase):
    def test_the_findings_key_of_the_session_kv_key_matches(self):
        self.assertTrue(findings_key.matches(findings_key.derive(KEY), KEY))
        self.assertTrue(findings_key.matches(findings_key.derive(KEY), f" {KEY}\n"))

    def test_another_key_does_not_match(self):
        for presented in (KEY, "not-the-key", findings_key.derive(KEY + "-rotated"), findings_key.derive(KEY)[:-1], ""):
            with self.subTest(presented=presented):
                self.assertFalse(findings_key.matches(presented, KEY))

    def test_nothing_matches_an_empty_session_kv_key(self):
        for empty in ("", "  ", None):
            for presented in (HMAC_OF_AN_EMPTY_KEY, "", "anything"):
                with self.subTest(key=empty, presented=presented):
                    self.assertFalse(findings_key.matches(presented, empty))

    def test_a_non_ascii_presented_key_is_no_match_rather_than_a_crash(self):
        self.assertFalse(findings_key.matches("café", KEY))


if __name__ == "__main__":
    unittest.main()
