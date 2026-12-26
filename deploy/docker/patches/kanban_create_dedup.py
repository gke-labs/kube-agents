"""Deduplicate active kanban_create calls within a session.

Installed into the image at ``/opt/hermes/tools/kanban_create_dedup.py`` and
wired into ``tools/kanban_tools.py`` by
``deploy/docker/patches/apply_kanban_create_dedup.py``.

Why
---
When a model gets stuck in a tool-call loop during a single turn (for example,
calling ``kanban_create`` repeatedly for the same cluster query), upstream
creates a new card on every call and saturates the dispatcher's worker slots
with identical work.

What
----
Before ``kb.create_task`` writes a new row, :func:`duplicate_active_card_response`
checks whether the board already has an active (``todo``, ``ready``, or
``running``) card for the same ``(session_id, creator_task_id, LOWER(assignee), title)``.
When ``creator_task_id`` is absent (a direct chat-session create), it only
matches other cards whose ``created`` event also carries no ``creator_task_id``,
so two different creator cards in one chat thread never merge each other's
child tasks and never skip ``_kanban_record_worker_child``. Calls that set
``parents`` (such as a ``parents=[T]`` follow-up permitted by
``kanban_self_copy``) or ``idempotency_key`` skip deduplication and defer to
``kb.create_task``. When a duplicate active card exists, the helper returns a
machine-readable JSON response pointing to the existing card (``ok=True``,
``deduplicated=True``) instead of inserting a duplicate. Any read error fails
open to upstream's create path.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

ACTIVE_CARD_STATUSES = ("todo", "ready", "running")
_STATUS_PLACEHOLDERS = ", ".join("?" for _ in ACTIVE_CARD_STATUSES)
CREATED_EVENT_KIND = "created"
CREATOR_TASK_FIELD = "creator_task_id"
DUPLICATE_LOOKUP_SQL = (
    "SELECT t.id, t.status FROM tasks t "
    "WHERE t.session_id = ? AND LOWER(t.assignee) = ? AND t.title = ? "
    f"AND t.status IN ({_STATUS_PLACEHOLDERS}) "
    "AND COALESCE("
    "    (SELECT json_extract(e.payload, ?) FROM task_events e "
    "     WHERE e.task_id = t.id AND e.kind = ? "
    "     ORDER BY e.id DESC LIMIT 1), "
    "    ''"
    ") = ? "
    "ORDER BY t.created_at DESC LIMIT 1"
)


def _normalize_stored_title(title: str) -> str:
    """Match ``hermes_cli/kanban_db.py::create_task`` when store-time redaction is active."""
    try:
        from agent.credential_redaction import redact_store_text
    except Exception:  # noqa: BLE001 — fall back when redaction module is absent
        return title
    try:
        redacted = redact_store_text(title)
        return str(redacted).strip() if redacted is not None else title
    except Exception:  # noqa: BLE001 — never fail dedup on redactor error
        return title


def _has_parents(parents: object) -> bool:
    """Return True when ``parents`` names one or more parent task IDs."""
    if parents is None:
        return False
    if isinstance(parents, str):
        return bool(parents.strip())
    if isinstance(parents, (list, tuple, set, frozenset)):
        return any(str(item).strip() for item in parents if item is not None)
    return bool(parents)


def duplicate_active_card_response(
    conn: Any,
    session_id: object,
    assignee: object,
    title: object,
    *,
    creator_task_id: object = None,
    parents: object = None,
    idempotency_key: object = None,
) -> Optional[str]:
    """Return a JSON response for an existing active card, or ``None``.

    Matches on exact ``session_id``, ``creator_task_id`` (read from the
    card's ``created`` event; empty string when unset so direct chat-session
    creates never collide with worker-created cards), and store-normalized
    ``title``, plus case-insensitive ``assignee`` (matching ``kb.create_task``
    profile normalization). Skips deduplication when ``parents`` or
    ``idempotency_key`` is set so ``parents=[T]`` follow-ups and explicit
    idempotency keys always reach ``kb.create_task``. Returns ``None`` when
    any required key is empty, no active card matches, or the query fails.
    """
    try:
        if _has_parents(parents):
            return None
        if idempotency_key is not None and str(idempotency_key).strip():
            return None
        sid = str(session_id).strip() if session_id is not None else ""
        who = str(assignee).strip().lower() if assignee is not None else ""
        ttl = str(title).strip() if title is not None else ""
        creator = str(creator_task_id).strip() if creator_task_id is not None else ""
        if not sid or not who or not ttl:
            return None
        lookup_title = _normalize_stored_title(ttl)
        row = conn.execute(
            DUPLICATE_LOOKUP_SQL,
            (
                sid,
                who,
                lookup_title,
                *ACTIVE_CARD_STATUSES,
                f"$.{CREATOR_TASK_FIELD}",
                CREATED_EVENT_KIND,
                creator,
            ),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 — never fail kanban_create
        logger.debug("kanban create dedup lookup failed: %r", exc)
        return None
    if not row:
        return None
    existing_id = row[0]
    existing_status = row[1]
    logger.info(
        "kanban create dedup: returning existing active card %s (%s) for session=%s creator=%s assignee=%s",
        existing_id,
        existing_status,
        sid,
        creator or "-",
        who,
    )
    return json.dumps(
        {
            "ok": True,
            "task_id": existing_id,
            "status": existing_status,
            "deduplicated": True,
        }
    )
