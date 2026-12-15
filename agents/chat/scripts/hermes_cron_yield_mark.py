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
``suspend_cron_jobs``). A job the operator stops marking has the mark removed
here, and the sync that runs next returns it to the image's ``enabled``.

**What it reads.** The list comes only from the operator's mounted file, read
by the gate's own reader, so the two never disagree on what the file says.

- The switch not in effect (no ``KUBE_AGENTS_HERMES_CRON=off``, or no file
  named): every mark is cleared. The operator renders the switch only while
  ``Disabled`` has taken effect, so its absence means nothing yields.
- A file named but missing (the ConfigMap mount is optional and can trail the
  pod) or unreadable: nothing changes. Clearing would turn on jobs whose
  replacement may be running; setting would act on a list nobody can read.
- A readable list: the jobs it marks are marked, and a mark on any other job,
  in any profile's store, is removed. A mark planted on the agent-writable
  volume therefore lasts until the next start at most, and the tick gate never
  reads marks at all.

**Failure posture.** Exit 0 when there was nothing to do or it was done; 1
when a store could not be read or written, which the entrypoint turns into a
WARN. Stores are written under ``.jobs.lock`` and through a temp file, as the
cron sync writes them.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

from cron_jobs_sync import YIELD_MARK_FIELD, YIELD_MARK_VALUE, load_jobs, write_json
from profile_scaffold import cron_jobs_lock

#: Where deploy/docker/Dockerfile installs the gate.
DEFAULT_GATE = Path("/opt/hermes/tools/cron_off_gate.py")
PROFILES_DIR = "profiles"
JOBS_RELATIVE = Path("cron") / "jobs.json"


def log(msg: str) -> None:
    print(f"[HERMES-CRON-YIELD-MARK] {msg}", file=sys.stderr)


def load_gate(path: Path):
    spec = importlib.util.spec_from_file_location("cron_off_gate", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no module at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclass looks the module up while it is defined
    spec.loader.exec_module(module)
    return module


def stores(home: Path) -> list[Path]:
    """The front door's store and every profile's, those that exist."""
    found = [home / JOBS_RELATIVE]
    profiles = home / PROFILES_DIR
    if profiles.is_dir():
        found += sorted(p / JOBS_RELATIVE for p in profiles.iterdir() if p.is_dir())
    return [p for p in found if p.is_file()]


def remark(jobs: list, mark_ids: frozenset | None) -> tuple[list[str], list[str]]:
    """Mark the jobs ``mark_ids`` names and unmark every other; None unmarks all.

    Changes ``jobs`` in place and returns the ids marked and unmarked. Unmarking
    leaves ``enabled`` alone: the cron sync that runs next gives a shipped job
    the image's value back, and a job the image doesn't ship keeps what it has.
    """
    marked: list[str] = []
    unmarked: list[str] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = job.get("id")
        carries = job.get(YIELD_MARK_FIELD) == YIELD_MARK_VALUE
        if mark_ids is not None and isinstance(job_id, str) and job_id in mark_ids:
            if not carries or job.get("enabled") is not False:
                job["enabled"] = False
                job[YIELD_MARK_FIELD] = YIELD_MARK_VALUE
                marked.append(str(job_id))
        elif carries:
            del job[YIELD_MARK_FIELD]
            unmarked.append(str(job_id))
    return marked, unmarked


def apply_to_store(path: Path, mark_ids: frozenset | None) -> bool:
    """Re-mark one store under its lock. False when it could not be read or written."""
    with cron_jobs_lock(path.parent, warn=log):
        try:
            container, jobs = load_jobs(path)
        except (OSError, ValueError) as exc:
            log(f"WARN: cannot read {path}: {exc}")
            return False
        marked, unmarked = remark(jobs, mark_ids)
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


def run(home: Path, gate_path: Path) -> int:
    try:
        gate = load_gate(gate_path)
    except Exception as exc:  # noqa: BLE001 - no gate in this image: nothing can yield, so nothing stays marked
        log(f"no off-switch gate at {gate_path} ({exc}); clearing any mark")
        mark_ids = None
    else:
        listed = gate.read_yield_list()
        if listed.state in (gate.STATE_MISSING, gate.STATE_UNREADABLE):
            log(f"the yield list is {listed.state}; leaving every mark as it is")
            return 0
        mark_ids = listed.mark_ids if listed.active else None
    ok = True
    for path in stores(home):
        ok = apply_to_store(path, mark_ids) and ok
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, required=True, help="the data volume's Hermes home ($TARGET_DIR)")
    parser.add_argument("--gate", type=Path, default=DEFAULT_GATE, help="the installed tools/cron_off_gate.py")
    args = parser.parse_args(argv)
    return run(args.home, args.gate)


if __name__ == "__main__":
    sys.exit(main())
