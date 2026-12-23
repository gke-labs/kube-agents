#!/usr/bin/env python3
"""upgrade_readiness_brief_queue.py - the findings queue as the weekly brief
reads it, read before the brief's model turn starts.

``upgrade-readiness-weekly-brief`` is a model turn over names a tenant can
write: budget, webhook and workload names reach it in the review's summary and
in the queue's rows. Its roster entry therefore gives it the terminal tool and
no MCP server (``enabled_toolsets`` carries ``no_mcp``), so the turn holds no
``platform_control`` tool, and nothing it reads can make it register, verify
or decide a finding. The queue reads step 2 of its SOP needs are made here
instead: the scheduler runs this script before the turn (the entry's
``script``) and puts its stdout above the prompt.

- ``open``: ``GET /v1/findings/ranked``, the open backlog, worst first.
- ``snoozed`` and ``dismissed``: ``GET /v1/findings`` by state, one page each
  across every project, narrowed by the queue to the review's family of checks
  (``check_prefix=upgrade-``), at the queue's page limit; no project list is
  needed, so a project whose rows are all decided, or one the summary spells by
  number, is counted all the same.
- ``cut``: each page that came back full, so its count is a floor, and
  ``unread``: each one the script could not read.

Each list keeps only the rows of the review's family (``in_check_family``, as
the queue's claim names it). An undecided critical row carries what a Decide-now line names, since the brief
may compose that line from the queue alone; every other row carries its state alone, which
keeps the prompt small on a large fleet. A backlog that cannot be read prints
``error`` alone and exits 0: the turn still runs, and its SOP has it say the
queue was not read. A decided page that cannot be read costs only its count.

Where it reads from: run where the credential broker is (``CREDENTIAL_PROXY_URL``
set, a profile pod's built-in schedule run, #10246), it reads through the
broker's findings read routes (``credential_proxy_client.findings_read``), which
decide the read by the run's profile, its report credential and its built-in
trigger's stream (``CREDENTIAL_PROXY_FINDINGS_READ_PAIRS``); a refused read is
the ``error`` above, never an empty backlog. Run without one (the Hermes job's
pre-run, on the platform agent), it reads the Session KV server as before. It
imports the review module only on that path, so a profile worker's image ships
this script with ``findings_queue`` and the broker client alone.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import credential_proxy_client as broker  # noqa: E402
import findings_queue  # noqa: E402

# The review's family of checks (upgrade_readiness_review.CHECK_PREFIX, which a
# test holds this equal to): kept here so the script needn't import the review.
CHECK_PREFIX = "upgrade-"
# The queue's read routes, as the Session KV server and the broker both serve
# them (a test holds the broker client's names equal to these).
FINDINGS_PATH = "/v1/findings"
RANKED_PATH = FINDINGS_PATH + "/ranked"
# Every way a read can fail: the Session KV server's (OSError, ValueError) and
# the broker's (a refusal, a broken connection, no caller token). ImportError
# covers a pod with neither the broker nor the review module to reach Session
# KV through.
READ_ERRORS = (OSError, ValueError, ImportError, broker.FindingsReadRefused, broker.BrokerDisconnected, broker.TokenUnavailable)
# A failed read's text reaches the turn's prompt, so it's cut as the review cuts
# the queue's refusal body (upgrade_readiness_review.KV_ERROR_EXCERPT_CHARS,
# which a test holds this equal to): a broker refusal can relay one.
ERROR_EXCERPT_CHARS = 300


def read_error(exc: BaseException) -> str:
    return str(exc)[:ERROR_EXCERPT_CHARS]
DECIDED_STATES = ("snoozed", "dismissed")
PAGE_LIMIT = findings_queue.MAX_LIST_LIMIT
DETAILED_SEVERITY = "critical"
UNDECIDED_STATES = ("queued", "surfaced")
DETAIL_FIELDS = ("id", "state", "severity", "check", "project", "cluster", "namespace", "object", "title")
STATE_FIELDS = ("id", "state", "severity", "check", "project", "cluster", "snoozed_until")
RECOMMENDATION_KEY = "recommendation"
ACTION_KEY = "action"
ERROR_PREFIX = "the findings queue could not be read: "


def read(route: str, query: dict[str, str] | None = None) -> dict:
    """One read of the queue: through the broker when the pod has one, else the
    Session KV server (the Hermes job's pre-run on the platform agent)."""
    endpoint = (os.environ.get(broker.BROKER_URL_ENV) or "").strip()
    if endpoint:
        return broker.findings_read(endpoint, route, query)
    import upgrade_readiness_review as review  # the Hermes path only

    return review.kv_request(route + ("?" + urllib.parse.urlencode(query) if query else ""))


def page_rows(answer: dict) -> list:
    rows = answer.get("findings")
    if not isinstance(rows, list):
        raise ValueError("the queue answered without a findings list")
    return rows


def brief_row(row: dict, detailed: bool) -> dict:
    fields = DETAIL_FIELDS if detailed else STATE_FIELDS
    kept = {key: row[key] for key in fields if row.get(key) not in (None, "")}
    recommendation = row.get(RECOMMENDATION_KEY)
    if detailed and isinstance(recommendation, dict) and recommendation.get(ACTION_KEY):
        kept[ACTION_KEY] = recommendation[ACTION_KEY]
    return kept


def upgrade_rows(rows: list, open_backlog: bool) -> list[dict]:
    return [
        brief_row(row, open_backlog and row.get("severity") == DETAILED_SEVERITY and row.get("state") in UNDECIDED_STATES)
        for row in rows
        if isinstance(row, dict) and findings_queue.in_check_family(str(row.get("check") or ""), CHECK_PREFIX)
    ]


def queue_view() -> dict:
    open_rows = upgrade_rows(page_rows(read(RANKED_PATH)), open_backlog=True)
    decided: dict[str, list[dict]] = {state: [] for state in DECIDED_STATES}
    cut, unread = [], []
    for page in ({"state": state} for state in DECIDED_STATES):
        try:
            rows = page_rows(read(FINDINGS_PATH, {**page, "check_prefix": CHECK_PREFIX, "limit": str(PAGE_LIMIT)}))
        except READ_ERRORS as exc:
            # The backlog already read still says which rows nobody has decided;
            # only this page's count is lost.
            unread.append({**page, "error": read_error(exc)})
            continue
        if len(rows) >= PAGE_LIMIT:
            cut.append(page)
        decided[page["state"]] += upgrade_rows(rows, open_backlog=False)
    return {"open": open_rows, **decided, "cut": cut, "unread": unread}


def main() -> int:
    try:
        view = queue_view()
    except READ_ERRORS as exc:
        view = {"error": f"{ERROR_PREFIX}{read_error(exc)}"}
    print(json.dumps(view))
    return 0


if __name__ == "__main__":
    sys.exit(main())
