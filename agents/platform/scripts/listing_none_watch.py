#!/usr/bin/env python3
"""listing_none_watch.py - say in chat when the broker has not been able to list a repository for a day.

The helpers script row (#5622, I-1030) that takes the place of the Hermes
repo watcher's ``listing_none`` sweep (``github_scan_gate.sweep_listing_none``).
This release ships it as a canary only, ``listing-none-watch-canary``: a dry
run whose result is delivered locally, beside the unchanged Hermes sweep.

The broker keeps a listing of the install's open proposals
(``proposal_listing.py``). A repository it cannot list is counted at the
proposals it last knew there, up to a bound; past the bound each such
repository answers unknown, and an unknown count holds an incident's automatic
pull request. One that has been on the broker's ``none`` list for
``LISTING_NONE_NOTICE_AFTER`` gets one notice, worded by the broker's reason
and by which of the two the broker answers. A run names at most
``LISTING_NONE_NOTICE_MAX_NAMED`` repositories and counts the rest in one line.
Crossing the bound after a notice posts that the pull requests are on hold, at
most once in ``LISTING_NONE_HELD_REPEAT_AFTER``; the end of a hold posts
nothing, and a hold ends only once no repository answers unknown. This is the
sweep's notice logic, unchanged, and the texts below are the sweep's own:
``github_scan_gate`` imports them from here.

Script mode. Run as the ``listing-none-watch`` script of the ``helpers``
AgentProfile, the worker starts it with no arguments and a cleared
environment: the broker hand-off (``CREDENTIAL_PROXY_URL`` and the two token
files) and the task's parameters as ``KA_PARAM_<NAME>``. It reads one broker
route made for it (``credential_proxy_client.LISTING_NONE_WATCH_LISTING_ROUTE``),
which answers the broker's kept listing from memory, cut to the repositories
the broker cannot list (state none or unknown) and the bound. A listed
repository is not in that answer, so a notice is kept only while its
repository is still there. A listing the install has off is answered as a
refusal with the code ``LISTING_OFF_CODE`` and a detail starting
``LISTING_OFF_DETAIL_PREFIX``: the run prints ``[SILENT]`` and writes nothing.
Any other failure to read the route fails the run (exit 1, one line on
stderr).

The record of what was told is the run's state record in the audit-report
store (``state-<task id>``, written once) on the row's own stream, found
through the stream's ``latest`` as the fleet-audit scripts find theirs
(``report_status.current_run_record``). It holds the Hermes record's keys: each
repository key told, with the time it was first counted, ``held`` while chat
has been told of a hold that has not ended, and ``heldAt``, the time chat was
last told of one; beside them its version and run. A run writes its state
record, then its ring entry and ``latest``, and only then prints. Delivery is
at most once: a run that saved its records and died before printing loses
that run's notices. A retry of the same task writes the same state record
again, which the store takes as the retry it is, and prints ``[SILENT]``,
since the record it starts from already holds those notices as told; a retry
whose record differs is refused (409) and prints ``[SILENT]`` too.
``KA_PARAM_DRY_RUN`` (the canary's) writes nothing and prints what the run
found, and what a run from an empty record would post (``dry_run_lines``).

First run. A stream with no state record and no seed has no record of what
the Hermes sweep told, so the run takes a baseline instead of posting: each
counted repository first counted at least ``LISTING_NONE_NOTICE_AFTER`` plus
``BASELINE_MARGIN`` ago is recorded as told, and a bound already crossed is
recorded as a hold told now, with nothing posted for either. The margin
leaves the Hermes sweep, which ticks every 10 minutes, time to have posted:
a repository past it was the sweep's to notice. One newer than that goes
through the notice logic in the same run. A dry run prints what
the baseline would record and writes nothing, so every canary run is a first
run.

The install's incident count reads the listing only with
``INCIDENT_TRIAGE_OPEN_PULL_REQUEST`` on and a limit above 0 in
``INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS``. The operator renders the row only
then (platformagent_builtin_listing_none_watch.go), so this script does not read
them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http import HTTPStatus
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Siblings: in the worker image, the helpers directory this script sits in
# (a2a/Dockerfile.worker); on the agent pod, `$HERMES_HOME/scripts`.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import repo_ref  # noqa: E402

# --------------------------------------------------------------------------
# The notice: the Hermes sweep's texts, times and record keys
# (github_scan_gate imports these, so the two say the same)
# --------------------------------------------------------------------------

LISTING_NONE_NOTICE_AFTER = timedelta(days=1)
LISTING_NONE_NOTICE_MAX_NAMED = 5
# No repository's key can be this: a key holds LISTING_KEY_SEPARATOR.
LISTING_NONE_RECORD_HELD_KEY = "held"
LISTING_NONE_RECORD_HELD_VALUE = "true"
LISTING_NONE_RECORD_HELD_AT_KEY = "heldAt"
LISTING_NONE_HELD_REPEAT_AFTER = timedelta(days=1)
LISTING_NONE_HELD_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
LISTING_NONE_CAUSE_DEFAULT = "⚠️ **{repo}:** Kage hasn't been able to list this repository on {forge} for a day."
LISTING_NONE_CAUSE = {
    "not_found": (
        "⚠️ **{repo}:** Kage hasn't been able to list this repository for a day, and {forge} now refuses to "
        "show it: it is gone, renamed, or hidden from Kage's credentials."
    ),
}
LISTING_NONE_FIX_DEFAULT = "An admin needs to check the repository, or remove it from the `repositories` list."
LISTING_NONE_FIX = {
    "not_found": (
        "An admin needs to fix the repository's name or its access, or remove it from the `repositories` list."
    ),
}
# What the broker does with the repository: counts it at what it last knew
# within the bound, answers unknown past it.
LISTING_NONE_COUNTED = "Kage counts the pull requests of its own that it last saw there."
LISTING_NONE_HELD = (
    "Too many repositories are in that state for Kage to count them from what it last saw, so while an "
    "incident limit is set Kage opens no automatic incident pull requests."
)
# An install of so few repositories that the broker's bound is none at all:
# "too many" would be one, and nothing there is counted from what was last seen.
LISTING_NONE_HELD_NO_BOUND = (
    "With this few repositories Kage does not count one it can't list from what it last saw, so while an "
    "incident limit is set Kage opens no automatic incident pull requests."
)
# A post of more than one repository: the first line, then one row for each
# named repository and one for the rest.
LISTING_NONE_SEVERAL = "⚠️ **Kage hasn't been able to list {count} repositories for a day.** {effect} {fix}"
LISTING_NONE_SEVERAL_COUNTED = "Kage counts the pull requests of its own that it last saw in each."
LISTING_NONE_SEVERAL_FIX = (
    "An admin needs to check each repository's name and access, or remove it from the `repositories` list."
)
LISTING_NONE_ROW_DEFAULT = "• **{repo}** on {forge}"
LISTING_NONE_ROW = {
    "not_found": (
        "• **{repo}** on {forge}, which now refuses to show it: it is gone, renamed, or hidden from Kage's "
        "credentials"
    ),
}
LISTING_NONE_ROW_MORE = "• {count} more: the credential broker's log names each one"
LISTING_NONE_ROW_ONE_MORE = "• 1 more: the credential broker's log names it"
# The bound crossed with no new repository to post about.
LISTING_NONE_NOW_HELD = (
    "⚠️ **Automatic incident pull requests are on hold:** too many repositories can't be listed for Kage to "
    "count them from what it last saw. An admin needs to check the repositories Kage reported earlier, or "
    "remove them from the `repositories` list. The credential broker's log names each one. The hold ends by itself once Kage "
    "can list them again."
)
# The same line on an install whose bound is none at all, where "too many" would be one.
LISTING_NONE_NOW_HELD_NO_BOUND = (
    "⚠️ **Automatic incident pull requests are on hold:** with this few repositories Kage does not count one "
    "it can't list from what it last saw. An admin needs to check the repositories Kage reported earlier, or "
    "remove them from the `repositories` list. The credential broker's log names each one. The hold ends by itself once Kage "
    "can list them again."
)
LISTING_NONE_PARTS_SEPARATOR = " "

# --------------------------------------------------------------------------
# The broker's answer (credential_proxy.listing_none_watch_view; the field
# names are proposal_listing.py's, and the sweep's LISTING_*_FIELD, held equal
# by the tests)
# --------------------------------------------------------------------------

LISTING_COUNTED_NONE_FIELD = "countedNone"
LISTING_BOUND_EXCEEDED_FIELD = "noneBoundExceeded"
LISTING_BOUND_FIELD = "noneBound"
LISTING_REPOSITORIES_FIELD = "repositories"
LISTING_REPOSITORY_FIELD = "repository"
# The repository's own name on its forge, which the broker gives beside the
# key: a key is the registration as written, and its path may be a clone
# URL's or a page URL's.
LISTING_PATH_FIELD = "path"
LISTING_REASON_FIELD = "reason"
LISTING_SINCE_FIELD = "since"
LISTING_STATE_FIELD = "state"
LISTING_STATE_UNKNOWN = "unknown"
# A key is `type:host/path`: the type ends at the first LISTING_KEY_SEPARATOR,
# and the host at the first LISTING_KEY_HOST_SEPARATOR after it.
LISTING_KEY_SEPARATOR = ":"
LISTING_KEY_HOST_SEPARATOR = "/"
# The broker's refusal on an install that has the listing off: its code, and
# what its detail starts with (vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE and
# PROPOSAL_LISTING_OFF_DETAIL_PREFIX). The route passes both on as JSON fields
# (credential_proxy._handle_listing_none_watch).
LISTING_OFF_CODE = "PROPOSAL_LISTING_UNAVAILABLE"
LISTING_OFF_DETAIL_PREFIX = "the listing is off"
REFUSAL_CODE_FIELD = "code"
REFUSAL_DETAIL_FIELD = "detail"
REFUSAL_MESSAGE_FIELDS = ("message", "error")
# The forge a notice names, by the key's host (github_scan_gate.FORGE_NAMES and
# FORGE_NAME_HOSTLESS, held equal by the tests).
FORGE_NAMES = {**dict.fromkeys(repo_ref.GITHUB_HOSTS, "GitHub"), repo_ref.GITLAB_CANONICAL_HOST: "GitLab"}
FORGE_NAME_HOSTLESS = "GitHub"
# A `YYYY-MM-DD` time reads as that day's midnight UTC, as the sweep reads it
# (github_scan_gate._ISO_DATE_RE).
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MIDNIGHT_SUFFIX = "T00:00:00Z"
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"

# --------------------------------------------------------------------------
# The first run's baseline
# --------------------------------------------------------------------------

# How far past LISTING_NONE_NOTICE_AFTER a repository's first count must be
# for a first run to read it as the Hermes sweep's, already told. The sweep
# ticks every 10 minutes (agents/platform/cron/jobs.json: github-repo-watcher),
# so an hour leaves it several ticks to have posted; one newer than that is
# noticed here, which can post a notice the sweep posted too, never miss one.
BASELINE_MARGIN = timedelta(hours=1)
# What a dry run prints for the baseline a first live run would take.
BASELINE_DRY_RUN_TOLD = (
    "dry run, first run: {count} repositories counted for over a day would be recorded as already told, "
    "with nothing posted"
)
BASELINE_DRY_RUN_HELD = "dry run, first run: the crossed bound would be recorded as a hold already told, with nothing posted"
# What a dry run prints, after the baseline, for parity with the sweep: what a
# run whose record is empty (the watcher's own first tick) would post.
DRY_RUN_EMPTY_RECORD_HEADER = "dry run, from an empty record (as the watcher would post on its first tick):"
DRY_RUN_EMPTY_RECORD_NOTHING = "dry run, from an empty record (as the watcher would post on its first tick): nothing"
BASELINE_LOG = "first run: recorded {count} repositories and {held} as already told; nothing posted for them"
BASELINE_LOG_HELD = "the crossed bound"
BASELINE_LOG_NOT_HELD = "no hold"

# --------------------------------------------------------------------------
# Script mode
# --------------------------------------------------------------------------

#: Set by the worker on a script run's environment, and on no Hermes process:
#: its presence is script mode.
SCRIPT_MODE_ENV = "CREDENTIAL_PROXY_TASK_TOKEN_FILE"
BROKER_URL_ENV = "CREDENTIAL_PROXY_URL"
PARAM_DRY_RUN_ENV = "KA_PARAM_DRY_RUN"
#: What a run with nothing to say prints: the gateway leaves it unposted when
#: the schedule is silent-when-clean (a2a/gateway/scheduled_reports.go).
SILENT_MARKER = "[SILENT]"
DRY_RUN_TRUE = frozenset({"true", "1", "yes"})
DRY_RUN_FALSE = frozenset({"", "false", "0", "no"})
#: How much of a refused read's answer is read for its code and plain text.
BROKER_ANSWER_MAX_BYTES = 4096
#: The store key an install that registers no repository writes under
#: (audit_report.NO_FORGE_REPO).
NO_FORGE_REPO = "no_forge/local"
LOG_PREFIX = "listing_none_watch"
#: The state record's own version, beside the Hermes record's keys.
STATE_VERSION = 1
STATE_VERSION_KEY = "version"
STATE_RUN_KEY = "run_id"
STATE_META_KEYS = frozenset({STATE_VERSION_KEY, STATE_RUN_KEY})
STORE_CONFLICT_STATUS = HTTPStatus.CONFLICT
# The run envelope's keys (report_status's ring entry and ``latest``).
ENVELOPE_AUDIT_KEY = "audit_id"
ENVELOPE_REPO_KEY = "repo"
ENVELOPE_FINISHED_KEY = "finished_at"
ENVELOPE_PARTIAL_KEY = "partial"
ENVELOPE_GAPS_KEY = "coverage_gaps"
ENVELOPE_SILENT_KEY = "silent_ok"


class ListingOff(Exception):
    """The broker's answer that this install has the listing off: nothing to say."""


