#!/usr/bin/env python3
"""Wire tools/kanban_spillover_refile.py into the Hermes source tree.

Run by ``deploy/docker/Dockerfile`` against ``/opt/hermes``, after
``apply_kanban_wake_guard.py``, ``apply_api_session_stop.py`` and
``apply_kanban_spillover_guard.py``: both anchors are lines those patches
wrote, so this one fails loudly if any is missing or changes.

- ``gateway/platforms/api_server.py``: just before ``_run_agent``'s executor
  call (which the wake guard wraps in ``_kanban_wake_carry`` and the
  session-stop patch in ``_kube_session_stop.carry``), the turn function is
  wrapped in ``turn_scoped``, so the turn has one fresh state that every tool
  call shares. The executor line is left unchanged for those patches' gates.
- ``tools/kanban_tools.py``: ``kanban_create``'s spillover gate tells
  ``note_refusal`` what it refused, and a card it lets through is checked by
  ``refuse_refile``.

Why the change is needed is documented in the module docstring of
``deploy/docker/patches/kanban_spillover_refile.py``. Usage::

    python3 apply_kanban_spillover_refile.py [HERMES_ROOT]   # default /opt/hermes
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

API_RELATIVE = "gateway/platforms/api_server.py"
TOOLS_RELATIVE = "tools/kanban_tools.py"

# The executor line as the wake guard and then the session-stop patch leave it
# (apply_api_session_stop's replacement of apply_kanban_wake_guard.EXECUTOR_PATCHED).
EXECUTOR_ANCHOR = (
    "            return await loop.run_in_executor(None, _kanban_wake_carry(_kube_session_stop.carry(self, _run)))\n"
)
# The executor line itself is left as it is: the wake guard's and the
# session-stop patch's build gates each check their part of it. The turn
# function is wrapped on the line before instead, so both carries wrap it.
EXECUTOR_PATCHED = (
    "            # kube-agents patch: the turn gets one fresh state for the spillover\n"
    "            # re-refusal (#9579). See tools/kanban_spillover_refile.py.\n"
    "            _run = _kanban_spill_turn(_run)\n"
) + EXECUTOR_ANCHOR
API_TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_spillover_refile.py\n"
    "from tools.kanban_spillover_refile import turn_scoped as _kanban_spill_turn  # noqa: E402\n"
)

# The spillover guard's gate (apply_kanban_spillover_guard.GATE, after its anchor).
GATE_ANCHOR = (
    '    _spillover_err = _kanban_refuse_spillover_reference(title, args.get("body"))\n'
    "    if _spillover_err:\n"
    "        return tool_error(_spillover_err)\n"
)
GATE_PATCHED = (
    '    _spillover_err = _kanban_refuse_spillover_reference(title, args.get("body"))\n'
    "    if _spillover_err:\n"
    "        # kube-agents patch: keep what the refused card's saved result held,\n"
    "        # for this turn (#9579). See tools/kanban_spillover_refile.py.\n"
    '        _kanban_spill_note_refusal(title, args.get("body"), assignee)\n'
    "        return tool_error(_spillover_err)\n"
    "    # kube-agents patch: a re-file that carries none of that listing is\n"
    "    # refused once more (#9579). See tools/kanban_spillover_refile.py.\n"
    '    _refile_err = _kanban_spill_refuse_refile(title, args.get("body"), assignee)\n'
    "    if _refile_err:\n"
    "        return tool_error(_refile_err)\n"
)
TOOLS_TRAILER = (
    "\n\n# kube-agents patch: see tools/kanban_spillover_refile.py\n"
    "from tools.kanban_spillover_refile import (  # noqa: E402\n"
    "    note_refusal as _kanban_spill_note_refusal,\n"
    "    refuse_refile as _kanban_spill_refuse_refile,\n"
    ")\n"
)


def apply(root: Path) -> None:
    """Apply the patch under ``root``, or raise SystemExit with the reason."""
    api = patchlib.Patch(root, API_RELATIVE, prefix="kanban_spillover_refile")
    api.refuse_if_patched("_kanban_spill_turn(")
    api.substitute(EXECUTOR_ANCHOR, EXECUTOR_PATCHED, label="turn state on the executor call")
    api.append(API_TRAILER)
    api.commit("1 anchor")

    tools = patchlib.Patch(root, TOOLS_RELATIVE, prefix="kanban_spillover_refile")
    tools.refuse_if_patched("_kanban_spill_refuse_refile(")
    tools.substitute(GATE_ANCHOR, GATE_PATCHED, label="kanban_create re-file gate")
    tools.append(TOOLS_TRAILER)
    tools.commit("1 anchor")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
