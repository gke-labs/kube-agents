#!/usr/bin/env python3
"""Wire tools/kanban_list_order.py into the Hermes source tree.

Run by ``deploy/docker/Dockerfile`` against ``/opt/hermes``. Two anchored edits
and an import trailer:

- ``tools/kanban_tools.py``: the ``kanban_list`` handler passes
  ``order_by=_kanban_list_order_by(kb, args.get("order"))`` to ``list_tasks``.
- ``tools/kanban_tools_schemas.py``: the tool's parameters gain ``order``
  (``priority``, ``newest``, ``recently-finished``), described where the model
  reads the other filters.

The handler edit is the ``list_tasks`` call; ``apply_kanban_list_total.py``
edits the reply three lines below it, and its schema edit is the description,
not the parameters, so the two share no line and apply in either order. The
import trailer is appended the way the other ``kanban_tools.py`` patches append
theirs. Each anchor carries the line above the edit, so an upstream refactor
that moves the call fails the build instead of patching whatever inherited it.

Why the change is needed is in the module docstring of
``deploy/docker/patches/kanban_list_order.py``. Usage::

    python3 apply_kanban_list_order.py [HERMES_ROOT]   # default /opt/hermes
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

PREFIX = "kanban_list_order"
TOOLS_RELATIVE = "tools/kanban_tools.py"
SCHEMAS_RELATIVE = "tools/kanban_tools_schemas.py"

HANDLER_ANCHOR = (
    "        # One extra row lets the output report truncation without dumping the board.\n"
    "        rows = kb.list_tasks(\n"
    '            conn, assignee=args.get("assignee"), status=args.get("status"),\n'
    '            tenant=args.get("tenant"), include_archived=include_archived, limit=limit + 1)\n'
)

HANDLER_PATCHED = (
    "        # One extra row lets the output report truncation without dumping the board.\n"
    "        rows = kb.list_tasks(\n"
    '            conn, assignee=args.get("assignee"), status=args.get("status"),\n'
    '            tenant=args.get("tenant"), include_archived=include_archived, limit=limit + 1,\n'
    "            # kube-agents patch: newest or most recently finished first on\n"
    "            # request. See tools/kanban_list_order.py.\n"
    '            order_by=_kanban_list_order_by(kb, args.get("order")))\n'
)

SCHEMA_ANCHOR = (
    '        "include_archived": _prop("boolean", "Include archived tasks. Defaults to false."),\n'
    '        "limit": _prop("integer", "Optional maximum rows to return (default 50, max 200)."),\n'
)

SCHEMA_PATCHED = (
    '        "include_archived": _prop("boolean", "Include archived tasks. Defaults to false."),\n'
    '        "limit": _prop("integer", "Optional maximum rows to return (default 50, max 200)."),\n'
    '        "order": {\n'
    '            "type": "string",\n'
    '            "enum": ["priority", "newest", "recently-finished"],\n'
    '            "description": (\n'
    '                "Optional row order. `priority` (the default): highest priority, then "\n'
    '                "oldest first. `newest`: most recently filed first. "\n'
    '                "`recently-finished`: most recently completed first. A page holds at "\n'
    '                "most 200 rows, so for the latest cards on a large board pass an order "\n'
    '                "with a small limit."\n'
    "            ),\n"
    "        },\n"
)

TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_list_order.py\n"
    "from tools.kanban_list_order import (  # noqa: E402\n"
    "    order_by as _kanban_list_order_by,\n"
    ")\n"
)

# Each patched text keeps its anchor's first lines, so anchor counting alone
# cannot tell "not yet applied" from "applied twice".
HANDLER_SENTINEL = "order_by=_kanban_list_order_by("
SCHEMA_SENTINEL = '"enum": ["priority", "newest", "recently-finished"]'


def apply(root: Path) -> None:
    """Apply both edits under ``root``, or raise SystemExit with the reason."""
    tools = patchlib.Patch(root, TOOLS_RELATIVE, prefix=PREFIX)
    tools.refuse_if_patched(HANDLER_SENTINEL)
    tools.substitute(HANDLER_ANCHOR, HANDLER_PATCHED, label="kanban_list list_tasks call")
    tools.append(TRAILER)
    schemas = patchlib.Patch(root, SCHEMAS_RELATIVE, prefix=PREFIX)
    schemas.refuse_if_patched(SCHEMA_SENTINEL)
    schemas.substitute(SCHEMA_ANCHOR, SCHEMA_PATCHED, label="kanban_list parameters")
    tools.commit("1 anchor")
    schemas.commit("1 anchor")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
