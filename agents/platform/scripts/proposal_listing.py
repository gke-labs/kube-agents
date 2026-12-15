"""The broker's shared listing of the install's open proposals.

`docs/designs/repository-scale.md`, sections 6.4 and 7. For each managed
repository the broker keeps the open proposals this install authored: number,
branch, source repository, labels and update time. One job refreshes them
every `LISTING_INTERVAL_SECONDS` through the forge-call budget
(`forge_budget`), and jobs that all ask "which proposals does the install have
open" read the kept answer in place of calling the forge.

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
repository has; a repository the forge refuses as missing or not readable has
no listing; a rate-limit refusal or a broker hold changes nothing and stops
the pass until the call may be tried again. A walk stopped that way keeps the
pages it has read (`_Progress`) and goes on from the next one, so a hold in
the middle of a long listing never sends it back to the first page.

One failure has its own reason (`REASON_TOO_MANY_OPEN`): the repository holds
more open pull requests than the walk reads to their end, because the forge's
adapter stopped at its page cap (`LIST_CAP_FIELD`) or the walk at its own
(`LISTING_MAX_PAGES`). The forge answered, so it is not counted as a failed
refresh, and it is logged once when it starts and once when it ends.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

import forge_budget
from providers import ForgeUnsupported, IdentityUnknown, LIST_CAP_FIELD, MAX_PAGE_SIZE, WorkspaceError
from vcs_broker import OPEN_PROPOSAL_STATE, _login_key

# The managed key's `provider:` separator and a forge's host, as the readings
# sweep spells them: the two walk the same list.
from vcs_readings import MANAGED_KEY_SEPARATOR, _host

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

# The forge's own refusal codes (`providers.errors`), never an HTTP status: a
# forge may answer a rate-limit refusal with the status of a forbidden one.
RATE_LIMITED_CODE = forge_budget.RATE_LIMITED_CODE
REFUSED_CODES = frozenset({"FORGE_NOT_FOUND", "FORGE_FORBIDDEN"})
CODE_FIELD = forge_budget.CODE_FIELD

# What a repository's answer says of its rows.
STATE_LISTED = "listed"
STATE_UNKNOWN = "unknown"
# Why a repository is unknown.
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

# The fields of an answer (`ProposalListing.read`) and of one of its rows.
INTERVAL_FIELD = "interval"
REPOSITORIES_FIELD = "repositories"
REPOSITORY_FIELD = "repository"
STATE_FIELD = "state"
REASON_FIELD = "reason"
READ_AT_FIELD = "readAt"
AGE_FIELD = "age"
LOGIN_FIELD = "login"
PROPOSALS_FIELD = "proposals"
FAILURES_FIELD = "failures"
DETAIL_FIELD = "detail"
LIMIT_FIELD = "limit"
ROW_FIELDS = ("number", "source", "sourceRepo", "labels", "updated")
NUMBER_FIELD = "number"
AUTHOR_FIELD = "author"
LABELS_FIELD = "labels"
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


class _Unreadable(Exception):
    """A listing answer that cannot be read whole."""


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

    # None until the repository is listed, and again when the forge refuses it.
    rows: tuple[dict[str, Any], ...] | None = None
    # When the rows were read: epoch seconds for the answer, and the broker's
    # monotonic clock for their age.
    read_at: float = 0.0
    read_tick: float = 0.0
    # Failed refreshes in a row while the repository has no listing.
    failures: int = 0
    # The forge's last answer refused the repository as missing or not readable.
    refused: bool = False
    # The last refresh found more open pull requests than the walk reads to
    # their end: the most rows it reads. 0 otherwise.
    too_many: int = 0
    # A refresh of this repository ended, in any way but a rate-limit refusal
    # or a hold, since the broker started.
    attempted: bool = False
    login: str = ""
    # (forge host, casefolded path), to find the entry of a proposal the broker opened.
    scope: tuple[str, str] | None = None
    # While a refresh of this repository is in flight: the rows of the
    # proposals the broker opened since it began, which its list may have
    # been read too early to hold. None when no refresh is in flight.
    opened: list[dict[str, Any]] | None = None


@dataclass
class _Progress:
    """How far one repository's listing walk has got.

    Kept across a rate-limit refusal or a broker hold, for the repository at
    the head of the pass only, so the walk goes on from `page` when the call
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
        # The pass in progress: the repositories still to refresh, in order.
        # The head is the saved position: a held pass goes on from it.
        self._pending: deque[str] | None = None
        self._pass_started: float | None = None
        # The retry time of a held pass when the forge itself asked for the
        # wait; None when the budget holds the pass, or nothing does.
        self._forge_asked_until: float | None = None
        # The walk of the repository at the head of a held pass; None when the
        # pass is not held or the head's walk has not begun.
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
        # SEAM (design sections 6.1 and 6.4): the batch path goes here. A forge
        # that serves the batch listing verb takes its repositories out of
        # `self._pending`, several a request, and ends each one through
        # `_store`, `_refused`, `_failed` or a returned retry time, exactly as
        # `_refresh` does. Until that verb exists every repository takes the
        # per-repository path below.
        while self._pending:
            retry_at = self._refresh(self._pending[0])
            if retry_at is not None:
                return retry_at
            self._untimed_wait = HELD_RETRY_SECONDS
            self._pending.popleft()
        self._pending = None
        self._finish_pass()
        return None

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
                        self._refused(key, entry)
                        return None
                    raise
        except Exception as exc:  # noqa: BLE001 -- one repository never ends the pass
            if isinstance(exc, WorkspaceError) and exc.fields.get(CODE_FIELD) == RATE_LIMITED_CODE:
                # Not a failure: the repository stays as it was and its walk
                # goes on from the page it stopped at.
                self._progress = progress
                retry_at = exc.fields.get(RETRY_AT_FIELD)
                if isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool):
                    return float(retry_at)
                self._forge_asked_until = self._clock() + self._forge_wait(transport)
                return self._forge_asked_until
            with self._lock:
                entry.opened = None
            self._failed(key, entry, exc)
            return None
        self._store(key, entry, rows, login, self.scope(forge, path), progress)
        return None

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
            entry.rows = tuple(rows)
            entry.read_at, entry.read_tick = progress.started_at, progress.started_tick
            entry.failures = 0
            entry.refused = False
            entry.attempted = True
            entry.login = login
            entry.scope = scope
            was_too_many, entry.too_many = entry.too_many, 0
        if was_too_many:
            self._log_readable_again(key)

    def _refused(self, key: str, entry: _Entry) -> None:
        """The forge refused the repository as missing or not readable: not a failure, and no listing."""
        with self._lock:
            entry.opened = None
            entry.rows = None
            entry.failures = 0
            entry.refused = True
            entry.attempted = True
            was_too_many, entry.too_many = entry.too_many, 0
        if was_too_many:
            self._log_readable_again(key)

    def _failed(self, key: str, entry: _Entry, exc: Exception) -> None:
        """No usable answer: a listing is kept; a repository with none has one more failure."""
        if isinstance(exc, _TooManyOpen):
            self._too_many(key, entry, exc.limit)
            return
        with self._lock:
            entry.attempted = True
            if entry.rows is None:
                entry.failures += 1
                entry.refused = False
            failures = entry.failures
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
            entry.refused = False
            entry.failures = 0
            was_too_many, entry.too_many = entry.too_many, limit
        if not was_too_many:
            LOGGER.warning(
                "proposal listing: %s has more open pull requests than the listing can read to their end "
                "(its limit is %d or fewer, depending on the forge's page size), so the install's open proposals in it are not listed (reason=%s); "
                "the other repositories are listed as before",
                key,
                limit,
                REASON_TOO_MANY_OPEN,
            )

    @staticmethod
    def _log_readable_again(key: str) -> None:
        LOGGER.warning("proposal listing: %s no longer has more open pull requests than the listing can read", key)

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
        with neither is read whole by its next refresh. The listing's read
        time does not move.
        """
        if not isinstance(proposal, dict) or not _valid_number(proposal.get(NUMBER_FIELD)):
            return
        scope = self.scope(forge, path)
        row = _row(proposal)
        with self._lock:
            for entry in self._entries.values():
                if entry.scope != scope:
                    continue
                if entry.opened is not None:
                    entry.opened.append(dict(row))
                if entry.rows is not None and all(kept[NUMBER_FIELD] != row[NUMBER_FIELD] for kept in entry.rows):
                    entry.rows = (*entry.rows, row)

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
        an empty one. A repository answers:

        - `state: "listed"` with `readAt`, `age`, `login` and `proposals`; a
          listing kept from before the repository grew past what a refresh
          reads also carries `reason: "too_many_open"`, `limit` and `detail`,
          since no refresh replaces its rows;
        - `state: "unknown"` with a `reason` and no rows: not listed yet
          since the broker started (`never_listed`), with no listing because
          the refreshes tried so far failed (`read_failed`, with `failures`),
          listed longer ago than `max_age`, refused by the forge as missing
          or not readable, or holding more open pull requests than a refresh
          reads to their end (`too_many_open`, with the `limit` the refresh
          reads). `never_listed`, `read_failed` and `too_many_open` carry a
          `detail` sentence.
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
        with self._lock:
            for key in managed:
                entry = self._entries.get(key) or _Entry()
                if scope is not None and self._scope_of(key, entry) != scope:
                    continue
                answers.append(self._answer(key, entry, tick, max_age))
        return {INTERVAL_FIELD: self._interval, REPOSITORIES_FIELD: answers}

    def _scope_of(self, key: str, entry: _Entry) -> tuple[str, str] | None:
        if entry.scope is not None:
            return entry.scope
        try:
            forge, path = self._resolve(key)
        except Exception:  # noqa: BLE001 -- a key no forge serves matches no repository
            return None
        return self.scope(forge, path)

    def _answer(self, key: str, entry: _Entry, tick: float, max_age: float | None) -> dict[str, Any]:
        answer: dict[str, Any] = {REPOSITORY_FIELD: key}
        if entry.rows is None and entry.too_many:
            answer[STATE_FIELD] = STATE_UNKNOWN
            self._answer_too_many(answer, entry)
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
        if entry.too_many:
            # The rows are kept from before and no refresh replaces them.
            self._answer_too_many(answer, entry, TOO_MANY_OPEN_KEPT_DETAIL)
        return answer

    @staticmethod
    def _answer_too_many(answer: dict[str, Any], entry: _Entry, detail: str = TOO_MANY_OPEN_DETAIL) -> None:
        answer[REASON_FIELD] = REASON_TOO_MANY_OPEN
        answer[LIMIT_FIELD] = entry.too_many
        answer[DETAIL_FIELD] = detail % entry.too_many

    # ---- what an operator reads ----------------------------------------

    def oldest_age(self) -> float | None:
        """Seconds since the oldest kept listing was read; None when no repository has one."""
        tick = self._monotonic()
        with self._lock:
            ticks = [entry.read_tick for entry in self._entries.values() if entry.rows is not None]
        return max(0.0, tick - min(ticks)) if ticks else None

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
