"""User cards ahead of background triage on the kanban dispatcher.

Installed into the image at ``/opt/hermes/hermes_cli/kanban_priority.py``.
Wired into the dispatcher (``hermes_cli/kanban_db_dispatch.py``) by edits 7-10
of ``deploy/docker/patches/apply_kanban_scheduling.py``, and into the create
tool, the dispatcher watcher and the notifier (``tools/kanban_tools.py``,
``gateway/kanban_watchers.py``, ``gateway/kanban_watchers_notifier.py``) by
``deploy/docker/patches/apply_kanban_priority.py``.

Why
---
The gateway runs every kanban card through one host-wide cap,
``kanban.max_in_progress``. Event triage files a card per alert, so a burst of
alerts filled every slot, and a user's question filed a moment later waited
behind triage it had nothing to do with: p50 4.4 minutes, p90 18, and up to the
30-minute stale timeout. Upstream already sorts ready cards
``priority DESC, created_at ASC``, but nothing in this install ever set a
priority, so dispatch was plain FIFO. The gateway's health check made it worse:
a full cap returns from the tick before any ready row is read and records
nothing, so a saturated dispatcher logged "kanban dispatcher stuck ... check
profile health", which sends the reader to the wrong place.

What
----
1. **Classification at create time** (:func:`stamp_priority`). A card filed
   from a background session (``k8s-evt-`` event triage, ``cron-`` report
   relays; :data:`BACKGROUND_SESSION_PREFIXES`) is background. Every other
   creator is a user: Slack, Google Chat, the inject and A2A doors, a card with
   no session at all. User cards get at least :data:`USER_PRIORITY`; background
   cards are clamped below it, so a model cannot promote triage by passing
   ``priority``. A dispatcher worker's child inherits its parent's priority, so
   a user card's fan-out stays user-class and a triage card's stays
   background. The class is read only from trusted context (the turn's own
   session as the runtime bound it, or the priority stamped on the worker's
   own card), never from a ``session_id``: not the one a model may pass to
   the tool, and not the one stored on the worker's card, which upstream
   copies from that same argument. A worker whose own card cannot be read
   files background. On the ``kanban_create`` path the classification fails
   toward the user by design: a background producer with a prefix this list
   does not know about is stamped user-class. That card then counts against
   the user class and can take a user's slot, and a person's card filed after
   it sorts behind it at equal priority, so the cost is a user slot, not only
   triage speed. A new background producer adds its prefix here.
   Cards that never pass through
   ``kanban_create`` are not stamped and keep upstream's priority 0, which is
   background: ``hermes kanban create`` without ``--priority 100``, the
   dashboard, and the children auto-decompose inserts for a ``triage: true``
   card (upstream's ``_insert_decomposed_child`` writes no priority, so a
   user card filed with ``triage: true`` runs its decomposed graph as
   background).
2. **Class shares and per-cluster background cap** (:class:`ReservedSlot`). At
   a cap of 2 or more, user cards may hold at most ``max_in_progress - 1``
   slots host-wide so triage always keeps at least one slot. Background cards
   may hold ``max_in_progress - 1`` at cap 2–3, and at cap 4 or more they may
   hold ``max_in_progress // 2`` while any user card is running or waiting — or
   borrow idle slots up to ``max_in_progress - 1`` when no user work is active
   or queued, keeping one slot open for the first chat turn. In addition,
   background cards assigned to any single ``cluster-*`` profile are capped at
   ``kanban.priority.max_background_per_cluster`` concurrent workers (default
   :data:`MAX_BACKGROUND_PER_CLUSTER`, 2) so one noisy cluster cannot starve
   triage for other clusters. The ready loop skips a class-held row into
   ``DispatchResult.skipped_reserved`` and a cluster-capped row into
   ``DispatchResult.skipped_cluster_cap``. Waiting coordinators are discounted
   the same way ``count_running_tasks`` discounts them (``kanban_scheduling``
   part 4). At a cap of 1 nothing is held; user cards still sort first.
3. **An honest warning** (:func:`saturation_tick`). The dispatcher records
   what filled the slots on ``DispatchResult.saturation`` and the watcher logs
   ``kanban dispatcher saturated: ...`` instead of "stuck" when every board is
   capped or holding its reserved slot. "stuck" stays for budget available and
   nothing spawned. That warning waits for a window of saturated ticks, so
   each ``queued`` event also logs one ``kanban priority: <id> queued ...``
   line on the tick it is written, naming the holders and the held-back
   reason, so a short saturation is readable back.
4. **A queued notice** (:func:`note_waiting`, :func:`format_queued`). A user
   card left waiting for a slot gets one ``queued`` task event per wait. The
   notifier delivers it into the card's thread as the first line of the card's
   rolling progress message, with no LLM turn. The event's payload carries
   the slot counts, the ids of this board's cards that held the slots
   (``holders``) and the reserved-slot counts. ``kanban_create`` also says the
   card is queued when no slot is free (:func:`queue_fields`).

Nothing here may break a dispatch tick or a ``kanban_create``: every entry
point fails open to upstream's behaviour and logs why.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

#: The priority a user-initiated card is stamped with, at least. Upstream's
#: column defaults to 0 and nothing else in this install writes it, so any
#: card at or above this is user-class and anything below is background.
USER_PRIORITY = 100

#: Session-id prefixes of the background producers, as
#: ``agents/platform/scripts/session_kv_server.py`` mints them:
#: ``create_session`` (``k8s-evt-<hex>``, event triage, drift and stall) and
#: ``_cron_report_session_id`` (``cron-<profile>-<job>-<day>``, report relays).
#: ``test_kanban_priority`` pins both against that file, so a renamed prefix
#: fails CI rather than silently turning triage into user work.
BACKGROUND_SESSION_PREFIXES = ("k8s-evt-", "cron-")

#: Where the chat session_store plugin publishes the Hermes session id it binds
#: for a gateway turn (agents/chat/defaults/plugins/session_store/turn_context.py
#: TURN_CONTEXT_MODULE), the fallback when the turn's session context has no
#: session id.
TURN_CONTEXT_MODULE = "kube_agents_turn_context"
#: Hermes' per-turn session context (pinned ``gateway/session_context.py``): the
#: ``HERMES_SESSION_ID`` ContextVar, and the sentinel it holds when nothing in
#: this task bound it. Read directly, because ``get_session_env`` falls back to
#: ``os.environ``, which Hermes writes process-wide for every root agent.
SESSION_CONTEXT_MODULE = "gateway.session_context"
SESSION_ID_VAR_ATTR = "_SESSION_ID"
SESSION_UNSET_ATTR = "_UNSET"


#: Minimum host-wide ``max_in_progress`` cap at which each class gets a reserved
#: slot. At 1, reserving a slot would stop the other class completely.
MIN_CAP_FOR_RESERVATION = 2

#: Host-wide ``max_in_progress`` cap at or above which background triage is
#: capped at half of the worker pool so interactive user turns keep half the
#: slots available during alert storms.
MIN_CAP_FOR_HALF_SPLIT = 4
HALF_SPLIT_DIVISOR = 2

#: Default per-cluster cap for background triage cards targeting a single
#: ``cluster-*`` profile. Configurable via Hermes config key
#: ``kanban.priority.max_background_per_cluster``.
CONFIG_SECTION = "kanban"
PRIORITY_SECTION = "priority"
MAX_BACKGROUND_PER_CLUSTER_KEY = "max_background_per_cluster"
CLUSTER_ASSIGNEE_PREFIX = "cluster-"
MAX_BACKGROUND_PER_CLUSTER = 2


def _positive_int(value: Any) -> Optional[int]:
    """``value`` as an int above zero, else None. Bools and fractions are rejected."""
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def max_background_per_cluster_from(config: Any) -> int:
    """Resolve ``kanban.priority.max_background_per_cluster`` from a config mapping."""
    if not isinstance(config, Mapping):
        return MAX_BACKGROUND_PER_CLUSTER
    kcfg = config.get(CONFIG_SECTION)
    if not isinstance(kcfg, Mapping):
        return MAX_BACKGROUND_PER_CLUSTER
    pcfg = kcfg.get(PRIORITY_SECTION)
    if not isinstance(pcfg, Mapping) or MAX_BACKGROUND_PER_CLUSTER_KEY not in pcfg:
        return MAX_BACKGROUND_PER_CLUSTER
    raw = pcfg.get(MAX_BACKGROUND_PER_CLUSTER_KEY)
    parsed = _positive_int(raw)
    if parsed is None:
        logger.warning(
            "kanban priority: kanban.%s.%s must be a positive integer, got %r; "
            "using default %d",
            PRIORITY_SECTION,
            MAX_BACKGROUND_PER_CLUSTER_KEY,
            raw,
            MAX_BACKGROUND_PER_CLUSTER,
        )
        return MAX_BACKGROUND_PER_CLUSTER
    return parsed


def configured_max_background_per_cluster() -> int:
    """Read ``kanban.priority.max_background_per_cluster`` from Hermes config.

    Fails open to :data:`MAX_BACKGROUND_PER_CLUSTER` when Hermes config is
    absent, unreadable, or holds a non-positive or malformed value.
    """
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:  # noqa: BLE001 — never fail a dispatch tick or kanban_create
        return MAX_BACKGROUND_PER_CLUSTER
    return max_background_per_cluster_from(cfg)


def is_background_session(session_id: object) -> bool:
    """Whether a card's session id names a background producer."""
    return isinstance(session_id, str) and session_id.startswith(
        BACKGROUND_SESSION_PREFIXES
    )


