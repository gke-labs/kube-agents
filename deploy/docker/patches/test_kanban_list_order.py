"""Unit tests for the kanban_list order patch installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The orders against the real ``hermes_cli.kanban_db.list_tasks`` are checked in
the built image by ``verify_kanban_list_order.py``; here the helper is held to
its mapping, the sorts to a board of their own, and the applier to the
upstream text it anchors on, alone and stacked with the total patch.
"""

import ast
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

import apply_kanban_list_total
import kanban_list_order as klo
from apply_kanban_list_order import (
    HANDLER_ANCHOR,
    HANDLER_SENTINEL,
    SCHEMA_ANCHOR,
    SCHEMA_SENTINEL,
    SCHEMAS_RELATIVE,
    TOOLS_RELATIVE,
    apply,
)

# Upstream v2026.9.14's VALID_SORT_ORDERS entries this patch relies on.
UPSTREAM_SORTS = {
    "created-desc": "created_at DESC, id DESC",
    "priority": "priority DESC, created_at ASC",
}
UPSTREAM_DEFAULT = "priority DESC, created_at ASC"
PAGE = 200


def fake_kb():
    """hermes_cli.kanban_db, as far as order_by and the handler reach into it."""

    class Kb:
        VALID_SORT_ORDERS = dict(UPSTREAM_SORTS)

        @staticmethod
        def recompute_ready(conn):
            return 0

        @classmethod
        def list_tasks(cls, conn, *, status=None, limit=None, order_by=None, **_):
            # list_tasks' ORDER BY and LIMIT, as kanban_db applies them.
            query, params = "SELECT id, status, created_at, completed_at FROM tasks WHERE 1=1", []
            if status is not None:
                query += " AND status = ?"
                params.append(status)
            if order_by is not None:
                if order_by not in cls.VALID_SORT_ORDERS:
                    raise ValueError(f"order_by must be one of {sorted(cls.VALID_SORT_ORDERS)}")
                query += f" ORDER BY {cls.VALID_SORT_ORDERS[order_by]}"
            else:
                query += f" ORDER BY {UPSTREAM_DEFAULT}"
            if limit:
                query += f" LIMIT {int(limit)}"
            return conn.execute(query, params).fetchall()

    return Kb


