"""One budget for every API call the broker sends to a forge.

`docs/designs/repository-scale.md`, section 5. The broker counts each call
against the quota its forge reports, per quota scope, and decides by the
priority of the job that asked whether a call goes out now or is held:

- priority 1 (a person or an incident is waiting, and every caller that names
  no job) is never held: only the forge can refuse it;
- priorities 2 to 4 (the jobs that walk the repository list) draw on an
  allowance that refills evenly through the quota's window, and are held when
  it is empty, when the forge reports no more left than the reserve kept for
  priority 1, or after the forge itself refused a call for rate limit.

A held call is answered `FORGE_RATE_LIMITED` with the time to try again and a
marker that the broker held it. Nothing is queued. The count lives in memory:
one broker pod serves at a time, and after a restart the next answer of the
forge says how much quota is left.

Git transfers (clone, publish, snapshot) are not API calls and are not counted.

Where a forge reports no quota the budget paces against a figure it assumes
(`CALLS_PER_HOUR_ENV`). It watches two ways that figure can be wrong, raises
each as a warning with one log line, and changes no decision for either: the
jobs are held at it for most of an hour (too low for the repository list), or
the forge keeps refusing calls for rate limit while no more than the figure
is sent (too high for the forge). Section 5 of the design, "When the assumed
figure is wrong".
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Iterator, Mapping

from workspace_paths import WorkspaceError

LOGGER = logging.getLogger(__name__)

# The request header a caller names its job in. A scheduling hint and nothing
# else: it grants nothing, and what a caller may do is still its role's.
JOB_HEADER = "X-Kube-Agents-Forge-Job"

# Priority 1 is the most important; 4 waits first.
PRIORITY_WAITING = 1
PRIORITY_INTAKE = 2
PRIORITY_KEPT_STATE = 3
PRIORITY_NUMBERS = 4
PRIORITIES = (PRIORITY_WAITING, PRIORITY_INTAKE, PRIORITY_KEPT_STATE, PRIORITY_NUMBERS)
HELD_PRIORITIES = (PRIORITY_INTAKE, PRIORITY_KEPT_STATE, PRIORITY_NUMBERS)

# The closed list of jobs a caller may name, with the priority of each. A call
# that names none is priority 1, as every call was before the budget; a name
# that is not here is priority 4 and is counted under JOB_OTHER.
JOB_NONE = ""
JOB_OTHER = "other"
JOB_ISSUE_POLL = "issue-poll"
JOB_CONVERSATION_SWEEP = "conversation-sweep"
JOB_PROPOSAL_LISTING = "proposal-listing"
JOB_REVISION_CHECK = "revision-check"
JOB_READINGS_LISTING = "readings-listing"
JOB_READINGS_SWEEP = "readings-sweep"
JOB_MEMORY_SCAN = "memory-scan"
JOB_REPOSITORY_SCAN = "repository-scan"
JOBS: Mapping[str, int] = {
    JOB_ISSUE_POLL: PRIORITY_INTAKE,
    JOB_CONVERSATION_SWEEP: PRIORITY_INTAKE,
    JOB_PROPOSAL_LISTING: PRIORITY_INTAKE,
    JOB_READINGS_LISTING: PRIORITY_INTAKE,
    JOB_REVISION_CHECK: PRIORITY_KEPT_STATE,
    JOB_READINGS_SWEEP: PRIORITY_NUMBERS,
    JOB_MEMORY_SCAN: PRIORITY_NUMBERS,
    JOB_REPOSITORY_SCAN: PRIORITY_NUMBERS,
    JOB_OTHER: PRIORITY_NUMBERS,
}
# A job name is a short token; a longer or stranger header is JOB_OTHER.
JOB_NAME_MAX_CHARS = 64

# The quota a forge keeps for ordinary REST calls. GitHub keeps search and
# GraphQL quotas beside it, each counted under its own name.
RESOURCE_CORE = "core"

# The reserve kept for priority 1: a tenth of the limit, at least
# RESERVE_FLOOR calls, never more than half the limit. The readings sweep's
# floor (`vcs_readings.quota_floor`), applied to every job.
RESERVE_FLOOR = 300
RESERVE_DIVISOR = 10
RESERVE_CAP_DIVISOR = 2

# The share of the allowance priority 3 and priority 4 each keep, which
# priority 2 cannot take. Working figures of the design, section 10.
KEPT_STATE_SHARE = 0.1
NUMBERS_SHARE = 0.1
SHARES: Mapping[int, float] = {
    PRIORITY_INTAKE: 1.0 - KEPT_STATE_SHARE - NUMBERS_SHARE,
    PRIORITY_KEPT_STATE: KEPT_STATE_SHARE,
    PRIORITY_NUMBERS: NUMBERS_SHARE,
}
# How much allowance can be saved: this part of one window's worth.
SAVED_WINDOW_PART = 0.5

# The window a forge's limit is counted over when the forge does not say, and
# the calls allowed in it for a forge that reports no quota at all.
DEFAULT_WINDOW_SECONDS = 3600.0
DEFAULT_CALLS_PER_WINDOW = 1000
# The install's own figure for that forge, in the broker's environment
# (`spec.deployment.env`), read once when the broker starts. Unset or empty
# is the default; anything but a whole number inside the bounds is the
# default too, with one warning.
CALLS_PER_HOUR_ENV = "KUBEAGENTS_FORGE_CALLS_PER_HOUR"
CALLS_PER_HOUR_MIN = 1
CALLS_PER_HOUR_MAX = 1_000_000
# A value longer than this is not a figure in the bounds.
_CALLS_PER_HOUR_MAX_CHARS = 7

# Where the figure in force came from, as the pace series and log lines say it.
PACE_SOURCE_DEFAULT = "default"
PACE_SOURCE_CONFIGURED = "configured"
# The two warnings on that figure.
PACE_BEHIND = "behind"
PACE_REFUSED = "refused"
PACE_WARNINGS = (PACE_BEHIND, PACE_REFUSED)
# How far back a warning looks: a quiet hour clears it, and a budget that has
# watched for less cannot say a warning is over.
PACE_WINDOW_SECONDS = 3600.0
# "Behind" counts the 10-minute periods (the walking jobs' timer, on the
# budget's own clock) in which a call was held for allowance at the assumed
# figure: raised at this many of the six kept, cleared at none, which is 50
# to 60 minutes after the last hold. One period is a first pass spending what
# a start saved; three is three runs that met a hold, and can be a little
# over 10 minutes apart.
PACE_SLOT_SECONDS = 600.0
PACE_BEHIND_SLOTS = 3
# "Refused" counts the forge's own rate-limit refusals in the last hour, by
# the minute: raised once this many different minutes held a refusal,
# cleared at none (59 to 60 minutes after the last). Minutes, not refusals:
# a call that names no job is never held, so one pass over many
# repositories can be refused many times in a second, and that is one
# burst, a forge's passing trouble. Three minutes is a forge that went on
# refusing: for a held priority the second and third come after the 60- and
# 120-second holds; calls that are never held bring them with the next
# passes that meet the forge, of one job or of several.
PACE_REFUSAL_BUCKET_SECONDS = 60.0
PACE_REFUSALS = 3
# What a job that walks the list asks of one repository in an hour at its
# 10-minute timer, on the per-repository path: the design's figures (section
# 6.5: the issue poll's one listing a run and the open proposal listing's
# one), where a listing is one request: GitHub, GitLab, Bitbucket. A
# repository with 100 open issues or more takes two calls a run of
# the poll, and the readings listing asks only when a repository's proposals
# change: neither is counted, so the figure is a floor. Arithmetic for the
# "needed" figure a warning names, never for a decision. The change that
# moves a job onto the budget, or onto a combined request, sets its figure
# here. The figure is an hour's average,
# so it holds only where the allowance a quota saves (SAVED_WINDOW_PART of
# its window) carries one timer period: a run sends its calls in a burst,
# and on a shorter window (GitLab's minute) the burst is held at a figure
# whose average would do. No figure is named there (`_needed`).
JOB_CALLS_PER_REPOSITORY_HOUR: Mapping[str, int] = {
    JOB_ISSUE_POLL: 6,
    JOB_PROPOSAL_LISTING: 6,
}
# A forge whose listings cost more requests than that, by the provider name
# the budget is told (`Forge.name`). Gitea's adapter reads a listing in pages
# of 50 until an empty page ends it, whatever the caller asks: two requests a
# listing for a repository with 1 to 50 open issues (the poll) or open pull
# requests (the shared listing), so 12 an hour each. One with none takes one
# request and one with 51 or more takes three or more: still a floor.
PROVIDER_GITEA = "gitea"
PROVIDER_JOB_CALLS_PER_REPOSITORY_HOUR: Mapping[str, Mapping[str, int]] = {
    PROVIDER_GITEA: {JOB_ISSUE_POLL: 12, JOB_PROPOSAL_LISTING: 12},
}

# The forge refused a call for rate limit and gave no time: hold for this
# long, twice as long on each refusal that follows, and never past the cap.
REFUSAL_HOLD_SECONDS = 60.0
REFUSAL_HOLD_GROWTH = 2.0
MAX_HOLD_SECONDS = 3600.0

# What a forge answer may say of its quota and still be believed. A count
# past the first, or a reset further ahead than the second, is not a quota
# any forge keeps: the count is dropped with its reading, the reset alone.
MAX_QUOTA_CALLS = 1_000_000_000
MAX_RESET_AHEAD_SECONDS = 7 * 24 * 3600.0
# What `_stamp` writes for a time it has none of, or cannot write.
UNKNOWN_TIME = "unknown"
# What a pace log line writes for a count nobody could give it.
UNKNOWN_COUNT = "unknown"

# The answer a held call gets: the code a forge's own refusal has, with the
# time to try again and who held it.
RATE_LIMITED_CODE = "FORGE_RATE_LIMITED"
RATE_LIMITED_STATUS = 429
CODE_FIELD = "code"
RETRY_AT_FIELD = "retry_at"
HELD_BY_FIELD = "held_by"
HELD_BY_BROKER = "broker"
HELD_MESSAGE = (
    "the broker held this call to keep the forge's request quota for higher-priority work. This call was "
    "not sent to the forge; earlier calls of the same request may have been. Try again at the time in "
    "`retry_at`."
)

# Why a priority is held, for the log line.
REASON_ALLOWANCE = "allowance"
REASON_RESERVE = "reserve"
REASON_FORGE_REFUSED = "forge_refused"

_ONE_CALL = 1.0
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Past this many doublings the hold is at its cap whatever the exponent.
_GROWTH_STEPS_MAX = 32


def job_priority(job: str) -> int:
    """The priority a request's job name stands for."""
    if not job:
        return PRIORITY_WAITING
    return JOBS.get(job, PRIORITY_NUMBERS)


