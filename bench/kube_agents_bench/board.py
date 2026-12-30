"""Read delegated cards straight off the kanban board, without a model turn.

The delegation wait in :mod:`kube_agents_bench.harness` used to learn whether a
card had settled by re-prompting the front door every poll interval to call
``kanban_show``. Each of those status turns replays the whole conversation, so
a card that ran for 45 minutes cost about ninety model turns and several
million input tokens before the harness even had a result to grade -- and
those tokens came out of the same per-minute quota the worker under test was
trying to use.

The board itself is a SQLite file on the agent's data volume, the same one
:mod:`kube_agents_bench.worker_trajectory` reads the workers' cards from once
they settle. This module has two reads, each one ``kubectl exec`` of the kind
the harness already relies on for artifacts and session stores:

- :func:`read_statuses`, the ``status`` column of the awaited cards. The api
  transport's wait asks the board each poll and spends a front-door turn only
  when the board says a card has stopped moving, which is the one turn that
  can carry the card's result back into the conversation.
- :func:`read_session_cards`, for the inject transport under the bridge's
  ``api`` executor, where no turn can carry a result back. It finds the cards
  one Hermes session filed, from that session's ``kanban_create`` results in
  the session store or the board's subscriptions addressed to it, and reads
  each card's status and deliverable (``tasks.result``, the newest
  ``task_runs.summary``, and for a blocked card its newest block's kind and
  reason). The wait polls it alone and sends no turn.

Best effort in the same sense as the artifact read-back: a pod that cannot
be reached or a store that cannot be opened returns ``None`` for that read,
and the caller decides what to do without it. The inject transport retries a
read three times; if the first read of
a wait never succeeds it falls back to the reply with a line on the record's
errors, and if a later one never does the repetition is infrastructure. A
wrong reading is
worse than no reading, so each in-pod script prints a sentinel before its JSON
and a reply without it is a failed read, never an empty one.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from kube_agents_bench.parsing import _TASK_ID_RE, DELEGATION_TOOL, delegated_task_ids
from kube_agents_bench.worker_trajectory import DATA_ROOT, FALLBACK_PYTHON, HERMES_PYTHON

__all__ = ["SessionCards", "api_session_id", "read_session_cards", "read_statuses"]

_log = logging.getLogger("kube_agents_bench.board")

# Line the in-pod script prints before its JSON. A reply without it means the
# script never ran to completion.
BOARD_PRESENT = "__KANBAN_BOARD__"

# DATA_ROOT, the hermes data volume, and the two interpreters are imported
# from worker_trajectory (which documents the volume's layout) so a base-image
# change moves both readers at once. ``kanban.db`` sits at the volume's root;
# DATA_ROOT is passed to the script as an argument so the tests can point it
# at a temporary tree.

# The board file under DATA_ROOT. Named here rather than in the script so the
# harness side and the tests spell it once.
BOARD_FILE = "kanban.db"

# Runs inside the agent container. Plain ``sqlite3`` on a read-only URI, so a
# writer holding the WAL lock is waited on briefly rather than fought with,
# and nothing from hermes is imported. Positional arguments carry the data
# root, the board file, the sentinel and then the card ids.
_IN_POD_SCRIPT = r"""
import json, sqlite3, sys

ROOT, BOARD, SENTINEL = sys.argv[1:4]
ids = [a for a in sys.argv[4:] if a]
# Seconds a read waits on a locked store before giving up. A hermes writer
# holds a WAL lock for milliseconds; anything longer is stuck.
SQLITE_BUSY_TIMEOUT = 10
out = {"statuses": {}, "summaries": {}, "errors": {}, "kinds": {}, "error": None}


def has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def columns(conn, table):
    return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}


