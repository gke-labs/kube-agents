#!/usr/bin/env python3
"""report_query.py — bounded answers out of the fleet-audit report store.

Eight subcommands, one small JSON document each, so that a question about a
past run costs a number instead of a findings document. Design of record:
docs/designs/fleet-audit-report-store.md.

One rule holds all eight together: **every output is bounded and the full
document is opt-in.** `latest.json` embeds the whole findings document,
deliberately un-clipped, so it can run past the 60k characters the ledger body
is held to — times every stream and repository, times a fourteen-run ring. An agent that
answers "how many criticals are open on compliance?" by reading that file
spends tens of thousands of tokens on an integer. So `show` omits `document`,
`findings` returns identity columns and no prose, and `finding` is the one path
that returns a finding whole: the expensive read, at the granularity somebody
actually asked for. `checks` is the same bargain over `document.scope`, for the
one part of a run the ledger issue is expected to be missing.

The files are read through `report_status.py`'s helpers rather than parsed a
second time here. Two parsers of one envelope is one more thing to keep in step
with the writer, and the writer is the only party that gets to define the
envelope.

A stream is stored once per repository it publishes to. Every subcommand but
`streams` reads one of them: `--repo` (`owner/name`, `github.com/owner/name`,
or `<host>/<path>` on another forge), or the only one there is. A
stream with several and no `--repo` is refused with the list, rather than
answered from whichever repository happens to sort first. An owner directory
that cannot be listed makes the stream unreadable, as `streams` reports it:
the default then is not known to be the only one, and a repository named under
that owner could not be looked for.

A shadow run's stream (#5623) holds a canary's results, not a live audit's.
`streams` leaves it out and counts it as `shadow_hidden`, and a question
about one of its runs is refused, unless `--include-shadow` asks for it: the
flag is for the canary's comparison and its eval, never for an answer to a
person.

`compare` is that comparison (#5620): one canary run, found by the task that
wrote it, against the live audit's run nearest it in time. `--help` doesn't
list it, as it doesn't list the flag, because it is for the comparison and not for an
answer to a person.

Exit 0 means answered. Exit 2 means the question could not be answered, and
stdout still carries one JSON object whose `error` says why — an absent or
unlistable store, an absent stream, an absent stamp, a file that would not
parse. **A missing
`latest.json` is unknown, never clean.**
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# The reading helpers live in the sibling writer skill. Both bundles are
# scaffolded into the same profile `skills/` directory, so this is a fixed hop
# rather than a search: .../skills/fleet-audit-reports/scripts/ -> .../skills/.
HELPERS_DIR = Path(__file__).resolve().parents[2] / "fleet-audit" / "scripts"
if str(HELPERS_DIR) not in sys.path:
    sys.path.insert(0, str(HELPERS_DIR))

try:
    import report_status
except ImportError as exc:  # noqa: BLE001 — reported below, never fallen back from
    # No second parser here as a consolation prize. A store read that silently
    # switched to a private copy of the envelope rules is a divergence nobody
    # would see until it answered a question wrongly; a missing sibling skill
    # is an install to fix, and it says so.
    report_status = None  # type: ignore[assignment]
    IMPORT_ERROR = (
        f"cannot import report_status from {HELPERS_DIR}: {exc}. "
        "The fleet-audit skill must be installed alongside this one — it owns "
        "the report store and the helpers that read it."
    )
else:
    IMPORT_ERROR = None

# Findings sort severity-first, exactly as the ledger body renders them, so a
# `--limit` that truncates only ever drops the least-severe end.
SEVERITY_ORDER = {"critical": 0, "major": 1, "minor": 2}

# Enough for a finding-heavy stream (compliance carries 57) and still bounded
# against a stream that grows one. `matched` and `truncated` say when it bit.
DEFAULT_LIMIT = 100

# How many ids a "no such finding" answer offers back. A typo wants candidates,
# not the roster it just failed to match against.
MAX_ID_HINTS = 20

# Subcommands `--help` doesn't list: `compare` is for the canary's comparison,
# not an answer to a person, as INCLUDE_SHADOW_FLAG is left out of help.
HIDDEN_SUBCOMMANDS = ("compare",)

# audit_report_store.py: REPORT_WRITER_SUFFIX and REPORT_WRITER_BUILTIN. The
# broker stamps each ring entry a profile task writes with a sidecar
# `runs/<stamp>.writer` holding `{"writer": "builtin-schedule:<stream>:<task>",
# "sha256": <the entry's own digest>}`; `compare` finds a canary run by it.
WRITER_SUFFIX = ".writer"
WRITER_BUILTIN = "builtin-schedule"

# audit_report.py: POSTURES_WITHHELD_KEY. A run with no complete declared-intent
# search files its posture findings here instead of in `findings`. A finding an
# owner declared intended moves to `declared` instead, with no `id`.
POSTURES_WITHHELD_KEY = "postures_withheld"
DECLARED_KEY = "declared"

# How far from the canary run's start the live run may have started and still
# be its pair. The canary row runs at the live job's own time, so both start
# within minutes; a few hours absorbs a slow model and a missed window without
# reaching the day before or after.
DEFAULT_PAIR_WINDOW_HOURS = 3
SECONDS_PER_HOUR = 3600
# What a canary run is paired by, in order: its start, else its finish. The
# live run is read by the same field.
PAIR_TIME_FIELDS = ("started_at", "finished_at")
# An unreadable live entry says nothing about when it ran but its ring stamp,
# which is written at finish. One stamped within this many windows of the
# canary run may have been its pair, so it is reported as such.
UNREADABLE_PAIR_WINDOWS = 2

# `compare`'s reasons a finding one run holds is absent from the other, in the
# order they are tested. Only `missed` says the writer holds that the other run
# checked it there and saw nothing; every other reason says the other run
# didn't look, or decided it otherwise, so the A/B can't count it as a miss.
COMPARE_WITHHELD = "withheld"
COMPARE_DECLARED = "declared"
COMPARE_NOT_APPLICABLE = "check_not_applicable"
COMPARE_NOT_AUDITED = "cluster_not_audited"
COMPARE_NOT_RUN = "check_not_run"
COMPARE_MISSED = "missed"
COMPARE_REASONS = (
    COMPARE_WITHHELD,
    COMPARE_DECLARED,
    COMPARE_NOT_APPLICABLE,
    COMPARE_NOT_AUDITED,
    COMPARE_NOT_RUN,
    COMPARE_MISSED,
)


class QueryError(Exception):
    """A question this store cannot answer, plus the keys that help next time.

    Every subcommand raises it rather than tracebacking: the caller is an agent
    parsing stdout, and a stack trace is an unparseable answer to a question
    that has a real one ("the ring holds these stamps, not that one").
    """

    def __init__(self, message: str, **fields: object) -> None:
        super().__init__(message)
        self.fields = fields


def _oneline(exc: Exception) -> str:
    return " ".join(str(exc).split()) or type(exc).__name__


def _root_of(args: argparse.Namespace) -> str:
    """The store this run reads, its choice logged on stderr: the file store
    at `--root` or the default root, or the broker store when
    FLEET_AUDIT_REPORT_STORE is `broker` (report_status.select_report_store)."""
    return report_status.report_store(getattr(args, "root", None))


def _is_broker(root: str) -> bool:
    return isinstance(root, report_status.BrokerReportStore)


def _stream_ids(root: str) -> list[str]:
    try:
        return report_status.stream_ids(root)
    except OSError as exc:
        raise QueryError(f"{root} could not be listed: {_oneline(exc)}") from exc


def _inside_store(value: str, what: str) -> str:
    """A stream id and a run stamp are each one name inside the store.

    Both reach `os.path.join(root, audit_id, "runs", name)` straight from the
    command line, and `join` walks wherever a `../` tells it to: `--run
    ../../../../etc/hosts` read a file the store does not contain and printed
    it as a run envelope. This subcommand set exists to be the constrained way
    to read the store — an agent that can be handed a stream and a stamp
    without being handed the filesystem — so the constraint has to hold against
    the arguments, not just against well-behaved ones.
    """
    if value != os.path.basename(value) or value in ("", os.curdir, os.pardir) or os.sep in value:
        raise QueryError(f"{what} {value!r} is not a name inside the report store")
    return value


def _unreadable_store(root: str, reason: str | None) -> str:
    """One wording for a store that is there but cannot be listed, whichever
    subcommand found it."""
    detail = f" ({reason})" if reason else ""
    return (
        f"report store not readable at {root}{detail}: no stream can be "
        "answered from it. This is unknown, not clean."
    )


def _absent_store(root: str) -> str:
    """One wording for a store root that does not exist yet, whichever
    subcommand found it: nothing stored, not a store that could not be read."""
    return (
        f"report store not found at {root}. Nothing can be answered from it — "
        "this is unknown, not clean."
    )


def _store_error(root: str, reason: str | None) -> str:
    return _unreadable_store(root, reason) if reason else _absent_store(root)


def _require_stream(root: str, audit_id: str) -> None:
    """Absent store and absent stream are different answers, so they are
    different messages — one is "I could not look", the other "nothing to look
    at". The root's listing is tried first, since a root that exists but
    cannot be listed passes `isdir` and would otherwise read as an absent
    stream; so a root that can be searched but not listed refuses every
    per-stream answer rather than guessing. A stream directory that cannot be
    stat'd (a root that can be listed but not searched) is unreadable, as
    `streams` reports it, not absent."""
    _inside_store(audit_id, "stream")
    reason = report_status.store_root_error(root)
    if reason or not (_is_broker(root) or os.path.isdir(root)):
        raise QueryError(
            _store_error(root, reason),
            root=root,
            root_exists=False,
            root_error=reason,
            # The lease is in scratch, not under the root: a first run in
            # flight before any `finish` has made the root is `running`.
            **_liveness(root, audit_id),
        )
    try:
        if _is_broker(root):
            is_stream = audit_id in report_status.stream_ids(root)
        else:
            is_stream = stat.S_ISDIR(os.stat(os.path.join(root, audit_id)).st_mode)
    except FileNotFoundError:
        is_stream = False
    except OSError as exc:
        raise _unreadable_stream(root, audit_id, report_status.os_reason(exc)) from exc
    if not is_stream:
        raise QueryError(
            f"no reports for stream {audit_id!r} under {root}",
            root=root,
            streams=_stream_ids(root),
            **_liveness(root, audit_id),
        )


def _unreadable_stream(root: str, audit_id: str, reason: str, **extra: object) -> QueryError:
    """The refusal `streams` gives a stream it could not read. The same
    projection `streams` reads, so `stream_error` is that stream's row
    `error`, verbatim; `reason` only if the projection, run a moment later,
    read the stream after all."""
    fields = _liveness(root, audit_id)
    return QueryError(
        f"streams that could not be read: {audit_id} ({reason}). This is "
        "unknown, not clean.",
        root=root,
        liveness="error",
        stream_error=fields.get("stream_error") or reason,
        **extra,
    )


def _repos(root: str, audit_id: str) -> tuple[list[str], list[str]]:
    """The stream's lower-case repositories, as `project_stream` counts them,
    and a line per owner directory that could not be listed: a repository
    hidden behind one is unread, not absent."""
    try:
        dirs, unreadable = report_status.scan_repo_dirs(root, audit_id)
    except OSError as exc:
        raise QueryError(f"{audit_id}/ could not be listed: {_oneline(exc)}") from exc
    return [repo for repo in dirs if repo == repo.lower()], unreadable


def _resolve_repo(root: str, audit_id: str, repo: str | None) -> str:
    """The repository a per-run question is about: the one named, or the only
    one the stream has. Several and none named is refused with the list — a
    default would answer a question about one ledger from another's runs."""
    _require_stream(root, audit_id)
    repos, unreadable = _repos(root, audit_id)
    if repo is not None:
        try:
            path = None if _is_broker(root) else report_status.store_path(root, audit_id, repo)
            # The listing's spelling of that store: `github.com/owner/name`
            # and `owner/name` open one directory and must answer alike.
            repo = report_status.store_key(root, audit_id, repo)
        except ValueError as exc:
            raise QueryError(str(exc)) from exc
        if repo not in repos:
            # Its owner may not have listed: whether the directory is there is
            # the stat's to say, and a stat that fails is unread, not absent.
            # The broker's listing has no unlisted owner to hide behind.
            try:
                is_repo = path is not None and stat.S_ISDIR(os.stat(path).st_mode)
            except FileNotFoundError:
                is_repo = False
            except OSError as exc:
                raise _unreadable_stream(
                    root, audit_id, report_status.os_reason(exc), repos=repos
                ) from exc
            if is_repo and unreadable:
                return repo
            raise QueryError(
                f"no reports for {audit_id} in {repo}", repos=repos,
                **_liveness(root, audit_id),
            )
        return repo
    if unreadable:
        # "The only one there is" is not known while an owner is unlisted,
        # and none listed is not "no record".
        raise _unreadable_stream(root, audit_id, "; ".join(unreadable), repos=repos)
    if len(repos) == 1:
        return repos[0]
    if not repos:
        raise QueryError(
            f"{audit_id} has no repository directory under {root}: the store "
            "holds no record of a run for it. That means unknown, not clean — "
            "say so and read the ledger issue.",
            **_liveness(root, audit_id),
        )
    raise QueryError(
        f"{audit_id} publishes to {len(repos)} repositories; name one with --repo",
        repos=repos,
    )


