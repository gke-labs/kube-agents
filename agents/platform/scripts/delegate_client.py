#!/usr/bin/env python3
"""A helper script's client for its delegate socket: ask for script children and wait for them.

A script run on a scriptsOnly profile whose worker has delegates on gets a unix
socket for its one task (``A2A_DELEGATE_SOCKET``) and a file naming what it may
ask for (``KA_DELEGATE_TARGETS_FILE``): the run's delegateTargets,
scopeClusters and scopeClustersSweep parts, as the gateway sent them. The worker serves the socket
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

A fan-out helper that sweeps more clusters than one round checks works through
them in several rounds, least recently checked first:

- ``sweep_plan(clusters, rounds, width, store)`` orders the clusters to check
  this run and splits them into at most ``rounds`` rounds of at most
  ``width``. It doesn't read the targets file: the caller passes the
  clusters, such as the ``scopeClusters`` page (the fixed first
  min(width, 16) names) or the ``scopeClustersSweep`` window, which the
  gateway moves on by one window a UTC day.
- ``record_checks(results, store)`` stamps each cluster whose child came back
  ``completed`` or ``failed``; any other end keeps its old stamp, so it goes
  first next run.
- ``unchecked(listed, results)`` names the listed clusters whose child didn't
  come back ``completed``, for the script's report. A ``failed`` end is named
  too: it can be a check that failed or a child that never started (the
  gateway sends a never-started or withdrawn child as failed, and the socket
  doesn't tell them apart).
- ``RoundGate(deadline_s)`` says whether one more round still fits before the
  worker's deadline reserve (``may_start``), learning each round's length
  (``round_done``).

The caller passes its own ``store`` (``load() -> dict``, ``save(dict) -> bool``),
so script mode, with no writable home, chooses where the record lives. Nothing
in the record, and no store failure, raises out of ``sweep_plan`` or
``record_checks``. A record that couldn't be read, or that carries another
version (a newer release's, say), is left as it was: neither saves over it.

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
import time
from collections.abc import Iterable, Sequence
from typing import Any, Protocol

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


# A cluster target, as the targets file lists it: (project, location, cluster).
Cluster = tuple[str, str, str]

# The record's version, and how long a cluster may go unlisted in every run
# before its stamp is dropped (it has left the scope): a window rotates, so a
# cluster missing from one run's list hasn't left.
CURSOR_VERSION = 1
DAY_S = 86400
PRUNE_AFTER_S = 30 * DAY_S
# How far ahead of now a stamp may be (clock skew between runs): a stamp
# further ahead, or before 0, reads as absent.
FUTURE_SLACK_S = DAY_S
# The child ends that are stamped: a failed end is stamped too, so a cluster
# that always fails doesn't hold the front of the queue. A failed end can be a
# check that failed or a child that never started (the socket doesn't tell
# them apart), so a never-started one goes to the back for one turn.
CHECKED_STATES = ("completed", "failed")
# The one child end that counts as checked in the report: unchecked() names
# every listed cluster whose child didn't end this way.
COMPLETED_STATE = "completed"


class CursorStore(Protocol):
    """Where the rotation record lives: a file, or a report record in script mode."""

    def load(self) -> dict: ...

    def save(self, state: dict) -> bool: ...


def cluster_key(c: Cluster) -> str:
    """The record's key for a cluster."""
    return "/".join(c)


def _is_version(raw: Any) -> bool:
    """Whether raw is a record of this version: "v" is exactly the int 1."""
    v = raw.get("v")
    return type(v) is int and v == CURSOR_VERSION