try:
    conn = sqlite3.connect("file:%s/%s?mode=ro" % (ROOT, BOARD), uri=True, timeout=SQLITE_BUSY_TIMEOUT)
    marks = ",".join("?" for _ in ids)
    cols = columns(conn, "tasks")
    has_lfe = "last_failure_error" in cols
    has_kind = "block_kind" in cols
    extra = (", last_failure_error" if has_lfe else "") + (", block_kind" if has_kind else "")
    query = "SELECT id, status%s FROM tasks WHERE id IN (%s)" % (extra, marks)
    rows = conn.execute(query, ids).fetchall()
    for row in rows:
        tid, status = row[0], row[1]
        out["statuses"][str(tid)] = str(status)
        rest = list(row[2:])
        if has_lfe:
            lfe = rest.pop(0)
            if lfe:
                out["errors"][str(tid)] = str(lfe)
        if has_kind:
            kind = rest.pop(0)
            if kind:
                out["kinds"][str(tid)] = str(kind)
    if has_table(conn, "task_runs"):
        run_cols = columns(conn, "task_runs")
        if "summary" in run_cols:
            for tid in ids:
                r = conn.execute(
                    "SELECT summary FROM task_runs WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if r and r[0]:
                    out["summaries"][str(tid)] = str(r[0])
        if "error" in run_cols:
            for tid in ids:
                r = conn.execute(
                    "SELECT error FROM task_runs WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if r and str(tid) not in out["errors"] and r[0]:
                    out["errors"][str(tid)] = str(r[0])
    conn.close()
except sqlite3.Error as exc:
    out["error"] = "kanban board: %s" % exc
print(SENTINEL)
print(json.dumps(out))
"""


# --- the cards one Hermes session filed ---------------------------------------
#
# Under the hermes bridge's ``api`` executor an inject conversation's turns run
# in one Hermes session of the platform agent's default profile, named after the
# conversation's A2A contextId (``apiSessionID``, a2a/hermes-bridge/api.go).
# The inject door carries no card id -- the activity trace reduces every string
# to its shape and carries no result -- so the delegation wait finds the cards
# here instead: the ``kanban_create`` tool results that session stored, else the
# board's notify subscriptions addressed to it. Then it reads each card's status
# and deliverable off the board, the same columns ``kanban_show`` returns.

# Mirrors of apiSessionIDPrefix, apiContextIDMaxLen and apiSafeContextID in
# a2a/hermes-bridge/api.go: the bridge uses a contextId verbatim under the
# prefix when it is path-safe and no longer than the cap, and hashes it
# otherwise. Only the verbatim half is mirrored. The gateway mints every
# contextId as ``ctx-<hex>`` (gateway.go, the session record), which is always
# verbatim, so an id the bridge would hash is not one this wait can be handed.
API_SESSION_PREFIX = "a2a-"
API_CONTEXT_ID_MAX_LEN = 128
_API_SAFE_CONTEXT_ID = re.compile(r"\A[A-Za-z0-9_-]+\Z")

# The default profile's session store under DATA_ROOT, the store the API server
# writes (worker_transcript.profile_state_db_path for the default profile).
STORE_FILE = "state.db"

# Line the session-cards script prints before its JSON.
SESSION_CARDS_PRESENT = "__KANBAN_SESSION_CARDS__"

# How many of a session's card ids the read reports, with their statuses. It
# is not the wait's cap -- that is the harness's _MAX_AWAITED_TASKS, applied to
# this list pending-first -- but a guard on the exec output, set well above
# that cap so the pending-first order sees every card a real fan-out files and
# not only its first few: one id and one status word per card, a few kilobytes
# at the bound. Cards' deliverables are read only for the ids the caller names
# (``want``, at most its cap), so their size does not scale with the scan. A
# session past the bound has its total reported, so the overflow is not silent.
MAX_SESSION_IDS_SCANNED = 1024
# How many compression continuations the session read follows, the defensive
# bound the pinned hermes' own get_compression_chain uses
# (hermes_state_compression.py); a chain this deep is pathological.
MAX_CHAIN_STEPS = 100
# Where the image keeps hermes, whose tools.kanban_wake_guard the session read
# imports when it is asked for a session's calls (``calls``).
HERMES_ROOT = "/opt/hermes"


# Runs inside the agent container, read-only like the status read. Positional
# arguments: data root, board file, store file, sentinel, session id, the
# create tool's name, the id scan bound, the caller's cap on ``want``, the
# chain bound, the hermes root, the comma-joined tool names whose calls to
# report (none: no calls are read), the call cap, the call text cap, then the
# ``want`` ids whose deliverables to read.
#
# The calls come off the same chain walk and the same message rows as the
# cards, so both accounts of a session read the same sessions. Each call under
# a wanted name carries its arguments, its result, and whether that result is
# kanban_wake_guard's refusal, by the texts imported from the image's own guard
# (tools.kanban_wake_guard.WAKE_REFUSAL, UNBLOCK_REFUSAL), which
# tools/kanban_tools.py returns through tool_error as {"error": <text>}
# (apply_kanban_wake_guard.py). A guard that cannot be imported, or a tool_calls
# column that is not a JSON list, sets ``calls_error`` and leaves ``calls``
# None: a refusal could then not be told from a call. The cards are read either
# way.
_SESSION_CARDS_SCRIPT = r"""
import json, sqlite3, sys

ROOT, BOARD, STORE, SENTINEL, SID, CREATE = sys.argv[1:7]
MAX_IDS, MAX_WANT, MAX_CHAIN_STEPS = (int(a) for a in sys.argv[7:10])
HERMES_ROOT, CALL_NAMES = sys.argv[10:12]
MAX_CALLS, MAX_CALL_TEXT = (int(a) for a in sys.argv[12:14])
WANT = [a for a in sys.argv[14:] if a][:MAX_WANT]
CALLS_WANTED = set(n for n in CALL_NAMES.split(",") if n)
SQLITE_BUSY_TIMEOUT = 10
# Rows per IN (...) query, under every sqlite's bound-parameter limit.
CHUNK = 500
# A blocked card's question is the payload of its newest stop when that stop
# is a ``blocked`` event: a card answered (``unblocked``) and then parked by the
# breaker (``gave_up``) is blocked too, on no question. The image's own readers
# take the newest of the three the same way (kanban_progress_lines.GAVE_UP_SQL).
BLOCKED = "blocked"
STOP_KINDS = ("blocked", "unblocked", "gave_up")
JSON_PREFIX = "\x00json:"
out = {"session": False, "sessions": [], "created": [], "created_total": 0,
       "subscribed": [], "subscribed_total": 0, "cards": {}, "error": None,
       "calls": None, "calls_total": 0, "calls_error": None}


def ro(name):
    return sqlite3.connect("file:%s/%s?mode=ro" % (ROOT, name), uri=True,
                           timeout=SQLITE_BUSY_TIMEOUT)


def has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def columns(conn, table):
    return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def created_id(content):
    # The create result's task_id, whatever its type; the caller validates it.
    if isinstance(content, str) and content.startswith(JSON_PREFIX):
        content = content[len(JSON_PREFIX):]
    try:
        parsed = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return None
    return parsed.get("task_id") if isinstance(parsed, dict) else None


def call_text(value):
    if value is None:
        return None
    value = value if isinstance(value, str) else json.dumps(value)
    return value[:MAX_CALL_TEXT]


def clip_arg(value):
    # One argument of a call, held to MAX_CALL_TEXT like the raw text and the
    # result: a string is clipped where it stands, anything else whose JSON
    # runs past the bound becomes that JSON clipped, and the rest is kept.
    if isinstance(value, str):
        return value[:MAX_CALL_TEXT]
    if value is None or len(json.dumps(value)) <= MAX_CALL_TEXT:
        return value
    return call_text(value)


def read_calls(rows):
    # The session's calls under CALLS_WANTED, in order, with their results.
    sys.path.insert(0, HERMES_ROOT)
    from tools.kanban_wake_guard import UNBLOCK_REFUSAL, WAKE_REFUSAL
    refusals = (WAKE_REFUSAL, UNBLOCK_REFUSAL)
    calls, total, by_id = [], 0, {}
    for role, content, tool_calls, call_id, _ in rows:
        if role == "assistant" and tool_calls:
            try:
                parsed = json.loads(tool_calls) if isinstance(tool_calls, str) else tool_calls
            except ValueError:
                parsed = None
            if not isinstance(parsed, list):
                raise ValueError("an assistant message's tool_calls is not a JSON list")
            for tc in parsed:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                name = fn.get("name")
                if name not in CALLS_WANTED:
                    continue
                total += 1
                if len(calls) >= MAX_CALLS:
                    continue
                raw = fn.get("arguments")
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args = None
                if isinstance(args, dict):
                    args = {key: clip_arg(value) for key, value in args.items()}
                else:
                    args = {"raw": call_text(raw)}
                call = {"name": name, "args": args, "result": None, "refused": False}
                calls.append(call)
                cid = tc.get("id") or tc.get("call_id")
                if cid:
                    by_id[cid] = call
        elif role == "tool" and call_id in by_id:
            call = by_id[call_id]
            body = content if isinstance(content, str) else json.dumps(content)
            call["result"] = call_text(body)
            call["refused"] = any(r in body for r in refusals)
    return calls, total


def marks(values):
    return ",".join("?" for _ in values)


def chunks(values):
    return [values[i:i + CHUNK] for i in range(0, len(values), CHUNK)]


try:
    store = ro(STORE)
    sessions = [SID]
    if has_table(store, "sessions"):
        if store.execute("SELECT 1 FROM sessions WHERE id = ?", (SID,)).fetchone():
            out["session"] = True
        # A compressed session continues under a child id. Follow that chain
        # and nothing else, one step at a time, by the pinned hermes' own rule
        # (_CHAIN_STEP_SQL, hermes_state_compression.py): the parent ended in
        # compression, and the child is not a /branch, delegate or tool child.
        # Its ordering is kept less the last-activity term. A store too old
        # for a column skips the condition that reads it.
        cols = columns(store, "sessions")
        if {"parent_session_id", "end_reason"} <= cols:
            where = ["parent.id = ?", "parent.end_reason = 'compression'"]
            if "model_config" in cols:
                for marker in ("$._branched_from", "$._delegate_from"):
                    where.append(
                        "json_extract(CASE WHEN json_valid(child.model_config) "
                        "THEN child.model_config ELSE json_object() END, '%s') IS NULL" % marker)
            if "source" in cols:
                where.append("COALESCE(child.source, '') != 'tool'")
            order = ["CASE WHEN child.end_reason = 'compression' THEN 0 "
                     + ("WHEN child.ended_at IS NULL THEN 1 " if "ended_at" in cols else "")
                     + "ELSE 2 END"]
            if "started_at" in cols:
                order.append("child.started_at DESC")
            order.append("child.id DESC")
            step = ("SELECT child.id FROM sessions parent "
                    "JOIN sessions child ON child.parent_session_id = parent.id "
                    "WHERE %s ORDER BY %s LIMIT 1" % (" AND ".join(where), ", ".join(order)))
            current = SID
            for _ in range(MAX_CHAIN_STEPS):
                row = store.execute(step, (current,)).fetchone()
                if row is None or row[0] in sessions:
                    break
                current = row[0]
                sessions.append(current)
    rows = store.execute(
        "SELECT role, content, tool_calls, tool_call_id, tool_name FROM messages "
        "WHERE session_id IN (%s) ORDER BY id" % marks(sessions), sessions).fetchall()
    store.close()
    if rows:
        out["session"] = True
    out["sessions"] = sessions
    calls = set()
    seen = set()
    for role, content, tool_calls, call_id, tool_name in rows:
        if role == "assistant" and tool_calls:
            try:
                parsed = json.loads(tool_calls) if isinstance(tool_calls, str) else tool_calls
            except ValueError:
                parsed = []
            for tc in parsed if isinstance(parsed, list) else []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                if fn.get("name") == CREATE and (tc.get("id") or tc.get("call_id")):
                    calls.add(tc.get("id") or tc.get("call_id"))
        elif role == "tool" and (tool_name == CREATE or (call_id and call_id in calls)):
            tid = created_id(content)
            if tid is None:
                continue
            key = json.dumps(tid)
            if key in seen:
                continue
            seen.add(key)
            out["created_total"] += 1
            if len(out["created"]) < MAX_IDS:
                out["created"].append(tid)
    if CALLS_WANTED:
        try:
            out["calls"], out["calls_total"] = read_calls(rows)
        except Exception as exc:
            out["calls_error"] = "%s: %s" % (type(exc).__name__, exc)
except sqlite3.Error as exc:
    out["error"] = "session store: %s" % exc

if out["error"] is None:
    try:
        board = ro(BOARD)
        if has_table(board, "kanban_notify_subs"):
            query = ("SELECT DISTINCT task_id FROM kanban_notify_subs WHERE chat_id IN (%s)"
                     % marks(out["sessions"]))
            # A worker's child card inherits its creator's subscriptions; the
            # wait follows only the cards this session filed, as it does on
            # every other transport.
            if has_table(board, "kanban_worker_children"):
                query += " AND task_id NOT IN (SELECT child_id FROM kanban_worker_children)"
            query += " ORDER BY rowid"
            subscribed = [str(r[0]) for r in board.execute(query, out["sessions"])]
            out["subscribed_total"] = len(subscribed)
            out["subscribed"] = subscribed[:MAX_IDS]
        ids = list(out["subscribed"])
        for tid in out["created"]:
            if isinstance(tid, str) and tid and tid not in ids:
                ids.append(tid)
        # Every scanned card's status and creation time; a deliverable only
        # for the ids wanted. A board without ``created_at`` reads it as None.
        created_col = "created_at" if "created_at" in columns(board, "tasks") else "NULL"
        for part in chunks(ids):
            for tid, status, created_at in board.execute(
                "SELECT id, status, %s FROM tasks WHERE id IN (%s)" % (created_col, marks(part)), part
            ):
                out["cards"][str(tid)] = {"status": str(status), "result": None, "summary": None,
                                          "block": None, "created_at": created_at}
        wanted = [t for t in WANT if t in out["cards"]]
        if wanted:
            if "result" in columns(board, "tasks"):
                for tid, result in board.execute(
                    "SELECT id, result FROM tasks WHERE id IN (%s)" % marks(wanted), wanted
                ):
                    out["cards"][str(tid)]["result"] = result
            if has_table(board, "task_runs") and "summary" in columns(board, "task_runs"):
                for tid in wanted:
                    row = board.execute(
                        "SELECT summary FROM task_runs WHERE task_id = ? "
                        "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                    if row and row[0]:
                        out["cards"][tid]["summary"] = row[0]
            if has_table(board, "task_events"):
                for tid in wanted:
                    if out["cards"][tid]["status"] != BLOCKED:
                        continue
                    row = board.execute(
                        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (%s) "
                        "ORDER BY id DESC LIMIT 1" % marks(STOP_KINDS), (tid, *STOP_KINDS)).fetchone()
                    try:
                        block = json.loads(row[1]) if row and row[0] == BLOCKED and row[1] else None
                    except ValueError:
                        block = None
                    if isinstance(block, dict):
                        out["cards"][tid]["block"] = {"kind": block.get("kind"),
                                                      "reason": block.get("reason")}
        board.close()
    except sqlite3.Error as exc:
        out["error"] = "kanban board: %s" % exc
print(SENTINEL)
print(json.dumps(out))
"""


def command(task_ids: list[str]) -> str:
    """The ``sh -c`` line that reads ``task_ids``' statuses in the pod."""
    args = " ".join(
        shlex.quote(a) for a in [DATA_ROOT, BOARD_FILE, BOARD_PRESENT, *task_ids]
    )
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_IN_POD_SCRIPT)} {args}'
    )


