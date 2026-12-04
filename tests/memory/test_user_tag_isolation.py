#!/usr/bin/env python3
"""The scope tag is the isolation boundary, so two people cannot share one.

``user:<id>`` on every fact is the whole of what keeps one person's memories out
of another's recall — there is one bank, and the tag filter is the only thing
narrowing it. The readable half of that tag is produced by a lossy sanitizer
(everything outside ``[A-Za-z0-9_-]`` collapses to a dash), and identities are
email-shaped, so punctuation — exactly what the sanitizer destroys — is what
distinguishes many of them. A collision would be a two-way leak: A recalls B's
private memories, and A's turns retain under B's name.

This locks down the digest that prevents it, the empty-identity case that must
*not* get a digest (it has to stay falsy so the provider fails closed on personal
memory), and the parity between the provider's sanitizer and the copy in
``memory_file_import.py`` — the migration files entries under the tag the
provider later reads them back with, so a drift between the two strands every
migrated memory silently.

Standalone unittest suite. See ``test_recall_reporting.py`` for how to
run it.

    HERMES_ROOT=~/git/hermes-agent python3 tests/memory/test_user_tag_isolation.py
"""

from contextlib import closing
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HERMES = os.environ.get("HERMES_ROOT") or "/opt/hermes"
if os.path.isdir(_HERMES):
    sys.path.insert(0, _HERMES)
sys.path.insert(0, os.path.join(_REPO, "agents", "chat", "plugins", "memory"))
sys.path.insert(0, os.path.join(_REPO, "agents", "chat", "scripts"))
_GATEWAY_GOLDEN = os.path.join(_REPO, "a2a", "usermemory", "testdata", "user_tags.json")

try:
    from . import _stubs  # noqa: F401
except (ImportError, ValueError):
    import _stubs  # type: ignore # noqa: F401

import memory_file_import as mfi  # noqa: E402
from kube_agents_memory import (  # noqa: E402
    NO_IDENTITY_NOTICE,
    SHARED_SESSION_NOTICE,
    USER_TAG_PREFIX,
    KubeAgentsMemoryProvider,
    sanitize_user_id,
)
from kube_agents_memory import client as kam_client  # noqa: E402

# Pairs that the readable half alone maps onto one string. All are plausible
# addresses, not adversarial input: the first two differ by one separator, the
# third moves a dot across the '@'.
COLLIDING = [
    ("alice.smith@corp.example", "alice-smith@corp.example"),
    ("alice+dev@corp.example", "alice/dev@corp.example"),
    ("alice@eng.corp.example", "alice.eng@corp.example"),
]


