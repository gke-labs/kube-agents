"""Unit tests for the kanban_list total patch installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The parity of ``total`` with the real ``hermes_cli.kanban_db.list_tasks`` is
checked against the built image by ``verify_kanban_list_total.py``; here the
helper is held to the same filter rules on a board of its own, and the applier
to the upstream text it anchors on.
"""

import ast
import itertools
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

import kanban_list_total as klt
from apply_kanban_list_total import (
    HANDLER_ANCHOR,
    HANDLER_SENTINEL,
    SCHEMA_ANCHOR,
    SCHEMA_SENTINEL,
    SCHEMAS_RELATIVE,
    TOOLS_RELATIVE,
    apply,
)

ROWS = (
    ("platform", None, "done", 7),
    ("platform", "team-a", "done", 3),
    ("platform", None, "running", 2),
    ("cluster-a", "team-a", "blocked", 4),
    ("platform", None, "archived", 5),
    ("Platform", None, "todo", 1),
)


class FakeKb:
    """hermes_cli.kanban_db, as far as list_totals reaches into it."""

    @staticmethod
    def _canonical_assignee(assignee):
        return None if assignee is None else assignee.lower()


def board():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, assignee TEXT, status TEXT, tenant TEXT)")
    for assignee, tenant, status, count in ROWS:
        for _ in range(count):
            conn.execute("INSERT INTO tasks (assignee, status, tenant) VALUES (?, ?, ?)",
                         (assignee.lower(), status, tenant))
    return conn


def listed(conn, assignee=None, status=None, tenant=None, include_archived=False):
    """list_tasks' filter, as kanban_db.list_tasks applies it, in Python."""
    rows = conn.execute("SELECT assignee, status, tenant FROM tasks").fetchall()
    return [r for r in rows
            if (assignee is None or r[0] == assignee.lower())
            and (status is None or r[1] == status)
            and (tenant is None or r[2] == tenant)
            and (include_archived or status == "archived" or r[1] != "archived")]


class TotalsTest(unittest.TestCase):
    def test_total_matches_the_listing_for_every_filter(self):
        conn = board()
        for assignee, status, tenant, archived in itertools.product(
                (None, "platform", "PLATFORM", "cluster-a", "nobody"),
                (None, "done", "running", "blocked", "archived", "todo"),
                (None, "team-a"), (False, True)):
            with self.subTest(assignee=assignee, status=status, tenant=tenant, archived=archived):
                got = klt.list_totals(FakeKb, conn, assignee=assignee, status=status, tenant=tenant,
                                      include_archived=archived)
                self.assertEqual(got["total"], len(listed(conn, assignee, status, tenant, archived)))

    def test_by_status_only_without_a_status_filter_and_sums_to_total(self):
        conn = board()
        got = klt.list_totals(FakeKb, conn)
        self.assertEqual(got["by_status"], {"blocked": 4, "done": 10, "running": 2, "todo": 1})
        self.assertEqual(sum(got["by_status"].values()), got["total"])
        self.assertNotIn("by_status", klt.list_totals(FakeKb, conn, status="done"))

    def test_archived_cards_are_left_out_unless_asked_for_or_filtered_on(self):
        conn = board()
        self.assertEqual(klt.list_totals(FakeKb, conn)["total"], 17)
        self.assertEqual(klt.list_totals(FakeKb, conn, include_archived=True)["total"], 22)
        self.assertEqual(klt.list_totals(FakeKb, conn, status="archived")["total"], 5)

    def test_the_assignee_is_canonicalised_as_list_tasks_does(self):
        conn = board()
        self.assertEqual(klt.list_totals(FakeKb, conn, assignee="Platform")["total"],
                         klt.list_totals(FakeKb, conn, assignee="platform")["total"])


# Excerpts shaped like v2026.9.14's kanban_list handler and description, trimmed to
# what the anchors and the executed handler need; the build's applier run against
# the real tree is what proves the anchors match upstream.
UPSTREAM_TOOLS = '''\
@_kanban_handler("kanban_list")
def _handle_list(args: dict, **kw) -> str:
    """Task summaries with the same core filters as the CLI."""
    _require_orchestrator_tool("kanban_list")
    include_archived = _parse_bool_arg(args, "include_archived")
    limit = args.get("limit")
    try:
        limit = KANBAN_LIST_DEFAULT_LIMIT if limit is None else int(limit)
    except (TypeError, ValueError):
        return tool_error("limit must be an integer")
    with _board(args.get("board")) as (kb, conn):
        promoted = kb.recompute_ready(conn)
        rows = kb.list_tasks(
            conn, assignee=args.get("assignee"), status=args.get("status"),
            tenant=args.get("tenant"), include_archived=include_archived, limit=limit + 1)
        truncated = len(rows) > limit
        tasks = rows[:limit]
        return json.dumps({
            "tasks": [_task_summary_dict(kb, conn, t) for t in tasks],
            "count": len(tasks), "limit": limit, "truncated": truncated,
            "next_limit": None,
            "promoted": promoted})
'''