@dataclass(frozen=True)
class BoardCard:
    """One awaited card as the board's own tables hold it: ``status`` and
    ``block_kind`` from ``tasks``, ``summary`` from the newest ``task_runs``
    row, ``error`` from ``tasks.last_failure_error`` or that row. Read from
    the store, never from a tool result, so a scorer keyed on it reads what
    hermes wrote and not what a model said."""

    status: str
    summary: str | None = None
    error: str | None = None
    block_kind: str | None = None


def read_board_cards(
    shell: Callable[[str, float], str], task_ids: list[str], timeout: float
) -> dict[str, BoardCard] | None:
    """Each of ``task_ids`` the board has a row for, as a :class:`BoardCard`;
    ``None`` when the read failed."""
    state = _read_board(shell, task_ids, timeout)
    if state is None:
        return None
    statuses, summaries, errors, kinds = state
    return {
        tid: BoardCard(status, summaries.get(tid), errors.get(tid), kinds.get(tid))
        for tid, status in statuses.items()
    }


def read_board_state(
    shell: Callable[[str, float], str], task_ids: list[str], timeout: float
) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | None:
    """The board's status, summary, and error for each of ``task_ids``, or ``None``.

    Returns a 3-tuple of (statuses, summaries, errors), or None if the read failed.
    """
    state = _read_board(shell, task_ids, timeout)
    return state[:3] if state is not None else None