def _ring(root: str, audit_id: str, repo: str) -> list[str]:
    try:
        return report_status.list_runs(root, audit_id, repo)
    except OSError as exc:
        raise QueryError(
            f"{audit_id} in {repo}: runs/ could not be listed: {_oneline(exc)}"
        ) from exc


def _stream_state(root: str, audit_id: str) -> tuple[str, str | None]:
    """The stream's liveness and stream-level error, as `streams` reports
    them: the same projection, so `runs` and a refusal cannot disagree with
    it about a lease, and an `error` liveness always comes with its reason."""
    liveness, error, _ = _stream_state_and_shadow(root, audit_id)
    return liveness, error


def _refuse_shadow(args: argparse.Namespace, shadow: bool) -> None:
    """Refuse a question about a shadow run's stream unless `--include-shadow` asks for it."""
    if shadow and not args.include_shadow:
        raise QueryError(
            f"{args.stream} is a shadow run's stream: a canary's results, not a live "
            "audit's. Answer from the live audit's stream instead.",
            shadow=True,
        )


def _refuse_shadow_stream(root: str, args: argparse.Namespace) -> None:
    """`_refuse_shadow` for a subcommand that hasn't projected the stream yet."""
    _, _, shadow = _stream_state_and_shadow(root, args.stream)
    _refuse_shadow(args, shadow)


