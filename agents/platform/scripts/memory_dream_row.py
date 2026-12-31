#!/usr/bin/env python3
"""The decision-memory dream pass as a helpers script row (#9951).

A built-in schedule on the helpers profile (#5622) runs this as a script-run
task, with no model turn. It replaces `github_scan_gate.py`'s `memory_dream`
sweep on the Hermes `github-repo-watcher` job: the live row `memory-dream`
runs it live, and the operator renders that row only in the release whose
roster no longer ships the watcher (there is no per-sweep stand-down). The canary,
`memory-dream-canary`, runs it with `dry_run`: a shadow run that records which
repositories a live run would dream for and posts nothing.

The due rule is the Hermes sweep's (`sweep_memory_dream`): a repository never
dreamed comes first, then the one whose last dream is oldest, once the
interval has passed. The sweep takes one repository a 10-minute tick; this
row runs hourly and takes up to six, the same throughput, with one tick of
slack in the due check.

A live run calls `curator dream --repo-id <repo> --nats-only` for each due
repository, through the worker image's client with the bus settings the worker
hands a helpers script whose entry opts in to the bus. It moves a repository's
cursor only when its dream succeeds. A report with findings that differs from
the last one printed (hash and revision) prints the sweep's diary
(`dream_diary`, the module the sweep uses); the schedule posts the run's
result in the home channel, and a quiet run prints exactly `[SILENT]`, which
isn't posted. The diary's hash is committed when it is printed: a post that
then fails shows on the schedule's status and isn't repeated until the report
changes. No curator answering stops the run and backs off for about an hour (less
the due check's start-time slack), as the sweep does. A run starts no dream it can't finish inside RUN_BUDGET_S, under
the entry's 300-second limit: the repositories left stay due for the next
run, and what the run did is saved. Without the bus settings or the client, a
live run fails and says why, so a live row that can't reach the curator shows
on the schedule's status rather than passing as quiet.
A managed list that comes back empty while the state holds repositories (a
pod started before the first gitops copy) leaves the state as it was.

Its inputs are task parameters (`KA_PARAM_<NAME>`), set by the operator:
- `dry_run`: a canary's run (above).
- `interval_hours`: hours between two dreams of one repository, clamped to
  [1, 168] as the Hermes sweep clamps it; unset or malformed is 24.
- `enabled`: "false" (the agent's `DECISION_MEMORY_DREAM`) turns dreams off, as
  it turns the sweep off: the run decides nothing and writes nothing.

Its state is one record a run in the audit-report store (#5619), under its own
schedule's stream, through the broker's report routes, as
`feedback_prompt_row.py` keeps its own. It never reads or writes the Hermes
sweep's `memory/repo_scan_state.json`: the two states never meet, so neither
can move the other's cursor. The state holds, per repository, its last dream,
and the revision and hash of the last diary printed.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dream_diary  # noqa: E402 - beside this script, here and in the worker image

# report_status and audit_report, as the worker image ships them for the
# fleet-audit profile (a2a/Dockerfile.worker).
WORKER_REPORT_SCRIPTS = "/opt/kube-agents/scripts/fleet-audit"

PARAM_PREFIX = "KA_PARAM_"
DRY_RUN_PARAM = "DRY_RUN"
INTERVAL_HOURS_PARAM = "INTERVAL_HOURS"
ENABLED_PARAM = "ENABLED"
# The Hermes sweep turns dreams off only on an explicit false (github_scan_gate.py
# _memory_dream_enabled, _FALSY_ENV_VALUES), held equal by the tests.
ENABLED_FALSE = frozenset({"0", "false", "no", "off", "disabled"})
# Unset, empty or an explicit false is a live run; the operator's canary rows set "true".
DRY_RUN_FALSE = frozenset({"", "false", "0", "no", "off"})

# The Hermes sweep's bounds (github_scan_gate.py DEFAULT/MIN/MAX_DREAM_INTERVAL_HOURS,
# MAX_DREAM_REPOS_PER_TICK), held equal by the tests.
DEFAULT_INTERVAL_HOURS = 24
MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 168
# The Hermes sweep dreams for one repository a 10-minute tick; this row runs
# hourly, so it decides for up to six a run: the same throughput, so its record
# keeps pace with the sweep's (MAX_DREAM_REPOS_PER_TICK times six ticks).
HERMES_REPOS_PER_TICK = 1
HERMES_TICKS_PER_RUN = 6
MAX_REPOS_PER_RUN = HERMES_REPOS_PER_TICK * HERMES_TICKS_PER_RUN
# A run starts a little before or after the hour each time (scheduling, image pull, container
# start), and the due rule compares exact seconds, so without slack a repository due on the hour
# would slip a whole run. The sweep's own slack is its 10-minute tick; the row allows the same.
HERMES_TICK_SECONDS = 600
DUE_GRACE_SECONDS = HERMES_TICK_SECONDS

SILENT = "[SILENT]"
# A live run without the bus settings or the client: the entry has no bus opt-in.
NO_BUS = "no curator bus settings for a live run"
# The bus URL the worker hands a script whose entry opts in to the bus.
BUS_URL_ENV = "NATS_URL"
# The live run's curator call, as the Hermes sweep makes it (github_scan_gate:
# CURATOR_DREAM_TIMEOUT_S, CURATOR_NO_RESPONDERS_EXIT_CODE,
# DREAM_NO_RESPONDERS_BACKOFF_SECONDS), by the worker image's client at its
# absolute path, with the bus settings the worker hands an opted-in helpers
# script (#10538).
CURATOR = "/usr/local/bin/curator"
CURATOR_DREAM_TIMEOUT_S = 120
CURATOR_NO_RESPONDERS_EXIT_CODE = 2
NO_RESPONDERS_BACKOFF_SECONDS = 3600
# A run's own budget, under the helpers entry's timeoutSeconds (300, which the
# worker enforces): a run starts no dream that could outlast it, so a run that
# meets slow dreams saves what it did instead of being killed before its save.
RUN_BUDGET_S = 240
STATE_NO_RESPONDERS_AT = "no_responders_at"
STATE_LAST_REVISION = "last_revision"
STATE_LAST_REPORT_HASH = "last_report_hash"
LOG_PREFIX = "memory_dream_row"
STATE_VERSION = 1
STATE_REPOS = "repos"
STATE_LAST_DREAM_AT = "last_dream_at"
STATE_SELECTED = "selected"
RING_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"


class StoreError(Exception):
    """The store couldn't answer, or a write failed. Exit 1, nothing printed."""


