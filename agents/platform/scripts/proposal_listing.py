"""The broker's shared listing of the install's open proposals.

`docs/designs/repository-scale.md`, sections 6.4, 6.7 and 7. For each managed
repository the broker keeps the open proposals this install authored: number,
branch, source repository, labels and update time. One job refreshes them
every `LISTING_INTERVAL_SECONDS` through the forge-call budget
(`forge_budget`), and jobs that all ask "which proposals does the install have
open" read the kept answer in place of calling the forge. The readings sweep
reads it as a signal only (`ProposalListing.signal`): whether a repository's
open proposals changed since its step 1 last listed it.

The contract of an answer (`ProposalListing.read`):

- it is kept per repository, each with the time its rows were read, never
  all-or-nothing;
- a caller may state the oldest age it accepts. A repository read longer ago,
  not read yet since the broker started (`REASON_NEVER_LISTED`), or with no
  listing because every refresh so far failed (`REASON_READ_FAILED`), is
  answered "unknown" with the reason, never with rows passed off as current;
- everything is in memory and is read again from the forge after a restart.

A refresh is one listing of one repository, paged to its end, and ends in one
of four ways (`_refresh`): the list is stored; a failure keeps the listing a
repository has (until the listing is too old for the incident count, below);
a repository the forge refuses as missing or not readable has
no listing; a rate-limit refusal or a broker hold changes nothing and stops
the pass until the call may be tried again. A walk stopped that way keeps the
pages it has read (`_Progress`) and goes on from the next one, so a hold in
the middle of a long listing never sends it back to the first page.

A forge that declares a combined request for open proposals
(`Forge.batch_sizes`, GitLab) is asked that way first (`_combined`): one
request for several repositories, each ended as its own listing would be. The
request asks at most `COMBINED_ROWS` rows a repository, so a repository that
answers as many, one the forge has no answer for, and every repository of a
request the forge refused take the listing above in the same pass. A
rate-limit refusal or a broker hold of a combined request stops the pass as
it does for a listing: nothing more is asked in that run.

One failure has its own reason (`REASON_TOO_MANY_OPEN`): the repository holds
more open pull requests than the walk reads to their end, because the forge's
adapter stopped at its page cap (`LIST_CAP_FIELD`) or the walk at its own
(`LISTING_MAX_PAGES`). The forge answered, so it is not counted as a failed
refresh, and it is logged once when it starts and once when it ends.

Two kinds of repository have no listing and are still counted (section 7),
at what the broker last knew of them: one the forge refuses as missing or not
readable, and one that failed `NONE_FAILED_REFRESHES` refreshes in a row and
was never listed since the start, or was listed longer ago than
`KEPT_LISTING_MAX_AGE_SECONDS`: its listing ends at the failed refresh, or
the read, that first finds it that old. Such a repository answers `none` with the rows of its last
listing and of every proposal the broker opened in it since
(`_Entry.last_known`), until a refresh lists it again or it leaves the
managed list; one never listed since the start has only the rows of the
proposals the broker opened in it. So a count over the answer can be too high, by a proposal
merged or closed meanwhile, and not too low, with five exceptions. The rows
are in memory, so after a restart a repository that still cannot be listed
counts as holding none. A repository that leaves the managed list loses them,
so one added back while it still cannot be listed counts only the proposals
the broker opens in it from then on. A proposal the forge made whose
create answer the broker never got is in no rows. A proposal reopened in such
a repository is in no rows until a refresh succeeds. And a proposal opened in
a repository no refresh has reached yet, while the managed list cannot be
read, is not recorded.
The broker keeps the list of them, each with its reason and the time it was
first counted so, and logs one warning when a repository enters or leaves it.
They are counted that way only up to a bound (`none_bound`): past it they are
unknown, because many unreadable repositories at once look like an outage.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple

import forge_budget
from providers import (
    BATCH_MISSING,
    BATCH_PROPOSALS_OPEN,
    BATCH_ROWS_KEY,
    BATCH_ROWS_MAX,
    ForgeUnsupported,
    IdentityUnknown,
    LIST_CAP_FIELD,
    MAX_PAGE_SIZE,
    WorkspaceError,
    batch_query,
)
from vcs_broker import OPEN_PROPOSAL_STATE, _login_key

# The managed key's `provider:` separator and a forge's host, as the readings
# sweep spells them: the two walk the same list.
from vcs_readings import CONNECTION_OK, MANAGED_KEY_SEPARATOR, _host, connection_state, mark_time

LOGGER = logging.getLogger(__name__)

THREAD_NAME = "proposal-listing"

# How often every managed repository's listing is read again.
LISTING_INTERVAL_SECONDS = 600.0
# A listing walk longer than this many pages is not an answer the broker
# keeps: at MAX_PAGE_SIZE a page it is 10,000 open proposals in a repository.
LISTING_MAX_PAGES = 100
# How long the pass waits after a rate-limit refusal that named no time, and
# the shortest wait after any: a hold a moment away is not asked in a loop.
HELD_RETRY_SECONDS = 60.0
HELD_RETRY_MIN_SECONDS = 1.0
# Each rate-limit refusal in a row that named no time waits this many times
# the one before, up to the budget's longest hold.
UNTIMED_REFUSAL_GROWTH = 2.0

# The combined request (design section 6.7): the batch shape the refresh
# asks, and the rows it asks of each repository, the most a request may. A
# repository that answers that many may hold more and is listed on its own.
COMBINED_SHAPE = BATCH_PROPOSALS_OPEN
COMBINED_ROWS = BATCH_ROWS_MAX
# The adapter attribute that says how many repositories one combined request
# names, by shape (`Forge.batch_sizes`), and the transport's call that sends one.
BATCH_SIZES_ATTR = "batch_sizes"
GRAPHQL_ATTR = "graphql"
# The fields of a combined answer the refresh reads.
COMBINED_ROWS_FIELD = BATCH_ROWS_KEY[COMBINED_SHAPE]
COMBINED_COMPLETE_FIELD = "complete"
# The fields of the question a combined request asks (`providers.batch_query`).
QUERY_SHAPE_FIELD = "shape"
QUERY_ROWS_FIELD = "rows"
# What the log says of a combined request that failed before the forge was asked.
COMBINED_NOT_SENT = "the read transport sends no combined request"

# The forge's own refusal codes (`providers.errors`), never an HTTP status: a
# forge may answer a rate-limit refusal with the status of a forbidden one.
RATE_LIMITED_CODE = forge_budget.RATE_LIMITED_CODE
REFUSED_CODES = frozenset({"FORGE_NOT_FOUND", "FORGE_FORBIDDEN"})
CODE_FIELD = forge_budget.CODE_FIELD

# What a repository's answer says of its rows.
STATE_LISTED = "listed"
STATE_UNKNOWN = "unknown"
STATE_NONE = "none"
# Why a repository is unknown, or answers `none` (counted at its last known rows).
REASON_NEVER_LISTED = "never_listed"
REASON_TOO_OLD = "too_old"
REASON_NOT_FOUND = "not_found"
REASON_TOO_MANY_OPEN = "too_many_open"
# No listing, and the refreshes tried so far failed: `REASON_NEVER_LISTED` is
# only the repository no refresh has been tried on yet.
REASON_READ_FAILED = "read_failed"
# What an answer says beside those two reasons; the failed refreshes in a row.
NEVER_LISTED_DETAIL = "the broker has not listed this repository yet since it started, so its open proposals are not known yet"
READ_FAILED_DETAIL = (
    "the last %d refreshes of this repository failed and it has no listing, so the install's open "
    "proposals in it are not known; the broker's log names each failure"
)
# What an answer says beside `REASON_TOO_MANY_OPEN`; the most rows the walk reads.
TOO_MANY_OPEN_DETAIL = (
    "this repository has more open pull requests than the listing can read to their end "
    "(its limit is %d or fewer, depending on the forge's page size), so the install's open proposals in it are not listed"
)
TOO_MANY_OPEN_KEPT_DETAIL = (
    "this repository has more open pull requests than the listing can read to their end "
    "(its limit is %d or fewer, depending on the forge's page size), so these rows are from the last listing before that and are not refreshed"
)
REASON_FAILED_REFRESHES = "failed_refreshes"
# The closed set of reasons a repository answers `none`.
NONE_REASONS = (REASON_NOT_FOUND, REASON_FAILED_REFRESHES)
# The closed set of reasons a repository is answered unknown.
UNKNOWN_REASONS = (REASON_NEVER_LISTED, REASON_READ_FAILED, REASON_TOO_OLD, REASON_NOT_FOUND, REASON_TOO_MANY_OPEN)

# A repository with no listing answers `none` after this many failed
# refreshes in a row, each in its own pass.
NONE_FAILED_REFRESHES = 3
# A kept listing older than this is dropped at a failed refresh that is at
# least the NONE_FAILED_REFRESHES-th in a row, and at a read that finds it
# that old after that many (`_end_if_too_old`), so the repository answers
# `none`, counted at its last known rows, in place of answering `too_old` to
# the incident count for as long as the failures last. It is the age the
# incident count accepts
# (`TRIAGE_PR_LISTING_MAX_AGE_S` in session_kv_server.py, which this module
# cannot import; `tests/integration/test_seam_proposal_listing_readers.py`
# holds the two equal). A listing that is old with fewer failed refreshes in
# a row, because the pass is held, is kept and answers `too_old`.
KEPT_LISTING_MAX_AGE_SECONDS = 86400.0
# The most repositories that may answer `none`: a tenth of the managed
# ones, at least NONE_BOUND_FLOOR for a smaller install, and never as many as
# half. First figures of the design (section 15).
NONE_BOUND_DIVISOR = 10
NONE_BOUND_FLOOR = 3
NONE_BOUND_HALF = 2

# The fields of an answer (`ProposalListing.read`) and of one of its rows.
INTERVAL_FIELD = "interval"
REPOSITORIES_FIELD = "repositories"
REPOSITORY_FIELD = "repository"
# The repository's own name on its forge, casefolded: what the forge's `parse`
# makes of the key, and what a row of the repository's own carries as
# `sourceRepo`. A key is the registration as it was written, and may be longer
# (a clone URL's or a page URL's path).
PATH_FIELD = "path"
STATE_FIELD = "state"
REASON_FIELD = "reason"
READ_AT_FIELD = "readAt"
AGE_FIELD = "age"
LOGIN_FIELD = "login"
PROPOSALS_FIELD = "proposals"
FAILURES_FIELD = "failures"
DETAIL_FIELD = "detail"
LIMIT_FIELD = "limit"
SINCE_FIELD = "since"
COUNTED_NONE_FIELD = "countedNone"
NONE_BOUND_FIELD = "noneBound"
NONE_BOUND_EXCEEDED_FIELD = "noneBoundExceeded"
# Why a repository left the list of those counted at their last known rows, as the log says it.
NONE_LEFT_LISTED = "it was listed"
NONE_LEFT_TOO_MANY = "it has more open pull requests than the listing can read"
NONE_LEFT_UNMANAGED = "it left the managed list"
ROW_FIELDS = ("number", "source", "sourceRepo", "labels", "updated")
NUMBER_FIELD = "number"
AUTHOR_FIELD = "author"
LABELS_FIELD = "labels"
UPDATED_FIELD = "updated"
TRUNCATED_FIELD = "truncated"
# What the walk asks `proposal_list` for: a state, a page size and a page.
LIST_STATE_FIELD = "state"
LIST_LIMIT_FIELD = "limit"
LIST_PAGE_FIELD = "page"
# The one kind of forge request a walk may answer from an earlier identical one.
READ_METHOD = "GET"
# The adapter attribute that says its listing reads its early forge pages
# again for every page asked (`Forge.list_rereads_pages`).
LIST_REREADS_PAGES_ATTR = "list_rereads_pages"
RETRY_AT_FIELD = forge_budget.RETRY_AT_FIELD

# The refusal of a read while the managed list cannot be read.
MANAGED_UNAVAILABLE_CODE = "MANAGED_REPOSITORIES_UNAVAILABLE"
MANAGED_UNAVAILABLE_STATUS = 503

_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class Signal(NamedTuple):
    """What `ProposalListing.signal` gives the readings sweep for one repository.

    Two of them are equal while nothing is known to have changed. `rows` is
    the number and update time of every kept row. `changes` counts the times
    the kept rows changed since the broker started, so a proposal the broker
    opened and a refresh then found gone again, which leaves the same rows,
    still shows.
    """

    changes: int
    rows: frozenset[tuple[int, str]]


class _Unreadable(Exception):
    """A listing answer that cannot be read whole."""


class _CombinedUnreadable(_Unreadable):
    """A combined answer that is not the promised shape for a repository."""


class _StillNameless(IdentityUnknown):
    """A credential already found unable to name itself in this pass: not asked again, not logged again."""


class _TooManyOpen(_Unreadable):
    """The repository holds more open pull requests than the walk reads to their end."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        # The most rows the walk reads.
        self.limit = limit