def _stream_state_and_shadow(
    root: str, audit_id: str, repo: str | None = None
) -> tuple[str, str | None, bool]:
    """`_stream_state`, and whether the projection reads the stream as a shadow run's.

    With `repo`, the liveness is that repository's (`report_status.repo_liveness`):
    its own newest run decides `completed` or `failed`.
    """
    try:
        stream = report_status.project_stream(
            root, report_status.scratch_root(), audit_id, time.time()
        )
    except (OSError, ValueError, OverflowError) as exc:
        return "error", f"the stream could not be projected: {_oneline(exc)}", False
    liveness = report_status.repo_liveness(stream, repo) if repo is not None else stream["liveness"]
    return liveness, stream.get("error"), report_status.stream_is_shadow(stream)


def _liveness(root: str, audit_id: str) -> dict:
    """The liveness fields a refusal carries: `liveness`, and `stream_error`
    beside it whenever the stream has one, so an `error` never arrives
    without its reason."""
    liveness, error = _stream_state(root, audit_id)
    return {"liveness": liveness, **({"stream_error": error} if error else {})}


def _run_name(run: str | None) -> str:
    """A stamp as the ring spells it. `--run 20260826T063100.123456Z` and the
    same string with `.json` are the same run; no argument means the newest."""
    if run is None or run in ("latest", report_status.LATEST_NAME):
        return report_status.LATEST_NAME
    return _inside_store(run if run.endswith(".json") else f"{run}.json", "run")


def load_envelope(
    root: str, audit_id: str, repo: str, run: str | None, *, include_shadow: bool = False
) -> tuple[str, dict]:
    """One run's envelope, whole, `document` included. Raises QueryError.

    `repo` is already resolved (`_resolve_repo`). A shadow run's envelope is
    refused unless `include_shadow` (INCLUDE_SHADOW_FLAG)."""
    name = _run_name(run)
    try:
        if name == report_status.LATEST_NAME:
            envelope, loaded = report_status.load_last_named(root, audit_id, repo)
            if loaded not in (None, name):
                # `latest.json` is gone or older than the newest ring entry:
                # answer from the entry, and say the ledger may have moved on.
                name = loaded
                envelope = {**envelope, "latest_missing": True} if envelope else None
        else:
            envelope = report_status.load_run(root, audit_id, repo, name)
    except report_status.RingReadError as exc:
        raise QueryError(
            f"{audit_id}/latest.json in {repo} is gone and the ring behind it could not "
            f"be read: {audit_id}/{exc.name}: {_oneline(exc)}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise QueryError(
            f"{audit_id}/{name} in {repo} could not be read: {_oneline(exc)}"
        ) from exc
    if envelope is None:
        if name == report_status.LATEST_NAME:
            raise QueryError(
                f"{audit_id} has no run stored for {repo}: the store holds no "
                "record of it. That means unknown, not clean — say so and read "
                "the ledger issue.",
                **_liveness(root, audit_id),
                runs=_ring(root, audit_id, repo),
            )
        raise QueryError(
            f"{audit_id} has no run {name!r} in the ring for {repo}",
            runs=_ring(root, audit_id, repo),
        )
    if envelope.get(report_status.SHADOW_KEY) is True and not include_shadow:
        raise QueryError(
            f"{audit_id}/{name} is a shadow run's report: a canary's results, not a "
            "live audit's. Answer from the live audit's stream instead.",
            shadow=True,
        )
    return name, envelope


def _open(args: argparse.Namespace) -> tuple[str, str, str, dict]:
    """Root, repository, run name and envelope for a per-run subcommand."""
    root = _root_of(args)
    repo = _resolve_repo(root, args.stream, args.repo)
    name, envelope = load_envelope(root, args.stream, repo, args.run, include_shadow=args.include_shadow)
    return root, repo, name, envelope


def _refuse_failed(audit_id: str, name: str, envelope: dict) -> None:
    """Refuse to read findings from a failed run: it stored a failure, not a
    report, so "no findings document" would understate it and zero would lie."""
    if not report_status.run_failed(envelope):
        return
    # A failure's stage is a helper's own short name for a step; anything but a
    # plain token is left out rather than quoted into an agent's answer.
    stage = (report_status._bounded_failure(envelope.get("failure")) or {}).get("stage")
    last_good = report_status._token(envelope.get("last_good_run"))
    raise QueryError(
        f"{audit_id}/{name} is a failed run"
        + (f" (it failed at {stage})" if stage else "")
        + ": it stored no report. That means unknown, not clean -- say so. "
        + _last_good_hint(last_good),
        outcome=report_status.FAILED_OUTCOME,
        last_good_run=last_good,
    )


def _last_good_hint(last_good: str | None) -> str:
    """What the refusal says about the run before the failure.

    A helper may store `last_good_run` as a ring stamp or as a run id. Only a
    stamp is what `--run` reads, so only a stamp gets that hint; a run id is
    named as one, since `--run` with it would only fail.
    """
    if last_good is None:
        return "The failure names no last good run."
    stamp = last_good[: -len(".json")] if last_good.endswith(".json") else last_good
    try:
        datetime.strptime(stamp, report_status.RUN_STAMP_FORMAT)
    except ValueError:
        return (
            f"The last good run's id is {last_good}, a run id and not a stamp, so --run "
            "cannot read it; name it if the question allows an older run."
        )
    # The refusal can't see the ring, and a run of failures can push the good
    # run out of it, so the hint says where to check.
    return (
        f"If the question allows an older run, read the last good one with --run {stamp} "
        "if `runs` still lists it; if not, it has left the ring and cannot be read."
    )


def _findings_of(audit_id: str, name: str, envelope: dict) -> list[dict]:
    _refuse_failed(audit_id, name, envelope)
    document = envelope.get("document")
    if not isinstance(document, dict):
        raise QueryError(f"{audit_id}/{name} carries no findings document")
    findings = document.get("findings")
    if not isinstance(findings, list):
        raise QueryError(f"{audit_id}/{name}: document.findings is not a list")
    if not all(isinstance(finding, dict) for finding in findings):
        raise QueryError(f"{audit_id}/{name}: document.findings holds a non-object entry")
    return findings


def _scope_clusters(audit_id: str, name: str, envelope: dict) -> list[dict]:
    _refuse_failed(audit_id, name, envelope)
    document = envelope.get("document")
    if not isinstance(document, dict):
        raise QueryError(f"{audit_id}/{name} carries no findings document")
    scope = document.get("scope")
    if not isinstance(scope, dict):
        raise QueryError(f"{audit_id}/{name}: document.scope is not an object")
    clusters = scope.get("clusters")
    if not isinstance(clusters, list):
        raise QueryError(f"{audit_id}/{name}: document.scope.clusters is not a list")
    if not all(isinstance(entry, dict) for entry in clusters):
        raise QueryError(f"{audit_id}/{name}: document.scope.clusters holds a non-object entry")
    return clusters


def _severity_key(finding: dict) -> tuple[int, str]:
    severity = str(finding.get("severity", "")).strip().lower()
    return (SEVERITY_ORDER.get(severity, len(SEVERITY_ORDER)), str(finding.get("id", "")))


