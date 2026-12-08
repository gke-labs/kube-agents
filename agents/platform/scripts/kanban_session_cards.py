"""A conversation session's kanban cards, read for the Hermes bridge's card wait.

``session_kv_server.py`` serves it as ``POST /v1/kanban/session-cards``. The
bridge holds a console, MCP or A2A-door turn open while the cards that turn
filed run (``waitForKanbanCards`` in ``a2a/hermes-bridge/kanban.go``), and
polls this once a second. ``kanbanCardRow`` there is the wire shape and holds
the field names this module writes.

``answer`` is the endpoint's whole answer, status and body: the route calls
it, and so does the stand-in server the bridge's Go tests run
(``a2a/hermes-bridge/kanban_board_test.go``), so a change to the answer's
shape or to which failure is which status reaches the bridge's tests.

The bridge used to run this query itself, as an inline script under the agent
image's Python against ``kanban.db`` on the shared volume. It moved here so the
bridge image carries no interpreter and opens no database: the queries, the
column fallbacks for older Hermes schemas and the per-card error handling are
that script's, unchanged.

No model is in the loop, and nothing here writes: the caller opens the board
read-only (``open_board``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# A card in one of these states has ended or is waiting on a person. The
# wildcard poll keeps an unsettled card whatever its age.
SETTLED_STATUSES = ("done", "archived", "completed", "blocked", "failed", "gave_up", "canceled", "cancelled")
# The session id that asks for every bus session's cards rather than one's.
ALL_SESSIONS = "*"
# Bus sessions are named a2a-<context id> (a2a/hermes-bridge/api.go); the
# wildcard poll reads those and no session Hermes opened for itself.
BUS_SESSION_LIKE = "a2a-%"
# How long a read waits on a writer's lock before it fails, in seconds. Short:
# the bridge polls again a second later and gives each poll five seconds.
BOARD_BUSY_TIMEOUT_SECONDS = 2.0
# The events that decide whether a blocked card is still blocked, has been
# unblocked, or was given up on.
BLOCK_EVENT_KINDS = ("blocked", "unblocked", "gave_up")
STATUS_BLOCKED = "blocked"
STATUS_GAVE_UP = "gave_up"
# The keys of a run's metadata that name its verdict, first match wins.
VERDICT_METADATA_KEYS = ("health_status", "verdict", "status")
# The SQL for a column an older schema does not have.
ABSENT_COLUMN_SQL = "''"
# The statuses ``answer`` gives: the cards or "no board yet", a request it
# cannot read, and a board it cannot read.
STATUS_OK = 200
STATUS_BAD_REQUEST = 400
STATUS_UNREADABLE = 503
# What a request may carry. The bridge names a session ``a2a-`` plus a context
# id of at most 128 characters (a2a/hermes-bridge/api.go), tracks at most the
# cards one turn filed, and Hermes's card ids are a dozen characters; these
# are well above each, and stop a request from binding megabytes into a query.
MAX_SESSION_ID_CHARS = 256
MAX_TRACKED_IDS = 2048
MAX_CARD_ID_CHARS = 128
# The answers' fixed texts. An unreadable board's cause is logged here, in the
# agent container, and never put in the answer: the text of an exception can
# carry a path or a row's content, and the answer leaves this process.
DETAIL_NOT_AN_OBJECT = "the request must be a JSON object"
DETAIL_SESSION_REQUIRED = "session_id is required"
DETAIL_SESSION_TOO_LONG = f"session_id is longer than {MAX_SESSION_ID_CHARS} characters"
DETAIL_ONE_SESSION = "session_id must name one session"
DETAIL_TRACKED = (
    f"tracked must be a list of at most {MAX_TRACKED_IDS} card ids of at most {MAX_CARD_ID_CHARS} characters each"
)
DETAIL_SINCE = "since must be epoch seconds: a finite number that is not negative"
DETAIL_UNREADABLE = "the kanban board could not be read; the agent container's log has the cause"


def open_board(path: str) -> sqlite3.Connection:
    """Open the board at ``path`` read-only. Raises sqlite3.OperationalError if it is absent."""
    conn = sqlite3.connect(
        f"{Path(path).absolute().as_uri()}?mode=ro",
        uri=True,
        timeout=BOARD_BUSY_TIMEOUT_SECONDS,
    )
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _select_cards(
    conn: sqlite3.Connection, session_id: str, since_ts: float, tracked: Sequence[str]
) -> list[sqlite3.Row]:
    cols = _columns(conn, "tasks")
    sess_col = "creator_session_id" if "creator_session_id" in cols else "session_id"
    err_col = "last_failure_error" if "last_failure_error" in cols else ABSENT_COLUMN_SQL
    assignee_col = "assignee" if "assignee" in cols else ABSENT_COLUMN_SQL
    select_sql = (
        f"SELECT id, title, status, COALESCE({assignee_col}, '') AS assignee, "
        f"COALESCE({sess_col}, '') AS session_id, COALESCE(result, '') AS result, "
        f"COALESCE({err_col}, '') AS err FROM tasks"
    )
    settled_sql = ",".join(repr(s) for s in SETTLED_STATUSES)
    # A session's poll reads the cards its task filed (created or updated since
    # the task began) or tracks, never an older card merely because it is
    # unsettled: one that never settles would hold every later turn on the
    # session to its deadline.
    params: list[Any]
    if session_id == ALL_SESSIONS:
        conds = [f"created_at >= ? OR LOWER(COALESCE(status, '')) NOT IN ({settled_sql})"]
    else:
        conds = ["created_at >= ?"]
    params = [since_ts]
    if "updated_at" in cols:
        conds.append("COALESCE(updated_at, 0) >= ?")
        params.append(since_ts)
    if session_id == ALL_SESSIONS:
        return conn.execute(
            f"{select_sql} WHERE {sess_col} LIKE ? AND ({' OR '.join(conds)}) ORDER BY created_at ASC, id ASC",
            [BUS_SESSION_LIKE] + params,
        ).fetchall()
    if tracked:
        conds.append(f"id IN ({','.join('?' for _ in tracked)})")
        params.extend(tracked)
    return conn.execute(
        f"{select_sql} WHERE {sess_col} = ? AND ({' OR '.join(conds)}) ORDER BY created_at ASC, id ASC",
        [session_id] + params,
    ).fetchall()


def _join_latest_run(conn: sqlite3.Connection, item: dict[str, Any], run_cols: set[str]) -> None:
    """Fold the card's newest run into ``item``: its summary and error where the
    card has none, the worker's session and the verdict."""
    ws_col = (
        "session_id"
        if "session_id" in run_cols
        else ("worker_session_id" if "worker_session_id" in run_cols else ABSENT_COLUMN_SQL)
    )
    verd_col = "verdict" if "verdict" in run_cols else ABSENT_COLUMN_SQL
    meta_col = "metadata" if "metadata" in run_cols else ABSENT_COLUMN_SQL
    rr = conn.execute(
        f"SELECT COALESCE(summary, '') AS summary, COALESCE(error, '') AS error, "
        f"COALESCE({ws_col}, '') AS worker_session_id, COALESCE({verd_col}, '') AS verdict, "
        f"COALESCE({meta_col}, '') AS metadata "
        "FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (item["id"],),
    ).fetchone()
    if not rr:
        return
    item["result"] = item["result"] or rr["summary"]
    item["err"] = item["err"] or rr["error"]
    if rr["worker_session_id"]:
        item["worker_session_id"] = rr["worker_session_id"]
    if rr["verdict"]:
        item["verdict"] = rr["verdict"]
    if rr["metadata"]:
        meta = json.loads(rr["metadata"])
        if isinstance(meta, dict):
            if not item.get("worker_session_id") and meta.get("worker_session_id"):
                item["worker_session_id"] = str(meta["worker_session_id"])
            if not item.get("verdict"):
                for key in VERDICT_METADATA_KEYS:
                    if meta.get(key):
                        item["verdict"] = str(meta[key])
                        break


