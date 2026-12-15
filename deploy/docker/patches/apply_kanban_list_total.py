#!/usr/bin/env python3
"""Wire tools/kanban_list_total.py into the Hermes source tree.

Run by ``deploy/docker/Dockerfile`` against ``/opt/hermes``. Two anchored edits
and an import trailer:

- ``tools/kanban_tools.py``: the ``kanban_list`` handler's reply gains
  ``total`` and ``by_status`` (``kanban_list_total.list_totals``), ahead of
  ``tasks``, counted on the handler's own connection inside ``with _board``.
- ``tools/kanban_tools_schemas.py``: the tool's description says what the two
  fields are and how to count with them, since a field the model never reads
  about it does not use.

``apply_kanban_list_order.py`` also edits ``_handle_list`` (its ``list_tasks``
call, three lines above this reply) and the tool's parameters, not its
description; the two share no line and are tested stacked in either order
(``test_kanban_list_order.py``). No other patch touches ``_handle_list`` or
the ``kanban_list`` description (``kanban_worker_tools`` edits the
registration loop, ``kanban_progress_lines`` and ``kanban_result_required``
other schemas), so this is order-independent;
its import trailer is appended the way ``apply_kanban_comment_status.py``
appends its own. Each anchor carries the line above the edit, so an upstream
refactor that moves the reply fails the build instead of patching whatever
inherited the line.

Why the change is needed is in the module docstring of
``deploy/docker/patches/kanban_list_total.py``. Usage::

    python3 apply_kanban_list_total.py [HERMES_ROOT]   # default /opt/hermes
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

PREFIX = "kanban_list_total"
TOOLS_RELATIVE = "tools/kanban_tools.py"
SCHEMAS_RELATIVE = "tools/kanban_tools_schemas.py"

# The page is cut on the line above; the reply opens on the next. Both stay
# inside `with _board(...) as (kb, conn):`, where `conn` is still open.
HANDLER_ANCHOR = (
    "        tasks = rows[:limit]\n"
    "        return json.dumps({\n"
    '            "tasks": [_task_summary_dict(kb, conn, t) for t in tasks],\n'
)

HANDLER_PATCHED = (
    "        tasks = rows[:limit]\n"
    "        return json.dumps({\n"
    "            # kube-agents patch: `count` is the page; `total` (and, with no\n"
    "            # status filter, `by_status`) is the board under the same filters.\n"
    "            # See tools/kanban_list_total.py.\n"
    "            **_kanban_list_totals(\n"
    '                kb, conn, assignee=args.get("assignee"), status=args.get("status"),\n'
    '                tenant=args.get("tenant"), include_archived=include_archived),\n'
    '            "tasks": [_task_summary_dict(kb, conn, t) for t in tasks],\n'
)

SCHEMA_ANCHOR = (
    '        "counts. Bounded to 50 rows by default, 200 max, with truncation "\n'
    '        "metadata. Also recomputes ready tasks before listing, matching the "\n'
)

SCHEMA_PATCHED = (
    '        "counts. Bounded to 50 rows by default, 200 max, with truncation "\n'
    '        "metadata. `count` is the rows on this page; `total` is every card "\n'
    '        "matching the filters, and `by_status` counts them per status when "\n'
    '        "no status filter is set. To count cards, call with limit=1 and "\n'
    '        "read `total`. Also recomputes ready tasks before listing, matching the "\n'
)

TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_list_total.py\n"
    "from tools.kanban_list_total import (  # noqa: E402\n"
    "    list_totals as _kanban_list_totals,\n"
    ")\n"
)

# Each patched text keeps its anchor's first line, so anchor counting alone
# cannot tell "not yet applied" from "applied twice".
HANDLER_SENTINEL = "**_kanban_list_totals("
SCHEMA_SENTINEL = "read `total`."


def apply(root: Path) -> None:
    """Apply both edits under ``root``, or raise SystemExit with the reason."""
    tools = patchlib.Patch(root, TOOLS_RELATIVE, prefix=PREFIX)
    tools.refuse_if_patched(HANDLER_SENTINEL)
    tools.substitute(HANDLER_ANCHOR, HANDLER_PATCHED, label="kanban_list reply")
    tools.append(TRAILER)
    schemas = patchlib.Patch(root, SCHEMAS_RELATIVE, prefix=PREFIX)
    schemas.refuse_if_patched(SCHEMA_SENTINEL)
    schemas.substitute(SCHEMA_ANCHOR, SCHEMA_PATCHED, label="kanban_list description")
    tools.commit("1 anchor")
    schemas.commit("1 anchor")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
