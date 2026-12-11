"""Unit tests for kanban_create_dedup and its applier."""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import apply_kanban_create_dedup as applier
import kanban_create_dedup as dedup

FAKE_KANBAN_TOOLS = '''
def _handle_create(args: dict) -> str:
    with _board(args.get("board")) as (kb, conn):
        session_id = args.get("session_id")
        assignee = args.get("assignee")
        new_tid = kb.create_task(
            conn, title=str(args["title"]).strip(), assignee=assignee, session_id=session_id
        )
        return _ok(task_id=new_tid)
'''


class KanbanCreateDedupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE tasks ("
            "id TEXT PRIMARY KEY, "
            "session_id TEXT, "
            "assignee TEXT, "
            "title TEXT, "
            "status TEXT, "
            "created_at REAL)"
        )

    def tearDown(self) -> None:
        self.conn.close()

    def _insert(
        self,
        tid: str,
        session_id: str,
        assignee: str,
        title: str,
        status: str,
        created_at: float = 100.0,
    ) -> None:
        self.conn.execute(
            "INSERT INTO tasks (id, session_id, assignee, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (tid, session_id, assignee, title, status, created_at),
        )

    def test_returns_existing_for_active_statuses(self) -> None:
        for idx, status in enumerate(("todo", "ready", "running")):
            self._insert(f"t_{idx}", f"sess-{idx}", "cluster-a", "List namespaces", status)
            raw = dedup.duplicate_active_card_response(
                self.conn, f"sess-{idx}", "cluster-a", "List namespaces"
            )
            self.assertIsNotNone(raw)
            data = json.loads(raw)
            self.assertTrue(data["ok"])
            self.assertTrue(data["deduplicated"])
            self.assertEqual(data["task_id"], f"t_{idx}")
            self.assertEqual(data["status"], status)

    def test_case_insensitive_assignee_match(self) -> None:
        self._insert("t_case", "sess-1", "cluster-a", "List namespaces", "running")
        raw = dedup.duplicate_active_card_response(
            self.conn, "sess-1", "Cluster-A", "List namespaces"
        )
        self.assertIsNotNone(raw)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["task_id"], "t_case")

    def test_returns_newest_active_card(self) -> None:
        self._insert("t_old", "sess-1", "cluster-a", "List namespaces", "ready", created_at=10.0)
        self._insert("t_new", "sess-1", "cluster-a", "List namespaces", "running", created_at=20.0)
        raw = dedup.duplicate_active_card_response(
            self.conn, "sess-1", "cluster-a", "List namespaces"
        )
        self.assertIsNotNone(raw)
        self.assertEqual(json.loads(raw)["task_id"], "t_new")

    def test_allows_create_after_terminal_or_different_scope(self) -> None:
        for status in ("done", "blocked", "archived", "failed"):
            self._insert(f"t_{status}", "sess-1", "cluster-a", f"Task {status}", status)
            self.assertIsNone(
                dedup.duplicate_active_card_response(
                    self.conn, "sess-1", "cluster-a", f"Task {status}"
                )
            )
        self._insert("t_active", "sess-1", "cluster-a", "Active task", "running")
        self.assertIsNone(
            dedup.duplicate_active_card_response(self.conn, "sess-2", "cluster-a", "Active task")
        )
        self.assertIsNone(
            dedup.duplicate_active_card_response(self.conn, "sess-1", "cluster-b", "Active task")
        )
        self.assertIsNone(
            dedup.duplicate_active_card_response(self.conn, "sess-1", "cluster-a", "Other task")
        )

    def test_none_and_non_string_inputs_fail_open(self) -> None:
        self._insert("t_none", "sess-1", "None", "Title", "running")
        self.assertIsNone(dedup.duplicate_active_card_response(self.conn, "sess-1", None, "Title"))
        self.assertIsNone(dedup.duplicate_active_card_response(self.conn, None, "platform", "Title"))
        self.assertIsNone(dedup.duplicate_active_card_response(self.conn, "sess-1", "platform", None))
        self.assertIsNone(dedup.duplicate_active_card_response(self.conn, 12345, "platform", "Title"))

    def test_db_error_fails_open(self) -> None:
        bad_conn = sqlite3.connect(":memory:")
        try:
            self.assertIsNone(
                dedup.duplicate_active_card_response(bad_conn, "sess-1", "platform", "Title")
            )
        finally:
            bad_conn.close()

    def test_redacted_stored_title_matches_raw_incoming_title(self) -> None:
        import types

        self._insert("t_redacted", "sess-1", "platform", "Check [REDACTED] cluster", "running")
        fake_agent = types.ModuleType("agent")
        fake_redaction = types.ModuleType("agent.credential_redaction")
        fake_redaction.redact_store_text = lambda text: str(text).replace("secret-prod", "[REDACTED]")
        fake_agent.credential_redaction = fake_redaction
        with unittest.mock.patch.dict(
            sys.modules,
            {"agent": fake_agent, "agent.credential_redaction": fake_redaction},
        ):
            raw = dedup.duplicate_active_card_response(
                self.conn, "sess-1", "platform", "Check secret-prod cluster"
            )
        self.assertIsNotNone(raw)
        data = json.loads(raw)
        self.assertEqual(data["task_id"], "t_redacted")
        self.assertTrue(data["deduplicated"])


class TestTheApplier(unittest.TestCase):
    def test_applies_cleanly_compiles_and_refuses_second_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / applier.RELATIVE
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(FAKE_KANBAN_TOOLS, encoding="utf-8")

            applier.apply(root)
            patched = target.read_text(encoding="utf-8")
            ast.parse(patched)
            self.assertIn('_kanban_dedup_active_card(conn, session_id, assignee, args.get("title"))', patched)
            self.assertIn("from tools.kanban_create_dedup import", patched)

            with self.assertRaises(SystemExit):
                applier.apply(root)

    def test_missing_anchor_raises_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / applier.RELATIVE
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def _handle_create(args): return '{}'\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                applier.apply(root)


if __name__ == "__main__":
    unittest.main()