def is_user_priority(priority: object) -> bool:
    """Whether a card's priority puts it in the user class."""
    try:
        return int(priority or 0) >= USER_PRIORITY
    except (TypeError, ValueError):
        return False


_UNREAD = object()


def trusted_origin_session() -> str:
    """The creating turn's own session as the runtime bound it, or ``""``.

    Upstream's ``tools.async_delegation._current_origin_session_id``: the
    request-scoped ``HERMES_SESSION_CHAT_ID`` of an ``api_server`` turn, which
    is where event triage (``k8s-evt-...``) and cron relays (``cron-...``) run.
    It reads the gateway's ContextVars, not anything the model passed. On a
    gateway platform turn that id is empty, so the turn's session id from
    Hermes' per-turn session context is read next. The Hermes session id the
    session_store plugin bound at dispatch is the fallback for a turn whose
    session context lacks it; with none of these, ``""``. The session context
    goes first because an internal event returns before
    ``pre_gateway_dispatch`` and so carries the previous turn's binding. The
    process env's ``HERMES_SESSION_ID`` is never read: Hermes writes it for
    every root agent in the gateway, so it names the last turn, not this one.
    """
    try:
        from tools.async_delegation import _current_origin_session_id

        api_session = _current_origin_session_id() or ""
    except Exception:  # noqa: BLE001 — no session context is not an error
        api_session = ""
    if api_session:
        return api_session
    session_context_id = _session_context_id()
    if session_context_id:
        return session_context_id
    turn_context = sys.modules.get(TURN_CONTEXT_MODULE)
    if turn_context is not None:
        try:
            bound = turn_context.current_session() or ""
        except Exception:  # noqa: BLE001 — an unreadable binding is no session
            bound = ""
        if bound:
            return bound
    return ""


def _session_context_id() -> str:
    """The session id bound in Hermes' per-turn session context, or ``""``.

    ``""`` when this task never bound it, outside Hermes (tests), or on a Hermes
    without the ContextVar.
    """
    try:
        import importlib

        session_context = importlib.import_module(SESSION_CONTEXT_MODULE)
        value = getattr(session_context, SESSION_ID_VAR_ATTR).get()
    except Exception:  # noqa: BLE001 — not inside Hermes (tests), or a Hermes without it
        return ""
    if value is getattr(session_context, SESSION_UNSET_ATTR, None) or not isinstance(value, str):
        return ""
    return value


