"""Tests for findings_key: the three keys derived from the Session KV key, and the three rules of that form."""

import hashlib
import hmac
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import findings_key

KEY = "test-session-kv-key"
# What a derivation with no guard would give for an empty key: a value anyone can compute.
HMAC_OF_AN_EMPTY_KEY = hmac.new(b"", b"kube-agents-findings-key-v1", hashlib.sha256).hexdigest()
EVENTS_HMAC_OF_AN_EMPTY_KEY = hmac.new(b"", b"kube-agents-events-key-v1", hashlib.sha256).hexdigest()
RECORD_INSERT_HMAC_OF_AN_EMPTY_KEY = hmac.new(b"", b"kube-agents-record-insert-key-v1", hashlib.sha256).hexdigest()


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


class EventsKeyTest(unittest.TestCase):
    """The events key: the same form as the findings key, under its own label, and never the findings key."""

    def test_an_empty_key_gives_no_events_key(self):
        for empty in ("", "   ", "\t\n", None):
            with self.subTest(key=empty):
                self.assertEqual(findings_key.derive_events(empty), "")

    def test_the_key_is_the_hmac_of_the_session_kv_key_under_its_own_label(self):
        expected = hmac.new(KEY.encode("utf-8"), b"kube-agents-events-key-v1", hashlib.sha256).hexdigest()
        self.assertEqual(findings_key.derive_events(KEY), expected)
        self.assertNotEqual(findings_key.EVENTS_LABEL, findings_key.LABEL)

    def test_the_events_key_is_neither_the_session_kv_key_nor_the_findings_key(self):
        events = findings_key.derive_events(KEY)
        self.assertNotIn(KEY, events)
        self.assertNotEqual(events, findings_key.derive(KEY))
        self.assertNotEqual(findings_key.derive_events(f" {KEY}\n"), KEY)

    def test_the_findings_key_is_unchanged_by_the_events_key(self):
        """The findings key a listener of an earlier release sends is the key Session KV still derives."""
        self.assertEqual(
            findings_key.derive(KEY), hmac.new(KEY.encode("utf-8"), findings_key.LABEL, hashlib.sha256).hexdigest()
        )
        self.assertEqual(findings_key.LABEL, b"kube-agents-findings-key-v1")

    def test_the_keys_change_together(self):
        self.assertNotEqual(findings_key.derive_events(KEY), findings_key.derive_events(KEY + "-rotated"))
        self.assertEqual(findings_key.derive_events(f"  {KEY}\n"), findings_key.derive_events(KEY))

    def test_only_the_events_key_matches_the_events_key(self):
        self.assertTrue(findings_key.matches_events(findings_key.derive_events(KEY), KEY))
        for presented in (
            KEY,
            findings_key.derive(KEY),
            findings_key.derive_events(KEY + "-rotated"),
            findings_key.derive_events(KEY)[:-1],
            "",
            "café",
        ):
            with self.subTest(presented=presented):
                self.assertFalse(findings_key.matches_events(presented, KEY))
        # And the other way: the events key is no findings key.
        self.assertFalse(findings_key.matches(findings_key.derive_events(KEY), KEY))

    def test_nothing_matches_the_events_key_of_an_empty_session_kv_key(self):
        for empty in ("", "  ", None):
            for presented in (EVENTS_HMAC_OF_AN_EMPTY_KEY, HMAC_OF_AN_EMPTY_KEY, "", "anything"):
                with self.subTest(key=empty, presented=presented):
                    self.assertFalse(findings_key.matches_events(presented, empty))


