"""The board total behind a ``kanban_list`` page.

Installed into the image at ``/opt/hermes/tools/kanban_list_total.py`` and wired
into the ``kanban_list`` handler in ``tools/kanban_tools.py`` by
``apply_kanban_list_total.py`` (``deploy/docker/Dockerfile``).

Why. Upstream ``kanban_list`` returns at most 200 rows (default 50) and its
``count`` is the length of the page, not of the board. It has no offset, so
past 200 matching cards no call can read the rest, and a page is easily over
the 100,000-character limit at which Hermes saves a tool result to a file and
hands back a notice instead. The front door has no file tools to read that file
(``agents/chat/config.yaml`` disables them), so asked "how many cards are
done?" it re-asked with smaller limits and reported the size of a page as the
board's count (gke-labs/kube-agents#9361).

What. Every ``kanban_list`` reply gains ``total``, the number of cards matching
the same filters, and, when no ``status`` filter is set, ``by_status``, those
cards counted per status. Both are counted here with exactly the WHERE clause
``hermes_cli.kanban_db.list_tasks`` builds for the handler's filters (the
canonical assignee, ``status``, ``tenant``, and archived cards left out unless
asked for or filtered on), on the handler's own connection, so ``total`` is the
length the same listing would have with no limit. A count needs no rows, so
``kanban_list(limit=1)`` answers "how many" with a reply far under the spill
limit. Not ``kanban_db.board_stats``: it ignores the filters.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

ARCHIVED = "archived"
FIELD_TOTAL = "total"
FIELD_BY_STATUS = "by_status"


def _where(kb: Any, assignee: Optional[str], status: Optional[str], tenant: Optional[str],
           include_archived: bool) -> Tuple[str, List[Any]]:
    """``list_tasks``' filter, for the columns ``kanban_list`` passes it."""
    clause = "WHERE 1=1"
    params: List[Any] = []
    for column, value in (("assignee", kb._canonical_assignee(assignee)), ("status", status),
                          ("tenant", tenant)):
        if value is not None:
            clause += f" AND {column} = ?"
            params.append(value)
    if not include_archived and status != ARCHIVED:
        clause += f" AND status != '{ARCHIVED}'"
    return clause, params


def list_totals(kb: Any, conn: Any, *, assignee: Optional[str] = None, status: Optional[str] = None,
                tenant: Optional[str] = None, include_archived: bool = False) -> Dict[str, Any]:
    """``total`` for the listing these filters make, and ``by_status`` when no status is set."""
    clause, params = _where(kb, assignee, status, tenant, include_archived)
    fields: Dict[str, Any] = {
        FIELD_TOTAL: int(conn.execute(f"SELECT COUNT(*) FROM tasks {clause}", params).fetchone()[0])}
    if status is None:
        rows = conn.execute(f"SELECT status, COUNT(*) FROM tasks {clause} GROUP BY status", params).fetchall()
        fields[FIELD_BY_STATUS] = {str(row[0]): int(row[1]) for row in sorted(rows, key=lambda r: str(r[0]))}
    return fields