def job_from_header(value: Any) -> str:
    """The job a request header names: JOB_NONE, a listed name, or JOB_OTHER."""
    name = str(value or "").strip().lower()
    if not name:
        return JOB_NONE
    if len(name) > JOB_NAME_MAX_CHARS or name not in JOBS:
        return JOB_OTHER
    return name


def reserve(limit: int) -> int:
    """The calls of `limit` kept for priority 1."""
    return min(max(RESERVE_FLOOR, limit // RESERVE_DIVISOR), limit // RESERVE_CAP_DIVISOR)


def held(retry_at: float) -> WorkspaceError:
    """The answer to a call the broker held until `retry_at` (epoch seconds)."""
    return WorkspaceError(
        HELD_MESSAGE,
        status=RATE_LIMITED_STATUS,
        code=RATE_LIMITED_CODE,
        **{RETRY_AT_FIELD: int(math.ceil(retry_at)), HELD_BY_FIELD: HELD_BY_BROKER},
    )


def held_by_broker(exc: BaseException) -> bool:
    """Whether `exc` is the broker's hold and not the forge's refusal."""
    return isinstance(exc, WorkspaceError) and exc.fields.get(HELD_BY_FIELD) == HELD_BY_BROKER


@dataclass(frozen=True)
class QuotaKey:
    """One quota of one forge: the host, which of its quotas, and the resource."""

    host: str
    scope: str = ""
    resource: str = RESOURCE_CORE


@dataclass
class _Scope:
    """What the budget keeps for one quota."""

    provider: str
    window: float
    limit: int
    # On the broker's monotonic clock, as `refused_until` and `read_at` are:
    # intervals the broker measures itself do not move with the wall clock.
    refilled_at: float
    # Allowance per job, per priority, and what every held priority may take.
    jobs: dict[str, float] = field(default_factory=dict)
    pools: dict[int, float] = field(default_factory=dict)
    common: float = 0.0
    # The forge's own count, when it reports one.
    remaining: int | None = None
    reset_at: float | None = None
    reported: float = 0.0
    reported_at: float = 0.0
    # When the count was last read, for a reading that names no reset.
    read_at: float = 0.0
    # A refusal by the forge holds priorities 2 to 4 until this time.
    refused_until: float = 0.0
    refusals: int = 0
    holding: dict[int, str] = field(default_factory=dict)
    # What the pace warnings read, and no decision does. Whether a forge
    # answer came back, and whether one ever reported a count: the assumed
    # figure is in force from the first until the second.
    answered: bool = False
    quota_reported: bool = False
    # The jobs of priorities 2 to 4 that asked, the 10-minute periods with a
    # call held for allowance, and the forge's refusals and the calls sent.
    paced_jobs: set[str] = field(default_factory=set)
    short: "_Tally" = field(default_factory=lambda: _Tally(PACE_SLOT_SECONDS, PACE_WINDOW_SECONDS))
    refused_calls: "_Tally" = field(default_factory=lambda: _Tally(PACE_REFUSAL_BUCKET_SECONDS, PACE_WINDOW_SECONDS))
    sent: "_Tally" = field(default_factory=lambda: _Tally(PACE_REFUSAL_BUCKET_SECONDS, PACE_WINDOW_SECONDS))
    warned: set[str] = field(default_factory=set)


class _Tally:
    """Events counted in buckets of `width` seconds, kept for `span` seconds."""

    def __init__(self, width: float, span: float) -> None:
        self._width = width
        self._keep = int(math.ceil(span / width))
        self._buckets: dict[int, int] = {}

    def add(self, tick: float) -> None:
        bucket = int(tick // self._width)
        self._buckets[bucket] = self._buckets.get(bucket, 0) + 1
        self._drop(tick)

    def total(self, tick: float) -> int:
        """The events of the span that ends at `tick`."""
        self._drop(tick)
        return sum(self._buckets.values())

    def buckets(self, tick: float) -> int:
        """The buckets of that span with an event in them."""
        self._drop(tick)
        return len(self._buckets)

    def _drop(self, tick: float) -> None:
        oldest = int(tick // self._width) - self._keep
        for bucket in [bucket for bucket in self._buckets if bucket <= oldest]:
            del self._buckets[bucket]


@dataclass(frozen=True)
class Pace:
    """The assumed figure on one host that reports no quota, and its warnings."""

    host: str
    provider: str
    calls_per_hour: int
    source: str
    # The managed repositories that spend one quota of the host and the
    # figure they need, when the list could be read and a job whose cost is
    # known walks it. A forge keeps a quota per scope (per repository owner
    # on GitHub, the whole host elsewhere), and the figure is each quota's
    # own, so these are of the scope that needs the largest figure.
    repositories: int | None
    needed: int | None
    behind: bool
    refusals: int
    refused: bool


def _configured_calls(environ: Mapping[str, str] | None) -> tuple[str, int | None]:
    """`CALLS_PER_HOUR_ENV` as written, and the figure it names when it names one in the bounds."""
    raw = str((os.environ if environ is None else environ).get(CALLS_PER_HOUR_ENV) or "").strip()
    if raw and len(raw) <= _CALLS_PER_HOUR_MAX_CHARS and raw.isascii() and raw.isdigit():
        value = int(raw)
        if CALLS_PER_HOUR_MIN <= value <= CALLS_PER_HOUR_MAX:
            return raw, value
    return raw, None


def calls_per_hour_setting(environ: Mapping[str, str] | None = None) -> int:
    """The calls an hour assumed of a forge that reports no quota (`CALLS_PER_HOUR_ENV`)."""
    raw, value = _configured_calls(environ)
    if not raw:
        return DEFAULT_CALLS_PER_WINDOW
    if value is not None:
        return value
    LOGGER.warning(
        "forge budget: %s is not a whole number from %d to %d; using %d",
        CALLS_PER_HOUR_ENV,
        CALLS_PER_HOUR_MIN,
        CALLS_PER_HOUR_MAX,
        DEFAULT_CALLS_PER_WINDOW,
    )
    return DEFAULT_CALLS_PER_WINDOW


def calls_per_hour_configured(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the figure in force is the install's own (`CALLS_PER_HOUR_ENV`), not the default."""
    return _configured_calls(environ)[1] is not None


def allowance_per_hour(calls_per_hour: int, window: float = DEFAULT_WINDOW_SECONDS) -> float:
    """The calls an hour priorities 2 to 4 get of an assumed figure, on a quota counted over `window`."""
    length = window if window and window > 0 else DEFAULT_WINDOW_SECONDS
    assumed = max(1, round(calls_per_hour * length / DEFAULT_WINDOW_SECONDS))
    return float(max(0, assumed - reserve(assumed))) * DEFAULT_WINDOW_SECONDS / length


def job_calls_per_repository_hour(provider: str, job: str) -> int:
    """What `job` asks of one repository in an hour on `provider`'s forge, 0 for a job with no figure."""
    figures = PROVIDER_JOB_CALLS_PER_REPOSITORY_HOUR.get(provider, {})
    return figures.get(job, JOB_CALLS_PER_REPOSITORY_HOUR.get(job, 0))


def calls_per_hour_for(demand: float, window: float = DEFAULT_WINDOW_SECONDS) -> int | None:
    """The smallest figure whose allowance carries `demand` calls an hour, or None when none in the bounds does."""
    if demand <= 0 or allowance_per_hour(CALLS_PER_HOUR_MAX, window) < demand:
        return None
    low, high = CALLS_PER_HOUR_MIN, CALLS_PER_HOUR_MAX
    while low < high:
        middle = (low + high) // 2
        if allowance_per_hour(middle, window) >= demand:
            high = middle
        else:
            low = middle + 1
    return low


class ForgeBudget:
    """The broker's one count of forge calls, and the decision to hold one."""

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        calls_per_window: int = DEFAULT_CALLS_PER_WINDOW,
        monotonic: Callable[[], float] = time.monotonic,
        calls_configured: bool = False,
    ) -> None:
        # `clock` is epoch time, read only against the reset time a forge
        # reports and for the `retry_at` a caller is told. `monotonic`
        # measures the broker's own intervals: the refill and a refusal hold.
        self._clock = clock
        self._monotonic = monotonic
        # Calls per DEFAULT_WINDOW_SECONDS (an hour), scaled to a quota's own
        # window in `_scope`.
        self._calls_per_window = max(1, int(calls_per_window))
        self._lock = threading.Lock()
        self._scopes: dict[QuotaKey, _Scope] = {}
        self._calls: dict[tuple[int, str], int] = {}
        self._held: dict[int, int] = {}
        self._request = threading.local()
        # For the pace warnings: where the figure came from, when the budget
        # began to watch, and who counts the managed repositories by the
        # (host, scope) their quota is kept under (set by the broker; the
        # budget itself knows no repository).
        self._source = PACE_SOURCE_CONFIGURED if calls_configured else PACE_SOURCE_DEFAULT
        self._since = self._monotonic()
        self.repositories: Callable[[], Mapping[tuple[str, str], int]] | None = None
        self._changes: list[_PaceChange] = []
        # The hosts any quota of which has reported a count: such a forge
        # reports its quota, and a call of its that answers with no reading
        # (an identity lookup the CLI makes with no headers) is not paced at
        # the assumed figure for the warnings.
        self._reporting: set[str] = set()

    # ---- which job is asking ---------------------------------------------

    @contextlib.contextmanager
    def named(self, job: str) -> Iterator[None]:
        """Every forge call this thread makes inside the block is `job`'s."""
        before = getattr(self._request, "job", JOB_NONE)
        self._request.job = job
        try:
            yield
        finally:
            self._request.job = before

    def current_job(self) -> str:
        return getattr(self._request, "job", JOB_NONE)

    # ---- the decision ----------------------------------------------------

    def admit(self, key: QuotaKey, provider: str, window: float | None = None) -> None:
        """Count one call of the current job against `key`, or raise the hold."""
        job = self.current_job()
        priority = job_priority(job)
        now, tick = self._clock(), self._monotonic()
        self._announce()
        with self._lock:
            scope = self._scope(key, provider, window, tick)
            if priority != PRIORITY_WAITING:
                self._expire(scope, now, tick)
                self._refill(scope, now, tick)
                reason, retry_at = self._hold(scope, job, priority, now, tick)
                if reason:
                    self._held[priority] = self._held.get(priority, 0) + 1
                    self._note_holding(key, scope, priority, reason, retry_at)
                    self._note_pace(key, scope, job, tick, reason)
                    raise held(retry_at)
                self._note_released(key, scope, priority)
            counted = (priority, provider)
            self._calls[counted] = self._calls.get(counted, 0) + 1
            self._note_pace(key, scope, job, tick)

    def observe(
        self,
        key: QuotaKey,
        provider: str,
        reading: Any,
        window: float | None = None,
        ends_refusals: bool = True,
    ) -> None:
        """Keep what one forge answer said of the quota `key` spends.

        A reading whose count no forge keeps is dropped, and one of a window
        already over is too. Inside one window the count only goes down: an
        answer that arrives late does not hand back what a later one took.
        `ends_refusals` is False for the reading a refusal itself carried,
        which is no sign the forge is answering again.
        """
        remaining = _count(getattr(reading, "remaining", None))
        if remaining is None:
            return
        limit = _count(getattr(reading, "limit", None))
        now, tick = self._clock(), self._monotonic()
        reset = _reset(getattr(reading, "reset_at", None), now)
        with self._lock:
            scope = self._scope(key, provider, window, tick)
            # The forge reports a count: the assumed figure is not what paces.
            scope.quota_reported = True
            self._reporting.add(key.host)
            self._judge(key, scope, tick)
            self._expire(scope, now, tick)
            known = scope.reset_at if scope.remaining is not None else None
            if reset is None and known is not None:
                # No reset on this answer, inside a window whose end is known:
                # it is a reading of that window, and bounds it like the rest.
                reset = known
            if reset is not None and known is not None and reset < known:
                return
            if limit and limit != scope.limit:
                self._refill(scope, now, tick)
                scope.limit = limit
            self._accrue_reported(scope, now)
            # The first reading, and the first of a new window, start with
            # part of what is left saved; later ones only bound what was saved.
            fresh = scope.remaining is None or (reset is not None and known is not None and reset > known)
            if not fresh and reset == known:
                remaining = min(remaining, scope.remaining)
            scope.remaining = remaining
            scope.reset_at = reset
            # A count with no reset is over one window after it was first
            # read: a later one of the same kind does not put that off.
            if fresh or reset is not None:
                scope.read_at = tick
            above = float(max(0, remaining - reserve(scope.limit)))
            scope.reported = above * SAVED_WINDOW_PART if fresh else min(scope.reported, above)
            scope.reported_at = now
            if ends_refusals:
                scope.refusals = 0

    def refused(self, key: QuotaKey, provider: str, retry_after: float | None = None, window: float | None = None) -> None:
        """The forge itself refused a call for rate limit: hold priorities 2 to 4."""
        now, tick = self._clock(), self._monotonic()
        with self._lock:
            scope = self._scope(key, provider, window, tick)
            scope.refusals += 1
            if retry_after is not None and retry_after > 0:
                wait = float(retry_after)
            elif scope.remaining == 0 and scope.reset_at is not None and scope.reset_at > now:
                wait = scope.reset_at - now
            else:
                wait = REFUSAL_HOLD_SECONDS * REFUSAL_HOLD_GROWTH ** min(scope.refusals - 1, _GROWTH_STEPS_MAX)
            scope.refused_until = max(scope.refused_until, tick + min(wait, MAX_HOLD_SECONDS))
            # A refusal is the forge answering.
            scope.answered = True
            scope.refused_calls.add(tick)
            self._judge(key, scope, tick)
        self._announce()

    def answered(self, key: QuotaKey, provider: str, window: float | None = None) -> None:
        """The forge answered a call on `key`: from here its silence on a quota is its own."""
        tick = self._monotonic()
        with self._lock:
            scope = self._scope(key, provider, window, tick)
            scope.answered = True
            self._judge(key, scope, tick)
        self._announce()

    def above_reserve(self, key: QuotaKey) -> bool:
        """Whether the forge reports more left of `key` than the reserve kept for priority 1.

        False when the forge has reported no count for it, or the count's
        window is over: nothing is reported then.
        """
        now, tick = self._clock(), self._monotonic()
        with self._lock:
            scope = self._scopes.get(key)
            if scope is None:
                return False
            self._expire(scope, now, tick)
            return scope.remaining is not None and scope.remaining > reserve(scope.limit)

    # ---- what an operator reads -------------------------------------------

    def calls(self) -> dict[tuple[int, str], int]:
        """Forge calls sent, by (priority, provider)."""
        with self._lock:
            return dict(self._calls)

    def held_calls(self) -> dict[int, int]:
        """Calls held for budget, by priority."""
        with self._lock:
            return dict(self._held)

    def quotas(self) -> dict[tuple[str, str], tuple[int, int]]:
        """(limit, remaining) per (provider, resource): of that quota's scopes, the one with the least remaining.

        A quota the forge counts apart (a search, a GraphQL endpoint) has a
        limit of another size, so it is reported under its own resource and a
        pair reads the same quota from one scrape to the next.
        """
        least: dict[tuple[str, str], tuple[int, int]] = {}
        now, tick = self._clock(), self._monotonic()
        with self._lock:
            for key, scope in self._scopes.items():
                # A quota nothing has called since its window ended is not what is left now.
                self._expire(scope, now, tick)
                if scope.remaining is None:
                    continue
                pair = (scope.provider, key.resource)
                known = least.get(pair)
                if known is None or scope.remaining < known[1]:
                    least[pair] = (scope.limit, scope.remaining)
        return least

    def watched_seconds(self) -> float:
        """How long the budget has watched: under PACE_WINDOW_SECONDS it cannot say a warning is over."""
        return max(0.0, self._monotonic() - self._since)

    def pace(self) -> list[Pace]:
        """The assumed figure and its warnings, one entry a host that reports no quota, in host order.

        A host is here from its first answer until an answer on any of its
        quotas reports a count.
        Its quotas are read together: a warning on one is the host's. The
        figure needed is worked out per scope, from the repositories that
        spend that scope's quota, and the largest is the host's: the setting
        is one figure, assumed of every quota alike.
        """
        tick = self._monotonic()
        hosts: dict[str, list[tuple[str, _Scope]]] = {}
        with self._lock:
            for key, scope in self._scopes.items():
                self._judge(key, scope, tick)
                if self._assumed(key, scope):
                    hosts.setdefault(key.host, []).append((key.scope, scope))
            found = [
                (
                    host,
                    scopes[0][1].provider,
                    [(name, self._demand_per_repository(scope), scope.window) for name, scope in scopes],
                    any(PACE_BEHIND in scope.warned for _, scope in scopes),
                    max(scope.refused_calls.total(tick) for _, scope in scopes),
                    any(PACE_REFUSED in scope.warned for _, scope in scopes),
                )
                for host, scopes in sorted(hosts.items())
            ]
        self._announce()
        counts = self._repository_counts() if found else None
        out = []
        for host, provider, demands, behind, refusals, refused in found:
            # Per scope: its own repositories against its own quotas. The
            # scope that needs the largest figure is the one reported, then
            # the one with the most repositories.
            repositories, needed = None, None
            for name in sorted({name for name, _, _ in demands}):
                count = counts.get((host, name)) if counts is not None else None
                if count is None:
                    continue
                figure = self._needed(count, [(per, window) for scope, per, window in demands if scope == name])
                if repositories is None or (figure or 0, count) > (needed or 0, repositories):
                    repositories, needed = count, figure
            # A host that refuses on one quota is not asked for more on another:
            # "refused" takes "behind" down for the whole host, as for one quota.
            out.append(
                Pace(
                    host, provider, self._calls_per_window, self._source, repositories, needed,
                    behind and not refused, refusals, refused,
                )
            )
        return out

    # ---- the pace warnings -------------------------------------------------

    def _assumed(self, key: QuotaKey, scope: _Scope) -> bool:
        """Whether the assumed figure is what paces this quota: the forge answered on it, and no quota of the host has reported a count."""
        return scope.answered and not scope.quota_reported and key.host not in self._reporting

    @staticmethod
    def _demand_per_repository(scope: _Scope) -> int:
        """Calls an hour the jobs that asked on this quota make for one repository."""
        return sum(job_calls_per_repository_hour(scope.provider, job) for job in scope.paced_jobs)

    @staticmethod
    def _needed(repositories: int | None, demands: Iterable[tuple[int, float]]) -> int | None:
        """The figure the repositories of one quota scope need, or None where none can be named (JOB_CALLS_PER_REPOSITORY_HOUR)."""
        demands = [(per_repository, window) for per_repository, window in demands if per_repository > 0]
        if not repositories or any(window * SAVED_WINDOW_PART < PACE_SLOT_SECONDS for _, window in demands):
            return None
        figures = [calls_per_hour_for(per_repository * repositories, window) for per_repository, window in demands]
        known = [figure for figure in figures if figure is not None]
        return max(known) if known else None

    def _repository_counts(self) -> Mapping[str, int] | None:
        """The managed repositories by (host, scope), or None when nobody counts them or the list cannot be read."""
        if self.repositories is None:
            return None
        try:
            counts = self.repositories()
        except Exception as exc:  # noqa: BLE001 -- a count for a message never fails the caller
            LOGGER.warning("forge budget: the repositories of a host were not counted type=%s", type(exc).__name__)
            return None
        return counts if isinstance(counts, Mapping) else None

    def _note_pace(self, key: QuotaKey, scope: _Scope, job: str, tick: float, reason: str = "") -> None:
        """Keep what the warnings read of one decision already made: a call sent, or held for `reason`."""
        if job:
            scope.paced_jobs.add(job if job in JOBS else JOB_OTHER)
        if not reason:
            scope.sent.add(tick)
        elif reason == REASON_ALLOWANCE and not scope.quota_reported:
            scope.short.add(tick)
        self._judge(key, scope, tick)

    def _judge(self, key: QuotaKey, scope: _Scope, tick: float) -> None:
        """Raise or clear this quota's warnings, under the lock; what changed is said outside it (`_announce`).

        Two thresholds each, so neither flaps: "refused" is raised once
        PACE_REFUSALS different minutes of the last hour held a refusal while
        no more calls went out than the figure allows (more than that is not
        the figure's doing),
        and "behind" at PACE_BEHIND_SLOTS periods with a call held for
        allowance; each is cleared by an hour with none. A forge that refuses
        is not asked for more, so "refused" takes "behind" down with it.
        """
        in_force = self._assumed(key, scope)
        refusals = scope.refused_calls.total(tick)
        if PACE_REFUSED in scope.warned:
            refused = in_force and refusals > 0
        else:
            minutes = scope.refused_calls.buckets(tick)
            refused = in_force and minutes >= PACE_REFUSALS and scope.sent.total(tick) <= self._calls_per_window
        short = scope.short.buckets(tick)
        if PACE_BEHIND in scope.warned:
            behind = in_force and not refused and short > 0
        else:
            behind = in_force and not refused and short >= PACE_BEHIND_SLOTS
        for warning, raised in ((PACE_REFUSED, refused), (PACE_BEHIND, behind)):
            if raised == (warning in scope.warned):
                continue
            if raised:
                scope.warned.add(warning)
            else:
                scope.warned.discard(warning)
            self._changes.append(
                _PaceChange(warning, raised, key, scope.provider, refusals, self._demand_per_repository(scope), scope.window)
            )

    def _announce(self) -> None:
        """One log line a change: a warning is said when it starts and when it ends, never per call.

        Outside the lock, because the line for "behind" counts the managed
        repositories. A change a held call made is said by the next call.
        """
        if not self._changes:
            return
        with self._lock:
            changes, self._changes = self._changes, []
        counts = self._repository_counts() if any(c.raised and c.warning == PACE_BEHIND for c in changes) else None
        for change in changes:
            key = change.key
            if not change.raised:
                LOGGER.info(
                    "forge budget: pace warning over warning=%s provider=%s host=%s scope=%s resource=%s",
                    change.warning, change.provider, key.host, key.scope, key.resource,
                )
            elif change.warning == PACE_BEHIND:
                repositories = counts.get((key.host, key.scope)) if counts is not None else None
                needed = self._needed(repositories, [(change.per_repository, change.window)])
                LOGGER.warning(
                    "forge budget: pace behind provider=%s host=%s scope=%s resource=%s calls_per_hour=%d source=%s "
                    "repositories=%s needed_calls_per_hour=%s: the forge reports no request quota and priorities 2 "
                    "to 4 are held at this figure, so background work runs behind; set %s in spec.deployment.env "
                    "to what the forge allows",
                    change.provider, key.host, key.scope, key.resource, self._calls_per_window, self._source,
                    UNKNOWN_COUNT if repositories is None else repositories,
                    UNKNOWN_COUNT if needed is None else needed, CALLS_PER_HOUR_ENV,
                )
            else:
                LOGGER.warning(
                    "forge budget: pace refused provider=%s host=%s scope=%s resource=%s calls_per_hour=%d source=%s "
                    "refusals_last_hour=%d: the forge reports no request quota and refused calls for rate limit "
                    "while no more than this figure was sent; set %s in spec.deployment.env to what the forge "
                    "allows, lower than this",
                    change.provider, key.host, key.scope, key.resource, self._calls_per_window, self._source,
                    change.refusals, CALLS_PER_HOUR_ENV,
                )

    # ---- arithmetic, under the lock ----------------------------------------

    def _scope(self, key: QuotaKey, provider: str, window: float | None, tick: float) -> _Scope:
        scope = self._scopes.get(key)
        if scope is None:
            length = window if window and window > 0 else DEFAULT_WINDOW_SECONDS
            # Until the forge reports a limit, the assumed figure is calls an
            # hour whatever the window: a shorter window gets its part of it.
            assumed = max(1, round(self._calls_per_window * length / DEFAULT_WINDOW_SECONDS))
            scope = _Scope(provider, length, assumed, tick)
            # A broker that just started has a full saving: the reserve and
            # the forge's own count are what stop it overspending.
            for priority in HELD_PRIORITIES:
                scope.pools[priority] = self._saved(scope) * SHARES[priority]
            self._scopes[key] = scope
        return scope

    @staticmethod
    def _allowance(scope: _Scope) -> float:
        """The calls a window leaves priorities 2 to 4."""
        return float(max(0, scope.limit - reserve(scope.limit)))

    def _saved(self, scope: _Scope) -> float:
        return self._allowance(scope) * SAVED_WINDOW_PART

    @staticmethod
    def _parts(priority: int) -> list[str]:
        return [job for job, of in JOBS.items() if of == priority]

    @staticmethod
    def _expire(scope: _Scope, now: float, tick: float) -> None:
        """Forget a count whose window is over: the next answer reads the new one.

        A held call sends nothing, so nothing else would ever replace a count
        at the reserve. The window is over at the reset the forge named, or,
        for a count that came with no reset, one window after it was read.
        """
        if scope.remaining is None:
            return
        over = now >= scope.reset_at if scope.reset_at is not None else tick - scope.read_at >= scope.window
        if over:
            scope.remaining = None
            scope.reset_at = None
            scope.reported = 0.0

    def _refill(self, scope: _Scope, now: float, tick: float) -> None:
        elapsed = max(0.0, tick - scope.refilled_at)
        scope.refilled_at = tick
        if not elapsed:
            return
        earned = self._allowance(scope) * elapsed / scope.window
        saved = self._saved(scope)
        spill = 0.0
        for priority in HELD_PRIORITIES:
            share, parts = SHARES[priority], self._parts(priority)
            part_cap = saved * share / len(parts)
            over = 0.0
            for job in parts:
                held_now = scope.jobs.get(job, 0.0) + earned * share / len(parts)
                over += max(0.0, held_now - part_cap)
                scope.jobs[job] = min(held_now, part_cap)
            pool = scope.pools.get(priority, 0.0) + over
            pool_cap = saved * share
            spill += max(0.0, pool - pool_cap)
            scope.pools[priority] = min(pool, pool_cap)
        scope.common = min(scope.common + spill, saved)
        self._accrue_reported(scope, now)

    def _accrue_reported(self, scope: _Scope, now: float) -> None:
        """What the forge reports as left above the reserve, spread evenly to the reset."""
        if scope.remaining is None or scope.reset_at is None:
            return
        above = float(max(0, scope.remaining - reserve(scope.limit)))
        until_reset = scope.reset_at - scope.reported_at
        if until_reset > 0:
            earned = above * max(0.0, now - scope.reported_at) / until_reset
            scope.reported = min(scope.reported + earned, above)
        scope.reported_at = now

    def _hold(self, scope: _Scope, job: str, priority: int, now: float, tick: float) -> tuple[str, float]:
        """("", 0) when the call may go, else why it is held and until when (epoch seconds)."""
        if scope.refused_until > tick:
            return REASON_FORGE_REFUSED, now + (scope.refused_until - tick)
        counted = scope.remaining is not None
        if counted and scope.remaining <= reserve(scope.limit):
            wait = scope.reset_at - now if scope.reset_at and scope.reset_at > now else REFUSAL_HOLD_SECONDS
            return REASON_RESERVE, now + min(wait, MAX_HOLD_SECONDS)
        part = job if job in JOBS else JOB_OTHER
        have = scope.jobs.get(part, 0.0) + scope.pools.get(priority, 0.0) + scope.common
        allowance = self._allowance(scope)
        if have < _ONE_CALL:
            rate = allowance * SHARES[priority] / len(self._parts(priority)) / scope.window
            wait = (_ONE_CALL - have) / rate if rate > 0 else MAX_HOLD_SECONDS
            return REASON_ALLOWANCE, now + min(wait, MAX_HOLD_SECONDS)
        if counted and scope.reset_at is not None and scope.reported < _ONE_CALL:
            above = float(max(0, scope.remaining - reserve(scope.limit)))
            rate = above / (scope.reset_at - now) if scope.reset_at > now and above > 0 else 0.0
            wait = (_ONE_CALL - scope.reported) / rate if rate > 0 else MAX_HOLD_SECONDS
            return REASON_ALLOWANCE, now + min(wait, MAX_HOLD_SECONDS)
        # Spend: the job's own part first, then its priority's, then what all share.
        owed = _ONE_CALL
        for name, store in ((part, scope.jobs), (priority, scope.pools)):
            taken = min(owed, store.get(name, 0.0))
            store[name] = store.get(name, 0.0) - taken
            owed -= taken
        scope.common -= owed
        if counted and scope.reset_at is not None:
            scope.reported -= _ONE_CALL
        if counted:
            scope.remaining = max(0, scope.remaining - 1)
        return "", 0.0

    def _note_holding(self, key: QuotaKey, scope: _Scope, priority: int, reason: str, retry_at: float) -> None:
        if scope.holding.get(priority) == reason:
            return
        scope.holding[priority] = reason
        LOGGER.info(
            "forge budget: holding priority=%s provider=%s host=%s scope=%s resource=%s reason=%s "
            "remaining=%s reset_at=%s retry_at=%s",
            priority, scope.provider, key.host, key.scope, key.resource, reason,
            scope.remaining, _stamp(scope.reset_at), _stamp(retry_at),
        )

    def _note_released(self, key: QuotaKey, scope: _Scope, priority: int) -> None:
        if scope.holding.pop(priority, None) is None:
            return
        LOGGER.info(
            "forge budget: no longer holding priority=%s provider=%s host=%s scope=%s resource=%s "
            "remaining=%s reset_at=%s",
            priority, scope.provider, key.host, key.scope, key.resource, scope.remaining, _stamp(scope.reset_at),
        )


@dataclass(frozen=True)
class _PaceChange:
    """One warning of one quota that started or ended, with what its log line says."""

    warning: str
    raised: bool
    key: QuotaKey
    provider: str
    refusals: int
    per_repository: int
    window: float


def _stamp(epoch: float | None) -> str:
    if not epoch:
        return UNKNOWN_TIME
    try:
        return time.strftime(_STAMP_FORMAT, time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):
        return UNKNOWN_TIME


def _count(value: Any) -> int | None:
    """A number of calls a forge answer named, or None when it is not one a forge keeps."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_QUOTA_CALLS:
        return None
    return value


def _reset(value: Any, now: float) -> float | None:
    """The reset time a forge answer named (epoch seconds), or None when it cannot be one."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not 0 < value <= now + MAX_RESET_AHEAD_SECONDS:
        return None
    return float(value)


class MeteredTransport:
    """A forge transport whose every call is counted by the budget first.

    The hold is raised before anything is sent. What the answer said of the
    quota, and a refusal for rate limit, go back to the budget afterwards.
    Everything else of the inner transport is passed through.
    """

    def __init__(
        self,
        inner: Any,
        budget: ForgeBudget,
        key: QuotaKey,
        provider: str,
        window: float | None = None,
        resource_of: Callable[[str], str] | None = None,
        windows: Mapping[str, float] | None = None,
        resources: Iterable[str] = (),
    ) -> None:
        self._inner = inner
        self._budget = budget
        self._key = key
        self._provider = provider
        self._window = window
        # Which of the forge's quotas a route spends (`Forge.quota_resource`),
        # and the quotas counted over another length than `window`.
        self._resource_of = resource_of
        self._windows = dict(windows or {})
        # The quotas a reading may be kept under: the main one and the ones the
        # forge declares (`Forge.quota_resources`). The call's own is added per call.
        self._resources = frozenset({key.resource, *(name for name in resources if isinstance(name, str) and name)})

    def api(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._metered(self._key_for(path), lambda: self._inner.api(method, path, **kwargs))

    def whoami(self) -> str:
        return self._metered(self._key_for(self._whoami_path()), self._inner.whoami)

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> Any:
        return self._metered(
            self._key_for(self._own_path("graphql_path")), lambda: self._inner.graphql(query, variables)
        )

    def quota(self) -> Any:
        return self._inner.quota()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _key_for(self, path: str | None) -> QuotaKey:
        """The quota a call to `path` spends: the main one unless the forge names another."""
        if path is None or self._resource_of is None:
            return self._key
        try:
            resource = self._resource_of(path)
        except Exception:  # noqa: BLE001 -- a route the forge cannot place spends the main quota
            return self._key
        return self._resourced(resource)

    def _resourced(self, resource: Any) -> QuotaKey:
        if not isinstance(resource, str) or not resource or resource == self._key.resource:
            return self._key
        return replace(self._key, resource=resource)

    def _window_of(self, key: QuotaKey) -> float | None:
        window = self._windows.get(key.resource)
        if isinstance(window, (int, float)) and not isinstance(window, bool) and window > 0:
            return float(window)
        return self._window

    def _whoami_path(self) -> str | None:
        """The route `whoami` asks on, when the transport says it is one of its own."""
        return self._own_path("whoami_path")

    def _own_path(self, reader: str) -> str | None:
        """The route the transport's `reader` names for a call that takes no path."""
        try:
            read = getattr(self._inner, reader, None)
            path = read() if callable(read) else None
        except Exception:  # noqa: BLE001 -- an unknown route spends the main quota
            return None
        return path if isinstance(path, str) and path else None

    def _metered(self, key: QuotaKey, call: Callable[[], Any]) -> Any:
        window = self._window_of(key)
        self._budget.admit(key, self._provider, window)
        before = self._reading()
        try:
            answer = call()
        except WorkspaceError as exc:
            limited = exc.fields.get(CODE_FIELD) == RATE_LIMITED_CODE and not held_by_broker(exc)
            # The refusal's own reading is kept, and does not end the growth
            # of the hold: only an answer that was not a refusal does.
            self._note_quota(key, before, ends_refusals=not limited)
            if limited:
                self._budget.refused(key, self._provider, self._retry_after(), window)
            raise
        self._note_quota(key, before)
        self._budget.answered(key, self._provider, window)
        return answer

    def _reading(self) -> tuple[str | None, Any]:
        """`(resource, reading)` of the transport's latest reading.

        The resource is None when the transport does not say which quota the
        reading described: it is then the quota the call was counted against.
        """
        try:
            read = getattr(self._inner, "resource_quota", None)
            named = read() if callable(read) else None
            if isinstance(named, tuple) and len(named) == 2 and isinstance(named[0], str) and named[1] is not None:
                return named
            return None, self._inner.quota()
        except Exception:  # noqa: BLE001 -- a quota reading never fails the call it rode on
            return None, None

    def _note_quota(self, key: QuotaKey, before: tuple[str | None, Any], ends_refusals: bool = True) -> None:
        """Keep the reading this call produced; one from an earlier call says nothing new."""
        resource, reading = self._reading()
        if reading is None or reading is before[1]:
            return
        # The answer's own word on which quota it described wins over the route's.
        described = key if resource is None else self._resourced(resource)
        if described.resource != key.resource and described.resource not in self._resources:
            # A name the forge's answer made up is not a quota to keep a count for.
            return
        if described.resource != key.resource:
            # A reading of another quota says nothing of whether this one's refusals ended.
            ends_refusals = False
        try:
            self._budget.observe(
                described, self._provider, reading, self._window_of(described), ends_refusals=ends_refusals
            )
        except Exception as exc:  # noqa: BLE001 -- a quota reading never fails the call it rode on
            LOGGER.warning("forge budget: a quota reading was not kept type=%s", type(exc).__name__)

    def _retry_after(self) -> float | None:
        read = getattr(self._inner, "retry_after", None)
        if not callable(read):
            return None
        try:
            value = read()
        except Exception:  # noqa: BLE001 -- an unreadable wait is an unknown one
            return None
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def quota_key(forge: Any, repo: str) -> QuotaKey:
    """The main quota `repo`'s credential spends on `forge`: its host and scope."""
    hosts = getattr(forge, "hosts", None) or ()
    scope = getattr(forge, "quota_scope", None)
    return QuotaKey(str(hosts[0] if hosts else forge.name), str(scope(repo)) if callable(scope) else "")


def metered(budget: ForgeBudget | None, transport: Any, forge: Any, repo: str) -> Any:
    """`transport` counted against the quota `repo`'s credential spends on `forge`.

    The quota is the forge's host and scope (`Forge.quota_scope`: per owner on
    GitHub, the whole host elsewhere) and, call by call, the resource the
    route spends (`Forge.quota_resource`). With no budget the transport is
    returned as it is.
    """
    if budget is None:
        return transport
    key = quota_key(forge, repo)
    window = getattr(forge, "quota_window_seconds", None)
    resource_of = getattr(forge, "quota_resource", None)
    windows = getattr(forge, "quota_windows", None)
    resources = getattr(forge, "quota_resources", None)
    return MeteredTransport(
        transport,
        budget,
        key,
        str(forge.name),
        float(window) if isinstance(window, (int, float)) else None,
        resource_of=resource_of if callable(resource_of) else None,
        windows=windows if isinstance(windows, Mapping) else None,
        resources=resources if isinstance(resources, (frozenset, set, tuple, list)) else (),
    )
