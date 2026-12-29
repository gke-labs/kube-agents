#!/usr/bin/env python3
"""The readings sweep: the install's own proposals, read from the forge on a timer.

One responsibility: every interval, read each managed repository's proposals
that the install authored, and the events other accounts made on them, and hand
two readings to the metrics object. The outcomes reading is the count of those
proposals by state (step 1, the listing). The details reading is who closed the
closed ones, the touches on all of them by kind and actor, how many human
touches each terminal proposal carried, and how many old open proposals nobody
has touched (step 2, per-proposal reads behind a cache and an hourly budget,
which stop while the forge reports the credential's quota nearly spent).

The same attempts say whether each forge answers. Every sweep hands the
metrics object one `ForgeHealth` a provider: its managed repositories by
connection state (`CONNECTION_STATES`), so an operator can see which forge an
install uses and whether its credential still works before any request is made.
The provider is the only thing that names a forge there: a host is text from
configuration, or from a managed key no forge serves, and the broker's metrics
carry closed vocabularies only.

Each reading is all or nothing over the repositories that require it: a
repository that fails a step withholds the reading that step feeds, and the
metrics object keeps the previous one. Nothing here serves a request, and no
answer the broker gives depends on what this keeps.

With the broker's shared listing of open proposals on (`proposal_listing`),
step 1 does not list every repository every sweep. It lists one that it has
not listed since the broker started, one the shared listing gives no signal
for, one whose shared listing changed since step 1 last listed it
(`ProposalListing.signal`), and one it listed more than
`VCS_READINGS_BACKSTOP_SECONDS` ago. Any other repository's kept listing is
its reading for the sweep. A repository step 1 does not list in a sweep takes its
connection state from the shared listing's last refresh of it when that is
newer than the sweep's own last attempt (`ProposalListing.connection`). With
the shared listing off, every repository is listed every sweep.

With the shared listing on, the forge calls for a repository are jobs of the
forge-call budget (`forge_budget`) once the sweep has read it whole since the
broker started: step 1 listed it with a signal of the shared listing to
compare the next one to, and step 2 read every proposal. Step 1's listing and
tally are then `readings-listing`, priority 2, the priority of the shared
listing's refresh that showed the change; step 2's calls are `readings-sweep`,
priority 4. Until then, and for every repository with the shared listing
off, the calls name no job, as they did before the budget: a pass over every
repository is what the sweep does after a start and without the listing, and
priority 4's share does not carry it. A call the budget holds is not the
forge's refusal. A held step-1 call the budget says may go within
`VCS_READINGS_HOLD_WAIT_SECONDS` is waited for and asked again, for at most
`VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS` of waiting a sweep. Any other held call
leaves the connection state as it was, records `REASON_HELD`, and ends the
sweep's named calls of that step on that quota: a held per-proposal read does
not stop a later repository's listing, nor a held listing a per-proposal read.
The next sweep starts at the repository the hold stopped. A repository due by its age alone, whose kept listing the
shared listing still confirms, gives that listing when its listing is held,
and its kept counts when the tally after a listing past the walk bound is
held: neither records `REASON_HELD`, and the next sweep lists it again.
`docs/designs/proposal-outcome-readings.md` sections 4 and 5 and
`docs/designs/repository-scale.md` sections 5 and 6.4 are the design.
"""

from __future__ import annotations

import bisect
import contextlib
import datetime
import logging
import math
import os
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping

import forge_budget
from providers import ForgeUnsupported, IdentityUnknown, MAX_PAGE_SIZE, WorkspaceError
from providers.validate import MAX_CONVERSATION_SIZE
from vcs_broker import _login_key

LOGGER = logging.getLogger("credential-proxy.vcs-readings")

# A managed key is `provider:host/path` (`credential_proxy._repository_key`).
# The registry resolves the `host/path` part; the provider names the forge
# the entry was registered as, and no other forge serves it.
MANAGED_KEY_SEPARATOR = ":"

# The sweep's timing and bounds (design section 5).
VCS_READINGS_TTL_SECONDS = 240
# Read by the metrics object: past this age a reading's series are omitted.
VCS_READINGS_STALE_SECONDS = 3600
# The listing walk's bound in pages, for a forge that serves full pages; on
# GitHub it is also the search API's ceiling of a thousand results.
VCS_READINGS_MAX_PAGES = 10
# The walk's bound in proposals, for a server that clamps the page size (Gitea's
# `MAX_RESPONSE_ITEMS`), where a page bound would mean fewer proposals.
VCS_READINGS_MAX_PROPOSALS_GITEA = 1000
# Pages past the proposal bound's own page count a clamped walk may take, read
# at the smallest page seen: room for a repeat or two from a listing that
# shifted mid-walk, and a hard ceiling for a server that never reaches its total.
VCS_READINGS_CLAMPED_PAGE_SLACK = 2
# Step 2's forge calls per hour: a fifth of an installation token's quota,
# spread evenly over the sweeps in the hour.
VCS_READINGS_DETAIL_CALLS_PER_HOUR = 1000
# Step 2 also stops while the forge reports the credential's quota at or under
# a floor, until the quota resets (#4615). The hourly budget is per install,
# and installs that share one App installation each spend theirs against the
# one quota (#4611); the agents' own forge calls draw on that quota too, so the
# sweep leaves them the floor: a tenth of the forge's limit, never under three
# hundred calls, and three hundred where the forge reports no limit. The floor
# never takes more than half a reported limit, so a forge configured with a
# small quota still leaves step 2 some of it. Where the forge reports no quota
# at all, the hourly budget is the only bound, as before.
VCS_READINGS_QUOTA_FLOOR = 300
VCS_READINGS_QUOTA_FLOOR_DIVISOR = 10  # the floor is limit // this, at least VCS_READINGS_QUOTA_FLOOR
VCS_READINGS_QUOTA_FLOOR_CAP_DIVISOR = 2  # and at most limit // this
# The longest a quota stays paused, whatever reset the forge reported: both
# forges' windows are at most an hour, so a later reset is a unit or clock
# error, and an hour bounds what it costs.
VCS_READINGS_MAX_PAUSE_SECONDS = 3600
VCS_READINGS_IGNORED_AFTER_SECONDS = 14 * 24 * 3600
# With the shared listing on, step 1 lists a repository again once its last
# listing is this old, whatever the shared listing says: a comment on a
# proposal already merged or closed moves nothing in the open set.
VCS_READINGS_BACKSTOP_SECONDS = 24 * 3600
# The oldest shared listing that confirms a repository's kept listing: the
# age past which a reading's own series are omitted.
VCS_READINGS_LISTING_MAX_AGE_SECONDS = VCS_READINGS_STALE_SECONDS
# A named step-1 call the budget holds is waited for and asked again when the
# budget says it may go within this long: the budget spreads a quota's calls
# evenly to its reset, so most holds of a listing end in seconds. A longer
# hold ends the sweep's listings on that quota, as a held step-2 call does.
VCS_READINGS_HOLD_WAIT_SECONDS = 30
# The shortest such wait: the budget gives the time in whole seconds, which
# may already have passed when the sweep reads it.
VCS_READINGS_HOLD_WAIT_FLOOR_SECONDS = 1
# The most one sweep waits for held step-1 calls in all, a third of the age
# past which a reading's series are omitted. It bounds what the waits add to a
# sweep; past it a held listing ends the listings on its quota.
VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS = VCS_READINGS_STALE_SECONDS // 3
# The per-proposal gauge's cumulative `le` edges.
VCS_READINGS_BUCKETS = (0.0, 1.0, 2.0, 3.0, 5.0, 8.0, 13.0, 21.0, math.inf)
# The most commits any forge serves for one proposal; the forges cap there too.
# For a forge class that declares no `COMMIT_CAP` of its own; GitHub, GitLab
# and Gitea each declare theirs, and the sweep reads the bound forge's.
COMMIT_CAP_FALLBACK = 250
SECONDS_PER_HOUR = 3600
SECONDS_PER_MINUTE = 60
# GitHub serves thirty searches a minute; the sweep keeps under that, so a
# large install stretches the sweep rather than having its tail rate-limited.
VCS_READINGS_SEARCH_CALLS_PER_MINUTE = 25
# How many more times a listing that came back short of the forge's total is
# walked before the repository's outcomes reading is withheld.
VCS_READINGS_SHORT_LISTING_RETRIES = 1
METHOD_GET = "GET"