def board():
    """300 done cards filed and finished in an order unlike their ids, and 3 running."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, status TEXT, priority INTEGER, "
                 "created_at INTEGER, completed_at INTEGER)")
    for i in range(300):
        # Filed in id order; finished in reverse, so the newest filed card is the
        # earliest finished, and an order that read the wrong column shows it.
        conn.execute("INSERT INTO tasks VALUES (?, 'done', 0, ?, ?)", (i + 1, 1000 + i, 5000 - i))
    for i in range(3):
        conn.execute("INSERT INTO tasks VALUES (?, 'running', 0, ?, NULL)", (400 + i, 2000 + i))
    return conn


class OrderByTest(unittest.TestCase):
    def test_no_order_is_list_tasks_default(self):
        self.assertIsNone(klo.order_by(fake_kb(), None))
        self.assertIsNone(klo.order_by(fake_kb(), "priority"))

    def test_each_order_maps_to_a_list_tasks_sort(self):
        kb = fake_kb()
        self.assertEqual(klo.order_by(kb, "newest"), "created-desc")
        self.assertEqual(klo.order_by(kb, " Recently-Finished "), klo.COMPLETED_DESC)

    def test_an_unknown_order_is_a_value_error(self):
        # kanban_tools' handler wrapper turns ValueError into a tool error.
        for bad in ("oldest", "created-desc", "", 3):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                klo.order_by(fake_kb(), bad)

    def test_the_completed_sort_is_registered_and_never_overrides_upstream(self):
        kb = fake_kb()
        klo.order_by(kb, "newest")
        self.assertEqual(kb.VALID_SORT_ORDERS[klo.COMPLETED_DESC], klo.COMPLETED_DESC_SQL)
        kb = fake_kb()
        kb.VALID_SORT_ORDERS[klo.COMPLETED_DESC] = "upstream's own"
        klo.order_by(kb, "recently-finished")
        self.assertEqual(kb.VALID_SORT_ORDERS[klo.COMPLETED_DESC], "upstream's own")


class SortTest(unittest.TestCase):
    def page(self, order, status=None):
        kb = fake_kb()
        return kb.list_tasks(board(), status=status, limit=PAGE, order_by=klo.order_by(kb, order))

    def test_the_default_page_misses_the_newest_cards(self):
        ids = [r[0] for r in self.page(None, "done")]
        self.assertEqual(ids[0], 1)
        self.assertNotIn(300, ids)

    def test_newest_puts_the_last_filed_first(self):
        rows = self.page("newest", "done")
        self.assertEqual(rows[0][0], 300)
        self.assertEqual([r[2] for r in rows], sorted((r[2] for r in rows), reverse=True))

    def test_recently_finished_puts_the_last_completed_first(self):
        rows = self.page("recently-finished", "done")
        self.assertEqual(rows[0][0], 1)
        self.assertEqual([r[3] for r in rows], sorted((r[3] for r in rows), reverse=True))

    def test_recently_finished_lists_unfinished_cards_last(self):
        kb = fake_kb()
        rows = kb.list_tasks(board(), limit=400, order_by=klo.order_by(kb, "recently-finished"))
        self.assertEqual([r[1] for r in rows[-3:]], ["running"] * 3)


# An excerpt shaped like v2026.9.14's kanban_list handler and parameters, trimmed to
# what the anchors and the executed handler need (the comment above list_tasks is
# upstream's); the build's applier run against the real tree is what proves the
# anchors match upstream.
UPSTREAM_TOOLS = '''\
@_kanban_handler("kanban_list")
def _handle_list(args: dict, **kw) -> str:
    """Task summaries with the same core filters as the CLI."""
    include_archived = _parse_bool_arg(args, "include_archived")
    limit = args.get("limit")
    limit = KANBAN_LIST_DEFAULT_LIMIT if limit is None else int(limit)
    with _board(args.get("board")) as (kb, conn):
        promoted = kb.recompute_ready(conn)
        # One extra row lets the output report truncation without dumping the board.
        rows = kb.list_tasks(
            conn, assignee=args.get("assignee"), status=args.get("status"),
            tenant=args.get("tenant"), include_archived=include_archived, limit=limit + 1)
        truncated = len(rows) > limit
        tasks = rows[:limit]
        return json.dumps({
            "tasks": [_task_summary_dict(kb, conn, t) for t in tasks],
            "count": len(tasks), "limit": limit, "truncated": truncated,
            "promoted": promoted})
'''

UPSTREAM_SCHEMAS = '''\
KANBAN_LIST_SCHEMA = _schema(
    "kanban_list",
    (
        "List Kanban task summaries so an orchestrator profile can discover "
        "counts. Bounded to 50 rows by default, 200 max, with truncation "
        "metadata. Also recomputes ready tasks before listing, matching the "
        "CLI. Orchestrator-only."
    ),
    {
        "tenant": _prop("string", "Optional tenant/project namespace filter."),
        "include_archived": _prop("boolean", "Include archived tasks. Defaults to false."),
        "limit": _prop("integer", "Optional maximum rows to return (default 50, max 200)."),
    },
    [],
)
'''


def patch_tree(tools=UPSTREAM_TOOLS, schemas=UPSTREAM_SCHEMAS, appliers=(apply,)):
    root = Path(tempfile.mkdtemp())
    for relative, text in ((TOOLS_RELATIVE, tools), (SCHEMAS_RELATIVE, schemas)):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    for applier in appliers:
        applier(root)
    return root, (root / TOOLS_RELATIVE).read_text(), (root / SCHEMAS_RELATIVE).read_text()


def handler(tools):
    """The patched _handle_list, executed against fake_kb() on board()."""
    tools = tools.replace("from tools.kanban_list_order import", "from kanban_list_order import")
    tools = tools.replace("from tools.kanban_list_total import", "from kanban_list_total import")
    kb, conn = fake_kb(), board()
    kb._canonical_assignee = staticmethod(lambda a: a)

    @contextmanager
    def _board(_):
        yield kb, conn

    namespace = {
        "json": json, "_board": _board, "KANBAN_LIST_DEFAULT_LIMIT": 50,
        "_kanban_handler": lambda name: (lambda f: f),
        "_parse_bool_arg": lambda args, key: bool(args.get(key)),
        "_task_summary_dict": lambda kb, c, t: {"id": t[0]},
    }
    exec(compile(tools, TOOLS_RELATIVE, "exec"), namespace)
    return namespace["_handle_list"]


class ApplyTest(unittest.TestCase):
    def test_each_anchor_matches_upstream_exactly_once(self):
        self.assertEqual(UPSTREAM_TOOLS.count(HANDLER_ANCHOR), 1)
        self.assertEqual(UPSTREAM_SCHEMAS.count(SCHEMA_ANCHOR), 1)

    def test_both_files_still_parse_and_the_schema_offers_the_orders(self):
        _, tools, schemas = patch_tree()
        ast.parse(tools)
        tree = ast.parse(schemas)
        props = next(n for n in ast.walk(tree) if isinstance(n, ast.Dict)
                     and any(isinstance(k, ast.Constant) and k.value == "order" for k in n.keys))
        order = ast.literal_eval(props.values[[k.value for k in props.keys].index("order")])
        self.assertEqual(order["enum"], sorted(klo.ORDERS, key=list(klo.ORDERS).index))
        self.assertIn("recently-finished", order["description"])

    def test_applying_twice_fails(self):
        root, _, _ = patch_tree()
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_drifted_upstream_fails_the_build(self):
        with self.assertRaises(SystemExit):
            patch_tree(tools=UPSTREAM_TOOLS.replace("limit=limit + 1)", "limit=limit + 2)"))
        with self.assertRaises(SystemExit):
            patch_tree(schemas=UPSTREAM_SCHEMAS.replace("max 200).", "max 500)."))

    def test_the_patched_handler_passes_the_order_through(self):
        # Execute the patched handler rather than reading it: an edit that
        # parses can still pass the argument to the wrong call.
        _, tools, _ = patch_tree()
        self.assertIn(HANDLER_SENTINEL, tools)
        run = handler(tools)
        self.assertEqual(json.loads(run({"status": "done", "limit": 1}))["tasks"], [{"id": 1}])
        self.assertEqual(json.loads(run({"status": "done", "limit": 1, "order": "newest"}))["tasks"], [{"id": 300}])
        self.assertEqual(json.loads(run({"status": "done", "limit": 1, "order": "recently-finished"}))["tasks"],
                         [{"id": 1}])
        out = json.loads(run({"status": "done", "limit": 3, "order": "recently-finished"}))
        self.assertEqual([t["id"] for t in out["tasks"]], [1, 2, 3])
        with self.assertRaises(ValueError):
            run({"order": "oldest"})

    def test_it_stacks_with_the_total_patch_in_either_order(self):
        # The total patch's anchors are written for upstream's reply and
        # description, so its excerpt needs both; add them to ours.
        tools = UPSTREAM_TOOLS
        schemas = UPSTREAM_SCHEMAS
        for appliers in ((apply, apply_kanban_list_total.apply), (apply_kanban_list_total.apply, apply)):
            with self.subTest(order=[a.__module__ for a in appliers]):
                _, patched, patched_schemas = patch_tree(tools, schemas, appliers)
                self.assertIn(HANDLER_SENTINEL, patched)
                self.assertIn(apply_kanban_list_total.HANDLER_SENTINEL, patched)
                self.assertIn(SCHEMA_SENTINEL, patched_schemas)
                self.assertIn(apply_kanban_list_total.SCHEMA_SENTINEL, patched_schemas)
                out = json.loads(handler(patched)({"status": "done", "limit": 1, "order": "newest"}))
                self.assertEqual((out["total"], out["tasks"]), (300, [{"id": 300}]))


if __name__ == "__main__":
    unittest.main()