UPSTREAM_SCHEMAS = '''\
KANBAN_LIST_SCHEMA = _schema(
    "kanban_list",
    (
        "List Kanban task summaries so an orchestrator profile can discover "
        "work to route. Supports the same core filters as the CLI: assignee, "
        "status, tenant, include_archived, and limit. Returns compact rows "
        "with ids, title, status, assignee, priority, parent/child ids, and "
        "counts. Bounded to 50 rows by default, 200 max, with truncation "
        "metadata. Also recomputes ready tasks before listing, matching the "
        "CLI. Orchestrator-only."
    ),
    {},
    [],
)
'''


def patch_tree(tools=UPSTREAM_TOOLS, schemas=UPSTREAM_SCHEMAS):
    root = Path(tempfile.mkdtemp())
    for relative, text in ((TOOLS_RELATIVE, tools), (SCHEMAS_RELATIVE, schemas)):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    apply(root)
    return root, (root / TOOLS_RELATIVE).read_text(), (root / SCHEMAS_RELATIVE).read_text()


class ApplyTest(unittest.TestCase):
    def test_each_anchor_matches_upstream_exactly_once(self):
        self.assertEqual(UPSTREAM_TOOLS.count(HANDLER_ANCHOR), 1)
        self.assertEqual(UPSTREAM_SCHEMAS.count(SCHEMA_ANCHOR), 1)

    def test_both_files_still_parse(self):
        _, tools, schemas = patch_tree()
        ast.parse(tools)
        ast.parse(schemas)

    def test_applying_twice_fails(self):
        root, _, _ = patch_tree()
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_drifted_upstream_fails_the_build(self):
        with self.assertRaises(SystemExit):
            patch_tree(tools=UPSTREAM_TOOLS.replace("tasks = rows[:limit]", "tasks = list(rows)[:limit]"))
        with self.assertRaises(SystemExit):
            patch_tree(schemas=UPSTREAM_SCHEMAS.replace("200 max", "500 max"))

    def test_the_description_says_how_to_count(self):
        _, _, schemas = patch_tree()
        self.assertIn(SCHEMA_SENTINEL, schemas)
        self.assertIn("`count` is the rows on this page", schemas)

    def test_the_patched_handler_puts_the_totals_ahead_of_the_rows(self):
        # Execute the patched handler rather than reading it: an edit that
        # parses can still splat into the wrong call or the wrong place.
        _, tools, _ = patch_tree()
        self.assertIn(HANDLER_SENTINEL, tools)
        tools = tools.replace("from tools.kanban_list_total import", "from kanban_list_total import")
        conn = board()

        class Kb(FakeKb):
            @staticmethod
            def recompute_ready(c):
                return 0

            @staticmethod
            def list_tasks(c, **kw):
                return listed(c, kw["assignee"], kw["status"], kw["tenant"], kw["include_archived"])[:kw["limit"]]

        @contextmanager
        def _board(_):
            yield Kb, conn

        namespace = {
            "json": json, "_board": _board, "KANBAN_LIST_DEFAULT_LIMIT": 50,
            "_kanban_handler": lambda name: (lambda f: f), "_require_orchestrator_tool": lambda name: None,
            "_parse_bool_arg": lambda args, key: bool(args.get(key)), "tool_error": str,
            "_task_summary_dict": lambda kb, c, t: {"row": list(t)},
        }
        exec(compile(tools, TOOLS_RELATIVE, "exec"), namespace)
        out = json.loads(namespace["_handle_list"]({"status": "done", "limit": 1}))
        self.assertEqual(list(out)[:2], ["total", "tasks"])
        self.assertEqual((out["total"], out["count"]), (10, 1))
        out = json.loads(namespace["_handle_list"]({"limit": 1}))
        self.assertEqual(list(out)[:3], ["total", "by_status", "tasks"])


if __name__ == "__main__":
    unittest.main()
