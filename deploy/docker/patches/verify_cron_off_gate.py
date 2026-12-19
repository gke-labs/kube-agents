"""Check the Hermes cron off-switch gate in the built tree, against a real job store.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_cron_off_gate.py``. It drives the real ``cron.scheduler.tick`` and
``cron.jobs`` due scan over a store in a temporary Hermes home, replacing only
the worker pool (nothing is run) and the ledger write (recorded), across two
ticks, so it sees what a second scan does with what the first left behind:

- a due job the list yields is never submitted, is recorded as ``yielded``
  once (not once per tick), keeps no ``pending_slot`` and is moved to a future
  slot; a job the list doesn't name is submitted;
- ``claim_job_for_fire`` refuses the yielded job, manual run or not;
- a job our mark turned off that a readable list no longer marks is turned
  back on, its mark dropped and its next run in the future, unless it was off
  before the mark; with an unreadable list it stays off;
- a profile's ids (version 2) yield in that profile's store alone: with
  ``HERMES_HOME`` at the profile, as a profile tick runs, the job is skipped,
  kept off by its profile's mark and refused at the claim; the same id in the
  front door's store runs and is claimed; ``use_cron_store`` onto the
  profile's store refuses it from the front door's process, so the store, not
  the process, decides;
- without the switch the yielded job runs.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

MARK = {"enabled": False, "disabled_by": "kube-agents-hermes-cron"}


def main(root: Path) -> None:
    sys.path.insert(0, str(root))
    os.chdir(root)
    problems: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["HERMES_HOME"] = tmp
        import cron.jobs as jobs
        import cron.scheduler as scheduler
        from tools import cron_off_gate

        submitted: list[str] = []
        skipped: list[tuple[str, str]] = []
        scheduler._should_yield_tick_to_fresh_gateway = lambda: None
        scheduler._maybe_reap_dead_owners = lambda: None
        scheduler._maybe_run_worktree_maintenance = lambda: None
        scheduler._sweep_mcp_orphans = lambda: None
        scheduler._resolve_max_parallel_workers = lambda: 1
        scheduler._get_parallel_pool = lambda workers: None
        scheduler._submit_with_guard = lambda job, pool, fn: submitted.append(job["id"])
        jobs._cron_off_gate_record_skip = lambda job_id, **kw: skipped.append((job_id, kw.get("reason")))

        def make(name: str, **fields) -> str:
            job_id = jobs.create_job(prompt="verify", schedule="every 5m", name=name)["id"]
            store = jobs.load_jobs()
            for record in store:
                if record["id"] == job_id:
                    record["next_run_at"] = (jobs._hermes_now() - timedelta(minutes=1)).isoformat()
                    record.update(fields)
            jobs.save_jobs(store)
            return job_id

        def record(job_id: str) -> dict:
            return next(j for j in jobs.load_jobs() if j["id"] == job_id)

        listing = Path(tmp) / "yield.json"

        def switch(document) -> None:
            cron_off_gate._reset_for_tests()
            os.environ[cron_off_gate.SWITCH_ENV] = "off"
            os.environ[cron_off_gate.YIELD_FILE_ENV] = str(listing)
            listing.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")

        yields, keeps = make("yields"), make("keeps")
        switch({"yield": [yields]})
        scheduler.tick(verbose=False, sync=True)
        scheduler.tick(verbose=False, sync=True)
        if yields in submitted:
            problems.append("the yielded job was submitted")
        if keeps not in submitted:
            problems.append("the job the list doesn't name was not submitted")
        if skipped != [(yields, "yielded")]:
            problems.append(f"recorded {skipped!r} over two ticks, want one ('{yields}', 'yielded')")
        after = record(yields)
        if after.get("pending_slot") is not None:
            problems.append(f"the yielded job kept a pending_slot: {after.get('pending_slot')!r}")
        if jobs._ensure_aware(jobs.datetime.fromisoformat(after["next_run_at"])) <= jobs._hermes_now():
            problems.append(f"the yielded job's next run {after['next_run_at']} is not in the future")
        if jobs.claim_job_for_fire(yields, manual=True) or jobs.claim_job_for_fire(yields, force=True):
            problems.append("claim_job_for_fire did not refuse the yielded job")

        unmarked = make("unmarked", **MARK)
        switch({"yield": [yields]})
        scheduler.tick(verbose=False, sync=True)
        back = record(unmarked)
        if back.get("enabled") is not True or "disabled_by" in back:
            problems.append(f"a job no longer marked was not turned back on: {back!r}")
        elif jobs._ensure_aware(jobs.datetime.fromisoformat(back["next_run_at"])) <= jobs._hermes_now():
            problems.append("a job turned back on kept a past next run")

        was_off = make("was-off", **MARK, enabled_before_yield_mark=False)
        switch({"yield": [yields]})
        scheduler.tick(verbose=False, sync=True)
        if record(was_off).get("enabled") is not False or "disabled_by" in record(was_off):
            problems.append(f"lifting the mark from a job that was off before it turned it on: {record(was_off)!r}")

        held = make("held", **MARK)
        switch("{not json")
        scheduler.tick(verbose=False, sync=True)
        if record(held).get("enabled") is not False:
            problems.append("an unreadable list turned a marked job back on")

        # Version 2: a person's job, migrated from profile alice, yields in
        # alice's store only. The same id in the front door's store runs.
        front_home = Path(tmp)
        alice_home = front_home / "profiles" / "alice"
        (alice_home / "cron").mkdir(parents=True)
        shared = make("shared")
        os.environ["HERMES_HOME"] = str(alice_home)
        try:
            in_alice = make("shared", **MARK)
            store = jobs.load_jobs()
            for job in store:
                if job["id"] == in_alice:
                    # Marked but on, as a run-now leaves it: only the profile's
                    # mark can put it back off at the tick.
                    job["id"], job["enabled"] = shared, True
            jobs.save_jobs(store)
            if not (alice_home / "cron" / "jobs.json").is_file():
                problems.append("the profile's job was not written to the profile's store")
            switch({"version": 2, "profiles": {"alice": {"yield": [shared], "mark": [shared]}}})
            submitted.clear()
            skipped.clear()
            scheduler.tick(verbose=False, sync=True)
            if shared in submitted:
                problems.append("a job its profile yields was submitted in that profile's store")
            if skipped != [(shared, "yielded")]:
                problems.append(f"the profile's store recorded {skipped!r}, want one ('{shared}', 'yielded')")
            if record(shared).get("enabled") is not False or record(shared).get("disabled_by") != MARK["disabled_by"]:
                problems.append(f"a job its profile marks lost its mark in that profile's store: {record(shared)!r}")
            # Enabled again, so only the gate can refuse the claim.
            store = jobs.load_jobs()
            for job in store:
                if job["id"] == shared:
                    job["enabled"] = True
            jobs.save_jobs(store)
            if jobs.claim_job_for_fire(shared, manual=True):
                problems.append("claim_job_for_fire did not refuse a job its profile yields")
        finally:
            os.environ["HERMES_HOME"] = str(front_home)
        submitted.clear()
        skipped.clear()
        scheduler.tick(verbose=False, sync=True)
        if shared not in submitted:
            problems.append("the front door's job with a profile-yielded id was not submitted")
        if any(job_id == shared for job_id, _ in skipped):
            problems.append("the front door's job with a profile-yielded id was recorded as yielded")
        with jobs.use_cron_store(alice_home):
            if record(shared).get("enabled") is not True:
                problems.append("the profile's job is not enabled, so its claim proves nothing")
            if jobs.claim_job_for_fire(shared, manual=True):
                problems.append("use_cron_store onto the profile's store did not refuse the job its profile yields")
        if not jobs.claim_job_for_fire(shared, manual=True):
            problems.append("the front door's job with a profile-yielded id was refused at the claim")

        submitted.clear()
        for key in (cron_off_gate.SWITCH_ENV, cron_off_gate.YIELD_FILE_ENV):
            os.environ.pop(key, None)
        cron_off_gate._reset_for_tests()
        store = jobs.load_jobs()
        for job in store:
            if job["id"] == yields:
                job["next_run_at"] = (jobs._hermes_now() - timedelta(minutes=1)).isoformat()
        jobs.save_jobs(store)
        scheduler.tick(verbose=False, sync=True)
        if yields not in submitted:
            problems.append("without the switch the yielded job did not run")

    if problems:
        raise SystemExit("verify_cron_off_gate:\n" + "\n".join(problems))
    print("verify_cron_off_gate: ok (yielded job never submitted, recorded once, no pending slot, "
          "refused at the claim; an unmarked job turned back on, not on an unreadable list; "
          "a profile's ids yield in its own store only)")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
