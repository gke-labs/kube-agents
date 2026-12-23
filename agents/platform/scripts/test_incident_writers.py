"""Every writer of session-kv's `incidents` table, and the source each one stores.

    python3 -m unittest discover -s agents/platform/scripts -p 'test_incident_writers.py'

An `apply` acts only on rows whose source is on
session_kv_server.INCIDENT_APPLY_SOURCES (the kanban notifier's
``kanban-triage`` and the alert runs' ``a2a-alert``). This module lists every
place in the agent images' Python that writes the table, so a new writer fails
here and its source is decided on purpose, and checks that ``kanban-triage``
is written by the notifier alone and that no Python writer names
``a2a-alert``. The A2A gateway's writer is Go and has its own test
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
# agents' scripts and plugins, the shared agent plugins, the gateway patches
# and plugins, and the image build's own scripts (SCANNED_FILES).
SCANNED = ("agents", "agentplugins", "deploy/docker/patches", "deploy/docker/plugins")
SCANNED_FILES = ("deploy/docker/*.py",)

# A literal that names the store route: its path, the end of a URL naming it,
# the path with a query or with a trailing segment other than the read and
# apply routes (`/v1/incidents/apply`, `/by-thread`, `/recent`, which write no
# report). Also SQL inserting into or updating the table.
_STORE_PATH_RE = re.compile(r"/v1/incidents(?=/?(?:\?|$)|/(?!(?:apply|by-thread|recent)\b))")
_SQL_WRITE_RE = re.compile(
    r"\b(?:INTO|UPDATE(?:\s+OR\s+\w+)?)\s+(?:[\w\"`\[\]]+\.)?[\"`\[]?incidents\b", re.IGNORECASE
)
# The apply route.
_APPLY_PATH_RE = re.compile(r"/v1/incidents/apply\b")

# (file, enclosing function) of every write, and what each is.
EXPECTED_WRITERS = {
    # POSTs a triage card's report under INCIDENT_SOURCE (kanban-triage).
    ("deploy/docker/patches/kanban_notifier.py", "_post_incident"),
    # POSTs the notification's report with {chat_id, thread_id, report} alone,
    # so its rows are ''.
    ("agents/platform/scripts/platform_mcp_server.py", "send_notification"),
    # The cron relay's in-process write, under INCIDENT_RELAY_SOURCE (cron-relay).
    ("agents/platform/scripts/session_kv_server.py", "_store_incident_report"),
    # The store route itself (POST /v1/incidents).
    ("agents/platform/scripts/session_kv_server.py", "store_incident"),
    # Not a writer: the image build's check that the notifier POSTs to the route.
    ("deploy/docker/patches/verify_kanban_notifier.py", "<module>"),
}

# (file, enclosing function) of every literal naming the apply route.
EXPECTED_APPLY_ROUTE = {
    ("agents/platform/plugins/incident_context/__init__.py", "<module>"),  # APPLY_PATH
    ("agents/platform/scripts/session_kv_server.py", "record_incident_apply"),  # the route
}

# (file, enclosing function, name) of every use of the notifier's write, its
# source, the two Python apply lists, the store's name for the one source
# whose write takes a row over (INCIDENT_NOTIFIER_SOURCE), and the hook's list
# of the apply sources it does not act on (CONFIRM_STEP_SOURCES).
EXPECTED_REFERENCES = {
    ("deploy/docker/patches/kanban_notifier.py", "store_incident_report", "_post_incident"),
    ("deploy/docker/patches/kanban_notifier.py", "<module>", "INCIDENT_SOURCE"),
    ("deploy/docker/patches/kanban_notifier.py", "_post_incident", "INCIDENT_SOURCE"),
    ("agents/platform/scripts/session_kv_server.py", "<module>", "INCIDENT_APPLY_SOURCES"),
    ("agents/platform/scripts/session_kv_server.py", "incident_offers_fix", "INCIDENT_APPLY_SOURCES"),
    ("agents/platform/scripts/session_kv_server.py", "<module>", "INCIDENT_NOTIFIER_SOURCE"),
    ("agents/platform/scripts/session_kv_server.py", "store_incident", "INCIDENT_NOTIFIER_SOURCE"),
    ("agents/platform/plugins/incident_context/__init__.py", "<module>", "APPLY_SOURCES"),
    ("agents/platform/plugins/incident_context/__init__.py", "_offers_fix", "APPLY_SOURCES"),
    ("agents/platform/plugins/incident_context/__init__.py", "<module>", "CONFIRM_STEP_SOURCES"),
    ("agents/platform/plugins/incident_context/__init__.py", "_offers_fix", "CONFIRM_STEP_SOURCES"),
}
_REFERENCED = {name for _, _, name in EXPECTED_REFERENCES}

# The files that may hold the literal kanban-triage: the notifier, which
# writes it, the two Python copies of the apply sources, and the card relay,
# which names it on the card's post (`a2a notify --report --source`) and
# writes no row.
KANBAN_TRIAGE_FILES = {
    "deploy/docker/patches/kanban_notifier.py",
    "deploy/docker/patches/kanban_chat_notify.py",
    "agents/platform/scripts/session_kv_server.py",
    "agents/platform/plugins/incident_context/__init__.py",
}

# The files that may hold the literal a2a-alert: the two Python copies of the
# apply sources. Only the A2A gateway writes it, through the hermes-bridge.
A2A_ALERT_FILES = {
    "agents/platform/scripts/session_kv_server.py",
    "agents/platform/plugins/incident_context/__init__.py",
}


def _sources():
    """Every non-test Python file in SCANNED, relative to the repository root."""
    paths = [path for top in SCANNED for path in sorted((_REPO_ROOT / top).rglob("*.py"))]
    paths += [path for pattern in SCANNED_FILES for path in sorted(_REPO_ROOT.glob(pattern))]
    for path in paths:
        rel = path.relative_to(_REPO_ROOT).as_posix()
        if path.name.startswith("test_") or "/tests/" in rel or "/testdata/" in rel:
            continue
        yield rel, path


def _references(tree, names):
    """(enclosing function name, name) of every use of *names* in *tree*: a
    name, an attribute or a ``from ... import``."""
    out = set()

    def visit(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Name) and node.id in names:
            out.add((func, node.id))
        elif isinstance(node, ast.Attribute) and node.attr in names:
            out.add((func, node.attr))
        elif isinstance(node, ast.ImportFrom):
            out.update((func, alias.name) for alias in node.names if alias.name in names)
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return out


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
            if "incidents" not in text.lower():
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

    def test_every_use_of_the_apply_route_is_known(self):
        found = set()
        for rel, path in _sources():
            text = path.read_text(encoding="utf-8")
            if "/v1/incidents/apply" not in text:
                continue
            for func, literal in _literals(ast.parse(text)):
                if _APPLY_PATH_RE.search(literal):
                    found.add((rel, func))
        self.assertEqual(found, EXPECTED_APPLY_ROUTE)

    def test_every_use_of_the_notifiers_write_its_source_and_the_apply_lists_is_known(self):
        found = set()
        for rel, path in _sources():
            text = path.read_text(encoding="utf-8")
            if not any(name in text for name in _REFERENCED):
                continue
            found.update((rel, func, name) for func, name in _references(ast.parse(text), _REFERENCED))
        self.assertEqual(found, EXPECTED_REFERENCES)

    def test_the_store_route_pattern(self):
        for literal in ("/v1/incidents", "http://127.0.0.1:8699/v1/incidents", "/v1/incidents/", "/v1/incidents?x=1",
                        "/v1/incidents/?x=1", "/v1/incidents/store"):
            self.assertTrue(_STORE_PATH_RE.search(literal), literal)
        for literal in ("/v1/incidents/apply", "/v1/incidents/by-thread?", "/v1/incidents/recent?", "POST /v1/incidents``"):
            self.assertFalse(_STORE_PATH_RE.search(literal), literal)

    def test_the_sql_write_pattern(self):
        # SQLite table names are case-insensitive and may be quoted or
        # schema-qualified; an UPDATE may carry a conflict clause.
        for sql in ("INSERT INTO incidents (a) VALUES (1)", "insert into INCIDENTS (a) values (1)",
                    'INSERT INTO "incidents" (a)', "INSERT INTO main.incidents (a)", "INSERT OR REPLACE INTO incidents",
                    "UPDATE incidents SET a=1", "UPDATE OR REPLACE incidents SET a=1", "UPDATE OR IGNORE incidents SET a=1",
                    "INSERT INTO [incidents] (a)", "INSERT INTO `incidents` (a)"):
            self.assertTrue(_SQL_WRITE_RE.search(sql), sql)
        for sql in ("SELECT * FROM incidents", "INSERT INTO incident_applies (a)", "UPDATE incidents_old SET a=1"):
            self.assertFalse(_SQL_WRITE_RE.search(sql), sql)

    def test_kanban_triage_is_written_only_by_the_notifier_and_the_apply_lists(self):
        holders = {rel for rel, path in _sources() if "kanban-triage" in path.read_text(encoding="utf-8")}
        self.assertEqual(holders, KANBAN_TRIAGE_FILES)

    def test_a2a_alert_is_named_only_by_the_apply_lists(self):
        holders = {rel for rel, path in _sources() if "a2a-alert" in path.read_text(encoding="utf-8")}
        self.assertEqual(holders, A2A_ALERT_FILES)

    def test_the_apply_list_is_the_notifiers_source_and_the_alert_runs(self):
        sys.path.append(str(_REPO_ROOT / "deploy" / "docker" / "patches"))
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "kanban_notifier_for_writers", _REPO_ROOT / "deploy" / "docker" / "patches" / "kanban_notifier.py"
        )
        notifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(notifier)
        self.assertEqual(session_kv_server.INCIDENT_APPLY_SOURCES, frozenset({notifier.INCIDENT_SOURCE, "a2a-alert"}))
        # The one source whose write takes over a row with no source is the
        # notifier's own.
        self.assertEqual(session_kv_server.INCIDENT_NOTIFIER_SOURCE, notifier.INCIDENT_SOURCE)

    def test_the_relays_rows_are_named_cron_relay(self):
        session_kv_server.init_db()
        session_kv_server._store_incident_report("CWRITERS", "1700.relay", "a relayed report")
        with closing(sqlite3.connect(session_kv_server.SESSION_KV_DB_PATH)) as conn:
            row = conn.execute(session_kv_server.INCIDENT_REPORT_SOURCE_QUERY, ("CWRITERS", "1700.relay")).fetchone()
        self.assertEqual(row, ("a relayed report", "cron-relay"))
        self.assertEqual(session_kv_server.INCIDENT_RELAY_SOURCE, "cron-relay")
        self.assertNotIn("cron-relay", session_kv_server.INCIDENT_APPLY_SOURCES)


if __name__ == "__main__":
    unittest.main()