# The series the metrics object renders from these readings.
VCS_PROPOSALS_METRIC = "kubeagents_vcs_proposals"
VCS_PROPOSALS_CLOSED_BY_METRIC = "kubeagents_vcs_proposals_closed_by"
VCS_PROPOSAL_TOUCHES_METRIC = "kubeagents_vcs_proposal_touches"
VCS_PROPOSAL_TOUCHES_PER_PROPOSAL_METRIC = "kubeagents_vcs_proposal_touches_per_proposal"
VCS_PROPOSALS_IGNORED_METRIC = "kubeagents_vcs_proposals_ignored"
VCS_STOCKOUT_PROPOSALS_METRIC = "kubeagents_vcs_stockout_proposals"
VCS_READINGS_AGE_METRIC = "kubeagents_vcs_readings_age_seconds"
VCS_READINGS_FAILURES_METRIC = "kubeagents_vcs_readings_failures_total"
# The forge health the same sweep reports: whether each forge the managed
# repositories live on answered, how many repositories it holds in each
# connection state, and how old that answer is.
VCS_FORGE_CONNECTED_METRIC = "kubeagents_vcs_forge_connected"
VCS_FORGE_REPOSITORIES_METRIC = "kubeagents_vcs_forge_repositories"
VCS_FORGE_CHECKED_AGE_METRIC = "kubeagents_vcs_forge_checked_age_seconds"

# The closed label vocabularies.
STATE_OPEN = "open"
STATE_MERGED = "merged"
STATE_CLOSED = "closed"
STATES = (STATE_OPEN, STATE_MERGED, STATE_CLOSED)
OUTCOMES = (STATE_MERGED, STATE_CLOSED)
ACTOR_INSTALL = "install"
ACTOR_HUMAN = "human"
ACTOR_BOT = "bot"
CLOSERS = (ACTOR_INSTALL, ACTOR_HUMAN, ACTOR_BOT)
KIND_REVIEW_APPROVED = "review_approved"
KIND_REVIEW_CHANGES_REQUESTED = "review_changes_requested"
KIND_REVIEW_COMMENTED = "review_commented"
KIND_REVIEW_COMMENT = "review_comment"
KIND_COMMENT = "comment"
KIND_COMMIT = "commit"
KIND_AGENT_ADDRESS = "agent_address"
READING_OUTCOMES = "outcomes"
READING_DETAILS = "details"
REASON_FORGE = "forge"
REASON_IDENTITY = "identity"
REASON_TRUNCATED = "truncated"
REASON_DETAIL_TRUNCATED = "detail_truncated"
REASON_RATE_LIMITED = "rate_limited"
REASON_WARMING = "warming"
# Step 2 left proposals unread because the forge's quota is at the floor.
REASON_QUOTA_FLOOR = "quota_floor"
# The forge-call budget held a call of the sweep's; the forge was not asked.
REASON_HELD = "held"
# The sweep's two steps, as a hold is recorded against one: step 1's listing
# and tally (the budget's job `readings-listing`) and step 2's per-proposal
# reads (`readings-sweep`). The words are the ones the hold's log line uses.
STEP_LISTING = "listing"
STEP_DETAILS = "per-proposal"
# How many proposals a quota keeps waiting for an unnamed read after a hold cut
# theirs (`ReadingsSweep._cut`): the one cut first, which is read next, and the
# latest cut since. A sweep cuts at most one read a quota and reads one unnamed,
# so two keep a cut made in the sweep that reads the first.
CUT_KEPT_MOST = 2

# A provider review state to its touch kind. `dismissed` has no kind: the
# vocabulary is closed, and a dismissed review is no longer the reviewer's say.
REVIEW_KINDS = {
    "approved": KIND_REVIEW_APPROVED,
    "changes_requested": KIND_REVIEW_CHANGES_REQUESTED,
    "commented": KIND_REVIEW_COMMENTED,
}
# A conversation item's `kind` to its touch kind. `review` items are left out:
# reviews are read from `proposal_reviews`, and one with a body would count twice.
COMMENT_KIND_ISSUE = "issue"
COMMENT_KINDS = {COMMENT_KIND_ISSUE: KIND_COMMENT, KIND_REVIEW_COMMENT: KIND_REVIEW_COMMENT}
EVENT_REVIEW = "review"
EVENT_COMMENT = "comment"
EVENT_COMMIT = "commit"
# The form the `pr_comments` sweep accepts as a person steering the agent.
AGENT_ADDRESS_PREFIX = "/agent"
# Fixed source-branch prefix cut by the stockout investigator skill.
STOCKOUT_BRANCH_PREFIX = "platform-agent/remediate-stockout-"
# Neutral proposal dict fields read from `proposal_view` for branch classification.
PROPOSAL_VIEW_PROPOSAL_FIELD = "proposal"
PROPOSAL_SOURCE_FIELD = "source"

# The install's git author addresses, none of which a forge links to an
# account, so its commits are told by email (design section 4).
INSTALL_COMMIT_EMAILS = ("platform-agent@kube-agents.invalid", "kube-agents@users.noreply.invalid")
INSTALL_COMMIT_EMAIL_ENVS = ("CREDENTIAL_PROXY_GIT_AUTHOR_EMAIL", "KUBE_AGENTS_VCS_AUTHOR_EMAIL")
WORKSPACE_NOREPLY_EMAIL = "platform-agent@users.noreply.{host}"
APP_NOREPLY_EMAIL = "{app_id}+{slug}[bot]@users.noreply.github.com"
GITHUB_APP_ID_ENV = "GITHUB_APP_ID"
# How a managed repository's last attempt left its connection to the forge.
# `ok` is a forge that answered the listing with a credential it accepted,
# whatever the reading then lacked (a truncated walk, a cold cache, a spent
# quota floor are not connection faults).
CONNECTION_OK = "ok"
# The forge refused the credential, or no credential could be had for the
# repository (a failed mint, a missing token file).
CONNECTION_UNAUTHORIZED = "unauthorized"
# The forge has no such repository for this credential. A repository a GitHub
# App cannot see fails earlier, at the mint, and is CONNECTION_UNAUTHORIZED.
CONNECTION_NOT_FOUND = "not_found"
# The forge did not answer: a network or TLS fault, a timeout, a 5xx.
CONNECTION_UNREACHABLE = "unreachable"
CONNECTION_RATE_LIMITED = "rate_limited"
# The credential cannot say which account it is, so the sweep reads nothing.
CONNECTION_IDENTITY = "identity"
CONNECTION_OTHER = "other"
# In the order a forge's worst repository is named: the first present wins.
CONNECTION_STATES = (
    CONNECTION_UNAUTHORIZED,
    CONNECTION_NOT_FOUND,
    CONNECTION_UNREACHABLE,
    CONNECTION_IDENTITY,
    CONNECTION_RATE_LIMITED,
    CONNECTION_OTHER,
    CONNECTION_OK,
)
# The broker's refusal codes (`WorkspaceError.fields["code"]`) by the
# connection state each stands for.
UNAUTHORIZED_CODES = frozenset({"FORGE_UNAUTHENTICATED", "FORGE_FORBIDDEN", "FORGE_CREDENTIAL_UNAVAILABLE"})
NOT_FOUND_CODES = frozenset({"FORGE_NOT_FOUND"})
UNREACHABLE_CODES = frozenset({"FORGE_UNAVAILABLE", "FORGE_CALL_FAILED", "FORGE_TLS_UNTRUSTED", "UPSTREAM_TIMEOUT"})
# The provider of a managed key that names none.
PROVIDER_UNKNOWN = "other"
# An App installation's login carries this marking, and the forge's author
# filter names the App as `app/<slug>`.
AUTOMATION_SUFFIX = "[bot]"
APP_AUTHOR = "app/{slug}"
# The field of the current-user answer that holds the account's numeric id,
# which a forge that filters by poster id needs.
USER_ID_FIELD = "id"
RATE_LIMITED_CODE = "FORGE_RATE_LIMITED"
THREAD_NAME = "vcs-readings"
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"
# How `mark_time` writes an update time: UTC, to the second.
MARK_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Touch:
    """One kind of event by one class of actor; frozen so it keys a Counter."""

    kind: str
    actor: str


@dataclass
class ProposalRecord:
    """What step 2 read of one proposal, cached until its `updated` moves."""

    number: int
    state: str
    updated: str
    created: str
    touches: Counter = field(default_factory=Counter)
    closer: str = ""  # "install" | "human" | "bot" | ""
    stockout: bool = False


@dataclass
class OutcomesReading:
    open: int
    merged: int
    closed: int
    taken_at: float


@dataclass
class DetailsReading:
    closed_by: dict[str, int]
    touches: dict[Touch, int]
    # Outcome, then `le` edge, cumulative, `inf` last.
    buckets: dict[str, dict[float, int]]
    ignored: int
    taken_at: float
    stockout_proposals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(STATES, 0))


def is_stockout_branch(branch: str) -> bool:
    """Whether a proposal's source branch was cut by the stockout investigator."""
    return isinstance(branch, str) and branch.startswith(STOCKOUT_BRANCH_PREFIX)


