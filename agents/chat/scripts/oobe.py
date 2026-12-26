#!/usr/bin/env python3
"""Dispatcher for the ``oobe`` cron job: the work an install does once, on first boot.

The design is ``docs/designs/oobe.md``. Each tick runs four stages in order:

1. Delivery, ``bootstrap_delivery.main``: post the report to the chat the
   ``bootstrap_onboarding`` plugin linked this job to, once a human has spoken. First,
   because the scheduler snapshots this job's destination when the run starts.
2. The inventory scan, ``bootstrap_scan_gate.main``: file the sweep card, then the
   hand-off's cluster and ranking cards.
3. The first-run audits, below: once the scan has settled, the four fleet audits and the upgrade retrospective that
   would otherwise wait for their schedules (the next 06:20 UTC, the next Monday for
   cost), one after another, and then the upgrade retrospective, whose schedule is
   Sunday evening and whose first run is the baseline of every cluster the install
   manages.
4. The lost summaries, ``bootstrap_delivery.resend_lost_summaries``: a first-run audit
   that ended before the install had a home channel posted nothing; once the operator
   projects one, the stage asks the chat relay to post that audit's report, once.

Delivery's stdout is the report, and the scheduler posts whatever this job prints to
that chat, and a failed run with its stderr. So the other three stages write to
``logs/oobe.log``, their subprocesses' included, and an exception in either is logged
rather than raised: neither may post, or change delivery's exit.

The first-run audits stage fires when the ranking card the hand-off recorded for the scan has
finished, or kanban admission blocked it with kind ``capacity``, read through the hand-off's own
reads (``bootstrap_handoff``). It does not wait for delivery, which needs a human message, and it
does not look for the report file, which is on the sandbox's volume when the sandbox is on. A scan
that has not settled by the hand-off's own deadline plus ``RANKING_ALLOWANCE_SECONDS``
after its sweep was filed fires anyway.

The audits run as a chain, in ``FIRST_RUN_AUDITS`` order: the next is marked due only
once the previous one's run has ended, so no two overlap. The schedule staggers them
for the same reason; four started together on a small install's gateway pod put it
under memory pressure for the best part of an hour. Each is marked due on the
Platform Agent's roster with Hermes' ``cron.jobs.trigger_job``, so the next
``profile-cron-tick`` runs it through its schedule's own path. Not ``hermes cron
run``: that CLI runs the whole job synchronously in the calling process.
``.oobe_audits_fired`` records each one before it is marked, and the mark awaiting
its run, so a run killed partway marks nothing twice: marking an audit due again after it has run
starts a second full run. An audit that has completed a run since the sweep was filed (a
scheduled one) is recorded as adopted and not marked: the install already has that run. The stage
reads no repository list: with no GitOps repository each audit runs without a forge
(docs/designs/oobe.md §4.4).

``trigger_job`` also sets a job's ``enabled`` back to true, so an audit an operator
has disabled or paused is left alone rather than started.

A read that fails is never taken as an answer: a tick that cannot read the Platform
Agent's run ledger or roster marks nothing and spends no attempt, and the next tick
reads again.

A sweep filed more than ``NEW_INSTALL_SECONDS`` ago while the stage has started nothing is
skipped: either the install onboarded before this job existed but never reached delivery, so the
entrypoint could not tell, or a start check failed all day; the stage cannot tell the two apart,
so the reason it records says only which: the scan had not settled, or it had. A scan marker the
hand-off refuses is given up on a day after it was written. Its audits run on their schedules.

Once the audits stage is done, no lost summary is left to re-send, and the report was
claimed ``RETIRE_AFTER_SECONDS`` ago, a run removes this job; delivery's own run removes
the two bootstrap entries, disabled since this job took them over.
"""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import bootstrap_delivery  # beside this script in the pod
import bootstrap_handoff
import bootstrap_scan_gate

OOBE_JOB_ID = "oobe"
AUDITS_MARKER = ".oobe_audits_fired"
# Written by bootstrap_scan_gate.py when it files the sweep: `task_id=` and `filed_at=` lines.
SCAN_FILED_MARKER = ".bootstrap_scan_filed"
MARKER_TASK_ID = "task_id"
# The hand-off's marker (bootstrap_handoff._record): `sweep=`, and `task_id=` its ranking card.
HANDOFF_SWEEP = "sweep"