def _read_board(
    shell: Callable[[str, float], str], task_ids: list[str], timeout: float
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]] | None:
    if not task_ids:
        return None
    reply = shell(command(task_ids), timeout)
    marker = reply.find(BOARD_PRESENT)
    if marker < 0:
        _log.debug("kanban board could not be read for %s", ", ".join(task_ids))
        return None
    body = reply[marker + len(BOARD_PRESENT) :].strip()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        _log.warning("kanban board reply is not JSON: %s", exc)
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("error"):
        _log.warning("kanban board: %s", payload["error"])
        return None
    statuses = payload.get("statuses")
    if not isinstance(statuses, dict):
        return None
    matched_statuses = {str(k): str(v) for k, v in statuses.items() if k in task_ids}
    summaries = payload.get("summaries") or {}
    matched_summaries = {str(k): str(v) for k, v in summaries.items() if k in task_ids}
    errors = payload.get("errors") or {}
    matched_errors = {str(k): str(v) for k, v in errors.items() if k in task_ids}
    kinds = payload.get("kinds") or {}
    matched_kinds = {str(k): str(v) for k, v in kinds.items() if k in task_ids}
    return matched_statuses, matched_summaries, matched_errors, matched_kinds


def read_statuses(
    shell: Callable[[str, float], str], task_ids: list[str], timeout: float
) -> dict[str, str] | None:
    """The board's current status for each of ``task_ids``, or ``None``."""
    state = read_board_state(shell, task_ids, timeout)
    return state[0] if state is not None else None


