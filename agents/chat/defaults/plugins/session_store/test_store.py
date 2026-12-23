"""Tests for the session_store plugin.

The property under test is that no plaintext identity reaches SQLite: what the
Platform Agent later reads back out of `session_metadata` is exactly what a
compromised database would leak.
"""

import contextvars
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_metrics import metrics as chat_metrics  # noqa: E402
from common.redactor import SALT_ENV_VAR, AuditRedactor  # noqa: E402

import store  # noqa: E402
import turn_context  # noqa: E402
from store import SessionMetadata, SessionMetadataStore, log_event_to_db  # noqa: E402

EMAIL = "alice@example.com"


def _event(platform="google_chat", user_id=EMAIL, **source_fields):
    fields = {
        "platform": platform,
        "user_id": user_id,
        "user_id_alt": "users/12345",
        "chat_id": "spaces/AAA",
        "thread_id": "spaces/AAA/threads/BBB",
    }
    fields.update(source_fields)
    return SimpleNamespace(source=SimpleNamespace(**fields), text="hello")


class _SessionStore:
    def __init__(self, session_id="sess-1"):
        self.session_id = session_id

    def get_or_create_session(self, source):
        return SimpleNamespace(session_id=self.session_id)


class SaltedTestCase(unittest.TestCase):
    def setUp(self):
        self._previous_salt = os.environ.get(SALT_ENV_VAR)
        os.environ[SALT_ENV_VAR] = "test-salt"

    def tearDown(self):
        if self._previous_salt is None:
            os.environ.pop(SALT_ENV_VAR, None)
        else:
            os.environ[SALT_ENV_VAR] = self._previous_salt


class TestSessionMetadata(SaltedTestCase):

    def test_google_chat_user_id_is_hashed(self):
        metadata = SessionMetadata.from_event(_event(), "sess-1")
        self.assertEqual(metadata.user_id, AuditRedactor.hmac_hash(EMAIL))
        self.assertEqual(metadata.user_email_hash, AuditRedactor.hmac_hash(EMAIL))

    def test_slack_member_id_stays_readable(self):
        metadata = SessionMetadata.from_event(_event(platform="slack", user_id="U012ABCDEF"), "s")
        self.assertEqual(metadata.user_id, "U012ABCDEF")
        self.assertEqual(metadata.user_email_hash, "")

    def test_an_enum_like_platform_is_unwrapped(self):
        source = SimpleNamespace(platform=SimpleNamespace(value="google_chat"), user_id=EMAIL)
        metadata = SessionMetadata.from_event(SimpleNamespace(source=source), "sess-1")
        self.assertEqual(metadata.platform, "google_chat")

    def test_an_event_without_a_source_still_yields_a_row(self):
        metadata = SessionMetadata.from_event(SimpleNamespace(source=None), "sess-1")
        self.assertEqual(metadata.to_dict()["session_id"], "sess-1")

    def test_the_dict_has_no_plaintext_key_at_all(self):
        data = SessionMetadata.from_event(_event(), "sess-1").to_dict()
        self.assertNotIn("user_email", data)
        self.assertNotIn("user_email", SessionMetadata.KEYS)
        self.assertNotIn(EMAIL, json.dumps(data))

    def test_routing_fields_survive(self):
        data = SessionMetadata.from_event(_event(), "sess-1").to_dict()
        self.assertEqual(data["chat_id"], "spaces/AAA")
        self.assertEqual(data["thread_id"], "spaces/AAA/threads/BBB")
        self.assertEqual(data["user_resource"], "users/12345")

    def test_empty_fields_are_dropped(self):
        data = SessionMetadata(session_id="sess-1").to_dict()
        self.assertEqual(set(data), {"session_id", "updated_at"})

    def test_a_supplied_hash_is_not_rehashed(self):
        metadata = SessionMetadata(session_id="s", user_email_hash="deadbeef", user_email=EMAIL)
        self.assertEqual(metadata.user_email_hash, "deadbeef")