def param(name: str) -> str | None:
    return os.environ.get(PARAM_PREFIX + name)


def dry_run() -> bool:
    return (param(DRY_RUN_PARAM) or "").strip().lower() not in DRY_RUN_FALSE


def interval_seconds(raw: str | None) -> int:
    """`interval_hours` as seconds, clamped as the Hermes sweep clamps it."""
    try:
        hours = int((raw or "").strip())
    except ValueError:
        hours = DEFAULT_INTERVAL_HOURS
    return max(MIN_INTERVAL_HOURS, min(MAX_INTERVAL_HOURS, hours)) * 3600


def decide(previous: dict | None, repos: list[str], now: float, interval: int) -> tuple[list[str], dict]:
    """The repositories this run would dream for, and the state it leaves.

    A repository with no recorded dream comes first, in the managed list's
    order; then those whose last dream is at least `interval` old, oldest
    first. At most MAX_REPOS_PER_RUN are chosen, and each chosen one's
    `last_dream_at` becomes `now`. A repository no longer managed drops out
    of the state; a malformed or non-finite entry reads as never dreamed, and
    one ahead of now as not yet due.
    """
    before = (previous or {}).get(STATE_REPOS) if isinstance(previous, dict) else None
    before = before if isinstance(before, dict) else {}
    due: list[tuple[int, float, int, str]] = []
    kept: dict[str, dict] = {}
    for index, repo in enumerate(repos):
        entry = before.get(repo)
        last = entry.get(STATE_LAST_DREAM_AT) if isinstance(entry, dict) else None
        if isinstance(last, (int, float)) and not isinstance(last, bool) and math.isfinite(last):
            kept[repo] = {STATE_LAST_DREAM_AT: int(last)}
            # A time ahead of now (clock skew) is not yet due, as the sweep reads it.
            if now - last >= interval - DUE_GRACE_SECONDS:
                due.append((1, float(last), index, repo))
        else:
            due.append((0, 0.0, index, repo))
    due.sort()
    chosen = [repo for _, _, _, repo in due[:MAX_REPOS_PER_RUN]]
    for repo in chosen:
        kept[repo] = {STATE_LAST_DREAM_AT: int(now)}
    return chosen, {"v": STATE_VERSION, STATE_REPOS: kept, STATE_SELECTED: chosen}