class ListingUnread(Exception):
    """The listing could not be read, or its answer is not the view's shape. The run fails."""


class StateUnreadable(Exception):
    """The current state record is not one this script wrote. The run fails rather than guess."""


@dataclass
class Outcome:
    """What one run says and leaves: the lines, the record, and the first run's baseline."""

    lines: list[str] = field(default_factory=list)
    record: dict[str, str] = field(default_factory=dict)
    baselined: int = 0
    baseline_held: bool = False


def parse_time(raw: object) -> datetime | None:
    """An ISO-8601 time or a `YYYY-MM-DD` date as an aware UTC datetime; None when absent or unreadable.

    The sweep's reading (github_scan_gate._parse_any_timestamp): a time with
    no zone is UTC, and a date is its midnight UTC.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    parsed = _parse_iso(text)
    if parsed is None and ISO_DATE_RE.match(text):
        parsed = _parse_iso(text + MIDNIGHT_SUFFIX)
    return parsed


def _parse_iso(text: str) -> datetime | None:
    """clean_merges._parse_time: an ISO-8601 time, UTC when it names no zone."""
    try:
        parsed = datetime.fromisoformat(text.replace(UTC_SUFFIX, UTC_OFFSET))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        # A time that can't be read, or one whose shift to UTC leaves the
        # calendar (0001-01-01T00:00:00+01:00): skipped, as unreadable.
        return None


def listing_named(key: str, path: object) -> tuple[str, str]:
    """A listing key (`type:host/path`) as a notice names it: the repository, and its forge.

    The repository is `path`, the name the broker gives for it, or without
    one the key's own path, whole. The forge is named by the key's host
    (`FORGE_NAMES`), and a host with no name there as itself.
    """
    locator = key.partition(LISTING_KEY_SEPARATOR)[2] or key
    host, separator, rest = locator.partition(LISTING_KEY_HOST_SEPARATOR)
    if not separator or not rest:
        host, rest = "", locator
    name = path if isinstance(path, str) and path else rest
    return name, FORGE_NAMES.get(host.lower(), host or FORGE_NAME_HOSTLESS)


def baseline(counted: list, now: datetime, exceeded: bool) -> dict[str, str]:
    """The record a first run starts from: what the Hermes sweep would have told already.

    Each counted repository first counted at least LISTING_NONE_NOTICE_AFTER
    plus BASELINE_MARGIN ago, as told, and a bound already crossed as a hold
    told now.
    """
    record: dict[str, str] = {}
    for item in counted:
        if not isinstance(item, dict):
            continue
        key = str(item.get(LISTING_REPOSITORY_FIELD) or "")
        since = parse_time(item.get(LISTING_SINCE_FIELD))
        if key and since is not None and now - since >= LISTING_NONE_NOTICE_AFTER + BASELINE_MARGIN:
            record[key] = str(item.get(LISTING_SINCE_FIELD))
    if exceeded:
        record[LISTING_NONE_RECORD_HELD_KEY] = LISTING_NONE_RECORD_HELD_VALUE
        record[LISTING_NONE_RECORD_HELD_AT_KEY] = now.strftime(LISTING_NONE_HELD_AT_FORMAT)
    return record


def decide(answer: object, prior: dict[str, str] | None, now: datetime) -> Outcome:
    """The notice lines for the broker's answer, and the record to keep (the module docstring).

    `prior` is the last run's record, or None for a first run, which starts
    from `baseline`. The rest is the sweep's logic (sweep_listing_none): a
    notice is kept while its repository is still in the answer, which holds
    only repositories the broker cannot list. Raises ListingUnread for an
    answer that is not the view's shape.
    """
    counted = answer.get(LISTING_COUNTED_NONE_FIELD) if isinstance(answer, dict) else None
    repositories = answer.get(LISTING_REPOSITORIES_FIELD) if isinstance(answer, dict) else None
    if not isinstance(counted, list) or not isinstance(repositories, list):
        raise ListingUnread("the broker's answer is not a listing of repositories")
    states = {
        str(item.get(LISTING_REPOSITORY_FIELD)): item.get(LISTING_STATE_FIELD)
        for item in repositories
        if isinstance(item, dict)
    }
    paths = {
        str(item.get(LISTING_REPOSITORY_FIELD)): item.get(LISTING_PATH_FIELD)
        for item in repositories
        if isinstance(item, dict)
    }
    # Past the broker's bound each of these answers unknown, not none.
    exceeded = answer.get(LISTING_BOUND_EXCEEDED_FIELD) is True
    outcome = Outcome()
    if prior is None:
        prior = baseline(counted, now, exceeded)
        outcome.baselined = sum(1 for key in prior if key not in (LISTING_NONE_RECORD_HELD_KEY, LISTING_NONE_RECORD_HELD_AT_KEY))
        outcome.baseline_held = LISTING_NONE_RECORD_HELD_KEY in prior
    told_held = prior.get(LISTING_NONE_RECORD_HELD_KEY) == LISTING_NONE_RECORD_HELD_VALUE
    told_at = parse_time(prior.get(LISTING_NONE_RECORD_HELD_AT_KEY))
    if told_at is not None and now - told_at >= LISTING_NONE_HELD_REPEAT_AFTER:
        told_at = None
    # The answer holds no listed repository: one still in it is still not listed.
    kept = {key: since for key, since in prior.items() if key in states}
    noticed_before = bool(kept)
    bound = answer.get(LISTING_BOUND_FIELD)
    no_bound = isinstance(bound, int) and not isinstance(bound, bool) and bound == 0
    held = LISTING_NONE_HELD_NO_BOUND if no_bound else LISTING_NONE_HELD
    fresh: list[tuple[str, str, str]] = []
    for item in counted:
        if not isinstance(item, dict):
            continue
        key = str(item.get(LISTING_REPOSITORY_FIELD) or "")
        since = parse_time(item.get(LISTING_SINCE_FIELD))
        if not key or since is None or key in kept or now - since < LISTING_NONE_NOTICE_AFTER:
            continue
        kept[key] = str(item.get(LISTING_SINCE_FIELD))
        fresh.append((*listing_named(key, paths.get(key)), str(item.get(LISTING_REASON_FIELD))))
    lines = outcome.lines
    if len(fresh) == 1:
        repo, forge_name, reason = fresh[0]
        parts = (
            LISTING_NONE_CAUSE.get(reason, LISTING_NONE_CAUSE_DEFAULT).format(repo=repo, forge=forge_name),
            held if exceeded else LISTING_NONE_COUNTED,
            LISTING_NONE_FIX.get(reason, LISTING_NONE_FIX_DEFAULT),
        )
        lines.append(LISTING_NONE_PARTS_SEPARATOR.join(parts))
    elif fresh:
        lines.append(
            LISTING_NONE_SEVERAL.format(
                count=len(fresh),
                effect=held if exceeded else LISTING_NONE_SEVERAL_COUNTED,
                fix=LISTING_NONE_SEVERAL_FIX,
            )
        )
        for repo, forge_name, reason in fresh[:LISTING_NONE_NOTICE_MAX_NAMED]:
            lines.append(LISTING_NONE_ROW.get(reason, LISTING_NONE_ROW_DEFAULT).format(repo=repo, forge=forge_name))
        more = len(fresh) - LISTING_NONE_NOTICE_MAX_NAMED
        if more == 1:
            lines.append(LISTING_NONE_ROW_ONE_MORE)
        elif more > 1:
            lines.append(LISTING_NONE_ROW_MORE.format(count=more))
    if exceeded:
        if fresh:
            # This run's notice says so itself.
            told_held, told_at = True, now
        elif noticed_before and not told_held:
            if told_at is None:
                # Chat heard of no hold in the last LISTING_NONE_HELD_REPEAT_AFTER.
                lines.append(LISTING_NONE_NOW_HELD_NO_BOUND if no_bound else LISTING_NONE_NOW_HELD)
                told_at, told_held = now, True
    elif told_held and LISTING_STATE_UNKNOWN not in states.values():
        # The hold is over, and nothing is posted: the hold line said it ends
        # by itself. While any repository answers unknown the count is
        # unknown, and the pull requests stay held: a broker that started
        # again is within its bound until its list fills.
        told_held = False
    if told_held:
        kept[LISTING_NONE_RECORD_HELD_KEY] = LISTING_NONE_RECORD_HELD_VALUE
    if told_at is not None:
        kept[LISTING_NONE_RECORD_HELD_AT_KEY] = told_at.strftime(LISTING_NONE_HELD_AT_FORMAT)
    outcome.record = kept
    return outcome


def script_mode() -> bool:
    return bool(os.environ.get(SCRIPT_MODE_ENV, "").strip())


def script_dry_run() -> bool:
    """The task's dry_run parameter; ValueError for a value that is neither true nor false."""
    dry_run = os.environ.get(PARAM_DRY_RUN_ENV, "").strip().lower()
    if dry_run not in DRY_RUN_TRUE | DRY_RUN_FALSE:
        raise ValueError(f"{PARAM_DRY_RUN_ENV} must be true or false")
    return dry_run in DRY_RUN_TRUE


