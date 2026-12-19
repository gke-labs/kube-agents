"""Every writer of session-kv's `incidents` table, and the source each one stores.

    python3 -m unittest discover -s agents/platform/scripts -p 'test_incident_writers.py'

An `apply` acts only on rows whose source is on
session_kv_server.INCIDENT_APPLY_SOURCES (today the kanban notifier's
``kanban-triage``). This module lists every place in the agent images' Python
that writes the table, so a new writer fails here and its source is decided on
purpose, and checks that ``kanban-triage`` is written by the notifier alone.
The A2A gateway's writer is Go and has its own test
(a2a/hermes-bridge/report_incident_test.go).
"""

import ast
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

# Before importing session_kv_server, as test_session_kv_server.py does: the
# module resolves its database at import.
_db_fd, TEMP_DB_PATH = tempfile.mkstemp()
os.close(_db_fd)
os.environ.setdefault("SESSION_KV_DB_PATH", TEMP_DB_PATH)

_SCRIPTS = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS.parents[2]
sys.path.insert(0, str(_SCRIPTS))

import session_kv_server  # noqa: E402

# The trees whose Python reaches the agent images: the platform and chat
# agents' scripts and plugins, the shared agent plugins, and the gateway patches.
SCANNED = ("agents", "agentplugins", "deploy/docker/patches")

# A literal that writes the table: the store route's path, the end of a URL
# naming it, or SQL inserting into or updating it.
_STORE_PATH_RE = re.compile(r"/v1/incidents$")
_SQL_WRITE_RE = re.compile(r"\b(?:INTO|UPDATE)\s+incidents\b", re.IGNORECASE)

# (file, enclosing function) of every write, and what each is.
EXPECTED_WRITERS = {
    # POSTs a triage card's report under INCIDENT_SOURCE (kanban-triage).
    ("deploy/docker/patches/kanban_notifier.py", "_post_incident"),
    # POSTs the notification's report with {chat_id, thread_id, report} alone,
    # so its rows are ''.
    ("agents/platform/scripts/platform_mcp_server.py", "send_notification"),
    # The cron relay's in-process write, naming no source, so ''.
    ("agents/platform/scripts/session_kv_server.py", "_store_incident_report"),
    # The store route itself (POST /v1/incidents).
    ("agents/platform/scripts/session_kv_server.py", "store_incident"),
    # Not a writer: the image build's check that the notifier POSTs to the route.
    ("deploy/docker/patches/verify_kanban_notifier.py", "<module>"),
}

# The files that may hold the literal kanban-triage: the notifier, which
# writes it, and the two Python copies of the apply sources.
KANBAN_TRIAGE_FILES = {
    "deploy/docker/patches/kanban_notifier.py",
    "agents/platform/scripts/session_kv_server.py",
    "agents/platform/plugins/incident_context/__init__.py",
}


def _sources():
    """Every non-test Python file in SCANNED, relative to the repository root."""
    for top in SCANNED:
        for path in sorted((_REPO_ROOT / top).rglob("*.py")):
            rel = path.relative_to(_REPO_ROOT).as_posix()
            if path.name.startswith("test_") or "/tests/" in rel or "/testdata/" in rel:
                continue
            yield rel, path


def _literals(tree):
    """(enclosing function name, string) of every string literal in *tree*.

    An f-string's literal parts count one by one, so ``f"{URL}/v1/incidents"``
    yields "/v1/incidents". Docstrings are skipped: prose naming the route is
    not a write.
    """
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))

    out = []

    def visit(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            out.append((func, node.value))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return out


class IncidentWritersTest(unittest.TestCase):
    def test_every_writer_of_the_incidents_table_is_known(self):
        found = set()
        for rel, path in _sources():
            text = path.read_text(encoding="utf-8")
            if "incidents" not in text:
                continue
            for func, literal in _literals(ast.parse(text)):
                if _STORE_PATH_RE.search(literal.strip()) or _SQL_WRITE_RE.search(literal):
                    found.add((rel, func))
        self.assertEqual(
            found,
            EXPECTED_WRITERS,
            "a writer of the incidents table was added or moved: decide the source its rows "
            "carry (an apply acts only on INCIDENT_APPLY_SOURCES) and update EXPECTED_WRITERS",
        )

    def test_kanban_triage_is_written_only_by_the_notifier_and_the_apply_lists(self):
        holders = {rel for rel, path in _sources() if "kanban-triage" in path.read_text(encoding="utf-8")}
        self.assertEqual(holders, KANBAN_TRIAGE_FILES)

    def test_only_the_notifiers_source_is_on_the_apply_list(self):
        sys.path.append(str(_REPO_ROOT / "deploy" / "docker" / "patches"))
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "kanban_notifier_for_writers", _REPO_ROOT / "deploy" / "docker" / "patches" / "kanban_notifier.py"
        )
        notifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(notifier)
        self.assertEqual(session_kv_server.INCIDENT_APPLY_SOURCES, frozenset({notifier.INCIDENT_SOURCE}))

    def test_the_relays_rows_carry_no_source(self):
        session_kv_server.init_db()
        session_kv_server._store_incident_report("CWRITERS", "1700.relay", "a relayed report")
        with closing(sqlite3.connect(session_kv_server.SESSION_KV_DB_PATH)) as conn:
            row = conn.execute(session_kv_server.INCIDENT_REPORT_SOURCE_QUERY, ("CWRITERS", "1700.relay")).fetchone()
        self.assertEqual(row, ("a relayed report", ""))
        self.assertNotIn("", session_kv_server.INCIDENT_APPLY_SOURCES)


if __name__ == "__main__":
    unittest.main()
