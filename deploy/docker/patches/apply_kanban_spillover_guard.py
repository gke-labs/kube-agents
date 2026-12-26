#!/usr/bin/env python3
"""Wire tools/kanban_spillover_guard.py into the Hermes source tree.

Run by ``deploy/docker/Dockerfile`` against ``/opt/hermes``. One anchored
edit in ``tools/kanban_tools.py`` plus an import trailer: the
``kanban_create`` handler consults the refusal right after it parses
``parents``, its last argument, before it opens the board, so a refused
card costs no board connection. The anchor is upstream's own line, which no
other ``kanban_create`` patch edits.

Why the change is needed is documented in the module docstring of
``deploy/docker/patches/kanban_spillover_guard.py``. Usage::

    python3 apply_kanban_spillover_guard.py [HERMES_ROOT]   # default /opt/hermes
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

RELATIVE = "tools/kanban_tools.py"

# In the kanban_create handler, the last argument parsed before `with _board(...)`.
ANCHOR = '    parents = _coerce_str_list(args.get("parents") or [], "parents", "task ids")\n'
GATE = ANCHOR + (
    "    # kube-agents patch: a card naming the creator's own saved tool result\n"
    "    # sends its worker after a file it can't see (#9314). See\n"
    "    # tools/kanban_spillover_guard.py.\n"
    '    _spillover_err = _kanban_refuse_spillover_reference(title, args.get("body"))\n'
    "    if _spillover_err:\n"
    "        return tool_error(_spillover_err)\n"
)

TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_spillover_guard.py\n"
    "from tools.kanban_spillover_guard import (  # noqa: E402\n"
    "    refuse_spillover_reference as _kanban_refuse_spillover_reference,\n"
    ")\n"
)


def apply(root: Path) -> None:
    """Apply the patch under ``root``, or raise SystemExit with the reason."""
    patch = patchlib.Patch(root, RELATIVE, prefix="kanban_spillover_guard")
    patch.refuse_if_patched("_kanban_refuse_spillover_reference(")
    patch.substitute(ANCHOR, GATE, label="kanban_create spillover gate")
    patch.append(TRAILER)
    patch.commit("1 anchor")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