def _identity(finding: dict) -> dict:
    """The columns that name a finding, and nothing that carries prose.

    Evidence excerpts, impact and the three `recommendation` fields are what
    make a document megabyte-scale, and none of them are needed to answer
    "which criticals are open" — `finding` returns them for the one id the
    answer landed on.
    """
    return {
        "id": finding.get("id"),
        "severity": finding.get("severity"),
        "title": finding.get("title"),
        "cluster": finding.get("cluster"),
        "check": finding.get("check"),
    }


def _matches(finding: dict, severity: str | None, cluster: str | None, check: str | None) -> bool:
    for wanted, key in ((severity, "severity"), (cluster, "cluster"), (check, "check")):
        if wanted is None:
            continue
        if str(finding.get(key, "")).strip().lower() != wanted.strip().lower():
            return False
    return True


# A shadow run's stream holds a canary's results, not a live audit's (#5623).
# Every answer leaves it out unless this flag asks for it, which the canary's
# comparison and its eval pass; an agent answering a person never does.
INCLUDE_SHADOW_FLAG = "--include-shadow"


def cmd_streams(args: argparse.Namespace) -> dict:
    """One row per stream — the fleet at a glance, no document read into the
    answer. `report_status.project` already computes this; the rows here are
    its projection with the per-stream `latest` flattened and the ring reduced
    to a count."""
    projection = report_status.project(_root_of(args), include_shadow=args.include_shadow)
    rows = [
        _stream_row(audit_id, stream, repo, entry)
        for audit_id, stream in sorted(projection["streams"].items())
        for repo, entry in (sorted((stream.get("repos") or {}).items()) or [(None, {})])
    ]
    unreadable = sorted({row["audit_id"] for row in rows if row["error"]})
    error = None
    if not projection["root_exists"]:
        error = _store_error(projection["root"], projection.get("root_error"))
    # Before `unreadable`: `project` stamps the lease failure onto every
    # stream's error, so naming those streams would blame stores that read fine.
    elif projection.get("lease_error"):
        error = (
            f"in-flight leases not readable ({projection['lease_error']}): a run "
            "in progress would not be listed. This is unknown, not clean."
        )
    elif unreadable:
        error = "streams that could not be read: " + ", ".join(unreadable)
    return {
        "root": projection["root"],
        "root_exists": projection["root_exists"],
        "root_error": projection.get("root_error"),
        "generated_at": projection["generated_at"],
        "ttl_s": projection["ttl_s"],
        "lease_error": projection.get("lease_error"),
        "streams": rows,
        # Shadow runs' streams left out (`--include-shadow` lists them).
        "shadow_hidden": projection.get("shadow_hidden", 0),
        "error": error,
    }


def _outcome_of(latest: dict) -> str | None:
    """The row's `outcome`: one of the two values a writer stores, else null."""
    value = latest.get(report_status.OUTCOME_KEY)
    return value if value in (report_status.FAILED_OUTCOME, report_status.OK_OUTCOME) else None


def _stream_row(audit_id: str, stream: dict, repo: str | None, entry: dict) -> dict:
    """One row per stream and repository; a stream with no store yet (never
    run, or a first run in flight) is one row with `repo` null."""
    latest = entry.get("latest") or {}
    started = stream.get("started") or {}
    gaps = latest.get("coverage_gaps")
    return {
        "audit_id": audit_id,
        "repo": repo,
        # The repository's own (`repo_liveness`): its newest run decides
        # `completed` or `failed`, as `runs --repo` reads it.
        "liveness": report_status.repo_liveness(stream, repo) if repo is not None else stream.get("liveness"),
        # "failed" when this repository's newest run stored a failure, not a
        # report: its counts below are then null, never zero. "ok" or null
        # (every fleet-audit run) is a report.
        "outcome": _outcome_of(latest),
        "last_good_run": latest.get("last_good_run"),
        "finished_at": latest.get("finished_at"),
        "status": latest.get("status"),
        "findings": latest.get("findings"),
        "critical": latest.get("critical"),
        "new": latest.get("new"),
        "resolved": latest.get("resolved"),
        # False when `finish` withheld the delta over a lost memory: `new`
        # and `resolved` are then 0 because nothing was claimed, not because
        # nothing changed.
        "delta_known": latest.get("delta_known"),
        "current": latest.get("current"),
        "clusters": latest.get("clusters"),
        "skipped": latest.get("skipped"),
        "partial": latest.get("partial"),
        # True when the issue still lists the previous run's findings, so
        # this run's zero `findings` and `critical` do not say it is clear.
        "ledger_held_open": latest.get("ledger_held_open"),
        # True when the row is the newest ring entry because a later run
        # failed before storing: the issue may be newer than this row.
        "latest_missing": entry.get("latest_missing"),
        # A count, not the gap strings: every stream's worth of prose is the
        # unbounded shape this command exists to avoid. `show` names them.
        "gaps": len(gaps) if isinstance(gaps, list) else None,
        "issue_number": latest.get("issue_number"),
        "issue_url": latest.get("issue_url"),
        "runs": len(entry.get("runs") or []),
        # The newest run-start record when it has no done mark (#6812): the
        # run that started last did not finish, so this row is the run
        # before it. Null for a finished run, or a stream with no records.
        "unfinished_run": entry.get("unfinished_run"),
        "running_since": started.get("started_at"),
        "age_s": started.get("age_s"),
        # A stream-level error -- the lease, a stray directory, a sibling
        # repository -- goes on every row of the stream, whatever its liveness:
        # a lease makes it `running` or `died` without clearing the error.
        "error": entry.get("error") or stream.get("error"),
    }


def cmd_show(args: argparse.Namespace) -> dict:
    """One run's envelope without `document` — status, delta counts, coverage
    gaps, issue link."""
    root, repo, name, envelope = _open(args)
    return {
        "root": root,
        "audit_id": args.stream,
        "repo": repo,
        "run": name,
        # The projection the status view renders off-pod, reused rather than
        # re-derived. The leading underscore marks it module-private to
        # report_status' own callers; this script is one of them by design,
        # and a second copy of "every key except these, plus these counts" is
        # exactly the drift that sharing the helpers prevents.
        "envelope": report_status._project_latest(
            {key: value for key, value in envelope.items() if key != "latest_missing"}
        ),
        # Always a boolean, as on the other per-run subcommands.
        "latest_missing": bool(envelope.get("latest_missing")),
        # Beside the envelope, never in it, and only on the newest run: the
        # stream's newest run-start record when it has no done mark (#6812).
        "unfinished_run": (
            report_status.unfinished_run_of(root, args.stream, repo)
            if _run_name(args.run) == report_status.LATEST_NAME
            else None
        ),
        "error": None,
    }


def cmd_findings(args: argparse.Namespace) -> dict:
    """Identity columns for the findings of one run, filterable. Never a body,
    never an excerpt, never recommendation prose."""
    root, repo, name, envelope = _open(args)
    findings = _findings_of(args.stream, name, envelope)
    matched = sorted(
        (f for f in findings if _matches(f, args.severity, args.cluster, args.check)),
        key=_severity_key,
    )
    shown = matched[: args.limit]
    return {
        "root": root,
        "audit_id": args.stream,
        "repo": repo,
        "run": name,
        "finished_at": envelope.get("finished_at"),
        "status": envelope.get("status"),
        "ledger_held_open": bool(envelope.get("ledger_held_open")),
        "latest_missing": bool(envelope.get("latest_missing")),
        "filters": {
            "severity": args.severity,
            "cluster": args.cluster,
            "check": args.check,
        },
        "total": len(findings),
        "matched": len(matched),
        "returned": len(shown),
        "truncated": len(shown) < len(matched),
        "findings": [_identity(finding) for finding in shown],
        "error": None,
    }