def stamp_priority(
    requested: object, parent: Any = None, worker_task_id: object = None,
    origin_session: object = _UNREAD,
) -> int:
    """The priority ``kanban_create`` writes for a new card.

    ``requested`` is what the caller asked for (upstream's
    ``_opt_int(args.get("priority"), 0)``) and ``parent`` the dispatcher-owned
    card creating it, if any (the handler's ``self_task``), and
    ``worker_task_id`` the card id a dispatcher worker runs (the handler's
    ``self_tid``). ``origin_session`` defaults to :func:`trusted_origin_session`;
    tests pass it.

    The class comes only from trusted context: the creating turn's own session
    as the runtime bound it, and for a dispatcher worker the priority stamped
    on its own card. The ``session_id`` argument a model may pass to
    ``kanban_create`` is ignored here, because a triage worker could otherwise
    name a user-looking session and take the user slot. So is the parent's
    stored ``session_id``: upstream writes ``args["session_id"]`` there, so a
    person's card filed with a triage-looking argument would otherwise fan out
    background children. The parent's priority is the trusted record of its
    class, written by this function from the parent's own origin (or by an
    operator on the dashboard). The card is background when the origin session
    has a background prefix or the parent is below :data:`USER_PRIORITY`. A dispatcher
    worker whose own card cannot be read (it named another ``board``, or the
    card is gone) fails closed to background: a worker never files a user card
    on the strength of a card it cannot show.

    * A child starts from ``max(requested, parent.priority)``. Upstream does not
      inherit priority at all, so without this a user card's fan-out would
      drop back to background.
    * A background card is clamped below :data:`USER_PRIORITY`, so a model
      passing ``priority`` cannot promote triage. An operator can still promote
      a card from the dashboard, which edits the row directly.
    * Every other card is raised to at least :data:`USER_PRIORITY`.

    Never raises: a value it cannot read keeps upstream's.
    """
    try:
        base = int(requested or 0)
    except (TypeError, ValueError):
        return requested if isinstance(requested, int) else 0
    try:
        if origin_session is _UNREAD:
            origin_session = trusted_origin_session()
        background = is_background_session(origin_session)
        if worker_task_id and parent is None:
            background = True
        if parent is not None:
            parent_priority = getattr(parent, "priority", None)
            if parent_priority is not None:
                base = max(base, int(parent_priority))
                if not is_user_priority(parent_priority):
                    background = True
        if background:
            return min(base, USER_PRIORITY - 1)
        return max(base, USER_PRIORITY)
    except Exception as exc:  # noqa: BLE001 — never fail kanban_create
        logger.warning("kanban priority: stamping fell back to %r: %r", base, exc)
        # A worker's card is never promoted on a failed read.
        if worker_task_id:
            return min(base, USER_PRIORITY - 1)
        return base


# ---------------------------------------------------------------------------
# Slot accounting (dispatcher side)
# ---------------------------------------------------------------------------

#: Event kind written for a user card left waiting for a worker slot.
QUEUED_KIND = "queued"

#: The line the user sees in the card's thread, carried on the dispatcher's
#: ``queued`` event. ``kanban_create`` returns counts only, no text for the
#: model to relay. Worded by bnaylor: no counts in the user-facing line; the
#: counts go to the gateway log's saturation warning.
QUEUED_TEXT = "Queued: the system is busy. Your request will start when a worker frees up."
QUEUED_MARKER = "⏳"

#: The gateway log line written once per ``queued`` event: which card waited,
#: how many user cards were ahead of it, and what held the slots at that
#: moment. The saturation warning below only fires after ``_HEALTH_WINDOW``
#: saturated ticks back to back and at most every WARN_INTERVAL_SECONDS, so a
#: card queued during a short saturation left no line at all, and a report
#: like gke-labs/kube-agents#3311 could not be read back from the logs.
QUEUED_LOG = (
    "kanban priority: %s queued (%d user card(s) ahead): %d/%d worker slots "
    "busy (%d background, %d user: %s)%s"
)
#: The ``queued`` event payload key holding the ids of the running cards that
#: held the slots (the first CARDS_SHOWN, oldest first), so the board keeps the
#: record where the log may have rotated. The ids are this board's cards only:
#: ``record_saturation`` lists the ticking board's rows, while the counts
#: beside them are host-wide, so on a host with several boards the list can be
#: shorter than the count.
HOLDERS_KEY = "holders"

#: How many running cards the saturation warning names.
CARDS_SHOWN = 5

#: What a holder is listed under when its card names no assignee, and what the
#: holder list reads when no running card could be listed.
UNKNOWN_ASSIGNEE = "?"
NO_HOLDERS_TEXT = "none listed"

#: How often the saturation warning may repeat, matching upstream's stuck
#: warning, which it replaces for this case.
WARN_INTERVAL_SECONDS = 300

#: The units the saturation warning prints a running card's age in.
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600


def _kb():
    from hermes_cli import kanban_db

    return kanban_db


def _kbd():
    from hermes_cli import kanban_db_dispatch

    return kanban_db_dispatch


def _kbc():
    from hermes_cli import kanban_db_connect

    return kanban_db_connect


def _count_waiting(conn, below_priority: int) -> int:
    try:
        from hermes_cli.kanban_scheduling import count_waiting_on_children
    except ImportError:  # unit tests import the patch modules flat
        from kanban_scheduling import count_waiting_on_children
    return count_waiting_on_children(conn, below_priority=below_priority)


def _waiting_ids(conn) -> set:
    try:
        from hermes_cli.kanban_scheduling import waiting_on_children_ids
    except ImportError:  # unit tests import the patch modules flat
        from kanban_scheduling import waiting_on_children_ids
    return waiting_on_children_ids(conn)


