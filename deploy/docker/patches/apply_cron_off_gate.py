"""Skip yielded jobs at the cron tick: the image's half of the Hermes cron off-switch.

Run by ``deploy/docker/Dockerfile`` against the Hermes tree at
``cron/scheduler.py``. The gate itself is ``tools/cron_off_gate.py``; read its
docstring for what the operator renders and why each choice was made.

Two edits:

- the import, beside the skip ledger's;
- in ``tick``, right after ``advance_next_runs``: the due jobs the operator's
  list yields are dropped before any is submitted, each recorded as a skip with
  reason ``yielded``. The advance has already happened, so a yielded job's
  ``next_run_at`` moves on as any skipped occurrence's does and it is not due
  again on the next tick; its ``last_run_at`` is untouched. A tick left with
  nothing to run returns as the idle tick does, sweeping MCP orphans; the
  ``finally`` still releases the tick lock.

**Must run after ``apply_cron_skip_ledger.py``.** The import anchor is text
that patch inserts, and the gate records through its ``record_skip``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

RELATIVE = "cron/scheduler.py"

BUILD_MARKER = "kube-agents patch: Hermes cron off-switch"

ORDER_HINT = (
    "Upstream moved, or the import anchor is missing because apply_cron_skip_ledger.py "
    "(which inserts it) did not run first: check the Dockerfile's order before "
    "re-deriving the anchor."
)

IMPORT = (
    "    SKIP_INTERPRETER_SHUTDOWN,\n"
    "    record_skip,\n"
    ")\n"
)

IMPORT_PATCHED = (
    "    SKIP_INTERPRETER_SHUTDOWN,\n"
    "    record_skip,\n"
    ")\n"
    "# kube-agents patch: Hermes cron off-switch (#5625): a job whose built-in\n"
    "# AgentSchedule runs is skipped here. See tools/cron_off_gate.py.\n"
    "from tools.cron_off_gate import filter_due as _cron_off_gate_filter\n"
    "from tools.cron_skip_ledger import SKIP_YIELDED\n"
)

ADVANCE = '        advance_next_runs([job["id"] for job in due_jobs])\n'

ADVANCE_PATCHED = (
    '        advance_next_runs([job["id"] for job in due_jobs])\n'
    "\n"
    "        # kube-agents patch: Hermes cron off-switch (#5625). After the\n"
    "        # advance, so a yielded job's next_run_at moves on as any skip's\n"
    "        # does; before any submit, so it never runs. The list is only the\n"
    "        # operator's mounted file. See tools/cron_off_gate.py.\n"
    "        due_jobs = _cron_off_gate_filter(\n"
    "            due_jobs,\n"
    '            lambda _job_id: record_skip(_job_id, source="builtin", reason=SKIP_YIELDED),\n'
    "        )\n"
    "        if not due_jobs:\n"
    "            _sweep_mcp_orphans()\n"
    "            return 0\n"
)


def apply(root: Path) -> None:
    """Apply the patch under ``root``, or raise SystemExit with the reason."""
    patch = patchlib.Patch(root, RELATIVE, prefix="cron_off_gate", note=ORDER_HINT)
    patch.refuse_if_patched(BUILD_MARKER)
    patch.substitute(IMPORT, IMPORT_PATCHED, label="import beside the skip ledger's")
    patch.substitute(ADVANCE, ADVANCE_PATCHED, label="tick: after advance_next_runs")
    patch.commit("2 anchors")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