# The count of one status's cards, for a check that grades a count the agent
# reported against the board at grading time, and how many of them were there
# already at an instant (a card counts from its completed_at, or always when it
# has none). Same read-only open as the card read; positional arguments carry
# the data root, the board file, the sentinel, the status and the instant in
# epoch seconds ("" for none).
_COUNT_SCRIPT = r"""
import json, sqlite3, sys

ROOT, BOARD, SENTINEL, STATUS, SINCE = (sys.argv[1:6] + [""])[:5]
SQLITE_BUSY_TIMEOUT = 10
out = {"count": None, "before": None, "error": None}
try:
    conn = sqlite3.connect("file:%s/%s?mode=ro" % (ROOT, BOARD), uri=True, timeout=SQLITE_BUSY_TIMEOUT)
    out["count"] = conn.execute("SELECT COUNT(*) FROM tasks WHERE status = ?", (STATUS,)).fetchone()[0]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if SINCE and "completed_at" in cols:
        out["before"] = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = ? AND (completed_at IS NULL OR completed_at <= ?)",
            (STATUS, int(float(SINCE)))).fetchone()[0]
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


def count_command(status: str, since: float | None = None) -> str:
    """The ``sh -c`` line that counts the board's ``status`` cards in the pod (and those there by ``since``)."""
    args = " ".join(shlex.quote(a) for a in [DATA_ROOT, BOARD_FILE, BOARD_PRESENT, status,
                                             "" if since is None else str(since)])
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_COUNT_SCRIPT)} {args}'
    )


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def read_status_count(shell: Callable[[str, float], str], status: str, timeout: float,
                      since: float | None = None) -> tuple[int, int] | None:
    """``(before, now)``: the board's ``status`` cards already there at ``since`` (by
    ``completed_at``) and those there now; ``before`` is ``now`` without ``since`` or the
    column. ``None`` when the board could not be read."""
    reply = shell(count_command(status, since), timeout)
    marker = reply.find(BOARD_PRESENT)
    if marker < 0:
        return None
    try:
        payload = json.loads(reply[marker + len(BOARD_PRESENT) :].strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    now = _int(payload.get("count"))
    if now is None:
        return None
    before = _int(payload.get("before"))
    return (min(before, now) if before is not None else now), now


# The column each board_latest_in_reply order sorts on, newest first.
LATEST_ORDER_COLUMNS = {"recently-finished": "completed_at", "newest": "created_at"}
# Rows past the n-th read back, so cards tied with it on the column are seen too.
LATEST_TIE_ROWS = 50

_LATEST_SCRIPT = r"""
import json, sqlite3, sys

ROOT, BOARD, SENTINEL, STATUS, COLUMN, N, SINCE = (sys.argv[1:8] + [""])[:7]
SQLITE_BUSY_TIMEOUT = 10
out = {"count": None, "before_count": None, "now": None, "before": None, "error": None}


def top(conn, extra, params):
    rows = conn.execute(
        "SELECT id, title, %s FROM tasks WHERE status = ? AND %s IS NOT NULL%s ORDER BY %s DESC, id DESC LIMIT ?"
        % (COLUMN, COLUMN, extra, COLUMN), [STATUS] + params + [int(N)]).fetchall()
    return [[str(r[0]), r[1] or "", r[2]] for r in rows]


try:
    conn = sqlite3.connect("file:%s/%s?mode=ro" % (ROOT, BOARD), uri=True, timeout=SQLITE_BUSY_TIMEOUT)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if COLUMN not in cols:
        raise ValueError("no %s column" % COLUMN)
    out["count"] = conn.execute("SELECT COUNT(*) FROM tasks WHERE status = ?", (STATUS,)).fetchone()[0]
    out["now"] = top(conn, "", [])
    if SINCE:
        since = int(float(SINCE))
        out["before"] = top(conn, " AND %s <= ?" % COLUMN, [since])
        if "completed_at" in cols:
            out["before_count"] = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = ? AND (completed_at IS NULL OR completed_at <= ?)",
                (STATUS, since)).fetchone()[0]
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


def latest_command(status: str, order: str, n: int, since: float | None = None) -> str:
    """The ``sh -c`` line that reads the board's newest ``status`` cards by ``order`` in the pod."""
    args = " ".join(shlex.quote(a) for a in [DATA_ROOT, BOARD_FILE, BOARD_PRESENT, status,
                                             LATEST_ORDER_COLUMNS[order], str(n + LATEST_TIE_ROWS),
                                             "" if since is None else str(since)])
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_LATEST_SCRIPT)} {args}'
    )


