"""Seconds a run spent waiting on the model, from hermes' span store.

``latency`` (the run's wall clock) and ``turn1_s`` count the harness, the tools
and the hand-offs between agents as well as the model. hermes_otel writes one
span per model call, named ``api.<model alias>``, to the profile's live store
(:data:`SPAN_STORE`, beside its ``state.db``) with the call's ``duration_ms``
and its ``session.id``. The sum here is over the front door's opening turn
and each delegated worker's session. Workers run side by side and their
seconds add up, so the sum can exceed the run's wall clock. An install that
runs with the plugin off (the site's telemetry page says when) writes no
span, and nothing is recorded there.

Of the front door's session only the calls that began before its opening
turn returned are summed, on either transport, when that moment is known
(without it every call of the session is, and the sum is a part). A later
turn on the conversation is left out, whoever sent it: the wake hermes runs
in the session that filed a card once the card sends word back, and a status
turn the harness makes over the agent API. On an ordinary ask the harness
does not send, await or grade that wake (a ``card_wake`` replay sends a
planted card's wake as its opening turn, and is a directive run), so one of
its calls can still be running at the read, and a call that has not ended
has no span; a status turn runs in the same stretch of the session, where
its calls are not told from a wake's. So a whole sum holds no seconds the
model took to relay a card's result, on either transport.

The store keeps only each kind's newest rows, so it is read straight after the
run: the workers' sessions inside :mod:`worker_trajectory`'s pod read, before a
per-run Cluster Agent profile is pruned, and the front door's from the harness
once the run returns.

The sum is written as :data:`SECONDS_KEY` only when every session the run is
known to have used was read in full, and as :data:`PARTIAL_KEY` otherwise: a
sum the checks below do not vouch for goes under the other name, which
nothing downstream reads, with the reasons beside it (:data:`WHY_KEY`). A
part is not a lower bound: read with no floor or with no bound on the
opening turn it can hold calls that are not the run's or not the opening
turn's, and a turn that began beside the opening turn is summed with it.
In full means all of:

- the prompt opens with no bench directive: a directive run holds
  conversations the harness does not name here (a second turn's session,
  filler conversations, a throwaway profile's);
- the run recorded no error: a turn the harness gave up on, a task that did
  not complete and a card archived at the delegation ceiling each stop an
  agent that may be inside a model call, and a call that never ended
  writes no span;
- the delegation wait reached its settle step, which reads the workers: a
  run that never got there (the wait turned off, a flow that returns
  before it) may have filed a card whose worker nobody read;
- the front door's session is known and its read answered, and the worker
  read left no card or session unread (``worker_trajectory.GAP_ENTRY``,
  apart from the gaps that cost no session its entry);
- every attempt the worker read holds ended on an outcome a worker gives
  its own attempt (``worker_trajectory.OUTCOMES_A_WORKER_GIVES``). hermes
  closes an attempt over a worker that ran past its runtime, lost its
  claim or died, and the card can finish on a later attempt; a worker
  stopped inside a model call leaves no span of it while its session can
  still carry the end stamp. A worker out of its turn budget records the
  runtime stop's outcome, or the failure breaker's when the charge
  trips it, with no call cut, and makes a part all the same, as does an
  attempt that never started a worker. An attempt with no outcome has
  not ended. The outcome is all this tests, and the image can stop a
  worker and close its attempt under one of those outcomes (below,
  under what is not counted);
- on the inject door, the door said the platform agent ran the turn alone:
  the task ran on no session pod and its chain minted no child task. A
  session pod runs no hermes, so its calls are in no store read here. A
  child task runs where the chain addressed it: on a profile, or on
  platform in the conversation's own hermes session (the one read here as
  the front door's). With either on the record the session read here is
  not known to hold all of the turn's calls, and a door that does not say
  is not a yes;
- the run's floor is known (the pod's clock, read before the agent was
  invoked): without it nothing says which calls are the run's;
- the moment the opening turn returned is known on the pod's clock (an
  upper bound: the second after the floor plus the harness's own time
  from asking for it to the turn's return, rounded up), every call of the
  front door's carries a start to hold against it, and the session's own
  store shows one turn begun by then. hermes writes a turn's user message
  there before the turn's first model call, so a second user message by
  then is counted as another turn begun beside the opening turn or
  straight after it: a wake that came early, an attempt at the turn the
  harness gave up on that reached the agent all the same, a second
  message the inject door's bridge sent inside the task. (hermes also
  files a delegation's delivery there as a user message with no turn
  behind it; it counts the same, and makes a part.) Two calls at once in
  one session leave one span between them
  (the plugin tracks an open call under its task id, which hermes' API
  server sets to the session's id), and a call still running at the
  read has none;
- every one of those sessions was read and has a model-call span that ended
  in the run, and the pod read found it whole (:data:`IN_POD_FUNCTION`):
  its store still holds the rows written since the run began, none of its
  calls ended before the run began (such a call is left out of the sum),
  each of its calls carries seconds to sum (one with a duration below
  zero or not finite, or with none and no start and end to take one
  from, is left out too),
  the session neither continues another session nor was continued by one,
  and a worker's session carries hermes' end stamp, so its worker has
  stopped calling the model. The front door's session is not asked for
  the stamp: the API server keeps a conversation's session open.

Not counted either way: a model call hermes makes outside a session's
``api.`` spans; a call whose span row the plugin's store did not take (it
drops a row whose insert fails); a session the run set off that is
neither the front door's nor a delegated card's; a turn on the front
door's conversation after its opening turn returned (above; a part read
with no bound on the opening turn does count it); and a call a worker was
inside when the image stopped it and closed its attempt under an outcome
a worker also gives. These patches under ``deploy/docker/patches/`` do:
the fan-out reaper stops a per-cluster child that has run for its bound
(``FANOUT_CHILD_MAX_SECONDS``) and completes the card itself
(``kanban_fanout_reaper.py``); the admission patch stops a worker over
its memory cap and blocks the card (``kanban_admission.py``); and a block
made from outside the card's run, by the CLI or the dashboard, on a
running card ends the attempt and stops its worker
(``kanban_ended_run.py``). The attempt then reads completed or blocked
and the session can still carry its end stamp, with no span of the call.
The board keeps a mark of each (the reaper's and the outside block's own
events, the capacity block's kind), which the worker read does not take.

The bound on the opening turn's return is good to a few seconds. A call
hermes begins in the front door's session inside that margin with no turn
of its own (the review fork it can start after a turn runs under the
session's id and writes no user message) is summed when it has ended by
the read, and not when it has not.

``hack/replay-proxy/baseline_report.py`` reports a different sum,
``model_time_s``: the ``latency_ms`` of every request the replay proxy logged
for a build, on a lane that runs the proxy. This one needs no proxy and is
per run.
"""