def install_commit_emails(host: str, app_login: str, app_id: str | None) -> frozenset[str]:
    """Every git author address the install's own commits carry, casefolded."""
    emails = set(INSTALL_COMMIT_EMAILS)
    for name in INSTALL_COMMIT_EMAIL_ENVS:
        value = os.environ.get(name, "").strip()
        if value:
            emails.add(value)
    if host:
        emails.add(WORKSPACE_NOREPLY_EMAIL.format(host=host))
    slug = _login_key(app_login)
    if app_id and slug:
        emails.add(APP_NOREPLY_EMAIL.format(app_id=app_id, slug=slug))
    return frozenset(email.casefold() for email in emails)


def commit_is_ours(
    commit: Mapping[str, Any],
    install_login: str = "",
    install_emails: frozenset[str] | None = None,
    *,
    host: str = "",
) -> bool:
    """True when ``commit`` carries the install's login or one of its git author emails."""
    author = str(commit.get("author") or "").strip()
    install = _login_key(install_login)
    if author and install and _login_key(author) == install:
        return True
    email = str(commit.get("email") or "").strip().casefold()
    if not email:
        return False
    if install_emails is None:
        app_id = os.environ.get(GITHUB_APP_ID_ENV, "").strip() or None
        install_emails = install_commit_emails(host, install_login, app_id)
    return email in install_emails


def classify_touch(event: dict, install_login: str, install_emails: frozenset[str]) -> Touch | None:
    """The touch one event is, or None for the install's own or an uncounted one.

    The install's own is a login match (`_login_key`), or, for a commit, a git
    author email among `install_emails`, since a forge links none of the
    install's addresses to its account.
    """
    author = str(event.get("author") or "")
    install = _login_key(install_login)
    if author and install and _login_key(author) == install:
        return None
    kind = None
    kind_of_event = event.get("type")
    if kind_of_event == EVENT_REVIEW:
        kind = REVIEW_KINDS.get(event.get("state"))
    elif kind_of_event == EVENT_COMMENT:
        kind = COMMENT_KINDS.get(event.get("kind"))
        body = str(event.get("body") or "").lstrip()
        if kind == KIND_COMMENT and body.startswith(AGENT_ADDRESS_PREFIX):
            kind = KIND_AGENT_ADDRESS
    elif kind_of_event == EVENT_COMMIT:
        if str(event.get("email") or "").strip().casefold() in install_emails:
            return None
        kind = KIND_COMMIT
    if kind is None:
        return None
    return Touch(kind, ACTOR_BOT if event.get("bot") else ACTOR_HUMAN)


def bucket_counts(touch_totals: list[int], edges: Iterable[float] = VCS_READINGS_BUCKETS) -> dict[float, int]:
    """Cumulative counts: for each edge, how many totals are at most it."""
    return {edge: sum(1 for total in touch_totals if total <= edge) for edge in edges}


def _human_touches(record: ProposalRecord) -> int:
    return sum(count for touch, count in record.touches.items() if touch.actor == ACTOR_HUMAN)


def _epoch(stamp: str) -> float | None:
    """An ISO-8601 timestamp as seconds since the epoch, or None."""
    if not stamp:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(stamp.replace(UTC_SUFFIX, UTC_OFFSET))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def mark_time(stamp: str) -> str:
    """An update time as the shared listing's signal and step 1's listing compare it.

    The instant in UTC, cut to the whole second: one forge can write one
    update time to the millisecond in a listing and to the second in a
    combined request, and with another offset. A text that is no ISO-8601
    instant stays as it is.
    """
    instant = _epoch(stamp)
    if instant is None:
        return stamp
    return time.strftime(MARK_TIME_FORMAT, time.gmtime(math.floor(instant)))


