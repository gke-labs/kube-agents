#!/usr/bin/env python3
"""The feedback request as a helpers script row (#9839): once per install.

The built-in schedule `feedback-prompt` runs this on the helpers profile
(#5622) as a script-run task, with no model turn, at the Hermes job's time
(13:00 UTC daily). What it prints is the run's result, which the gateway posts
in the install's home channel. A quiet run prints exactly `[SILENT]`, because
an empty result is posted. The message, the delay format and the due rule are
`feedback_prompt.py`'s, the Hermes job this replaces.

Its inputs are task parameters (`KA_PARAM_<NAME>`), which the operator sets on
the row:

- `installed_at`: the PlatformAgent's creation time (RFC 3339). The request is
  due at `installed_at` plus the delay.
- `enabled` and `delay`: the PlatformAgent's `FEEDBACK_PROMPT_ENABLED` and
  `FEEDBACK_PROMPT_DELAY`, read as `feedback_prompt.py` reads them. Off means
  the run does nothing and writes nothing.
- `dry_run`: a canary's run reads and decides, writes nothing, and prints
  `[SILENT]` whatever it decided; the decision goes to stderr.

Its state is one record a run in the audit-report store (#5619), under its own
schedule's stream, through the broker's report routes. A run writes only its
own `state-<run>`, and the next run reads the newest published run's through
`latest`. Only two runs ever write:

- **The first run** records when the row first ran (`first_seen`).
- **The run that settles the request** records `sent`. It either posts, or
  finds that Hermes already asked.

The Hermes job ran this request in every release before the row, ticking at
the same 13:00 UTC. Hermes counted its delay from its own first tick, which
came after the install, so it asked on a tick at or after this row's due time.
If Hermes asked, it did so on a tick before the row's first run, a day or more
earlier. So when the row first ran at least a day after the due time
(less the tick slack), Hermes asked, or the request was off, and the row
records it as sent without posting. Otherwise the row asks. An install that
turns the request on after its due date isn't asked, and neither is one
created in the few minutes after a tick whose upgrade lands on its due day
(HERMES_TICK_SECONDS). A recreated PlatformAgent is a new install.

At most once: the settling run writes its state, its ring entry and `latest`,
in that order, and prints only once all three are written. The next run reads
the state of the run `latest` names, so the claim counts from `latest` on. A
run that dies after `latest` never posts, and its successor stays silent. A run
whose writes stop short of `latest` printed nothing, so the next run asks. The
operator runs one run of a schedule at a time.

Exit 0 on a decided run, 1 when an input or the store fails; the reason goes
to stderr, and nothing is printed.
"""

from __future__ import annotations

import json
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
# As the operator's canary rows set it: only an explicit false is live.
DRY_RUN_FALSE = frozenset({"", "false", "0", "no", "off"})

SILENT = "[SILENT]"
LOG_PREFIX = "feedback_prompt_row"
STATE_VERSION = 1
RING_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"

# Hermes and the row tick a day apart at the same minute. A first run this long
# or longer after the due time came at least one tick after the due time's own,
# so Hermes's tick before it asked. A first run sooner than this is the due
# time's own tick, which Hermes never reached. The slack covers the seconds a
# tick's phase drifts by. It's smaller than feedback_prompt.DUE_SLACK_SECONDS
# because it costs the other way: an install whose first Hermes tick came a day
# or more after it (created in the minutes after a tick, or before one its pod
# wasn't up for) reads as asked when the upgrade lands between that day's tick
# and the next. Such an install isn't asked: silent, never twice.
HERMES_TICK_SECONDS = fp.UNIT_SECONDS["d"] - 5 * 60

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


def decide(previous: dict | None, due_at: float, now: float, delay: int) -> tuple[str, dict | None]:
    """What this run does: `(action, state to write or None)`.

    Actions: `silent` (write nothing), `first` (record first_seen, stay
    silent), `before-row` (record sent, stay silent) and `post` (record sent,
    then print).
    """
    if previous is not None and previous.get("sent") is True:
        return "silent", None
    first_seen = previous.get("first_seen") if previous is not None else None
    if not isinstance(first_seen, (int, float)) or isinstance(first_seen, bool):
        first_seen = None
    is_due = fp.due(due_at - delay, now, delay)
    if not is_due:
        if first_seen is None:
            return "first", {"v": STATE_VERSION, "first_seen": int(now), "sent": False}
        return "silent", None
    seen = now if first_seen is None else first_seen
    state = {"v": STATE_VERSION, "first_seen": int(seen), "sent": True, "sent_at": int(now)}
    if seen - due_at >= HERMES_TICK_SECONDS:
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
        rs = _report_status()
        try:
            found = rs.current_run_record(self.client, rs.STATE_RECORD_PREFIX, self.stream, self.repo)
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the state could not be read: {exc}") from None
        if found is None:
            return None
        run, data = found
        try:
            state = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise StoreError(f"state-{run} is not JSON") from None
        if not isinstance(state, dict) or state.get("v") != STATE_VERSION:
            raise StoreError(f"state-{run} is not a version-{STATE_VERSION} state")
        return state

    def save(self, state: dict, now: datetime) -> None:
        """State, ring entry, latest: in that order, so the claim is published before anything prints."""
        rs = _report_status()
        envelope = {
            "audit_id": self.stream,
            "repo": self.repo,
            "finished_at": now.astimezone(timezone.utc).isoformat(),
            "status": "ok",
            "silent_ok": True,
        }
        text = (json.dumps(envelope, indent=2, sort_keys=True) + "\n").encode("utf-8")
        done = "none"
        try:
            # The store takes a run record only when its run_id is the record's run.
            self.client.write_run_record(rs.STATE_RECORD_PREFIX, self.stream, self.repo, self.run,
                                         record_bytes({**state, "run_id": self.run}))
            done = "the state"
            self.client.write_run(self.stream, self.repo, f"{now.strftime(RING_STAMP_FORMAT)}.json", text)
            done = "the state and ring entry"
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
    store, _ = rs.select_report_store(None)
    if not isinstance(store, rs.BrokerReportStore):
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
    now = when.timestamp()
    due_at = installed_at + delay
    try:
        store = store_factory()
        action, state = decide(store.current(), due_at, now, delay)
        if dry_run():
            _log(f"dry run: {action}, due {fp.stamp(due_at)}, wrote nothing")
            out.write(SILENT + "\n")
            return 0
        if state is not None:
            store.save(state, when)
    except StoreError as exc:
        _log(str(exc))
        return 1
    out.write(fp.MESSAGE if action == "post" else SILENT + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