from __future__ import annotations

import json
import logging
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

_log = logging.getLogger(__name__)

#: The live store's file name in a profile's directory.
SPAN_STORE = "hermes_otel_live.db"
#: The hermes_otel commit whose ``live_store.py``, ``tracer.py`` and ``hooks.py``
#: the names in :data:`IN_POD_FUNCTION` were read at. The image pins the plugin
#: (``HERMES_OTEL_REF`` in ``deploy/docker/Dockerfile``) and a test holds the
#: two equal, so a bump of the pin stops until the names are read again at
#: the new commit. ``scale/attribution.py`` reads the same store with its own
#: copy of them.
PLUGIN_COMMIT_READ = "b7ece46a5c883a619686b6c698b0316d9fd50962"
#: Printed before the front-door read's JSON, so login noise ahead of it is skipped.
READ_PRESENT = "__MODEL_TIME__"
#: The timing sidecar's keys (the harness's ``KUBE_AGENTS_TIMING_FILE``,
#: ``harness._TIMING_FILE_ENV``, copied to ``timing.json``): the summed
#: seconds when every session was read in full,
#: the same sum under another name when not, the calls summed, and beside a
#: partial sum the reasons it is one, as a list of sentences.
SECONDS_KEY = "llm_s"
PARTIAL_KEY = "llm_partial_s"
CALLS_KEY = "llm_calls"
WHY_KEY = "llm_partial_why"
#: Every key this module puts in the sidecar, so a write drops an earlier run's first.
TIMING_KEYS = (SECONDS_KEY, PARTIAL_KEY, CALLS_KEY, WHY_KEY)
#: The per-session entry the worker read adds, and its fields.
SESSION_ENTRY = "model_time"
SESSION_CALLS = "calls"
SESSION_MS = "ms"
SESSION_WHOLE = "whole"
#: The front-door read's reply when the pod script failed.
READ_ERROR = "error"
#: And, in its entry, the turns the session had begun before the ceiling.
READ_TURNS = "turns"
#: The keys of ``metadata["worker_trajectory"]`` walked here.
SUMMARY_CARDS = "cards"
CARD_SESSIONS = "sessions"
#: What :func:`shortfalls` says of sessions the reads could not vouch for.
UNTIMED_SESSIONS = "%d session(s) with no model call to sum"
PARTIAL_SESSIONS = "%d session(s) not read in full"
#: The variable that hands a pod read the run's floor, the pod's clock in
#: epoch seconds read before the agent was invoked (:func:`with_floor`).
FLOOR_ENV = "BENCH_MODEL_TIME_FLOOR"
MS_PER_SECOND = 1000.0
SECONDS_DECIMALS = 3