def read_listing(url: str) -> object:
    """The broker's answer on the listing route. ListingOff for the install's listing switched
    off; ListingUnread, with a short text, for any other failure."""
    import credential_proxy_client as client

    path = client.LISTING_NONE_WATCH_LISTING_ROUTE
    try:
        headers = {**client.authorization_headers(), **client.task_credential_headers(path)}
        request = urllib.request.Request(url.rstrip("/") + path, headers=headers, method="GET")
        with client.open_broker_request(request) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        answer: object = None
        try:
            answer = json.loads(exc.read(BROKER_ANSWER_MAX_BYTES).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        finally:
            exc.close()
        answer = answer if isinstance(answer, dict) else {}
        detail = answer.get(REFUSAL_DETAIL_FIELD)
        if answer.get(REFUSAL_CODE_FIELD) == LISTING_OFF_CODE and isinstance(detail, str) and detail.startswith(LISTING_OFF_DETAIL_PREFIX):
            raise ListingOff() from None
        text = next((str(answer[k]) for k in REFUSAL_MESSAGE_FIELDS if answer.get(k)), "")
        raise ListingUnread(f"the broker answered HTTP {exc.code} for {path}" + (f": {text}" if text else "")) from None
    except (urllib.error.URLError, OSError, UnicodeDecodeError, ValueError, RecursionError, client.TokenUnavailable) as exc:
        raise ListingUnread(f"the broker could not be read for {path} ({type(exc).__name__})") from None


def publish_repo() -> str:
    """The repository the install's report store key is made of, as the broker
    reads it for a profile task's write (gitops_workspace.report_publish_repository),
    from the gitops-state copy the worker pod mounts. Raises for a list or key it
    cannot use, rather than answer no_forge."""
    import gitops_workspace

    return gitops_workspace.report_publish_repository() or NO_FORGE_REPO


def prior_state(store, stream: str, repo: str) -> dict[str, str] | None:
    """The record the last run left (or the stream's seed), or None when there is neither: a first run.

    Raises StateUnreadable for a record that is not a version-STATE_VERSION
    object, and the store's own errors as they come.
    """
    import report_status

    current = report_status.current_run_record(store, report_status.STATE_RECORD_PREFIX, stream, repo)
    if current is None:
        return None
    run, data = current
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise StateUnreadable(f"state-{run} is not JSON") from None
    if not isinstance(record, dict) or record.get(STATE_VERSION_KEY) != STATE_VERSION:
        raise StateUnreadable(f"state-{run} is not a version-{STATE_VERSION} state")
    return {str(key): str(value) for key, value in record.items() if key not in STATE_META_KEYS}


def state_record(run: str, record: dict[str, str]) -> bytes:
    """The run's state record: the Hermes record's keys, its version and its run."""
    import report_status

    doc = {**record, STATE_VERSION_KEY: STATE_VERSION, STATE_RUN_KEY: run}
    data = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > report_status.STATE_MAX_BYTES:
        raise ValueError(f"the state record is {len(data)} bytes, over the store's {report_status.STATE_MAX_BYTES}")
    return data


def run_envelope(stream: str, repo: str, run: str, lines: list[str], now: datetime) -> bytes:
    """The run's ring entry and ``latest``: a good run, silent when it said nothing.
    ``finished_at`` keeps the microseconds of ``now``, the time the ring entry is
    named for (report_status._newer_ring_entry)."""
    import report_status

    envelope = {
        ENVELOPE_AUDIT_KEY: stream,
        ENVELOPE_REPO_KEY: repo,
        STATE_RUN_KEY: run,
        ENVELOPE_FINISHED_KEY: now.isoformat(),
        report_status.OUTCOME_KEY: report_status.OK_OUTCOME,
        ENVELOPE_PARTIAL_KEY: False,
        ENVELOPE_GAPS_KEY: [],
        ENVELOPE_SILENT_KEY: not lines,
    }
    return (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def save_run(store, stream: str, repo: str, run: str, outcome: Outcome, now: datetime) -> bool:
    """Claim the run, then publish it: the state record (written once), the
    ring entry, then ``latest``. False when an earlier attempt of this run
    already wrote a different state record, so this one must say nothing.
    Delivery is at most once: the run prints only after this returns, so an
    attempt that dies between its save and its print loses its notices, and a
    retry, whose identical record write succeeds, starts from that record and
    prints ``[SILENT]``."""
    import report_status

    try:
        store.write_run_record(report_status.STATE_RECORD_PREFIX, stream, repo, run, state_record(run, outcome.record))
    except report_status.ReportStoreError as exc:
        if exc.status == STORE_CONFLICT_STATUS:
            return False
        raise
    envelope = run_envelope(stream, repo, run, outcome.lines, now)
    store.write_run(stream, repo, now.strftime(report_status.RUN_STAMP_FORMAT) + ".json", envelope)
    store.write_latest(stream, repo, envelope)
    return True


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def failure_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def dry_run_lines(outcome: Outcome, answer: object, now: datetime) -> list[str]:
    """What a dry run prints: the notices, then what a first run's baseline
    would record, then, labelled, what a run from an empty record would post
    (``decide(answer, {}, now)``, the notice and any hold line the sweep would
    post on its first tick), so the canary's result can be held against the
    sweep's posts."""
    lines = list(outcome.lines)
    if outcome.baselined:
        lines.append(BASELINE_DRY_RUN_TOLD.format(count=outcome.baselined))
    if outcome.baseline_held:
        lines.append(BASELINE_DRY_RUN_HELD)
    empty = decide(answer, {}, now).lines
    if empty:
        lines.append(DRY_RUN_EMPTY_RECORD_HEADER)
        lines.extend(empty)
    elif lines:
        lines.append(DRY_RUN_EMPTY_RECORD_NOTHING)
    return lines


def run_script(out=None, err=None, force_dry_run: bool = False) -> int:
    """Script mode's one run (the module docstring). Exit 2 for a run that
    can't start, 1 for a listing, store or state that can't be read or
    written; nothing is printed to ``out`` then."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        dry_run = script_dry_run() or force_dry_run
    except ValueError as exc:
        print(f"{LOG_PREFIX}: {exc}", file=err)
        return 2
    url = os.environ.get(BROKER_URL_ENV, "").strip()
    if not url:
        print(f"{LOG_PREFIX}: {BROKER_URL_ENV} is unset", file=err)
        return 2
    import report_status

    stream = report_status.task_trigger_stream()
    run = report_status.task_id_from_credential()
    if not stream or not run:
        print(f"{LOG_PREFIX}: the task credential names no built-in schedule run to keep state under", file=err)
        return 2
    try:
        answer = read_listing(url)
    except ListingOff:
        # The install has the listing off: nothing counts from it, and nothing is said.
        print(SILENT_MARKER, file=out)
        return 0
    except ListingUnread as exc:
        print(f"{LOG_PREFIX}: the proposal listing could not be read: {exc}", file=err)
        return 1
    store = report_status.BrokerReportStore(url, log=lambda line: print(line, file=err))
    try:
        repo = publish_repo()
        prior = prior_state(store, stream, repo)
    except Exception as exc:  # noqa: BLE001 - no state, no run: one line on stderr
        print(f"{LOG_PREFIX}: the run state could not be read: {failure_text(exc)}", file=err)
        return 1
    now = utc_now()
    try:
        outcome = decide(answer, prior, now)
    except ListingUnread as exc:
        print(f"{LOG_PREFIX}: the proposal listing could not be read: {exc}", file=err)
        return 1
    if dry_run:
        lines = dry_run_lines(outcome, answer, now)
        print("\n".join(lines) if lines else SILENT_MARKER, file=out)
        return 0
    try:
        claimed = save_run(store, stream, repo, run, outcome, now)
    except Exception as exc:  # noqa: BLE001 - unsaved, so unsaid
        print(f"{LOG_PREFIX}: the run state could not be written: {failure_text(exc)}", file=err)
        return 1
    if not claimed:
        print(SILENT_MARKER, file=out)
        return 0
    if outcome.baselined or outcome.baseline_held:
        held = BASELINE_LOG_HELD if outcome.baseline_held else BASELINE_LOG_NOT_HELD
        print(f"{LOG_PREFIX}: " + BASELINE_LOG.format(count=outcome.baselined, held=held), file=err)
    print("\n".join(outcome.lines) if outcome.lines else SILENT_MARKER, file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None and len(sys.argv) <= 1 and script_mode():
        return run_script()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="read the listing and print what a run would say; write no state")
    args = parser.parse_args(argv)
    if not script_mode():
        print(f"{LOG_PREFIX}: runs only as the helpers profile's listing-none-watch script ({SCRIPT_MODE_ENV} is unset)", file=sys.stderr)
        return 2
    return run_script(force_dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
