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
``running``) card for the same ``(session_id, LOWER(assignee), title)``. When
one exists, it returns a machine-readable JSON response pointing to the existing
card (``ok=True``, ``deduplicated=True``) instead of inserting a duplicate.
Any read error fails open to upstream's create path.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

ACTIVE_CARD_STATUSES = ("todo", "ready", "running")
_STATUS_PLACEHOLDERS = ", ".join("?" for _ in ACTIVE_CARD_STATUSES)
DUPLICATE_LOOKUP_SQL = (
    "SELECT id, status FROM tasks "
    "WHERE session_id = ? AND LOWER(assignee) = ? AND title = ? "
    f"AND status IN ({_STATUS_PLACEHOLDERS}) "
    "ORDER BY created_at DESC LIMIT 1"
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


def duplicate_active_card_response(
    conn: Any,
    session_id: object,
    assignee: object,
    title: object,
) -> Optional[str]:
    """Return a JSON response for an existing active card, or ``None``.

    Matches on exact ``session_id`` and ``title`` plus case-insensitive
    ``assignee`` (matching ``kb.create_task`` profile normalization). Returns
    ``None`` when any key is empty, no active card matches, or the query fails.
    """
    try:
        sid = str(session_id).strip() if session_id is not None else ""
        who = str(assignee).strip().lower() if assignee is not None else ""
        ttl = str(title).strip() if title is not None else ""
        if not sid or not who or not ttl:
            return None
        lookup_title = _normalize_stored_title(ttl)
        row = conn.execute(
            DUPLICATE_LOOKUP_SQL,
            (sid, who, lookup_title, *ACTIVE_CARD_STATUSES),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 — never fail kanban_create
        logger.debug("kanban create dedup lookup failed: %r", exc)
        return None
    if not row:
        return None
    existing_id = row[0]
    existing_status = row[1]
    logger.info(
        "kanban create dedup: returning existing active card %s (%s) for session=%s assignee=%s",
        existing_id,
        existing_status,
        sid,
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
