#!/usr/bin/env python3
"""The feedback request as a helpers script row (#9839): once per install.

A built-in schedule on the helpers profile (#5622) runs this as a script-run
task, with no model turn, at the Hermes job's time, 13:00 UTC daily. It ships
as the canary `feedback-prompt-canary`; the live row replaces the Hermes job
later. What it prints is the run's result, which the gateway posts in the
install's home channel. A quiet run prints exactly `[SILENT]`, because an
empty result is posted. The message and the delay format are
`feedback_prompt.py`'s, the Hermes job this replaces.

Its inputs are task parameters (`KA_PARAM_<NAME>`), which the operator sets on
the row:

- `installed_at`: the PlatformAgent's creation time (RFC 3339).
- `enabled` and `delay`: the PlatformAgent's `FEEDBACK_PROMPT_ENABLED` and
  `FEEDBACK_PROMPT_DELAY`, read as `feedback_prompt.py` reads them. Off means
  the run does nothing and writes nothing.
- `dry_run`: a canary's run. It decides and records its decision in its own
  stream, as a live run would, and prints `[SILENT]` whatever it decided.

When it asks: on Hermes's schedule, computed rather than carried over. Hermes
armed on its first tick after the install, the first 13:00 UTC after
`installed_at`, and asked on the first later tick at least the delay after
that (less `feedback_prompt.due`'s slack). That tick is `hermes_due`. The row
asks on the first run at or after `hermes_due`, so a new install is asked when
Hermes would have asked it.

Hermes ran this request in every release before the row. So when the row's
first run came a tick or more after `hermes_due`, Hermes asked on that tick (or
the request was off), and the row records it as sent without posting. A first
run on `hermes_due`'s own tick or before it asks, because Hermes never reached
that tick. An install that turns the request on after its due date isn't asked.
Neither is one whose Hermes armed a tick later than computed, because its pod
wasn't up for the first 13:00 after the install, when its upgrade lands on its
due day. Both fail silent, never twice. A recreated PlatformAgent is a new
install.

Its state is one record a run in the audit-report store (#5619), under its own
schedule's stream, through the broker's report routes. A run writes only its
own `state-<run>`, and the next run reads the state of the run `latest` names,
and only that (never the ring). Only two runs ever write: the first run, which
records when the row first ran (`first_seen`), and the run that settles the
request (`sent`).

At most once: the settling run writes its ring entry, its state and `latest`,
in that order, and prints only once all three are written. The claim counts
from `latest` on. A run that dies after `latest` never posts, and its successor
stays silent. A run whose writes stop short of `latest` printed nothing, and
the next run reads the run before it, so it asks. With no `latest` at all, the
next run takes `first_seen` from this schedule's earliest ring entry, since a
run that failed after its ring entry did run then. A run that fails at its ring
entry writes no state, so failures there never crowd the state `latest` names
out of the store's history (it keeps 14 state records and 14 ring entries). A
run that fails at `latest` does write its state. Fourteen of those in a row,
before the request settles, push out the state `latest` names, and every later
run then fails, printing nothing. With no `latest`, fourteen failures after
their ring entries push out the earliest entry, and the row reads as having
first run after the due tick. Both need fourteen consecutive store failures
on a once-per-install path, and both fail toward silence, never twice.
The operator runs one run of a schedule at a time.

Exit 0 on a decided run, 1 when an input or the store fails; the reason goes
to stderr, and nothing is printed.
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import feedback_prompt as fp  # noqa: E402 -- copied beside this script in the worker image

# report_status and audit_report, as the worker image ships them for the
# fleet-audit profile (a2a/Dockerfile.worker).
WORKER_REPORT_SCRIPTS = "/opt/kube-agents/scripts/fleet-audit"

PARAM_PREFIX = "KA_PARAM_"
INSTALLED_AT_PARAM = "INSTALLED_AT"
ENABLED_PARAM = "ENABLED"
DELAY_PARAM = "DELAY"
DRY_RUN_PARAM = "DRY_RUN"
# Unset, empty or an explicit false is a live run; the operator's canary rows set "true".
DRY_RUN_FALSE = frozenset({"", "false", "0", "no", "off"})

SILENT = "[SILENT]"
LOG_PREFIX = "feedback_prompt_row"
STATE_VERSION = 1
RING_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"

DAY = fp.UNIT_SECONDS["d"]
# The Hermes job's tick, and the row's schedule (feedbackPromptSchedule in the
# operator): 13:00 UTC, as seconds into the UTC day.
TICK_SECONDS_OF_DAY = 13 * 3600
# How far a run may sit from its tick: the seconds a tick's phase drifts by,
# the Job's start, and the schedule's starting deadline. Far below the day
# between ticks, so it never moves a decision by a tick.
TICK_TOLERANCE_SECONDS = 3600

HOW_POSTED = "posted"
HOW_BEFORE_ROW = "before-row"


class StoreError(Exception):
    """The store couldn't answer, or a write failed. Exit 1, nothing printed."""