#: Python run inside the agent pod, defining
#: ``session_model_time(store, state, sid, floor_ns, must_have_ended=False, ceiling_ns=0)``:
#: ``(calls, milliseconds, whole)`` of session ``sid``'s model-call spans in
#: ``store`` that ended in the run, or ``None`` when the store is absent or
#: no call of the session's is summed. ``whole`` is whether those are all of
#: the session's calls and all the run's own: the store kept the run's rows,
#: no call of the session ended before the run began or carried no seconds
#: to sum, and ``state``, the session store beside it, shows the session
#: standing alone and, with ``must_have_ended``, closed. A call with no
#: duration is timed from its start and end when it has both, which is not
#: a row the pinned plugin writes: its null duration comes with a start or
#: an end of zero, and that call is left out.
#: With ``ceiling_ns``, the front door's, a call that began at or after it
#: is left out, and a call with no start to hold against it makes a part.
#: ``turns_begun_before(state, sid, ceiling_s)`` counts the turns the session
#: had begun before a pod-clock second, ``None`` when ``state`` cannot say.
#: ``run_floor_ns()`` reads :data:`FLOOR_ENV` and ``session_entry(took)`` is
#: the entry a read reports for it. Shared by the front-door read below and by
#: :mod:`worker_trajectory`'s script, which files a session's entry under
#: ``ENTRY_FIELD`` and also takes its read-only open, its busy timeout and its
#: LIKE escape from here, so both count a call the same way.
IN_POD_FUNCTION = (
    "SPAN_STORE_NAME = %r\nFLOOR_ENV_NAME = %r\nENTRY_FIELD = %r\n"
    "CALLS_FIELD = %r\nMS_FIELD = %r\nWHOLE_FIELD = %r\n"
    % (SPAN_STORE, FLOOR_ENV, SESSION_ENTRY, SESSION_CALLS, SESSION_MS, SESSION_WHOLE)
    + r"""
# hermes_otel's names at PLUGIN_COMMIT_READ, the commit the image pins: the
# table, its kinds and columns and the order its trim deletes in
# (live_store.py); a span row's fields, written when the span ends
# (tracer.py: _serialize_span, _LiveSpanProcessor.on_end); the model-call
# span's name and its session keys (hooks.py). One block, so a bump of
# the pin has one place to check.
MODEL_SPAN_PREFIX = "api."
OLDEST_SPAN_SQL = "SELECT ts FROM events WHERE kind = 'span' ORDER BY seq LIMIT 1"
HIGH_WATER_SQL = "SELECT seq FROM sqlite_sequence WHERE name = 'events'"
ROW_COUNT_SQL = "SELECT COUNT(*) FROM events"
READ_TRANSACTION_SQL = "BEGIN"
SESSION_SPANS_SQL = "SELECT data, ts FROM events WHERE kind = 'span' AND data LIKE ? ESCAPE '\\'"
SPAN_NAME, SPAN_ATTRIBUTES, SPAN_DURATION_MS = "name", "attributes", "duration_ms"
SPAN_START, SPAN_END = "start_time_unix_nano", "end_time_unix_nano"
SPAN_SESSION_KEYS = ("session.id", "session_id")
# hermes' session store: the columns that say a session continues another,
# and that the run that owned it has closed.
SESSION_COLUMNS_SQL = "PRAGMA table_info(sessions)"
PARENT_COLUMN, ENDED_COLUMN = "parent_session_id", "ended_at"
SESSION_PARENT_SQL = "SELECT parent_session_id FROM sessions WHERE id = ?"
SESSION_CHILD_SQL = "SELECT 1 FROM sessions WHERE parent_session_id = ? LIMIT 1"
SESSION_ENDED_SQL = "SELECT ended_at FROM sessions WHERE id = ?"
# And a turn's user message, which hermes writes there before the turn's
# first model call, stamped in epoch seconds.
TURNS_BEFORE_SQL = "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user' AND timestamp < ?"
# Seconds a read waits on a locked store before giving up. A hermes writer
# holds a WAL lock for milliseconds; anything longer is stuck.
SQLITE_BUSY_TIMEOUT = 10
NANOS_PER_MS = 1e6
NANOS_PER_SECOND = 1000000000


def run_floor_ns():
    import os as _os
    raw = _os.environ.get(FLOOR_ENV_NAME) or ""
    return int(raw) * NANOS_PER_SECOND if raw.isascii() and raw.isdigit() else 0


def read_only(path):
    import sqlite3 as _sqlite3
    return _sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=SQLITE_BUSY_TIMEOUT)


def like_escape(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def store_kept_the_run(conn, floor_ns):
    # The plugin trims a kind's oldest rows first. Nothing written since the
    # run began is gone when the oldest span row left predates the run, or
    # when AUTOINCREMENT's high-water mark still equals the row count, which
    # says no row was deleted as long as only the trim deletes: the plugin's
    # clear(), its dashboard's, also restarts the sequence. Anything else is
    # not taken as a yes.
    oldest = conn.execute(OLDEST_SPAN_SQL).fetchone()
    if floor_ns and oldest is not None and isinstance(oldest[0], int) and oldest[0] <= floor_ns:
        return True
    mark = conn.execute(HIGH_WATER_SQL).fetchone()
    count = conn.execute(ROW_COUNT_SQL).fetchone()[0]
    return mark is not None and mark[0] == count


def session_stands_alone(state, sid):
    # A compressed session goes on under a child id and a subagent runs in
    # one, so their model calls carry another session's id. True only when
    # the session's own row names no parent and no row names it as one; a
    # store that cannot say is not taken as a yes.
    import os as _os
    if not _os.path.exists(state):
        return False
    conn = read_only(state)
    try:
        if PARENT_COLUMN not in {r[1] for r in conn.execute(SESSION_COLUMNS_SQL)}:
            return False
        row = conn.execute(SESSION_PARENT_SQL, (sid,)).fetchone()
        if row is None or row[0]:
            return False
        return conn.execute(SESSION_CHILD_SQL, (sid,)).fetchone() is None
    finally:
        conn.close()


def session_has_ended(state, sid):
    # hermes stamps a session's row when the run that owned it closes, after
    # its last model call; a kanban worker is one such run. Until then the
    # worker may still be calling the model. Only a stamped row is a yes.
    # Asked only of a store session_stands_alone has just read.
    conn = read_only(state)
    try:
        if ENDED_COLUMN not in {r[1] for r in conn.execute(SESSION_COLUMNS_SQL)}:
            return False
        row = conn.execute(SESSION_ENDED_SQL, (sid,)).fetchone()
        return row is not None and row[0] is not None
    finally:
        conn.close()


def turns_begun_before(state, sid, ceiling_s):
    # How many turns the session had begun before ceiling_s, by the user
    # messages its store holds. None when the store cannot say.
    import os as _os, sqlite3 as _sqlite3
    if not _os.path.exists(state):
        return None
    try:
        conn = read_only(state)
        try:
            return conn.execute(TURNS_BEFORE_SQL, (sid, ceiling_s)).fetchone()[0]
        finally:
            conn.close()
    except _sqlite3.Error:
        return None


def session_model_time(store, state, sid, floor_ns, must_have_ended=False, ceiling_ns=0):
    import json as _json, os as _os, sqlite3 as _sqlite3
    if not sid or not _os.path.exists(store):
        return None
    conn = read_only(store)
    try:
        # One read transaction, so the rows and the test of what the store
        # kept are of the same moment.
        conn.execute(READ_TRANSACTION_SQL)
        rows = conn.execute(SESSION_SPANS_SQL, ("%" + like_escape(sid) + "%",)).fetchall()
        try:
            kept = store_kept_the_run(conn, floor_ns)
        except _sqlite3.Error:
            kept = False
    finally:
        conn.close()
    calls, ms, earlier, unplaced, untimed = 0, 0.0, False, False, False
    for data, written in rows:
        try:
            span = _json.loads(data)
        except (TypeError, ValueError):
            continue
        if not isinstance(span, dict) or not str(span.get(SPAN_NAME) or "").startswith(MODEL_SPAN_PREFIX):
            continue
        attrs = span.get(SPAN_ATTRIBUTES)
        if not isinstance(attrs, dict) or next((attrs[k] for k in SPAN_SESSION_KEYS if attrs.get(k)), None) != sid:
            continue
        # The row is stamped when the call ends. One that ended before the
        # run began is another run's (an awaited card can be an earlier
        # repetition's, handed back by its key): it is not this run's time,
        # and a session that has one was not this run's alone.
        if floor_ns and isinstance(written, int) and written < floor_ns:
            earlier = True
            continue
        # The front door's session goes on after its opening turn: hermes
        # wakes it when a card sends word back, and the harness asks it for
        # status. A call that began once that turn had returned is a later
        # turn's, and one that cannot be placed leaves the sum a part.
        if ceiling_ns:
            began = span.get(SPAN_START)
            if type(began) is not int:
                unplaced = True
            elif began >= ceiling_ns:
                continue
        # The plugin writes each span its duration, null for a span with no
        # start or no end. A call with no seconds to take, or with a figure
        # below zero or not finite, is one the sum is short by: it is left
        # out, and the session is not whole.
        took = span.get(SPAN_DURATION_MS)
        if isinstance(took, bool) or not isinstance(took, (int, float)):
            start, end = span.get(SPAN_START), span.get(SPAN_END)
            if type(start) is not int or type(end) is not int or not 0 < start <= end:
                untimed = True
                continue
            took = (end - start) / NANOS_PER_MS
        elif not 0 <= took < float("inf"):
            untimed = True
            continue
        calls += 1
        ms += float(took)
    if not calls:
        return None
    try:
        settled = session_stands_alone(state, sid) and (not must_have_ended or session_has_ended(state, sid))
    except _sqlite3.Error:
        settled = False
    # Without the run's floor nothing says which calls are the run's.
    return (calls, ms, bool(floor_ns and kept and settled and not earlier and not unplaced and not untimed))


def session_entry(took):
    # The session's entry as both reads report it; None for an untimed session.
    return {CALLS_FIELD: took[0], MS_FIELD: took[1], WHOLE_FIELD: took[2]} if took else None
"""
)

