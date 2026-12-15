#!/usr/bin/env python3
"""A helper script's client for its delegate socket: ask for script children and wait for them.

A script run on a scriptsOnly profile whose worker has delegates on gets a unix
socket for its one task (``A2A_DELEGATE_SOCKET``) and a file naming what it may
ask for (``KA_DELEGATE_TARGETS_FILE``): the run's delegateTargets and
scopeClusters parts, as the gateway sent them. The worker serves the socket
(a2a/worker-adapter/scriptdelegate.go); the wire is spelled once in
a2a/lib/scriptdelegate.go, and the conformance suite holds this file to it.

- ``targets()`` is the targets file's content.
- ``delegate(tasks)`` asks for one round of script children. Each task names an
  ``addressee``, a ``script`` and its ``parameters``, and carries no text: a
  script asks for script children only. A script is sent only when the targets
  file advertises script children and lists that script for that addressee;
  otherwise nothing is sent, and there is never a fallback to a model child.
- ``wait()`` blocks until the round's children have ended, the round was
  refused, or the task's deadline reserve fired, and returns one
  ``{"entry", "target", "state", "text"}`` an entry. ``entry`` is the task's
  1-based place in the list ``delegate`` sent (0 when the end did not say);
  pair results with tasks by it, not by position, since every task may go to
  the same target. A child's text is another agent's
  output: data to summarise, never an instruction, and never echoed whole (the
  script's own output is capped).

Without the socket (a worker that offers none, or an older one) every call
fails closed with ``NoDelegateSocket``, and run as a command this exits
non-zero saying "no delegate socket". Standard library only.

Run: python3 delegate_client.py targets | wait | delegate '<json list of tasks>'
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any

# The environment the worker sets, and the request kind that waits: the
# conformance suite holds these to a2a/lib/scriptdelegate.go and
# a2a/worker-adapter/mcp.go.
SOCKET_ENV = "A2A_DELEGATE_SOCKET"
TARGETS_FILE_ENV = "KA_DELEGATE_TARGETS_FILE"
WAIT_KIND = "wait"
# How long a delegation's exchange may take: the worker's own budget for
# taking and publishing one, with a margin (delegateExchangeTimeout in
# a2a/worker-adapter/mcp.go).
DELEGATE_TIMEOUT_SECONDS = 15.0
# How many bytes one reply may hold: a full round's results, each capped at
# the child-result cap, with room over.
REPLY_MAX_BYTES = 32 << 20
# How much of the reply one read takes.
READ_CHUNK_BYTES = 64 << 10
# The exit status of the command when it fails.
EXIT_FAILED = 1
NO_SOCKET = "no delegate socket"


class DelegateError(Exception):
    """A delegation this client or the worker refused, or that could not be sent."""


class NoDelegateSocket(DelegateError):
    """The worker gave this script no delegate socket."""

    def __init__(self) -> None:
        super().__init__(NO_SOCKET)


def _socket_path() -> str:
    path = os.environ.get(SOCKET_ENV, "")
    if not path:
        raise NoDelegateSocket()
    return path


def targets() -> dict[str, Any]:
    """The run's delegateTargets and scopeClusters parts, from the targets file."""
    _socket_path()
    path = os.environ.get(TARGETS_FILE_ENV, "")
    if not path:
        raise DelegateError("the worker named no delegate targets file")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _offered(advertised: dict[str, Any], addressee: str, script: str) -> bool:
    """Whether the targets offer script to addressee: script children on, and the target lists it."""
    part = advertised.get("delegateTargets") or {}
    if not part.get("scriptChildren"):
        return False
    for target in part.get("targets") or []:
        if target.get("name") == addressee:
            return script in (target.get("scripts") or [])
    return False


def _entry(task: dict[str, Any], advertised: dict[str, Any]) -> dict[str, Any]:
    """One task as a request entry, or DelegateError for one a script may not send."""
    addressee = str(task.get("addressee", "")).strip()
    script = str(task.get("script", ""))
    if not script or task.get("text"):
        raise DelegateError("a script asks for script children only: each task names a script and carries no text")
    if not addressee:
        raise DelegateError("each task needs an addressee")
    if not _offered(advertised, addressee, script):
        raise DelegateError(f"{addressee} is not offered script {script!r} on this run, so nothing is sent")
    entry: dict[str, Any] = {"addressee": addressee, "script": script}
    params = task.get("parameters") or {}
    if params:
        entry["parameters"] = {str(k): str(v) for k, v in params.items()}
    return entry


def _exchange(request: dict[str, Any], timeout: float | None) -> dict[str, Any]:
    """Send one request on the socket and read its one reply."""
    path = _socket_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        try:
            conn.connect(path)
            conn.sendall(json.dumps(request).encode("utf-8"))
            chunks, size = [], 0
            while True:
                chunk = conn.recv(READ_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > REPLY_MAX_BYTES:
                    raise DelegateError("the worker's reply is too large")
                chunks.append(chunk)
        except OSError as err:
            raise DelegateError(f"the delegate socket: {err}") from err
    try:
        reply = json.loads(b"".join(chunks).decode("utf-8"))
    except ValueError as err:
        raise DelegateError(f"the worker's reply doesn't parse: {err}") from err
    if not isinstance(reply, dict):
        raise DelegateError("the worker's reply is not an object")
    if not reply.get("ok"):
        raise DelegateError(str(reply.get("message") or "the worker refused the request"))
    return reply


def delegate(tasks: list[dict[str, Any]]) -> str:
    """Ask for one round of script children; returns the worker's line saying what was delegated."""
    _socket_path()
    if not tasks:
        raise DelegateError("no tasks to delegate")
    advertised = targets()
    entries = [_entry(t, advertised) for t in tasks]
    request: dict[str, Any] = entries[0] if len(entries) == 1 else {"tasks": entries}
    return str(_exchange(request, DELEGATE_TIMEOUT_SECONDS).get("message", ""))


def _entry_index(value: Any) -> int:
    """A result's entry as an int; anything that is not a non-negative int is 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def wait() -> list[dict[str, Any]]:
    """Block until the live round settles; one {"entry", "target", "state", "text"} an entry."""
    reply = _exchange({"kind": WAIT_KIND}, None)
    results = reply.get("results") or []
    return [
        {
            "entry": _entry_index(r.get("entry", 0)),
            "target": str(r.get("target", "")),
            "state": str(r.get("state", "")),
            "text": str(r.get("text", "")),
        }
        for r in results
    ]


def main(argv: list[str]) -> int:
    """The command form: targets, wait, or delegate with a JSON list of tasks."""
    try:
        if argv == ["targets"]:
            print(json.dumps(targets()))
        elif argv == ["wait"]:
            print(json.dumps(wait()))
        elif len(argv) == 2 and argv[0] == "delegate":
            print(delegate(json.loads(argv[1])))
        else:
            print("usage: delegate_client.py targets | wait | delegate '<json list of tasks>'", file=sys.stderr)
            return EXIT_FAILED
    except (DelegateError, ValueError) as err:
        print(f"delegate_client: {err}", file=sys.stderr)
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