class TestUserTagIsolation(unittest.TestCase):
    def test_the_readable_half_really_does_collide(self):
        """Without this the rest of the file would be testing nothing."""
        for left, right in COLLIDING:
            readable = lambda s: sanitize_user_id(s).rsplit("_", 1)[0]  # noqa: E731
            self.assertEqual(readable(left), readable(right), (left, right))

    def test_colliding_identities_get_different_tags(self):
        for left, right in COLLIDING:
            self.assertNotEqual(sanitize_user_id(left), sanitize_user_id(right), (left, right))

    def test_the_tag_stays_readable(self):
        """A digest-only tag would make the bank unauditable by a person."""
        tag = sanitize_user_id("alice.smith@corp.example")
        self.assertTrue(tag.startswith("alice-smith-corp-example_"), tag)
        self.assertTrue(tag.endswith(hashlib.sha256(b"alice.smith@corp.example").hexdigest()[:12]), tag)

    def test_the_same_identity_always_gets_the_same_tag(self):
        """Not a session nonce — yesterday's memories have to come back today."""
        self.assertEqual(sanitize_user_id("alice@corp.example"), sanitize_user_id("alice@corp.example"))
        # Padding is a transport artefact, not a different person.
        self.assertEqual(sanitize_user_id("  alice@corp.example  "), sanitize_user_id("alice@corp.example"))

    def test_an_empty_identity_produces_no_tag(self):
        """Must stay falsy: ``initialize`` reads it as "nobody" and refuses."""
        for empty in ("", "   ", None):
            self.assertEqual(sanitize_user_id(empty), "", repr(empty))

    def test_an_identity_of_pure_punctuation_still_gets_a_tag(self):
        """Nothing readable survives, but the person is real and must be separable."""
        tag = sanitize_user_id("@@@")
        self.assertEqual(tag, hashlib.sha256(b"@@@").hexdigest()[:12], tag)
        self.assertNotEqual(tag, sanitize_user_id("///"))

    def test_no_identity_still_fails_closed_on_personal_memory(self):
        """The digest must not have turned "nobody" into a valid-looking user."""
        p = KubeAgentsMemoryProvider()
        p.initialize("session-1", user_id="")
        self.assertEqual(p._user_tag, "", p._user_tag)
        self.assertEqual(p._personal_disabled_reason, NO_IDENTITY_NOTICE)

    def test_an_identity_becomes_the_tag_the_provider_scopes_on(self):
        p = KubeAgentsMemoryProvider()
        p.initialize("session-2", user_id="alice.smith@corp.example", chat_type="dm")
        self.assertEqual(p._user_tag, f"{USER_TAG_PREFIX}{sanitize_user_id('alice.smith@corp.example')}")
        self.assertEqual(p._personal_disabled_reason, "")

    def test_the_migration_script_agrees_with_the_provider(self):
        """Two copies of one algorithm; a drift strands every migrated memory."""
        for left, right in COLLIDING:
            for raw in (left, right):
                self.assertEqual(mfi.sanitize_user_id(raw), sanitize_user_id(raw), raw)
        for edge in ("", "   ", "@@@", "  alice@corp.example  ", "slackbot"):
            self.assertEqual(mfi.sanitize_user_id(edge), sanitize_user_id(edge), repr(edge))

    def test_the_gateway_tag_agrees_with_the_provider(self):
        """The A2A gateway builds the same tag in Go (a2a/usermemory); its golden
        file holds this function's outputs, and the Go test holds the Go side to
        the same file. A drift on either side splits one person into two."""
        with open(_GATEWAY_GOLDEN, encoding="utf-8") as f:
            cases = json.load(f)
        self.assertTrue(cases)
        for case in cases:
            raw = case["input"]
            self.assertEqual(sanitize_user_id(raw), case["sanitized"], repr(raw))
            want_tag = f"{USER_TAG_PREFIX}{case['sanitized']}" if case["sanitized"] else ""
            self.assertEqual(case["tag"], want_tag, repr(raw))

    def test_a2a_session_resolves_identity_and_chat_type_from_session_kv(self):
        """Under spec.mode: next, hermes-bridge records user_id and chat_type in session_kv.db."""
        with tempfile.TemporaryDirectory() as tmp:
            kv_db = os.path.join(tmp, "session_kv.db")
            state_db = os.path.join(tmp, "state.db")
            alice_hmac = "hmac:0123456789abcdef0123456789abcdef"
            with closing(sqlite3.connect(kv_db)) as conn, conn:
                conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
                conn.execute(
                    "INSERT INTO session_metadata (session_id, metadata) VALUES (?, ?)",
                    (
                        "a2a-ctx-dm",
                        json.dumps({
                            "conversation_route": {
                                "platform": "google_chat",
                                "conversation": "gchat:spaces/DM1",
                                "context_id": "ctx-dm",
                                "user_id": alice_hmac,
                                "chat_type": "dm",
                            }
                        }),
                    ),
                )
                conn.execute(
                    "INSERT INTO session_metadata (session_id, metadata) VALUES (?, ?)",
                    (
                        "a2a-ctx-group",
                        json.dumps({
                            "conversation_route": {
                                "platform": "google_chat",
                                "conversation": "gchat:spaces/SPACE1",
                                "context_id": "ctx-group",
                                "user_id": alice_hmac,
                                "chat_type": "group",
                            }
                        }),
                    ),
                )
            with closing(sqlite3.connect(state_db)) as conn, conn:
                conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT, model_config TEXT)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('a2a-ctx-dm', NULL, 'compression', NULL)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('20261021_cont', 'a2a-ctx-dm', NULL, NULL)")

            with patch.dict(os.environ, {"SESSION_KV_DB_PATH": kv_db, "HERMES_HOME": tmp}), \
                 patch.object(kam_client, "load_hindsight", return_value=None):
                p_dm = KubeAgentsMemoryProvider()
                p_dm.initialize("a2a-ctx-dm")
                self.assertEqual(p_dm._user_tag, f"{USER_TAG_PREFIX}{sanitize_user_id(alice_hmac)}")
                self.assertEqual(p_dm._personal_disabled_reason, "")
                self.assertFalse(p_dm._unattended)

                # Compressed continuation resolves the parent a2a-* session.
                p_cont = KubeAgentsMemoryProvider()
                p_cont.initialize("20261021_cont", hermes_home=tmp)
                self.assertEqual(p_cont._user_tag, f"{USER_TAG_PREFIX}{sanitize_user_id(alice_hmac)}")

                # Group conversation on A2A disables personal memory without thread_id.
                p_group = KubeAgentsMemoryProvider()
                p_group.initialize("a2a-ctx-group")
                self.assertEqual(p_group._user_tag, "")
                self.assertEqual(p_group._personal_disabled_reason, SHARED_SESSION_NOTICE)
                self.assertFalse(p_group._unattended)

                # Unattributable interactive A2A session (route missing) is NOT unattended.
                p_missing = KubeAgentsMemoryProvider()
                p_missing.initialize("a2a-ctx-missing")
                self.assertEqual(p_missing._user_tag, "")
                self.assertEqual(p_missing._personal_disabled_reason, NO_IDENTITY_NOTICE)
                self.assertFalse(p_missing._unattended)

    def test_branched_continuation_does_not_inherit_a2a_parent_route(self):
        """Only 'compression' parents inherit the originating a2a-* route."""
        with tempfile.TemporaryDirectory() as tmp:
            kv_db = os.path.join(tmp, "session_kv.db")
            state_db = os.path.join(tmp, "state.db")
            alice_hmac = "hmac:0123456789abcdef0123456789abcdef"
            with closing(sqlite3.connect(kv_db)) as conn, conn:
                conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
                conn.execute(
                    "INSERT INTO session_metadata (session_id, metadata) VALUES (?, ?)",
                    (
                        "a2a-ctx-dm",
                        json.dumps({
                            "conversation_route": {
                                "platform": "google_chat",
                                "conversation": "gchat:spaces/DM1",
                                "context_id": "ctx-dm",
                                "user_id": alice_hmac,
                                "chat_type": "dm",
                            }
                        }),
                    ),
                )
            with closing(sqlite3.connect(state_db)) as conn, conn:
                conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT, model_config TEXT)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('a2a-ctx-dm', NULL, 'branched', NULL)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('20261021_branch', 'a2a-ctx-dm', NULL, NULL)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('a2a-ctx-compressed', NULL, 'compression', NULL)")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('20261021_fork', 'a2a-ctx-compressed', NULL, '{\"_branched_from\": \"a2a-ctx-compressed\"}')")
                conn.execute("INSERT INTO sessions (id, parent_session_id, end_reason, model_config) VALUES ('20261021_delegate', 'a2a-ctx-compressed', NULL, '{\"_delegate_from\": \"a2a-ctx-compressed\"}')")
            with closing(sqlite3.connect(kv_db)) as conn, conn:
                conn.execute(
                    "INSERT INTO session_metadata (session_id, metadata) VALUES (?, ?)",
                    (
                        "a2a-ctx-compressed",
                        json.dumps({
                            "conversation_route": {
                                "platform": "google_chat",
                                "conversation": "gchat:spaces/DM2",
                                "context_id": "ctx-compressed",
                                "user_id": alice_hmac,
                                "chat_type": "dm",
                            }
                        }),
                    ),
                )

            with patch.dict(os.environ, {"SESSION_KV_DB_PATH": kv_db, "HERMES_HOME": tmp}), \
                 patch.object(kam_client, "load_hindsight", return_value=None):
                p_branch = KubeAgentsMemoryProvider()
                p_branch.initialize("20261021_branch", hermes_home=tmp)
                self.assertEqual(p_branch._user_tag, "")
                self.assertEqual(p_branch._personal_disabled_reason, NO_IDENTITY_NOTICE)

                p_fork = KubeAgentsMemoryProvider()
                p_fork.initialize("20261021_fork", hermes_home=tmp)
                self.assertEqual(p_fork._user_tag, "")

                p_del = KubeAgentsMemoryProvider()
                p_del.initialize("20261021_delegate", hermes_home=tmp)
                self.assertEqual(p_del._user_tag, "")

                p_spoof = KubeAgentsMemoryProvider()
                p_spoof.initialize("api-attacker-session", gateway_session_key="a2a-ctx-dm", hermes_home=tmp)
                self.assertEqual(p_spoof._user_tag, "")

    def test_non_a2a_interactive_and_unattended_prongs_and_default_user_id(self):
        """Verify non-A2A interactive prongs (`chat_type='dm'`, `platform='slack'`),
        unattended cron/watcher sessions, and `user_id='default'` normalization.
        """
        with patch.object(kam_client, "load_hindsight", return_value=None):
            # Non-A2A interactive DM with missing user_id -> _unattended is False.
            p_dm = KubeAgentsMemoryProvider()
            p_dm.initialize("20261021_dm", user_id="", chat_type="dm")
            self.assertEqual(p_dm._user_tag, "")
            self.assertEqual(p_dm._personal_disabled_reason, NO_IDENTITY_NOTICE)
            self.assertFalse(p_dm._unattended)

            # Non-A2A interactive platform session with missing user_id -> _unattended is False.
            p_plat = KubeAgentsMemoryProvider()
            p_plat.initialize("20261021_slack", user_id="", platform="slack")
            self.assertEqual(p_plat._user_tag, "")
            self.assertEqual(p_plat._personal_disabled_reason, NO_IDENTITY_NOTICE)
            self.assertFalse(p_plat._unattended)

            # Non-A2A cron/watcher session with no user_id, chat_type, or platform -> _unattended is True.
            p_cron = KubeAgentsMemoryProvider()
            p_cron.initialize("cron-platform-audit-2026-10-21", user_id="")
            self.assertEqual(p_cron._user_tag, "")
            self.assertEqual(p_cron._personal_disabled_reason, NO_IDENTITY_NOTICE)
            self.assertTrue(p_cron._unattended)

            # user_id="default" is normalized to empty rather than hashed into a shared tag.
            p_def = KubeAgentsMemoryProvider()
            p_def.initialize("a2a-ctx-no-route", user_id="default")
            self.assertEqual(p_def._user_tag, "")
            self.assertEqual(p_def._personal_disabled_reason, NO_IDENTITY_NOTICE)
            self.assertFalse(p_def._unattended)


if __name__ == "__main__":
    unittest.main()