_FRONT_DOOR_SCRIPT = (
    IN_POD_FUNCTION
    + "ERROR_FIELD = %r\nTURNS_FIELD = %r\n" % (READ_ERROR, READ_TURNS)
    + r'''
import json, os, sys

root, state_file, sid, sentinel, ceiling = sys.argv[1:6]
# The pod-clock second the opening turn had returned by; 0 when not given.
held = int(ceiling) if ceiling.isascii() and ceiling.isdigit() else 0
state = os.path.join(root, state_file)
try:
    reply = session_entry(
        session_model_time(
            os.path.join(root, SPAN_STORE_NAME), state, sid, run_floor_ns(), False, held * NANOS_PER_SECOND
        )
    )
    if reply is not None and held:
        reply[TURNS_FIELD] = turns_begun_before(state, sid, held)
except Exception as exc:
    reply = {ERROR_FIELD: str(exc)}
print(sentinel + json.dumps(reply))
'''
)


class Unread(Exception):
    """The front-door read gave no answer of its script's: the exec failed, or the reply was not its JSON."""


@dataclass(frozen=True)
class SessionTime:
    """One session's model calls: how many, their milliseconds, and whether that is all of them."""

    calls: int
    ms: float
    whole: bool


@dataclass(frozen=True)
class FrontDoor:
    """The front door's read: its session's model calls up to the ceiling, and the turns it had begun by then.

    ``time`` is ``None`` for an untimed session. ``turns`` counts the
    session's user messages stamped before the ceiling; ``None`` when the
    read was given no ceiling or the session store could not say.
    """

    time: SessionTime | None
    turns: int | None


