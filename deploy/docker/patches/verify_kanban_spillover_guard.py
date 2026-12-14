#!/usr/bin/env python3
"""Build gate for the saved-tool-result card refusal.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_kanban_spillover_guard.py``. The applier only proves the anchor
matched. This checks the guard against upstream and replays the #9314 shape
through the real patched ``kanban_create`` on a real board:

- the guard's fallback literals equal upstream's ``SPILLOVER_SUBDIR`` and
  ``PERSISTED_OUTPUT_TAG``, and a real oversized result persisted by
  upstream names a path the guard matches;
- a card whose body says to read the front door's spillover file is
  refused, says to put the facts in the card (from the file, or from a
  narrower query for a caller with no file tools), and writes no card;
- so is one whose body carries a ``<persisted-output>`` block, one whose
  title names a worker profile's spillover path, and one filed by a worker;
- a card with the saved result's content copied in, or no path at all, is
  created.

Before the patch the first call creates the card that sent the worker after
a file it couldn't see.

Usage::

    cd /opt/hermes && python3 verify_kanban_spillover_guard.py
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

from hermes_cli import kanban_db as K  # noqa: E402
from hermes_cli import kanban_db_connect as KC  # noqa: E402
import tools.kanban_spillover_guard as guard  # noqa: E402
import tools.kanban_tools as kt  # noqa: E402
import tools.tool_result_storage as storage  # noqa: E402

conn = KC.connect(DB)
FRONT_DOOR_PATH = "/opt/data/cache/spillover/call_7841672636220887002__thought__ZTI0ODMwYTct.txt"
WORKER_PATH = "/opt/data/profiles/platform/cache/spillover/call_43068830851772.txt"


def create(**args):
    return json.loads(kt._handle_create(args))


def cards():
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


print("wiring:")
check("the create handler resolved the import", hasattr(kt, "_kanban_refuse_spillover_reference"))

print("upstream's markers:")
check("the fallback directory is upstream's SPILLOVER_SUBDIR",
      guard.FALLBACK_SPILLOVER_SUBDIR == storage.SPILLOVER_SUBDIR,
      f"{guard.FALLBACK_SPILLOVER_SUBDIR!r} != {storage.SPILLOVER_SUBDIR!r}")
check("the fallback storage directory is upstream's STORAGE_DIR",
      guard.FALLBACK_STORAGE_DIR == storage.STORAGE_DIR,
      f"{guard.FALLBACK_STORAGE_DIR!r} != {storage.STORAGE_DIR!r}")
check("the fallback tag is upstream's PERSISTED_OUTPUT_TAG",
      guard.FALLBACK_PERSISTED_OUTPUT_TAG == storage.PERSISTED_OUTPUT_TAG,
      f"{guard.FALLBACK_PERSISTED_OUTPUT_TAG!r} != {storage.PERSISTED_OUTPUT_TAG!r}")
persisted = storage.maybe_persist_tool_result("x" * 200_000, "kanban_list", "call_verify", threshold=1000)
saved = storage.extract_persisted_path(persisted) or ""
check("upstream persisted an oversized result and named its path", bool(saved), persisted[:200])
check("and the guard matches that path", guard.refuse_spillover_reference("t", f"Read {saved}") is not None, saved)

print("the #9314 replay:")
before = cards()
refused = create(assignee="platform", title="Find triage task ID for eval-drift-client-side-replicas",
                 body=f"Read the JSON file at `{FRONT_DOOR_PATH}` and find the triage card.")
err = refused.get("error", "")
check("the front door's card naming its spillover file is refused", not refused.get("ok") and err, str(refused))
check("the refusal says to put the facts in the card, with a way for a caller with no file tools",
      "Put the facts the worker needs into the card's body" in err and "re-run the call narrower" in err, err)
check("and no card was written", cards() == before, f"{before} -> {cards()}")

REFUSED = "kanban_create refused: the card's"
block = create(assignee="platform", title="Summarize the board", body=persisted)
check("a body carrying a whole persisted-output notice is refused by this guard",
      REFUSED in block.get("error", ""), str(block)[:200])
cut = create(assignee="platform", title="Summarize the board",
             body=storage.PERSISTED_OUTPUT_TAG + "\nPreview of the board: t_1a2b3c4d done")
check("a notice whose path line was cut is refused with the take-the-block-out advice",
      "Take the block out" in cut.get("error", ""), str(cut)[:200])
titled = create(assignee="platform", title=f"Read {WORKER_PATH}")
check("a title naming a worker profile's spillover path is refused by this guard",
      REFUSED in titled.get("error", "") and "title" in titled.get("error", ""), str(titled)[:200])

parent = create(assignee="platform", title="Triage the drift")
K.claim_task(conn, parent["task_id"])
os.environ["HERMES_KANBAN_TASK"] = parent["task_id"]
from_worker = create(assignee="cluster-a", title="Check replicas", body=f"See {WORKER_PATH}")
check("a worker's card naming its own spillover file is refused too (the guard doesn't look at the caller)",
      REFUSED in from_worker.get("error", ""), str(from_worker)[:200])
os.environ.pop("HERMES_KANBAN_TASK", None)

copied = create(assignee="platform", title="Find the triage card",
                body="The board lists t_1a2b3c4d (drift triage, done) and t_5e6f7a8b (todo).")
check("a card with the saved result's content copied in is created", copied.get("ok"), str(copied))
plain = create(assignee="platform", title="Check the cache settings", body="Look at the agent's cache config.")
check("a card that mentions a cache but no saved result is created", plain.get("ok"), str(plain))

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s):")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("all checks passed")