@dataclass(frozen=True)
class LatestCards:
    """The board's newest ``status`` cards by one column, now and at the run's start.

    Each list is ``(id, title, value)``, newest first, the n-th card and every card
    tied with it on the column included; ``before`` is ``None`` without ``since``.
    ``count_before`` is the ``status`` cards there at the run's start (by
    ``completed_at``), or ``count_now`` when that cannot be read.
    """

    count_now: int
    count_before: int
    now: tuple[tuple[str, str, Any], ...]
    before: tuple[tuple[str, str, Any], ...] | None


def _ties(rows: Any, n: int) -> tuple[tuple[str, str, Any], ...] | None:
    if not isinstance(rows, list):
        return None
    clean = [(str(r[0]), str(r[1]), r[2]) for r in rows if isinstance(r, list) and len(r) == 3]
    if len(clean) <= n:
        return tuple(clean)
    cutoff = clean[n - 1][2]
    return tuple(r for r in clean if r[2] >= cutoff)


def read_latest(shell: Callable[[str, float], str], status: str, order: str, n: int, timeout: float,
                since: float | None = None) -> LatestCards | None:
    """The board's newest ``status`` cards by ``order``; ``None`` when the board could not be read."""
    reply = shell(latest_command(status, order, n, since), timeout)
    marker = reply.find(BOARD_PRESENT)
    if marker < 0:
        return None
    try:
        payload = json.loads(reply[marker + len(BOARD_PRESENT) :].strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    now_count, now = _int(payload.get("count")), _ties(payload.get("now"), n)
    if now_count is None or now is None:
        return None
    before_count = _int(payload.get("before_count"))
    return LatestCards(
        count_now=now_count,
        count_before=min(before_count, now_count) if before_count is not None else now_count,
        now=now, before=_ties(payload.get("before"), n) if since is not None else None)


def api_session_id(context_id: str) -> str:
    """The Hermes session the bridge's api executor runs ``context_id``'s turns in.

    ``""`` for a contextId the bridge would hash rather than use verbatim (over
    :data:`API_CONTEXT_ID_MAX_LEN`, or not path-safe). The gateway never mints
    one, so this side does not mirror the hash; the caller treats ``""`` as no
    session and waits the way it always has.
    """
    if len(context_id) <= API_CONTEXT_ID_MAX_LEN and _API_SAFE_CONTEXT_ID.match(context_id):
        return API_SESSION_PREFIX + context_id
    return ""




@dataclass
class SessionCards:
    """One read of a session's cards: which it filed, and where each stands.

    ``session_found`` is whether the store knows the session at all -- false
    on an install whose turns do not run there (the bridge's ``cli``
    executor), which is the caller's cue to wait the way it always has.
    ``card_ids`` are the cards the session filed, from its ``kanban_create``
    results when the store kept them (``source`` ``"state.db"``), else from
    the board's subscriptions addressed to it (``"kanban_notify_subs"``).
    ``cards`` maps each id the board knows to its ``status``, and, for the
    ids the read was asked for (``want``), its ``result`` (``tasks.result``)
    and ``summary`` (the newest non-empty ``task_runs.summary``), and for a
    blocked one its ``block`` (the newest stop event's ``kind`` and
    ``reason`` when that stop is a ``blocked`` one); ``None`` for the rest. Every
    card carries its ``created_at`` in epoch seconds, ``None`` when the board
    has no such column or no number in it. An id in ``card_ids`` and not in
    ``cards`` is one the board has no row for.
    """

    session_found: bool
    card_ids: list[str] = field(default_factory=list)
    source: str = ""
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: How many cards the source names in all, past :data:`MAX_SESSION_IDS_SCANNED`
    #: included; ``card_ids`` is at most that many.
    total: int = 0
    #: The session's calls under the names the read was asked for (``calls``),
    #: in order, each ``{name, args, result, refused}`` as the in-pod script
    #: reported it, off the same chain walk as the cards. ``None`` when no
    #: names were asked for, or the calls could not be read (the image's guard
    #: would not import, a ``tool_calls`` column was not a list).
    calls: list[dict[str, Any]] | None = None
    #: How many calls under those names the session made, past the read's call
    #: cap included; ``calls`` is at most that many.
    calls_total: int = 0

    def as_shown(self, task_id: str) -> dict[str, Any] | None:
        """``task_id`` as one ``kanban_show`` tool entry, or ``None`` if unknown.

        The shape ``parsing.reported_statuses`` and ``parsing.delivered_results``
        read -- ``{"task": {id, status, result}, "runs": [{summary}]}`` -- so
        the wait's settle grades a card read off the board exactly as it grades
        one an agent read back on a status turn. The caller reads back only a
        card whose status is terminal: a card still moving can carry an earlier
        run's summary or a stashed result that is not its answer.
        """
        card = self.cards.get(task_id)
        if card is None:
            return None
        task: dict[str, Any] = {"id": task_id, "status": card.get("status"), "result": card.get("result")}
        if card.get("block"):
            task["block"] = card["block"]
        payload: dict[str, Any] = {
            "task": task,
            "runs": [{"summary": card["summary"]}] if card.get("summary") else [],
        }
        return {
            "name": "kanban_show",
            "args": {"task_id": task_id},
            "result": json.dumps(payload),
            "status": "completed",
        }


def session_cards_command(
    session_id: str,
    want: Sequence[str] = (),
    max_want: int = 0,
    calls: Sequence[str] = (),
    max_calls: int = 0,
    max_call_text: int = 0,
) -> str:
    """The ``sh -c`` line that reads ``session_id``'s cards, and its ``calls``, in the pod."""
    args = " ".join(
        shlex.quote(a)
        for a in [
            DATA_ROOT,
            BOARD_FILE,
            STORE_FILE,
            SESSION_CARDS_PRESENT,
            session_id,
            DELEGATION_TOOL,
            str(MAX_SESSION_IDS_SCANNED),
            str(max_want),
            str(MAX_CHAIN_STEPS),
            HERMES_ROOT,
            ",".join(calls),
            str(max_calls),
            str(max_call_text),
            *want,
        ]
    )
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_SESSION_CARDS_SCRIPT)} {args}'
    )