def with_floor(shell: Callable[[str, float], str], floor: int | None) -> Callable[[str, float], str]:
    """``shell`` with the run's ``floor`` exported to what it runs; ``shell`` itself without one.

    Both pod reads take their shell as a parameter, so the floor travels with
    it and neither read's signature carries it. A read run without the floor
    finds no session whole: nothing says which of its calls are the run's.
    """
    if floor is None:
        return shell

    def floored(script: str, timeout: float) -> str:
        return shell(f"export {FLOOR_ENV}={int(floor)}; {script}", timeout)

    return floored


def front_door_command(
    root: str, state_file: str, session_id: str, python: str, fallback: str, ceiling: int | None = None
) -> str:
    """The ``sh -c`` line that reads the front door's session from the stores under ``root``.

    ``ceiling`` is the pod-clock second by which the opening turn had
    returned; without one every call of the session is summed.
    """
    held = "" if ceiling is None else str(int(ceiling))
    args = " ".join(shlex.quote(a) for a in (root, state_file, session_id, READ_PRESENT, held))
    return (
        f'PY={shlex.quote(python)}; [ -x "$PY" ] || PY={shlex.quote(fallback)}; '
        f'"$PY" -c {shlex.quote(_FRONT_DOOR_SCRIPT)} {args}'
    )