GITOPS_STATE_DIR = "/etc/gitops"
UNAVAILABLE = "repo list unavailable"


class ReposUnavailable(Exception):
    """The managed list can't be read: not 'nothing managed', which is a known-empty list."""


def managed_repos(state_dir: str = GITOPS_STATE_DIR) -> list[str]:
    """The install's managed repositories, as the Hermes sweep reads them.

    Read through gitops_workspace from the gitops state every profile worker
    mounts at /etc/gitops: the operator's cleaned copy in the profile namespace
    (copyProfileGitopsState, #7639), with no credential in a URL and no project
    repository. Three answers are told apart, so a shadow record never shows a
    false "nothing due":
    - no mount (an operator without the copy): ReposUnavailable, before
      gitops_workspace is called at all, since with no mount it would fall
      back to kubectl;
    - a list the operator could not copy (its unusable sentinel), or any
      other refusal from gitops_workspace: ReposUnavailable;
    - a parsed list, possibly empty: the list. A mount with no managed_repos
      key reads as empty, as gitops_workspace reads it: an install with no
      repository registered, which the copy writes empty. A pod started before
      the first copy reads the same, for at most one run.
    """
    if not os.path.isdir(state_dir):
        raise ReposUnavailable(f"no gitops state is mounted at {state_dir}")
    if WORKER_REPORT_SCRIPTS not in sys.path:
        sys.path.insert(0, WORKER_REPORT_SCRIPTS)
    import gitops_workspace  # noqa: PLC0415 -- the worker image's, in the fleet-audit directory

    try:
        repos = list(gitops_workspace.get_managed_repos())
        # An empty answer from a value that is there is the reader refusing it (the
        # operator's unusable sentinel, or a list that doesn't parse), not "nothing
        # managed": gitops_workspace tells the two apart the same way.
        if not repos and gitops_workspace.managed_repos_registered():
            raise ReposUnavailable("the managed list holds a value the reader cannot use")
    except ReposUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 -- any refusal is "unavailable", never "nothing managed"
        raise ReposUnavailable(f"the managed list could not be read: {exc}") from None
    return repos


def _report_status():
    if WORKER_REPORT_SCRIPTS not in sys.path:
        sys.path.insert(0, WORKER_REPORT_SCRIPTS)
    import report_status  # noqa: PLC0415 -- the worker image's, found above

    return report_status