def quota_floor(limit: int | None) -> int:
    """The remaining quota at or under which step 2 stops, for a forge's `limit`."""
    if limit is None:
        return VCS_READINGS_QUOTA_FLOOR
    floor = max(VCS_READINGS_QUOTA_FLOOR, limit // VCS_READINGS_QUOTA_FLOOR_DIVISOR)
    return min(floor, limit // VCS_READINGS_QUOTA_FLOOR_CAP_DIVISOR)


def _known_quota(transport: Any) -> Any:
    """The transport's latest quota reading when it says how much remains, else None.

    A transport with no `quota`, one that has read none yet, and a reading with no
    `remaining` are all unknown.
    """
    read = getattr(transport, "quota", None)
    if not callable(read):
        return None
    try:
        reading = read()
    except Exception:  # noqa: BLE001 -- an unreadable quota is an unknown one
        return None
    remaining = getattr(reading, "remaining", None)
    if not isinstance(remaining, int) or isinstance(remaining, bool):
        return None
    return reading


@dataclass(frozen=True)
class ForgeHealth:
    """A provider's managed repositories by connection state, as one sweep left them.

    One a provider, not one a host: two hosts of one provider (gitlab.com and
    a self-managed GitLab) are counted together.
    """

    provider: str
    # (state, repositories) for every state that holds at least one.
    repositories: tuple[tuple[str, int], ...]
    # When a repository of the provider was last attempted. A repository
    # whose credential cannot name itself is not attempted again, so a
    # provider that holds only such repositories keeps the time they were
    # found. The report is stale by when the sweep made it, not by this time.
    checked_at: float

    @property
    def connected(self) -> bool:
        """Every managed repository on the forge answered."""
        return all(state == CONNECTION_OK for state, _ in self.repositories)


def connection_state(exc: BaseException) -> str:
    """The connection state a failed forge call stands for.

    A call the broker's budget held never reached the forge and stands for
    none: `ReadingsSweep._failed` leaves the state as it was.
    """
    if isinstance(exc, WorkspaceError):
        code = exc.fields.get("code")
        if code == RATE_LIMITED_CODE:
            return CONNECTION_RATE_LIMITED
        if code in UNAUTHORIZED_CODES:
            return CONNECTION_UNAUTHORIZED
        if code in NOT_FOUND_CODES:
            return CONNECTION_NOT_FOUND
        if code in UNREACHABLE_CODES:
            return CONNECTION_UNREACHABLE
        return CONNECTION_OTHER
    if isinstance(exc, PermissionError):
        return CONNECTION_UNAUTHORIZED  # a credential the broker would not mint for this repository
    if isinstance(exc, OSError):
        return CONNECTION_UNREACHABLE  # a socket or TLS fault no transport wrapped, a timeout among them
    return CONNECTION_OTHER


def _worse(first: str, second: str) -> str:
    """The connection state CONNECTION_STATES names first."""
    return min(first, second, key=CONNECTION_STATES.index)


def _reason(exc: BaseException) -> str:
    if forge_budget.held_by_broker(exc):
        return REASON_HELD
    if isinstance(exc, WorkspaceError) and exc.fields.get("code") == RATE_LIMITED_CODE:
        return REASON_RATE_LIMITED
    return REASON_FORGE


def _open_marks(proposals: list[dict]) -> frozenset[tuple[Any, str]]:
    """The number and update time of each open proposal step 1 listed, as the shared listing's signal marks its rows."""
    return frozenset((p.get("number"), mark_time(str(p.get("updated") or ""))) for p in proposals if p.get("state") == STATE_OPEN)


def _past_the_bound(signal: Any, proposals: list[dict]) -> frozenset[tuple[Any, str]]:
    """The rows of `signal` that a listing walk stopped at its bound is not expected to show.

    The signal names every open proposal; the walk reads the most recently
    updated of every state and stops. A row whose proposal the walk did not
    read, updated no later than every proposal it did read, is one the walk
    stopped before, not one the forge does not show yet: a proposal just
    opened would be that old only if as many proposals as the walk read were
    updated since, and then the walk stops before it too. The comparison is
    with the oldest update time read, not the last proposal's, so it does not
    depend on the forge's order, and of instants, since the two listings can
    write one instant differently. No row when an update time the walk read
    cannot be read as an instant; a row whose own time cannot is left out.
    """
    read = [_epoch(str(proposal.get("updated") or "")) for proposal in proposals]
    if not read or any(instant is None for instant in read):
        return frozenset()
    oldest = min(read)
    own = {proposal.get("number") for proposal in proposals}
    past = set()
    for number, updated in signal.rows:
        instant = _epoch(updated)
        if number not in own and instant is not None and instant <= oldest:
            past.add((number, updated))
    return frozenset(past)


def _held_by(signal: Any, proposals: list[dict], kept: _Kept | None = None, truncated: bool = False) -> Any:
    """The shared listing's `signal`, when step 1's own listing agrees with it; else None.

    A signal kept beside a listing calls that listing current until the
    signal changes, so one that disagrees with the listing is not kept and
    the next sweep lists the repository again. A listing whose walk stopped
    at its bound (`truncated`) is compared with the signal's rows less the
    ones the walk stopped before (`_past_the_bound`). The ways to disagree:

    - the signal names a proposal the listing lacks. The broker adds a
      proposal to the shared listing the moment it opens it, which can be
      before the forge's listing shows it;
    - a proposal the walk stopped before left the signal, and the listing
      does not show it: closed or merged, it is the most recently updated,
      so the listing is behind the signal;
    - the open proposals the listing holds, at their update times, are not
      the ones the signal names: one more, one fewer (the signal names a
      proposal the listing shows merged or closed), or one at another
      update time. The sweep's listing can come from an index that lags the
      one the shared listing reads, so it can still show a proposal as it
      was before the change the signal already carries;
    - the signal's count of changes moved while its rows did not: a proposal
      the broker opened left the open set again between two refreshes, and
      nothing in the rows says whether this listing shows it yet.

    The last three end when the listing repeats: `kept` is the last listing,
    and when it was taken beside this same signal and held the same open
    proposals at the same update times, the difference is the forge's steady
    answer, not a lag, and the signal is kept. A forge whose two listings
    never agree on an update time therefore costs one more listing a change,
    not one a sweep.
    """
    if signal is None:
        return None
    rows = signal.rows - _past_the_bound(signal, proposals) if truncated else signal.rows
    own = {proposal.get("number") for proposal in proposals}
    if any(number not in own for number, _ in rows):
        return None
    marks = _open_marks(proposals)
    seen = kept.seen if kept is not None else None
    if seen == signal:
        return signal if marks == rows or _open_marks(kept.proposals) == marks else None
    if seen is not None and seen.rows == signal.rows:
        return None
    if truncated and seen is not None:
        named = {number for number, _ in signal.rows}
        if any(number not in named and number not in own for number, _ in seen.rows):
            return None
    return signal if marks == rows else None


class _ForeignAuthor(Exception):
    """The forge returned a proposal another account authored."""


class _ShortListing(Exception):
    """A complete-looking listing held fewer proposals than the forge counted."""


class _MalformedListing(Exception):
    """A listed proposal carried no usable number, so the listing cannot be read whole."""


@dataclass
class _Repository:
    """One managed repository bound for one sweep."""

    key: str
    forge: Any
    path: str
    host: str
    transport: Any
    api: Callable[..., Any]

    @property
    def scope(self) -> tuple[str, str]:
        return (self.host, self.path.casefold())

    @property
    def quota_key(self) -> tuple[str, str]:
        """The forge host and which of its quotas this repository spends
        (`Forge.quota_scope`): per owner on GitHub, the whole host elsewhere.
        Not per repository: below the floor, every repository would still
        spend a proposal's calls each sweep."""
        ask = getattr(self.forge, "quota_scope", None)
        return (self.host, ask(self.path) if callable(ask) else "")


def _host(forge: Any) -> str:
    return forge.hosts[0] if forge.hosts else forge.name


@dataclass
class _Attempt:
    """What one repository's attempt gave each reading."""

    counts: Counter | None = None  # None withholds the outcomes reading
    details: bool = False  # False withholds the details reading
    # Every failure the attempt produced, in order: a repository past the walk
    # bound that is still warming records both `truncated` and `warming`.
    reasons: list[str] = field(default_factory=list)
    nameless: bool = False
    # How the attempt's own calls left the repository's connection to its forge.
    connection: str = CONNECTION_OK
    # The bind, the identity and the listing were tried and not held, so
    # `connection` is the repository's state as of this sweep. False leaves
    # the state its last such attempt found.
    checked: bool = False


@dataclass
class _Kept:
    """What step 1 last read of one repository, kept between sweeps while the shared listing is on."""

    proposals: list[dict]
    truncated: bool
    # None when the forge's tally could not split the states.
    counts: Counter | None
    # When step 1 listed it, on the sweep's clock.
    listed_at: float
    # The shared listing's signal read before that listing began; None when
    # the shared listing had none to give, or named a proposal this listing
    # does not hold and its walk did not stop before (`_past_the_bound`), or
    # lacked or dated otherwise an open proposal this listing holds
    # (`_held_by`), so the next sweep lists again.
    signal: Any
    # The signal as read, kept or not: what `_held_by` compares the next
    # listing's signal to.
    seen: Any = None


class ReadingsSweep:
    """The timer, the per-repository steps, the detail cache and its budget."""

    def __init__(
        self,
        *,
        registry: Any,
        transport_for: Callable[[Any, str], Any],
        metrics: Any,
        managed_repositories: Callable[[], frozenset[str]],
        clock: Callable[[], float] = time.monotonic,
        interval: float = VCS_READINGS_TTL_SECONDS,
        app_credential: Callable[[Any], bool] | None = None,
        sleep: Callable[[float], Any] | None = None,
        wall_clock: Callable[[], float] = time.time,
        budget: forge_budget.ForgeBudget | None = None,
        proposal_listing: Callable[[], Any] | None = None,
    ) -> None:
        self._registry = registry
        # The forge-call budget the sweep's calls are named in, and the shared
        # listing of open proposals, asked for each sweep since the broker may
        # start it after the sweep: None while it is off.
        self._forge_budget = budget
        self._proposal_listing = proposal_listing
        # Step 1's last listing of each managed repository, and how its last
        # checked attempt left its connection, and when.
        self._kept: dict[str, _Kept] = {}
        self._connections: dict[str, tuple[str, float]] = {}
        # The quotas (`_Repository.quota_key`) the budget held a call on this
        # sweep, each with the step whose call it held (STEP_LISTING or
        # STEP_DETAILS: the two name different jobs, at different priorities
        # and, on GitHub, on different quotas, so a hold of one says nothing
        # of the other), and the repository the next sweep starts at: the
        # first one a hold stopped.
        self._held: set[tuple[tuple[str, str], str]] = set()
        self._resume: str | None = None
        # The repositories both steps have read whole since the broker
        # started, and whether the attempt under way names the sweep's job.
        self._whole: set[str] = set()
        self._naming = False
        # Per quota (`_Repository.quota_key`), the proposals (their cache
        # keys) whose per-proposal read a hold cut after some of its calls had
        # gone out: the next sweep reads the first without naming a job
        # (`_warm`). Per quota because a hold ends the reads of one quota
        # only, so each quota can have a read cut in the same sweep. At most
        # CUT_KEPT_MOST a quota: the first cut stays until it is read, and a
        # later cut waits behind it and is replaced by a later one still. And
        # the quotas whose cut read this sweep has made.
        self._cut: dict[tuple[str, str], tuple[tuple[str, str, int], ...]] = {}
        self._cut_read: set[tuple[str, str]] = set()
        # Whether the calls under way are a named step 1's, whose short holds
        # the sweep waits out, and how long this sweep has waited for them.
        self._listing_step = False
        self._hold_waited = 0.0
        self._hold_waits = 0
        self._transport_for = transport_for
        # Whether a forge's credential is a GitHub App installation token,
        # which the forge's author filter names as `app/<slug>`. The primary
        # signal; the login's `[bot]` marking is the fallback, since the REST
        # and GraphQL APIs disagree on whether an App login carries it.
        self._app_credential = app_credential
        self._metrics = metrics
        self._managed = managed_repositories
        self._clock = clock
        self._interval = interval
        # (forge host, casefolded repository, number) -> what step 2 read.
        self._cache: dict[tuple[str, str, int], ProposalRecord] = {}
        # Monotonic refresh sequence for open proposals on forges whose
        # `updated` timestamp does not track activity (e.g. Azure DevOps),
        # so repeated refreshes rotate in least-recently-refreshed order.
        self._refresh_seq = 0
        self._refreshed_at: dict[tuple[str, str, int], int] = {}
        self._refresh_candidates: list[tuple[str, tuple[str, str, int], dict]] = []
        # Per managed repository, for the process: the login, the numeric id
        # where the forge filters by it, and the install's commit addresses.
        self._logins: dict[str, str] = {}
        self._author_ids: dict[str, Any] = {}
        self._emails: dict[str, frozenset[str]] = {}
        self._nameless: set[str] = set()
        # The provider each nameless key was found on, and when.
        self._nameless_found: dict[str, tuple[str, float]] = {}
        self._nameless_logged = False
        # Step 2's token bucket, in forge calls: refilled at the hourly rate,
        # holding at most one sweep's share so the hour's calls spread evenly.
        self._capacity = VCS_READINGS_DETAIL_CALLS_PER_HOUR * interval / SECONDS_PER_HOUR
        self._budget = self._capacity
        self._refilled_at = clock()
        self._calls = 0
        self._bound: dict[str, _Repository] = {}
        self._running = threading.Lock()
        self._stop = threading.Event()
        # The search calls' pacing: per forge host, when each of the last
        # minute's searches went out, and how the sweep waits for the next.
        self._searches: dict[str, deque] = {}
        self._sleep = sleep if sleep is not None else self._stop.wait
        # Per forge host and quota scope (`_Repository.quota_key`), when step
        # 2 may go on: the epoch second the forge said its quota resets, set
        # when the quota was at the floor or a step-2 call was rate-limited.
        # Kept across sweeps, since each sweep binds a fresh transport that
        # knows no quota until it calls.
        self._wall = wall_clock
        self._paused: dict[tuple[str, str], float] = {}
        # The quota keys whose first reading has been logged, so an operator
        # can see the sweep is pacing on a quota without a log line per call.
        self._quota_logged: set[tuple[str, str]] = set()

    # ---- the timer -----------------------------------------------------

    def start(self) -> threading.Thread:
        """A daemon thread running one attempt per interval, a failed one included."""
        thread = threading.Thread(target=self._loop, name=THREAD_NAME, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 -- the timer outlives any one attempt
                LOGGER.exception("proposal readings sweep failed")
            self._stop.wait(self._interval)

    def run_once(self) -> None:
        """One attempt over every managed repository; returns at once if one is running."""
        if not self._running.acquire(blocking=False):
            return
        try:
            self._sweep()
        finally:
            self._running.release()

    # ---- one sweep -----------------------------------------------------

    def _sweep(self) -> None:
        try:
            managed = sorted(self._managed())
        except Exception as exc:  # noqa: BLE001 -- an unreadable list is no sweep
            LOGGER.warning("proposal readings skipped: managed repositories unreadable type=%s", type(exc).__name__)
            return
        if not managed:
            self._metrics.set_forge_health(())  # no managed repository, so no forge to report
            return
        self._refill()
        self._bound = {}
        self._held = set()
        self._cut_read = set()
        self._refresh_candidates = []
        self._hold_waited = 0.0
        self._hold_waits = 0
        listing = self._proposal_listing() if self._proposal_listing is not None else None
        # From the repository a hold stopped the last sweep at, or the next in
        # order when it has left the list, round to the one before it.
        start = bisect.bisect_left(managed, self._resume) if self._resume is not None else 0
        self._resume = None
        totals: Counter = Counter()
        outcomes_whole = details_whole = True
        scopes: set[tuple[str, str]] = set()
        required = 0
        now = time.time()
        health: dict[str, Counter] = {}
        attempted: dict[str, float] = {}
        for key in managed[start:] + managed[:start]:
            if key in self._nameless:
                # Not attempted again: its provider and its time are the ones found when it was.
                provider, found_at = self._nameless_found.get(key) or (self._provider_of(key), now)
                health.setdefault(provider, Counter())[CONNECTION_IDENTITY] += 1
                attempted[provider] = max(attempted.get(provider, found_at), found_at)
                continue
            self._naming = self._names_job(key, listing)
            with self._named(self._naming):
                attempt = self._attempt(key, listing)
            provider = self._provider_of(key)
            if attempt.checked:
                # Stamped when this repository's attempt ended, not when the
                # sweep began: a shared-listing refresh that ended earlier in
                # this sweep is the older of the two.
                self._connections[key] = (attempt.connection, time.time())
            elif listing is not None:
                # Not checked this sweep: the shared listing asks the forge
                # about the repository every refresh, so what its last one
                # met is the state, when it is the newer of the two.
                seen = listing.connection(key)
                last = self._connections.get(key)
                if seen is not None and (last is None or seen[1] > last[1]):
                    self._connections[key] = seen
            last = self._connections.get(key)
            if last is not None:
                # A repository not checked this sweep is in the state its last
                # checked attempt found, made worse by what this one's calls met.
                state, checked_at = last
                health.setdefault(provider, Counter())[_worse(state, attempt.connection)] += 1
                attempted[provider] = max(attempted.get(provider, checked_at), checked_at)
            if attempt.nameless:
                self._nameless.add(key)
                self._nameless_found[key] = (provider, now)
                self._metrics.record_reading_failure(REASON_IDENTITY)
                self._log_nameless(key)
                continue
            required += 1
            for reason in attempt.reasons:
                self._metrics.record_reading_failure(reason)
            if attempt.counts is None:
                outcomes_whole = False
            else:
                totals.update(attempt.counts)
            if attempt.details:
                scopes.add(self._bound[key].scope)
                self._whole.add(key)
            else:
                details_whole = False
        self._refresh_open_proposals(listing)
        self._evict_unmanaged(managed)
        if self._hold_waits:
            LOGGER.info(
                "proposal readings: waited %ds for %d listing calls the broker held",
                int(self._hold_waited),
                self._hold_waits,
            )
        self._metrics.set_forge_health(tuple(
            ForgeHealth(provider, tuple((state, counts[state]) for state in CONNECTION_STATES if counts[state]), attempted[provider])
            for provider, counts in sorted(health.items())
        ))
        if not required:
            return
        outcomes = None
        if outcomes_whole:
            outcomes = OutcomesReading(totals[STATE_OPEN], totals[STATE_MERGED], totals[STATE_CLOSED], now)
        details = self._details_reading(scopes, now) if details_whole else None
        if outcomes is not None or details is not None:
            self._metrics.set_readings(outcomes, details)

    def _attempt(self, key: str, listing: Any = None) -> _Attempt:
        kept = self._kept.get(key)
        signal = None
        listed = confirmed = False
        try:
            bound = self._bind(key)
            if not self._login(key):
                return _Attempt(nameless=True, connection=CONNECTION_IDENTITY, checked=True)
            if listing is not None:
                signal = listing.signal(key, VCS_READINGS_LISTING_MAX_AGE_SECONDS)
            if self._due(kept, signal, listing is not None):
                # Due by its age alone: the shared listing still confirms the
                # kept listing, so a hold leaves the readings to it.
                confirmed = kept is not None and signal is not None and signal == kept.signal
                if self._naming and (bound.quota_key, STEP_LISTING) in self._held:
                    # A listing on this quota was held this sweep: not asked again.
                    self._stopped_at(key)
                    if not confirmed:
                        return _Attempt(reasons=[REASON_HELD])
                else:
                    try:
                        with self._listing():
                            proposals, truncated, _ = self._list(key)
                        listed = True
                    except Exception as exc:  # noqa: BLE001 -- only a hold of a confirmed listing is taken here
                        if not confirmed or _reason(exc) != REASON_HELD:
                            raise
                        self._hold(key, bound, STEP_LISTING)
            if not listed:
                proposals, truncated = kept.proposals, kept.truncated
        except _ForeignAuthor:
            LOGGER.warning("proposal readings: %s listed a proposal another account authored", key)
            return _Attempt(reasons=[REASON_FORGE], checked=True)
        except _ShortListing:
            LOGGER.warning("proposal readings: %s listed fewer proposals than the forge counted", key)
            return _Attempt(reasons=[REASON_FORGE], checked=True)
        except _MalformedListing:
            LOGGER.warning("proposal readings: %s listed a proposal with no usable number", key)
            return _Attempt(reasons=[REASON_FORGE], checked=True)
        except Exception as exc:  # noqa: BLE001 -- one repository never ends the sweep
            # The bind, the identity and the listing are the connection: what
            # failed here is the state the repository is left in.
            return self._failed(key, exc, _Attempt(), connection=True, step=STEP_LISTING)
        attempt = _Attempt(reasons=[REASON_TRUNCATED] if truncated else [], checked=listed)
        if not listed:
            attempt.counts = kept.counts
        elif truncated:
            # A tally that fails withholds the outcomes reading alone: the
            # listing is whole enough for the details, which go on below.
            try:
                with self._listing():
                    attempt.counts = self._tally(key)
            except Exception as exc:  # noqa: BLE001
                if confirmed and _reason(exc) == REASON_HELD:
                    # Held, and the shared listing still confirms the kept counts.
                    self._hold(key, bound, STEP_LISTING)
                    attempt.counts = kept.counts
                else:
                    self._failed(key, exc, attempt, step=STEP_LISTING)
                # Not kept: the next sweep lists and tallies again.
                listed = False
        else:
            attempt.counts = Counter(p.get("state") for p in proposals if p.get("state") in STATES)
        if listed and listing is not None:
            self._kept[key] = _Kept(
                proposals, truncated, attempt.counts, self._clock(), _held_by(signal, proposals, kept, truncated), signal
            )
        try:
            if listed and not truncated:
                self._evict_missing(key, proposals)
            unread = self._warm(key, proposals)
            if unread:
                attempt.reasons.append(unread)
                return attempt
        except Exception as exc:  # noqa: BLE001
            return self._failed(key, exc, attempt)
        attempt.details = True
        return attempt

    def _due(self, kept: _Kept | None, signal: Any, shared: bool) -> bool:
        """Whether step 1 lists the repository this sweep.

        With no shared listing, always. With one: a repository not listed
        since the broker started, one the shared listing gives no signal
        for (nothing says whether it changed, so it is listed as with no
        shared listing), one whose shared listing changed since step 1
        listed it (a proposal entered or left the open set or has a newer
        update time, or the listing's count of changes to the repository
        moved), and one listed more than VCS_READINGS_BACKSTOP_SECONDS ago.
        """
        if not shared or kept is None or signal is None:
            return True
        if self._clock() - kept.listed_at > VCS_READINGS_BACKSTOP_SECONDS:
            return True
        return signal != kept.signal

    def _names_job(self, key: str, listing: Any) -> bool:
        """Whether `key`'s calls this sweep name the budget's readings jobs.

        Only with the shared listing on, and only once the sweep has read the
        repository whole since the broker started: step 1 keeps a listing of
        it taken with a signal to compare the next one to, and step 2 has read
        every proposal. Before that the sweep reads the repository as it does
        with no shared listing, and names no job:
        priority 4's share cannot carry a pass over every repository, and a
        named pass would withhold the readings for hours after each start.
        """
        if listing is None:
            return False
        kept = self._kept.get(key)
        return kept is not None and kept.signal is not None and key in self._whole

    @contextlib.contextmanager
    def _named(self, named: bool = True) -> Iterator[None]:
        """Every forge call inside is the budget's readings job, priority 4, when `named`."""
        if self._forge_budget is None or not named:
            yield
            return
        with self._forge_budget.named(forge_budget.JOB_READINGS_SWEEP):
            yield

    @contextlib.contextmanager
    def _unnamed(self) -> Iterator[None]:
        """The forge calls inside name no job, whatever the attempt names."""
        if self._forge_budget is None:
            yield
            return
        with self._forge_budget.named(forge_budget.JOB_NONE):
            yield

    @contextlib.contextmanager
    def _listing(self) -> Iterator[None]:
        """Step 1's listing and tally of a repository whose calls are named:
        the budget's job `readings-listing`, priority 2, and a short hold of
        one is waited out (`_hold_wait`). A change the shared listing saw is
        read at the priority of the listing that saw it."""
        if self._forge_budget is None or not self._naming:
            yield
            return
        self._listing_step = True
        try:
            with self._forge_budget.named(forge_budget.JOB_READINGS_LISTING):
                yield
        finally:
            self._listing_step = False

    def _hold_wait(self, exc: BaseException) -> float | None:
        """How long to wait before asking again for a call that raised `exc`; None to give it up.

        Only a named step-1 call the budget held (not one the forge refused),
        which the budget says may go within VCS_READINGS_HOLD_WAIT_SECONDS,
        while the sweep's waits stay within VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS
        and the sweep is not stopping."""
        if not self._listing_step or not forge_budget.held_by_broker(exc) or self._stop.is_set():
            return None
        retry_at = exc.fields.get(forge_budget.RETRY_AT_FIELD)
        if not isinstance(retry_at, (int, float)) or isinstance(retry_at, bool):
            return None
        wait = max(retry_at - self._wall(), VCS_READINGS_HOLD_WAIT_FLOOR_SECONDS)
        if wait > VCS_READINGS_HOLD_WAIT_SECONDS:
            return None
        if self._hold_waited + wait > VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS:
            return None
        self._hold_waited += wait
        self._hold_waits += 1
        return wait

    def _stopped_at(self, key: str) -> None:
        """A hold stopped `key`: the next sweep starts at the first such repository."""
        if self._resume is None:
            self._resume = key

    def _hold(self, key: str, bound: _Repository | None, step: str) -> None:
        """The budget held a call of `step` for `key`: no more calls of that step on its quota this sweep, and the next starts there."""
        if bound is not None and (bound.quota_key, step) not in self._held:
            self._held.add((bound.quota_key, step))
            LOGGER.info("proposal readings: the broker held the sweep's %s calls at %s; it goes on from there", step, key)
        self._stopped_at(key)

    def _failed(
        self, key: str, exc: Exception, attempt: _Attempt, connection: bool = False, step: str = STEP_DETAILS
    ) -> _Attempt:
        """Record a failed step. `connection` is the bind, identity and listing
        phase, whose failure is the repository's connection state. A later read
        that fails came after the forge answered with a credential it accepted:
        it leaves the connection as it was, unless the forge refused it for its
        request quota, which is a state of the credential's whole reach.

        A call the broker's budget held is neither: the forge was not asked,
        so the connection stays as it was, and the sweep makes no more calls
        of `step` (the step the failed call belongs to) on that quota."""
        reason = _reason(exc)
        attempt.reasons.append(reason)
        if reason == REASON_HELD:
            self._hold(key, self._bound.get(key), step)
            return attempt
        attempt.checked = attempt.checked or connection
        state = connection_state(exc)
        if connection or state == CONNECTION_RATE_LIMITED:
            attempt.connection = _worse(attempt.connection, state)
        LOGGER.warning(
            "proposal readings: %s failed reason=%s type=%s code=%s",
            key,
            reason,
            type(exc).__name__,
            exc.fields.get("code") if isinstance(exc, WorkspaceError) else "",
        )
        return attempt

    def _provider_of(self, key: str) -> str:
        """The provider a managed key's repository lives on.

        From the forge the key was bound to this sweep; for a key that did not
        resolve, from the key itself (`provider:host/path`), which is all that
        is known of it. The metrics object holds the value to the providers
        this image ships.
        """
        bound = self._bound.get(key)
        if bound is not None:
            return str(bound.forge.name)
        provider, separator, _ = key.partition(MANAGED_KEY_SEPARATOR)
        return provider if separator and provider else PROVIDER_UNKNOWN

    def _log_nameless(self, key: str) -> None:
        if self._nameless_logged:
            return
        self._nameless_logged = True
        LOGGER.info(
            "proposal readings are off for %s: the credential cannot name itself, "
            "so no proposal can be told to be this install's own",
            key,
        )

    def _resolve(self, key: str) -> tuple[Any, str]:
        """The forge and path a managed key names.

        The registry takes `host/path`, so the key's `provider:` prefix comes off
        first; handed whole, the registry would read the provider as a host and
        refuse it. A key whose provider is not the forge serving its host admits
        nothing, as every other gate on the managed list holds.
        """
        provider, separator, locator = key.partition(MANAGED_KEY_SEPARATOR)
        if not separator:
            provider, locator = "", key
        forge, path = self._registry.resolve(locator)
        if provider and forge.name != provider:
            raise ForgeUnsupported(
                f"{key} is registered as {provider!r}, and {_host(forge)} is served by {forge.name!r}"
            )
        return forge, path

    def _bind(self, key: str) -> _Repository:
        forge, path = self._resolve(key)
        transport = self._transport_for(forge, path)
        host = _host(forge)
        paced = getattr(forge, "search_routes", frozenset())

        def api(method: str, route: str, **kwargs: Any) -> Any:
            if route in paced:
                self._pace(host)
            self._calls += 1
            while True:
                try:
                    return transport.api(method, route, **kwargs)
                except WorkspaceError as exc:
                    wait = self._hold_wait(exc)
                    if wait is None:
                        raise
                    self._sleep(wait)

        bound = _Repository(key, forge, path, host, transport, api)
        self._bound[key] = bound
        return bound

    def _pace(self, host: str) -> None:
        """Wait until a search to `host` keeps the last minute within the rate."""
        sent = self._searches.setdefault(host, deque())
        now = self._clock()
        while sent and now - sent[0] >= SECONDS_PER_MINUTE:
            sent.popleft()
        if len(sent) >= VCS_READINGS_SEARCH_CALLS_PER_MINUTE:
            self._sleep(SECONDS_PER_MINUTE - (now - sent[0]))
            now = self._clock()
            while sent and now - sent[0] >= SECONDS_PER_MINUTE:
                sent.popleft()
        sent.append(now)

    def _refill(self) -> None:
        now = self._clock()
        rate = VCS_READINGS_DETAIL_CALLS_PER_HOUR / SECONDS_PER_HOUR
        self._budget = min(self._capacity, self._budget + (now - self._refilled_at) * rate)
        self._refilled_at = now

    # ---- the per-repository steps --------------------------------------

    def _login(self, repo: str) -> str:
        """The credential's login, from the sweep's own transport, once per process.

        "" for a credential that cannot name itself, which a forge says with an
        empty answer or `IdentityUnknown`/`ForgeUnsupported`; remembered, so the
        repository is not attempted again. Any other failure is an outage and
        raises, unremembered, so the next sweep asks again.
        """
        if repo in self._logins:
            return self._logins[repo]
        bound = self._bound[repo]
        try:
            # The forge answers first, as `Binding.whoami` asks it: a configured
            # identity, or a lookup of its own for a token that cannot call the
            # current-user route (Bitbucket). It makes no call through the
            # write credential, since `api` is the sweep's own. None means the
            # transport's route.
            ask = getattr(bound.forge, "whoami", None)
            login = ask(bound.api) if callable(ask) else None
            if login is None:
                login = bound.transport.whoami()
            login = (login or "").strip()
        except (IdentityUnknown, ForgeUnsupported):
            login = ""
        if login and bound.forge.whoami_route and not bound.forge.whoami_graphql:
            # A forge whose author filter takes the account's numeric id.
            answer = bound.api(METHOD_GET, bound.forge.whoami_route[0])
            self._author_ids[repo] = answer.get(USER_ID_FIELD) if isinstance(answer, dict) else None
        self._logins[repo] = login
        return login

    def _author_payload(self, repo: str) -> dict[str, Any]:
        login = self._logins[repo]
        author = login
        forge = self._bound[repo].forge
        app = self._app_credential is not None and self._app_credential(forge)
        if app or login.endswith(AUTOMATION_SUFFIX):
            author = APP_AUTHOR.format(slug=login.removesuffix(AUTOMATION_SUFFIX))
        payload: dict[str, Any] = {"author": author}
        if self._author_ids.get(repo) is not None:
            payload["authorId"] = self._author_ids[repo]
        return payload

    def _list(self, repo: str) -> tuple[list[dict], bool, int | None]:
        """Step 1: the install's proposals, newest activity first, and whether
        the walk stopped at its bound with more remaining, and the forge's total.

        A walk that ends inside the bound must hold every proposal the forge
        counted: one short of the total (a proposal that moved to a page already
        read, or a page the forge marked incomplete) is walked again, and short
        again raises, so no short listing is ever published as complete.
        """
        for _ in range(1 + VCS_READINGS_SHORT_LISTING_RETRIES):
            read, truncated, total, short = self._walk(repo)
            if not short:
                return read, truncated, total
        raise _ShortListing()

    def _walk(self, repo: str) -> tuple[list[dict], bool, int | None, bool]:
        """One listing walk: what `_list` returns, and whether a walk that
        ended inside its bound is short of the forge's count.

        The bound is in pages while pages come back full and in proposals once
        one comes back shorter than asked with more remaining, which is a server
        clamping the page size; a clamped walk also stops at a page ceiling
        read from the smallest page seen. The walk goes on while the forge's
        total says more remain, whatever a page's `truncated` says, since a
        clamping server can make a page look like the last; a page that adds
        no proposal or is marked incomplete ends it short. Any item by another
        author raises.
        """
        bound = self._bound[repo]
        install = _login_key(self._logins[repo])
        payload = self._author_payload(repo)
        payload["limit"] = MAX_PAGE_SIZE
        read: list[dict] = []
        seen: set[Any] = set()
        clamped = False
        smallest = MAX_PAGE_SIZE
        total: int | None = None
        page = 1
        while True:
            answer = bound.forge.proposal_list_by_author(bound.api, bound.path, {**payload, "page": page})
            batch = [item for item in answer.get("proposals") or [] if isinstance(item, dict)]
            before = len(read)
            for item in batch:
                if _login_key(str(item.get("author") or "")) != install:
                    raise _ForeignAuthor()
                if not isinstance(item.get("number"), int) or isinstance(item.get("number"), bool):
                    raise _MalformedListing()
                if item.get("number") not in seen:
                    seen.add(item.get("number"))
                    read.append(item)
            if isinstance(answer.get("total"), int):
                total = answer["total"]
            if answer.get("incomplete") or (batch and len(read) == before):
                # A page the forge marked incomplete, or one that added no
                # proposal (a server that ignores `page`): the walk cannot
                # finish whole, so it ends here, short.
                return read, False, total, True
            exhausted = total is not None and len(read) >= total
            more = bool(answer.get("truncated")) or (total is not None and len(read) < total)
            if not batch or not more or exhausted:
                short = total is not None and len(read) != total
                return read, False, total, short
            if len(batch) < MAX_PAGE_SIZE:
                clamped = True
                smallest = min(smallest, len(batch))
            if clamped:
                ceiling = -(-VCS_READINGS_MAX_PROPOSALS_GITEA // smallest) + VCS_READINGS_CLAMPED_PAGE_SLACK
                bounded = len(read) >= VCS_READINGS_MAX_PROPOSALS_GITEA or page >= ceiling
            else:
                bounded = page >= VCS_READINGS_MAX_PAGES
            if bounded:
                return read, True, total, False
            page += 1

    def _tally(self, repo: str) -> Counter | None:
        """State counts for a repository past the walk bound, as the forge's
        tally gives them (`tally_with_open` derives open from the one count on a
        forge that counts the states separately). None when the forge cannot
        split them, which withholds the outcomes reading."""
        bound = self._bound[repo]
        answer = bound.forge.proposal_tally(bound.api, bound.path, self._author_payload(repo))
        counts = Counter()
        for state in STATES:
            value = answer.get(state)
            if not isinstance(value, int) or isinstance(value, bool):
                return None
            counts[state] = value
        return counts

    def _warm(self, repo: str, proposals: list[dict]) -> str:
        """Step 2 for every listed proposal not current in the cache, under the
        budget and above the quota floor; "" when every one is current, else
        why some are not (`held`, `quota_floor` or `warming`). Each record is
        cached as read, and only whole. A read a hold cut after one of its
        calls went out is made again the next sweep naming no job (`_cut`):
        named, it would be cut at the same call wherever priority 4 earns
        fewer calls a sweep than the read takes, and stop every read behind
        it. One proposal a sweep for each quota at most, the one cut first."""
        bound = self._bound[repo]
        quota = bound.quota_key
        named = {(*bound.scope, int(proposal.get("number"))) for proposal in proposals}
        # A cut read of a proposal this repository no longer lists is not read.
        waiting = tuple(k for k in self._cut.get(quota, ()) if k[:2] != bound.scope or k in named)
        if waiting:
            self._cut[quota] = waiting
        else:
            self._cut.pop(quota, None)
        unread = ""
        # The quota's cut read first: a named read that is held ends the
        # repository's reads for the sweep, and would end them before it.
        first = waiting[:1] if quota not in self._cut_read else ()
        for proposal in sorted(proposals, key=lambda p: (*bound.scope, int(p.get("number"))) not in first):
            key = (*bound.scope, int(proposal.get("number")))
            record = self._cache.get(key)
            if (
                record is not None
                and record.updated == proposal.get("updated")
                and record.state == proposal.get("state")
            ):
                if record.state == STATE_OPEN and not getattr(bound.forge, "proposal_updated_tracks_activity", True):
                    self._refresh_candidates.append((repo, key, proposal))
                continue
            cut = (key,) == first and quota not in self._cut_read
            if not cut and (unread == REASON_HELD or (self._naming and (quota, STEP_DETAILS) in self._held)):
                # A per-proposal read on this quota was held this sweep: not asked again.
                unread = REASON_HELD
                self._stopped_at(repo)
                continue
            if unread == REASON_QUOTA_FLOOR or self._quota_stopped(bound):
                unread = unread or REASON_QUOTA_FLOOR
                continue
            if self._budget <= 0:
                unread = unread or REASON_WARMING
                continue
            before = self._calls
            try:
                if cut:
                    # Tried once, whether or not it ends: the next cut's turn.
                    self._uncut(quota, key)
                    self._cut_read.add(quota)
                    with self._unnamed():
                        self._cache[key] = self._details(repo, proposal)
                else:
                    self._cache[key] = self._details(repo, proposal)
                    self._uncut(quota, key)
                self._refresh_seq += 1
                self._refreshed_at[key] = self._refresh_seq
            except WorkspaceError as exc:
                reason = _reason(exc)
                if reason == REASON_RATE_LIMITED:
                    self._pause_if_spent(bound)
                if reason == REASON_HELD and self._calls - before > 1:
                    # Held after a call of this proposal's went out (the held
                    # call is counted too): a later sweep reads it unnamed,
                    # after the one cut before it.
                    self._cut[quota] = (*[k for k in self._cut.get(quota, ()) if k != key][: CUT_KEPT_MOST - 1], key)
                raise
            finally:
                self._budget -= self._calls - before
        return unread

    def _refresh_open_proposals(self, listing: Any) -> None:
        """Rotate step-2 refreshes across already-cached open proposals on
        forges whose `updated` timestamp does not track activity. Runs after
        all repositories have had their unread/changed proposals served, using
        only remaining sweep budget in least-recently-refreshed order."""
        if not self._refresh_candidates or self._budget <= 0:
            return
        candidates = sorted(self._refresh_candidates, key=lambda item: self._refreshed_at.get(item[1], 0))
        for repo, key, proposal in candidates:
            if self._budget <= 0:
                break
            bound = self._bound.get(repo)
            if bound is None:
                continue
            quota = bound.quota_key
            naming = self._names_job(repo, listing)
            if (naming and (quota, STEP_DETAILS) in self._held) or self._quota_stopped(bound):
                continue
            before = self._calls
            self._naming = naming
            try:
                with self._named(naming):
                    self._cache[key] = self._details(repo, proposal)
                self._refresh_seq += 1
                self._refreshed_at[key] = self._refresh_seq
            except WorkspaceError as exc:
                reason = _reason(exc)
                if reason == REASON_RATE_LIMITED:
                    self._pause_if_spent(bound)
                elif reason == REASON_HELD:
                    self._held.add((quota, STEP_DETAILS))
            except Exception:  # noqa: BLE001 -- keep the cached record on transient refresh failure
                continue
            finally:
                self._budget -= self._calls - before

    def _uncut(self, quota: tuple[str, str], key: tuple[str, str, int]) -> None:
        """`key` no longer waits for an unnamed read on `quota`."""
        waiting = tuple(k for k in self._cut.get(quota, ()) if k != key)
        if waiting:
            self._cut[quota] = waiting
        else:
            self._cut.pop(quota, None)

    def _quota_stopped(self, bound: _Repository) -> bool:
        """Whether step 2 stops for `bound`'s quota: paused until a reset that
        has not passed, or the quota its transport last reported at the floor.

        At the floor with a reset to come, the quota is paused until then, so
        later sweeps skip step 2 before their fresh transport has called.
        """
        key = bound.quota_key
        until = self._paused.get(key)
        if until is not None:
            if self._wall() < until:
                return True
            del self._paused[key]
        reading = _known_quota(bound.transport)
        if reading is None:
            return False
        floor = quota_floor(reading.limit)
        if key not in self._quota_logged:
            self._quota_logged.add(key)
            host, scope = key
            LOGGER.info(
                "proposal readings: per-proposal reads pace on %s's quota limit=%s remaining=%d floor=%d",
                f"{host} ({scope})" if scope else host,
                reading.limit,
                reading.remaining,
                floor,
            )
        if reading.remaining > floor:
            return False
        if reading.reset_at is not None and reading.reset_at <= self._wall():
            # The window this reading describes has closed, and only a call
            # can bring a fresh one: go on, under the hourly budget.
            return False
        self._pause(bound.quota_key, reading, f"remaining={reading.remaining} floor={floor}")
        return True

    def _pause_if_spent(self, bound: _Repository) -> None:
        """After a rate-limited step-2 call: when the quota reads spent, pause
        that quota until its reset, rather than failing again every pass. A
        throttle with quota left (a secondary limit) pauses nothing."""
        reading = _known_quota(bound.transport)
        if reading is not None and reading.remaining == 0:
            self._pause(bound.quota_key, reading, "rate-limited, remaining=0")

    def _pause(self, key: tuple[str, str], reading: Any, why: str) -> None:
        now = self._wall()
        reset_at = reading.reset_at
        if reset_at is None or reset_at <= now:
            return
        current = self._paused.get(key)
        if current is not None and current > now:
            return
        until = min(reset_at, now + VCS_READINGS_MAX_PAUSE_SECONDS)
        self._paused[key] = until
        host, scope = key
        LOGGER.info(
            "proposal readings: per-proposal reads paused for %s until the forge's quota resets in %ds (%s)",
            f"{host} ({scope})" if scope else host,
            int(until - now),
            why,
        )

    def _details(self, repo: str, proposal: dict) -> ProposalRecord:
        """Step 2 for one proposal: its touches by kind and actor, and its closer."""
        bound = self._bound[repo]
        login = self._logins[repo]
        emails = self._install_emails(repo)
        number = int(proposal.get("number"))
        state = str(proposal.get("state") or "")
        events: list[dict] = []

        reviews = bound.forge.proposal_reviews(
            bound.api, bound.path, {"number": number, "limit": MAX_CONVERSATION_SIZE}
        )
        truncated = bool(reviews.get("truncated"))
        events += [{**item, "type": EVENT_REVIEW} for item in reviews.get("reviews") or []]

        view = bound.forge.proposal_view(
            bound.api, bound.path, {"number": number, "comments": True, "limit": MAX_CONVERSATION_SIZE}
        )
        truncated = truncated or bool(view.get("commentsTruncated"))
        events += [
            {**item, "type": EVENT_COMMENT}
            for item in view.get("comments") or []
            if item.get("kind") in COMMENT_KINDS
        ]

        commits, capped = self._commits(bound, number)
        events += [{**item, "type": EVENT_COMMIT} for item in commits]

        touches: Counter = Counter()
        for event in events:
            touch = classify_touch(event, login, emails)
            if touch is not None:
                touches[touch] += 1
        closer = self._closer(bound, number, login) if state == STATE_CLOSED else ""
        if truncated or capped:
            self._metrics.record_reading_failure(REASON_DETAIL_TRUNCATED)
        proposal_detail = view.get(PROPOSAL_VIEW_PROPOSAL_FIELD)
        source_branch = (
            proposal_detail.get(PROPOSAL_SOURCE_FIELD)
            if isinstance(proposal_detail, dict)
            else None
        ) or ""
        return ProposalRecord(
            number=number,
            state=state,
            updated=str(proposal.get("updated") or ""),
            created=str(proposal.get("created") or ""),
            touches=touches,
            closer=closer,
            stockout=is_stockout_branch(str(source_branch)),
        )

    @staticmethod
    def _commits(bound: _Repository, number: int) -> tuple[list[dict], bool]:
        """A proposal's commits up to the cap, and whether the cap was reached."""
        rows: list[dict] = []
        page = 1
        cap = getattr(bound.forge, "COMMIT_CAP", COMMIT_CAP_FALLBACK)
        while len(rows) < cap:
            answer = bound.forge.proposal_commits(
                bound.api, bound.path, {"number": number, "limit": MAX_PAGE_SIZE, "page": page}
            )
            batch = answer.get("commits") or []
            rows.extend(batch)
            if len(batch) < MAX_PAGE_SIZE:
                break
            page += 1
        rows = rows[:cap]
        return rows, len(rows) >= cap

    @staticmethod
    def _closer(bound: _Repository, number: int, login: str) -> str:
        answer = bound.forge.proposal_closer(bound.api, bound.path, {"number": number})
        actor = str(answer.get("actor") or "")
        if not actor:
            return ""
        if _login_key(actor) == _login_key(login):
            return ACTOR_INSTALL
        return ACTOR_BOT if answer.get("bot") else ACTOR_HUMAN

    def _install_emails(self, repo: str) -> frozenset[str]:
        if repo not in self._emails:
            self._emails[repo] = install_commit_emails(
                self._bound[repo].host,
                self._logins[repo],
                os.environ.get(GITHUB_APP_ID_ENV, "").strip() or None,
            )
        return self._emails[repo]

    # ---- the cache -----------------------------------------------------

    def _evict_missing(self, repo: str, proposals: list[dict]) -> None:
        """A repository within the walk bound: a proposal absent from its
        complete listing was deleted. Past the bound nothing is evicted, since
        absent may mean fallen off the end."""
        scope = self._bound[repo].scope
        listed = {int(p.get("number")) for p in proposals}
        for key in [k for k in self._cache if k[:2] == scope and k[2] not in listed]:
            del self._cache[key]
            self._refreshed_at.pop(key, None)

    def _evict_unmanaged(self, managed: list[str]) -> None:
        """A repository no longer managed takes its proposals out of the readings.

        Judged against the managed list, not against the repositories bound this
        sweep: a bind that failed (a mint outage in `transport_for`) leaves the
        repository managed, and its records, the fallen-off ones of a truncated
        repository among them, stay for the life of the process.
        """
        live: set[tuple[str, str]] = set()
        for key in managed:
            try:
                forge, path = self._resolve(key)
            except Exception:  # noqa: BLE001 -- a host no forge serves holds no records
                continue
            live.add((_host(forge), path.casefold()))
        for key in [k for k in self._cache if k[:2] not in live]:
            del self._cache[key]
            self._refreshed_at.pop(key, None)
        keep = set(managed)
        for kept in (self._kept, self._connections):
            for key in [k for k in kept if k not in keep]:
                del kept[key]
        self._whole &= keep
        # A cut read of a repository that left the list is not read: its
        # quota's place goes with it.
        for quota, cut in list(self._cut.items()):
            waiting = tuple(k for k in cut if k[:2] in live)
            if waiting:
                self._cut[quota] = waiting
            else:
                del self._cut[quota]

    def _details_reading(self, scopes: set[tuple[str, str]], now: float) -> DetailsReading:
        closed_by = dict.fromkeys(CLOSERS, 0)
        stockout_proposals = dict.fromkeys(STATES, 0)
        touches: Counter = Counter()
        totals: dict[str, list[int]] = {outcome: [] for outcome in OUTCOMES}
        ignored = 0
        for key, record in self._cache.items():
            if key[:2] not in scopes:
                continue
            touches.update(record.touches)
            human = _human_touches(record)
            if record.state in totals:
                totals[record.state].append(human)
            if record.state == STATE_CLOSED and record.closer in closed_by:
                closed_by[record.closer] += 1
            if record.stockout and record.state in stockout_proposals:
                stockout_proposals[record.state] += 1
            created = _epoch(record.created)
            if (
                record.state == STATE_OPEN
                and not human
                and created is not None
                and now - created > VCS_READINGS_IGNORED_AFTER_SECONDS
            ):
                ignored += 1
        return DetailsReading(
            closed_by=closed_by,
            touches=dict(touches),
            buckets={outcome: bucket_counts(totals[outcome]) for outcome in OUTCOMES},
            ignored=ignored,
            taken_at=now,
            stockout_proposals=stockout_proposals,
        )