def _stamp(v: Any, now: float) -> float | None:
    """A stamp as a float, or None when it isn't a finite number (bools are
    not numbers here) within 0 <= v <= now + FUTURE_SLACK_S."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, int) and not 0 <= v <= now + FUTURE_SLACK_S:
        return None  # Checked as an int first: a huge int overflows float().
    v = float(v)
    # The range is also the finite check: NaN fails every comparison, and an
    # infinity is outside it.
    return v if 0 <= v <= now + FUTURE_SLACK_S else None


def _stamps(raw: Any, field: str, now: float) -> dict[str, float]:
    if not isinstance(raw, dict) or not _is_version(raw):
        return {}
    got = raw.get(field)
    if not isinstance(got, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in got.items():
        at = _stamp(v, now)
        if isinstance(k, str) and at is not None:
            out[k] = at
    return out


def _load(store: CursorStore, now: float) -> tuple[dict[str, float], dict[str, float], bool]:
    """The record's checked and seen stamps, and whether it is safe to save
    over. A load that raised, or a dict whose "v" is anything but the int 1,
    reads as empty and is not to be saved over, so history survives a passing
    read failure and a newer release's record survives a rollback. A missing
    record, or a malformed one with no "v", is fine to write."""
    try:
        raw = store.load()
    except Exception:  # A record that can't be read is "never checked", not a failed run.
        return {}, {}, False
    writable = not (isinstance(raw, dict) and "v" in raw and not _is_version(raw))
    return _stamps(raw, "checked", now), _stamps(raw, "seen", now), writable


def prune_after_s(listed: int, total: int | None) -> float:
    """How long a cluster may go unlisted before its stamp is dropped: 30 days,
    or two full turns of the window when that is longer, so a cluster is never
    dropped before its next listing is due. A window of ``listed`` names out of
    ``total`` comes round every ceil(total / listed) daily runs.

    The maths assumes one run a day. On a slower schedule a turn takes longer
    than this counts, so a cluster that really left is dropped, and so checked
    again if it comes back, sooner: never later. ``total`` is only for a
    genuinely rotating window; it must not be the targets page's Count, which
    is not the window's turn and would make the limit enormous."""
    if not total or listed <= 0 or total <= listed:
        return PRUNE_AFTER_S
    turns = -(-total // listed)
    return max(PRUNE_AFTER_S, 2 * turns * DAY_S)


def sweep_plan(clusters: Sequence[Cluster], rounds: int, width: int, store: CursorStore,
               *, total: int | None = None, now: float | None = None) -> list[list[Cluster]]:
    """The clusters to check this run, least recently checked first, in at most
    ``rounds`` rounds of at most ``width`` (a width under 1 is 1). A cluster
    never checked sorts first; a missing or malformed record, or a malformed
    stamp in it, means "never checked". Each listed cluster is marked seen, a
    stamped cluster with no good seen stamp starts its prune clock now, and a
    cluster unseen for longer than prune_after_s is dropped from the record.

    Pass ``total``, the sweep's count of every accepted cluster, only when
    ``clusters`` is a genuinely rotating window. The targets page is the fixed
    first min(width, 16) names: for it, leave ``total`` unset, and never pass
    the page's Count (see prune_after_s).

    The plan comes back whatever the store does: a save that fails or raises
    is a lost update, and a record that can't be read or has another version
    isn't saved over."""
    now = time.time() if now is None else now
    checked, seen, writable = _load(store, now)
    order: list[Cluster] = []
    known: set[Cluster] = set()
    for c in clusters:
        c = tuple(c)
        if c not in known:
            known.add(c)
            order.append(c)
    for c in order:
        seen[cluster_key(c)] = now
    for k in checked:
        seen.setdefault(k, now)
    limit = prune_after_s(len(order), total)
    stale = {k for k, at in seen.items() if now - at > limit}
    for k in stale:
        seen.pop(k, None)
        checked.pop(k, None)
    # Stable: equal stamps (never checked) keep the list's own order.
    order.sort(key=lambda c: checked.get(cluster_key(c), float("-inf")))
    rounds, width = max(0, rounds), max(1, width)
    take = order[: rounds * width]
    plan = [take[i:i + width] for i in range(0, len(take), width)]
    if not writable:
        return plan
    try:
        store.save({"v": CURSOR_VERSION, "checked": checked, "seen": seen})
    except Exception:  # A store that fails to save is a lost update, not a failed run.
        return plan
    return plan


def record_checks(results: Iterable[tuple[Cluster, str]], store: CursorStore,
                  *, now: float | None = None, stamp: Iterable[str] = CHECKED_STATES) -> bool:
    """Stamp each cluster whose child came back in one of ``stamp``: by default
    completed or failed (CHECKED_STATES). A failed end can be a check that
    failed or a child that never started, since the socket doesn't tell them
    apart; by default it is stamped all the same, so a cluster that always
    fails doesn't hold the front of the queue, and unchecked() still names it.
    A caller for whom a failed child is an unread cluster passes
    ``stamp=(COMPLETED_STATE,)``, so it goes first next run. Refused,
    unreported, not reached and not listed keep their old stamp.

    Returns whether the store saved the record: a caller logs a False and still
    reports its sweep, since a lost stamp only brings that cluster round again
    sooner. It is False without saving when the record couldn't be read or has
    another version, which is left as it was."""
    now = time.time() if now is None else now
    checked, seen, writable = _load(store, now)
    if not writable:
        return False
    stamped = frozenset(stamp)
    for c, state in results:
        if state in stamped:
            k = cluster_key(tuple(c))
            checked[k] = now
            seen[k] = now  # listed this run, whatever happened to sweep_plan's save
    try:
        return bool(store.save({"v": CURSOR_VERSION, "checked": checked, "seen": seen}))
    except Exception:  # A store that fails to save is a lost stamp, not a failed run.
        return False


def unchecked(listed: Sequence[Cluster], results: Iterable[tuple[Cluster, str]]) -> list[Cluster]:
    """The listed clusters this run didn't check, in list order: every one whose
    child didn't come back completed (COMPLETED_STATE), whether it failed,
    was refused, unreported, or not reached (past the rounds, or the gate). A
    failed end is named because it can be a check that failed or a child that
    never started: the socket doesn't tell them apart. The script's report
    names these as not checked, so none is counted as checked silently."""
    done = {tuple(c) for c, state in results if state == COMPLETED_STATE}
    out: list[Cluster] = []
    known: set[Cluster] = set()
    for c in listed:
        c = tuple(c)
        if c not in known and c not in done:
            known.add(c)
            out.append(c)
    return out


class RoundGate:
    """Whether one more round fits: the gate each fan-out parent runs.

    A round may start while elapsed + its estimate + tail_s + shortfall <=
    deadline_s - reserve, where reserve is the worker's own:
    max(120, 0.15 x deadline_s), capped at half (a2a/worker-adapter/childwait.go),
    and shortfall is max(0, tail_s - reserve): when the reserve is smaller than
    the tail, an overrunning round ended by the reserve would leave the tail
    short, so the gate keeps the difference back too. tail_s is the parent's
    own ledger, report and post.

    deadline_s should be the script's own bound, which the worker's reserve
    counts from: min(its timeoutSeconds, what was left of the task's deadline
    when it started). The worker passes the bound's end as KA_SCRIPT_DEADLINE
    (unix seconds), so the bound is that less the script's start; a
    timeoutSeconds alone can be optimistic. ``started`` should be the script's own start,
    on time.monotonic(); it defaults to when the gate is built. Elapsed is
    measured on the monotonic clock, and a clock before ``started`` reads as
    elapsed 0.

    A round's children don't all run at once: they share the install's
    unattended slots in the dispatcher (3 on a default install) and the
    profile's concurrency, so a round of 16 there runs in ceil(16 / 3) = 6
    waves. The estimate never assumes a round runs width-wide: once a round
    is timed, the slowest round so far is the estimate, waves and all.
    floor_s is one wave, a child's worst case (its 600 s deadline and about
    60 s): a minimum under the estimate, and all the first, untimed round
    needs to start. An overrun there is safe, since the worker's reserve ends
    the round and what's still in flight is reported "not checked", and
    starting checks more than waiting for a time that won't come."""

    RESERVE_FLOOR_S = 120.0
    RESERVE_SHARE = 0.15

    def __init__(self, deadline_s: float, *, floor_s: float = 660, tail_s: float = 300,
                 started: float | None = None):
        self.deadline_s = float(deadline_s)
        self.floor_s = float(floor_s)
        self.tail_s = float(tail_s)
        self.started = time.monotonic() if started is None else float(started)
        self.slowest = 0.0

    @classmethod
    def reserve(cls, deadline_s: float) -> float:
        """The worker's reserve for a bound of deadline_s."""
        return min(max(cls.RESERVE_FLOOR_S, cls.RESERVE_SHARE * deadline_s), deadline_s / 2)

    def may_start(self, *, now: float | None = None) -> bool:
        """Whether one more round fits; ``now`` is on time.monotonic()."""
        now = time.monotonic() if now is None else now
        elapsed = max(0.0, now - self.started)
        reserve = self.reserve(self.deadline_s)
        shortfall = max(0.0, self.tail_s - reserve)
        need = max(self.slowest, self.floor_s) + self.tail_s + shortfall
        return elapsed + need <= self.deadline_s - reserve

    def round_done(self, seconds: float) -> None:
        self.slowest = max(self.slowest, float(seconds))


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
