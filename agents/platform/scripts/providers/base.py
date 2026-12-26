#!/usr/bin/env python3
"""What a forge is, expressed as the ten things that differ between forges.

Less differs than it looks. Cloning, bundling, the publish safety checks, the
scratch lifecycle, the size ceilings and every subprocess belong to the broker
and are the same everywhere. A forge decides which hostnames are its own, what
a URL of its names, where to clone from, which of the collaboration verbs it
serves, how its credential is acquired and presented, which transport reaches
its API, how many instances of itself this install has -- and, for each verb it
serves, what to ask for and how to translate the answer.

Two members are worth reading twice, because they are the ones a
single-forge design would not have.

`transport` is a *declaration*, not an implementation. The forge names what it
needs and the broker constructs it. That keeps the rule that a forge says what
to call and never how to execute it, while allowing a transport that is not a
subprocess -- which is what an interface shaped as `api_command() -> argv`
would have ruled out without ever saying so.

`for_config` is what lets the registry stay ignorant of any particular forge.
Of a hosted forge an install has exactly one or none; of a self-managed one it
may have four, at hostnames chosen by whoever runs them. Asking the class how
many of itself to build is the only version of that question that does not put
a hostname in a shared file.

What a forge may **not** do, in any implementation:

- run a subprocess, or choose a working directory for one
- choose a scratch path, or set a timeout, or bypass a size ceiling
- reach the network except through the transport the broker built for it

Those are not style rules. On `main` a single executor is the one place that
applies the executable allowlist, the argv refusal list, `GIT_ALLOW_PROTOCOL`,
the forced git config, `GIT_EDITOR=false`, and the timeout and output ceilings.
A forge that ran its own subprocess would be a second path past all of them,
and the controls would still look present in the file that no longer decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

import repo_ref
from workspace_paths import WorkspaceError

from .credentials import Credential, NoCredential
from .errors import Override
from .validate import repo_segments, validate_labels

# The key a `proposal_tally` answer carries the forge's one count of every state
# under, where the forge counts the states in separate queries.
TALLY_TOTAL = "total"

# The seconds a forge's request limit is counted over unless the forge says otherwise.
QUOTA_WINDOW_SECONDS = 3600.0
# The name of the request quota a forge has when it has one, and of the main
# one where it has several.
QUOTA_RESOURCE_CORE = "core"

# The refusal of an adapter when the forge answers for a repository with
# another name than the one that the install has (`RepositoryNameDiffers`).
# The status and the code are those of the redirect refusal of the HTTP
# transport; the text is for this case.
REPOSITORY_NAME_DIFFERS_STATUS = 502
REPOSITORY_NAME_DIFFERS_CODE = "FORGE_REDIRECTED"
REPOSITORY_NAME_DIFFERS_TEXT = (
    "The forge does not answer for the repository that this install names: its "
    "answer has another name, as for a repository that was renamed or moved. "
    "Nothing you can do from here will fix it. An administrator corrects the "
    "repository of this install; report it and stop rather than retrying."
)
# The code of `ProposalStateUnread`: an adapter cannot read a state of a
# proposal that the proposal rule of an unattended write asks for.
PROPOSAL_STATE_UNREAD_CODE = "PROPOSAL_STATE_UNREAD"

# The batch listing (`batch-list`): one question asked of several repositories
# in one request. A request asks one shape.
BATCH_ISSUES_UPDATED = "issues-updated"
BATCH_ISSUES_LABELLED = "issues-labelled"
BATCH_ISSUES_UNLABELLED = "issues-unlabelled"
BATCH_PROPOSALS_OPEN = "proposals-open"
BATCH_HEAD_REVISION = "head-revision"
BATCH_SHAPES: tuple[str, ...] = (
    BATCH_ISSUES_UPDATED,
    BATCH_ISSUES_LABELLED,
    BATCH_ISSUES_UNLABELLED,
    BATCH_PROPOSALS_OPEN,
    BATCH_HEAD_REVISION,
)
# The shapes that list issues, which a forge with no issue tracker refuses.
BATCH_ISSUE_SHAPES = frozenset({BATCH_ISSUES_UPDATED, BATCH_ISSUES_LABELLED, BATCH_ISSUES_UNLABELLED})
# The shapes that only a combined request answers: no forge has a
# per-repository call for them (`Forge.batch_rows` refuses), so a forge with
# no size for one refuses the shape.
BATCH_COMBINED_SHAPES = frozenset({BATCH_ISSUES_UNLABELLED})
# The key a repository's rows are under, by shape. `head-revision` has no rows.
BATCH_ROWS_KEY = {
    BATCH_ISSUES_UPDATED: "issues",
    BATCH_ISSUES_LABELLED: "issues",
    BATCH_ISSUES_UNLABELLED: "issues",
    BATCH_PROPOSALS_OPEN: "proposals",
}
# `issues-unlabelled` names the labels in this field, as `issue-list` does:
# open issues that carry none of them. At most this many names, each at most
# this many characters (the longest label title a forge here stores).
BATCH_EXCLUDE_LABELS_FIELD = "excludeLabels"
BATCH_EXCLUDE_LABELS_MAX = 10
BATCH_LABEL_LENGTH_MAX = 255
# The refusal when a forge's combined request does not take a shape's filter,
# as an older self-managed instance does not: the whole request, with a code
# of its own, so a caller can tell it from a rate limit or a refused
# credential and read the repositories one by one.
BATCH_FILTER_UNSUPPORTED_CODE = "FORGE_FILTER_UNSUPPORTED"
BATCH_FILTER_UNSUPPORTED_STATUS = 501
# The fields of a row. A subset of what the single-repository listings carry
# under the same names, so that a combined request stays small.
BATCH_ROW_FIELDS = {
    "issues": ("number", "title", "state", "labels", "updated"),
    "proposals": ("number", "source", "sourceRepo", "labels", "updated"),
}
# Rows asked of each repository: the default, and the most a request may ask.
# A forge's `batch_sizes` are set for the most.
BATCH_ROWS_DEFAULT = 5
BATCH_ROWS_MAX = 20
# How `since` is handed to a forge: UTC, to the second.
BATCH_SINCE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
BATCH_VERB = "batch-list"
# A repository's answer when the forge has none for it: `{"missing": true}`,
# with no rows and no revision. The forge says the same for a repository that
# is gone and for one the credential cannot read, so this does not say which.
BATCH_MISSING = "missing"
# The refusals of a per-repository call that are that answer: the forge's
# not-found and forbidden (`errors.GUIDANCE`). Every other refusal (rate
# limit, a refused credential, a forge that did not answer) fails the
# request, because the next repository would get it too.
BATCH_MISSING_CODES = frozenset({"FORGE_NOT_FOUND", "FORGE_FORBIDDEN"})
# The request field that asks for combined requests alone, and its one value.
# With it a repository whose forge has no combined request for the shape is
# answered `{"combined": false}` and is not asked, and the answer carries the
# field back at its top level so that a caller can tell it was read.
BATCH_COMBINED = "combined"
BATCH_COMBINED_ONLY = "only"

# The states a commit status has to the broker, whatever the forge calls them.
STATUS_SUCCESS = "success"
STATUS_PENDING = "pending"
STATUS_FAILURE = "failure"
# How many status rows a `commit_status_get` bounded by this looks through for
# its context; a forge may keep its own bound instead. Past the
# bound the read is refused, not answered "none": a status left unread may be
# the green one.
MAX_STATUS_ROWS = 1000
STATUS_UNREAD_CODE = "FORGE_CALL_FAILED"
STATUS_UNREAD_HTTP = 502

# Re-exported so a forge package can refuse a request without importing outside
# the shared contract. `WorkspaceError` is the broker's "the caller sent
# something wrong" with an HTTP status attached; a forge raises it for anything
# specific to its own request shapes that the shared validators cannot know.

__all__ = [
    "BATCH_HEAD_REVISION",
    "BATCH_ISSUES_LABELLED",
    "BATCH_ISSUES_UPDATED",
    "BATCH_ISSUES_UNLABELLED",
    "BATCH_ISSUE_SHAPES",
    "BATCH_COMBINED_SHAPES",
    "BATCH_EXCLUDE_LABELS_FIELD",
    "BATCH_EXCLUDE_LABELS_MAX",
    "BATCH_LABEL_LENGTH_MAX",
    "BATCH_FILTER_UNSUPPORTED_CODE",
    "BATCH_FILTER_UNSUPPORTED_STATUS",
    "BATCH_PROPOSALS_OPEN",
    "BATCH_ROWS_DEFAULT",
    "BATCH_ROWS_KEY",
    "BATCH_ROWS_MAX",
    "BATCH_ROW_FIELDS",
    "BATCH_SHAPES",
    "BATCH_VERB",
    "BATCH_MISSING",
    "BATCH_MISSING_CODES",
    "BATCH_COMBINED",
    "BATCH_COMBINED_ONLY",
    "batch_answer",
    "batch_combined_only",
    "batch_missing",
    "batch_query",
    "newest_update_first",
    "empty_repository",
    "BROKER_VERBS",
    "TALLY_TOTAL",
    "tally_with_open",
    "COLLABORATION_VERBS",
    "ISSUE_VERBS",
    "LABEL_FIELDS",
    "Forge",
    "ForgeUnsupported",
    "IdentityUnknown",
    "LabelsUnsupported",
    "ProposalStateUnread",
    "QuotaReading",
    "StubForge",
    "WorkspaceError",
    "listing",
    "quota_reading",
]

# The verbs a forge may serve, plus the ones the broker serves for every forge.
# Spelled with hyphens because that is how they appear in a route and in the
# `verbs` list a caller reads back from `capabilities`.
#
# The first eight were the version-control skill's; the rest arrived with the
# consumer migration and are the union of what the shipped callers actually do
# to a forge -- edit and close what they opened, read a proposal's commits,
# acknowledge a comment, keep a label in existence. Decided by the callers,
# not by any forge's API surface.
COLLABORATION_VERBS: tuple[str, ...] = (
    "proposal-create",
    "proposal-list",
    "proposal-view",
    "proposal-comment",
    "proposal-update",
    "proposal-close",
    "proposal-commits",
    "proposal-acknowledge",
    "issue-create",
    "issue-list",
    "issue-view",
    "issue-comment",
    "issue-update",
    "issue-close",
    "label-ensure",
)

# The issue verbs as one group. A forge with no issue tracker omits all of them,
# and a caller that keeps a ledger in issues reads their absence from
# `capabilities` to keep it somewhere else.
ISSUE_VERBS: tuple[str, ...] = tuple(
    verb for verb in COLLABORATION_VERBS if verb.startswith("issue-")
)

# The payload fields that carry labels. They are fields of other verbs, not
# verbs, so `verbs` cannot say that a forge has no labels: the `labels`
# capability says it, and the broker refuses these fields by name on a forge
# that declares none (`Forge.refuse_labels`).
LABEL_FIELDS: tuple[str, ...] = ("labels", "labelsAdd", "labelsRemove", "excludeLabels")

# `branch-view` and `branch-delete` are the broker's rather than a forge's for the
# reason `publish` is: which refs a remote holds, and removing one, is git
# against a URL on every forge. `snapshot` is git against a URL too.
# `proposal-claim` is the broker's because the claim token it burns is the
# broker's: no forge has one. `revision-contains` is git against a URL too.
# `proposal-reviews` and `proposal-closer` are forge reads, kept here rather than in
# COLLABORATION_VERBS because only a library caller runs them. `batch-list` is
# the broker's because it names several repositories, which no forge verb does.
# `proposal-listing` is the broker's because it answers from the listings the
# broker keeps and calls no forge.
BROKER_VERBS: tuple[str, ...] = (
    "capabilities", "clone", "snapshot", "publish", "identity", "branch-view", "branch-delete",
    "branch-protection", "proposal-claim", "revision-contains", "proposal-practice-label",
    "proposal-classify-risk", "proposal-risk-label", "proposal-reviews", "proposal-closer",
    BATCH_VERB,
    "proposal-listing",
)
# Served to library callers only (`vcs_client.snapshot`, the `pr_opened` hook's
# claim, the post-merge check's ancestry and change-request reads, the fleet
# audit's auto-merge label, deterministic PR risk classification and labelling,
# the proposal sweep's closer check, the autonomy dial's branch protection
# check, and the jobs that read the kept listing of open proposals), so
# `capabilities` does not advertise them: no `vcs.py` command runs
# them, and an advertised verb sends the agent to a command that does not exist.
LIBRARY_VERBS: frozenset[str] = frozenset(
    {
        "snapshot",
        "branch-protection",
        "proposal-claim",
        "revision-contains",
        "proposal-practice-label",
        "proposal-classify-risk",
        "proposal-risk-label",
        "proposal-reviews",
        "proposal-closer",
        BATCH_VERB,
        "proposal-listing",
    }
)



def tally_with_open(tally: dict[str, Any]) -> dict[str, Any]:
    """`tally` with `open` as the remainder of its one count less merged and closed.

    The three counts are separate requests, not one snapshot, so a proposal
    that changes state between two of them is counted twice or not at all;
    the remainder keeps the sum at the forge's one count. Clamped at zero, so
    a count that straddled a merge never publishes a negative gauge.
    """
    tally["open"] = max(tally[TALLY_TOTAL] - tally["merged"] - tally["closed"], 0)
    return tally

@dataclass(frozen=True)
class QuotaReading:
    """What one forge answer said of the credential's request quota.

    `reset_at` is when the quota refills, in seconds since the epoch. A field
    the answer did not carry, or carried malformed, is None; a reading whose
    `remaining` is None says nothing a caller can pace on, and reads as unknown.
    """

    limit: int | None
    remaining: int | None
    reset_at: float | None


def _quota_number(headers: Mapping[str, Any], name: str) -> int | None:
    value = str(headers.get(name) or "").strip()
    return int(value) if value.isascii() and value.isdigit() else None


def quota_reading(
    headers: Mapping[str, Any], limit: str, remaining: str, reset: str
) -> QuotaReading | None:
    """The reading three headers give (lower-case names, `reset` in epoch
    seconds), or None when the answer carried none of them."""
    reset_at = _quota_number(headers, reset)
    reading = QuotaReading(
        _quota_number(headers, limit),
        _quota_number(headers, remaining),
        None if reset_at is None else float(reset_at),
    )
    return None if reading == QuotaReading(None, None, None) else reading


class ForgeUnsupported(WorkspaceError):
    """This host is not one this install has a credential and a client for."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status=501, code="FORGE_UNSUPPORTED")


