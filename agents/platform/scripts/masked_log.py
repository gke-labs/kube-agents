"""Run a command with its stdout and stderr masked on their way to a log file.

    masked_log.py [--append] LOG -- COMMAND [ARG...]

The session store's server writes ``session_kv_server.log`` from its own file
descriptors, so nothing between its output and the file applied the masking
``agent.log`` gets. This wrapper starts the command with both streams on one
pipe and passes what arrives through ``agent.credential_redaction.pump_masked``,
the same ``force=True`` redactor, before appending it to ``LOG``.

The wrapper lives exactly as long as the command: it exits with the command's
status once the command exits, and SIGTERM, SIGINT and SIGHUP sent to the
wrapper are passed on to the command. A signal sent to the command directly
reaches it as before, since it is a plain child.

If the masking module cannot be loaded, the wrapper writes one warning line to
``LOG`` and runs the command with its output discarded: the server still runs,
and nothing reaches the file unmasked. The pump itself never stops reading, so
a masking failure cannot block the server on a full pipe.

Without ``--append`` the log is truncated first, as the entrypoint's ``>``
redirect did.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import threading

FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
#: How long to let the pump write what the command left in the pipe after it
#: exits. A grandchild still holding the pipe open cannot keep the wrapper up.
DRAIN_SECONDS = 2.0
UNAVAILABLE_LINE = "kube-agents: output masking unavailable; discarding this server's output: {error}\n"
USAGE = "usage: masked_log.py [--append] LOG -- COMMAND [ARG...]"


def parse(argv: list[str]) -> tuple[bool, str, list[str]]:
    args = list(argv)
    append = False
    if args[:1] == ["--append"]:
        append = True
        args = args[1:]
    if len(args) < 3 or args[1] != "--":
        raise SystemExit(USAGE)
    return append, args[0], args[2:]


def load_pump():
    from agent.credential_redaction import pump_masked

    return pump_masked


def exit_status(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def run(argv: list[str], load=load_pump) -> int:
    append, log_path, command = parse(argv)
    sink = open(log_path, "a" if append else "w", encoding="utf-8", errors="replace", buffering=1)
    try:
        pump = load()
    except Exception as exc:  # noqa: BLE001 - the server must still start
        sink.write(UNAVAILABLE_LINE.format(error=repr(exc)))
        sink.flush()
        pump = None

    # Handlers first: a signal that arrives before the command exists is held
    # and sent as soon as it does, so the wrapper can't die and leave the
    # command running with a pipe nobody reads.
    children: list[subprocess.Popen] = []
    held: list[int] = []

    def forward(signum, _frame):
        if not children:
            held.append(signum)
            return
        try:
            children[0].send_signal(signum)
        except ProcessLookupError:
            pass

    for signum in FORWARDED_SIGNALS:
        signal.signal(signum, forward)

    child = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if pump else subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    children.append(child)
    for signum in held:
        forward(signum, None)

    drain = None
    if pump is not None:
        read_fd = child.stdout.fileno()
        drain = threading.Thread(target=pump, args=(read_fd, sink), daemon=True)
        drain.start()
    returncode = child.wait()
    if drain is not None:
        drain.join(DRAIN_SECONDS)
    return exit_status(returncode)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