class RecordInsertKeyTest(unittest.TestCase):
    """The record insert key: the same form as the two other derived keys, under its own label, and never one of them."""

    def test_an_empty_key_gives_no_record_insert_key(self):
        for empty in ("", "   ", "\t\n", None):
            with self.subTest(key=empty):
                self.assertEqual(findings_key.derive_record_insert(empty), "")

    def test_the_key_is_the_hmac_of_the_session_kv_key_under_its_own_label(self):
        expected = hmac.new(KEY.encode("utf-8"), b"kube-agents-record-insert-key-v1", hashlib.sha256).hexdigest()
        self.assertEqual(findings_key.derive_record_insert(KEY), expected)
        self.assertNotIn(findings_key.RECORD_INSERT_LABEL, (findings_key.LABEL, findings_key.EVENTS_LABEL))

    def test_the_record_insert_key_is_no_other_key(self):
        record_insert = findings_key.derive_record_insert(KEY)
        self.assertNotIn(KEY, record_insert)
        self.assertNotIn(record_insert, (findings_key.derive(KEY), findings_key.derive_events(KEY)))
        self.assertNotEqual(findings_key.derive_record_insert(f" {KEY}\n"), KEY)

    def test_the_two_other_keys_are_unchanged_by_the_record_insert_key(self):
        """The keys a listener of an earlier release sends are the keys Session KV still derives."""
        self.assertEqual((findings_key.LABEL, findings_key.EVENTS_LABEL), (b"kube-agents-findings-key-v1", b"kube-agents-events-key-v1"))
        for derive, label in ((findings_key.derive, findings_key.LABEL), (findings_key.derive_events, findings_key.EVENTS_LABEL)):
            with self.subTest(label=label):
                self.assertEqual(derive(KEY), hmac.new(KEY.encode("utf-8"), label, hashlib.sha256).hexdigest())

    def test_the_keys_change_together(self):
        self.assertNotEqual(findings_key.derive_record_insert(KEY), findings_key.derive_record_insert(KEY + "-rotated"))
        self.assertEqual(findings_key.derive_record_insert(f"  {KEY}\n"), findings_key.derive_record_insert(KEY))

    def test_only_the_record_insert_key_matches_the_record_insert_key(self):
        self.assertTrue(findings_key.matches_record_insert(findings_key.derive_record_insert(KEY), KEY))
        for presented in (
            KEY,
            findings_key.derive(KEY),
            findings_key.derive_events(KEY),
            findings_key.derive_record_insert(KEY + "-rotated"),
            findings_key.derive_record_insert(KEY)[:-1],
            "",
            "café",
        ):
            with self.subTest(presented=presented):
                self.assertFalse(findings_key.matches_record_insert(presented, KEY))
        # And the other way: the record insert key is no findings key and no events key.
        self.assertFalse(findings_key.matches(findings_key.derive_record_insert(KEY), KEY))
        self.assertFalse(findings_key.matches_events(findings_key.derive_record_insert(KEY), KEY))

    def test_nothing_matches_the_record_insert_key_of_an_empty_session_kv_key(self):
        for empty in ("", "  ", None):
            for presented in (RECORD_INSERT_HMAC_OF_AN_EMPTY_KEY, HMAC_OF_AN_EMPTY_KEY, "", "anything"):
                with self.subTest(key=empty, presented=presented):
                    self.assertFalse(findings_key.matches_record_insert(presented, empty))