class LabelsUnsupported(ForgeUnsupported):
    """The forge has no labels, and the request sent one.

    A code of its own, not `FORGE_UNSUPPORTED`: a caller reads that code as
    "this host has no forge here", and the host is served. A label filter that
    the forge ignores would answer a different set of items, and a label write
    that it drops would look done, so the field is refused, not ignored.
    """

    def __init__(self, forge: str, field: str) -> None:
        WorkspaceError.__init__(
            self,
            f"{forge} has no labels, so `{field}` cannot be used here. "
            "`capabilities` says `labels: false`. Find your own proposals by "
            "their branch prefix and a marker in their body instead.",
            status=501,
            code="LABELS_UNSUPPORTED",
        )


class RepositoryNameDiffers(WorkspaceError):
    """The forge answers for a repository with another name than the one that the install has.

    Raised by an adapter that reads the repository before it lists the
    proposals of a branch. A class of its own, so that a caller that logs a
    failed forge call can pass this one refusal on.
    """

    def __init__(self) -> None:
        super().__init__(
            REPOSITORY_NAME_DIFFERS_TEXT,
            status=REPOSITORY_NAME_DIFFERS_STATUS,
            code=REPOSITORY_NAME_DIFFERS_CODE,
        )


class IdentityUnknown(WorkspaceError):
    """The forge must name the account its credential acts as, and cannot.

    Not `ForgeUnsupported`: the broker reads that as "this forge has nowhere to
    ask", which turns the ownership checks off. A forge that declares
    `identity_required` has an account behind its credential, so an unknown
    login is a fault to report, and the checks refuse, not skip. Its own code,
    so that no client retries it as a transient failure.
    """

    def __init__(self, forge: str) -> None:
        super().__init__(
            f"{forge} cannot say which account this install's credential acts "
            "as: its API has no current-user call for this token, or refused it, "
            "and no identity is configured for the forge. Every check that tells "
            "this install's own proposals and comments from another person's is "
            "refused until it can. Configure the forge's identity, or use a "
            "token that can read its own account.",
            status=502,
            code="FORGE_IDENTITY_UNKNOWN",
        )