# The four audits #1866 names and the upgrade retrospective, by their ids in agents/platform/cron/jobs.json, in the
# order it chains them: cost, security, reliability, capacity; then the upgrade
# retrospective, last so the four keep #1866's order and the review of every cluster's
# last upgrade follows the audits whose findings it cites.
FIRST_RUN_AUDITS = (
    "fleet-wide-cost-analysis",
    "compliance-audit",
    "obtainability-audit",
    "stockout-prevention",
    "upgrade-retrospective",
)
EXECUTIONS_DB = "executions.db"
# A run row in either is still going; any other status has ended.
CLAIMED_STATUS = "claimed"
IN_FLIGHT_STATUSES = (CLAIMED_STATUS, "running")
# The cron store's skip ledger (deploy/docker/patches/cron_skip_ledger.py) writes a skipped row with
# its reason. A mark skipped because the audit was already running is answered by that run; a skip
# for any other reason (a shutdown, a lost claim) ran nothing and is read as no claim at all.
SKIPPED_STATUS = "skipped"
COMPLETED_STATUS = "completed"
SKIP_REASON_COLUMN = "skip_reason"
FINISHED_AT_COLUMN = "finished_at"
SKIP_ALREADY_RUNNING = "already_running_elsewhere"
PLATFORM_PROFILE = "platform"
PROFILES_DIR = "profiles"
CRON_DIR = "cron"
ROSTER_FILE = "jobs.json"
# Hermes' pause marker on a job record (cron.jobs: is_job_runnable).
PAUSED_STATE = "paused"

# The statuses the hand-off itself counts as settled, less blocked and triage: a person may still
# unblock a card, and the fallback covers one nobody does.
FINISHED_STATUSES = bootstrap_handoff.SWEEP_FINISHED + (bootstrap_handoff.ARCHIVED,)
# Except a card kanban admission refused (deploy/docker/patches/kanban_admission.py, CAPACITY_KIND):
# the install could not take it, and waiting gains nothing unless a person retries it; one retried
# after the audits start runs beside them, as after the fallback. Hermes keeps tasks.block_kind
# across an unblock and block_task overwrites it, so it is read only on a blocked card; the circuit
# breaker's block leaves it as it was, so a retried capacity card that then trips the breaker
# also counts.
CAPACITY_BLOCK_KIND = "capacity"
BLOCK_KIND_COLUMN = "block_kind"

# The fallback waits out the hand-off's own deadline for this sweep's cluster cards
# (bootstrap_handoff.deadline), after which it files the ranking card, plus this long for the
# ranking card to finish. A shorter wait would start the audits beside the ranking card on a
# large fleet, which is what waiting for the scan avoids.
RANKING_ALLOWANCE_SECONDS = 30 * 60
# Far past any fallback: a sweep this old was filed before the job existed.
NEW_INSTALL_SECONDS = 24 * 60 * 60
TRIGGER_TIMEOUT_SECONDS = 30
# Marks one job due and exits non-zero when the store does not have it. Run with
# HERMES_HOME set to the Platform Agent's home, which is where cron.jobs finds its store.
TRIGGER_SCRIPT = "import sys\nfrom cron.jobs import trigger_job\nsys.exit(0 if trigger_job(sys.argv[1]) else 3)\n"
# A mark trigger_job refuses, or one never claimed, is retried this many times; without a
# bound the stage would never finish and the job never leave.
MAX_TRIGGER_ATTEMPTS = 5
# A marked audit is claimed on the next profile-cron-tick, a minute or two later; past this
# with no run, the mark is counted as a failed attempt and made again.
START_LIMIT_SECONDS = 10 * 60
# A run still going past this, or a row a gateway restart left at running (Hermes retires those as
# `unknown` on its next start), does not hold the chain any longer. Single audit runs on the CI
# install have reached 2739 s, so an hour leaves too little room before the chain starts the next
# audit beside a slow one.
RUN_LIMIT_SECONDS = 2 * 60 * 60

