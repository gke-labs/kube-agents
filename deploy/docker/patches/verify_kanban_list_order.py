#!/usr/bin/env python3
"""Build gate for the kanban_list order patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after the applier. The
applier only proves its anchors matched. This drives the *real patched*
``_handle_list`` -- the handler a ``kanban_list`` tool call reaches -- against a
real board with more done cards than one page can hold, filed and finished in
different orders and at different priorities, and checks that:

- with no ``order`` (and with ``priority``) the page is exactly upstream's;
- ``newest`` returns the most recently filed cards first and
  ``recently-finished`` the most recently completed first, including the cards
  the default page leaves out, under the same filters and limit;
- unfinished cards come last under ``recently-finished``;
- an unknown order is a tool error, not a silent default;
- the tool's parameters offer exactly the three orders;
- ``total`` (``verify_kanban_list_total.py``'s patch) is unchanged by an order.

Not vacuous: on an unpatched tree the import check fails, ``order`` is ignored
so ``newest`` returns the oldest cards, and the parameters lack ``order``, so
the script exits 1.

Usage::

    cd /opt/hermes && python3 verify_kanban_list_order.py
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

FAILURES: list[str] = []


def check(label: str, condition: object, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
        return
    FAILURES.append(f"{label}{': ' + detail if detail else ''}")
    print(f"  FAIL {label}{': ' + detail if detail else ''}")


TMP = Path(tempfile.mkdtemp())
DB = TMP / "kanban.db"
os.environ["HERMES_KANBAN_DB"] = str(DB)
os.environ["HERMES_PROFILE"] = "default"
# kanban_list is orchestrator-only; a dispatcher-spawned worker is refused.
os.environ.pop("HERMES_KANBAN_TASK", None)

from hermes_cli import kanban_db as K  # noqa: E402
from hermes_cli import kanban_db_connect as KC  # noqa: E402
import tools.kanban_tools as kt  # noqa: E402
from tools.kanban_tools_schemas import KANBAN_LIST_SCHEMA  # noqa: E402

ORDERS = ["priority", "newest", "recently-finished"]
PAGE = 200
DONE = 263  # over one page, and not a round number

conn = KC.connect(DB)

# Done cards filed one second apart and finished in a shuffled order, so the
# newest filed is not the latest finished; every seventh at a higher priority,
# so upstream's priority-first page is not simply oldest-first either. Two
# assignees, so a filter has something to leave out. Running cards have no
# completed_at and belong to cluster-a, whose cards fit on one page.
BASE = 1_700_000_000
# The latest finished card: filed late, at the default priority, and not the
# newest filed, so the default page (priority first, then oldest) leaves it
# out and `newest` does not open on it.
LATEST_FINISHED = DONE - 2


def finished_at(i: int) -> int:
    return BASE + 20_000 if i == LATEST_FINISHED else BASE + 10_000 + (i * 89) % DONE


for i in range(DONE):
    assignee = "platform" if i % 5 else "cluster-a"
    tid = K.create_task(conn, title=f"done {i}", assignee=assignee)
    with K.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status = 'done', priority = ?, created_at = ?, completed_at = ? WHERE id = ?",
            (1 if i % 7 == 0 else 0, BASE + i, finished_at(i), tid))
RUNNING = []
for i in range(4):
    tid = K.create_task(conn, title=f"running {i}", assignee="cluster-a")
    with K.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'running', created_at = ?, completed_at = NULL WHERE id = ?",
                     (BASE + DONE + i, tid))
    RUNNING.append(tid)

_cur = conn.execute("SELECT id, assignee, status, created_at, completed_at FROM tasks")
_cols = [d[0] for d in _cur.description]
ROWS = {row["id"]: row for row in (dict(zip(_cols, r)) for r in _cur.fetchall())}


def kanban_list(**args) -> dict:
    """Call the real tool handler exactly as the model does."""
    return json.loads(kt._handle_list(dict(args)))


def ids(out: dict) -> list:
    return [t.get("id") for t in out.get("tasks", [])]


check("the handler resolved the order import", hasattr(kt, "_kanban_list_order_by"),
      "the trailer import did not execute")

print("parameters:")
prop = KANBAN_LIST_SCHEMA.get("parameters", {}).get("properties", {}).get("order", {})
check("kanban_list offers exactly the three orders", prop.get("enum") == ORDERS, f"got {prop!r}")
check("the order is optional", "order" not in KANBAN_LIST_SCHEMA.get("parameters", {}).get("required", []))

print("the default is upstream's:")
upstream = [t.id for t in K.list_tasks(conn, status="done", limit=PAGE)]
default = ids(kanban_list(status="done", limit=PAGE))
check("no order lists exactly as upstream does", default == upstream, f"first {default[:3]} vs {upstream[:3]}")
check("order=priority lists exactly as upstream does", ids(kanban_list(status="done", limit=PAGE, order="priority")) == upstream)

newest_card = max((r for r in ROWS.values() if r["status"] == "done"), key=lambda r: r["created_at"])["id"]
latest_card = max((r for r in ROWS.values() if r["status"] == "done"), key=lambda r: r["completed_at"])["id"]
check("the default page leaves out the newest filed card", newest_card not in default)
check("the default page leaves out the latest finished card", latest_card not in default)
check("the newest filed card is not the latest finished", newest_card != latest_card)

print("newest:")
got = ids(kanban_list(status="done", limit=PAGE, order="newest"))
want = [r["id"] for r in sorted((r for r in ROWS.values() if r["status"] == "done"),
                                key=lambda r: r["created_at"], reverse=True)][:PAGE]
check("newest lists by created_at, latest first", got == want, f"first {got[:3]} vs {want[:3]}")
check("newest opens on the newest filed card", got[:1] == [newest_card])
got = ids(kanban_list(status="done", limit=5, order="newest", assignee="cluster-a"))
want = [r["id"] for r in sorted((r for r in ROWS.values() if r["status"] == "done" and r["assignee"] == "cluster-a"),
                                key=lambda r: r["created_at"], reverse=True)][:5]
check("newest keeps the assignee filter and the limit", got == want, f"{got} vs {want}")

print("recently-finished:")
got = ids(kanban_list(status="done", limit=PAGE, order="recently-finished"))
want = [r["id"] for r in sorted((r for r in ROWS.values() if r["status"] == "done"),
                                key=lambda r: r["completed_at"], reverse=True)][:PAGE]
check("recently-finished lists by completed_at, latest first", got == want, f"first {got[:3]} vs {want[:3]}")
check("recently-finished opens on the latest finished card", got[:1] == [latest_card])
# cluster-a's cards fit one page: its done cards, then its running ones.
got = ids(kanban_list(assignee="cluster-a", limit=PAGE, order="recently-finished"))
check("unfinished cards come last", got[-len(RUNNING):] and set(got[-len(RUNNING):]) == set(RUNNING),
      f"last {got[-len(RUNNING):]}")

print("errors:")
out = kanban_list(status="done", limit=1, order="oldest")
check("an unknown order is a tool error", "error" in out and not out.get("tasks"), f"got {str(out)[:200]}")

print("with the total patch:")
if hasattr(kt, "_kanban_list_totals"):
    a = kanban_list(status="done", limit=1)
    b = kanban_list(status="done", limit=1, order="recently-finished")
    check("total is the same under any order", a.get("total") == b.get("total") == DONE,
          f"{a.get('total')!r} vs {b.get('total')!r}")
else:
    check("the total patch is applied in this image", False, "tools.kanban_tools has no _kanban_list_totals")

if FAILURES:
    print(f"\nkanban_list order patch: {len(FAILURES)} check(s) failed")
    raise SystemExit(1)
print("\nkanban_list order patch: all checks passed")