class ProposalStateUnread(WorkspaceError):
    """A forge adapter cannot read a state of a proposal that an unattended write depends on.

    Raised by `Forge.branch_proposals` and `Forge.proposal_armed_states`: by
    the base class for a forge that builds neither, and by an adapter for an
    answer that it cannot read. Not `ForgeUnsupported`: the broker reads that
    as "this forge has nowhere to ask" and then compares nothing, and a state
    that is not read refuses the write. Its own code, apart from a forge call
    that failed, which keeps the forge's own status. The broker's rule answers
    it to the caller as its own refusal, `vcs_broker.ProposalStateRefused`.
    """

    def __init__(self, forge: str, what: str) -> None:
        super().__init__(
            f"{forge} cannot read {what}, so a write that depends on it is refused.",
            status=403,
            code=PROPOSAL_STATE_UNREAD_CODE,
        )


def listing(
    items: list[dict], limit: int, key: str, returned: int | None = None
) -> dict[str, Any]:
    """A page of results that says when it is a page rather than the answer.

    `returned` is how many the forge sent, which is not always how many come
    out. A forge whose issue endpoint also carries change proposals is filtered
    after the page is fetched, and a full page filtered down to three is still a
    page: judging `truncated` on what survived would tell the caller it has
    everything while the forge is holding more. It defaults to the length of
    `items`, which is right for every verb that filters nothing.
    """
    fetched = len(items) if returned is None else returned
    return {key: items, "count": len(items), "truncated": fetched >= limit}


