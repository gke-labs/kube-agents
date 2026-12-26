"""Wire the Hermes cron off-switch's gate into the job store's due scan and fire claim.

Run by ``deploy/docker/Dockerfile`` against the Hermes tree at ``cron/jobs.py``.
The gate itself is ``tools/cron_off_gate.py``; read its docstring for what the
operator renders and why each choice was made.

Three edits:

- the imports: the gate, and the skip ledger's ``record_skip`` and reason,
  and ``_cron_off_gate_store``: the job store this context scans or claims in
  (``_current_cron_store``: a profile's own under a profile tick or
  ``use_cron_store``), which decides whose profile-scoped ids apply;
- in ``_get_due_jobs_locked``, before a job's ``enabled`` check and its
  evaluation: ``scan_job``. A yielded job is skipped *there*, before
  ``_evaluate_due_job`` stamps a ``pending_slot`` or a one-shot ``run_claim``:
  a job dropped after the scan would carry a stamp only a fire claim clears,
  which the next scan reads as a refused dispatch and restores as due, so the
  job would come back every tick. A recurring yielded job is moved to its next
  slot and recorded once as ``yielded``. A job our mark turned off that the
  operator no longer marks is turned back on here, before the ``enabled``
  check, so a lost replacement runs on Hermes cron again within a tick;
- in ``claim_job_for_fire``: a yielded job is refused. Every run-now path
  ends in that claim (``hermes cron run``, the agent's ``cronjob`` run actions,
  the dashboard's trigger and ``fire_due``), and none goes through the scan.

Nothing in ``cron/scheduler.py`` changes: the tick never sees a yielded job.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import patchlib  # noqa: E402

RELATIVE = "cron/jobs.py"

BUILD_MARKER = "kube-agents patch: Hermes cron off-switch"

IMPORT = "from utils import atomic_replace, atomic_write_text\n"

IMPORT_PATCHED = (
    "from utils import atomic_replace, atomic_write_text\n"
    "\n"
    "# kube-agents patch: Hermes cron off-switch (#5625): a job whose built-in\n"
    "# AgentSchedule runs it is skipped in the due scan and refused at the fire\n"
    "# claim. See tools/cron_off_gate.py.\n"
    "from tools import cron_off_gate as _cron_off_gate\n"
    "from tools.cron_skip_ledger import SKIP_YIELDED as _CRON_OFF_GATE_REASON\n"
    "from tools.cron_skip_ledger import record_skip as _cron_off_gate_record_skip\n"
    "\n"
    "\n"
    "def _cron_off_gate_store():\n"
    "    # The job store this context scans or claims in, whose profile decides\n"
    "    # which of the yield list's profile-scoped ids apply; None leaves the\n"
    "    # gate to read HERMES_HOME.\n"
    "    try:\n"
    "        return _current_cron_store().jobs_file\n"
    "    except Exception:\n"
    "        return None\n"
)

SCAN = (
    '            if not job.get("enabled", True):\n'
    "                continue\n"
    "            if _has_pause_marker(job):"
)

SCAN_PATCHED = (
    "            # kube-agents patch: Hermes cron off-switch (#5625). Before the enabled\n"
    "            # check (a job our mark turned off may be turned back on) and before\n"
    "            # _evaluate_due_job stamps anything. See tools/cron_off_gate.py.\n"
    "            if _cron_off_gate.scan_job(\n"
    "                job,\n"
    "                scan,\n"
    "                lambda _job: compute_next_run(_job.get(\"schedule\") or {}, scan.now.isoformat()),\n"
    "                _ensure_aware,\n"
    "                lambda _job_id: _cron_off_gate_record_skip(\n"
    "                    _job_id, source=\"builtin\", reason=_CRON_OFF_GATE_REASON),\n"
    "                store=_cron_off_gate_store(),\n"
    "            ):\n"
    "                continue\n"
    '            if not job.get("enabled", True):\n'
    "                continue\n"
    "            if _has_pause_marker(job):"
)

CLAIM = (
    "    def apply(jobs, _i, job):\n"
    "        if is_terminal_job(job) and not _is_recoverable_error_job(job):\n"
    "            return False\n"
    "        # Both enabled and pause markers must clear — a half-paused record must not claim."
)

CLAIM_PATCHED = (
    "    def apply(jobs, _i, job):\n"
    "        # kube-agents patch: Hermes cron off-switch (#5625): a run now of a job\n"
    "        # whose built-in AgentSchedule runs it would run it twice. Every run-now\n"
    "        # path claims here. See tools/cron_off_gate.py.\n"
    "        if _cron_off_gate.claim_refused(job, store=_cron_off_gate_store()):\n"
    "            return False\n"
    "        if is_terminal_job(job) and not _is_recoverable_error_job(job):\n"
    "            return False\n"
    "        # Both enabled and pause markers must clear — a half-paused record must not claim."
)


def apply(root: Path) -> None:
    """Apply the patch under ``root``, or raise SystemExit with the reason."""
    patch = patchlib.Patch(root, RELATIVE, prefix="cron_off_gate")
    patch.refuse_if_patched(BUILD_MARKER)
    patch.substitute(IMPORT, IMPORT_PATCHED, label="imports")
    patch.substitute(SCAN, SCAN_PATCHED, label="due scan: before the enabled check")
    patch.substitute(CLAIM, CLAIM_PATCHED, label="claim_job_for_fire: first check")
    patch.commit("3 anchors")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