@dataclass
class _Entry:
    """What the broker keeps for one managed repository."""

    # None until the repository is listed, and again when the forge refuses it
    # or its listing is dropped as too old.
    rows: tuple[dict[str, Any], ...] | None = None
    # While the repository has no listing: the rows of the last listing it
    # had since the broker started, and of every proposal the broker opened in
    # it since. What a repository that answers `none` is counted at.
    last_known: tuple[dict[str, Any], ...] = ()
    # When the rows were read: epoch seconds for the answer, and the broker's
    # monotonic clock for their age.
    read_at: float = 0.0
    read_tick: float = 0.0
    # Failed refreshes in a row, with or without a listing.
    failures: int = 0
    # The forge's last answer refused the repository as missing or not readable.
    refused: bool = False
    # The last refresh found more open pull requests than the walk reads to
    # their end: the most rows it reads. 0 otherwise.
    too_many: int = 0
    # A refresh of this repository ended, in any way but a rate-limit refusal
    # or a hold, since the broker started.
    attempted: bool = False
    # The last refresh that ended stored its list: the rows are the forge's
    # answer and not ones kept through a failure.
    refreshed: bool = False
    login: str = ""
    # How the last refresh that ended left the repository's connection to its
    # forge (a `vcs_readings` connection state) and when, in epoch seconds;
    # None until one ends. A rate-limit refusal, a hold and a credential that
    # cannot name itself leave it as it was.
    connection: tuple[str, float] | None = None
    # (forge host, casefolded path), to find the entry of a proposal the broker opened.
    scope: tuple[str, str] | None = None
    # While a refresh of this repository is in flight: the rows of the
    # proposals the broker opened since it began, which its list may have
    # been read too early to hold. None when no refresh is in flight.
    opened: list[dict[str, Any]] | None = None
    # How many times the kept rows changed since the broker started: a
    # refresh that stored other rows than it found, and a proposal the broker
    # added on opening it (`Signal.changes`).
    changes: int = 0