def count_running_background(conn) -> int:
    """Running background cards on one board, less those only waiting on children."""
    raw = int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'running' AND priority < ?",
            (USER_PRIORITY,),
        ).fetchone()[0]
    )
    return max(0, raw - _count_waiting(conn, USER_PRIORITY))


def _other_board_conns(board: Optional[str]) -> Iterable[Any]:
    """Connections to every other board, matched the way upstream's
    ``count_running_tasks_other_boards`` matches them (resolved DB path), so the
    background share is host-wide like the cap it is a share of."""
    kb = _kb()
    try:
        current = str(kb.kanban_db_path(board=board).expanduser().resolve())
    except Exception:
        current = None
    try:
        boards = kb.list_boards(include_archived=False)
    except Exception:
        return
    for meta in boards:
        slug = meta.get("slug") or kb.DEFAULT_BOARD
        try:
            path = kb.kanban_db_path(board=slug).expanduser()
            if current is not None and str(path.resolve()) == current:
                continue
            if not path.exists():
                continue
            other = _kbc().connect(board=slug)
        except Exception:
            continue
        try:
            yield other
        finally:
            try:
                other.close()
            except Exception:
                pass


def count_running_background_host(conn, board: Optional[str]) -> int:
    """Running background cards on every board. Fails open per board."""
    total = count_running_background(conn)
    for other in _other_board_conns(board):
        try:
            total += count_running_background(other)
        except Exception:
            continue
    return total


def _count_running_background_stats(conn) -> tuple[int, dict[str, int]]:
    """Return ``(total_background, by_cluster)`` on one board in a single pass."""
    waiting = _waiting_ids(conn)
    total = 0
    counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT id, assignee FROM tasks WHERE status = 'running' AND priority < ?",
        (USER_PRIORITY,),
    ).fetchall():
        task_id = _cell(row, "id", 0)
        if task_id in waiting:
            continue
        total += 1
        assignee = _cell(row, "assignee", 1)
        if isinstance(assignee, str) and assignee.startswith(CLUSTER_ASSIGNEE_PREFIX):
            counts[assignee] = counts.get(assignee, 0) + 1
    return total, counts


def _count_running_background_stats_host(
    conn, board: Optional[str]
) -> tuple[int, dict[str, int]]:
    """Return ``(total_background, by_cluster)`` across every board in one pass."""
    total, totals = _count_running_background_stats(conn)
    for other in _other_board_conns(board):
        try:
            other_total, other_counts = _count_running_background_stats(other)
            total += other_total
            for assignee, count in other_counts.items():
                totals[assignee] = totals.get(assignee, 0) + count
        except Exception:
            continue
    return total, totals


def count_running_background_by_cluster(conn) -> dict[str, int]:
    """Running background cards per ``cluster-*`` assignee on one board."""
    return _count_running_background_stats(conn)[1]


def count_running_background_by_cluster_host(conn, board: Optional[str]) -> dict[str, int]:
    """Running background cards per ``cluster-*`` assignee across every board."""
    return _count_running_background_stats_host(conn, board)[1]


_DEFAULT_COUNT_RUNNING_BACKGROUND_HOST = count_running_background_host


def _background_stats_host(conn, board: Optional[str]) -> tuple[int, dict[str, int]]:
    """Single-pass background stats, honouring monkeypatches on count_running_background_host."""
    if count_running_background_host is not _DEFAULT_COUNT_RUNNING_BACKGROUND_HOST:
        return count_running_background_host(conn, board), count_running_background_by_cluster_host(
            conn, board
        )
    return _count_running_background_stats_host(conn, board)


def count_running_host(conn, board: Optional[str]) -> int:
    """What ``_tick_spawn_budget`` compares with the cap, recounted now."""
    kbd = _kbd()
    return int(kbd.count_running_tasks(conn)) + int(
        kbd.count_running_tasks_other_boards(board)
    )


def class_cap(max_in_progress: Optional[int]) -> Optional[int]:
    """How many slots user cards may hold, or None for no limit.

    At a cap of 2 or more, user cards may hold every slot except the one
    guaranteed to background triage so alerts are never silenced. A cap of 1
    cannot guarantee either class a slot without stopping the other, so
    nothing is held there and user cards only sort first.
    """
    if max_in_progress is None:
        return None
    try:
        cap = int(max_in_progress)
    except (TypeError, ValueError):
        return None
    return cap - 1 if cap >= MIN_CAP_FOR_RESERVATION else None


def _has_waiting_user_card(conn) -> bool:
    """True when at least one unclaimed user-class card is ready on ``conn``."""
    return (
        conn.execute(
            "SELECT 1 FROM tasks WHERE status = 'ready' "
            "AND claim_lock IS NULL AND priority >= ? LIMIT 1",
            (USER_PRIORITY,),
        ).fetchone()
        is not None
    )


def _has_waiting_user_other_boards(board: Optional[str]) -> bool:
    """True when any other board has an unclaimed ready user-class card."""
    for other in _other_board_conns(board):
        try:
            if _has_waiting_user_card(other):
                return True
        except Exception:
            continue
    return False


def background_cap(
    max_in_progress: Optional[int], *, user_active: bool = True
) -> Optional[int]:
    """How many slots background triage may hold, or None for no limit.

    * At a cap below 2, nothing is held.
    * At a cap of 2 or 3, background may hold ``cap - 1`` slots (leaving one
      slot reserved for user cards).
    * At a cap of 4 or more, background is capped at ``cap // 2`` slots when
      ``user_active`` is true (interactive work running or ready/queued). When
      no user card is active or waiting, background may borrow idle slots up to
      ``cap - 1`` so the pool is not left half idle during quiet alert storms
      while still keeping one slot free for the first incoming user turn.
    """
    if max_in_progress is None:
        return None
    try:
        cap = int(max_in_progress)
    except (TypeError, ValueError):
        return None
    if cap < MIN_CAP_FOR_RESERVATION:
        return None
    if cap >= MIN_CAP_FOR_HALF_SPLIT and user_active:
        return cap // HALF_SPLIT_DIVISOR
    return cap - 1