def batch_query(payload: Mapping[str, Any]) -> dict[str, Any]:
    """What a batch listing asks of each repository, validated. No call is made.

    `shape` is one of `BATCH_SHAPES`. `rows` is how many rows each repository
    answers at most, 1 to `BATCH_ROWS_MAX`. `issues-updated` needs `since`, a
    time with its UTC offset, `issues-labelled` needs `label`, and
    `issues-unlabelled` needs `excludeLabels`, 1 to `BATCH_EXCLUDE_LABELS_MAX`
    label names; a field of another shape is refused, so a request cannot ask
    two shapes at once.
    """
    shape = payload.get("shape")
    if not isinstance(shape, str) or shape not in BATCH_SHAPES:
        raise WorkspaceError(f"shape must be one of {', '.join(BATCH_SHAPES)}")
    query: dict[str, Any] = {"shape": shape}
    rows = payload.get("rows")
    if shape == BATCH_HEAD_REVISION:
        if rows is not None:
            raise WorkspaceError(f"rows is not a field of the {shape} shape")
    else:
        if rows is None:
            rows = BATCH_ROWS_DEFAULT
        if isinstance(rows, bool) or not isinstance(rows, int) or not 1 <= rows <= BATCH_ROWS_MAX:
            raise WorkspaceError(f"rows must be a whole number from 1 to {BATCH_ROWS_MAX}")
        query["rows"] = rows
    since, label = payload.get("since"), payload.get("label")
    if shape == BATCH_ISSUES_UPDATED:
        query["since"] = _batch_since(since)
    elif since is not None:
        raise WorkspaceError(f"since is not a field of the {shape} shape")
    if shape == BATCH_ISSUES_LABELLED:
        if not isinstance(label, str):
            raise WorkspaceError("label must be one label name")
        query["label"] = validate_labels([label])[0]
    elif label is not None:
        raise WorkspaceError(f"label is not a field of the {shape} shape")
    excluded = payload.get(BATCH_EXCLUDE_LABELS_FIELD)
    if shape == BATCH_ISSUES_UNLABELLED:
        query[BATCH_EXCLUDE_LABELS_FIELD] = _batch_exclude_labels(excluded)
    elif excluded is not None:
        raise WorkspaceError(f"{BATCH_EXCLUDE_LABELS_FIELD} is not a field of the {shape} shape")
    return query


def _batch_exclude_labels(value: Any) -> list[str]:
    """The label names of `issues-unlabelled`, or a refusal for a list that is empty, too long or holds too long a name."""
    if not isinstance(value, list) or not value:
        raise WorkspaceError(f"{BATCH_EXCLUDE_LABELS_FIELD} must be a list of 1 to {BATCH_EXCLUDE_LABELS_MAX} label names")
    if len(value) > BATCH_EXCLUDE_LABELS_MAX:
        raise WorkspaceError(f"{BATCH_EXCLUDE_LABELS_FIELD} names more than {BATCH_EXCLUDE_LABELS_MAX} labels")
    labels = validate_labels(value)
    if any(len(label) > BATCH_LABEL_LENGTH_MAX for label in labels):
        raise WorkspaceError(f"a name in {BATCH_EXCLUDE_LABELS_FIELD} is longer than {BATCH_LABEL_LENGTH_MAX} characters")
    return labels


def batch_combined_only(payload: Mapping[str, Any]) -> bool:
    """Whether a batch listing asks for combined requests alone. No call is made.

    `combined` is absent or `BATCH_COMBINED_ONLY`; anything else is refused,
    so a misspelt value is not read as "ask every forge".
    """
    asked = payload.get(BATCH_COMBINED)
    if asked is None:
        return False
    if asked != BATCH_COMBINED_ONLY or not isinstance(asked, str):
        raise WorkspaceError(f"{BATCH_COMBINED} must be `{BATCH_COMBINED_ONLY}` when it is given")
    return True


def batch_missing(refused: WorkspaceError) -> bool:
    """Whether a forge's refusal of one repository's call is the `missing` answer."""
    return refused.fields.get("code") in BATCH_MISSING_CODES


def _batch_since(value: Any) -> str:
    """`since` as UTC to the second, or a refusal for anything that is not a time with an offset."""
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError("since must be a time with its UTC offset, such as 2026-01-31T12:00:00Z")
    text = value.strip()
    try:
        # `Z` is spelled out for an interpreter whose `fromisoformat` does not read it.
        moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except ValueError as error:
        raise WorkspaceError("since must be a time with its UTC offset, such as 2026-01-31T12:00:00Z") from error
    if moment.tzinfo is None:
        raise WorkspaceError("since must be a time with its UTC offset, such as 2026-01-31T12:00:00Z")
    return moment.astimezone(timezone.utc).strftime(BATCH_SINCE_FORMAT)


def commit_status_answer(
    revision: str, context: str, native_state: Any, states: Mapping[str, str], description: Any
) -> dict[str, Any]:
    """A `commit_status_get` answer for the forge's own `native_state`.

    `states` maps the forge's names onto the broker's three. A name it does
    not hold reads as `failure`: only a state known to be green is green.
    """
    return {
        "status": {
            "revision": revision,
            "state": states.get(str(native_state or ""), STATUS_FAILURE),
            "context": context,
            "description": str(description or ""),
        }
    }


def commit_status_unread(forge: str, revision: str) -> WorkspaceError:
    """The refusal when a commit carries more statuses than one read looks through."""
    return WorkspaceError(
        f"{forge}: {revision} carries more commit statuses than one read looks through",
        status=STATUS_UNREAD_HTTP,
        code=STATUS_UNREAD_CODE,
    )


def combined_status_rows(forge: str, revision: str, answer: Any) -> list[Any]:
    """The `statuses` list of one page of a combined status, as the forge sent it.

    The caller tells a full page from the last one by the length of this list,
    before it drops any row: a count taken after would end the read early and
    answer "none" for a status on a later page. No answer, or one that names no
    statuses, is an empty list. An answer that is no object, or whose statuses
    are no list, was not read, and is refused like a read past its bound.
    """
    if answer is None:
        return []
    rows = answer.get("statuses") if isinstance(answer, dict) else answer
    if rows is None:
        return []
    if not isinstance(answer, dict) or not isinstance(rows, list):
        raise WorkspaceError(
            f"{forge}: the commit statuses of {revision} did not come back as a list",
            status=STATUS_UNREAD_HTTP,
            code=STATUS_UNREAD_CODE,
        )
    return rows


def empty_repository(error: WorkspaceError) -> bool:
    """Whether a forge refused a commit listing because the repository has no commit.

    For a forge that answers the listing of an empty repository with 409 and
    "Git Repository is empty." instead of no row.
    """
    return error.status == 409 and "empty" in str(error.fields.get("detail") or "").casefold()