def cmd_finding(args: argparse.Namespace) -> dict:
    """One finding, whole. The only subcommand that returns prose."""
    root, repo, name, envelope = _open(args)
    findings = _findings_of(args.stream, name, envelope)
    for finding in findings:
        if str(finding.get("id", "")) == args.id:
            return {
                "root": root,
                "audit_id": args.stream,
                "repo": repo,
                "run": name,
                "finished_at": envelope.get("finished_at"),
                "latest_missing": bool(envelope.get("latest_missing")),
                "finding": finding,
                "error": None,
            }
    ordered = sorted(findings, key=_severity_key)
    raise QueryError(
        f"{args.stream}/{name} has no finding with id {args.id!r}",
        available=len(findings),
        ids=[f.get("id") for f in ordered[:MAX_ID_HINTS]],
    )


def cmd_checks(args: argparse.Namespace) -> dict:
    """The command behind every check one run says it performed.

    The ledger publishes these itself, in a collapsed table that is last in line
    for the body budget — so on a finding-heavy run it is dropped whole and
    replaced by a notice saying the commands are kept in the stored report and
    to ask the agent for that report to re-run any of them. This subcommand is
    what makes that sentence true: the alternative on offer was opening a
    138 KB envelope with a file tool, which the skill forbids for good reason.

    Rows come back in the document's own order, one per cluster and check, not
    in a re-sort. The published table groups the clusters that ran the same
    command into one row, in order of first appearance. `--cluster` and
    `--check` narrow before `--limit` bites.

    `checks_not_applicable` comes back alongside, because the notice counts
    those too and they are the claims most worth a second reader: an excluded
    check leaves the coverage denominator, which is the one way a partial run
    can read as complete.
    """
    root, repo, name, envelope = _open(args)
    clusters = _scope_clusters(args.stream, name, envelope)
    ran: list[dict] = []
    excluded: list[dict] = []
    for cluster in clusters:
        where = cluster.get("name")
        for entry in cluster.get("checks_run") or []:
            if isinstance(entry, dict):
                ran.append(
                    {
                        "cluster": where,
                        "check": entry.get("check"),
                        "command": entry.get("command"),
                    }
                )
        for entry in cluster.get("checks_not_applicable") or []:
            if isinstance(entry, dict):
                excluded.append(
                    {
                        "cluster": where,
                        "check": entry.get("check"),
                        "reason": entry.get("reason"),
                    }
                )
    matched = [row for row in ran if _matches(row, None, args.cluster, args.check)]
    na_matched = [row for row in excluded if _matches(row, None, args.cluster, args.check)]
    shown = matched[: args.limit]
    na_shown = na_matched[: args.limit]
    return {
        "root": root,
        "audit_id": args.stream,
        "repo": repo,
        "run": name,
        "finished_at": envelope.get("finished_at"),
        "status": envelope.get("status"),
        "latest_missing": bool(envelope.get("latest_missing")),
        "filters": {"cluster": args.cluster, "check": args.check},
        "scope_entries": len(clusters),
        "total": len(ran),
        "matched": len(matched),
        "returned": len(shown),
        "truncated": len(shown) < len(matched),
        "checks": shown,
        "not_applicable_total": len(excluded),
        "not_applicable_matched": len(na_matched),
        "not_applicable_returned": len(na_shown),
        "not_applicable_truncated": len(na_shown) < len(na_matched),
        "not_applicable": na_shown,
        "error": None,
    }


def cmd_diff(args: argparse.Namespace) -> dict:
    """What two ring entries disagree about: ids and titles added and resolved.

    Computed from each run's whole `document.findings`, not from the envelope's
    `new_ids`/`resolved_ids` — those are one run's delta against the run before
    it, which answers a different question than "what changed between Monday
    and Friday", and `current_ids` is the body's hidden block rather than the document.
    """
    root = _root_of(args)
    repo = _resolve_repo(root, args.stream, args.repo)
    # Before the ring checks, whose refusals list the ring's stamps: a shadow
    # stream is refused first, as `runs` refuses it (`load_envelope` below
    # refuses each envelope too).
    _refuse_shadow_stream(root, args)
    ring = _ring(root, args.stream, repo)
    if not ring:
        raise QueryError(f"{args.stream}: the run ring is empty, so there is nothing to diff")
    later = _run_name(args.to) if args.to else ring[-1]
    if later == report_status.LATEST_NAME:
        later = ring[-1]
    if later not in ring:
        raise QueryError(f"{args.stream} has no run {later!r} in the ring", runs=ring)
    if args.frm:
        earlier = _run_name(args.frm)
    else:
        index = ring.index(later)
        if index == 0:
            raise QueryError(
                f"{args.stream}: {later} is the oldest entry in the ring, so there "
                "is no earlier run to diff it against",
                runs=ring,
            )
        earlier = ring[index - 1]
    if earlier not in ring:
        raise QueryError(f"{args.stream} has no run {earlier!r} in the ring", runs=ring)

    if ring.index(earlier) >= ring.index(later):
        # Reversed, `added` and `resolved` would swap silently and read as a
        # true answer to the opposite question.
        raise QueryError(
            f"{args.stream}: --from {earlier} is not older than --to {later}", runs=ring
        )
    _, before_envelope = load_envelope(root, args.stream, repo, earlier, include_shadow=args.include_shadow)
    _, after_envelope = load_envelope(root, args.stream, repo, later, include_shadow=args.include_shadow)
    before = {str(f.get("id")): f for f in _findings_of(args.stream, earlier, before_envelope)}
    after = {str(f.get("id")): f for f in _findings_of(args.stream, later, after_envelope)}
    added = sorted((f for fid, f in after.items() if fid not in before), key=_severity_key)
    resolved = sorted((f for fid, f in before.items() if fid not in after), key=_severity_key)
    return {
        "root": root,
        "audit_id": args.stream,
        "repo": repo,
        "from": earlier,
        "to": later,
        "from_finished_at": before_envelope.get("finished_at"),
        "to_finished_at": after_envelope.get("finished_at"),
        # A partial run's document is silent about what it could not see, so
        # a finding absent from it is unseen rather than fixed; the harness
        # never announces one resolved over a partial run, and nor may this.
        "from_partial": bool(before_envelope.get("partial")),
        "to_partial": bool(after_envelope.get("partial")),
        # A run that held the ledger open refused to call the previous
        # findings resolved; its empty document says nothing more than that.
        "from_held_open": bool(before_envelope.get("ledger_held_open")),
        "to_held_open": bool(after_envelope.get("ledger_held_open")),
        "added": [_identity(f) for f in added[: args.limit]],
        "resolved": [_identity(f) for f in resolved[: args.limit]],
        "added_total": len(added),
        "resolved_total": len(resolved),
        "unchanged": len(set(before) & set(after)),
        "truncated": len(added) > args.limit or len(resolved) > args.limit,
        "error": None,
    }


