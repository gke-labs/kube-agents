#!/usr/bin/env python3
"""Build gate for the shutdown-diagnostics names patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_shutdown_diag_names.py``. The applier proves each anchor matched once;
this proves the patched module leaves process arguments out of what the
gateway writes on a shutdown signal:

- ``_proc_summary`` of a process started with arguments reports the kernel's
  process name as its ``cmdline``, none of the arguments and not ``argv[0]``,
  and still reports its name, state and PID;
- the diagnostic script ``spawn_async_diagnostic`` writes runs ``ps`` with the
  command name (``comm``) and no ``a``/``f`` BSD listing, and ``pstree``
  without ``-a``.

Usage::

    cd /opt/hermes && python3 verify_shutdown_diag_names.py
"""

from __future__ import annotations

import inspect
import subprocess
import sys

from gateway import shutdown_forensics

# An argument no program name contains, so its absence is the patch's doing.
MARKER_ARG = "kube-agents-verify-argument"


def main() -> int:
    failures: list[str] = []
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", MARKER_ARG])
    try:
        summary = shutdown_forensics._proc_summary(child.pid)
    finally:
        child.kill()
        child.wait()
    cmdline = summary.get("cmdline", "")
    if MARKER_ARG in cmdline or "time.sleep" in cmdline:
        failures.append(f"_proc_summary cmdline carries arguments: {cmdline!r}")
    if not cmdline or cmdline != summary.get("name"):
        failures.append(f"_proc_summary cmdline {cmdline!r} is not the process name {summary.get('name')!r}")
    for key in ("pid", "name", "state"):
        if key not in summary:
            failures.append(f"_proc_summary lost {key!r}")

    script = inspect.getsource(shutdown_forensics.spawn_async_diagnostic)
    if "ps auxf" in script:
        failures.append("the diagnostic still runs `ps auxf`")
    if "comm --forest" not in script:
        failures.append("the diagnostic's ps does not list comm")
    if "pstree -plau" in script or "pstree -plu" not in script:
        failures.append("the diagnostic's pstree still prints arguments (-a)")

    if failures:
        print("shutdown-diag-names verify FAILED:\n  " + "\n  ".join(failures), file=sys.stderr)
        return 1
    print("shutdown-diag-names verify: names only in the process summary, ps and pstree")
    return 0


if __name__ == "__main__":
    sys.exit(main())