def read_front_door(
    shell: Callable[[str, float], str],
    session_id: str,
    timeout: float,
    *,
    root: str,
    state_file: str,
    python: str,
    fallback: str,
    ceiling: int | None = None,
) -> FrontDoor:
    """The front door's session as a :class:`FrontDoor`; its ``time`` is ``None`` when untimed.

    ``shell`` is ``harness._agent_shell`` under :func:`with_floor`, taken as a
    parameter so this module is testable with a canned reply. ``state_file``
    is the session store's name under ``root``, and ``ceiling`` the pod-clock
    second by which the opening turn had returned (:func:`front_door_command`).

    Raises:
        Unread: The read did not answer: no reply from the pod, a reply
            that is not the script's JSON, or the script's own error. An
            untimed session is the script saying it summed no call.
    """
    reply = shell(front_door_command(root, state_file, session_id, python, fallback, ceiling), timeout)
    marker = reply.find(READ_PRESENT)
    if marker < 0:
        _log.warning("model time for session %s could not be read", session_id)
        raise Unread(session_id)
    try:
        payload = json.loads(reply[marker + len(READ_PRESENT) :].strip().splitlines()[0])
    except (IndexError, json.JSONDecodeError, RecursionError) as exc:
        _log.warning("model time for session %s is not JSON: %s", session_id, exc)
        raise Unread(session_id) from exc
    if payload is None:
        return FrontDoor(None, None)
    if not isinstance(payload, dict):
        raise Unread(session_id)
    if READ_ERROR in payload:
        _log.warning("model time for session %s: %s", session_id, payload[READ_ERROR])
        raise Unread(session_id)
    turns = payload.get(READ_TURNS)
    return FrontDoor(_session_time(payload), turns if type(turns) is int else None)


