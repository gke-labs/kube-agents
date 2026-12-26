#!/usr/bin/env python3
"""Build gate for the spillover re-refusal.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_kanban_spillover_refile.py``. The applier only proves the anchors
matched. This checks the wiring and replays the #9579 shape through the real
patched ``kanban_create`` on a real board, inside a turn as
``turn_scoped`` runs one:

- the API server's executor call runs the turn under ``turn_scoped``;
- a card naming a saved board listing is refused by ``kanban_spillover_guard``;
- an unrelated card filed next is created and leaves the guard armed;
- the re-filed card that only restates the request is refused again, describes
  an ID's shape without naming one from the listing, names no tool the worker
  lacks, and writes no card;
- a task ID the board writes has the shape the guard looks for;
- the next re-file goes through (one re-refusal, no loop);
- in a new turn, a re-file that carries a task ID from the listing is created
  at once;
- a saved result with no task IDs arms nothing.

Before the patch, the restating re-file is created, and its worker blocks.

Usage::

    cd /opt/hermes && python3 verify_kanban_spillover_refile.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

FAILURES: list[str] = []


def check(label: str, condition: object, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
        return
    FAILURES.append(f"{label}{': ' + detail if detail else ''}")
    print(f"  FAIL {label}{': ' + detail if detail else ''}")


TMP = Path(tempfile.mkdtemp())
DB = TMP / "kanban.db"
os.environ["HERMES_KANBAN_DB"] = str(DB)
os.environ["HERMES_HOME"] = str(TMP / "home")
for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_KEY"):
    os.environ.pop(var, None)

from hermes_cli import kanban_db_connect as KC  # noqa: E402
import tools.kanban_spillover_refile as refile  # noqa: E402
import tools.kanban_tools as kt  # noqa: E402

conn = KC.connect(DB)
SPILL = TMP / "home" / "cache" / "spillover"
SPILL.mkdir(parents=True)
LISTING = SPILL / "call_7841672636220887002__thought__ZTI0ODMw.txt"
LISTING.write_text(json.dumps({"tasks": [
    {"id": "t_a74409ea", "title": "PR to fix OOMKilled eval-pr-reminder-workload", "status": "done"},
    {"id": "t_7e37b62d", "title": "List running GKE clusters", "status": "done"},
]}))
LOG = SPILL / "call_1__thought__log.txt"
LOG.write_text("2026-12-11T10:00:00Z ERROR upstream timed out\n" * 200)


def create(**args):
    return json.loads(kt._handle_create(args))


def cards():
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


print("wiring:")
check("the create handler resolved the imports",
      hasattr(kt, "_kanban_spill_note_refusal") and hasattr(kt, "_kanban_spill_refuse_refile"))
api = (Path(kt.__file__).resolve().parents[1] / "gateway" / "platforms" / "api_server.py").read_text()
check("the API server runs the turn under turn_scoped, its executor line left for the other patches",
      "_run = _kanban_spill_turn(_run)\n            return await loop.run_in_executor(None, _kanban_wake_carry(_kube_session_stop.carry(self, _run)))" in api)


TITLE = "Summarize recent done cards"


def green6_turn():
    before = cards()
    first = create(assignee="platform", title=TITLE,
                   body=f"Read the JSON file at `{LISTING}` and summarize the done cards.")
    check("the card naming the saved listing is refused by the spillover guard",
          "points at a saved tool result" in first.get("error", ""), str(first)[:200])
    other = create(assignee="platform", title="Check node pressure on prod-eu",
                   body="Look at kubelet pressure conditions on prod-eu nodes.")
    check("an unrelated card between them is created and leaves the guard armed", other.get("ok"), str(other)[:200])
    again = create(assignee="platform", title=TITLE,
                   body="The user wants a summary of the done cards on the board (up to 200 of them).")
    err = again.get("error", "")
    check("the re-file that only restates the request is refused again",
          "is the one just refused, filed again with none of the listing" in err, str(again)[:200])
    check("the re-refusal describes an ID's shape and names none from the listing",
          "eight hex digits" in err and "t_7e37b62d" not in err and "t_a74409ea" not in err, err)
    check("the re-refusal names no tool the worker lacks", "kanban_list" not in err, err)
    check("and no card was written for either refusal", cards() == before + 1, f"{before} -> {cards()}")
    through = create(assignee="platform", title=TITLE, body="Summarize the done cards.")
    check("the next re-file goes through (one re-refusal, no loop)", through.get("ok"), str(through)[:200])
    check("a task ID the board writes has the shape the guard looks for",
          bool(refile.TASK_ID.fullmatch(str(through.get("task_id", "")))), str(through.get("task_id")))


def copied_turn():
    create(assignee="platform", title=TITLE, body=f"Read {LISTING}")
    copied = create(assignee="platform", title=TITLE,
                    body="Done cards: t_7e37b62d List running GKE clusters; t_a74409ea PR to fix OOMKilled.")
    check("in a new turn, a re-file carrying the listing's task IDs is created at once",
          copied.get("ok"), str(copied)[:200])


def log_turn():
    create(assignee="platform", title="Look into the error", body=f"Read {LOG}")
    plain = create(assignee="platform", title="Look into the error", body="The upstream timed out at 10:00Z.")
    check("a saved result with no task IDs arms nothing", plain.get("ok"), str(plain)[:200])


print("the #9579 replay:")
refile.turn_scoped(green6_turn)()
refile.turn_scoped(copied_turn)()
refile.turn_scoped(log_turn)()

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s):")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("all checks passed")
