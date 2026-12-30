#!/usr/bin/env python3
"""Wire tools/kanban_create_dedup.py into the Hermes source tree.

Run by ``deploy/docker/Dockerfile`` against ``/opt/hermes``. One anchored
edit in ``tools/kanban_tools.py`` plus an import trailer: right before
``kb.create_task`` inserts a row, ``kanban_create`` checks whether an active
card with the same ``(session_id, creator_task_id, LOWER(assignee), title)``
already exists and returns it instead of creating a duplicate (skipping when
``parents`` or ``idempotency_key`` is set).

Usage::

    python3 apply_kanban_create_dedup.py [HERMES_ROOT]   # default /opt/hermes
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

RELATIVE = "tools/kanban_tools.py"

ANCHOR = "        new_tid = kb.create_task(\n"
GATE = (
    "        # kube-agents patch: deduplicate identical active cards per creator within a session.\n"
    "        # See tools/kanban_create_dedup.py.\n"
    "        _dedup_resp = _kanban_dedup_active_card(conn, session_id, assignee, args.get(\"title\"), creator_task_id=self_tid, parents=parents, idempotency_key=args.get(\"idempotency_key\"))\n"
    "        if _dedup_resp:\n"
    "            return _dedup_resp\n"
    + ANCHOR
)

TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_create_dedup.py\n"
    "from tools.kanban_create_dedup import (  # noqa: E402\n"
    "    duplicate_active_card_response as _kanban_dedup_active_card,\n"
    ")\n"
)


def apply(root: Path) -> None:
    """Apply the patch under ``root``, or raise SystemExit with the reason."""
    patch = patchlib.Patch(root, RELATIVE, prefix="kanban_create_dedup")
    patch.refuse_if_patched("_kanban_dedup_active_card(")
    patch.substitute(ANCHOR, GATE, label="kanban_create dedup gate")
    patch.append(TRAILER)
    patch.commit("1 anchor")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
