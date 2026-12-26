#!/usr/bin/env python3
"""Build gate for kanban_create per-session deduplication.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_kanban_create_dedup.py``. Replays duplicate ``kanban_create`` calls
through the real patched ``tools.kanban_tools._handle_create`` on a real
Hermes board and checks that the inserted call introduces no unbound names.

Usage::

    cd /opt/hermes && python3 verify_kanban_create_dedup.py
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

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
for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_KEY"):
    os.environ.pop(var, None)

from hermes_cli import kanban_db as K  # noqa: E402
from hermes_cli import kanban_db_connect as KC  # noqa: E402
import tools.kanban_tools as kt  # noqa: E402

conn = KC.connect(DB)


def create(**args):
    return json.loads(kt._handle_create(args))


def cards() -> int:
    return int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])


print("wiring:")
check("the create handler resolved the import", hasattr(kt, "_kanban_dedup_active_card"))

src_path = Path(kt.__file__)
tree = ast.parse(src_path.read_text(encoding="utf-8"))
dedup_calls = [
    node
    for node in ast.walk(tree)
    if isinstance(node, ast.Call)
    and isinstance(node.func, ast.Name)
    and node.func.id == "_kanban_dedup_active_card"
]
check("exactly one dedup call in tools/kanban_tools.py", len(dedup_calls) == 1, f"found {len(dedup_calls)}")
if dedup_calls:
    unbound = patchlib.unbound(tree, dedup_calls[0])
    check("inserted dedup call has no unbound locals", unbound == [], f"unbound={unbound}")

print("deduplication replay:")
first = create(assignee="platform", title="List namespaces on cluster-a", session_id="sess-1")
check("first card is created", first.get("ok") and not first.get("deduplicated"), str(first))
first_id = first["task_id"]

second = create(assignee="Platform", title="List namespaces on cluster-a", session_id="sess-1")
check(
    "repeat with mixed-case assignee returns existing card",
    second.get("ok") and second.get("deduplicated") is True and second.get("task_id") == first_id,
    str(second),
)
check("no duplicate row was inserted", cards() == 1, f"cards={cards()}")

other_session = create(assignee="platform", title="List namespaces on cluster-a", session_id="sess-2")
check(
    "same title in another session creates a new card",
    other_session.get("ok") and not other_session.get("deduplicated") and other_session.get("task_id") != first_id,
    str(other_session),
)
check("second session increased card count to 2", cards() == 2, f"cards={cards()}")

K.claim_task(conn, first_id)
K.complete_task(conn, first_id, summary="done", result="namespaces listed")
after_done = create(assignee="platform", title="List namespaces on cluster-a", session_id="sess-1")
check(
    "after first card completes, same title creates a new card",
    after_done.get("ok") and not after_done.get("deduplicated") and after_done.get("task_id") != first_id,
    str(after_done),
)
check("completed card allows new row (count 3)", cards() == 3, f"cards={cards()}")

print("creator scoping and parents bypass:")
parent_a = create(assignee="platform", title="Parent A", session_id="sess-fanout")
parent_b = create(assignee="platform", title="Parent B", session_id="sess-fanout")
K.claim_task(conn, parent_a["task_id"])
K.claim_task(conn, parent_b["task_id"])
os.environ["HERMES_KANBAN_TASK"] = parent_a["task_id"]
try:
    child_a1 = create(
        assignee="platform",
        title="Parent A",
        session_id="sess-fanout",
        parents=[parent_a["task_id"]],
    )
    check(
        "follow-up with parents=[self] and same title bypasses dedup",
        child_a1.get("ok") and not child_a1.get("deduplicated") and child_a1.get("task_id") != parent_a["task_id"],
        str(child_a1),
    )
finally:
    os.environ.pop("HERMES_KANBAN_TASK", None)
os.environ["HERMES_KANBAN_TASK"] = parent_a["task_id"]
try:
    p1_child = create(assignee="cluster-a", title="Check node health", session_id="sess-fanout")
    p1_repeat = create(assignee="cluster-a", title="Check node health", session_id="sess-fanout")
    check(
        "same creator looping returns its existing child",
        p1_repeat.get("deduplicated") is True and p1_repeat.get("task_id") == p1_child["task_id"],
        str(p1_repeat),
    )
finally:
    os.environ.pop("HERMES_KANBAN_TASK", None)
os.environ["HERMES_KANBAN_TASK"] = parent_b["task_id"]
try:
    p2_child = create(assignee="cluster-a", title="Check node health", session_id="sess-fanout")
    check(
        "different creator in same session gets its own child card",
        p2_child.get("ok") and not p2_child.get("deduplicated") and p2_child.get("task_id") != p1_child["task_id"],
        str(p2_child),
    )
finally:
    os.environ.pop("HERMES_KANBAN_TASK", None)

conn.close()
if FAILURES:
    sys.exit(f"verify_kanban_create_dedup: {len(FAILURES)} failure(s): {FAILURES}")
print("verify_kanban_create_dedup: all checks passed")
