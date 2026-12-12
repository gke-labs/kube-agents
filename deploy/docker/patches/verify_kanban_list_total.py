#!/usr/bin/env python3
"""Build gate for the kanban_list total patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after the applier. The
applier only proves its anchors matched. This drives the *real patched*
``_handle_list`` -- the handler a ``kanban_list`` tool call reaches -- against a
real board with more matching cards than one page can hold, and checks that
``total`` is the length the same listing would have with no limit, for every
filter the tool takes; that ``by_status`` appears exactly when no status filter
is set; that upstream's fields are unchanged; and that a ``limit=1`` reply, the
way the description tells the model to count, is far under the size at which
Hermes saves a tool result to a file instead of returning it.

Not vacuous: on an unpatched tree ``total`` and ``by_status`` are absent and the
import check fails, so the script exits 1.

Usage::

    cd /opt/hermes && python3 verify_kanban_list_total.py
"""

from __future__ import annotations

import itertools
import json
import os
import sys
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

try:
    from tools.budget_config import DEFAULT_RESULT_SIZE_CHARS as SPILL_CHARS  # noqa: E402
except ImportError:  # where upstream moves it; the v2026.9.14 value
    SPILL_CHARS = 100_000
# A count reply is a header and one row; anything near the spill size is wrong.
COUNT_REPLY_CEILING = SPILL_CHARS // 20

conn = KC.connect(DB)

# A board one page cannot hold: 257 done cards for platform alone (over the
# 200-row maximum, and not a round number), the rest spread over the other
# statuses, two assignees, two tenants, and some archived cards.
PLAN = (
    ("platform", None, "done", 257),
    ("platform", "team-a", "done", 13),
    ("platform", None, "running", 7),
    ("cluster-a", "team-a", "done", 31),
    ("cluster-a", None, "blocked", 5),
    ("cluster-a", "team-a", "ready", 9),
    ("platform", None, "archived", 11),
    ("Platform", "team-a", "todo", 3),  # canonicalised to `platform` by list_tasks
)
# kanban_list recomputes ready cards first, which promotes a parentless todo or
# blocked card; giving those an unfinished parent keeps them in their status,
# so the filters on them count something.
HOLD = K.create_task(conn, title="an unfinished parent", assignee="platform")
with K.write_txn(conn):
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (HOLD,))
for assignee, tenant, status, count in PLAN:
    for i in range(count):
        parents = (HOLD,) if status in ("todo", "blocked") else ()
        tid = K.create_task(conn, title=f"{status} {assignee} {i}", assignee=assignee, tenant=tenant,
                            parents=parents)
        with K.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))


def kanban_list(**args) -> tuple[str, dict]:
    """Call the real tool handler exactly as the model does."""
    raw = kt._handle_list(dict(args))
    return raw, json.loads(raw)


def unlimited(**filters) -> int:
    return len(K.list_tasks(conn, assignee=filters.get("assignee"), status=filters.get("status"),
                            tenant=filters.get("tenant"),
                            include_archived=bool(filters.get("include_archived"))))


check("the handler resolved the totals import", hasattr(kt, "_kanban_list_totals"),
      "the trailer import did not execute")

print("upstream fields:")
raw, out = kanban_list(status="done", assignee="platform", limit=200)
check("count is still the page length", out.get("count") == len(out.get("tasks", [])) == 200,
      f"count={out.get('count')!r}")
check("truncated is still set on a cut page", out.get("truncated") is True)
check("limit is still echoed", out.get("limit") == 200)
check("next_limit is still None at the maximum", "next_limit" in out and out["next_limit"] is None)
check("promoted is still present", "promoted" in out)

print("total is the unlimited listing's length, for every filter:")
for assignee, status, tenant, archived in itertools.product(
        (None, "platform", "Platform", "cluster-a", "nobody"),
        (None, "done", "running", "blocked", "archived", "todo"),
        (None, "team-a"),
        (False, True)):
    filters = {k: v for k, v in (("assignee", assignee), ("status", status), ("tenant", tenant),
                                 ("include_archived", archived)) if v}
    _, out = kanban_list(limit=1, **filters)
    want = unlimited(**filters)
    check(f"total {filters or '{}'}", out.get("total") == want, f"got {out.get('total')!r}, want {want}")
    if status is None:
        by_status = out.get("by_status")
        check(f"by_status sums to total {filters or '{}'}",
              isinstance(by_status, dict) and sum(by_status.values()) == want, f"got {by_status!r}")
    else:
        check(f"no by_status under a status filter {filters}", "by_status" not in out)

print("shape and size:")
raw, out = kanban_list(status="done", limit=1)
keys = list(out)
check("total comes before tasks", "total" in keys and keys.index("total") < keys.index("tasks"), f"keys {keys}")
check("the board's done count is over one page", out.get("total", 0) > 200, f"total={out.get('total')!r}")
_, out = kanban_list(status="blocked", limit=1)
check("blocked cards stayed blocked through recompute_ready", out.get("total") == 5, f"total={out.get('total')!r}")
_, out = kanban_list(status="todo", limit=1)
check("todo cards stayed todo through recompute_ready", out.get("total") == 3, f"total={out.get('total')!r}")
check(f"a limit=1 reply is under {COUNT_REPLY_CEILING} chars", len(raw) < COUNT_REPLY_CEILING,
      f"{len(raw)} chars")
raw, out = kanban_list(limit=1)
check("by_status is ahead of tasks when no status is set",
      "by_status" in out and list(out).index("by_status") < list(out).index("tasks"), f"keys {list(out)}")
check(f"an unfiltered limit=1 reply is under {COUNT_REPLY_CEILING} chars", len(raw) < COUNT_REPLY_CEILING,
      f"{len(raw)} chars")

print("description:")
description = KANBAN_LIST_SCHEMA.get("description", "") if isinstance(KANBAN_LIST_SCHEMA, dict) else ""
if not description and isinstance(KANBAN_LIST_SCHEMA, dict):
    description = KANBAN_LIST_SCHEMA.get("function", {}).get("description", "")
check("the description names total", "`total` is every card" in description, description[:200])
check("the description says how to count", "call with limit=1 and read `total`" in description)

if FAILURES:
    print(f"\n{len(FAILURES)} check(s) failed:")
    for failure in FAILURES:
        print(f"  - {failure}")
    sys.exit(1)
print("\nkanban_list total patch: all checks passed")
