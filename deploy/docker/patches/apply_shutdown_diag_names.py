"""Leave process command lines out of the gateway's shutdown diagnostics.

Three anchored edits in ``gateway/shutdown_forensics.py``. When the gateway
gets a shutdown signal it writes two things under ``$HERMES_HOME/logs``, which
is ``/opt/data/logs`` in the ``platform-agent`` container, on the data volume:

- ``gateway-shutdown-diag.log``, from ``spawn_async_diagnostic``: a ``ps auxf``
  listing and a ``pstree -plau`` tree. Both print each process's full command
  line.
- the ``Shutdown context`` warning in the gateway's log files, from
  ``format_context_for_log``, with the parent process's command line
  (``parent_cmdline``), which ``_proc_summary`` reads from
  ``/proc/<pid>/cmdline``.

Command lines persist on the data volume across pod restarts
(gke-labs/kube-agents#9235). The edits keep each process's name and drop its
arguments:

- ``ps`` lists user, PID, parent PID, CPU, memory, RSS, state, start and CPU
  time, then the command name (``comm``) in the same forest, sorted by CPU;
- ``pstree`` drops ``-a``. The image installs no ``psmisc``, so the command
  prints nothing there today; without ``-a`` it would print names only;
- ``_proc_summary`` reports the kernel's process name (``Name`` in
  ``/proc/<pid>/status``, the summary's ``name``) as its ``cmdline``, in place
  of ``/proc/<pid>/cmdline``. Not ``argv[0]``: a process can write anything
  there (``exec -a``, a rewritten process title).
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

FORENSICS_RELATIVE = "gateway/shutdown_forensics.py"

# Where the image installs Hermes, when no root is given.
DEFAULT_HERMES_ROOT = "/opt/hermes"

MARKER = "kube-agents patch: shutdown-diag-names"

# The process listing, as upstream writes it inside the shell script string.
PS_ANCHOR = "ps auxf --sort=-pcpu 2>/dev/null | head -60; "
PS_REPLACEMENT = (
    "ps -eo user,pid,ppid,pcpu,pmem,rss,stat,start,time,comm --forest --sort=-pcpu 2>/dev/null | head -60; "
)

# The process tree of the gateway; -a prints each process's arguments.
PSTREE_ANCHOR = "pstree -plau {os.getpid()} 2>/dev/null"
PSTREE_REPLACEMENT = "pstree -plu {os.getpid()} 2>/dev/null"

# The section headers name the listing they introduce.
PS_HEADER_ANCHOR = "echo '--- ps auxf (top 60 by cpu) ---'; "
PS_HEADER_REPLACEMENT = "echo '--- ps, names only (top 60 by cpu) ---'; "

# _proc_summary joins every argument of /proc/<pid>/cmdline with spaces.
CMDLINE_ANCHOR = (
    'summary["cmdline"] = data.replace(b"\\x00", b" ").decode("utf-8", errors="replace").strip()[:300]'
)
CMDLINE_REPLACEMENT = f'summary["cmdline"] = summary.get("name", "")  # {MARKER}'


def apply(root: Path) -> None:
    patch = patchlib.Patch(root, FORENSICS_RELATIVE, prefix="shutdown-diag-names")
    patch.refuse_if_patched(MARKER)
    patch.substitute(PS_HEADER_ANCHOR, PS_HEADER_REPLACEMENT, label="ps section header")
    patch.substitute(PS_ANCHOR, PS_REPLACEMENT, label="ps listing")
    patch.substitute(PSTREE_ANCHOR, PSTREE_REPLACEMENT, label="pstree")
    patch.substitute(CMDLINE_ANCHOR, CMDLINE_REPLACEMENT, label="_proc_summary cmdline")
    patch.commit("process names, no arguments, in the shutdown diagnostics")


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(DEFAULT_HERMES_ROOT)
    apply(root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