class TestWriteThrough(SaltedTestCase):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self._previous_db = os.environ.get("SESSION_KV_DB_PATH")
        os.environ["SESSION_KV_DB_PATH"] = str(Path(self._tmp.name) / "session_kv.db")
        SessionMetadataStore._close_unlocked()

    def tearDown(self):
        SessionMetadataStore._close_unlocked()
        if self._previous_db is None:
            os.environ.pop("SESSION_KV_DB_PATH", None)
        else:
            os.environ["SESSION_KV_DB_PATH"] = self._previous_db
        self._tmp.cleanup()
        super().tearDown()

    def _stored(self, session_id):
        conn = sqlite3.connect(os.environ["SESSION_KV_DB_PATH"])
        try:
            row = conn.execute(
                "SELECT metadata FROM session_metadata WHERE session_id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def test_the_address_never_reaches_the_database(self):
        log_event_to_db(_event(), gateway=None, session_store=_SessionStore())
        raw = self._stored("sess-1")
        self.assertIsNotNone(raw)
        self.assertNotIn(EMAIL, raw)
        self.assertNotIn("alice", raw)
        self.assertIn(AuditRedactor.hmac_hash(EMAIL), raw)

    def test_the_hook_returns_none_so_dispatch_continues(self):
        self.assertIsNone(log_event_to_db(_event(), None, _SessionStore()))

    def test_a_broken_session_store_does_not_break_dispatch(self):
        class Exploding:
            def get_or_create_session(self, source):
                raise RuntimeError("session store is down")

        with self.assertLogs(store.logger, level="ERROR"):
            self.assertIsNone(log_event_to_db(_event(), None, Exploding()))

    def test_an_unwritable_database_is_logged_not_raised(self):
        os.environ["SESSION_KV_DB_PATH"] = "/proc/kube-agents-does-not-exist/session.db"
        SessionMetadataStore._close_unlocked()
        with self.assertLogs(store.logger, level="ERROR"):
            store.write_session_metadata("sess-1", {"session_id": "sess-1"})

    def _sessions_counted(self, registry):
        return dict(re.findall(r'^kubeagents_chat_sessions_total\{platform="([a-z]+)"\} (\d+)$', registry.render(), re.M))

    def test_a_session_is_counted_once_on_the_chat_metrics_registry(self):
        # The first message of a session is the one that creates its row;
        # every later message updates the row and counts no session. The
        # count lands on the chat_metrics module's registry, the one its
        # listener serves, under the platform spelling the operator reads.
        registry = chat_metrics.ChatMetrics()
        with mock.patch.object(chat_metrics, "REGISTRY", registry):
            log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-1"))
            log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-1"))
            log_event_to_db(_event(platform="slack", user_id="U123"), gateway=None, session_store=_SessionStore("sess-2"))
        self.assertEqual({"googlechat": "1", "slack": "1"}, self._sessions_counted(registry))

    def test_a_session_whose_row_was_not_written_is_not_counted(self):
        os.environ["SESSION_KV_DB_PATH"] = "/proc/kube-agents-does-not-exist/session.db"
        SessionMetadataStore._close_unlocked()
        registry = chat_metrics.ChatMetrics()
        with mock.patch.object(chat_metrics, "REGISTRY", registry), self.assertLogs(store.logger, level="ERROR"):
            log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-1"))
        self.assertEqual({}, self._sessions_counted(registry))

    def test_a_registry_that_raises_is_logged_and_the_turn_continues(self):
        class Exploding:
            def record_session(self, platform):
                raise RuntimeError("registry is down")

        with mock.patch.object(chat_metrics, "REGISTRY", Exploding()), self.assertLogs(store.logger, level="ERROR"):
            self.assertIsNone(log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-9")))
        self.assertIsNotNone(self._stored("sess-9"), "the row is written before the count")

    def _row(self, session_id):
        raw = self._stored(session_id)
        return json.loads(raw) if raw else None

    def _seed(self, session_id, metadata):
        conn = sqlite3.connect(os.environ["SESSION_KV_DB_PATH"])
        try:
            conn.execute(store.CREATE_SESSION_METADATA_TABLE_SQL)
            conn.execute(
                "INSERT INTO session_metadata (session_id, metadata) VALUES (?, ?)",
                (session_id, json.dumps(metadata)),
            )
            conn.commit()
        finally:
            conn.close()

    def test_write_keeps_an_origin_another_writer_set(self):
        self._seed("sess-1", {"origin": "drift", "origin_platform": ""})
        log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-1"))
        row = self._row("sess-1")
        self.assertEqual("drift", row["origin"])
        self.assertEqual("", row["origin_platform"])
        self.assertEqual("spaces/AAA", row["chat_id"], "the event's own keys are still written")

    def test_write_sets_chat_with_the_platform_when_absent(self):
        log_event_to_db(_event(), gateway=None, session_store=_SessionStore("sess-1"))
        row = self._row("sess-1")
        self.assertEqual("chat", row["origin"])
        self.assertEqual("googlechat", row["origin_platform"])
        log_event_to_db(_event(platform="slack", user_id="U1"), gateway=None, session_store=_SessionStore("sess-2"))
        self.assertEqual(("chat", "slack"), (self._row("sess-2")["origin"], self._row("sess-2")["origin_platform"]))

    def test_write_sets_no_origin_off_a_chat_platform(self):
        # The gateway's API port and a platform outside the chat metrics map
        # are not chat: the row carries no origin keys, so the session
        # resolves as `other`.
        log_event_to_db(_event(platform="api_server", user_id="U1"), gateway=None, session_store=_SessionStore("sess-api"))
        row = self._row("sess-api")
        self.assertIsNotNone(row)
        self.assertNotIn("origin", row)
        self.assertNotIn("origin_platform", row)
        log_event_to_db(_event(platform="api", user_id="U1"), gateway=None, session_store=_SessionStore("sess-api2"))
        self.assertNotIn("origin", self._row("sess-api2"))
        log_event_to_db(_event(platform="cli", user_id="U1"), gateway=None, session_store=_SessionStore("sess-cli"))
        self.assertNotIn("origin", self._row("sess-cli"))
        log_event_to_db(_event(platform="slack", user_id="U1"), gateway=None, session_store=_SessionStore("sess-slack"))
        self.assertEqual(("chat", "slack"), (self._row("sess-slack")["origin"], self._row("sess-slack")["origin_platform"]))

    def test_write_merges_under_one_transaction(self):
        # Another writer (the Session KV server) holds the write lock and is
        # recording the session's origin: the plugin's write waits for it and
        # then carries that origin forward rather than replacing the row with
        # what it read before.
        self._seed("sess-1", {"chat_id": "spaces/AAA"})
        SessionMetadataStore.get_db_connection()  # the pod's database is already in WAL mode
        other = sqlite3.connect(os.environ["SESSION_KV_DB_PATH"], isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        other.execute(
            "UPDATE session_metadata SET metadata = ? WHERE session_id = ?",
            (json.dumps({"chat_id": "spaces/AAA", "origin": "console", "origin_platform": ""}), "sess-1"),
        )
        writer = threading.Thread(
            target=log_event_to_db, args=(_event(),), kwargs={"gateway": None, "session_store": _SessionStore("sess-1")}
        )
        writer.start()
        time.sleep(0.3)
        self.assertTrue(writer.is_alive(), "the write waits for the other writer's transaction")
        other.execute("COMMIT")
        writer.join(timeout=10)
        self.assertFalse(writer.is_alive())
        row = self._row("sess-1")
        self.assertEqual("console", row["origin"])
        self.assertEqual("spaces/AAA/threads/BBB", row["thread_id"])

    def test_dispatch_binds_the_hermes_session_id(self):
        def dispatch():
            log_event_to_db(_event(), gateway=None, session_store=_SessionStore("20261103_101500_ab12cd34"))
            return turn_context.current_session()

        before = turn_context.current_session()
        self.assertEqual("20261103_101500_ab12cd34", contextvars.copy_context().run(dispatch))
        self.assertEqual(before, turn_context.current_session(), "the binding stays in the turn's context")

    def test_an_empty_session_id_writes_nothing(self):
        # Not even the database file: the early return happens before the
        # connection is opened.
        store.write_session_metadata("", {"session_id": ""})
        self.assertFalse(Path(os.environ["SESSION_KV_DB_PATH"]).exists())


class TestJournalModePin(unittest.TestCase):
    """The plugin opens the Session KV database in WAL unless the managed scope pins DELETE.

    The operator renders `database.journal_mode: delete` whenever the agent pod has a
    runtime class, because under gVisor the volume corrupts WAL. A file already in WAL
    is entrypoint step 1.7's to convert, so the plugin never switches one itself.
    """

    _DELETE_PIN = "database:\n  journal_mode: delete\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.managed = self.root / "managed"
        self.managed.mkdir()
        patcher = mock.patch.dict(os.environ, {"HERMES_MANAGED_DIR": str(self.managed)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mode_after_open(self, db):
        SessionMetadataStore._open_connection(str(db)).close()
        probe = sqlite3.connect(db)
        try:
            return probe.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            probe.close()

    def test_without_a_pin_the_database_is_wal(self):
        self.assertEqual(self._mode_after_open(self.root / "unpinned" / "session_kv.db"), "wal")

    def test_the_delete_pin_keeps_a_new_database_out_of_wal(self):
        (self.managed / "config.yaml").write_text(self._DELETE_PIN, encoding="utf-8")
        self.assertEqual(self._mode_after_open(self.root / "pinned" / "session_kv.db"), "delete")

    def test_any_other_config_is_no_pin(self):
        configs = ("database:\n  journal_mode: wal\n", "database: delete\n", "- database\n", "database: [\n", "")
        for index, text in enumerate(configs):
            with self.subTest(config=text):
                (self.managed / "config.yaml").write_text(text, encoding="utf-8")
                self.assertEqual(self._mode_after_open(self.root / f"other-{index}" / "session_kv.db"), "wal")

    def test_the_pin_does_not_switch_a_database_still_in_wal(self):
        db = self.root / "existing" / "session_kv.db"
        db.parent.mkdir()
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        (self.managed / "config.yaml").write_text(self._DELETE_PIN, encoding="utf-8")
        self.assertEqual(self._mode_after_open(db), "wal")

    def test_an_empty_managed_dir_falls_back_to_the_default(self):
        (self.managed / "config.yaml").write_text(self._DELETE_PIN, encoding="utf-8")
        with mock.patch.dict(os.environ, {"HERMES_MANAGED_DIR": " "}), \
                mock.patch.object(store, "DEFAULT_MANAGED_DIR", str(self.managed)):
            self.assertEqual(self._mode_after_open(self.root / "fallback" / "session_kv.db"), "delete")

    def test_the_pin_is_the_key_the_conversion_reads(self):
        script = Path(__file__).resolve().parents[5] / "deploy" / "shared" / "sqlite_journal_migrate.py"
        spec = importlib.util.spec_from_file_location("sqlite_journal_migrate", script)
        sjm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sjm)
        self.assertEqual(
            (store.JOURNAL_MODE_CONFIG_SECTION, store.JOURNAL_MODE_CONFIG_KEY, store.JOURNAL_MODE_DELETE),
            (sjm.CONFIG_SECTION, sjm.CONFIG_KEY, sjm.JOURNAL_MODE_DELETE),
        )


if __name__ == "__main__":
    unittest.main()