@dataclass
class _Progress:
    """How far one repository's listing walk has got.

    Kept across a rate-limit refusal or a broker hold, for the one repository
    whose walk was stopped, so the walk goes on from `page` when the call
    may be tried again. Dropped when the walk ends in any other way, when the
    repository leaves the managed list, and when the pass is abandoned.
    """

    key: str
    # When the walk began: the read time its listing carries, since its first
    # pages are that old however long it was held.
    started_at: float
    started_tick: float
    # The install's own rows and every number seen so far, from the pages read.
    rows: list[dict[str, Any]] = field(default_factory=list)
    seen: set[int] = field(default_factory=set)
    # The next page to ask for; the walk's page cap counts from the first.
    page: int = 1
    # The forge reads `_once` keeps for an adapter that reads its early pages
    # again for every page asked; empty for every other adapter.
    answers: dict[str, Any] = field(default_factory=dict)


def _stamp(epoch: float) -> str:
    return time.strftime(_STAMP_FORMAT, time.gmtime(epoch))


def _row(proposal: dict[str, Any]) -> dict[str, Any]:
    row = {name: proposal.get(name) for name in ROW_FIELDS}
    labels = row[LABELS_FIELD]
    row[LABELS_FIELD] = [label for label in labels if isinstance(label, str)] if isinstance(labels, list) else []
    return row


