"""helper_state.py -- the run record a helper script keeps between its runs.

A helper on the helpers profile runs as a script-run task (#5622): no Hermes
home, no data volume, and an environment cleared to PATH, HOME, the credential
broker's variables and the task's ``KA_PARAM_*`` values
(a2a/worker-adapter/script.go). Whatever it carries from one run to the next
lives in the audit-report store, on the stream its built-in schedule names,
through the fleet-audit store client (report_status.BrokerReportStore). This
module is the shared wrapper new helper ports use:

    stream = helper_state.stream_name(STREAM)
    loaded = helper_state.load(stream)               # None on a first run
    ...                                              # the run's work
    transition = helper_state.classify(loaded, failure)
    ...                                              # print, before the save
    if failure is None:
        helper_state.save_ok(stream, state, summary)
    else:
        helper_state.save_failed(stream, loaded, transition.failure)

Each run writes three things, under the install's publish key: its state
record ``runs/state-<task id>`` (written once: the store answers 409 to other
bytes under that name), then a ring entry ``runs/<stamp>`` and ``latest``, one
body for both. The broker stamps each writer
``builtin-schedule:<stream>:<task id>``, and the next run's ``load`` reads the
record of the run ``latest`` names, then the ring's runs newest first, then the
seed (report_status.current_run_record's rule, which sa_role_watch shares).
A known limit of that rule: when a run wrote its ring entry and its ``latest``
write failed, the next ``load`` returns the run ``latest`` still names, the
one before it, not the newer ring entry.

The order is the pin's: a port prints what it says, then saves, so a save that
fails repeats an announcement on the next run rather than losing it. A run
retried under the same task id whose state differs from what the first
attempt saved gets RunAlreadySaved from the save, and publishes nothing; one
whose state is the same rewrites the same record and publishes again.

The broker admits these reads and writes for a profile outside its report
allowlist only on the task's own schedule stream (credential_proxy's
own-stream rule): the task credential's trigger must be of origin ``builtin``
and named ``schedule/<stream>``, with ``<stream>`` the stream of the request;
the key must be the install's publish key; and a state record must be named for
the credential's own task. A canary row's schedule is ``<name>-canary`` and
passes ``dry_run=true``, which is what ``stream_name`` follows.

A failed run stores a record too, carrying the loaded state unchanged, and
publishes ``{"outcome": "failed", ...}``: the stream reads ``failed`` in the
store's views (report_status.run_failed), the next run's ``classify`` can tell a
standing failure from a new one, and the baseline the next good run starts from
is still the last good run's.

Standard library, report_status and gitops_workspace (with its repo_ref) only:
the worker image copies all four flat into /opt/kube-agents/scripts/helpers,
and imports this module there at build time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import NamedTuple

import gitops_workspace
import report_status

#: The run record's name prefix in the store (`runs/state-<task id>`).
STATE_PREFIX = report_status.STATE_RECORD_PREFIX
#: This module's run record version, the record's `v`.
RECORD_VERSION = 1
#: The task parameter a canary row sets, as the script reads it, and its value
#: there (the operator's builtinDryRunParameter, set to "true").
DRY_RUN_ENV = "KA_PARAM_DRY_RUN"
DRY_RUN_TRUE = "true"
#: A canary schedule's name, and so its stream, ends in this (the operator's
#: builtinCanarySuffix).
CANARY_SUFFIX = "-canary"
#: The store listener's cap on one ring entry or latest body
#: (audit_report_store.REPORT_MAX_BYTES; a test holds them equal).
REPORT_MAX_BYTES = 1 << 20
#: The store's answer to a second, different write of a write-once record.
CONFLICT_STATUS = 409
#: The store key an install that registers no repository writes under
#: (audit_report.NO_FORGE_REPO).
NO_FORGE_REPO = "no_forge/local"
#: Most characters of a failure's `detail` the run record keeps.
FAILURE_DETAIL_RECORD_MAX = 2048
#: Most characters of a failure's optional `signature`.
FAILURE_SIGNATURE_MAX = 256
#: Hex digits of a failure's fingerprint: a plain token, as the reader projects one.
FINGERPRINT_HEX_DIGITS = 32
#: Joins the fingerprint's parts before hashing; no part's text holds it.
FINGERPRINT_SEPARATOR = "\x00"
#: A ring entry's name after its stamp (report_status.RUN_NAME_RE).
RUN_NAME_SUFFIX = ".json"
#: Ends a detail the reader's projection clipped (report_status._bounded_failure).
DETAIL_CLIP_MARK = "…"

# Keys of the record, the bodies and a failure.
RUN_ID_KEY = "run_id"
VERSION_KEY = "v"
STATE_KEY = "state"
FAILURE_KEY = "failure"
LAST_GOOD_RUN_KEY = "last_good_run"
FINISHED_AT_KEY = "finished_at"
STAGE_KEY = "stage"
DETAIL_KEY = "detail"
ERROR_CLASS_KEY = "error_class"
SIGNATURE_KEY = "signature"
FINGERPRINT_KEY = "fingerprint"
FIRST_SEEN_RUN_KEY = "first_seen_run"
RUNS_KEY = "runs"
#: The keys a good run's summary may not set: the body's own.
RESERVED_SUMMARY_KEYS = frozenset(
    {
        report_status.OUTCOME_KEY,
        FAILURE_KEY,
        LAST_GOOD_RUN_KEY,
        RUN_ID_KEY,
        FINISHED_AT_KEY,
        report_status.SHADOW_KEY,
    }
)

# What a failure's detail loses before it is fingerprinted, in this order:
# timestamps (ISO 8601, and the store's run stamps), UUIDs, then any word
# holding a digit, dots included (an id such as `task-3f2a`, a pod's hash
# suffix, a number with or without a decimal point, an address, a hex string
# with a digit in it), then a run of hex letters long enough not
# to be a word.
_ISO_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_RUN_STAMP_RE = re.compile(r"\d{8}T\d{6}(?:\.\d+)?Z?")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_WORD_WITH_DIGIT_RE = re.compile(r"[A-Za-z0-9_.-]*\d[A-Za-z0-9_.-]*")
_HEX_LETTERS_RE = re.compile(r"\b[a-fA-F]{8,}\b")
_DETAIL_NOISE = (_ISO_TIMESTAMP_RE, _RUN_STAMP_RE, _UUID_RE, _WORD_WITH_DIGIT_RE, _HEX_LETTERS_RE)


class RunAlreadySaved(report_status.ReportStoreError):
    """This run's state record is in the store already, with other bytes.

    A retried run under the same task id whose state is not the one the first
    attempt saved: nothing more is published. Not an outage, which a port tells
    apart by this type (report_status.ReportStoreUnavailable is the outage).
    """


class Transition(NamedTuple):
    """What this run's outcome is, against the run it loaded (`classify`).

    ``failure`` is the failure as it is stored and published, None for a good
    run; ``previous`` the loaded run's failure, None when it was good or there
    was none.
    """

    new_failure: bool
    standing: bool
    recovered: bool
    previous: dict | None
    failure: dict | None


def stream_name(base: str) -> str:
    """The stream a run keeps its record on: ``base``, or ``base-canary`` on a canary row."""
    return base + CANARY_SUFFIX if _canary() else base


def task_id() -> str:
    """This run's own task id: the task credential's `task` claim.

    No variable names the task in a script's environment; the worker hands
    the script the credential's path (CREDENTIAL_PROXY_TASK_TOKEN_FILE), and
    the broker binds a state record to that claim. RuntimeError when there is
    no task credential, or it names no task.
    """
    run = report_status.task_id_from_credential()
    if not run:
        raise RuntimeError(
            f"no task id: {report_status.TASK_TOKEN_FILE_ENV} holds no task credential naming one"
        )
    return run


def load(stream: str) -> tuple[str, dict] | None:
    """``(run, record)`` of the newest published run of ``stream`` that saved one; None on a first run.

    report_status.current_run_record's answer, the record parsed: the record
    of the run ``latest`` names, else the ring's runs newest first, else the
    seed. So when a run's ``latest`` write failed after its ring entry landed,
    this returns the run ``latest`` still names (a known limit of that rule).

    Fails closed rather than start from an empty state. A stream whose runs
    published and none saved a record, with no seed, raises
    report_status.ReportStoreError, as does a store that can't answer. A
    record that is not this module's (not a JSON object, a ``v`` other than
    RECORD_VERSION, or no ``state`` key, as sa_role_watch's records are)
    raises ValueError. So does a ``stream`` other than the one the task
    credential's schedule trigger names, when it names one: the broker would
    refuse it.

    The caller's part: a seed (``state-seed``, written by the shell) must be
    record-shaped, ``{"run_id": "seed", "v": 1, "state": ..., "failure":
    null}``; a bare state is refused as foreign.
    """
    trigger = report_status.task_trigger_stream()
    if trigger is not None and trigger != stream:
        raise ValueError(f"stream {stream!r} is not this task's: its schedule trigger names stream {trigger!r}")
    store, repo = _store()
    current = report_status.current_run_record(store, STATE_PREFIX, stream, repo)
    if current is None:
        return None
    run, data = current
    record = json.loads(data.decode("utf-8"))
    if not isinstance(record, dict):
        raise ValueError(f"{STATE_PREFIX}{run} on {stream} is not a JSON object")
    version = record.get(VERSION_KEY)
    if type(version) is not int or version != RECORD_VERSION or STATE_KEY not in record:
        raise ValueError(
            f"{STATE_PREFIX}{run} on {stream} is not a version-{RECORD_VERSION} helper_state record "
            f"(v={version!r}, {'a' if STATE_KEY in record else 'no'} {STATE_KEY} key)"
        )
    return run, record


def classify(loaded: tuple[str, dict] | None, failure: dict | None) -> Transition:
    """This run's outcome against the loaded run's. Reads no store and writes nothing.

    ``failure`` is None for a good run, else ``{"stage", "detail"}`` with an
    optional ``error_class`` and an optional ``signature``: ``stage`` a plain
    token (report_status.FAILURE_TOKEN_RE, ValueError otherwise),
    ``signature`` at most FAILURE_SIGNATURE_MAX characters. A failure reads
    the task credential for its first run (`task_id`), and raises
    RuntimeError when there is none. The failure is standing when the
    loaded run failed with the same fingerprint (`fingerprint`): it keeps that
    failure's first run and counts this one. ``detail`` is kept to
    FAILURE_DETAIL_RECORD_MAX characters.
    """
    previous = _record_failure(loaded)
    if failure is None:
        return Transition(False, False, previous is not None, previous, None)
    if not isinstance(failure, dict):
        raise ValueError("a failure is a dict of stage, detail and error_class")
    stage = failure.get(STAGE_KEY)
    if not isinstance(stage, str) or not report_status.FAILURE_TOKEN_RE.fullmatch(stage):
        raise ValueError(f"a failure's stage must match {report_status.FAILURE_TOKEN_RE.pattern}: {stage!r}")
    detail = failure.get(DETAIL_KEY)
    if not isinstance(detail, str):
        raise ValueError("a failure's detail must be a string")
    detail = detail[:FAILURE_DETAIL_RECORD_MAX]
    error_class = failure.get(ERROR_CLASS_KEY)
    if error_class is not None and not isinstance(error_class, str):
        raise ValueError("a failure's error_class must be a string")
    signature = failure.get(SIGNATURE_KEY)
    if signature is not None and (not isinstance(signature, str) or len(signature) > FAILURE_SIGNATURE_MAX):
        raise ValueError(f"a failure's signature must be a string of at most {FAILURE_SIGNATURE_MAX} characters")
    mark = fingerprint(stage, error_class, detail, signature)
    standing = previous is not None and previous.get(FINGERPRINT_KEY) == mark
    if standing:
        first = previous.get(FIRST_SEEN_RUN_KEY)
        runs = previous.get(RUNS_KEY)
        first = first if isinstance(first, str) and report_status.FAILURE_TOKEN_RE.fullmatch(first) else task_id()
        runs = runs + 1 if isinstance(runs, int) and not isinstance(runs, bool) and runs > 0 else 2
    else:
        first, runs = task_id(), 1
    stored = {
        STAGE_KEY: stage,
        DETAIL_KEY: detail,
        ERROR_CLASS_KEY: error_class,
        FINGERPRINT_KEY: mark,
        FIRST_SEEN_RUN_KEY: first,
        RUNS_KEY: runs,
    }
    return Transition(not standing, standing, False, previous, stored)


def fingerprint(stage: str, error_class: str | None, detail: str, signature: str | None = None) -> str:
    """A failure's fingerprint, hex: of the stage, the error class and one more part.

    The part is ``signature`` verbatim when it is set; else ``detail``
    normalised (`normalise_detail`), so two runs whose details differ only in
    a timestamp, an id or a number share it; else, when nothing is left of the
    detail, nothing: the stage and error class alone.
    """
    part = signature if signature else normalise_detail(detail)
    text = FINGERPRINT_SEPARATOR.join((stage, error_class or "", part))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:FINGERPRINT_HEX_DIGITS]


def normalise_detail(detail: str) -> str:
    """``detail`` with its timestamps, UUIDs, ids, numbers and hex runs taken out, whitespace collapsed."""
    for pattern in _DETAIL_NOISE:
        detail = pattern.sub(" ", detail)
    return " ".join(detail.split())


def save_ok(stream: str, state: dict, summary: dict) -> None:
    """Store a good run: its record of ``state``, then ``{"outcome": "ok", **summary}`` as its ring entry and latest.

    Call it once, last, after the run printed what it says. The body is
    ``summary`` plus ``outcome``, ``run_id`` (this task), ``finished_at``
    (the time the ring entry is named for) and, on a canary,
    ``"shadow": true``; ``summary`` may not set any of those
    (RESERVED_SUMMARY_KEYS). A record or body over the store's caps raises
    ValueError before anything is written. RunAlreadySaved when this run's
    record is in the store already with other bytes (a retried run); any
    other store failure raises report_status.ReportStoreError. Nothing is
    published then past what was written.
    """
    if not isinstance(summary, dict):
        raise ValueError("a summary is a dict")
    clash = sorted(RESERVED_SUMMARY_KEYS & set(summary))
    if clash:
        raise ValueError(f"a summary may not set {', '.join(clash)}")
    run = task_id()
    record = {RUN_ID_KEY: run, VERSION_KEY: RECORD_VERSION, STATE_KEY: state, FAILURE_KEY: None}
    body = {**summary, report_status.OUTCOME_KEY: report_status.OK_OUTCOME}
    _publish(stream, run, record, body)


def save_failed(stream: str, loaded: tuple[str, dict] | None, failure: dict) -> None:
    """Store a failed run: the loaded state unchanged, and a failed body.

    ``failure`` is `classify`'s (Transition.failure). The record carries the
    loaded record's ``state`` as it was (None on a first run), the failure
    and the last good run; the ring entry and latest are ``{"outcome":
    "failed", "failure", "last_good_run", "run_id", "finished_at"}``, the
    failure as report_status projects it, and ``"shadow": true`` on a
    canary. Raises as `save_ok`, RunAlreadySaved included.

    ``loaded`` None means a first run, and is checked: the stream is read
    again, and a stream that has another run or a seed raises ValueError
    before anything is written, as does a read that fails (this run's own
    record is a retry, and raises RunAlreadySaved). Otherwise a run whose
    `load` raised and that saved anyway would store a null state as the
    newest record, and the run after would start from nothing. When `load`
    raises, save nothing.
    """
    if not isinstance(failure, dict) or not isinstance(failure.get(FINGERPRINT_KEY), str):
        raise ValueError("save_failed takes classify(...).failure")
    stage = failure.get(STAGE_KEY)
    if not isinstance(stage, str) or not report_status.FAILURE_TOKEN_RE.fullmatch(stage):
        raise ValueError(f"a failure's stage must match {report_status.FAILURE_TOKEN_RE.pattern}: {stage!r}")
    if loaded is None:
        try:
            found = load(stream)
        except (report_status.ReportStoreError, ValueError) as err:
            raise ValueError(f"save_failed with no loaded state, and {stream}'s record can't be read: save nothing") from err
        # This task's own record is a retried run: the write below answers
        # it as RunAlreadySaved, as it does for a caller that passed it.
        if found is not None and found[0] != task_id():
            raise ValueError(
                f"save_failed with no loaded state, but {stream} has a {STATE_PREFIX}{found[0]} record: "
                "pass load()'s result, or save nothing when load raised"
            )
    run = task_id()
    state = loaded[1].get(STATE_KEY) if loaded is not None else None
    last_good = _last_good_run(loaded)
    record = {
        RUN_ID_KEY: run,
        VERSION_KEY: RECORD_VERSION,
        STATE_KEY: state,
        FAILURE_KEY: failure,
        LAST_GOOD_RUN_KEY: last_good,
    }
    body = {
        report_status.OUTCOME_KEY: report_status.FAILED_OUTCOME,
        FAILURE_KEY: published_failure(failure),
        LAST_GOOD_RUN_KEY: last_good,
    }
    _publish(stream, run, record, body)


def published_failure(failure: dict) -> dict:
    """A stored failure as a failed body carries it: report_status._bounded_failure's projection.

    Plain tokens or null, an integer count or null, and the detail on one
    line, clipped to report_status.FAILURE_DETAIL_MAX, so the reader's
    projection of the body is the body.
    """

    def token(value: object) -> str | None:
        return value if isinstance(value, str) and report_status.FAILURE_TOKEN_RE.fullmatch(value) else None

    detail = failure.get(DETAIL_KEY)
    if isinstance(detail, str):
        detail = " ".join(detail.split())
        if len(detail) > report_status.FAILURE_DETAIL_MAX:
            detail = detail[: report_status.FAILURE_DETAIL_MAX - 1].rstrip() + DETAIL_CLIP_MARK
    else:
        detail = None
    runs = failure.get(RUNS_KEY)
    return {
        STAGE_KEY: token(failure.get(STAGE_KEY)),
        ERROR_CLASS_KEY: token(failure.get(ERROR_CLASS_KEY)),
        FINGERPRINT_KEY: token(failure.get(FINGERPRINT_KEY)),
        FIRST_SEEN_RUN_KEY: token(failure.get(FIRST_SEEN_RUN_KEY)),
        RUNS_KEY: runs if isinstance(runs, int) and not isinstance(runs, bool) else None,
        DETAIL_KEY: detail,
    }


def _canary() -> bool:
    return os.environ.get(DRY_RUN_ENV) == DRY_RUN_TRUE


def _record_failure(loaded: tuple[str, dict] | None) -> dict | None:
    if loaded is None:
        return None
    failure = loaded[1].get(FAILURE_KEY)
    return failure if isinstance(failure, dict) else None


def _last_good_run(loaded: tuple[str, dict] | None) -> str | None:
    """The newest good run before this one: the loaded run when it was good, else the one it named."""
    if loaded is None:
        return None
    run, record = loaded
    if _record_failure(loaded) is None:
        # The shell's seed is a starting state, not a run.
        return None if run == report_status.SEED_RUN else run
    last_good = record.get(LAST_GOOD_RUN_KEY)
    return last_good if isinstance(last_good, str) else None


def _store() -> tuple[report_status.BrokerReportStore, str]:
    """The broker store and the repository whose key a profile task may use: the install's publish key.

    gitops_workspace.report_publish_repository, read from the gitops-state
    copy the worker pod mounts, by the rule the broker applies; NO_FORGE_REPO
    with no repository. Raises for a list it can't use rather than guess.
    """
    url = os.environ.get(report_status.BROKER_URL_ENV, "").strip()
    store = report_status.BrokerReportStore(url, log=_stderr_line)
    return store, gitops_workspace.report_publish_repository() or NO_FORGE_REPO


def _publish(stream: str, run: str, record: dict, body: dict) -> None:
    """The record (written once), then the ring entry, then latest: one body for both.

    Both sizes are checked first, so nothing write-once lands before a refusal.
    """
    data = _json_bytes(record)
    if len(data) > report_status.STATE_MAX_BYTES:
        raise ValueError(
            f"the {STATE_PREFIX}{run} record is {len(data)} bytes, over the store's {report_status.STATE_MAX_BYTES}"
        )
    now = datetime.now(timezone.utc)
    body = {**body, RUN_ID_KEY: run, FINISHED_AT_KEY: now.isoformat()}
    if _canary():
        body[report_status.SHADOW_KEY] = True
    envelope = _json_bytes(body)
    if len(envelope) > REPORT_MAX_BYTES:
        raise ValueError(f"the run's body is {len(envelope)} bytes, over the store's {REPORT_MAX_BYTES}")
    store, repo = _store()
    try:
        store.write_run_record(STATE_PREFIX, stream, repo, run, data)
    except report_status.ReportStoreError as exc:
        # The listener's 409 is also its answer for a store path it can't
        # use, so the record is read back: only a record that is there is this run's.
        if exc.status != CONFLICT_STATUS or isinstance(exc, report_status.ReportStoreUnavailable):
            raise
        if store.read_run_record(STATE_PREFIX, stream, repo, run) is None:
            raise
        raise RunAlreadySaved(
            f"{STATE_PREFIX}{run} on {stream} is saved already with another state: this run was saved before",
            exc.status,
        ) from None
    store.write_run(stream, repo, now.strftime(report_status.RUN_STAMP_FORMAT) + RUN_NAME_SUFFIX, envelope)
    store.write_latest(stream, repo, envelope)


def _json_bytes(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _stderr_line(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