def cmd_runs(args: argparse.Namespace) -> dict:
    """What the ring holds, so a `diff` can name real stamps.

    The ring by filename. Reading fourteen envelopes to decorate a listing
    would spend the whole store to answer "which runs are there". Liveness and
    the error come from the stream's projection, which reads each repository's
    newest envelope as `streams` does; no older ring entry is parsed.
    """
    root = _root_of(args)
    repo = _resolve_repo(root, args.stream, args.repo)
    ring = _ring(root, args.stream, repo)
    # The stream's error rides along as it does on every `streams` row -- a
    # sibling repository's corrupt store, a stray directory, an unreadable
    # lease -- and a lease that makes liveness `running` does not clear it.
    # The ring still lists; the error makes the exit 2, as it does there.
    liveness, error, shadow = _stream_state_and_shadow(root, args.stream, repo)
    _refuse_shadow(args, shadow)
    return {
        "root": root,
        "audit_id": args.stream,
        "repo": repo,
        "count": len(ring),
        "runs": ring,
        "newest": ring[-1] if ring else None,
        "liveness": liveness,
        "error": error,
    }


def _writer_helpers():
    """`audit_report`, the writer, for the rules `compare` must read runs by.

    A finding's id (`published_id`, for a `declared[]` entry, which
    carries none) and whether a run checked a target (`unread_target_reason`)
    are the writer's own judgements. A second copy here would drift from them.
    It is imported only by `compare`, so the agent's subcommands load nothing
    more than they did.
    """
    try:
        import audit_report  # noqa: PLC0415 -- see the docstring
    except ImportError as exc:
        raise QueryError(f"cannot import audit_report from {HELPERS_DIR}: {_oneline(exc)}") from exc
    return audit_report