def _session_time(entry: Any) -> SessionTime | None:
    """A session's :class:`SessionTime` from its entry, or ``None`` when it is not one.

    Only a literal ``True`` makes a session whole: an entry without the field
    is a part.
    """
    if not isinstance(entry, dict):
        return None
    calls, ms = entry.get(SESSION_CALLS), entry.get(SESSION_MS)
    if isinstance(calls, bool) or not isinstance(calls, int) or calls < 1:
        return None
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or ms < 0:
        return None
    return SessionTime(calls, float(ms), entry.get(SESSION_WHOLE) is True)


def worker_sessions(summary: dict[str, Any] | None) -> list[SessionTime | None]:
    """Each worker session's :class:`SessionTime`, ``None`` for an untimed one.

    ``summary`` is ``metadata["worker_trajectory"]``: ``None`` when the pod
    read never ran, which gives no sessions.
    """
    out: list[SessionTime | None] = []
    for card in (summary or {}).get(SUMMARY_CARDS) or []:
        if not isinstance(card, dict):
            continue
        for session in card.get(CARD_SESSIONS) or []:
            if isinstance(session, dict):
                out.append(_session_time(session.get(SESSION_ENTRY)))
    return out


def shortfalls(sessions: list[SessionTime | None]) -> list[str]:
    """Why ``sessions`` do not add up to all of their model time; empty when they do."""
    out: list[str] = []
    if untimed := sum(1 for s in sessions if s is None):
        out.append(UNTIMED_SESSIONS % untimed)
    if cut := sum(1 for s in sessions if s is not None and not s.whole):
        out.append(PARTIAL_SESSIONS % cut)
    return out


def run_timing(sessions: list[SessionTime | None], gaps: Sequence[str]) -> dict[str, Any] | None:
    """The sidecar's model-time keys for a run's ``sessions``, or ``None`` when none was timed.

    ``gaps`` is every reason the caller has that these are not all of the
    run's sessions, each read in full (:func:`shortfalls` and what only the
    caller knows). With none the sum is :data:`SECONDS_KEY`; with any it
    goes under :data:`PARTIAL_KEY`, and the reasons beside it under
    :data:`WHY_KEY`. A run whose sessions were all untimed records nothing
    rather than zero.
    """
    timed = [s for s in sessions if s is not None]
    if not timed:
        return None
    timing: dict[str, Any] = {
        PARTIAL_KEY if gaps else SECONDS_KEY: round(sum(s.ms for s in timed) / MS_PER_SECOND, SECONDS_DECIMALS),
        CALLS_KEY: sum(s.calls for s in timed),
    }
    if gaps:
        timing[WHY_KEY] = list(gaps)
    return timing