STATE_DONE = "done"
STATE_FIRED = "fired"
STATE_ATTEMPTS = "attempts"
STATE_GAVE_UP = "gave_up"
STATE_HELD = "held"
STATE_CURRENT = "current"
# When each audit was marked due, so the run that answers a mark can be told from a scheduled one.
STATE_MARKS = "marks"
# Audits passed over because they completed a run since the sweep was filed: in `fired`, never marked.
STATE_ADOPTED = "adopted"
CURRENT_JOB = "job"
CURRENT_MARKED_AT = "marked_at"
STATE_SKIPPED = "skipped"
STATE_REASON = "reason"
STATE_AT = "at"
# Past NEW_INSTALL_SECONDS the stage cannot tell an install that onboarded before this job existed
# from a new one whose start checks failed all day, so the reason says only what it knows.
SKIP_NOT_NEW = "the onboarding sweep was filed more than a day before the stage could start"
SKIP_UNSETTLED = "the onboarding scan had not settled a day after its sweep was filed"
SKIP_NO_SWEEP = "the onboarding scan marker has named no sweep card for a day"
HOLD_MISSING = "not on the Platform Agent's roster"
HOLD_DISABLED = "disabled"
HOLD_PAUSED = "paused"
DEFAULT_HOME = "/opt/data"
TMP_SUFFIX = bootstrap_handoff.TMP_SUFFIX
STDOUT_FD = 1
STDERR_FD = 2
# Where the scan and audits stages write, under the Chat Agent's home. Once oobe is linked to the
# chat, Hermes posts a failed run's stderr there, so their output stays off the run's streams.
STAGE_LOG = Path("logs") / "oobe.log"
STAGE_LOG_MAX_BYTES = 1024 * 1024
ROTATED_SUFFIX = ".1"


def _log(message: str) -> None:
    sys.stderr.write(f"oobe: {message}\n")


def _data_dir() -> Path:
    return Path(os.environ.get("HERMES_HOME", DEFAULT_HOME))


