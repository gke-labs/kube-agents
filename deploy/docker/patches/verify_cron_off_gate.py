"""Check the Hermes cron off-switch gate in the built tree, through ``tick`` itself.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_cron_off_gate.py``. It drives the real ``cron.scheduler.tick`` with
its I/O replaced (the due jobs, the advance, the pool and the ledger write),
so what it checks is the patched control flow:

- with the switch off and a list naming one of two due jobs, that job is
  recorded as skipped with reason ``yielded`` and not submitted, the other is
  submitted, and both were advanced first;
- with every due job yielded, nothing is submitted and the tick returns 0;
- without the switch, both run (the gate costs nothing when unused);
- with an unreadable list, both run.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


def main(root: Path) -> None:
    sys.path.insert(0, str(root))
    os.chdir(root)

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["HERMES_HOME"] = tmp
        import cron.scheduler as scheduler
        from tools import cron_off_gate

        calls = {"advanced": [], "submitted": [], "skipped": []}

        def due():
            return [{"id": "yields"}, {"id": "keeps"}]

        scheduler.get_due_jobs = due
        scheduler._sweep_stale_inflight_for_tick = lambda jobs: None
        scheduler._should_yield_tick_to_fresh_gateway = lambda: None
        scheduler._maybe_reap_dead_owners = lambda: None
        scheduler._maybe_run_worktree_maintenance = lambda: None
        scheduler._sweep_mcp_orphans = lambda: None
        scheduler._resolve_max_parallel_workers = lambda: 1
        scheduler._get_parallel_pool = lambda workers: None
        scheduler.advance_next_runs = lambda ids: calls["advanced"].append(list(ids))

        def submit(job, pool, fn):
            calls["submitted"].append(job["id"])
            return None

        scheduler._submit_with_guard = submit
        scheduler.record_skip = lambda job_id, **kw: calls["skipped"].append((job_id, kw.get("reason")))

        listing = Path(tmp) / "yield.json"
        problems = []

        def run(env, document=None):
            for key in ("advanced", "submitted", "skipped"):
                calls[key].clear()
            cron_off_gate._reset_for_tests()
            for key in (cron_off_gate.SWITCH_ENV, cron_off_gate.YIELD_FILE_ENV):
                os.environ.pop(key, None)
            os.environ.update(env)
            if document is not None:
                listing.write_text(document, encoding="utf-8")
            return scheduler.tick(verbose=False, sync=True)

        switch = {cron_off_gate.SWITCH_ENV: "off", cron_off_gate.YIELD_FILE_ENV: str(listing)}

        run(switch, json.dumps({"yield": ["yields"]}))
        if calls["advanced"] != [["yields", "keeps"]]:
            problems.append(f"both due jobs were not advanced first: {calls['advanced']!r}")
        if calls["submitted"] != ["keeps"]:
            problems.append(f"submitted {calls['submitted']!r}, want only 'keeps'")
        if calls["skipped"] != [("yields", "yielded")]:
            problems.append(f"recorded {calls['skipped']!r}, want ('yields', 'yielded')")

        if run(switch, json.dumps({"yield": ["yields", "keeps"]})) != 0 or calls["submitted"]:
            problems.append(f"with every job yielded, submitted {calls['submitted']!r}")

        run({}, None)
        if calls["submitted"] != ["yields", "keeps"] or calls["skipped"]:
            problems.append(f"without the switch, submitted {calls['submitted']!r}, recorded {calls['skipped']!r}")

        run(switch, "{not json")
        if calls["submitted"] != ["yields", "keeps"] or calls["skipped"]:
            problems.append(f"with an unreadable list, submitted {calls['submitted']!r}, recorded {calls['skipped']!r}")

    if problems:
        raise SystemExit("verify_cron_off_gate:\n" + "\n".join(problems))
    print("verify_cron_off_gate: ok (yielded job skipped and recorded after the advance, "
          "the rest submitted; unused or unreadable list runs everything)")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