class ListenerStartTest(unittest.TestCase):
    """The start form: `findings_key.py <command>` runs the command without the Session KV key."""

    def test_the_listener_environment_has_the_three_keys_and_not_the_session_kv_key(self):
        environ = {
            findings_key.SESSION_KV_AUTH_ENV: KEY,
            "PATH": "/bin",
            findings_key.LISTENER_KEY_ENV: "set-by-a-cr",
            findings_key.LISTENER_EVENTS_KEY_ENV: "set-by-a-cr",
            findings_key.LISTENER_RECORD_INSERT_KEY_ENV: "set-by-a-cr",
        }
        child = findings_key.listener_environment(environ)
        self.assertEqual(
            child,
            {
                "PATH": "/bin",
                findings_key.LISTENER_KEY_ENV: findings_key.derive(KEY),
                findings_key.LISTENER_EVENTS_KEY_ENV: findings_key.derive_events(KEY),
                findings_key.LISTENER_RECORD_INSERT_KEY_ENV: findings_key.derive_record_insert(KEY),
            },
        )
        self.assertNotIn(KEY, child.values())
        self.assertEqual(environ[findings_key.SESSION_KV_AUTH_ENV], KEY)

    def test_the_two_key_names_are_the_listeners(self):
        self.assertEqual(findings_key.LISTENER_EVENTS_KEY_ENV, "FINDINGS_LISTENER_EVENTS_API_KEY")
        self.assertNotEqual(findings_key.LISTENER_EVENTS_KEY_ENV, findings_key.LISTENER_KEY_ENV)

    def test_the_record_insert_key_name_is_the_listeners(self):
        self.assertEqual(findings_key.LISTENER_RECORD_INSERT_KEY_ENV, "FINDINGS_LISTENER_RECORD_INSERT_API_KEY")
        self.assertNotIn(
            findings_key.LISTENER_RECORD_INSERT_KEY_ENV, (findings_key.LISTENER_KEY_ENV, findings_key.LISTENER_EVENTS_KEY_ENV)
        )

    def test_an_empty_session_kv_key_gives_no_listener_environment(self):
        for environ in ({}, {findings_key.SESSION_KV_AUTH_ENV: ""}, {findings_key.SESSION_KV_AUTH_ENV: "  "}):
            with self.subTest(environ=environ):
                self.assertIsNone(findings_key.listener_environment(environ))

    def test_no_command_starts_nothing(self):
        with mock.patch.object(findings_key.os, "execvpe") as execvpe, mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(findings_key.main(["findings_key.py"]), findings_key.EXIT_USAGE)
        execvpe.assert_not_called()

    def test_an_empty_session_kv_key_starts_nothing(self):
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {findings_key.SESSION_KV_AUTH_ENV: ""}),
            mock.patch.object(findings_key.os, "execvpe") as execvpe,
            mock.patch.object(sys, "stderr", stderr),
        ):
            self.assertEqual(findings_key.main(["findings_key.py", "listener"]), findings_key.EXIT_NO_KEY)
        execvpe.assert_not_called()
        self.assertIn("nothing is started", stderr.getvalue())

    def test_the_command_runs_in_place_without_the_session_kv_key(self):
        """A real start: the program that runs is the command, and it prints what its environment has."""
        program = (
            "import os, sys; sys.path.insert(0, sys.argv[1]); import findings_key as k; "
            "print(k.SESSION_KV_AUTH_ENV in os.environ, "
            "os.environ.get(k.LISTENER_KEY_ENV) == k.derive(sys.argv[2]), "
            "os.environ.get(k.LISTENER_EVENTS_KEY_ENV) == k.derive_events(sys.argv[2]), "
            "os.environ.get(k.LISTENER_RECORD_INSERT_KEY_ENV) == k.derive_record_insert(sys.argv[2]), os.environ.get('KEPT'))"
        )
        scripts = str(Path(__file__).resolve().parent)
        result = subprocess.run(
            [sys.executable, str(Path(scripts) / "findings_key.py"), sys.executable, "-c", program, scripts, KEY],
            env={**os.environ, findings_key.SESSION_KV_AUTH_ENV: KEY, "KEPT": "kept"},
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "False True True True kept"), result.stderr)

    def test_a_real_start_with_an_empty_key_runs_no_command(self):
        scripts = Path(__file__).resolve().parent
        result = subprocess.run(
            [sys.executable, str(scripts / "findings_key.py"), sys.executable, "-c", "print('started')"],
            env={**os.environ, findings_key.SESSION_KV_AUTH_ENV: ""},
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual((result.returncode, result.stdout), (findings_key.EXIT_NO_KEY, ""))


if __name__ == "__main__":
    unittest.main()
