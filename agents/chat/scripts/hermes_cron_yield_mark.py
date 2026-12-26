#!/usr/bin/env python3
"""Turn off, persistently, the Hermes cron jobs the operator's yield list marks.

Run by ``deploy/shared/docker-entrypoint.sh`` on every start, before the cron
syncs (step 2c-bis and the platform profile's merge). Retiring Hermes cron
(#5625) yields a job to the built-in AgentSchedule that replaces it; the tick
gate (``tools/cron_off_gate.py``) skips it while this image runs. That gate is
not in an older image, and an older image's cron sync gives ``enabled`` back
to the image on every start, so a rollback would run the job again beside its
schedule. The operator therefore lists, under ``mark``, the yielded jobs whose
replacement the previous release also runs, and this step writes on each:

    "enabled": false, "disabled_by": "kube-agents-hermes-cron"

The cron syncs of this image and later keep a job that carries the mark off
(``cron_jobs_sync.merge_job``, ``profile_scaffold.merge_cron_store`` and
``suspend_cron_jobs``), and refresh the ``enabled`` the mark replaced to the
value they'd write without it, so a lift gives back today's value. A job the
operator stops marking has the mark removed here, and the sync that runs next
returns it to the image's ``enabled``.

**What it reads.** The list comes only from the operator's mounted file, read
by the gate's own reader, so the two never disagree on what the file says.

- No list (the switch not in effect, no file named, or a file named but not
  there): every mark is cleared. No list means no legitimate mark, and a
  ``disabled_by`` planted on the agent-writable volume must not turn a shipped
  job off across restarts.
- A list that is there but can't be read: the marks stay. Clearing would turn
  on jobs whose replacement may be running; the state is loud already (the
  gate warns, the gauge reports ``yield_unreadable``). This is the one window
  in which a planted mark outlasts a restart.
- A readable list: the jobs it marks are marked, and a mark on any other job,
  in any profile's store, is removed. The top-level ``mark`` applies to every
  store; a profile's own ``mark`` (version 2's ``profiles``) only to
  ``profiles/<name>/cron/jobs.json``, so the same id in another store is not
  marked there, and a mark on it there is removed.

The cron syncs honour a mark only while the list still marks the job (or
can't be read): ``profile_scaffold.yield_mark_holds``.

**Two phases.** The entrypoint runs ``--phase lift`` before the cron syncs,
so a job whose mark is removed is given the image's ``enabled`` by them, and
``--phase mark`` after them and after the profiles are scaffolded, so a store
made on this start (a fresh volume's platform profile) and a job this image
adds are marked too, and the value recorded beside a mark is the synced one,
with the install's suspensions applied.

**Failure posture.** Exit 0 when there was nothing to do or it was done; 1
when a store could not be read or written, which the entrypoint turns into a
WARN. Stores are written under ``.jobs.lock`` and through a temp file, as the
cron sync writes them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from cron_jobs_sync import YIELD_MARK_FIELD, YIELD_MARK_PRIOR_FIELD, YIELD_MARK_VALUE, load_jobs, write_json
from profile_scaffold import DEFAULT_YIELD_GATE, cron_jobs_lock, load_yield_gate, yield_profile_for_home

#: Where deploy/docker/Dockerfile installs the gate.
DEFAULT_GATE = Path(DEFAULT_YIELD_GATE)
PROFILES_DIR = "profiles"
JOBS_RELATIVE = Path("cron") / "jobs.json"


def log(msg: str) -> None:
    print(f"[HERMES-CRON-YIELD-MARK] {msg}", file=sys.stderr)


def stores(home: Path, gate=None) -> list[tuple[Path, str | None]]:
    """The front door's store and every profile's, those that exist, each with
    its profile: None for the front door's (by position, whatever its
    directory is called); for ``profiles/<name>``'s, the profile the gate names
    for that home once resolved (profile_scaffold.yield_profile_for_home), as
    Hermes resolves it, so a symlinked home is named by its target and a name
    no AgentProfile could carry is None (top-level ids alone). ``gate`` is the
    gate module the list was read from, so a store's profile is named by the
    same gate (``--gate``), not whichever the default lookup finds."""
    found: list[tuple[Path, str | None]] = [(home / JOBS_RELATIVE, None)]
    profiles = home / PROFILES_DIR
    if profiles.is_dir():
        found += sorted(
            ((p / JOBS_RELATIVE, yield_profile_for_home(p, gate)) for p in profiles.iterdir() if p.is_dir()),
            key=lambda pair: str(pair[0]),
        )
    return [(path, name) for path, name in found if path.is_file()]


PHASE_LIFT = "lift"
PHASE_MARK = "mark"
PHASE_ALL = "all"


def remark(jobs: list, mark_ids: frozenset | None, phase: str = PHASE_ALL) -> tuple[list[str], list[str]]:
    """Mark the jobs ``mark_ids`` names and unmark every other; None unmarks all.

    Changes ``jobs`` in place and returns the ids marked and unmarked. Marking
    records the job's ``enabled`` beside the mark (YIELD_MARK_PRIOR_FIELD), once
    (for a shipped job the cron syncs, which run first, refresh it on every
    start while the mark holds, to the value they'd write without it);
    unmarking gives it back, so a job something else had turned off stays off
    and one the image doesn't ship isn't left off for good. The cron sync that
    runs next then gives a shipped job the image's value, as on any start.
    """
    marked: list[str] = []
    unmarked: list[str] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = job.get("id")
        carries = job.get(YIELD_MARK_FIELD) == YIELD_MARK_VALUE
        if mark_ids is not None and isinstance(job_id, str) and job_id in mark_ids:
            if phase == PHASE_LIFT:
                continue
            if not carries or job.get("enabled") is not False:
                if not carries:
                    job[YIELD_MARK_PRIOR_FIELD] = job.get("enabled", True) is not False
                job["enabled"] = False
                job[YIELD_MARK_FIELD] = YIELD_MARK_VALUE
                marked.append(str(job_id))
        elif carries and phase != PHASE_MARK:
            del job[YIELD_MARK_FIELD]
            prior = job.pop(YIELD_MARK_PRIOR_FIELD, None)
            if isinstance(prior, bool):
                job["enabled"] = prior
            unmarked.append(str(job_id))
    return marked, unmarked


def apply_to_store(path: Path, mark_ids: frozenset | None, phase: str = PHASE_ALL) -> bool:
    """Re-mark one store under its lock. False when it could not be read or written."""
    with cron_jobs_lock(path.parent, warn=log):
        try:
            container, jobs = load_jobs(path)
        except (OSError, ValueError) as exc:
            log(f"WARN: cannot read {path}: {exc}")
            return False
        marked, unmarked = remark(jobs, mark_ids, phase)
        if not marked and not unmarked:
            return True
        try:
            write_json(path, container)
        except OSError as exc:
            log(f"WARN: could not write {path}: {exc}")
            return False
        if marked:
            log(f"{path}: turned off (their built-in AgentSchedule runs them): {', '.join(sorted(marked))}")
        if unmarked:
            log(f"{path}: mark removed: {', '.join(sorted(unmarked))}")
        return True


def run(home: Path, gate_path: Path, phase: str = PHASE_ALL) -> int:
    gate = load_yield_gate(str(gate_path))
    listed = None
    if gate is None:
        log(f"no off-switch gate at {gate_path}; clearing any mark")
    else:
        listed = gate.read_yield_list()
        if listed.state == gate.STATE_UNREADABLE:
            log("the yield list can't be read; leaving every mark as it is")
            return 0
        if not listed.active:
            listed = None
    ok = True
    for path, profile in stores(home, gate):
        # Each store takes the top-level marks and its own profile's, never
        # another profile's: an id is unique only within its profile.
        mark_ids = listed.ids_for(profile).mark_ids if listed is not None else None
        ok = apply_to_store(path, mark_ids, phase) and ok
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, required=True, help="the data volume's Hermes home ($TARGET_DIR)")
    parser.add_argument("--gate", type=Path, default=DEFAULT_GATE, help="the installed tools/cron_off_gate.py")
    parser.add_argument(
        "--phase",
        choices=(PHASE_LIFT, PHASE_MARK, PHASE_ALL),
        default=PHASE_ALL,
        help="lift: only remove marks (before the cron syncs, so they give the job back); "
        "mark: only set marks (after the syncs and scaffolding, so every store and job exists "
        "and the recorded prior is the synced, suspension-applied value); all: both",
    )
    args = parser.parse_args(argv)
    return run(args.home, args.gate, args.phase)


if __name__ == "__main__":
    sys.exit(main())