def run_written_by(root: str, audit_id: str, repo: str, task: str) -> str:
    """The ring entry `task` wrote to `audit_id`'s ring for `repo`. Raises QueryError.

    The entry whose writer sidecar names `builtin-schedule:<audit_id>:<task>`
    and holds the SHA-256 of the entry's own bytes, newest first, as the bench's
    shadow check reads it. An entry whose sidecar names this task but whose
    bytes no longer match its digest is torn or replaced: it is named under
    `unreadable_runs`, as an entry or sidecar that couldn't be read is, since
    it is evidence of the run. No entry is a run that died before `finish`, or
    never ran: the comparison counts that slot as a gap, never as a pass. The sidecar is on disk only, so the
    broker store can't answer this.
    """
    if _is_broker(root):
        raise QueryError(
            "a run is found by its task through the writer sidecar on disk, which the "
            "broker store doesn't serve: pass --root naming the store directory"
        )
    try:
        runs_dir = os.path.join(report_status.store_path(root, audit_id, repo), report_status.RUNS_DIR)
    except ValueError as exc:
        raise QueryError(f"{audit_id} in {repo}: {_oneline(exc)}") from exc
    wanted = f"{WRITER_BUILTIN}:{audit_id}:{task}"
    unreadable: list[str] = []
    for name in reversed(_ring(root, audit_id, repo)):
        stem = name[: -len(".json")]
        try:
            with open(os.path.join(runs_dir, stem + WRITER_SUFFIX), "rb") as handle:
                sidecar = json.loads(handle.read().decode("ascii"))
            with open(os.path.join(runs_dir, name), "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except FileNotFoundError:
            # A shell run's entry, or one from before the broker stamped them.
            continue
        except (OSError, ValueError):
            unreadable.append(name)
            continue
        if isinstance(sidecar, dict) and sidecar.get("writer") == wanted:
            if sidecar.get("sha256") == digest:
                return name
            # This task wrote here, and the entry's bytes aren't the ones it
            # wrote: a torn or replaced entry, which is evidence of a run,
            # not of a death.
            unreadable.append(name)
    if unreadable:
        raise QueryError(
            f"{audit_id} has no readable ring entry for {repo} written by task {task}, and "
            "these entries or their sidecars could not be read",
            task=task,
            unreadable_runs=unreadable,
        )
    raise QueryError(
        f"{audit_id} has no ring entry for {repo} written by task {task}: the run died "
        "before finish, never ran, or has left the ring",
        task=task,
        died=True,
    )


def _epoch_of(value: object) -> float | None:
    """An envelope timestamp as epoch seconds, or None when it doesn't parse. UTC when naive."""
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.timestamp()


def _nearest_run(
    root: str, audit_id: str, repo: str, field: str, epoch: float, window_s: float
) -> tuple[str, dict, list[str]]:
    """The ring entry of `audit_id` whose `field` is nearest `epoch`, within `window_s`.

    `field` is the canary's own (`started_at`, else `finished_at`), so like is
    compared with like: a run's start against a run's start. Returns the
    entry's name, its envelope, and the entries that couldn't be read or don't
    carry `field` (a failed run, which stored no report, is one) and may have been the pair: stamped within
    UNREADABLE_PAIR_WINDOWS windows of `epoch`, or with a stamp that doesn't
    parse. Those are named, not skipped silently, and the comparison doesn't
    read as clean beside them. Raises QueryError when nothing readable is
    inside the window.
    """
    best: tuple[float, str, dict] | None = None
    unreadable: list[str] = []

    def maybe_the_pair(name: str) -> bool:
        try:
            stamped = datetime.strptime(name[: -len(".json")], report_status.RUN_STAMP_FORMAT)
        except ValueError:
            return True
        at = stamped.replace(tzinfo=timezone.utc).timestamp()
        return abs(at - epoch) <= window_s * UNREADABLE_PAIR_WINDOWS

    for name in _ring(root, audit_id, repo):
        try:
            _, envelope = load_envelope(root, audit_id, repo, name)
        except QueryError:
            if maybe_the_pair(name):
                unreadable.append(name)
            continue
        # A failed run stored no report, so it can't be the pair. Near enough
        # to have been, it is named beside the answer, never compared.
        at = None if report_status.run_failed(envelope) else _epoch_of(envelope.get(field))
        if at is None:
            if maybe_the_pair(name):
                unreadable.append(name)
            continue
        distance = abs(at - epoch)
        if distance <= window_s and (best is None or distance < best[0]):
            best = (distance, name, envelope)
    if best is None:
        raise QueryError(
            f"{audit_id} has no run for {repo} whose {field} is within "
            f"{window_s / SECONDS_PER_HOUR:g}h of the canary run's",
            unreadable_runs=unreadable,
        )
    return best[1], best[2], unreadable


def _list_of_objects(value: object, what: str) -> list[dict]:
    """`value` as a list of objects, absent as empty. Raises QueryError otherwise.

    `compare` reads more of a document than the other subcommands do, and a
    malformed one is an answer with an `error`, as everywhere in this file,
    never a traceback.
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise QueryError(f"{what} is not a list of objects")
    return value


class _Side:
    """One run, as `compare` reads it: its findings and what it did and didn't check."""

    def __init__(self, writer, audit_id: str, name: str, envelope: dict) -> None:
        where = f"{audit_id}/{name}"
        self.envelope = envelope
        self.findings = _findings_of(audit_id, name, envelope)
        clusters = _scope_clusters(audit_id, name, envelope)
        self.document = envelope["document"]
        self.ids = {str(f.get("id")) for f in self.findings}
        block = self.document.get(POSTURES_WITHHELD_KEY)
        if block is not None and not isinstance(block, dict):
            raise QueryError(f"{where}: document.{POSTURES_WITHHELD_KEY} is not an object")
        self.withheld = _list_of_objects(
            (block or {}).get("findings"), f"{where}: document.{POSTURES_WITHHELD_KEY}.findings"
        )
        self.withheld_ids = {str(f.get("id")) for f in self.withheld}
        declared = _list_of_objects(self.document.get(DECLARED_KEY), f"{where}: document.{DECLARED_KEY}")
        # The id the ledger spells a finding by, clipped as validation clips
        # a published one, so the two sets compare.
        self.declared_ids = {writer.published_id(entry) for entry in declared}
        self.audited: dict[str, str] = {}
        self.covered: dict[str, set[str]] = {}
        self.na: dict[str, set[str]] = {}
        for cluster in clusters:
            target = str(cluster.get("name", "")).strip()
            key = writer._id_segment(target)
            for field in ("checks_run", "checks_not_applicable"):
                _list_of_objects(cluster.get(field), f"{where}: {target}'s {field}")
            self.audited[key] = target
            self.na[key] = set(writer.checks_na(cluster))
            self.covered[key] = set(writer.checks_ran(cluster)) | self.na[key]
        scope = self.document["scope"]
        self.skipped: dict[str, str] = {}
        for entry in _list_of_objects(scope.get("skipped"), f"{where}: document.scope.skipped"):
            target = str(entry.get("cluster", "")).strip()
            self.skipped[writer._id_segment(target)] = target
        gaps = envelope.get("coverage_gaps")
        self.gaps = [str(g) for g in gaps] if isinstance(gaps, list) else []

    def not_audited(self, other: "_Side") -> list[str]:
        """The clusters this run didn't read: skipped, or audited by `other` and absent here."""
        names = dict(self.skipped)
        for key, target in other.audited.items():
            if key not in self.audited and key not in self.skipped:
                names[key] = target
        return sorted(names.values())

    def clusters_short(self, other: "_Side") -> list[str]:
        """The clusters `other` audited and this run didn't. A cluster both skipped isn't one."""
        return sorted(target for key, target in other.audited.items() if key not in self.audited)

    def checks_short(self, other: "_Side") -> list[str]:
        """`<cluster>: <check>` for each check `other` covered on a cluster both audited and this run didn't.

        Covered is ran or declared not applicable, as the writer counts a
        check looked at. This is the coverage a finding can't show: a check the
        other run ran and found nothing with.
        """
        rows = []
        for key, target in other.audited.items():
            if key in self.audited:
                rows.extend(f"{target}: {check}" for check in sorted(other.covered[key] - self.covered[key]))
        return rows


def _absence_reason(writer, finding: dict, side: _Side, other: _Side) -> str:
    """Why `other` doesn't hold `side`'s `finding`: one of COMPARE_REASONS, in their order."""
    fid = str(finding.get("id"))
    if fid in other.withheld_ids:
        return COMPARE_WITHHELD
    if fid in other.declared_ids:
        return COMPARE_DECLARED
    cluster = str(finding.get("cluster", "") or "")
    check = str(finding.get("check", "")).strip()
    key = writer._id_segment(cluster) if cluster.strip() else ""
    if key and check in other.na.get(key, set()):
        return COMPARE_NOT_APPLICABLE
    # The writer reads a target its run never named as gone from the fleet. In
    # a comparison, a cluster this run audited and the other didn't list is
    # one the other didn't audit. A target neither lists (a project-level
    # finding, say) is left to the writer's rule.
    if key and (key in other.skipped or (key in side.audited and key not in other.audited)):
        return COMPARE_NOT_AUDITED
    if writer.unread_target_reason(other.document, check, cluster) is not None:
        return COMPARE_NOT_RUN
    return COMPARE_MISSED


def _bounded(rows: list, limit: int) -> dict:
    return {"total": len(rows), "truncated": len(rows) > limit, "items": rows[:limit]}


def _run_summary(audit_id: str, repo: str, name: str, side: _Side, other: _Side, limit: int) -> dict:
    by_severity: dict[str, int] = {}
    for finding in side.findings:
        severity = str(finding.get("severity", "")).strip().lower()
        by_severity[severity] = by_severity.get(severity, 0) + 1
    envelope = side.envelope
    return {
        "audit_id": audit_id,
        "repo": repo,
        "run": name,
        "started_at": envelope.get("started_at"),
        "finished_at": envelope.get("finished_at"),
        "status": envelope.get("status"),
        "partial": bool(envelope.get("partial")),
        "silent_ok": bool(envelope.get("silent_ok")),
        "id_scheme": envelope.get("id_scheme"),
        "findings": len(side.findings),
        "by_severity": by_severity,
        "postures_withheld": len(side.withheld),
        "declared": len(side.declared_ids),
        "clusters_audited": _bounded(sorted(side.audited.values()), limit),
        "clusters_not_audited": _bounded(side.not_audited(other), limit),
        # What the other run covered and this one didn't: the measure of a
        # shorter run, whether or not a finding shows it.
        "clusters_short": _bounded(side.clusters_short(other), limit),
        "checks_short": _bounded(side.checks_short(other), limit),
        # Every check this run covered (ran, or declared not applicable) over
        # every cluster it audited. Zero with clusters audited is a run that
        # looked at nothing, which a comparison must not read as agreement.
        "checks_covered": sum(len(checks) for checks in side.covered.values()),
        "coverage_gaps": _bounded(side.gaps, limit),
    }


def _absent_from(writer, side: _Side, other: _Side, limit: int) -> dict:
    """The findings `side` holds and `other` lacks, grouped by why."""
    grouped: dict[str, list[dict]] = {reason: [] for reason in COMPARE_REASONS}
    for finding in sorted(side.findings, key=_severity_key):
        if str(finding.get("id")) not in other.ids:
            grouped[_absence_reason(writer, finding, side, other)].append(_identity(finding))
    return {reason: _bounded(rows, limit) for reason, rows in grouped.items()}


def cmd_compare(args: argparse.Namespace) -> dict:
    """One canary run against the live audit's run nearest it (#5620's A/B).

    The canary run is the entry its task wrote (`run_written_by`), never the
    stream's `latest`: a shadow run records no run-start, so a canary that died
    before `finish` leaves `latest` on an older run and nothing flags it. Its
    pair is the live stream's entry nearest it in time, start against start
    (finish against finish where the canary records no start), inside
    `--window-hours`, unless `--against-run` names one.

    Findings match by id. A finding one run holds and the other lacks is
    grouped by why (COMPARE_REASONS): withheld by the other run for want of a
    declared-intent search, declared intended there (`published_id`), a check
    that doesn't apply on that cluster, a cluster this run audited and the
    other skipped or didn't list, a check the other run didn't run there
    (`unread_target_reason`), or `missed`, where by the writer's rules the
    other run checked that target and saw nothing. Coverage that no finding
    shows, a cluster or check one run covered and the other didn't, is in each
    run's `clusters_short` and `checks_short`. Lists are identity
    columns only, capped at `--limit`, each with its total.
    """
    writer = _writer_helpers()
    root = _root_of(args)
    # Both names come from the command line: each is held to one name inside
    # the store before anything projects or lists it, as `diff` and `runs`
    # resolve theirs before projecting.
    _inside_store(args.stream, "stream")
    _inside_store(args.against, "stream")
    if _stream_state_and_shadow(root, args.against)[2]:
        raise QueryError(f"{args.against} is a shadow run's stream: --against names the live audit's")
    if args.stream not in _stream_ids(root):
        # A canary whose first run died has no stream yet: that is a died run,
        # not an unreadable store.
        raise QueryError(
            f"{args.stream} has no stream yet, so task {args.task} wrote nothing: the run "
            "died before finish or never ran",
            task=args.task,
            died=True,
        )
    canary_repo = _resolve_repo(root, args.stream, args.repo)
    live_repo = _resolve_repo(root, args.against, args.repo)
    canary_name = run_written_by(root, args.stream, canary_repo, args.task)
    _, canary_envelope = load_envelope(
        root, args.stream, canary_repo, canary_name, include_shadow=args.include_shadow
    )
    unreadable: list[str] = []
    field = None
    if args.against_run:
        live_name, live_envelope = load_envelope(root, args.against, live_repo, args.against_run)
    else:
        field = next((key for key in PAIR_TIME_FIELDS if _epoch_of(canary_envelope.get(key)) is not None), None)
        if field is None:
            raise QueryError(
                f"{args.stream}/{canary_name} says neither when it started nor when it "
                "finished, so it has no pair by time: name one with --against-run"
            )
        live_name, live_envelope, unreadable = _nearest_run(
            root, args.against, live_repo, field,
            _epoch_of(canary_envelope[field]), args.window_hours * SECONDS_PER_HOUR,
        )
    canary = _Side(writer, args.stream, canary_name, canary_envelope)
    live = _Side(writer, args.against, live_name, live_envelope)
    return {
        "root": root,
        "task": args.task,
        "paired_on": field,
        "window_hours": None if args.against_run else args.window_hours,
        "canary": _run_summary(args.stream, canary_repo, canary_name, canary, live, args.limit),
        "live": _run_summary(args.against, live_repo, live_name, live, canary, args.limit),
        "unreadable_live_runs": unreadable,
        # Ids compare only within one id scheme; a mismatch makes every
        # difference below suspect, so it is said once, here.
        # Two runs that don't say aren't known to match.
        "id_scheme_match": canary_envelope.get("id_scheme") is not None
        and canary_envelope.get("id_scheme") == live_envelope.get("id_scheme"),
        "in_both": len(canary.ids & live.ids),
        "live_only": _absent_from(writer, live, canary, args.limit),
        "canary_only": _absent_from(writer, canary, live, args.limit),
        # A clean run posts nothing. Reported, not judged: a canary with only
        # withheld postures is clean beside a live run that published them.
        "clean": {"canary": not canary.findings, "live": not live.findings},
        "error": None,
    }


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded reads of the fleet-audit report store.",
        epilog="Exit 0 answered the question; exit 2 could not, and the JSON says why.",
    )
    # No literal fallback: a third copy of the root is one more to drift, and
    # without report_status every subcommand refuses anyway.
    default_root = os.environ.get("FLEET_AUDIT_REPORTS_DIR") or getattr(
        report_status, "REPORTS_DIR", "unknown: the fleet-audit skill is not installed"
    )
    parser.add_argument("--root", help=f"store root to read (default: {default_root})")
    # Repeated on every subparser so `… findings compliance-audit --root X`
    # works too, and suppressed so the subparser's absent value never
    # overwrites one given before the subcommand.
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--root", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    shared.add_argument(
        INCLUDE_SHADOW_FLAG,
        dest="include_shadow",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    repo_flag = argparse.ArgumentParser(add_help=False)
    repo_flag.add_argument(
        "--repo",
        help="the ledger's repository: owner/name on GitHub, or <host>/<path> on another "
        "forge; required when the stream has several",
    )
    run_flag = argparse.ArgumentParser(add_help=False)
    run_flag.add_argument(
        "--run",
        help="a stamp from `runs` (with or without .json); default is the newest run",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    streams = subcommands.add_parser(
        "streams", parents=[shared], help="one row per stream: last run, status, counts, liveness"
    )
    streams.set_defaults(handler=cmd_streams)

    show = subcommands.add_parser(
        "show", parents=[shared, repo_flag, run_flag], help="one run's envelope without its document"
    )
    show.add_argument("stream")
    show.set_defaults(handler=cmd_show)

    findings = subcommands.add_parser(
        "findings", parents=[shared, repo_flag, run_flag], help="finding id/severity/title/cluster/check"
    )
    findings.add_argument("stream")
    findings.add_argument("--severity", help="critical, major or minor")
    findings.add_argument("--cluster")
    findings.add_argument("--check")
    findings.add_argument("--limit", type=_positive, default=DEFAULT_LIMIT)
    findings.set_defaults(handler=cmd_findings)

    finding = subcommands.add_parser(
        "finding", parents=[shared, repo_flag, run_flag], help="one finding in full, prose included"
    )
    finding.add_argument("stream")
    finding.add_argument("id")
    finding.set_defaults(handler=cmd_finding)

    checks = subcommands.add_parser(
        "checks",
        parents=[shared, repo_flag, run_flag],
        help="the command behind each check a run ran, and the checks it excluded",
    )
    checks.add_argument("stream")
    checks.add_argument("--cluster")
    checks.add_argument("--check")
    checks.add_argument("--limit", type=_positive, default=DEFAULT_LIMIT)
    checks.set_defaults(handler=cmd_checks)

    diff = subcommands.add_parser(
        "diff", parents=[shared, repo_flag], help="what changed between two runs in the ring"
    )
    diff.add_argument("stream")
    diff.add_argument("--from", dest="frm", help="older stamp (default: the one before --to)")
    diff.add_argument("--to", dest="to", help="newer stamp (default: the newest run)")
    diff.add_argument("--limit", type=_positive, default=DEFAULT_LIMIT)
    diff.set_defaults(handler=cmd_diff)

    runs = subcommands.add_parser("runs", parents=[shared, repo_flag], help="the stamps the ring holds")
    runs.add_argument("stream")
    runs.set_defaults(handler=cmd_runs)

    # In HIDDEN_SUBCOMMANDS, with no help line.
    compare = subcommands.add_parser("compare", parents=[shared, repo_flag])
    compare.add_argument("stream", help="the canary's stream")
    compare.add_argument("--task", required=True, help="the canary run's task id")
    compare.add_argument("--against", required=True, help="the live audit's stream")
    compare.add_argument("--against-run", help="the live run's stamp (default: the one nearest in time)")
    compare.add_argument("--window-hours", type=_positive, default=DEFAULT_PAIR_WINDOW_HOURS)
    compare.add_argument("--limit", type=_positive, default=DEFAULT_LIMIT)
    compare.set_defaults(handler=cmd_compare)
    # `--help` lists the subcommands a person or the agent may ask.
    subcommands.metavar = "{" + ",".join(n for n in subcommands.choices if n not in HIDDEN_SUBCOMMANDS) + "}"
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if report_status is None:
        print(json.dumps({"error": IMPORT_ERROR, "looked_in": str(HELPERS_DIR)}, sort_keys=True))
        return 2
    try:
        payload = args.handler(args)
    except QueryError as exc:
        payload = {"error": str(exc), **exc.fields}
    print(json.dumps(payload, sort_keys=True))
    return 2 if payload.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