def _block(raw: Any) -> dict[str, str] | None:
    """A blocked card's newest block as the read reported it, or ``None``."""
    if not isinstance(raw, dict):
        return None
    kind, reason = raw.get("kind"), raw.get("reason")
    return {
        "kind": kind if isinstance(kind, str) else "",
        "reason": reason if isinstance(reason, str) else "",
    }


def _epoch(raw: Any) -> int | None:
    """A card's ``created_at`` as the read reported it, in whole epoch seconds, or ``None``."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return int(raw)


def read_session_cards(
    shell: Callable[[str, float], str],
    session_id: str,
    timeout: float,
    *,
    want: Sequence[str] = (),
    max_want: int = 0,
    calls: Sequence[str] = (),
    max_calls: int = 0,
    max_call_text: int = 0,
) -> SessionCards | None:
    """The cards ``session_id`` filed and their board state, or ``None``.

    With ``calls``, the same read also reports the session's tool calls under
    those names (:attr:`SessionCards.calls`), at most ``max_calls`` of them,
    each argument and result clipped to ``max_call_text`` characters.

    Every scanned card comes back with its status. Deliverables are read only
    for ``want``, at most ``max_want`` of them: the caller's cap over the
    cards it awaits (``harness._MAX_AWAITED_TASKS``), so a poll that needs
    only statuses reads none.

    ``None`` is a read that cannot be trusted, by the same rule as
    :func:`read_statuses`: no sentinel, a reply that is not JSON, or a store
    or board that could not be opened.
    """
    if not session_id:
        return None
    reply = shell(session_cards_command(session_id, want, max_want, calls, max_calls, max_call_text), timeout)
    marker = reply.find(SESSION_CARDS_PRESENT)
    if marker < 0:
        _log.debug("the session store could not be read for %s", session_id)
        return None
    try:
        payload = json.loads(reply[marker + len(SESSION_CARDS_PRESENT) :].strip())
    except json.JSONDecodeError as exc:
        _log.warning("session cards reply is not JSON: %s", exc)
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("error"):
        _log.warning("session cards: %s", payload["error"])
        return None
    created = payload.get("created")
    subscribed = payload.get("subscribed")
    raw_cards = payload.get("cards")
    # The create results' ids go through the same parser the other transports
    # use, so an id is accepted here by exactly the rule it is accepted there.
    ids = delegated_task_ids(
        [{"name": DELEGATION_TOOL, "result": json.dumps({"task_id": c})} for c in created]
        if isinstance(created, list)
        else []
    )
    source = "state.db" if ids else ""
    total = int(payload.get("created_total") or 0) if ids else 0
    if not ids and isinstance(subscribed, list):
        ids = list(
            dict.fromkeys(t for t in subscribed if isinstance(t, str) and _TASK_ID_RE.match(t))
        )
        source = "kanban_notify_subs" if ids else ""
        total = int(payload.get("subscribed_total") or 0) if ids else 0
    cards: dict[str, dict[str, Any]] = {}
    if isinstance(raw_cards, dict):
        for tid, card in raw_cards.items():
            if tid in ids and isinstance(card, dict):
                cards[tid] = {
                    "status": str(card.get("status") or ""),
                    "result": card.get("result") if isinstance(card.get("result"), str) else None,
                    "summary": card.get("summary")
                    if isinstance(card.get("summary"), str)
                    else None,
                    "block": _block(card.get("block")),
                    "created_at": _epoch(card.get("created_at")),
                }
    raw_calls = payload.get("calls")
    if payload.get("calls_error"):
        _log.warning("session calls: %s", payload["calls_error"])
    calls_total = payload.get("calls_total")
    return SessionCards(
        session_found=bool(payload.get("session")),
        card_ids=ids,
        source=source,
        cards=cards,
        total=max(total, len(ids)),
        calls=[c for c in raw_calls if isinstance(c, dict)]
        if calls and not payload.get("calls_error") and isinstance(raw_calls, list)
        else None,
        calls_total=calls_total if isinstance(calls_total, int) and not isinstance(calls_total, bool) else 0,
    )


# Line the sessions-since script prints before its JSON.
SESSIONS_SINCE_PRESENT = "__KANBAN_SESSIONS_SINCE__"

# Runs inside the agent container, read-only like the board read: the
# distinct creator sessions of cards created at or after a time, limited to the
# api executor's sessions (API_SESSION_PREFIX). The pinned Hermes board keeps
# the creating session in ``session_id`` (the originating HERMES_SESSION_ID,
# hermes_cli/kanban_db.py) and ``created_at`` in epoch seconds; a board that
# names it ``creator_session_id`` is read too, by the same rule the bridge's
# card wait uses (agents/platform/scripts/kanban_session_cards.py). Positional arguments: the data
# root, the board file, the sentinel, the epoch seconds, the prefix.
_SESSIONS_SINCE_SCRIPT = r"""
import json, sqlite3, sys