def record_bytes(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


class Store:
    """This run's stream in the broker's audit-report store."""

    def __init__(self, client: Any, stream: str, repo: str, run: str, errors: tuple = ()):
        self.client, self.stream, self.repo, self.run, self.errors = client, stream, repo, run, errors

    def current(self) -> dict | None:
        """The state of the run `latest` names, or None when there is no `latest` yet.

        As feedback_prompt_row.py reads its own: only through `latest`, which only
        this schedule's runs write, and a state that is gone, not JSON or another
        version is an error, never a fresh start that would re-decide every
        repository.
        """
        rs = _report_status()
        stamp = f"{rs.REPORT_WRITER_BUILTIN}:{self.stream}:"
        try:
            writer = self.client.latest_writer(self.stream, self.repo)
            if writer is None:
                return None
            if not writer.startswith(stamp):
                raise StoreError(f"latest was written by {writer!r}, not this schedule's run")
            run = writer[len(stamp):]
            data = self.client.read_run_record(rs.STATE_RECORD_PREFIX, self.stream, self.repo, run)
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the state could not be read: {exc}") from None
        if data is None:
            raise StoreError(f"latest names {run}, whose state-{run} is gone")
        try:
            state = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise StoreError(f"state-{run} is not JSON") from None
        if not isinstance(state, dict) or state.get("v") != STATE_VERSION:
            raise StoreError(f"state-{run} is not a version-{STATE_VERSION} state")
        return state

    def save(self, state: dict, now: datetime) -> None:
        """Ring entry, state, latest: in that order."""
        rs = _report_status()
        envelope = {
            "audit_id": self.stream,
            "repo": self.repo,
            "finished_at": now.astimezone(timezone.utc).isoformat(),
            "status": "ok",
            "silent_ok": True,
        }
        # A canary's run (dry_run) is a shadow stream, which the store's default views leave out.
        if dry_run():
            envelope[rs.SHADOW_KEY] = True
        text = (json.dumps(envelope, indent=2, sort_keys=True) + "\n").encode("utf-8")
        done = "none"
        try:
            self.client.write_run(self.stream, self.repo, f"{now.strftime(RING_STAMP_FORMAT)}.json", text)
            done = "the ring entry"
            self.client.write_run_record(rs.STATE_RECORD_PREFIX, self.stream, self.repo, self.run,
                                         record_bytes({**state, "run_id": self.run}))
            done = "the ring entry and state"
            self.client.write_latest(self.stream, self.repo, text)
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the store refused a write after {done}: {exc}") from None


def open_store() -> Store:
    """This pod's run in the broker store: its task, its schedule's stream, the install's key."""
    rs = _report_status()
    run = rs.task_id_from_credential()
    stream = rs.task_trigger_stream()
    if not run or not stream:
        raise StoreError("no scheduled task: this runs only as its built-in schedule's run")
    store = rs.BrokerReportStore(os.environ.get(rs.BROKER_URL_ENV, "").strip())
    import audit_report  # noqa: PLC0415 -- the worker image's, beside report_status

    try:
        repo = audit_report.shadow_store_repo(stream)
    except Exception as exc:  # noqa: BLE001 -- any refusal to name the key is one line
        raise StoreError(f"the install's report-store key could not be read: {exc}") from None
    return Store(store, stream, repo, run, (rs.ReportStoreError,))


def _log(text: str) -> None:
    sys.stderr.write(f"{LOG_PREFIX}: {text}\n")


def due_repos(previous: dict | None, repos: list[str], now: float, interval: int) -> list[str]:
    """The repositories a live run dreams for: decide's choice, without moving
    any cursor (a live run moves one only when its dream succeeds)."""
    chosen, _ = decide(previous, repos, now, interval)
    return chosen


def _entries(previous: dict | None, repos: list[str]) -> dict[str, dict]:
    """The previous state's entries for the repositories still managed, each
    with only the fields this row reads."""
    before = (previous or {}).get(STATE_REPOS) if isinstance(previous, dict) else None
    before = before if isinstance(before, dict) else {}
    kept: dict[str, dict] = {}
    for repo in repos:
        entry = before.get(repo)
        if not isinstance(entry, dict):
            continue
        last = entry.get(STATE_LAST_DREAM_AT)
        if not (isinstance(last, (int, float)) and not isinstance(last, bool) and math.isfinite(last)):
            continue
        out = {STATE_LAST_DREAM_AT: int(last)}
        for key in (STATE_LAST_REVISION, STATE_LAST_REPORT_HASH):
            if isinstance(entry.get(key), str):
                out[key] = entry[key]
        kept[repo] = out
    return kept


class NoResponders(Exception):
    """No curator answered on the bus: the run backs off, as the sweep does."""


def run_dream(repo: str, runner=subprocess.run) -> dict | None:
    """The curator's dream report for repo, or None when this repository's
    dream failed (its cursor stays). NoResponders when no curator answered."""
    try:
        proc = runner([CURATOR, "dream", "--repo-id", repo, "--nats-only"], capture_output=True, text=True,
                      timeout=CURATOR_DREAM_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError) as exc:
        _log(f"curator dream for {repo} did not complete: {type(exc).__name__}")
        return None
    if proc.returncode != 0:
        combined = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
        if proc.returncode == CURATOR_NO_RESPONDERS_EXIT_CODE or "no responders" in combined:
            raise NoResponders(repo)
        _log(f"curator dream for {repo} failed: exit {proc.returncode}")
        return None
    try:
        report = json.loads((proc.stdout or "").strip())
    except ValueError:
        _log(f"curator dream for {repo} returned invalid JSON")
        return None
    if not isinstance(report, dict):
        _log(f"curator dream for {repo} returned non-object JSON")
        return None
    return report


def live_run(previous: dict | None, repos: list[str], now: float, interval: int, runner=subprocess.run,
             monotonic: Callable[[], float] = time.monotonic) -> tuple[list[str], dict]:
    """A live run: the diaries to print, and the state it leaves.

    For each due repository, the curator's dream; a repository whose dream
    failed keeps its cursor. A report with no findings, or the same as the
    last one printed (hash and revision), prints nothing and moves the
    cursor. A changed report with findings prints the sweep's diary and
    commits its hash when printed: a post that then fails is recorded on the
    schedule and not repeated until the report changes. No curator answering
    stops the run and backs off for NO_RESPONDERS_BACKOFF_SECONDS, less the start-time
    slack the due check allows (DUE_GRACE_SECONDS). A managed
    list that came back empty while the state held repositories keeps the
    state as it was: an empty list before the first gitops copy is not the
    install dropping every repository.
    """
    prev = previous if isinstance(previous, dict) else {}
    prev_repos = prev.get(STATE_REPOS) if isinstance(prev.get(STATE_REPOS), dict) else {}
    if not repos and prev_repos:
        return [], prev
    state = {"v": STATE_VERSION, STATE_REPOS: _entries(previous, repos), STATE_SELECTED: []}
    backoff = prev.get(STATE_NO_RESPONDERS_AT)
    if isinstance(backoff, (int, float)) and not isinstance(backoff, bool) and 0 <= now - backoff < NO_RESPONDERS_BACKOFF_SECONDS - DUE_GRACE_SECONDS:
        state[STATE_NO_RESPONDERS_AT] = int(backoff)
        return [], state
    diaries: list[str] = []
    started = monotonic()
    for repo in due_repos(previous, repos, now, interval):
        if monotonic() - started + CURATOR_DREAM_TIMEOUT_S > RUN_BUDGET_S:
            # Left due for the next run; what this one did is saved.
            _log(f"run budget reached; {repo} and the rest wait for the next run")
            break
        try:
            report = run_dream(repo, runner)
        except NoResponders:
            state[STATE_NO_RESPONDERS_AT] = int(now)
            break
        if report is None:
            continue
        state[STATE_SELECTED].append(repo)
        entry = state[STATE_REPOS].setdefault(repo, {})
        revision = str(report.get("revision") or "").strip()
        entry[STATE_LAST_DREAM_AT] = int(now)
        if not dream_diary._dream_report_has_findings(report):
            entry[STATE_LAST_REVISION], entry[STATE_LAST_REPORT_HASH] = revision, ""
            continue
        report_hash = dream_diary._dream_report_hash(repo, report)
        if report_hash == entry.get(STATE_LAST_REPORT_HASH) and revision == entry.get(STATE_LAST_REVISION):
            continue
        diary = dream_diary._format_dream_diary(repo, report)
        entry[STATE_LAST_REVISION] = revision
        entry[STATE_LAST_REPORT_HASH] = report_hash if diary else ""
        if diary:
            diaries.append(diary)
    return diaries, state


def main(store_factory: Callable[[], Store] = open_store, repos_source: Callable[[], list[str]] = managed_repos,
         clock: Callable[[], datetime] | None = None, out=None, runner=subprocess.run) -> int:
    out = out if out is not None else sys.stdout
    if (param(ENABLED_PARAM) or "").strip().lower() in ENABLED_FALSE:
        out.write(SILENT + "\n")
        out.flush()
        return 0
    if not dry_run() and not (os.environ.get(BUS_URL_ENV, "").strip() and os.path.exists(CURATOR)):
        # Without the bus settings (the entry's bus opt-in) or the client, a
        # live run fails and says why, so a live row that can't reach the
        # curator shows on the schedule's status; it reads and writes nothing.
        _log("no curator on the bus for this run; nothing dreamed")
        out.write(NO_BUS + "\n")
        out.flush()
        return 1
    when = clock() if clock is not None else datetime.now(timezone.utc)
    try:
        repos = repos_source()
    except ReposUnavailable as exc:
        # Its result says so, and no state is written: never a false "nothing due".
        _log(str(exc))
        out.write(UNAVAILABLE + "\n")
        out.flush()
        return 1
    interval = interval_seconds(param(INTERVAL_HOURS_PARAM))
    try:
        store = store_factory()
        previous = store.current()
        if dry_run():
            chosen, state = decide(previous, repos, when.timestamp(), interval)
            diaries = []
            if chosen:
                _log(f"a live run would dream for {', '.join(chosen)}")
        else:
            diaries, state = live_run(previous, repos, when.timestamp(), interval, runner=runner)
        store.save(state, when)
    except StoreError as exc:
        _log(str(exc))
        return 1
    # A canary records its decision in its own stream and posts nothing; a
    # live run prints the diaries, which the schedule posts, or [SILENT].
    out.write(("\n\n".join(diaries) if diaries else SILENT) + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
