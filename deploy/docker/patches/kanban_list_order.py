"""The order of a ``kanban_list`` page.

Installed into the image at ``/opt/hermes/tools/kanban_list_order.py`` and wired
into the ``kanban_list`` handler in ``tools/kanban_tools.py`` by
``apply_kanban_list_order.py`` (``deploy/docker/Dockerfile``).

Why. Upstream ``kanban_list`` always lists by priority, then oldest first
(``hermes_cli.kanban_db.list_tasks`` with no ``order_by``), at most 200 rows
and with no offset. Once a filter matches more than 200 cards, the newest of
them are on no page, so the front door asked "which cards finished most
recently?" answered from the oldest done cards (gke-labs/kube-agents#9369).

What. ``kanban_list`` takes an optional ``order``:

- ``priority`` (also the default, and what an absent ``order`` means): upstream's
  order, unchanged.
- ``newest``: newest filed first, upstream's own ``created-desc`` sort.
- ``recently-finished``: most recently completed first. Upstream has no such
  sort, so this module adds one to ``kanban_db.VALID_SORT_ORDERS`` under
  ``completed-desc`` (cards with no ``completed_at`` last), and ``list_tasks``
  applies it like any of its own. The filters and the limit are untouched.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

PRIORITY = "priority"
NEWEST = "newest"
RECENTLY_FINISHED = "recently-finished"
COMPLETED_DESC = "completed-desc"
COMPLETED_DESC_SQL = "completed_at DESC NULLS LAST, id DESC"

# Each order the tool offers, and the list_tasks order_by it maps to (None:
# list_tasks' own default, priority then oldest first).
ORDERS: Dict[str, Optional[str]] = {
    PRIORITY: None,
    NEWEST: "created-desc",
    RECENTLY_FINISHED: COMPLETED_DESC,
}


def order_by(kb: Any, order: Any) -> Optional[str]:
    """The ``list_tasks`` ``order_by`` for a ``kanban_list`` ``order``; ValueError if unknown."""
    if order is None:
        return None
    key = str(order).strip().lower()
    if key not in ORDERS:
        raise ValueError(f"order must be one of {sorted(ORDERS)}")
    # Registered on use, not at import, so the sort exists before list_tasks
    # validates it whichever module loaded first; setdefault keeps upstream's
    # own entry should it ever ship one under the same key.
    kb.VALID_SORT_ORDERS.setdefault(COMPLETED_DESC, COMPLETED_DESC_SQL)
    return ORDERS[key]