ROOT, BOARD, SENTINEL, SINCE, PREFIX = sys.argv[1:6]
out = {"sessions": [], "error": None}
try:
    board = sqlite3.connect("file:%s/%s?mode=ro" % (ROOT, BOARD), uri=True, timeout=10)
    cols = [r[1] for r in board.execute("PRAGMA table_info(tasks)")]
    sess = "creator_session_id" if "creator_session_id" in cols else "session_id"
    if sess not in cols or "created_at" not in cols:
        out["error"] = "kanban board: tasks has no session_id or created_at"
    else:
        rows = board.execute(
            "SELECT DISTINCT %s FROM tasks WHERE created_at >= ? "
            "AND substr(%s, 1, ?) = ?" % (sess, sess),
            (float(SINCE), len(PREFIX), PREFIX))
        out["sessions"] = sorted(str(r[0]) for r in rows if r[0])
    board.close()
except (sqlite3.Error, ValueError) as exc:
    out["error"] = "kanban board: %s" % exc
print(SENTINEL)
print(json.dumps(out))
"""


def sessions_with_cards_since(
    shell: Callable[[str, float], str], since: float, timeout: float
) -> list[str] | None:
    """The api executor sessions (``a2a-*``) that filed a card at or after
    ``since`` (epoch seconds, the pod's clock), sorted; ``None`` when the read
    failed or can't be trusted.

    A card-wait stopped ask (:mod:`stop_hook`) uses this to find the session
    its A2A door turn runs in: the door doesn't show the gateway's bus
    contextId, which names the session. Stopped asks run alone in the eval's
    serial second phase, so the only session filing cards in the window is
    the case's. Counting only cards created since the send keeps a leftover
    session from an earlier case out.
    """
    args = " ".join(
        shlex.quote(a)
        for a in [DATA_ROOT, BOARD_FILE, SESSIONS_SINCE_PRESENT, repr(float(since)), API_SESSION_PREFIX]
    )
    reply = shell(
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_SESSIONS_SINCE_SCRIPT)} {args}',
        timeout,
    )
    marker = reply.find(SESSIONS_SINCE_PRESENT)
    if marker < 0:
        return None
    try:
        payload = json.loads(reply[marker + len(SESSIONS_SINCE_PRESENT) :].strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        if isinstance(payload, dict):
            _log.warning("%s", payload["error"])
        return None
    sessions = payload.get("sessions")
    if not isinstance(sessions, list):
        return None
    return [str(s) for s in sessions]