def param(name: str) -> str | None:
    return os.environ.get(PARAM_PREFIX + name)


def dry_run() -> bool:
    return (param(DRY_RUN_PARAM) or "").strip().lower() not in DRY_RUN_FALSE


def parse_installed_at(value: str | None) -> float:
    """`installed_at` as epoch seconds. Raises ValueError for a missing or bad value."""
    if value is None or not value.strip():
        raise ValueError(f"{PARAM_PREFIX}{INSTALLED_AT_PARAM} is unset: the operator sets it on the row")
    text = value.strip()
    try:
        when = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        raise ValueError(f"{PARAM_PREFIX}{INSTALLED_AT_PARAM}={value!r} is not an RFC 3339 time") from None
    if when.tzinfo is None:
        raise ValueError(f"{PARAM_PREFIX}{INSTALLED_AT_PARAM}={value!r} has no time zone")
    return when.timestamp()


def hermes_due(installed_at: float, delay: int) -> float:
    """The tick the Hermes job asked on, for an install at `installed_at`.

    Its first tick, the first 13:00 UTC after the install, arms and asks
    nothing. It asks on the first later tick `t` with `fp.due(first, t, delay)`.
    """
    day_start = math.floor(installed_at / DAY) * DAY
    first = day_start + TICK_SECONDS_OF_DAY
    if first <= installed_at:
        first += DAY
    # first is a whole second and ticks fall a whole day apart, so fp.due's test
    # is exactly ticks * DAY >= delay - slack: integer ceiling division, with
    # no float to round (delay has no upper bound).
    slack = fp.DUE_SLACK_SECONDS if delay >= DAY else 0
    ticks = max(1, -(-(delay - slack) // DAY))
    assert fp.due(first, first + ticks * DAY, delay)
    return first + ticks * DAY


def decide(previous: dict | None, due: float, now: float, ran_before: float | None = None) -> tuple[str, dict | None]:
    """What this run does: `(action, state to write or None)`, for Hermes's tick `due`.

    `ran_before` is when an earlier run of the row ran without publishing
    (Store.earliest_run), for a stream with no `latest`.

    Actions: `silent` (write nothing), `first` (record first_seen, stay
    silent), `before-row` (record sent, stay silent) and `post` (record sent,
    then print).
    """
    if previous is not None and previous.get("sent") is True:
        return "silent", None
    first_seen = previous.get("first_seen") if previous is not None else None
    if not isinstance(first_seen, (int, float)) or isinstance(first_seen, bool):
        first_seen = None
    if first_seen is None and ran_before is not None:
        first_seen = ran_before
    if now < due - TICK_TOLERANCE_SECONDS:
        if first_seen is None:
            return "first", {"v": STATE_VERSION, "first_seen": int(now), "sent": False}
        return "silent", None
    seen = now if first_seen is None else first_seen
    state = {"v": STATE_VERSION, "first_seen": int(seen), "sent": True, "sent_at": int(now)}
    # The row first ran a tick or more after Hermes's: Hermes's tick asked.
    if seen >= due + DAY - TICK_TOLERANCE_SECONDS:
        return HOW_BEFORE_ROW, {**state, "how": HOW_BEFORE_ROW}
    return "post", {**state, "how": HOW_POSTED}


def _report_status():
    if WORKER_REPORT_SCRIPTS not in sys.path:
        sys.path.append(WORKER_REPORT_SCRIPTS)
    import report_status  # noqa: PLC0415 -- the worker image's, found above

    return report_status


def record_bytes(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


class Store:
    """This run's stream in the broker's audit-report store."""

    def __init__(self, client: Any, stream: str, repo: str, run: str, errors: tuple = ()):
        self.client, self.stream, self.repo, self.run, self.errors = client, stream, repo, run, errors

    def current(self) -> dict | None:
        """The state of the run `latest` names, or None when there is no `latest` yet.

        Only through `latest`, never the ring: a run whose writes stopped short
        of `latest` printed nothing, so its state must not count. (report_status's
        current_run_record falls back to the ring, which would read such a run's
        claim and stay silent for good.)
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

    def earliest_run(self) -> float | None:
        """When this schedule's earliest ring entry was written, or None: for a stream with no `latest`.

        A run that fails after its ring entry printed nothing, but it did run
        then, so its stamp is when the row first ran. Only the time is read,
        never a claim.
        """
        rs = _report_status()
        stamp = f"{rs.REPORT_WRITER_BUILTIN}:{self.stream}:"
        try:
            for name in self.client.list_runs(self.stream, self.repo):
                if (self.client.run_writer(self.stream, self.repo, name) or "").startswith(stamp):
                    return datetime.strptime(name.removesuffix(".json"), RING_STAMP_FORMAT).replace(
                        tzinfo=timezone.utc).timestamp()
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the run list could not be read: {exc}") from None
        return None

    def save(self, state: dict, now: datetime) -> None:
        """Ring entry, state, latest: in that order, and all before anything prints."""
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
            # The ring entry first: a run that fails there writes no state, so
            # those failures never push out (STATE_HISTORY) the state latest names.
            self.client.write_run(self.stream, self.repo, f"{now.strftime(RING_STAMP_FORMAT)}.json", text)
            done = "the ring entry"
            # The store takes a run record only when its run_id is the record's run.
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
    # Script mode clears the environment, so select_report_store's switch is
    # never set here: the broker store is the only one a helper reaches.
    store = rs.BrokerReportStore(os.environ.get(rs.BROKER_URL_ENV, "").strip())
    import audit_report  # noqa: PLC0415 -- the worker image's, beside report_status

    try:
        repo = audit_report.shadow_store_repo(stream)
    except Exception as exc:  # noqa: BLE001 -- any refusal to name the key is one line
        raise StoreError(f"the install's report-store key could not be read: {exc}") from None
    return Store(store, stream, repo, run, (rs.ReportStoreError,))


def _log(text: str) -> None:
    sys.stderr.write(f"{LOG_PREFIX}: {text}\n")


def main(store_factory: Callable[[], Store] = open_store, clock: Callable[[], datetime] | None = None,
         out=None) -> int:
    out = out if out is not None else sys.stdout
    if not fp.enabled(param(ENABLED_PARAM)):
        out.write(SILENT + "\n")
        return 0
    try:
        delay = fp.parse_delay(param(DELAY_PARAM))
        installed_at = parse_installed_at(param(INSTALLED_AT_PARAM))
    except ValueError as exc:
        _log(str(exc).replace(fp.DELAY_ENV, PARAM_PREFIX + DELAY_PARAM))
        return 1
    when = clock() if clock is not None else datetime.now(timezone.utc)
    try:
        store = store_factory()
        previous = store.current()
        ran_before = store.earliest_run() if previous is None else None
        action, state = decide(previous, hermes_due(installed_at, delay), when.timestamp(), ran_before)
        if state is not None:
            store.save(state, when)
    except StoreError as exc:
        _log(str(exc))
        return 1
    # A canary records its decision in its own stream and posts nothing.
    out.write(fp.MESSAGE if action == "post" and not dry_run() else SILENT + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
