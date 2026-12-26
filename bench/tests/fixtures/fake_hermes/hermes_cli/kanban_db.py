"""A stand-in for the pinned Hermes ``hermes_cli.kanban_db`` (HERMES_AGENT_TAG in tags.env).

Only what bench/kube_agents_bench/board_seed.py's in-pod seed calls, shaped as
upstream v2026.9.14 has it: ``connect`` (IMMEDIATE-capable autocommit
connection), ``write_txn`` (a savepoint under an open transaction only with
``allow_nested=True``, else RuntimeError), and ``create_task``, which files a
parentless card as ``ready`` and writes its ``created`` event under
``write_txn(conn, allow_nested=True)``. The ``tasks`` columns are a subset of
upstream's ``SCHEMA_SQL``, the ones the seed, the purge, the board reads and
the dispatcher's selections touch.

For a test of a seed that fails partway, ``FAKE_HERMES_FAIL_AFTER=<n>`` in
the environment makes every ``create_task`` after the first n raise.

One addition: ``create_task`` refuses to run outside an open transaction.
Upstream's would commit the ``ready`` row on its own, where the dispatcher's
next tick could claim it; the seed must always file under its own
``write_txn`` and move the card to ``done`` before that commits.
"""

import contextlib
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT, status TEXT NOT NULL,
    priority INTEGER DEFAULT 0, created_by TEXT, created_at INTEGER NOT NULL, started_at INTEGER,
    completed_at INTEGER, workspace_kind TEXT NOT NULL DEFAULT 'scratch', claim_lock TEXT,
    claim_expires INTEGER, tenant TEXT, result TEXT, idempotency_key TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0, worker_pid INTEGER, max_runtime_seconds INTEGER,
    current_run_id INTEGER, max_retries INTEGER, session_id TEXT
);
CREATE TABLE IF NOT EXISTS task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL,
    payload TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, profile TEXT,
    status TEXT, outcome TEXT, summary TEXT, ended_at INTEGER);
CREATE TABLE IF NOT EXISTS task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS kanban_notify_subs (task_id TEXT, chat_id TEXT);
CREATE TABLE IF NOT EXISTS kanban_worker_children (child_id TEXT PRIMARY KEY, creator_id TEXT, created_at INTEGER);
"""
FAIL_AFTER_ENV = "FAKE_HERMES_FAIL_AFTER"
_created = 0


def connect(db_path=None, *, board=None):
    conn = sqlite3.connect(str(Path(db_path)), isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


@contextlib.contextmanager
def write_txn(conn, *, allow_nested=False):
    if conn.in_transaction:
        if not allow_nested:
            raise RuntimeError("write_txn: already inside a transaction")
        savepoint = "hermes_nested_%s" % secrets.token_hex(8)
        conn.execute("SAVEPOINT %s" % savepoint)
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK TO %s" % savepoint)
            conn.execute("RELEASE %s" % savepoint)
            raise
        conn.execute("RELEASE %s" % savepoint)
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def create_task(conn, *, title, body=None, assignee=None, created_by=None, workspace_kind=None,
                idempotency_key=None, parents=(), tenant=None, creator_task_id=None, session_id=None, **_ignored):
    global _created
    if not conn.in_transaction:
        raise RuntimeError("fake hermes: create_task outside a transaction would commit a ready card")
    if os.environ.get(FAIL_AFTER_ENV) and _created >= int(os.environ[FAIL_AFTER_ENV]):
        raise sqlite3.OperationalError("disk I/O error")
    _created += 1
    if idempotency_key:
        row = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' "
            "ORDER BY created_at DESC LIMIT 1", (idempotency_key,)).fetchone()
        if row:
            return row["id"]
    now = int(time.time())
    task_id = "t_" + secrets.token_hex(4)
    with write_txn(conn, allow_nested=True):
        status = "todo" if parents else "ready"
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, created_by, created_at, workspace_kind, "
            "idempotency_key, tenant, session_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, title.strip(), body, assignee, status, created_by, now, workspace_kind or "scratch",
             idempotency_key, tenant, session_id))
        for parent in parents:
            conn.execute("INSERT INTO task_links VALUES (?, ?)", (parent, task_id))
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'created', ?, ?)",
            (task_id, json.dumps({"assignee": assignee, "status": status, "parents": list(parents),
                                  "creator_task_id": creator_task_id}), now))
    return task_id