def none_bound(managed: int) -> int:
    """The most of `managed` repositories that may answer `none`."""
    return min(max(NONE_BOUND_FLOOR, managed // NONE_BOUND_DIVISOR), max(0, managed - 1) // NONE_BOUND_HALF)


def _marks(rows: Iterable[dict[str, Any]]) -> frozenset[tuple[int, str]]:
    """The number and update time of each row: what tells two sets of rows apart.

    The time is compared as an instant to the second (`vcs_readings.mark_time`),
    so a row read by a combined request equals the same row read by a listing.
    """
    return frozenset((row[NUMBER_FIELD], mark_time(str(row.get(UPDATED_FIELD) or ""))) for row in rows)


def _valid_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _once(api: Callable[..., Any], answers: dict[str, Any]) -> Callable[..., Any]:
    """`api` for one listing walk: an identical read is sent to the forge once.

    An adapter that reads its listing from the first forge page again for
    every page asked of it (Gitea's, `list_rereads_pages`) would otherwise
    send the early pages many times over in one walk. The answers are kept
    in `answers` (the walk's `_Progress`) until the walk ends, so `_list`
    uses this for such an adapter only. A request that is not a plain read,
    or whose arguments cannot be told apart, is always sent.
    """

    def call(method: str, path: str, **kwargs: Any) -> Any:
        if method != READ_METHOD:
            return api(method, path, **kwargs)
        try:
            key = json.dumps([path, kwargs], sort_keys=True)
        except (TypeError, ValueError):
            return api(method, path, **kwargs)
        if key not in answers:
            answers[key] = api(method, path, **kwargs)
        return answers[key]

    return call


class ProposalListing:
    """The kept listings, the job that refreshes them, and the read interface."""

    def __init__(
        self,
        *,
        registry: Any,
        transport_for: Callable[[Any, str], Any],
        managed_repositories: Callable[[], Iterable[str]],
        budget: forge_budget.ForgeBudget | None = None,
        interval: float = LISTING_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        # The read credential's transport, counted by the budget: the one the
        # readings sweep reads through, never the write credential's.
        self._transport_for = transport_for
        self._managed = managed_repositories
        self._budget = budget
        self._interval = interval
        # `clock` is epoch time, for the read time an answer carries and a
        # hold's retry time. `monotonic` measures ages and the pass.
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        # The repositories that answer `none`: (reason, when first
        # counted so, in epoch seconds). Built again after a start.
        self._none: dict[str, tuple[str, float]] = {}
        # How many repositories the last pass found managed, and whether the
        # list above was past `none_bound` of them when last looked at: the
        # log says so once each time that changes.
        self._managed_count = 0
        self._none_exceeded = False
        # How many times `read` answered a repository unknown, by reason,
        # since the start.
        self._unknown_answers = dict.fromkeys(UNKNOWN_REASONS, 0)
        # The pass in progress: the repositories still to refresh, in order.
        # A held pass goes on from them: the walk a hold stopped first
        # (`_progress`), then the rest in this order.
        self._pending: deque[str] | None = None
        self._pass_started: float | None = None
        # The retry time of a held pass when the forge itself asked for the
        # wait; None when the budget holds the pass, or nothing does.
        self._forge_asked_until: float | None = None
        # The listing walk a hold stopped, of one pending repository; None when
        # the pass is not held or the hold stopped no walk.
        self._progress: _Progress | None = None
        # How long the next rate-limit refusal that names no time waits: it
        # grows while such refusals come in a row and starts again once a
        # refresh ends in any other way.
        self._untimed_wait = HELD_RETRY_SECONDS
        self._last_overrun = 0.0
        # When a pass first could not start because the managed list was
        # unreadable; None once a pass starts.
        self._unstarted_since: float | None = None
        self._running = threading.Lock()
        self._stop = threading.Event()
        self._nameless_logged = False
        # The credentials that could not name themselves in the pass being
        # walked: each is asked once a pass, whatever it serves.
        self._nameless: set[Any] = set()
        # The login each read credential acts as, by the quota it spends: the
        # forge's host and scope, which is one credential. Asked once.
        self._logins: dict[forge_budget.QuotaKey, str] = {}
        # The forge hosts whose combined request failed in the pass being
        # walked, for another reason than a rate limit: their repositories
        # are listed one by one until the next pass asks again.
        self._uncombined: set[str] = set()

    # ---- the timer -----------------------------------------------------

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name=THREAD_NAME, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            retry_at = None
            try:
                retry_at = self.run_pass()
            except Exception:  # noqa: BLE001 -- the timer outlives any one pass
                LOGGER.exception("proposal listing: the refresh pass failed")
                self._pending = None
                self._drop_progress()
            self._stop.wait(self._wait(retry_at))

    def _wait(self, retry_at: float | None) -> float:
        """Seconds until the pass goes on (held) or the next one is due.

        A pass the budget holds is looked at again within one interval: the
        budget refuses it again without a forge call if it is still held. A
        wait the forge itself asked for is kept whole, up to the budget's
        longest hold: nothing else stands between a first refresh and the
        forge, so going on sooner would ask the forge before its time.
        """
        if retry_at is not None:
            wait = max(retry_at - self._clock(), HELD_RETRY_MIN_SECONDS)
            if retry_at == self._forge_asked_until:
                return min(wait, forge_budget.MAX_HOLD_SECONDS)
            return min(wait, self._interval)
        started = self._pass_started
        if started is None:
            return self._interval
        return max(self._interval - (self._monotonic() - started), HELD_RETRY_MIN_SECONDS)

    def run_pass(self) -> float | None:
        """Refresh on from the saved position.

        None when the pass reached its end (or another is running); else the
        epoch second the held call may be tried again, with the position kept.
        """
        if not self._running.acquire(blocking=False):
            return None
        try:
            return self._walk()
        finally:
            self._running.release()

    def _walk(self) -> float | None:
        self._forge_asked_until = None
        if self._pending is None:
            self._pass_started = self._monotonic()
            self._nameless.clear()
            self._uncombined.clear()
            try:
                managed = sorted(self._managed())
            except Exception as exc:  # noqa: BLE001 -- an unreadable list is no pass
                LOGGER.warning("proposal listing skipped: managed repositories unreadable type=%s", type(exc).__name__)
                if self._unstarted_since is None:
                    self._unstarted_since = self._pass_started
                return None
            self._unstarted_since = None
            self._drop_progress()
            self._evict(managed)
            self._pending = deque(managed)
        else:
            # A held pass going on: the managed list may have changed while it
            # waited, and a repository no longer on it is not read.
            try:
                managed = sorted(self._managed())
            except Exception as exc:  # noqa: BLE001 -- an unreadable list reads no repository
                LOGGER.warning("proposal listing held: managed repositories unreadable type=%s", type(exc).__name__)
                return self._clock() + HELD_RETRY_SECONDS
            keep = set(managed)
            if self._progress is not None and self._progress.key not in keep:
                self._drop_progress()
            self._evict(managed)
            self._pending = deque(key for key in self._pending if key in keep)
        # The walk a hold stopped goes on first, from the page it stopped at:
        # a combined request sent before it would put another walk in its place.
        held = self._progress.key if self._progress is not None else None
        if held is not None and held in self._pending:
            retry_at = self._refresh_pending(held)
            if retry_at is not None:
                return retry_at
        retry_at = self._combined()
        if retry_at is not None:
            return retry_at
        while self._pending:
            retry_at = self._refresh_pending(self._pending[0])
            if retry_at is not None:
                return retry_at
        self._pending = None
        self._finish_pass()
        return None

    def _refresh_pending(self, key: str) -> float | None:
        """Refresh one pending repository on its own, and take it off the pass unless the call was held."""
        retry_at = self._refresh(key)
        if retry_at is None:
            self._untimed_wait = HELD_RETRY_SECONDS
            self._pending.remove(key)
        return retry_at

    # ---- the combined request ------------------------------------------

    @staticmethod
    def _combined_size(forge: Any) -> int:
        """How many repositories one combined request of `forge` names for open proposals; 0 when it has none."""
        sizes = getattr(forge, BATCH_SIZES_ATTR, None)
        size = sizes.get(COMBINED_SHAPE) if isinstance(sizes, Mapping) else None
        return size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0

    def _combined(self) -> float | None:
        """Refresh the pending repositories of every forge that has a combined request for open proposals.

        Each forge's repositories are asked in requests of at most its
        declared size, in the pass's order. A repository a request answers
        whole is stored and leaves the pass. One it does not (it may hold
        more rows than were asked, or the forge has no answer for it) is
        listed on its own at once, so its missing or forbidden answer, its
        paging and its failure are the listing's. A request that fails for
        another reason than a rate limit leaves its repositories pending and
        ends the forge's combined requests for this pass: the walk lists them
        one by one. A retry time when a request or a listing was rate-limited
        or held: nothing more is asked in this run.
        """
        # One group a credential: a request is sent on its first repository's.
        groups: dict[tuple[int, forge_budget.QuotaKey], tuple[Any, list[tuple[str, str]]]] = {}
        for key in self._pending or ():
            try:
                forge, path = self._resolve(key)
            except Exception:  # noqa: BLE001 -- the repository's own refresh says why
                continue
            if not self._combined_size(forge) or _host(forge) in self._uncombined:
                continue
            credential = (id(forge), forge_budget.quota_key(forge, path))
            groups.setdefault(credential, (forge, []))[1].append((key, path))
        for forge, members in groups.values():
            size = self._combined_size(forge)
            for start in range(0, len(members), size):
                if _host(forge) in self._uncombined:
                    break
                retry_at, alone = self._refresh_combined(forge, members[start : start + size])
                if retry_at is not None:
                    return retry_at
                for key in alone:
                    retry_at = self._refresh_pending(key)
                    if retry_at is not None:
                        return retry_at
        return None

    def _refresh_combined(self, forge: Any, members: list[tuple[str, str]]) -> tuple[float | None, list[str]]:
        """Ask one combined request for `members` (`(key, path)`), and store every repository it answers whole.

        A retry time when the request was rate-limited or held, with every
        repository left as it was. Else the repositories to list on their own
        now; one the request stored has left the pass, and after a request
        that failed all of them stay pending.
        """
        host = _host(forge)
        lead_key, lead_path = members[0]
        walks: list[tuple[str, str, _Entry, _Progress]] = []
        with self._lock:
            for key, path in members:
                entry = self._entries.setdefault(key, _Entry())
                # As in `_refresh`: a proposal the broker opens from here is
                # kept beside the request, whatever its answer holds.
                entry.scope = self.scope(forge, path)
                entry.opened = []
                walks.append((key, path, entry, _Progress(key, self._clock(), self._monotonic())))
            first = all(entry.rows is None and not entry.attempted for _, _, entry, _ in walks)
        transport = None
        try:
            with self._named(self._job(first, forge, lead_path)):
                transport = self._transport_for(forge, lead_path)
                ask = getattr(transport, GRAPHQL_ATTR, None)
                if not callable(ask):
                    raise ForgeUnsupported(COMBINED_NOT_SENT)
                login = self._login(lead_key, forge, lead_path, transport)
                query = batch_query({QUERY_SHAPE_FIELD: COMBINED_SHAPE, QUERY_ROWS_FIELD: COMBINED_ROWS})
                query[AUTHOR_FIELD] = login
                found = forge.batch_list(ask, [path for _, path in members], query)
        except Exception as exc:  # noqa: BLE001 -- a combined request never ends the pass
            self._end_combined(walks)
            if isinstance(exc, WorkspaceError) and exc.fields.get(CODE_FIELD) == RATE_LIMITED_CODE:
                return self._retry_at(exc, transport), []
            self._uncombine(host, exc)
            if isinstance(exc, IdentityUnknown):
                # The credential was asked here, so the request's first
                # repository ends as its own listing would have: one failure,
                # with the one warning a pass (`_failed` writes none for a
                # credential already said nameless). The rest fail without a line.
                self._failed(lead_key, walks[0][2], exc)
                self._pending.remove(lead_key)
            return None, []
        self._untimed_wait = HELD_RETRY_SECONDS
        alone: list[str] = []
        unreadable = False
        for key, path, entry, progress in walks:
            try:
                rows = self._combined_rows(found.get(path) if isinstance(found, dict) else None, login)
            except _CombinedUnreadable:
                unreadable, rows = True, None
            if rows is None:
                with self._lock:
                    entry.opened = None
                alone.append(key)
                continue
            self._store(key, entry, rows, login, self.scope(forge, path), progress)
            self._pending.remove(key)
        if unreadable:
            self._uncombine(host, _CombinedUnreadable())
        return None, alone

    def _end_combined(self, walks: list[tuple[str, str, _Entry, _Progress]]) -> None:
        """A combined request ended with no answer: no refresh of its repositories is in flight."""
        with self._lock:
            for _, _, entry, _ in walks:
                entry.opened = None

    def _uncombine(self, host: str, exc: Exception) -> None:
        """The combined request of the forge at `host` failed: its repositories are listed one by one for the rest of the pass.

        A credential that cannot name itself is not logged here: the caller
        ends the request's first repository as a failed refresh, which writes
        the pass's one warning for it.
        """
        self._uncombined.add(host)
        if isinstance(exc, IdentityUnknown):
            return
        LOGGER.warning(
            "proposal listing: the combined request to %s failed type=%s code=%s, so its repositories are listed "
            "one by one until the next pass",
            host,
            type(exc).__name__,
            exc.fields.get(CODE_FIELD) if isinstance(exc, WorkspaceError) else "",
        )

    @staticmethod
    def _combined_rows(answer: Any, login: str) -> list[dict[str, Any]] | None:
        """The install's own rows of one repository's combined answer; None when its own listing must be read.

        None for a repository the forge has no answer for (`BATCH_MISSING`:
        its listing says whether it is missing or forbidden) and for one that
        answered as many rows as were asked, which may hold more. An answer
        that is not the promised shape raises. The author is compared here
        as in `_list`, whatever the forge filtered on.
        """
        if not isinstance(answer, dict):
            raise _CombinedUnreadable()
        if answer.get(BATCH_MISSING) is True:
            return None
        items = answer.get(COMBINED_ROWS_FIELD)
        if not isinstance(items, list):
            raise _CombinedUnreadable()
        if answer.get(COMBINED_COMPLETE_FIELD) is not True:
            return None
        install = _login_key(login)
        rows: list[dict[str, Any]] = []
        seen: set[int] = set()
        for item in items:
            if not isinstance(item, dict) or not _valid_number(item.get(NUMBER_FIELD)):
                raise _CombinedUnreadable()
            if item[NUMBER_FIELD] in seen:
                continue
            seen.add(item[NUMBER_FIELD])
            if _login_key(str(item.get(AUTHOR_FIELD) or "")) == install:
                rows.append(_row(item))
        return rows

    def _finish_pass(self) -> None:
        took = self._monotonic() - (self._pass_started or 0.0)
        self._last_overrun = max(0.0, took - self._interval)
        if self._last_overrun:
            LOGGER.info(
                "proposal listing: the pass finished %.0f seconds behind its %.0f-second timer",
                self._last_overrun,
                self._interval,
            )

    def _evict(self, managed: list[str]) -> None:
        keep = set(managed)
        with self._lock:
            for key in [key for key in self._entries if key not in keep]:
                del self._entries[key]
                if self._none.pop(key, None) is not None:
                    self._log_left_none(key, NONE_LEFT_UNMANAGED)
            self._managed_count = len(managed)
            self._note_bound()

    def _log_left_none(self, key: str, why: str) -> None:
        """One warning for a repository that left the none-list; under the lock, before `_note_bound`.

        Past the bound it answered unknown, so the line does not say it
        counted.
        """
        if self._none_exceeded:
            LOGGER.warning("proposal listing: %s no longer answers unknown for having no listing: %s", key, why)
        else:
            LOGGER.warning("proposal listing: %s is no longer counted at its last known open proposals: %s", key, why)

    def _none_and_bound(self, managed: list[str] | None) -> tuple[int, int]:
        """How many repositories answer `none`, and the most that may; under the lock.

        `managed` is the managed list a read answers from: the repositories
        still on it are counted, against that list's bound, as the read's own
        answer counts them. The refresh passes None: every repository on the
        none-list, against the bound of the list its pass last read (`_evict`).
        """
        if managed is None:
            return len(self._none), none_bound(self._managed_count)
        return sum(1 for key in managed if key in self._none), none_bound(len(managed))

    def _note_bound(self, managed: list[str] | None = None) -> None:
        """Log once when the repositories that answer `none` go past the bound, and once when they come back; under the lock.

        `managed` as in `_none_and_bound`.
        """
        count, bound = self._none_and_bound(managed)
        exceeded = count > bound
        if exceeded == self._none_exceeded:
            return
        self._none_exceeded = exceeded
        if exceeded:
            LOGGER.warning(
                "proposal listing: %d repositories have no listing, more than the %d that may be counted at their "
                "last known open proposals: each answers unknown",
                count,
                bound,
            )
        else:
            LOGGER.warning(
                "proposal listing: %d repositories have no listing, within the %d that may be counted at their "
                "last known open proposals: each is counted that way again",
                count,
                bound,
            )

    def _drop_progress(self) -> None:
        """Forget the held walk, and the proposals kept beside it."""
        progress, self._progress = self._progress, None
        if progress is None:
            return
        with self._lock:
            entry = self._entries.get(progress.key)
            if entry is not None:
                entry.opened = None

    # ---- one refresh ---------------------------------------------------

    def _refresh(self, key: str) -> float | None:
        """Refresh one repository; a retry time when the call was rate-limited or held."""
        with self._lock:
            entry = self._entries.setdefault(key, _Entry())
            first = entry.rows is None and not entry.attempted
        # The walk a hold stopped goes on; any other starts from the first page.
        progress, self._progress = self._progress, None
        if progress is None or progress.key != key:
            progress = _Progress(key, self._clock(), self._monotonic())
            with self._lock:
                entry.opened = None
        transport = None
        try:
            forge, path = self._resolve(key)
            with self._lock:
                # From here a proposal the broker opens in this repository is
                # kept beside the walk, whatever the walk's own list holds. A
                # walk going on after a hold keeps the ones opened meanwhile.
                entry.scope = self.scope(forge, path)
                if entry.opened is None:
                    entry.opened = []
            with self._named(self._job(first, forge, path)):
                transport = self._transport_for(forge, path)
                login = self._login(key, forge, path, transport)
                try:
                    rows = self._list(forge, transport.api, path, login, progress)
                except WorkspaceError as exc:
                    if exc.fields.get(CODE_FIELD) in REFUSED_CODES:
                        self._refused(key, entry, connection_state(exc))
                        return None
                    raise
        except Exception as exc:  # noqa: BLE001 -- one repository never ends the pass
            if isinstance(exc, WorkspaceError) and exc.fields.get(CODE_FIELD) == RATE_LIMITED_CODE:
                # Not a failure: the repository stays as it was and its walk
                # goes on from the page it stopped at.
                self._progress = progress
                return self._retry_at(exc, transport)
            with self._lock:
                entry.opened = None
            self._failed(key, entry, exc)
            return None
        self._store(key, entry, rows, login, self.scope(forge, path), progress)
        return None

    def _retry_at(self, exc: WorkspaceError, transport: Any) -> float:
        """The epoch second a rate-limited or held call may be tried again.

        The broker's hold names it. A refusal by the forge itself waits what
        the forge asked (`_forge_wait`), and the pass keeps that wait whole.
        """
        retry_at = exc.fields.get(RETRY_AT_FIELD)
        if isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool):
            return float(retry_at)
        self._forge_asked_until = self._clock() + self._forge_wait(transport)
        return self._forge_asked_until

    @staticmethod
    def _asked_wait(transport: Any) -> float | None:
        """The wait a rate-limit refusal asked for (the transport's `retry_after`); None when it named none."""
        read = getattr(transport, "retry_after", None)
        try:
            asked = read() if callable(read) else None
        except Exception:  # noqa: BLE001 -- an unreadable wait is an unknown one
            asked = None
        if not isinstance(asked, (int, float)) or isinstance(asked, bool) or not asked > 0:
            return None
        return float(asked)

    @classmethod
    def _refusal_wait(cls, transport: Any, untimed: float = HELD_RETRY_SECONDS) -> float:
        """Seconds until a refresh the forge itself refused for rate limit is tried again.

        What the refusal asked for, never less than the pass's own retry and
        never more than the budget's longest hold. The budget does not hold
        priority 1, so a first refresh has only this wait between it and the
        forge. A refusal that named no time waits `untimed`.
        """
        asked = cls._asked_wait(transport)
        if asked is None:
            return untimed
        return min(max(asked, HELD_RETRY_SECONDS), forge_budget.MAX_HOLD_SECONDS)

    def _forge_wait(self, transport: Any) -> float:
        """`_refusal_wait`, with each refusal in a row that named no time waiting longer than the one before."""
        if self._asked_wait(transport) is not None:
            return self._refusal_wait(transport)
        wait = self._untimed_wait
        self._untimed_wait = min(wait * UNTIMED_REFUSAL_GROWTH, forge_budget.MAX_HOLD_SECONDS)
        return wait

    def _store(
        self,
        key: str,
        entry: _Entry,
        rows: list[dict[str, Any]],
        login: str,
        scope: tuple[str, str],
        progress: _Progress,
    ) -> None:
        """The forge returned the list: it is the repository's listing.

        A proposal the broker opened while the list was being read is kept
        with it: the forge may have been asked before the proposal existed.
        The listing's read time is when its walk began, so a walk a hold
        stretched is never passed off as newer than its first page.
        """
        with self._lock:
            listed = {row[NUMBER_FIELD] for row in rows}
            rows = [*rows, *(row for row in entry.opened or () if row[NUMBER_FIELD] not in listed)]
            entry.opened = None
            if entry.rows is None or _marks(entry.rows) != _marks(rows):
                entry.changes += 1
            entry.rows = tuple(rows)
            entry.last_known = ()
            entry.read_at, entry.read_tick = progress.started_at, progress.started_tick
            entry.failures = 0
            entry.refused = False
            entry.attempted = True
            entry.refreshed = True
            entry.login = login
            entry.scope = scope
            entry.connection = (CONNECTION_OK, self._clock())
            was_too_many, entry.too_many = entry.too_many, 0
            self._note_none(key, entry)
        if was_too_many:
            self._log_readable_again(key)

    def _refused(self, key: str, entry: _Entry, connection: str) -> None:
        """The forge refused the repository as missing or not readable: not a failure, and no listing.

        The rows of the listing it had stay as its last known ones.
        `connection` is the connection state the refusal stands for.
        """
        with self._lock:
            entry.connection = (connection, self._clock())
            entry.opened = None
            self._end_listing(entry)
            entry.failures = 0
            entry.refused = True
            entry.attempted = True
            entry.refreshed = False
            was_too_many, entry.too_many = entry.too_many, 0
            self._note_none(key, entry)
        if was_too_many:
            self._log_readable_again(key)

    def _failed(self, key: str, entry: _Entry, exc: Exception) -> None:
        """No usable answer: one more failure in a row.

        A listing is kept, until it is older than
        `KEPT_LISTING_MAX_AGE_SECONDS` and this is at least the
        `NONE_FAILED_REFRESHES`-th failure in a row: then the listing ends,
        its rows stay as the last known ones, and the repository joins the
        ones counted at what the broker last knew. A read that finds it that
        old before the next failure ends it the same way (`read`).
        """
        if isinstance(exc, _TooManyOpen):
            self._too_many(key, entry, exc.limit)
            return
        with self._lock:
            entry.attempted = True
            entry.refreshed = False
            entry.failures += 1
            failures = entry.failures
            if entry.rows is None:
                entry.refused = False
            else:
                self._end_if_too_old(key, entry, self._monotonic())
            self._note_none(key, entry)
            if isinstance(exc, _Unreadable):
                # The forge answered with a credential it accepted; the answer's shape is no connection fault.
                entry.connection = (CONNECTION_OK, self._clock())
            elif not isinstance(exc, IdentityUnknown):
                entry.connection = (connection_state(exc), self._clock())
        if isinstance(exc, _StillNameless):
            # Said once this pass, for the first repository on the credential.
            return
        LOGGER.warning(
            "proposal listing: %s was not refreshed type=%s code=%s failures=%s",
            key,
            type(exc).__name__,
            exc.fields.get(CODE_FIELD) if isinstance(exc, WorkspaceError) else "",
            failures,
        )

    def _too_many(self, key: str, entry: _Entry, limit: int) -> None:
        """More open pull requests than the walk reads to their end: a listing is kept, and it is no failed refresh.

        The forge answered, so the failures in a row start again. One warning
        when it starts, not one a refresh.
        """
        with self._lock:
            entry.attempted = True
            entry.refreshed = False
            entry.refused = False
            entry.failures = 0
            entry.connection = (CONNECTION_OK, self._clock())
            was_too_many, entry.too_many = entry.too_many, limit
            self._note_none(key, entry)
        if not was_too_many:
            LOGGER.warning(
                "proposal listing: %s has more open pull requests than the listing can read to their end "
                "(its limit is %d or fewer, depending on the forge's page size), so the install's open proposals in it are not listed (reason=%s); "
                "the other repositories are listed as before",
                key,
                limit,
                REASON_TOO_MANY_OPEN,
            )

    def _end_if_too_old(self, key: str, entry: _Entry, tick: float) -> bool:
        """End a listing kept through `NONE_FAILED_REFRESHES` failures in a row or more once it is older than the count accepts.

        Under the lock, and before the line `_note_none` writes for the list
        the repository joins. Whether the listing ended.
        """
        if entry.rows is None or entry.failures < NONE_FAILED_REFRESHES or entry.too_many:
            return False
        age = tick - entry.read_tick
        if not age > KEPT_LISTING_MAX_AGE_SECONDS:
            return False
        self._end_listing(entry)
        LOGGER.warning(
            "proposal listing: %s kept listing was read %.0f seconds ago, longer than the %.0f the "
            "incident count accepts, and its last %d refreshes failed: the listing ends and its rows "
            "stay as the last known ones",
            key,
            age,
            KEPT_LISTING_MAX_AGE_SECONDS,
            entry.failures,
        )
        return True

    @staticmethod
    def _end_listing(entry: _Entry) -> None:
        """The repository has no listing from here; the rows it had are its last known ones. Under the lock."""
        if entry.rows is not None:
            entry.last_known = entry.rows
        entry.rows = None

    @staticmethod
    def _log_readable_again(key: str) -> None:
        LOGGER.warning("proposal listing: %s no longer has more open pull requests than the listing can read", key)

    def _note_none(self, key: str, entry: _Entry, managed: list[str] | None = None) -> None:
        """Keep the list of repositories that answer `none` in step with `entry`; under the lock.

        One warning when a repository enters the list and one when it leaves;
        one more when the list goes past its bound or comes back within it.
        A repository whose reason changes stays on it from its first time, and
        so does one that still has no listing after a refresh that failed: it
        leaves when it is listed, or has too many open pull requests to read.
        A read that ends a listing passes the `managed` list it answers from,
        so its lines agree with its answer (`_none_and_bound`).
        """
        if entry.refused:
            reason = REASON_NOT_FOUND
        elif entry.rows is None and entry.failures >= NONE_FAILED_REFRESHES and not entry.too_many:
            # A repository with too many open pull requests to read holds
            # some the broker cannot name: it never answers `none`.
            reason = REASON_FAILED_REFRESHES
        else:
            reason = ""
        known = self._none.get(key)
        if not reason:
            if known is None or (entry.rows is None and not entry.too_many):
                return
            del self._none[key]
            self._log_left_none(key, NONE_LEFT_TOO_MANY if entry.too_many else NONE_LEFT_LISTED)
            self._note_bound()
            return
        if known is None:
            self._none[key] = (reason, self._clock())
            count, bound = self._none_and_bound(managed)
            if count > bound:
                # Past the bound it answers unknown: the log must not say it is counted.
                LOGGER.warning("proposal listing: %s has no listing and answers unknown reason=%s", key, reason)
            else:
                LOGGER.warning(
                    "proposal listing: %s is now counted at its last known open proposals (%d) reason=%s",
                    key,
                    len(entry.last_known),
                    reason,
                )
            self._note_bound(managed)
        elif known[0] != reason:
            self._none[key] = (reason, known[1])

    def _job(self, first: bool, forge: Any, path: str) -> str:
        """The job a refresh is counted under.

        The first refresh of a repository after a start is priority 1 (no job
        name) while the forge reports more quota left than the reserve, so the
        first pass never spends the reserve. Every other refresh is the
        listing's own job.
        """
        if first and self._budget is not None and self._budget.above_reserve(forge_budget.quota_key(forge, path)):
            return forge_budget.JOB_NONE
        return forge_budget.JOB_PROPOSAL_LISTING

    @contextlib.contextmanager
    def _named(self, job: str) -> Iterator[None]:
        if self._budget is None:
            yield
            return
        with self._budget.named(job):
            yield

    def _resolve(self, key: str) -> tuple[Any, str]:
        """The forge and path a managed key names, as the readings sweep resolves one."""
        provider, separator, locator = key.partition(MANAGED_KEY_SEPARATOR)
        if not separator:
            provider, locator = "", key
        forge, path = self._registry.resolve(locator)
        if provider and forge.name != provider:
            raise ForgeUnsupported(f"{key} is registered as {provider!r}, and {_host(forge)} is served by {forge.name!r}")
        return forge, path

    def _login(self, key: str, forge: Any, path: str, transport: Any) -> str:
        """The login the read credential acts as, asked once per credential.

        Kept by the quota the credential spends (`forge_budget.quota_key`),
        for as long as the broker runs. A credential that cannot name itself
        raises: no proposal can then be told to be the install's own, and the
        refresh fails. It is asked once a pass: the pass's other repositories
        on that credential fail without another identity call, and the next
        pass asks again.
        """
        credential = forge_budget.quota_key(forge, path)
        with self._lock:
            known = self._logins.get(credential)
        if known:
            return known
        if credential in self._nameless:
            raise _StillNameless(_host(forge))
        ask = getattr(forge, "whoami", None)
        login = ask(transport.api) if callable(ask) else None
        if login is None:
            login = transport.whoami()
        login = (login or "").strip()
        if not login:
            if not self._nameless_logged:
                self._nameless_logged = True
                LOGGER.info("proposal listing: the credential for %s cannot name itself, so its proposals are not listed", key)
            self._nameless.add(credential)
            raise IdentityUnknown(_host(forge))
        with self._lock:
            self._logins[credential] = login
        return login

    @staticmethod
    def _list(
        forge: Any, api: Callable[..., Any], path: str, login: str, progress: _Progress | None = None
    ) -> list[dict[str, Any]]:
        """Every open proposal `login` authored, read to the end of the listing.

        The author is compared here: the listing of open proposals takes no
        author filter on every forge, and the walk goes to the end either way.
        For an adapter that reads its early forge pages again for every
        page asked (`list_rereads_pages`), one walk sends an identical read to
        the forge once (`_once`). For every other adapter each page is asked
        once anyway, and no forge page is kept past its translation.

        `progress` is the walk's position: it starts from `progress.page` and
        moves it on after each page read whole, so a walk a refusal stops
        (the exception leaves here) goes on from that page when called again
        with the same `progress`.
        """
        if progress is None:
            progress = _Progress("", 0.0, 0.0)
        if getattr(forge, LIST_REREADS_PAGES_ATTR, False):
            api = _once(api, progress.answers)
        install = _login_key(login)
        rows, seen = progress.rows, progress.seen
        while progress.page <= LISTING_MAX_PAGES:
            page = progress.page
            answer = forge.proposal_list(
                api,
                path,
                {LIST_STATE_FIELD: OPEN_PROPOSAL_STATE, LIST_LIMIT_FIELD: MAX_PAGE_SIZE, LIST_PAGE_FIELD: page},
            )
            if not isinstance(answer, dict) or not isinstance(answer.get(PROPOSALS_FIELD), list):
                raise _Unreadable()
            before = len(seen)
            for item in answer[PROPOSALS_FIELD]:
                if not isinstance(item, dict) or not _valid_number(item.get(NUMBER_FIELD)):
                    raise _Unreadable()
                if item[NUMBER_FIELD] in seen:
                    continue
                seen.add(item[NUMBER_FIELD])
                if _login_key(str(item.get(AUTHOR_FIELD) or "")) == install:
                    rows.append(_row(item))
            progress.page = page + 1
            if not answer.get(TRUNCATED_FIELD):
                return rows
            cap = answer.get(LIST_CAP_FIELD)
            if _valid_number(cap) and cap > 0:
                # The adapter stopped at its own page cap: no page of this
                # listing reaches the end.
                raise _TooManyOpen(cap)
            if len(seen) == before:
                # A page that says more remain and adds nothing: a server that
                # ignores the page number. The walk cannot reach the end.
                raise _Unreadable()
        raise _TooManyOpen(LISTING_MAX_PAGES * MAX_PAGE_SIZE)

    # ---- what the broker itself changes --------------------------------

    def opened(self, forge: Any, path: str, proposal: Any) -> None:
        """Add a proposal the broker just opened to its repository's kept listing.

        To a repository that has a listing, and to one whose refresh is in
        flight, so the list that refresh stores holds it too. A repository
        with no listing keeps it among its last known rows, which it is
        counted at while it answers `none`; its next refresh that succeeds
        reads it whole. A managed repository no refresh has reached yet (the
        pass after a start has not come to it, or it joined the managed list
        since the last pass) keeps it the same way. The listing's read time
        does not move.
        """
        if not isinstance(proposal, dict) or not _valid_number(proposal.get(NUMBER_FIELD)):
            return
        scope = self.scope(forge, path)
        row = _row(proposal)
        with self._lock:
            found = False
            for entry in self._entries.values():
                if entry.scope != scope:
                    continue
                found = True
                self._add_opened(entry, row)
        if found:
            return
        try:
            managed = sorted(self._managed())
        except Exception:  # noqa: BLE001 -- with no managed list the row is not kept; the next refresh that succeeds lists the proposal
            return
        with self._lock:
            for key in managed:
                entry = self._entries.get(key)
                # An entry whose scope is set is this repository's when a
                # refresh reached it between the two locked sections.
                if self._scope_of(key, entry or _Entry()) != scope:
                    continue
                entry = self._entries.setdefault(key, _Entry())
                entry.scope = scope
                self._add_opened(entry, row)

    @staticmethod
    def _add_opened(entry: _Entry, row: dict[str, Any]) -> None:
        """Put one opened proposal's row with what `entry` holds; under the lock."""
        if entry.opened is not None:
            entry.opened.append(dict(row))
        if entry.rows is None:
            if all(kept[NUMBER_FIELD] != row[NUMBER_FIELD] for kept in entry.last_known):
                entry.last_known = (*entry.last_known, dict(row))
        elif all(kept[NUMBER_FIELD] != row[NUMBER_FIELD] for kept in entry.rows):
            entry.rows = (*entry.rows, row)
            entry.changes += 1

    # ---- the read interface --------------------------------------------

    @staticmethod
    def scope(forge: Any, path: str) -> tuple[str, str]:
        """What `read` takes to answer one repository: the forge's host and the casefolded path."""
        return (_host(forge), path.casefold())

    def read(self, max_age: float | None = None, scope: tuple[str, str] | None = None) -> dict[str, Any]:
        """Every managed repository's kept listing, each with the time it was read.

        `max_age` is the oldest listing, in seconds, the caller accepts; None
        accepts any age. `scope` (`(forge host, casefolded path)`) answers one
        repository. An unreadable managed list is refused, never answered as
        an empty one. Every repository a forge serves answers with its `path`,
        the forge's own name for it, casefolded. A repository answers:

        - `state: "listed"` with `readAt`, `age`, `login` and `proposals`; a
          listing kept through failed refreshes also carries `failures`,
          how many in a row; a
          listing kept from before the repository grew past what a refresh
          reads also carries `reason: "too_many_open"`, `limit` and `detail`,
          since no refresh replaces its rows;
        - `state: "none"` with a `reason`, `since` and `proposals`: it has no
          listing (`NONE_REASONS`) and is counted at these rows, the last the
          broker knew: its last listing's and those of the proposals the
          broker opened in it since, whatever their age; a
          repository never listed since the start has only the latter;
        - `state: "unknown"` with a `reason` and no rows: not listed yet
          since the broker started (`never_listed`), with no listing because
          the refreshes tried so far failed (`read_failed`, with `failures`),
          listed longer ago than `max_age`, or holding more open pull
          requests than a refresh reads to their end (`too_many_open`, with
          the `limit` the refresh reads; it never answers `none`).
          `never_listed`, `read_failed` and `too_many_open` carry a `detail`
          sentence.

        `countedNone` is the list of repositories answered `none`,
        each with its reason and the time it was first counted so, and
        `noneBound` the most that may be (`none_bound`). Past the bound
        `noneBoundExceeded` is true and those repositories answer `unknown`.

        A listing kept through `NONE_FAILED_REFRESHES` failed refreshes in a
        row or more that this read finds older than
        `KEPT_LISTING_MAX_AGE_SECONDS` ends here, as it would at the next
        failed refresh, whatever `max_age` and `scope` are: the repository
        answers `none` from this read on, and never `too_old` in between.
        """
        try:
            managed = sorted(self._managed())
        except Exception as exc:  # noqa: BLE001 -- an unreadable list is a fault, not an empty answer
            raise WorkspaceError(
                "the managed repository list is unavailable",
                status=MANAGED_UNAVAILABLE_STATUS,
                code=MANAGED_UNAVAILABLE_CODE,
            ) from exc
        tick = self._monotonic()
        answers = []
        bound = none_bound(len(managed))
        with self._lock:
            for key in managed:
                entry = self._entries.get(key)
                if entry is not None and self._end_if_too_old(key, entry, tick):
                    self._note_none(key, entry, managed)
            counted = [
                {REPOSITORY_FIELD: key, REASON_FIELD: self._none[key][0], SINCE_FIELD: _stamp(self._none[key][1])}
                for key in managed
                if key in self._none
            ]
            exceeded = len(counted) > bound
            for key in managed:
                entry = self._entries.get(key) or _Entry()
                if scope is not None and self._scope_of(key, entry) != scope:
                    continue
                answer = self._answer(key, entry, tick, max_age, None if exceeded else self._none.get(key))
                if answer[STATE_FIELD] == STATE_UNKNOWN:
                    self._unknown_answers[answer[REASON_FIELD]] += 1
                answers.append(answer)
        return {
            INTERVAL_FIELD: self._interval,
            REPOSITORIES_FIELD: answers,
            COUNTED_NONE_FIELD: counted,
            NONE_BOUND_FIELD: bound,
            NONE_BOUND_EXCEEDED_FIELD: exceeded,
        }

    def _scope_of(self, key: str, entry: _Entry) -> tuple[str, str] | None:
        if entry.scope is not None:
            return entry.scope
        try:
            forge, path = self._resolve(key)
        except Exception:  # noqa: BLE001 -- a key no forge serves matches no repository
            return None
        return self.scope(forge, path)

    def _answer(
        self, key: str, entry: _Entry, tick: float, max_age: float | None, none: tuple[str, float] | None
    ) -> dict[str, Any]:
        answer: dict[str, Any] = {REPOSITORY_FIELD: key}
        scope = self._scope_of(key, entry)
        if scope is not None:
            answer[PATH_FIELD] = scope[1]
        if entry.rows is None and entry.too_many:
            answer[STATE_FIELD] = STATE_UNKNOWN
            self._answer_too_many(answer, entry)
            return answer
        if entry.rows is None and none is not None:
            answer[STATE_FIELD] = STATE_NONE
            answer[REASON_FIELD] = none[0]
            answer[SINCE_FIELD] = _stamp(none[1])
            answer[PROPOSALS_FIELD] = [dict(row) for row in entry.last_known]
            return answer
        if entry.rows is None:
            answer[STATE_FIELD] = STATE_UNKNOWN
            answer[FAILURES_FIELD] = entry.failures
            if entry.refused:
                answer[REASON_FIELD] = REASON_NOT_FOUND
            elif entry.failures:
                answer[REASON_FIELD] = REASON_READ_FAILED
                answer[DETAIL_FIELD] = READ_FAILED_DETAIL % entry.failures
            else:
                answer[REASON_FIELD] = REASON_NEVER_LISTED
                answer[DETAIL_FIELD] = NEVER_LISTED_DETAIL
            return answer
        age = max(0.0, tick - entry.read_tick)
        answer[READ_AT_FIELD] = _stamp(entry.read_at)
        answer[AGE_FIELD] = int(age)
        if max_age is not None and age > max_age:
            answer[STATE_FIELD] = STATE_UNKNOWN
            if entry.too_many:
                self._answer_too_many(answer, entry)
            else:
                answer[REASON_FIELD] = REASON_TOO_OLD
            return answer
        answer[STATE_FIELD] = STATE_LISTED
        answer[LOGIN_FIELD] = entry.login
        answer[PROPOSALS_FIELD] = [dict(row) for row in entry.rows]
        if entry.failures:
            # Kept through that many failed refreshes: its age says nothing
            # about how current the rest of the answer is.
            answer[FAILURES_FIELD] = entry.failures
        if entry.too_many:
            # The rows are kept from before and no refresh replaces them.
            self._answer_too_many(answer, entry, TOO_MANY_OPEN_KEPT_DETAIL)
        return answer

    @staticmethod
    def _answer_too_many(answer: dict[str, Any], entry: _Entry, detail: str = TOO_MANY_OPEN_DETAIL) -> None:
        answer[REASON_FIELD] = REASON_TOO_MANY_OPEN
        answer[LIMIT_FIELD] = entry.too_many
        answer[DETAIL_FIELD] = detail % entry.too_many

    def signal(self, key: str, max_age: float) -> Signal | None:
        """What the readings sweep compares to tell whether `key`'s open proposals changed.

        The number and update time of every kept row, and the count of the
        times the kept rows changed: it differs from an earlier one when a
        proposal entered or left the install's open set or has a newer update
        time, and when one entered and left between the two, as a proposal
        the broker opened and the forge merged before the next refresh does.
        None when the listing confirms nothing: the
        managed key has no rows, they were read more than `max_age` seconds
        ago, or the last refresh that ended did not store its list.
        """
        tick = self._monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.rows is None or not entry.refreshed or tick - entry.read_tick > max_age:
                return None
            return Signal(entry.changes, _marks(entry.rows))

    def connection(self, key: str) -> tuple[str, float] | None:
        """How `key`'s last refresh that ended left its connection to the forge, and when.

        A `vcs_readings` connection state and epoch seconds, for the readings
        sweep, which with this listing on asks the forge about a repository far
        less often than the listing does. None for a repository no refresh has
        ended for. A refresh the forge refused for rate limit, one the budget
        held and one whose credential cannot name itself leave the last answer
        in place. The sweep reports those states only from calls of its own,
        so a repository it does not list keeps the state it had.
        """
        with self._lock:
            entry = self._entries.get(key)
            return entry.connection if entry is not None else None

    # ---- what an operator reads ----------------------------------------

    def oldest_age(self) -> float | None:
        """Seconds since the oldest kept listing was read; None when no repository has one."""
        tick = self._monotonic()
        with self._lock:
            ticks = [entry.read_tick for entry in self._entries.values() if entry.rows is not None]
        return max(0.0, tick - min(ticks)) if ticks else None

    def counted_none(self) -> dict[str, int]:
        """How many repositories have no listing and are on the `none` list, by reason (`NONE_REASONS`), whatever the bound."""
        with self._lock:
            reasons = [reason for reason, _ in self._none.values()]
        return {reason: reasons.count(reason) for reason in NONE_REASONS}

    def unknown_answers(self) -> dict[str, int]:
        """How many times `read` answered a repository unknown, by reason (`UNKNOWN_REASONS`), since the start."""
        with self._lock:
            return dict(self._unknown_answers)

    def lag(self) -> float:
        """How far the refresh is behind its timer, in seconds.

        While a pass runs past its interval, the time past it so far; while
        no pass can start because the managed list is unreadable, the time
        since the first pass that could not; else what the last finished pass
        overran by.
        """
        unstarted = self._unstarted_since
        if unstarted is not None:
            return max(self._last_overrun, self._monotonic() - unstarted, 0.0)
        started = self._pass_started
        if self._pending is not None and started is not None:
            return max(self._last_overrun, self._monotonic() - started - self._interval, 0.0)
        return self._last_overrun