def newest_update_first(items: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """`items` ordered by their `updated` time, the latest first.

    For a forge whose listing cannot be asked in that order. A row whose time
    cannot be read goes last. The order within a page says nothing of rows the
    forge did not send.
    """

    def moment(item: Mapping[str, Any]) -> float:
        text = str(item.get("updated") or "").strip()
        try:
            read = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
        except ValueError:
            return float("-inf")
        return (read if read.tzinfo is not None else read.replace(tzinfo=timezone.utc)).timestamp()

    return sorted(items, key=moment, reverse=True)


def batch_answer(shape: str, items: Sequence[Mapping[str, Any]], rows: int, returned: int | None = None) -> dict[str, Any]:
    """One repository's rows for a listing shape, and whether they are all of them.

    `items` are the forge's rows in the neutral shape, most recently updated
    first; the broker cuts each to `BATCH_ROW_FIELDS`. `returned` is how many
    the forge sent before anything was dropped here, as in `listing`.
    `complete` is true when the forge sent fewer than `rows`: with exactly
    `rows` it may hold more.
    """
    fetched = len(items) if returned is None else returned
    return {BATCH_ROWS_KEY[shape]: [dict(item) for item in items[:rows]], "complete": fetched < rows}


class Forge:
    """The interface. See the module docstring for what is not on it."""

    # Which hostnames are this forge's. Also what the credential allowlist is
    # built from: a host with no entry is refused before a token is spent.
    name = "abstract"
    hosts: tuple[str, ...] = ()
    # What this forge calls a change proposal, for messages the caller reads.
    proposal_noun = "change proposal"
    # Which of the collaboration verbs this forge serves. A forge that serves
    # all of them says so; one with no issue tracker omits the six `issue-*`
    # verbs and gets a named refusal for free.
    verbs: tuple[str, ...] = ()
    # "cli" or "http". A declaration; the broker builds the thing. `cli` is the
    # second half of the same declaration and is meaningful only for the first:
    # the binary this forge's API is reached through. The broker reads it twice
    # -- once to construct the transport, once to derive which executables the
    # credentialed process is allowed to run at all -- so an install with no
    # CLI-backed forge grants no forge CLI.
    transport = "http"
    cli = ""
    # True for an adapter whose `proposal_list` reads the forge's listing from
    # its first page again for every page asked of it. A caller that walks
    # every page keeps the forge pages of one walk only for such an adapter.
    list_rereads_pages = False
    # Arguments the CLI is given on a raw read (`raw=`, a media type the body
    # comes back as text in, such as a diff), after the request's own. A CLI
    # that guards its output against terminal escape sequences needs to be
    # told that this side returns the text, never prints it.
    cli_raw_read_args: tuple[str, ...] = ()
    # The argument that makes the CLI print the answer's status line and
    # headers before the body, which is where the request quota is reported.
    # Empty for a CLI that has none: its calls then report no quota.
    cli_headers_args: tuple[str, ...] = ()
    # The API route the CLI's identity lookup asks on, when that route spends
    # a quota of its own (`quota_resource`); empty when it spends the main one.
    cli_whoami_route = ""
    scheme = "https"
    schemes: tuple[str, ...] = ("https",)
    accepts_port = False
    # The second half of an "http" declaration: the API root every path is
    # relative to, per instance because one package serves several hosts, and
    # the "current user" route with the field that names the login (None when
    # the forge has no such route). Both are read by the broker, which builds
    # the transport; nothing here makes a call.
    api_url = ""
    whoami_route: tuple[str, str] | None = None
    # A GraphQL endpoint on the forge's host that answers `viewer { login }`,
    # for a forge whose REST current-user route refuses its credential. Empty
    # means `whoami_route` is the route.
    whoami_graphql = ""
    # The GraphQL endpoint on the forge's host that `batch_list` asks, for a
    # forge that answers a batch listing with combined requests. Empty for a
    # forge that has none.
    graphql_url = ""
    # How many repositories one combined request of `batch_list` names, by
    # shape (`BATCH_SHAPES`), set under what the forge refuses at
    # `BATCH_ROWS_MAX` rows. A shape that is absent has no combined request
    # here, and the broker asks `batch_rows` of each repository in turn; a
    # shape of `BATCH_COMBINED_SHAPES` has no such call and is refused. A
    # forge whose credential is per repository declares none: one token must
    # be able to read every repository in a request.
    batch_sizes: Mapping[str, int] = {}
    # PEM CA certificates this forge's own host is trusted under, beside the
    # system bundle: a self-managed instance whose certificate a private CA
    # signed. Empty for every public forge. The broker reads it for both of
    # its clients, scoped to this forge's hosts.
    ca_file = ""
    # Where `ca_file` comes from, as the answer for a missing file names it:
    # "the Secret <name> or its key <key>". Empty when nothing says.
    ca_source = ""
    # The well-known host this forge answers for when an install has not
    # configured it, and what is missing then. The registry turns them into a
    # named gap -- "no credential is configured for <host>" -- rather than a
    # bare "not a forge this install serves", for a forge configured per host
    # that builds nothing until it is.
    default_hosts: tuple[str, ...] = ()
    unconfigured: tuple[str, ...] = ()
    # The few statuses whose shared guidance this forge disagrees with.
    error_overrides: Mapping[int, Override] = {}
    # What a clone or a push says when git over HTTPS refuses this forge's
    # credential, for a forge whose refusal means more than "the token is not
    # valid": a forge that answers 401 there for a repository the token
    # cannot see says so. Empty keeps the broker's generic git failure.
    git_refused = ""
    # Whether `proposal-acknowledge` does anything here. A capability rather
    # than an assumption: some forges have no reactions on pull-request
    # comments, and a caller that assumed one would either crash there or
    # silently skip it. Read back from `capabilities`.
    acknowledges = False
    # Whether proposals and issues carry labels here. A capability for the
    # same reason: a forge can have no labels at all, and label fields ride on
    # other verbs, so `verbs` cannot say it. A forge that declares none gets
    # every label field refused by name (`refuse_labels`), and its callers
    # find their own items by branch prefix and body marker. Off by default,
    # so a new forge that forgets it refuses a label instead of dropping one.
    labels = False
    # Whether the broker can record and read back SHA-bound commit statuses on
    # this forge. Broker-internal only: no caller route exposes commit-status
    # writes or reads.
    commit_statuses = False
    # Whether text anyone writes on this forge -- a comment, a description --
    # can set a label there (a `/label` quick action), whatever the broker
    # does to the text it posts itself. Where it
    # can, no label is the broker's alone, so the broker applies none it
    # reserves (`vcs_broker.VcsBroker.proposal_practice_label`).
    # `credential_proxy.unattended_write_forge_refusal` reads this attribute
    # of the adapter class of a forge; it does not read a value that one
    # object sets.
    text_sets_labels = False
    # The commands this forge runs from a line of a proposal's description or
    # of a comment on it, under the credential that posted the text, that can
    # mark the proposal ready or draft (a `/ready` or `/draft` quick action,
    # or one that rewrites a title whose prefix is the draft marker), without
    # the slash. The broker's draft mode refuses text that
    # carries one (`vcs_broker.refuse_draft_quick_actions`).
    draft_quick_actions: tuple[str, ...] = ()
    # Whether `makes_drafts` asks the instance, not answers a constant. The
    # broker's draft mode lets only an answer that was read lift a "cannot"
    # it learned from a proposal this forge opened ready for review.
    reads_draft_support = False
    # The routes that spend a separate, smaller search quota, which the
    # readings sweep paces (`vcs_readings.VCS_READINGS_SEARCH_CALLS_PER_MINUTE`).
    search_routes: frozenset[str] = frozenset()
    # The login this install's credential acts as, when the forge cannot ask:
    # a token whose API has no current-user call, or refuses the call. A
    # provider package sets it from its forge configuration. Empty means ask
    # the transport. `whoami` reads it.
    identity = ""
    # Whether an empty login is a fault here. False keeps "" as "cannot say",
    # which the broker reads as "do not compare". True says the credential
    # always belongs to an account, so "" raises `IdentityUnknown` and the
    # ownership checks refuse, not skip.
    identity_required = False
    #: Whether a proposal's `updated` timestamp advances on every activity
    #: (reviews, comments, pushes). False on forges whose pull-request listing
    #: carries no server-maintained activity timestamp (Azure DevOps), so
    #: `vcs_readings` re-reads open proposals' details rather than treating a
    #: matching `updated` value as unchanged.
    proposal_updated_tracks_activity = True
    # The paths at which this kind of forge reads a CODEOWNERS file, by the
    # forge's own documentation. Empty for a kind that the broker has no
    # paths for, which `vcs_broker.unattended_write_codeowners_refusal`
    # refuses. That rule reads this attribute of the class; it does not
    # read a value that one object sets.
    codeowners_paths: tuple[str, ...] = ()

    def __init__(self) -> None:
        self.credential: Credential = NoCredential()

    def makes_drafts(self, api: Callable, repo: str) -> bool | None:
        """Whether this forge can open a proposal as a draft; `None` when it cannot tell.

        Asked by the broker's draft mode before it opens a proposal. A forge
        whose every supported version makes drafts keeps this answer and
        spends no call; one that has to ask its instance sets
        `reads_draft_support`.
        """
        return True

    def reach(self, api: Callable) -> tuple[list[str], bool] | None:
        """The repositories this forge's credential can reach, and whether the
        list was cut short; None when the forge cannot say.

        Asked once, when the broker starts, so an install can see a token that
        reaches further than the repositories it manages. A token minted per
        repository reaches exactly what it was minted for, and its forge has
        nothing to report.
        """
        return None

    def whoami(self, api: Callable) -> str | None:
        """The login this credential acts as, by the forge's own lookup.

        None means "ask the transport", which reads `whoami_route` or
        `whoami_graphql`. The default answers the configured `identity`, and
        None when there is none. A forge whose token cannot call the
        current-user route overrides this: it asks its API in its own way
        (`api` is the transport's call, with the credential made current), or
        it answers the configured identity. "" says the forge asked and got no
        login; with `identity_required`, the broker refuses that.
        """
        return self.identity.strip() or None

    @staticmethod
    def quota_from_headers(headers: Mapping[str, Any]) -> QuotaReading | None:
        """The request quota one answer's headers (lower-case names) report.

        None when this forge reports none the code knows how to read, which
        is the default: a forge declares its own headers rather than having
        names guessed for it. Static, so the broker hands it to the HTTP
        transport it builds, as it hands `whoami_route`, and the transport
        keeps the latest reading (`HttpTransport.quota`).
        """
        return None

    # The seconds the limit `quota_from_headers` reports is counted over. The
    # broker's forge-call budget (`forge_budget`) spreads the limit evenly
    # through it. `quota_windows` names the quotas counted over another
    # length, by the resource name `quota_resource` gives them.
    quota_window_seconds = QUOTA_WINDOW_SECONDS
    quota_windows: Mapping[str, float] = {}
    # Every quota name `quota_resource` or an answer may give. A reading under
    # any other name is not kept.
    quota_resources: frozenset[str] = frozenset({QUOTA_RESOURCE_CORE})

    @staticmethod
    def quota_resource(path: str) -> str:
        """Which of the credential's quotas a call to `path` spends.

        `QUOTA_RESOURCE_CORE` is the one quota most forges have. A forge that
        counts some routes apart (a search, a GraphQL endpoint) names that
        quota, so the budget counts the call where the forge does.
        """
        return QUOTA_RESOURCE_CORE

    @classmethod
    def resource_quota_from_headers(cls, headers: Mapping[str, Any]) -> tuple[str, QuotaReading] | None:
        """`(resource, reading)` for the quota one answer's headers describe.

        The default is what `quota_from_headers` reads, under the one name. A
        forge whose answers say which quota they describe reads that name.
        """
        reading = cls.quota_from_headers(headers)
        return None if reading is None else (QUOTA_RESOURCE_CORE, reading)

    @staticmethod
    def quota_scope(path: str) -> str:
        """Which of the host's request quotas `path`'s credential spends.

        "" is one quota for the whole host, which is right for a forge with
        one static token. A forge whose credential is minted per owner
        names the owner, so a quota one owner drained pauses no other's
        reads (the readings sweep keys its pause on host and scope).
        """
        return ""

    def refuse_labels(self, verb: str, payload: Mapping[str, Any]) -> None:
        """Refuse a label field on a forge that has no labels. No call is made.

        The broker asks this before every collaboration verb, so a forge
        package never sees a label it cannot store. An empty field is no
        label, and passes. `label-ensure` is refused here too, under the same
        code, so the caller learns the reason and not only the verb.
        """
        if self.labels:
            return
        if verb == "label-ensure":
            raise LabelsUnsupported(self.name, verb)
        for field in LABEL_FIELDS:
            if payload.get(field):
                raise LabelsUnsupported(self.name, field)

    def read_credential(self, repo: str) -> Credential:
        """A credential that can only read `repo`, for one clone of it.

        What the broker presents when it clones a repository registered under
        `context_repos` -- to be read for declared intent, never written -- in
        place of `credential`, which on a forge with a write token is that
        token. A fresh object per call, because it is scoped to one clone and
        dies with it. The default is none: a forge that mints nothing
        read-only clones a context repository with no credential at all, which
        is what every forge did before this existed.
        """
        return NoCredential()

    # -- registration -------------------------------------------------------

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> Iterable["Forge"]:
        """Every instance of this forge that `config` describes.

        Zero, one, or several. The registry calls this on each registered class
        and concatenates the results, so a forge that is not configured
        contributes nothing without the registry knowing it exists.
        """
        raise NotImplementedError

    # -- identity -----------------------------------------------------------

    def parse(self, url: str) -> str:
        """The repository this URL names, in whatever form `clone_url` wants.

        Also the only validator of that repository's shape. Everything
        downstream -- the clone URL, every API path -- is composed from what
        this returns, so a `parse` that accepts a segment containing a slash or
        a leading dash has handed the caller a say in an argv.
        """
        raise NotImplementedError

    def clone_url(self, repo: str) -> str:
        """The URL to clone, composed from validated segments.

        Never the caller's URL. The caller's URL decided *which forge*; it does
        not get to decide the host a credential is presented to.
        """
        raise NotImplementedError

    def file_url(self, repo: str) -> str | None:
        """The web address of a file in `repo`, with `{ref}` and `{path}` to fill.

        Composed from the validated repository and this forge's own host, as
        `clone_url` is, so it needs no credential and no network. The caller
        percent-encodes `{ref}` and `{path}` and keeps their `/` separators
        (`quote(value, safe="/")`): a branch name may hold `#` or `%`, which
        would break the link. A link that must outlive the branch uses a
        commit SHA as `{ref}`. None when the forge has no such page.
        """
        return None

    def capabilities(self, repo: str) -> dict[str, Any]:
        """What this install can do here, before anything is spent.

        No credential, no network. A caller that discovers the gap by failing
        halfway through a publish has already written the revision it cannot
        deliver.

        `fileUrl` is the web address of a file, from `file_url`. It is in the
        answer only when the forge gives one, so that a link in an issue or a
        proposal opens the file on this forge, not a path relative to the page.

        `labels` says whether label fields work here. Without it a caller
        finds its own proposals by branch prefix and body marker.
        """
        answer = {
            "forge": self.name,
            "repo": repo,
            "proposalNoun": self.proposal_noun,
            # `branch-delete` is served for every forge but decided by
            # `proposal-list`: without it whether a branch is spent cannot be
            # read, and the broker refuses the delete. Advertising it would
            # send a caller to a refusal it could have seen here.
            "verbs": sorted(
                {*BROKER_VERBS, *self.verbs}
                - LIBRARY_VERBS
                - (set() if "proposal-list" in self.verbs else {"branch-delete"})
            ),
            "acknowledge": self.acknowledges,
            "labels": self.labels,
            "missing": [],
        }
        url = self.file_url(repo)
        if url:
            answer["fileUrl"] = url
        return answer

    def can_write(
        self, api: Callable, repo: str, login: str, bot: bool = False
    ) -> bool | None:
        """Whether `login` may write to `repo`: True, False, or None for unknown.

        The normalised answer to a question every forge spells differently and
        the agent-side policy asks of every comment author. `None` is not
        `False`: a forge that could not find out -- a proxy fault, a timeout --
        must not be read as a refusal, because the caller that asks this writes
        a permanent refusal marker on a `False`. A forge that cannot answer at
        all leaves this alone and callers treat every login as unknown.

        `bot` says the login is an automation's, as this forge reported it on
        the comment the caller is asking about. The translation strips whatever
        marks an automation's login apart from a person's, so the caller cannot
        put it back; a forge whose App accounts are a different principal from
        a same-named user re-applies its own spelling here. A forge with no
        such distinction ignores it.
        """
        return None

    # -- the collaboration verbs----------------------------------------------
    #
    # Each takes the transport's `api` callable, the parsed repository, and the
    # caller's payload; each returns the normalised shape for its concept.
    #
    # A forge that does not serve one leaves it off `verbs` and does not
    # implement it. What it inherits is a refusal naming the verb, not a
    # `NotImplementedError`: an agent that asked for something this install
    # cannot do should get an answer it can report and route around, and a
    # traceback in the credentialed process is not one. The refusal is here
    # rather than in a check the broker runs first so that a forge which can
    # say something more specific -- what exactly is missing, and why -- says
    # it instead, without the broker having to ask.

    def _unsupported(self, verb: str) -> dict[str, Any]:
        raise ForgeUnsupported(
            f"{self.name} does not serve `{verb}` in this install. "
            "`capabilities` lists what it does serve."
        )

    def proposal_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-create")

    def proposal_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-list")

    def proposal_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-view")

    def proposal_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-comment")

    def issue_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-create")

    def issue_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-list")

    def issue_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-view")

    def issue_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-comment")

    def proposal_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-update")

    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-close")

    def proposal_commits(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-commits")

    def proposal_acknowledge(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("proposal-acknowledge")

    # -- the readings sweep's calls -------------------------------------------
    #
    # Not verbs: no route serves them and no forge lists them in `verbs`. The
    # broker's own sweep calls them through a binding's `api`, to count the
    # install's proposals by outcome and who touched them. A forge that
    # cannot answer one inherits the same named refusal, and the sweep reads
    # it as "no reading from this forge".

    def proposal_list_by_author(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """A page of the proposals `payload["author"]` opened, newest activity first.

        Filtered by the forge, never here. Each item is `number`, `state`,
        `author`, `authorBot`, `created`, `updated` and `closed`; beside
        `count` and `truncated` is `total`, the forge's own count for the
        query, or None when it gives none. A page the forge itself says is
        incomplete also carries `incomplete: True`, and is `truncated`.
        """
        return self._unsupported("proposal-list-by-author")

    # -- the batch listing's calls ----------------------------------------------
    #
    # Not verbs either: the broker's `batch-list` calls them, after every
    # repository named passed the declared-set check. `query` is what
    # `batch_query` returned, with `author` (the install's login) added for
    # `proposals-open`.

    def batch_rows(self, api: Callable, repo: str, query: Mapping[str, Any]) -> dict[str, Any]:
        """One repository's answer to a batch listing, in one call.

        For a listing shape, `batch_answer`'s result: the rows, most recently
        updated first, and `complete`. A `proposals-open` row carries `author`,
        and the broker keeps the rows whose author is the install. For
        `head-revision`, `{"revision": <commit id>}`, the head of the default
        branch. A refusal is raised as the forge gave it; the broker answers
        `missing` for the ones `batch_missing` names. A shape in
        `BATCH_COMBINED_SHAPES` has no such call and is refused by name.
        """
        return self._unsupported(f"{BATCH_VERB} {query.get('shape')}")

    def batch_list(self, graphql: Callable, repos: Sequence[str], query: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """The same answer for each of `repos`, from one combined request.

        Called only for a shape in `batch_sizes`, with at most that many
        repositories. `graphql(query, variables)` is the transport's call to
        `graphql_url`. The result is keyed by the names in `repos`, and holds
        every one of them and nothing else. A repository the forge has no
        answer for (gone, or one the credential cannot read) is
        `{BATCH_MISSING: True}`; the others still answer.
        """
        return self._unsupported(f"{BATCH_VERB} {query.get('shape')}")

    def proposal_tally(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """How many proposals `payload["author"]` has open, merged and closed.

        None for a count the forge cannot split out. A forge whose counts are
        separate queries also answers `TALLY_TOTAL`, its one count of every
        state together, and derives `open` from it: the states are not one
        snapshot, and the sum is what the sweep publishes.
        """
        return self._unsupported("proposal-tally")

    def proposal_reviews(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """A proposal's reviews, a bodiless approval included."""
        return self._unsupported("proposal-reviews")

    def proposal_closer(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Who closed a proposal: `actor`, "" when the forge does not say, and `bot`."""
        return self._unsupported("proposal-closer")

    def issue_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-update")

    def issue_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("issue-close")

    def label_ensure(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        return self._unsupported("label-ensure")

    def commit_status_set(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Record a broker-owned commit status on `payload["revision"]`."""
        return self._unsupported("commit-status-set")

    def commit_status_get(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """The newest status of `payload["context"]` on `payload["revision"]`.

        `{"status": {revision, state, context, description}}` with the state
        as `commit_status_set` takes it, or `{"status": None}` when the commit
        carries none of that context. Raises when the read is incomplete.
        """
        return self._unsupported("commit-status-get")

    def branch_protection(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Read branch protection, rulesets, and repository auto-merge setting for `payload["branch"]`."""
        return self._unsupported("branch-protection")

    # -- the reads of the proposal rule of an unattended write -------------------
    #
    # Not verbs, and no reading of the sweep: no route serves them and no
    # forge lists them in `verbs`. The broker's rule for an unattended
    # `publish` or `proposal-update` asks them
    # (docs/designs/unattended-write-permit.md, row 8). Each one raises
    # `ProposalStateUnread` for a thing that it cannot read and never answers a
    # default: an answer of the forge that has another form than the expected
    # one is "not read". A forge that builds neither inherits the refusal, and
    # so does a stub. An adapter that reads the repository before the list of
    # a branch keeps the errors of that read: `RepositoryNameDiffers`, and the
    # error of a forge call that did not answer.

    def branch_proposals(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """The proposals of `repo` whose head is `payload["branch"]`.

        `proposals`: each open one, and each closed one that is not merged, as
        `number` and `state` ("open" or "closed"). An empty list says that the
        branch has none. It raises for an answer that is no list, for a row
        whose head or whose merged state is not read, and for a list that is
        full or cut. An adapter that reads the repository before the list
        raises `RepositoryNameDiffers` when the forge answers for another
        name.
        """
        raise ProposalStateUnread(self.name, "the proposals of a branch")

    def proposal_armed_states(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Four states of proposal `payload["number"]`, each read from the forge.

        The answer has all four keys. `labels`: the names of its labels, as a
        list. `approvingReview`: a review of the full list is submitted,
        approves and is not dismissed; an approval of an older head counts.
        `autoMerge`: the forge's own auto-merge. `mergeQueue`: the forge's
        merge queue. Each of the three is exactly True or False.

        It raises for each of the four that it cannot read. A part of an
        answer is no answer: a list of reviews that is cut raises, and so do
        labels that are absent or that are no list of names. A state whose
        read the adapter does not build raises too, also when its forge has no
        such feature: no state is a constant.
        """
        raise ProposalStateUnread(self.name, "the states of a proposal")


class StubForge(Forge):
    """A host this install recognises and cannot yet serve.

    Present rather than absent on purpose. A caller asking about a host with no
    configured credential gets the gap named -- which is an answer it can
    report and act on -- where falling through to some other forge would answer
    the question with "that is not a valid repository for a forge you did not
    ask about", which is not.

    It still parses. Naming the repository back in the refusal is what tells a
    caller its URL was understood and the install is what is missing.
    """

    def __init__(
        self,
        name: str,
        hosts: tuple[str, ...],
        proposal_noun: str,
        missing: Iterable[str],
        segments: int = 2,
    ) -> None:
        super().__init__()
        self.name = name
        self.hosts = hosts
        self.proposal_noun = proposal_noun
        self.missing = list(missing)
        self._segments = segments

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> Iterable["Forge"]:
        # Stubs are constructed by the registry from what is *not* configured,
        # never discovered from configuration.
        return ()

    def parse(self, url: str) -> str:
        try:
            parts = repo_segments(url, self.hosts)
        except repo_ref.RepoRefError as error:
            raise WorkspaceError(
                f"{url!r} is not a {self.name} repository"
            ) from error
        if len(parts) < self._segments:
            raise WorkspaceError(f"{url!r} is not a {self.name} repository")
        return "/".join(parts)

    def clone_url(self, repo: str) -> str:
        raise ForgeUnsupported(f"{self.name}: {self.missing[0]}")

    def capabilities(self, repo: str) -> dict[str, Any]:
        return {
            "forge": self.name,
            "repo": repo,
            "proposalNoun": self.proposal_noun,
            "verbs": [],
            "acknowledge": False,
            "labels": False,
            "missing": list(self.missing),
        }

    def refuse_labels(self, verb: str, payload: Mapping[str, Any]) -> None:
        # A stub refuses every verb with what this install is missing. Saying
        # "no labels" first would name a gap the forge does not have, and hide
        # the one this install does.
        return None

    def _refuse(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ForgeUnsupported(f"{self.name}: {self.missing[-1]}")

    proposal_create = proposal_list = proposal_view = proposal_comment = _refuse
    proposal_update = proposal_close = proposal_commits = proposal_acknowledge = _refuse
    issue_create = issue_list = issue_view = issue_comment = _refuse
    issue_update = issue_close = label_ensure = commit_status_set = commit_status_get = _refuse
    proposal_list_by_author = proposal_tally = proposal_reviews = proposal_closer = _refuse
    batch_rows = batch_list = _refuse