def _join_block_event(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    """Fold the card's newest block event into ``item``: a card given up on while
    blocked reads ``gave_up``, and a card still blocked carries what it asked."""
    kinds_sql = ",".join("?" for _ in BLOCK_EVENT_KINDS)
    ev = conn.execute(
        "SELECT id, kind, COALESCE(payload, '') AS payload FROM task_events "
        f"WHERE task_id = ? AND kind IN ({kinds_sql}) ORDER BY id DESC LIMIT 1",
        (item["id"], *BLOCK_EVENT_KINDS),
    ).fetchone()
    if not ev:
        return
    ev_kind = (ev["kind"] or "").strip().lower()
    eff_status = (item.get("status") or "").strip().lower()
    if ev_kind == STATUS_GAVE_UP and eff_status == STATUS_BLOCKED:
        item["status"] = STATUS_GAVE_UP
        eff_status = STATUS_GAVE_UP
    if ev_kind in (STATUS_BLOCKED, STATUS_GAVE_UP) and eff_status in (STATUS_BLOCKED, STATUS_GAVE_UP):
        if ev["payload"]:
            item["block_payload"] = ev["payload"]
        if ev["id"] is not None:
            item["block_event_id"] = int(ev["id"])


def session_cards(
    conn: sqlite3.Connection, session_id: str, since_ts: float, tracked: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """The cards ``session_id`` created, or that were updated, at or after
    ``since_ts`` (epoch seconds), plus the ``tracked`` ids whatever their age,
    oldest first. ``ALL_SESSIONS`` reads every bus session's instead, keeping
    an unsettled card whatever its age, and ignores ``tracked``.

    A ``tasks`` table that cannot be read raises ``sqlite3.Error``: the caller
    reports the board unreadable. A card whose run or events cannot be read is
    still returned, without what they would have added.
    """
    tracked = [t for t in tracked if t]
    rows = _select_cards(conn, session_id, since_ts, tracked)
    run_cols: set[str] = set()
    try:
        run_cols = _columns(conn, "task_runs")
    except Exception:  # noqa: BLE001 - a board with no run table still has cards
        pass
    out = []
    for row in rows:
        item = dict(row)
        if run_cols:
            try:
                _join_latest_run(conn, item, run_cols)
            except Exception:  # noqa: BLE001 - the card stands without its run
                pass
        try:
            _join_block_event(conn, item)
        except Exception:  # noqa: BLE001 - the card stands without its block event
            pass
        out.append(item)
    return out


def _since_seconds(value: Any) -> float | None:
    """``since`` as epoch seconds, 0 when the request names none, or None when
    it is not one: not a number, a boolean, not finite, or negative. A NaN
    would bind as NULL and an infinity would match no row, and either would
    answer a readable board with none of the session's new cards on it."""
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        since = float(value)
    except OverflowError:  # an integer past what a float holds
        return None
    if not math.isfinite(since) or since < 0:
        return None
    return since


def answer(board_path: str, body: Any, allow_all_sessions: bool = False) -> tuple[int, dict[str, Any]]:
    """The endpoint's answer to one poll: an HTTP status and its JSON body.

    ``body`` is the request: ``session_id`` names the conversation session,
    ``since`` the epoch second its task began, and ``tracked`` the card ids the
    wait already follows. ``STATUS_OK`` carries ``{"board", "cards"}``:
    ``board`` is false, with no cards, while no board file exists yet, and the
    bridge then ends its wait at once, as it did when it found no
    ``kanban.db``. Any other status carries ``{"detail"}``, one of the fixed
    texts above. A request that cannot be read is ``STATUS_BAD_REQUEST``. A
    board that cannot be read, or cards that cannot be written as JSON, is
    ``STATUS_UNREADABLE``, never an empty list: the bridge counts the failed
    poll rather than reading a board with no cards on it. Its cause is logged
    and not answered.

    ``ALL_SESSIONS`` is refused unless ``allow_all_sessions``: no caller of
    the endpoint reads every session's cards, so the route does not offer it.
    """
    if not isinstance(body, dict):
        return STATUS_BAD_REQUEST, {"detail": DETAIL_NOT_AN_OBJECT}
    session_id = body.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return STATUS_BAD_REQUEST, {"detail": DETAIL_SESSION_REQUIRED}
    if len(session_id) > MAX_SESSION_ID_CHARS:
        return STATUS_BAD_REQUEST, {"detail": DETAIL_SESSION_TOO_LONG}
    if session_id == ALL_SESSIONS and not allow_all_sessions:
        return STATUS_BAD_REQUEST, {"detail": DETAIL_ONE_SESSION}
    tracked = body.get("tracked")
    if tracked is None:
        tracked = []
    if (
        not isinstance(tracked, list)
        or len(tracked) > MAX_TRACKED_IDS
        or not all(isinstance(t, str) and len(t) <= MAX_CARD_ID_CHARS for t in tracked)
    ):
        return STATUS_BAD_REQUEST, {"detail": DETAIL_TRACKED}
    since = _since_seconds(body.get("since"))
    if since is None:
        return STATUS_BAD_REQUEST, {"detail": DETAIL_SINCE}
    if not os.path.isfile(board_path):
        return STATUS_OK, {"board": False, "cards": []}
    try:
        with closing(open_board(board_path)) as conn:
            cards = session_cards(conn, session_id, since, tracked)
        json.dumps(cards)
    except Exception:  # noqa: BLE001 - a board that cannot be read is unreadable, whatever raised
        logger.warning("the kanban board could not be read for a card wait", exc_info=True)
        return STATUS_UNREADABLE, {"detail": DETAIL_UNREADABLE}
    return STATUS_OK, {"board": True, "cards": cards}
