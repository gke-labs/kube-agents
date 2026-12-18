#!/usr/bin/env python3
"""The decision-memory dream pass as a helpers script row (#9951), shipped as a canary.

A built-in schedule on the helpers profile (#5622) runs this as a script-run
task, with no model turn. It replaces `github_scan_gate.py`'s `memory_dream`
sweep on the Hermes `github-repo-watcher` job, which keeps running unchanged
until the live row takes its place. This release ships only the canary,
`memory-dream-canary`: a shadow run that decides which managed repository a
live run would dream for and records that in its own stream. It never runs
`curator dream`, never publishes to the curator, and never posts the dream
diary, so the canary and the Hermes sweep never do the same work twice.

The due rule is the Hermes sweep's (`sweep_memory_dream`): a repository never
dreamed comes first, then the one whose last dream is oldest, once the
interval has passed; at most one repository a run.

Its inputs are task parameters (`KA_PARAM_<NAME>`), set by the operator:
- `dry_run`: a canary's run. A live run is refused here: it needs the curator
  bus grant, which a later release adds with the live row.
- `interval_hours`: hours between two dreams of one repository, clamped to
  [1, 168] as the Hermes sweep clamps it; unset or malformed is 24.

Its state is one record a run in the audit-report store (#5619), under its own
schedule's stream, through the broker's report routes, as
`feedback_prompt_row.py` keeps its own. It never reads or writes the Hermes
sweep's `memory/repo_scan_state.json`: the two states never meet, so neither
can move the other's cursor. The state holds, per repository, when its last
(shadow) dream was decided.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# report_status and audit_report, as the worker image ships them for the
# fleet-audit profile (a2a/Dockerfile.worker).
WORKER_REPORT_SCRIPTS = "/opt/kube-agents/scripts/fleet-audit"

PARAM_PREFIX = "KA_PARAM_"
DRY_RUN_PARAM = "DRY_RUN"
INTERVAL_HOURS_PARAM = "INTERVAL_HOURS"
# Unset, empty or an explicit false is a live run; the operator's canary rows set "true".
DRY_RUN_FALSE = frozenset({"", "false", "0", "no", "off"})

# The Hermes sweep's bounds (github_scan_gate.py DEFAULT/MIN/MAX_DREAM_INTERVAL_HOURS,
# MAX_DREAM_REPOS_PER_TICK), held equal by the tests.
DEFAULT_INTERVAL_HOURS = 24
MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 168
MAX_REPOS_PER_RUN = 1

SILENT = "[SILENT]"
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
    of the state; a malformed entry reads as never dreamed.
    """
    before = (previous or {}).get(STATE_REPOS) if isinstance(previous, dict) else None
    before = before if isinstance(before, dict) else {}
    due: list[tuple[int, float, int, str]] = []
    kept: dict[str, dict] = {}
    for index, repo in enumerate(repos):
        entry = before.get(repo)
        last = entry.get(STATE_LAST_DREAM_AT) if isinstance(entry, dict) else None
        if isinstance(last, (int, float)) and not isinstance(last, bool) and last <= now:
            kept[repo] = {STATE_LAST_DREAM_AT: int(last)}
            if now - last >= interval:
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
    - no mount (an operator without the copy) or an empty one (a pod started
      before the first copy, which kubelet projects as only its `..data`
      entries): ReposUnavailable, before gitops_workspace is called at all,
      since with no mount it would fall back to kubectl;
    - a list the operator could not copy (its unusable sentinel), or any
      other refusal from gitops_workspace: ReposUnavailable;
    - a parsed list, possibly empty: the list.
    """
    try:
        entries = [name for name in os.listdir(state_dir) if not name.startswith(".")]
    except OSError:
        raise ReposUnavailable(f"no gitops state is mounted at {state_dir}") from None
    if not entries:
        raise ReposUnavailable(f"the gitops state at {state_dir} is empty: not copied yet")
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
        """The state of the run `latest` names, or None when there is no `latest` or no such state."""
        rs = _report_status()
        try:
            run = self.client.latest_run(self.stream, self.repo)
            if not run:
                return None
            data = self.client.read_run_record(rs.STATE_RECORD_PREFIX, self.stream, self.repo, run)
        except self.errors as exc:
            raise StoreError(f"the store could not be read: {exc}") from None
        if data is None:
            return None
        try:
            state = json.loads(data)
        except ValueError:
            return None
        return state if isinstance(state, dict) and state.get("v") == STATE_VERSION else None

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


def main(store_factory: Callable[[], Store] = open_store, repos_source: Callable[[], list[str]] = managed_repos,
         clock: Callable[[], datetime] | None = None, out=None) -> int:
    out = out if out is not None else sys.stdout
    if not dry_run():
        # The live row, with the curator bus grant it needs, is a later release (#9951).
        _log("a live run needs the curator bus grant, which this release does not carry; refusing.")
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
    try:
        store = store_factory()
        chosen, state = decide(store.current(), repos, when.timestamp(), interval_seconds(param(INTERVAL_HOURS_PARAM)))
        store.save(state, when)
    except StoreError as exc:
        _log(str(exc))
        return 1
    if chosen:
        _log(f"a live run would dream for {', '.join(chosen)}")
    # A canary records its decision in its own stream and posts nothing.
    out.write(SILENT + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