def read_state(data_dir: Path) -> dict:
    try:
        state = json.loads((data_dir / AUDITS_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def write_state(data_dir: Path, state: dict) -> None:
    """Replace the marker whole, so a run killed mid-write leaves the previous one."""
    target = data_dir / AUDITS_MARKER
    tmp = target.with_name(target.name + TMP_SUFFIX)
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)


def scan_filed(data_dir: Path) -> tuple[str, float] | None:
    """The sweep card's id and when it was filed, or None before the scan has started.

    Read with the hand-off's own reader, so the two agree on a marker typed by hand, one with no
    id (refused by both), and a ``filed_at`` that is not epoch seconds.
    """
    marker = data_dir / SCAN_FILED_MARKER
    if not marker.is_file():
        return None
    return bootstrap_handoff.read_scan_marker(marker)


def board_path(data_dir: Path) -> Path:
    return bootstrap_handoff._board_path(data_dir)


def handoff_ranking(data_dir: Path, sweep_id: str) -> str | None:
    """The ranking card the hand-off filed for this sweep, its ``NO_RANKING``, or None if it has not."""
    fields = bootstrap_handoff._read_marker(data_dir / bootstrap_handoff.HANDOFF_MARKER)
    if not sweep_id or fields.get(HANDOFF_SWEEP) != sweep_id:
        return None
    return fields.get(MARKER_TASK_ID) or None


def ranking_finished(board: Path, task_id: str) -> bool | None:
    """Whether the hand-off's ranking card has finished or was refused for capacity; None when the
    board cannot say."""
    try:
        conn = sqlite3.connect(
            f"file:{board}?mode=ro", uri=True, timeout=bootstrap_handoff.SQLITE_BUSY_TIMEOUT_SECONDS
        )
    except sqlite3.Error as e:
        _log(f"cannot open the board: {e}")
        return None
    conn.row_factory = sqlite3.Row
    try:
        # Every column: a board without block_kind reads as before.
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    except sqlite3.Error as e:
        _log(f"cannot read the board: {e}")
        return None
    finally:
        conn.close()
    if row is None:
        return False
    if row["status"] in FINISHED_STATUSES:
        return True
    return (
        row["status"] == bootstrap_handoff.BLOCKED
        and BLOCK_KIND_COLUMN in row.keys()
        and row[BLOCK_KIND_COLUMN] == CAPACITY_BLOCK_KIND
    )


def scan_finished(data_dir: Path, sweep_id: str) -> bool:
    """Whether the scan really finished: the hand-off recorded no cluster audited, or its recorded
    ranking card has finished or was refused for capacity. Not the fallback, which by a day has always passed."""
    ranking = handoff_ranking(data_dir, sweep_id)
    if ranking == bootstrap_handoff.NO_RANKING:
        return True
    return ranking is not None and bool(ranking_finished(board_path(data_dir), ranking))


def scan_settled(data_dir: Path, now: float) -> bool:
    """Whether the onboarding scan has settled, read from the hand-off's own record and board read.

    The ranking card is the one the hand-off recorded for this sweep, and nothing else: a card
    under the ranking key that the hand-off did not file is one it archives as stale. The fallback
    is the hand-off's own deadline for this sweep (``bootstrap_handoff.deadline``, archived cluster
    cards set aside) plus ``RANKING_ALLOWANCE_SECONDS``. A board that cannot be read, or that does
    not have the sweep, is waited on, as the hand-off waits; the not-new rule ends one that never
    reads.
    """
    filed = scan_filed(data_dir)
    if filed is None:
        return False
    sweep_id, filed_at = filed
    ranking = handoff_ranking(data_dir, sweep_id)
    if ranking == bootstrap_handoff.NO_RANKING:
        # No cluster was audited: the hand-off wrote the report itself and filed no ranking card.
        return True
    board = board_path(data_dir)
    if ranking is not None:
        # The recorded card answers on its own; the sweep's row is needed only for the fallback.
        finished = ranking_finished(board, ranking)
        if finished is None:
            return False
        if finished:
            return True
    state = bootstrap_handoff.read_board(board, sweep_id)
    if state is None:
        return False
    # The hand-off's own budget for the clusters past the cap, the live roster included when the
    # marker pinned nothing (a failed listing at filing still sent the worker to audit them).
    marker = data_dir / SCAN_FILED_MARKER
    state["uncarded"] = bootstrap_handoff.uncarded_budget(
        marker,
        bootstrap_handoff.sweep_cluster_cards(data_dir, marker),
        lambda: bootstrap_scan_gate.cluster_agents(capped=False),
    )
    wait = bootstrap_handoff.deadline(state) + RANKING_ALLOWANCE_SECONDS
    if now - filed_at >= wait:
        _log(
            f"the scan has not settled {wait // bootstrap_handoff.SECONDS_PER_MINUTE} minutes after its sweep "
            "was filed; starting the audits anyway"
        )
        return True
    return False


def trigger(job_id: str, data_dir: Path) -> bool:
    """Mark one Platform Agent job due for the next profile-cron-tick.

    A subprocess, because cron.jobs takes its store from HERMES_HOME, which here is the
    Chat Agent's. The interpreter is the gateway's own, the one running this script.
    """
    env = {**os.environ, "HERMES_HOME": str(data_dir / PROFILES_DIR / PLATFORM_PROFILE)}
    try:
        done = subprocess.run(
            [sys.executable, "-c", TRIGGER_SCRIPT, job_id],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TRIGGER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        _log(f"cannot start {job_id}: {e}")
        return False
    if done.returncode != 0:
        _log(f"cannot start {job_id} (exit {done.returncode}): {(done.stderr or done.stdout or '').strip()}")
        return False
    _log(f"marked {job_id} due")
    return True


def roster_jobs(data_dir: Path) -> list[dict] | None:
    """The jobs on the Platform Agent's roster; None when it cannot be read, and the log says why."""
    roster = data_dir / PROFILES_DIR / PLATFORM_PROFILE / CRON_DIR / ROSTER_FILE
    try:
        stored = json.loads(roster.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _log(f"cannot read {roster}: {e}")
        return None
    jobs = stored.get("jobs", []) if isinstance(stored, dict) else stored
    if not isinstance(jobs, list):
        _log(f"cannot read {roster}: its jobs are not a list")
        return None
    return [job for job in jobs if isinstance(job, dict)]


def audit_holds(data_dir: Path) -> dict[str, str] | None:
    """Audits not to start, each with why: absent from the roster, disabled or paused.

    None when the Platform Agent's roster cannot be read.
    """
    jobs = roster_jobs(data_dir)
    if jobs is None:
        return None
    by_id = {job.get("id"): job for job in jobs}
    holds = {}
    for job_id in FIRST_RUN_AUDITS:
        job = by_id.get(job_id)
        if job is None:
            holds[job_id] = HOLD_MISSING
        elif job.get("state") == PAUSED_STATE or job.get("paused_at"):
            # Before `enabled`: Hermes' pause_job sets enabled false too, so a paused job reads as
            # disabled unless its pause markers are checked first.
            holds[job_id] = HOLD_PAUSED
        elif not job.get("enabled", True):
            holds[job_id] = HOLD_DISABLED
    return holds


def retire() -> None:
    """Remove this job in-process.

    Only from a run with nothing to post: removing a job while it runs drops the run's fire
    claim, and the scheduler then discards its output (``bootstrap_delivery._retire_jobs``).
    """
    try:
        from cron.jobs import remove_job  # type: ignore import-not-found
    except Exception:  # noqa: BLE001 - outside the gateway
        return
    try:
        remove_job(OOBE_JOB_ID)
    except Exception as e:  # noqa: BLE001 - the next run tries again
        _log(f"could not remove the {OOBE_JOB_ID} job: {e}")


def _runs(data_dir: Path, jobs: tuple[str, ...]) -> list[tuple[str, str, float, float | None]] | None:
    """``(job, status, claimed_at, finished_at)`` for every run of ``jobs`` in the Platform Agent's cron store.

    None when the store cannot be read; a store not yet created has no runs.
    """
    ledger = data_dir / PROFILES_DIR / PLATFORM_PROFILE / CRON_DIR / EXECUTIONS_DB
    if not ledger.is_file():
        return []
    placeholders = ",".join("?" * len(jobs))
    try:
        conn = sqlite3.connect(
            f"file:{ledger}?mode=ro", uri=True, timeout=bootstrap_handoff.SQLITE_BUSY_TIMEOUT_SECONDS
        )
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(executions)")}
            has_reason = SKIP_REASON_COLUMN in columns
            finished = FINISHED_AT_COLUMN if FINISHED_AT_COLUMN in columns else "NULL"
            rows = conn.execute(
                f"SELECT job_id, status, claimed_at, {SKIP_REASON_COLUMN if has_reason else 'NULL'}, {finished} "
                f"FROM executions WHERE job_id IN ({placeholders}) AND claimed_at IS NOT NULL ORDER BY claimed_at",
                jobs,
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        _log(f"cannot read {ledger}: {e}")
        return None
    runs = []
    for job_id, status, claimed, skip_reason, finished in rows:
        if status == SKIPPED_STATUS and skip_reason != SKIP_ALREADY_RUNNING:
            continue
        try:
            claimed_at = datetime.fromisoformat(claimed).timestamp()
        except (TypeError, ValueError):
            continue
        try:
            finished_at = datetime.fromisoformat(finished).timestamp()
        except (TypeError, ValueError):
            finished_at = None
        runs.append((job_id, status, claimed_at, finished_at))
    return runs


def run_status(runs: list[tuple[str, str, float, float | None]], job_id: str, since: float) -> str | None:
    """The status of the first run of ``job_id`` claimed at or after ``since``, or None if there is none."""
    after = [status for job, status, claimed, _finished in runs if job == job_id and claimed >= since]
    return after[0] if after else None


def audits_in_flight(runs: list[tuple[str, str, float, float | None]], now: float) -> set[str]:
    """The first-run audits with a run still going, scheduled or marked, younger than the run limit."""
    return {
        job
        for job, status, claimed, _finished in runs
        if status in IN_FLIGHT_STATUSES and now - claimed < RUN_LIMIT_SECONDS
    }


def completed_since(runs: list[tuple[str, str, float, float | None]], job_id: str, since: float) -> bool:
    """Whether ``job_id`` has a completed run that was going at or after ``since``.

    Judged by when the run finished: a scheduled run already under way when the sweep was filed
    (the gate files only after the reconcile, which can take half an hour) completes during
    onboarding as much as one claimed after, while one that finished before the sweep saw the
    fleet before onboarding. A row with no finish time is judged by its claim.
    """
    return any(
        job == job_id and status == COMPLETED_STATUS and (claimed if finished is None else finished) >= since
        for job, status, claimed, finished in runs
    )


def advance_chain(data_dir: Path, state: dict, now: float, since: float | None = None) -> dict:
    """Move the chain one step: wait on the audit in flight, or mark the next one due.

    ``since`` is when the onboarding sweep was filed: an audit with a run completed after it, a
    scheduled one say, is one this install has already had, and is not run again. The returned
    state is also written to the marker, and says whether the stage is done.
    """
    fired = list(state.get(STATE_FIRED, []))
    attempts = dict(state.get(STATE_ATTEMPTS, {}))
    gave_up = list(state.get(STATE_GAVE_UP, []))
    held = dict(state.get(STATE_HELD, {}))
    current = state.get(STATE_CURRENT)
    marks = dict(state.get(STATE_MARKS, {}))
    adopted = list(state.get(STATE_ADOPTED, []))

    def save(done: bool = False) -> dict:
        new_state = {
            STATE_FIRED: fired, STATE_ATTEMPTS: attempts, STATE_GAVE_UP: gave_up, STATE_HELD: held,
            STATE_CURRENT: current, STATE_MARKS: marks, STATE_ADOPTED: adopted, STATE_AT: now, STATE_DONE: done,
        }
        write_state(data_dir, new_state)
        return new_state

    runs = _runs(data_dir, FIRST_RUN_AUDITS)
    if runs is None:
        # Not "nothing running": a mark made on a failed read can start an audit beside a live one.
        return save()
    pending = [a for a in FIRST_RUN_AUDITS if a not in fired and a not in gave_up and a not in held]
    if current:
        job_id, marked_at = current[CURRENT_JOB], current[CURRENT_MARKED_AT]
        status = run_status(runs, job_id, marked_at)
        if status is None:
            if now - marked_at < START_LIMIT_SECONDS:
                return save()
            # Never claimed: count it as a failed start and mark it again, or give up on it.
            attempts[job_id] = attempts.get(job_id, 0) + 1
            fired.remove(job_id)
            current = None
            if attempts[job_id] >= MAX_TRIGGER_ATTEMPTS:
                _log(f"giving up on {job_id}: never started after {MAX_TRIGGER_ATTEMPTS} marks; it runs on its own schedule")
                gave_up.append(job_id)
            return save()
        if job_id in audits_in_flight(runs, now) and (pending or status == CLAIMED_STATUS):
            # Kept as the mark awaiting its run, until the run ends (the last audit: until it is
            # running): a claim the store later closes as skipped for another reason then reads as
            # never claimed and is marked again.
            return save()
        if not pending:
            # The last audit has started, or a scheduled run of it was already going; nothing is
            # left to mark.
            return save(done=True)
        current = None

    busy = audits_in_flight(runs, now)
    if busy:
        # One of the chain's audits has a run going, whatever started it, including the run a mark found
        # already going; the chain waits its turn, as the schedule does.
        return save()
    holds = audit_holds(data_dir)
    if holds is None:
        # The Platform tick rewrites the roster every minute; a torn read is retried, not an attempt.
        return save()
    for job_id in pending:
        if job_id in marks and run_status(runs, job_id, marks[job_id]) is not None:
            # A mark the scheduler claimed only after it was counted as never started: that run
            # was this audit's, and marking it again would start a second.
            fired.append(job_id)
            continue
        if since is not None and completed_since(runs, job_id, since):
            _log(f"not marking {job_id}: it has completed a run since the onboarding sweep was filed")
            fired.append(job_id)
            adopted.append(job_id)
            continue
        if job_id in holds:
            _log(f"not starting {job_id}: {holds[job_id]}")
            held[job_id] = holds[job_id]
            continue
        # Recorded before it is made: a restart between the two leaves a record of a mark that
        # may not exist, which the start limit makes again, rather than a mark with no record,
        # which would be made a second time once its run ended.
        fired.append(job_id)
        marks[job_id] = now
        current = {CURRENT_JOB: job_id, CURRENT_MARKED_AT: now}
        save()
        if trigger(job_id, data_dir):
            return save()
        # The time stays in `marks`: a mark refused only after the store took it is adopted
        # once its run turns up, by the check at the top of this loop.
        fired.remove(job_id)
        current = None
        attempts[job_id] = attempts.get(job_id, 0) + 1
        if attempts[job_id] >= MAX_TRIGGER_ATTEMPTS:
            _log(f"giving up on {job_id} after {MAX_TRIGGER_ATTEMPTS} attempts; it runs on its own schedule")
            gave_up.append(job_id)
            continue
        return save()
    return save(done=True)


def skip(data_dir: Path, reason: str, now: float) -> None:
    _log(f"not starting the first-run audits: {reason}")
    write_state(data_dir, {STATE_DONE: True, STATE_SKIPPED: True, STATE_REASON: reason, STATE_AT: now})


def _open_stage_log(data_dir: Path):
    path = data_dir / STAGE_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        if path.stat().st_size > STAGE_LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ROTATED_SUFFIX))
    return open(path, "a", encoding="utf-8")


@contextlib.contextmanager
def _quiet(log):
    """Send stdout and stderr, the file descriptors as well as ``sys``'s, to ``log`` for the block."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(STDOUT_FD), os.dup(STDERR_FD)]
    try:
        os.dup2(log.fileno(), STDOUT_FD)
        os.dup2(log.fileno(), STDERR_FD)
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            yield
    finally:
        # The restore must run even when the log cannot take the tick's lines.
        with contextlib.suppress(OSError):
            log.flush()
        os.dup2(saved[0], STDOUT_FD)
        os.dup2(saved[1], STDERR_FD)
        for fd in saved:
            os.close(fd)


def _quiet_stage(name: str, stage, data_dir: Path, *args) -> None:
    """Run a stage that must not speak to the operator: nothing on the run's streams, no exception out."""
    try:
        log = _open_stage_log(data_dir)
    except OSError as e:
        # Losing the log must not stop onboarding: the stage still runs, unheard.
        _log(f"cannot open the stage log, so the {name} stage runs without one: {e}")
        log = open(os.devnull, "w", encoding="utf-8")
    try:
        with log, _quiet(log):
            try:
                stage(data_dir, *args)
            except Exception as e:  # noqa: BLE001 - the next tick retries; delivery must still run
                _log(f"the {name} stage failed: {e!r}")
    except OSError as e:
        _log(f"could not write the stage log for the {name} stage: {e}")


def first_run_audits(data_dir: Path, now: float) -> None:
    state = read_state(data_dir)
    if state.get(STATE_DONE):
        return
    filed = scan_filed(data_dir)
    if not state:
        # Not started yet: the checks that decide whether, and when, the chain starts.
        marker = data_dir / SCAN_FILED_MARKER
        if filed is None and marker.is_file() and now - marker.stat().st_mtime >= NEW_INSTALL_SECONDS:
            # A marker the hand-off refuses (no readable task_id) starts nothing; a day on, the
            # stage stops waiting for it rather than ticking for good.
            skip(data_dir, SKIP_NO_SWEEP, now)
            return
        if filed is not None and now - filed[1] >= NEW_INSTALL_SECONDS:
            skip(data_dir, SKIP_NOT_NEW if scan_finished(data_dir, filed[0]) else SKIP_UNSETTLED, now)
            return
        # No repository check: with none registered each audit keeps its report in the report store
        # (the fleet-audit skill's "No forge configured").
        if not scan_settled(data_dir, now):
            return
    advance_chain(data_dir, state, now, since=filed[1] if filed is not None else None)


def finished(data_dir: Path, now: float) -> bool:
    """Every stage is done, and the report was claimed long enough ago that no run still posts it,
    and on the conversation path its post recorded an outcome, and no lost summary can still be
    re-sent (``bootstrap_delivery.pending_resends``, which its window bounds)."""
    state = read_state(data_dir)
    if not state.get(STATE_DONE):
        return False
    claimed = bootstrap_delivery._completed_at(data_dir)
    return (
        claimed is not None
        and now - claimed >= bootstrap_delivery.RETIRE_AFTER_SECONDS
        and bootstrap_delivery.delivery_settled(data_dir)
        and not bootstrap_delivery.pending_resends(data_dir, state, now)
    )


def main(data_dir: Path | None = None, now: float | None = None) -> int:
    data_dir = data_dir or _data_dir()
    now = time.time() if now is None else now
    if finished(data_dir, now):
        bootstrap_delivery._retire_jobs()
        retire()
        return 0
    # Delivery first: the scheduler snapshots this job's `deliver`/`origin` when the run starts, so
    # the report must be claimed within seconds of that, as the old delivery job's was. Behind the
    # scan and the audits stage (a trigger subprocess can take 30 s), a chat linked in between
    # would be missed and the report posted to the old destination.
    code = bootstrap_delivery.main(data_dir)
    _quiet_stage("scan", bootstrap_scan_gate.main, data_dir)
    _quiet_stage("first-run audits", first_run_audits, data_dir, now)
    _quiet_stage("lost summaries", bootstrap_delivery.resend_lost_summaries, data_dir, now)
    return code


if __name__ == "__main__":
    sys.exit(main())