def _ready_rows(conn) -> list:
    return conn.execute(
        "SELECT id, priority, created_at, assignee FROM tasks "
        "WHERE status = 'ready' AND claim_lock IS NULL "
        "ORDER BY priority DESC, created_at ASC"
    ).fetchall()


def _cell(row: Any, key: str, index: int) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return row[index]


class ReservedSlot:
    """The ready loop's view of each class's share for one tick.

    Built after ``spawned = 0``; :meth:`holds_back` is asked for every row the
    loop is about to dispatch, :meth:`took` is told about every spawn, and
    :meth:`finish` runs after the loop. Any failure turns the reservation off
    for the tick rather than stopping dispatch.
    """

    def __init__(
        self,
        conn,
        max_in_progress: Optional[int],
        board: Optional[str],
        *,
        max_background_per_cluster: Optional[int] = None,
    ) -> None:
        self.conn = conn
        self.board = board
        self.max_in_progress = max_in_progress
        self.cap = class_cap(max_in_progress)
        self.bg_cap = background_cap(max_in_progress)
        self.user_active = True
        self.cluster_cap = (
            _positive_int(max_background_per_cluster) or MAX_BACKGROUND_PER_CLUSTER
            if max_background_per_cluster is not None
            else configured_max_background_per_cluster()
        )
        self.background_running = 0
        self.user_running = 0
        self.priorities: dict = {}
        self.assignees: dict[str, Optional[str]] = {}
        self.cluster_bg_running: dict[str, int] = {}
        if self.cap is None:
            return
        try:
            self.background_running, self.cluster_bg_running = _background_stats_host(
                conn, board
            )
            self.user_running = max(
                0, count_running_host(conn, board) - self.background_running
            )
            for row in _ready_rows(conn):
                tid = _cell(row, "id", 0)
                self.priorities[tid] = _cell(row, "priority", 1)
                try:
                    self.assignees[tid] = _cell(row, "assignee", 3)
                except (IndexError, KeyError, TypeError):
                    self.assignees[tid] = None
            user_waiting = any(is_user_priority(p) for p in self.priorities.values())
            self.user_active = (
                self.user_running > 0
                or user_waiting
                or _has_waiting_user_other_boards(board)
            )
            self.bg_cap = background_cap(max_in_progress, user_active=self.user_active)
        except Exception as exc:  # noqa: BLE001 — never break the dispatch tick
            logger.warning(
                "kanban priority: reading the class shares failed, no slot "
                "reserved this tick: %r", exc,
            )
            self.cap = None
            self.bg_cap = None

    def _priority(self, task_id: str) -> int:
        if task_id not in self.priorities:
            row = self.conn.execute(
                "SELECT priority FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.priorities[task_id] = int(row[0] or 0) if row else 0
        return int(self.priorities[task_id] or 0)

    def _assignee(self, task_id: str, row: Any) -> Optional[str]:
        if task_id in self.assignees:
            return self.assignees[task_id]
        try:
            assignee = row["assignee"]
        except (IndexError, KeyError, TypeError):
            db_row = self.conn.execute(
                "SELECT assignee FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assignee = db_row[0] if db_row else None
        self.assignees[task_id] = assignee
        return assignee

    def holds_back(self, row: Any, result: Any) -> bool:
        """True when ``row``'s class (or cluster background quota) is full."""
        if self.cap is None:
            return False
        try:
            task_id = _cell(row, "id", 0)
            user = is_user_priority(self._priority(task_id))
            if user:
                if self.user_running >= self.cap:
                    result.skipped_reserved.append(task_id)
                    return True
                return False
            bg_limit = self.bg_cap if self.bg_cap is not None else self.cap
            if self.background_running >= bg_limit:
                result.skipped_reserved.append(task_id)
                return True
            assignee = self._assignee(task_id, row)
            if (
                isinstance(assignee, str)
                and assignee.startswith(CLUSTER_ASSIGNEE_PREFIX)
                and self.cluster_bg_running.get(assignee, 0) >= self.cluster_cap
            ):
                cluster_skipped = getattr(result, "skipped_cluster_cap", None)
                if cluster_skipped is None:
                    cluster_skipped = []
                    setattr(result, "skipped_cluster_cap", cluster_skipped)
                cluster_skipped.append(task_id)
                return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("kanban priority: reservation check failed: %r", exc)
        return False

    def took(self, row: Any) -> None:
        """Count a spawn against its class's share and per-cluster background count."""
        if self.cap is None:
            return
        try:
            task_id = _cell(row, "id", 0)
            if is_user_priority(self._priority(task_id)):
                self.user_running += 1
            else:
                self.background_running += 1
                assignee = self._assignee(task_id, row)
                if isinstance(assignee, str) and assignee.startswith(CLUSTER_ASSIGNEE_PREFIX):
                    self.cluster_bg_running[assignee] = (
                        self.cluster_bg_running.get(assignee, 0) + 1
                    )
        except Exception:  # noqa: BLE001
            pass

    def finish(self, result: Any, *, dry_run: bool = False) -> None:
        note_waiting(
            self.conn, result, max_in_progress=self.max_in_progress,
            board=self.board, dry_run=dry_run, bg_cap=self.bg_cap,
        )


def reserved_slot(conn, max_in_progress: Optional[int], board: Optional[str]) -> ReservedSlot:
    return ReservedSlot(conn, max_in_progress, board)


def record_saturation(
    conn, result: Any, running: int, limit: int, board: Optional[str] = None,
) -> None:
    """Record what is holding the slots on ``result.saturation``.

    Called from ``_tick_spawn_budget`` when the cap is hit (before its early
    return, which otherwise records nothing) and by :func:`note_waiting` after
    a ready loop that left cards waiting. Never raises.
    """
    try:
        # The cards that hold slots: a coordinator only waiting on its own
        # children is discounted from ``running`` (kanban_scheduling part 4),
        # so it is left out here too, or the list would not add up to the
        # counts beside it.
        waiting = _waiting_ids(conn)
        cards = [
            {
                "id": _cell(row, "id", 0),
                "assignee": _cell(row, "assignee", 1),
                "priority": int(_cell(row, "priority", 2) or 0),
                "session_id": _cell(row, "session_id", 3),
                "started_at": _cell(row, "started_at", 4),
            }
            for row in conn.execute(
                "SELECT id, assignee, priority, session_id, started_at FROM tasks "
                "WHERE status = 'running' ORDER BY started_at ASC, id ASC"
            ).fetchall()
            if _cell(row, "id", 0) not in waiting
        ][:CARDS_SHOWN]
        background = count_running_background_host(conn, board)
        user_waiting = background_waiting = 0
        for row in _ready_rows(conn):
            if is_user_priority(_cell(row, "priority", 1)):
                user_waiting += 1
            else:
                background_waiting += 1
        result.saturation = {
            "running": int(running),
            "limit": int(limit),
            "background_running": background,
            "user_running": max(0, int(running) - background),
            "cards": cards,
            "user_waiting": user_waiting,
            "background_waiting": background_waiting,
            "reserved": 0,
            "reserved_user": 0,
            "reserved_background": 0,
        }
    except Exception as exc:  # noqa: BLE001 — never break the dispatch tick
        logger.warning("kanban priority: recording saturation failed: %r", exc)


def _skipped_ids(result: Any) -> set:
    """Ready rows the tick skipped for a reason other than a full slot."""
    skipped = set(getattr(result, "skipped_unassigned", ()) or ())
    skipped.update(getattr(result, "skipped_nonspawnable", ()) or ())
    skipped.update(entry[0] for entry in getattr(result, "skipped_per_profile_capped", ()) or ())
    skipped.update(entry[0] for entry in getattr(result, "respawn_guarded", ()) or ())
    return skipped


def _queued_owed(conn, task_id: str) -> bool:
    """One ``queued`` event per wait: none yet, or none since the last claim."""
    queued = conn.execute(
        "SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = ?",
        (task_id, QUEUED_KIND),
    ).fetchone()[0]
    if queued is None:
        return True
    claimed = conn.execute(
        "SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'claimed'",
        (task_id,),
    ).fetchone()[0]
    return claimed is not None and claimed > queued


def _filed_by_a_person(conn, task_id: str) -> bool:
    """Whether a card is a top-level card a person's turn filed, not a child.

    A child is a card with a dependency parent (``task_links``) or a creator
    card (the ``creator_task_id`` upstream records on the ``created`` event
    when a dispatcher worker files it). A child of a user card waits as part
    of a request that is already running, so its wait is not news for the
    person's thread. Fails toward silence.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM task_links WHERE child_id = ? LIMIT 1", (task_id,)
        ).fetchone():
            return False
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'created' "
            "ORDER BY id LIMIT 1",
            (task_id,),
        ).fetchone()
        if row and row[0]:
            payload = json.loads(row[0])
            if isinstance(payload, dict) and payload.get("creator_task_id"):
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


def note_waiting(
    conn,
    result: Any,
    *,
    max_in_progress: Optional[int],
    board: Optional[str] = None,
    dry_run: bool = False,
    bg_cap: Optional[int] = None,
) -> None:
    """After a tick: record saturation and tell waiting user cards they are queued.

    A user card counts as waiting when it is still ``ready`` and unclaimed, the
    tick did not skip it for a reason of its own (no assignee, not a profile,
    the per-profile cap, the respawn guard), and either every slot is busy or
    the only free one is held for background triage. Memory pressure can also
    leave cards behind with slots free; those are not told they are queued,
    because that is not what is holding them.

    ``result.ready_left`` counts only the rows left waiting for a slot, so a
    board whose remaining rows the tick skipped for their own reasons reads as
    having nothing left, not as stuck.
    """
    try:
        rows = _ready_rows(conn)
        skipped = _skipped_ids(result)
        waiting = [
            (_cell(row, "id", 0), _cell(row, "priority", 1))
            for row in rows
            if _cell(row, "id", 0) not in skipped
        ]
        result.ready_left = len(waiting)
        if max_in_progress is None:
            return
        user_waiting = [tid for tid, priority in waiting if is_user_priority(priority)]
        held = set(getattr(result, "skipped_reserved", ()) or ())
        held_cluster = set(getattr(result, "skipped_cluster_cap", ()) or ())
        held_user = [tid for tid in user_waiting if tid in held]
        reserved = len(held)
        cluster_capped = len(held_cluster)
        if not user_waiting and not reserved and not cluster_capped and result.saturation is None:
            return
        if result.saturation is None:
            running = count_running_host(conn, board)
            if running < int(max_in_progress) and not reserved and not cluster_capped:
                return
            record_saturation(conn, result, running, int(max_in_progress), board)
        if result.saturation is None:
            return
        result.saturation["reserved"] = reserved
        result.saturation["reserved_user"] = len(held_user)
        result.saturation["reserved_background"] = reserved - len(held_user)
        result.saturation["reserved_cluster_cap"] = cluster_capped
        if bg_cap is not None:
            result.saturation["background_cap"] = bg_cap
        if dry_run:
            return
        full = int(result.saturation["running"]) >= int(max_in_progress)
        candidates = user_waiting if full else held_user
        owed = [
            tid for tid in candidates
            if _filed_by_a_person(conn, tid) and _queued_owed(conn, tid)
        ]
        if not owed:
            return
        sat = result.saturation
        holders = [card.get("id") for card in sat.get("cards", ())]
        payload_base = {
            "note": QUEUED_TEXT,
            "running": sat["running"],
            "limit": sat["limit"],
            "background_running": sat["background_running"],
            HOLDERS_KEY: holders,
            "reserved_user": sat["reserved_user"],
            "reserved_background": sat["reserved_background"],
        }
        owed_ahead = [(tid, user_waiting.index(tid)) for tid in owed]
        kb = _kb()
        with kb.write_txn(conn):
            for tid, ahead in owed_ahead:
                kb._append_event(conn, tid, QUEUED_KIND, {**payload_base, "ahead": ahead})
        result.queued_noticed.extend(owed)
        holders_text = _holders_text(sat.get("cards", ()), time.time())
        held_back = _held_back_text(sat)
        for tid, ahead in owed_ahead:
            logger.info(
                QUEUED_LOG, tid, ahead, sat["running"], sat["limit"],
                sat.get("background_running", 0), sat.get("user_running", 0),
                holders_text, held_back,
            )
    except Exception as exc:  # noqa: BLE001 — never break the dispatch tick
        logger.warning("kanban priority: noting waiting cards failed: %r", exc)


# ---------------------------------------------------------------------------
# kanban_create's return value
# ---------------------------------------------------------------------------

def _configured_cap() -> Optional[int]:
    kbd = _kbd()
    return kbd.resolve_max_in_progress(kbd.configured_max_in_progress())


def queue_fields(
    conn, task_id: str, board: Optional[str] = None,
    cap_reader: Optional[Callable[[], Optional[int]]] = None,
    cluster_cap_reader: Optional[Callable[[], int]] = None,
) -> dict:
    """``{"queued": True, "queue": {...}}`` when the new card's class has no
    free slot now.

    The test is the slot count alone: the cap less every running card, and,
    at a cap of 2 or more, the card's class share (:func:`class_cap` for user
    cards, :func:`background_cap` and
    ``kanban.priority.max_background_per_cluster`` for background cards) less
    the cards of its class already running. Ready rows ahead of the card are not
    counted, because the dispatcher may hold them for the other class's slot or
    skip them for reasons of their own (no assignee, the per-profile cap), and
    a row it will not spawn is no wait. So ``queued`` never reports a wait that
    will not happen; a card filed behind other spawnable rows can still wait a
    tick unflagged, and the dispatcher's ``queued`` event covers that.

    Machine-readable only. The thread hears about the wait once, from the
    dispatcher's ``queued`` event, so this carries no text for the model to
    relay. Empty when the card has started, has no slot to wait for, or
    anything cannot be read, and in a dispatcher worker: the cap read here is
    the calling profile's, which is the dispatcher's only in the gateway's own
    turn (a worker's profile carries no ``kanban`` key).
    """
    if os.environ.get("HERMES_KANBAN_TASK"):
        return {}
    try:
        row = conn.execute(
            "SELECT status, priority, created_at, claim_lock, assignee FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None or _cell(row, "status", 0) != "ready" or _cell(row, "claim_lock", 3):
            return {}
        limit = (cap_reader or _configured_cap)()
        if limit is None:
            return {}
        limit = int(limit)
        running = count_running_host(conn, board)
        free = limit - running
        user = is_user_priority(_cell(row, "priority", 1))
        if user:
            cap = class_cap(limit)
            if cap is not None:
                background, _by_cluster = _background_stats_host(conn, board)
                free = min(free, cap - max(0, running - background))
        elif limit >= MIN_CAP_FOR_RESERVATION:
            background, by_cluster = _background_stats_host(conn, board)
            user_active = (
                max(0, running - background) > 0
                or _has_waiting_user_card(conn)
                or _has_waiting_user_other_boards(board)
            )
            cap = background_cap(limit, user_active=user_active)
            if cap is not None:
                free = min(free, cap - background)
            assignee = _cell(row, "assignee", 4)
            if isinstance(assignee, str) and assignee.startswith(CLUSTER_ASSIGNEE_PREFIX):
                raw_cluster_cap = (
                    cluster_cap_reader or configured_max_background_per_cluster
                )()
                cluster_cap = _positive_int(raw_cluster_cap) or MAX_BACKGROUND_PER_CLUSTER
                free = min(free, cluster_cap - by_cluster.get(assignee, 0))
        if free > 0:
            return {}
        return {"queued": True, "queue": {"running": running, "limit": limit}}
    except Exception as exc:  # noqa: BLE001 — never fail kanban_create
        logger.debug("kanban priority: queue snapshot failed: %r", exc)
        return {}


# ---------------------------------------------------------------------------
# The notifier's formatter
# ---------------------------------------------------------------------------


def queued_note(payload: object) -> str:
    """The line a ``queued`` event carries, or ``""``."""
    if not isinstance(payload, dict):
        return ""
    note = payload.get("note")
    return str(note).strip() if note else ""


def format_queued(ev: Any, n: Any) -> tuple:
    """``_EVENT_FORMATTERS["queued"]``: the queued line, waking nobody.

    Returns upstream's ``(msg, wake_handoff, review_detail)``. The message is
    the user-facing sentence and nothing else; ``kanban_progress_lines`` rolls
    it into the card's progress message, where the worker's first note joins
    it under the card's header.
    """
    note = queued_note(getattr(ev, "payload", None))
    if not note:
        return None, None, None
    return f"{QUEUED_MARKER} {note}", None, None


# ---------------------------------------------------------------------------
# The watcher's warning
# ---------------------------------------------------------------------------

_WATCH = {"ticks": 0, "last_warn": 0.0}


def _explained(res: Any) -> bool:
    """A board whose tick spawned nothing for a reason this module knows."""
    if getattr(res, "saturation", None) is not None:
        return True
    if getattr(res, "skipped_reserved", None) or getattr(res, "skipped_cluster_cap", None):
        return True
    return getattr(res, "ready_left", None) == 0


def saturation_of(results: Optional[list]) -> Optional[dict]:
    """The merged saturation of a tick in which every board is accounted for,
    or None when the tick is not saturation (one board idle for no known
    reason is enough: that is upstream's stuck case)."""
    boards = [res for _slug, res in (results or []) if res is not None]
    if not boards or not all(_explained(res) for res in boards):
        return None
    sats = [res.saturation for res in boards if getattr(res, "saturation", None)]
    if not sats:
        return None
    merged = dict(sats[0])
    merged["cards"] = [card for sat in sats for card in sat.get("cards", ())][:CARDS_SHOWN]
    for key in ("user_waiting", "background_waiting", "reserved", "reserved_user", "reserved_background", "reserved_cluster_cap"):
        merged[key] = sum(int(sat.get(key, 0) or 0) for sat in sats)
    bg_caps = [sat["background_cap"] for sat in sats if isinstance(sat.get("background_cap"), int)]
    if bg_caps:
        merged["background_cap"] = min(bg_caps)
    return merged


def _age(started_at: object, now: float) -> str:
    try:
        seconds = max(0, int(now) - int(started_at))
    except (TypeError, ValueError):
        return "?"
    if seconds >= SECONDS_PER_HOUR:
        return f"{seconds // SECONDS_PER_HOUR}h"
    if seconds >= SECONDS_PER_MINUTE:
        return f"{seconds // SECONDS_PER_MINUTE}m"
    return f"{seconds}s"


def _origin(card: dict) -> str:
    """A running card's label: ``user``, or the background producer's prefix.

    The priority decides the class. The stored session only names which
    background producer filed a background card, because a user card can carry
    whatever session a model passed to ``kanban_create``.
    """
    if is_user_priority(card.get("priority")):
        return "user"
    session = card.get("session_id")
    for prefix in BACKGROUND_SESSION_PREFIXES:
        if isinstance(session, str) and session.startswith(prefix):
            return prefix
    return "background"


def _holders_text(cards: Iterable[dict], now: float) -> str:
    """The running cards that hold the slots, one ``id @assignee age [origin]`` each."""
    return ", ".join(
        f"{card.get('id')} @{card.get('assignee') or UNKNOWN_ASSIGNEE} "
        f"{_age(card.get('started_at'), now)} [{_origin(card)}]"
        for card in cards
    ) or NO_HOLDERS_TEXT


def _held_back(sat: dict) -> tuple:
    """``(held_user, held_background)``: how many ready cards of each class a
    tick held back for the other class's reserved slot."""
    held_user = int(sat.get("reserved_user", 0) or 0)
    held_background = sat.get("reserved_background")
    if held_background is None:
        held_background = int(sat.get("reserved", 0) or 0) - held_user
    return held_user, int(held_background or 0)


def _held_back_text(sat: dict) -> str:
    """The clauses saying which class a free slot is held for, or ``""``.

    A free slot held for the other class is not saturation, so a line that
    shows a free slot says why it was not given out.
    """
    held_user, held_background = _held_back(sat)
    text = ""
    if held_background:
        limit = sat.get("limit")
        user_active = bool(sat.get("user_running") or sat.get("user_waiting"))
        bg_cap = sat.get("background_cap")
        if not isinstance(bg_cap, int):
            bg_cap = background_cap(limit, user_active=user_active)
        reserved_for_users = (
            int(limit) - bg_cap
            if isinstance(limit, int) and bg_cap is not None
            else 1
        )
        if reserved_for_users > 1:
            text += (
                f"; {held_background} background card(s) held back by the "
                "background slot cap"
            )
        else:
            text += (
                f"; {held_background} background card(s) held back because one slot "
                "is reserved for user cards"
            )
    if held_user:
        text += (
            f"; {held_user} user card(s) held back because one slot is reserved "
            "for background triage"
        )
    held_cluster = int(sat.get("reserved_cluster_cap") or 0)
    if held_cluster:
        text += (
            f"; {held_cluster} background card(s) held back by the "
            "per-cluster cap"
        )
    return text


def saturation_message(sat: dict, now: Optional[float] = None) -> str:
    """The warning text. Counts belong here, not in the user's thread."""
    now = time.time() if now is None else now
    cards = _holders_text(sat.get("cards", ()), now)
    running, limit = sat.get("running"), sat.get("limit")
    full = isinstance(running, int) and isinstance(limit, int) and running >= limit
    held_user, held_background = _held_back(sat)
    if full:
        state = "saturated"
    elif held_user and not held_background:
        state = "holding user cards"
    else:
        state = "holding background cards"
    return (
        f"kanban dispatcher {state}: {running}/{limit} "
        f"worker slots busy ({sat.get('background_running', 0)} background, "
        f"{sat.get('user_running', 0)} user: {cards}); "
        f"{sat.get('user_waiting', 0)} user card(s) and "
        f"{sat.get('background_waiting', 0)} background card(s) waiting"
    ) + _held_back_text(sat)


def saturation_tick(
    log: Any, results: Optional[list], ready_pending: bool, any_spawned: bool,
    window: int, now: Optional[float] = None,
) -> bool:
    """Classify one dispatcher tick; True when it was saturation, not a bad tick.

    The caller resets its stuck counter on True. The warning is logged once
    ``window`` saturated ticks have run back to back (upstream's own
    ``_HEALTH_WINDOW``, so a cap touched for a moment says nothing) and at most
    every :data:`WARN_INTERVAL_SECONDS`. Never raises; on any error the tick is
    left to upstream's stuck check.
    """
    try:
        sat = saturation_of(results) if ready_pending and not any_spawned else None
        if sat is None:
            _WATCH["ticks"] = 0
            return False
        _WATCH["ticks"] += 1
        now = time.time() if now is None else now
        if _WATCH["ticks"] >= window and now - _WATCH["last_warn"] >= WARN_INTERVAL_SECONDS:
            log.warning("%s", saturation_message(sat, now))
            _WATCH["last_warn"] = now
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("kanban priority: saturation check failed: %r", exc)
        return False
