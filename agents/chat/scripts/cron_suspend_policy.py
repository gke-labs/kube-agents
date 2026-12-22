#!/usr/bin/env python3
"""Put an install's suspension back on a built-in job after its on-demand run.

``PlatformAgent`` ``spec.schedules`` reaches the pod as
``KUBE_AGENTS_BUILTIN_SCHEDULES``, and ``profile_scaffold.py`` applies it to
the Platform Agent's roster at pod start (``suspend_cron_jobs``). Nothing
applied it after that, and Hermes undoes it: ``cron.jobs.trigger_job`` (behind
``hermes cron run`` and behind "run the audit now" in chat) writes
``enabled: true`` on the job it marks due, and no later Hermes write turns it
off again. The job ran on demand and then went on firing on its schedule
until the next pod restart, with the resource still saying it was suspended.

This module runs inside ``profile_cron_tick.py`` on every tick, before the
other policies and before Hermes scans the store. For the ``platform`` profile
only, it writes ``enabled: false`` on a job that is enabled, that the image
ships and that the setting suspends, once the run somebody asked for is over.
Which jobs the setting suspends is ``suspend_cron_jobs``' answer, not a second
rule here. It only ever turns a job off: a job the setting leaves on, a job the
image does not ship and a job somebody paused are not touched.

**When the on-demand run is over.** Read from the job's own record, as Hermes
(``cron/jobs.py``, v2026.9.14) writes it:

* ``trigger_job`` stamps ``manual_run_at``. The only write that removes it is
  ``_record_run_outcome``, which ``mark_job_run`` calls when a run completes.
  So a job that carries the field has a requested run that has not completed:
  marked and waiting for the tick, advanced by the tick's
  ``advance_next_runs`` and waiting for a worker, or running. The field is
  read for its presence, not compared with ``next_run_at`` as the idle and
  catch-up policies compare it: the tick moves ``next_run_at`` before the
  worker takes the fire claim, ``claim_job_for_fire`` refuses a job that is
  not enabled, and a job turned off in that gap would lose the run.
* ``claim_job_for_fire`` stamps ``fire_claim`` and the run's heartbeat keeps
  its ``at`` fresh; ``_record_run_outcome`` clears it. A claim younger than
  Hermes' own time-to-live is a run in flight, whichever path started it
  (``cronjob(action='run')`` stamps no ``manual_run_at``).

A job with neither is turned off. Its run state (``last_run_at``,
``last_status``, ``next_run_at``) stays as Hermes left it. The record does not
say why the job was on, so one turned on another way (``hermes cron resume``)
goes off again too: while the setting suspends a job, only a pending run keeps
it on, and an override is how to run it on its schedule.

A requested run that never completes (the worker refused it, or the process
died) leaves ``manual_run_at`` behind, and the job stays on until a later run
completes and removes it. That errs towards the run somebody asked for.

**Failure posture.** Nothing here raises into the ticker. No setting, or one
that suspends nothing, costs no read of the store. A setting that cannot be
read changes nothing and says so; so does a store lock that cannot be taken.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from cron_idle_policy import (
    CRON_DIR,
    JOBS_FILE_NAME,
    LOCK_MODULE,
    MANUAL_RUN_FIELD,
    PROFILES_DIR,
    _excerpt,
    _job_id,
    _jobs_of,
    _LockWatch,
    _platform_module,
    _write_json,
    parse_timestamp,
)

# The operator's rendering of PlatformAgent spec.schedules
# (builtinSchedulesEnvVar in
# k8s-operator/internal/controller/platformagent_image_cron.go), on the gateway
# container and so in this ticker's environment.
SETTING_ENV = "KUBE_AGENTS_BUILTIN_SCHEDULES"

# The one profile the setting speaks for, and the roster its image ships: the
# entrypoint passes the setting to profile_scaffold.py for `--name platform`
# with `--template /opt/platform-template` and for no other profile.
PLATFORM_PROFILE = "platform"
IMAGE_ROSTER = Path("/opt/platform-template") / CRON_DIR / JOBS_FILE_NAME

# The claim a run holds from `claim_job_for_fire` to `mark_job_run`, and how
# young its `at` must be to count as a run in flight: Hermes'
# FIRE_CLAIM_TTL_SECONDS (cron/jobs.py), against a 60-second heartbeat.
FIRE_CLAIM_FIELD = "fire_claim"
FIRE_CLAIM_AT_KEY = "at"
FIRE_CLAIM_TTL = timedelta(seconds=300)

ENABLED_FIELD = "enabled"


def run_pending(job: dict, now: datetime) -> bool:
    """Whether a run of ``job`` has been asked for or started and is not over."""
    if job.get(MANUAL_RUN_FIELD):
        return True
    claim = job.get(FIRE_CLAIM_FIELD)
    if not isinstance(claim, dict):
        return False
    claimed_at = parse_timestamp(claim.get(FIRE_CLAIM_AT_KEY))
    # A claim dated in the future is stale to Hermes too (clock skew).
    return claimed_at is not None and timedelta(0) <= now - claimed_at < FIRE_CLAIM_TTL


def to_suspend(
    store: object, image: object, setting: dict, now: datetime, scaffold, profile: str | None = None
) -> list[dict]:
    """The jobs of ``store`` to turn off: enabled, held off by the setting, no run pending.

    ``suspend_cron_jobs`` decides which shipped jobs the setting holds off. It
    is asked with every shipped job read as enabled, so its answer is the
    setting's alone: a job the image ships disabled and the setting leaves on
    is the image's to hold off at the next start, not this policy's.
    ``profile`` is the store's profile, for the Hermes cron off-switch's mark.
    """
    jobs = _jobs_of(store)
    image_jobs = _jobs_of(image)
    if not isinstance(store, dict) or jobs is None or image_jobs is None:
        return []
    shipped_on = {"jobs": [{**job, ENABLED_FIELD: True} for job in image_jobs]}
    ruled = scaffold.suspend_cron_jobs({"jobs": jobs}, shipped_on, setting, profile)
    return [
        job
        for job, after in zip(jobs, _jobs_of(ruled) or [])
        if job.get(ENABLED_FIELD, True) and not after.get(ENABLED_FIELD, True) and not run_pending(job, now)
    ]


def apply(
    home: Path,
    now: datetime,
    environ: dict | None = None,
    image_roster: Path | None = None,
) -> list[str]:
    """Run the policy over the Platform Agent's store; returns the lines to report.

    ``image_roster`` is the roster the image ships, :data:`IMAGE_ROSTER` unless given.
    """
    env = os.environ if environ is None else environ
    text = str(env.get(SETTING_ENV, "") or "")
    if not text.strip():
        return []
    label = PLATFORM_PROFILE
    try:
        scaffold = _platform_module(LOCK_MODULE)
    except Exception as exc:
        return [f"{label}: cron suspend policy cannot import {LOCK_MODULE} ({_excerpt(str(exc))}); nothing changed"]
    try:
        setting = scaffold.parse_cron_suspend(text)
    except SystemExit as exc:  # how the parser refuses a document it cannot read
        return [f"{label}: cron suspend policy cannot read {SETTING_ENV} ({_excerpt(str(exc))}); nothing changed"]
    if setting is None:
        return []
    has_suspensions = setting[scaffold.CRON_SUSPEND_ALL_KEY] or any(
        setting[scaffold.CRON_SUSPEND_OVERRIDES_KEY].values()
    )

    store_path = home / PROFILES_DIR / PLATFORM_PROFILE / CRON_DIR / JOBS_FILE_NAME
    if not store_path.is_file():
        return []
    image_path = IMAGE_ROSTER if image_roster is None else image_roster
    image = scaffold.read_json(image_path)
    image_jobs = _jobs_of(image)
    if image_jobs is None:
        if not has_suspensions:
            return []
        # Said, not skipped: without the image's roster nothing can be held off, which is the
        # fault this policy exists to close.
        return [f"{label}: cron suspend policy cannot read the image roster {image_path}; nothing changed"]
    has_opt_in = any(isinstance(job, dict) and job.get("opt_in") is True for job in image_jobs)
    if not has_suspensions and not has_opt_in:
        return []
    if not to_suspend(scaffold.read_json(store_path), image, setting, now, scaffold, PLATFORM_PROFILE):
        return []  # a quiet minute costs no lock and no write

    watch = _LockWatch()
    with scaffold.cron_jobs_lock(store_path.parent, warn=watch):
        if watch.fell_open:
            return [f"{label}: cron suspend policy skipped this tick, the store lock is held ({watch.message})"]
        store = scaffold.read_json(store_path)
        jobs = to_suspend(store, image, setting, now, scaffold, PLATFORM_PROFILE)
        if not jobs:
            return []
        for job in jobs:
            job[ENABLED_FIELD] = False
        try:
            _write_json(store_path, store)
        except OSError as exc:
            return [f"{label}: cron suspend policy could not write the store ({exc}); nothing changed"]
    return [
        f"{label}: suspended {_job_id(job)} again, no run of it is pending and {SETTING_ENV} holds it off"
        for job in jobs
    ]
