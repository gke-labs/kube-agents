"""Report the re-record job's runs per UTC day: how many, their lease time, and the served share around each.

Read-only; nothing calls it. It answers whether the re-record job
(hack/replay-proxy/README.md, "Re-recording after main's prompts move") earns
its leases: run it over a week with the job on and a week with it off.

Each UTC day's row also gives the served share over every replaying presubmit
run started that day, whether or not anything re-recorded: that is the on/off
comparison, since a week with the job off has no claims. The per-re-record
sides below are the local before/after. Both are read the same way: the same
line reader and filters, summarize, and one cache (below).

Every day row and every side is a window with a budget of its own, so the
newest days cannot use up the oldest days' reads: newest build first, it looks
at up to MAX_BUILDS_EXAMINED_PER_WINDOW builds (a probe of each build's first
segment), reads on through up to MAX_REPLAYING_BUILDS_PER_WINDOW of them, and
spends at most min(MAX_BYTES_PER_WINDOW, MAX_BYTES_PER_REPORT / windows) bytes.
A build whose probe shows no replay-mode line of its own (a shadow-mode lane)
counts as examined but takes no replaying slot. The cache keeps a build once
its result is the same for every window: read in full, its probe showing no
replay-mode line, or over MAX_BYTES_PER_BUILD. Another window then uses it
without a read. A build a window leaves out by its budget (the examined cap,
the replaying cap, or bytes) is not kept, so the next window that holds it
probes it again, copying its first segment a second time on that window's
budget. So the report reads at most MAX_BYTES_PER_REPORT bytes,
examines at most windows x MAX_BUILDS_EXAMINED_PER_WINDOW builds and reads at
most windows x MAX_REPLAYING_BUILDS_PER_WINDOW in full, where windows is the
day rows (`--days` + 1) plus two per published re-record. A build a window's
budget leaves out is unread and counted there, and still read by a window with
room.

A re-record is a claim, gs://<cache>/rerecord-claims/<build>.json, created in
the last `--days` days: the gate writes one only on a tick that triggers,
holding the lease, so a tick that stopped at the gate wrote none and is no
re-record. That includes a tick that leased and then stopped at the gate's
second run (the cap reached, or a racing tick's claim): it held a lease but is
not counted. A claim's run that failed later is still one, with its result.

For each, by the claim's build id:
- its Prow build, under <logs root>/ci-kube-agents-replay-rerecord/<build>/:
  the lease time is finished.json's timestamp minus started.json's (the whole
  run, so a little more than the lease). A build with no finished.json is
  `running`, with no lease time; one with no started.json either is
  `no_build`, and counts in no day's lease time;
- its first publish record under gs://<cache>/replay-cache/builds/<build>/,
  when the build's newest record names the re-record job (RERECORD_JOB_NAME);
- the served share of presubmits around that first record: the token-weighted
  share analyze_replay.summarize computes, over the replay-mode lines of
  presubmit runs started (by Prow build id) from BEFORE_HOURS before it up to
  it, and from it up to AFTER_HOURS later or now. Each side is cut at the
  nearest other recording's first record: any build a presubmit's fetch keeps
  (G.Gate.recordings(): the presubmit's mode and forge, graded on a listed
  case), a nightly as much as a re-record, so neither side spans two
  recordings. Lines of cases REPLAY_SERVE_CASES does not list are left out, as
  summarize leaves them out. Each side reports its runs, presubmit builds with
  a request summarize counts, so a reader sees how thin the sample is, and
  builds left unread (its window's budget, above, or MAX_BYTES_PER_BUILD).

Exits 0 with the report, 1 on a read that failed or a key or record outside the
layout, naming its class and phase, never a tool's own text.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import analyze_replay as AR
import collect_shadow
import fetch_cache as FC
import publish_cache as P
import rerecord_gate as G
import schema as F

DEFAULT_DAYS = 7
# Where Prow uploads the decorated nightlies' logs, the re-record job's among
# them (scripts/eval_dashboard/collect.py NIGHTLY_LOGS_ROOT).
DEFAULT_LOGS_ROOT = "gs://kube-agents-evals-nightly-logs/logs"
LOGS_ROOT_PREFIX = "gs://"
RERECORD_JOB_NAME = FC.RERECORD_JOB_NAME
STARTED_FILE = "started.json"
FINISHED_FILE = "finished.json"
PROW_TIMESTAMP = "timestamp"
PROW_RESULT = "result"
PROW_PASSED_KEY = "passed"
PROW_ABORTED = "ABORTED"
# The claim body's fields (rerecord_gate.Gate.claim).
CLAIM_ROOT = "root"
CLAIM_AGENT = "agent"
# The served-share windows around a re-record's first publish record.
BEFORE_HOURS = 24.0
AFTER_HOURS = 24.0
# Each window's budget (module docstring). Each presubmit build is probed for
# its earliest FIRST_BYTES_PER_BUILD, or its whole first segment when that is
# larger (G.within: the collector closes one at up to spool.SEGMENT_MAX_BYTES,
# and a segment is copied whole), and read on only when that holds a
# replay-mode line of the build. A build over MAX_BYTES_PER_BUILD is never
# read. The examined cap is above a day's presubmit build folders, every lane's
# (a few hundred); the replaying cap above a day's replaying smoke runs.
FIRST_BYTES_PER_BUILD = G.FIRST_BYTES_PER_BUILD
MAX_BUILDS_EXAMINED_PER_WINDOW = 300
MAX_REPLAYING_BUILDS_PER_WINDOW = 100
MAX_BYTES_PER_BUILD = 64 * 1024 * 1024
MAX_BYTES_PER_WINDOW = 1024 * 1024 * 1024
MAX_BYTES_PER_REPORT = 4 * 1024 * 1024 * 1024
# Lists a build's every segment; the size checks above decide what is read.
LIST_EVERY_SEGMENT = sys.maxsize
SECONDS_PER_HOUR = FC.SECONDS_PER_HOUR
SECONDS_PER_DAY = FC.SECONDS_PER_DAY
SECONDS_PER_MINUTE = 60
DAY_FORMAT = G.DAY_FORMAT
ROOT_SHOWN_CHARS = G.ROOT_SHOWN_CHARS
GCLOUD_TIMEOUT_SECONDS = FC.GCLOUD_TIMEOUT_SECONDS
GCLOUD_ENV = FC.GCLOUD_ENV
TEXT_ENCODING = "utf-8"
EXIT_OK = 0
EXIT_ERROR = 1
EVENT = "rerecord_report"
EXCLUDED = ("ticks that wrote no claim did not record and are not listed, including one that leased and then "
            "stopped at the gate's second run")
NOT_SHOWN = "-"

# A re-record's status.
PASSED = "passed"
FAILED = "failed"
ABORTED = "aborted"
RUNNING = "running"
NO_BUILD = "no_build"

# analyze_replay.summarize's report keys this reads.
AR_REQUESTS = "requests"
AR_SERVED_TOKEN_PERCENT = "served_token_percent"
AR_PER_CONVERSATION = "per_conversation"
AR_BUILD = "build"

# The output's keys.
OUT_EVENT = "event"
OUT_NOW = "now"
OUT_SINCE = "since"
OUT_DAYS = "days"
OUT_EXCLUDED = "excluded"
OUT_WINDOW_HOURS = "window_hours"
OUT_BEFORE = "before"
OUT_AFTER = "after"
OUT_PER_DAY = "per_day"
OUT_RERECORDS = "rerecords"
OUT_DAY = "day"
OUT_LEASE_SECONDS = "lease_seconds"
OUT_BUILD = "build"
OUT_CLAIMED = "claimed"
OUT_ROOT = "root"
OUT_AGENT = "agent"
OUT_STATUS = "status"
OUT_STARTED = "started"
OUT_FINISHED = "finished"
OUT_PUBLISHED = "published"
OUT_START = "start"
OUT_END = "end"
OUT_RUNS = "runs"
OUT_REQUESTS = "requests"
OUT_SERVED_TOKEN_PERCENT = "served_token_percent"
OUT_UNREAD_BUILDS = "unread_builds"
OUT_PRESUBMITS = "presubmits"
OUT_ERROR = "error"
OUT_PHASE = "phase"

PHASE_CLAIMS = "claims"
PHASE_BUILDS = "prow_builds"
PHASE_RECORDS = "publish_records"
PHASE_RECORDINGS = "recordings"
PHASE_PRESUBMITS = "presubmits"
READ_BUILD = "read_build"
READ_BUILD_FAILED = "read_build_failed"
BUILD_RECORD_UNREADABLE = "build_record_unreadable"
REFUSED = "refused"

Run = G.Run


class ReportError(Exception):
    """A read the report needs failed: `args` are (class, phase), never a tool's own text."""


@dataclass
class Side:
    """The served share of presubmits on one side of a re-record's first publish record."""

    start: float
    end: float
    runs: int = 0
    requests: int = 0
    served_token_percent: Optional[float] = None
    unread_builds: int = 0


@dataclass
class Rerecord:
    """One claim and what its build did."""

    build: str
    claimed: float
    root: str = ""
    agent: str = ""
    status: str = NO_BUILD
    started: Optional[float] = None
    finished: Optional[float] = None
    published: Optional[float] = None
    before: Optional[Side] = None
    after: Optional[Side] = None

    @property
    def lease_seconds(self) -> Optional[float]:
        """finished minus started; None until the build has both."""
        if self.started is None or self.finished is None:
            return None
        return self.finished - self.started


@dataclass
class BuildLines:
    """A presubmit build's replay-mode lines, or that it was left unread; `final` when another window would not differ."""

    lines: List[AR.Line] = field(default_factory=list)
    unread: bool = False
    final: bool = True


@dataclass
class Budget:
    """One window's reads: builds examined, builds read in full, and bytes it may still spend."""

    bytes_left: int
    examined: int = 0
    replaying: int = 0


def replay_lines(text: str, build: str) -> List[AR.Line]:
    """The replay-mode request lines `build`'s presubmit wrote, as analyze_replay reads them; others are skipped."""
    out = []
    for raw in text.splitlines():
        entry = G.parse_line(raw)
        if entry is None or entry.get(F.MODE) != G.REPLAY_MODE or not AR.dated(entry):
            continue
        job = entry.get(F.JOB)
        if not isinstance(job, dict) or job.get(F.JOB_KIND) != G.PRESUBMIT_KIND or job.get(F.JOB_BUILD) != build:
            continue
        try:
            out.append(AR.Line.from_entry(entry))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def served_share(side: Side, builds: Sequence[BuildLines]) -> Side:
    """Fill `side` from the builds started in it: runs and requests summarize counts, and its served share."""
    lines = [line for b in builds for line in b.lines]
    side.unread_builds = sum(1 for b in builds if b.unread)
    if lines:
        report = AR.summarize(sorted(lines, key=lambda line: line.ts), top=len(lines))
        side.requests = report[AR_REQUESTS]
        side.runs = len({row[AR_BUILD] for row in report[AR_PER_CONVERSATION]})
        side.served_token_percent = report[AR_SERVED_TOKEN_PERCENT] if side.requests else None
    return side


def windows(published: float, previous: Optional[float], following: Optional[float],
            now: float) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """([start, end) before, [start, end) after) a first publish record at `published`, cut at its neighbours."""
    before_start = published - BEFORE_HOURS * SECONDS_PER_HOUR
    if previous is not None:
        before_start = max(before_start, previous)
    after_end = min(published + AFTER_HOURS * SECONDS_PER_HOUR, now)
    if following is not None:
        after_end = min(after_end, following)
    return (before_start, published), (published, after_end)


def neighbours(at: float, cuts: Set[float]) -> Tuple[Optional[float], Optional[float]]:
    """The latest cut before `at` and the earliest after it."""
    earlier = [c for c in cuts if c < at]
    later = [c for c in cuts if c > at]
    return (max(earlier) if earlier else None), (min(later) if later else None)


def day_of(epoch: float) -> str:
    return time.strftime(DAY_FORMAT, time.gmtime(epoch))


class Report:
    def __init__(self, *, cache_bucket: str, shadow_bucket: str, run: Run, days: int = DEFAULT_DAYS,
                 logs_root: str = DEFAULT_LOGS_ROOT, cases: Sequence[str] = (),
                 clock: Callable[[], float] = time.time):
        self.cache_bucket = cache_bucket
        self.days = days
        self.logs_root = logs_root.rstrip("/")
        # Each cache build's first record's time, read in first_publish().
        self.first_records: Dict[str, float] = {}
        self.run = run
        self.clock = clock
        # The recordings' window reaches back past the first claim's before side,
        # and as far again for a re-record claimed before `--days` that published inside them.
        recordings_hours = days * SECONDS_PER_DAY / SECONDS_PER_HOUR + 2 * BEFORE_HOURS
        self.gate = G.Gate(cache_bucket=cache_bucket, shadow_bucket=shadow_bucket, cases=cases, build="", run=run,
                           clock=clock, max_age_hours=recordings_hours)

    def _phase(self, phase: str, call: Callable[[], object]):
        """`call()`, its failures as ReportError(class, phase)."""
        try:
            return call()
        except G.GateError as exc:
            raise ReportError(str(exc), phase)
        except FC.ListFailed as exc:
            raise ReportError(str(exc), phase)
        except FC.Refused:
            raise ReportError(REFUSED, phase)

    # ─── The claims ──────────────────────────────────────────────────────────

    def rerecords(self, since: float) -> List[Rerecord]:
        """Every claim created after `since`, oldest first, with the root and agent its body names."""
        listed = [(created, key) for created, key in self._phase(PHASE_CLAIMS, self.gate.claims) if created > since]
        listed.sort()
        if not listed:
            return []
        urls = [f"gs://{self.cache_bucket}/{key}" for _, key in listed]
        bodies = self._phase(PHASE_CLAIMS, lambda: self.gate.read_objects(urls, G.READ_CLAIMS))
        out = []
        for (created, key), text in zip(listed, bodies):
            build = G.CLAIM_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            try:
                body = json.loads(text)
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            root, agent = body.get(CLAIM_ROOT), body.get(CLAIM_AGENT)
            out.append(Rerecord(build=build, claimed=created,
                                root=root[:ROOT_SHOWN_CHARS] if isinstance(root, str) and P.ROOT_RE.match(root) else "",
                                agent=agent if agent in G.AGENTS else ""))
        return out

    # ─── The Prow builds ─────────────────────────────────────────────────────

    def _prow_file(self, build: str, name: str) -> Optional[Dict[str, object]]:
        """A build's Prow file as a map, None when it does not exist."""
        url = f"{self.logs_root}/{RERECORD_JOB_NAME}/{build}/{name}"
        proc = self.run(READ_BUILD, ["gcloud", "storage", "cat", url], GCLOUD_TIMEOUT_SECONDS, env=GCLOUD_ENV)
        if proc is None:
            raise ReportError(READ_BUILD_FAILED, PHASE_BUILDS)
        if proc.returncode != 0:
            if FC.LS_MATCHED_NOTHING_RE.search((proc.stderr or b"").decode(TEXT_ENCODING, "replace")):
                return None
            raise ReportError(f"{READ_BUILD_FAILED}_{collect_shadow.error_class(proc.stderr)}", PHASE_BUILDS)
        try:
            doc = json.loads(proc.stdout.decode(TEXT_ENCODING, "replace"))
        except ValueError:
            raise ReportError(BUILD_RECORD_UNREADABLE, PHASE_BUILDS)
        if not isinstance(doc, dict):
            raise ReportError(BUILD_RECORD_UNREADABLE, PHASE_BUILDS)
        return doc

    def prow_build(self, rerecord: Rerecord) -> None:
        """Set the claim's status, start and finish from its Prow build."""
        started = self._prow_file(rerecord.build, STARTED_FILE)
        if started is None:
            return
        rerecord.started = prow_time(started)
        finished = self._prow_file(rerecord.build, FINISHED_FILE)
        if finished is None:
            rerecord.status = RUNNING
            return
        rerecord.finished = prow_time(finished)
        if rerecord.finished < rerecord.started:
            raise ReportError(BUILD_RECORD_UNREADABLE, PHASE_BUILDS)
        if finished.get(PROW_RESULT) == PROW_ABORTED:
            rerecord.status = ABORTED
        else:
            rerecord.status = PASSED if finished.get(PROW_PASSED_KEY) is True else FAILED

    # ─── The publish records ─────────────────────────────────────────────────

    def first_publish(self, rerecords: Sequence[Rerecord]) -> None:
        """Set each claim's first publish record's time, when its build's newest record names the re-record job."""
        wanted = {r.build for r in rerecords}
        if not wanted:
            return
        fetcher = FC.Fetcher(bucket=self.cache_bucket, version="", run=self.gate._fetch_run, clock=self.clock)
        first: Dict[str, float] = {}
        newest: Dict[str, Tuple[float, str]] = {}
        for created, key in self._phase(PHASE_RECORDS, fetcher.listed):
            build = FC.RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            # Every build's first record, for the recordings' cuts (shares()).
            self.first_records[build] = min(self.first_records.get(build, created), created)
            if build not in wanted:
                continue
            first[build] = min(first.get(build, created), created)
            newest[build] = max(newest.get(build, (created, key)), (created, key))
        if not newest:
            return
        with tempfile.TemporaryDirectory(prefix=G.STAGING_PREFIX) as stage:
            records = self._phase(PHASE_RECORDS,
                                  lambda: fetcher._read_records([key for _, key in newest.values()], stage))
        for r in rerecords:
            record = records.get(newest[r.build][1]) if r.build in newest else None
            if isinstance(record, dict) and fetcher._job_name(record) == RERECORD_JOB_NAME:
                r.published = first[r.build]

    # ─── The presubmits ──────────────────────────────────────────────────────

    def build_lines(self, day: str, build: str, budget: Budget) -> BuildLines:
        """A presubmit build's replay-mode lines, read within `budget` (module docstring)."""
        if budget.examined >= MAX_BUILDS_EXAMINED_PER_WINDOW:
            return BuildLines(unread=True, final=False)
        budget.examined += 1
        listed = self.gate.segments(day, build, G.Evidence(), budget=LIST_EVERY_SEGMENT)
        first = G.within(listed, FIRST_BYTES_PER_BUILD)
        if not first:
            return BuildLines()
        size = sum(s for _, s in first)
        if size > MAX_BYTES_PER_BUILD:
            return BuildLines(unread=True)
        if size > budget.bytes_left:
            return BuildLines(unread=True, final=False)
        budget.bytes_left -= size
        text = self.gate.read_segments([url for url, _ in first])
        if not replay_lines(text, build):
            return BuildLines()
        if budget.replaying >= MAX_REPLAYING_BUILDS_PER_WINDOW:
            return BuildLines(unread=True, final=False)
        rest = listed[len(first):]
        more = sum(s for _, s in rest)
        if size + more > MAX_BYTES_PER_BUILD:
            return BuildLines(unread=True)
        if more > budget.bytes_left:
            return BuildLines(unread=True, final=False)
        budget.replaying += 1
        if rest:
            budget.bytes_left -= more
            text += self.gate.read_segments([url for url, _ in rest])
        return BuildLines(lines=replay_lines(text, build))

    def shares(self, rerecords: Sequence[Rerecord], since: float, now: float) -> Dict[str, Side]:
        """Each UTC day's served share, by day, and each published re-record's before and after sides.

        A re-record's sides are cut at every other recording's first record. Each
        day and side reads within a Budget of its own, through one cache of the
        builds read in full or found not replaying (module docstring).
        """
        days: Dict[str, Side] = {}
        start = since - since % SECONDS_PER_DAY
        while start <= now:
            days[day_of(start)] = Side(start, min(start + SECONDS_PER_DAY, now))
            start += SECONDS_PER_DAY
        sides: List[Tuple[Rerecord, Side, Side]] = []
        if any(r.published is not None for r in rerecords):
            recordings = self._phase(PHASE_RECORDINGS, self.gate.recordings)
            cuts = {self.first_records[b] for b in recordings.builds if b in self.first_records} | {
                r.published for r in rerecords if r.published is not None}
            for r in rerecords:
                if r.published is None:
                    continue
                previous, following = neighbours(r.published, cuts)
                (b0, b1), (a0, a1) = windows(r.published, previous, following, now)
                sides.append((r, Side(b0, b1), Side(a0, a1)))
        earliest = min([side.start for _, side, _ in sides] + [side.start for side in days.values()])
        builds = self._phase(PHASE_PRESUBMITS, lambda: self.gate.presubmit_builds(earliest, G.Evidence()))
        cache: Dict[str, BuildLines] = {}
        window_bytes = min(MAX_BYTES_PER_WINDOW, MAX_BYTES_PER_REPORT // (len(days) + 2 * len(sides)))

        def lines_in(side: Side) -> List[BuildLines]:
            out = []
            budget = Budget(bytes_left=window_bytes)
            for stamp, build in builds:
                started = G.snowflake_seconds(build)
                if started is None or not side.start <= started < side.end:
                    continue
                if build in cache:
                    out.append(cache[build])
                    continue
                read = self._phase(PHASE_PRESUBMITS, lambda: self.build_lines(stamp, build, budget))
                if read.final:
                    cache[build] = read
                out.append(read)
            return out

        for side in days.values():
            served_share(side, lines_in(side))
        for r, before, after in sides:
            r.before = served_share(before, lines_in(before))
            r.after = served_share(after, lines_in(after))
        return days

    # ─── The report ──────────────────────────────────────────────────────────

    def collect(self) -> Dict[str, object]:
        """The report as a map; ReportError on a read that failed."""
        now = self.clock()
        since = now - self.days * SECONDS_PER_DAY
        rerecords = self.rerecords(since)
        for r in rerecords:
            self.prow_build(r)
        self.first_publish(rerecords)
        days = self.shares(rerecords, since, now)
        return summary(rerecords, since, now, self.days, days)


def prow_time(doc: Dict[str, object]) -> float:
    """A Prow file's timestamp in epoch seconds; ReportError when it has none or it is not finite."""
    value = doc.get(PROW_TIMESTAMP)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReportError(BUILD_RECORD_UNREADABLE, PHASE_BUILDS)
    return float(value)


def iso(epoch: Optional[float]) -> Optional[str]:
    return G.iso(epoch) if epoch is not None else None


def side_map(side: Optional[Side]) -> Optional[Dict[str, object]]:
    if side is None:
        return None
    return {OUT_START: iso(side.start), OUT_END: iso(side.end), OUT_RUNS: side.runs, OUT_REQUESTS: side.requests,
            OUT_SERVED_TOKEN_PERCENT: side.served_token_percent, OUT_UNREAD_BUILDS: side.unread_builds}


def summary(rerecords: Sequence[Rerecord], since: float, now: float, days: int,
            day_shares: Optional[Dict[str, Side]] = None) -> Dict[str, object]:
    """Per UTC day from `since` to `now`: re-records, lease time, builds running or missing and the presubmits'
    served share; then each re-record."""
    table: Dict[str, Dict[str, object]] = {}

    def row_of(stamp: str) -> Dict[str, object]:
        return table.setdefault(stamp, {OUT_DAY: stamp, OUT_RERECORDS: 0, OUT_LEASE_SECONDS: 0.0, RUNNING: 0,
                                        NO_BUILD: 0})

    day = since - since % SECONDS_PER_DAY
    while day <= now:
        row_of(day_of(day))
        day += SECONDS_PER_DAY
    for stamp, side in (day_shares or {}).items():
        row_of(stamp)[OUT_PRESUBMITS] = side_map(side)
    rows = []
    for r in rerecords:
        entry = row_of(day_of(r.claimed))
        entry[OUT_RERECORDS] += 1  # type: ignore[operator]
        if r.lease_seconds is not None:
            entry[OUT_LEASE_SECONDS] += r.lease_seconds  # type: ignore[operator]
        if r.status in (RUNNING, NO_BUILD):
            entry[r.status] += 1  # type: ignore[operator]
        rows.append({OUT_BUILD: r.build, OUT_CLAIMED: iso(r.claimed), OUT_DAY: day_of(r.claimed), OUT_ROOT: r.root,
                     OUT_AGENT: r.agent, OUT_STATUS: r.status, OUT_STARTED: iso(r.started),
                     OUT_FINISHED: iso(r.finished), OUT_LEASE_SECONDS: r.lease_seconds,
                     OUT_PUBLISHED: iso(r.published), OUT_BEFORE: side_map(r.before), OUT_AFTER: side_map(r.after)})
    return {OUT_EVENT: EVENT, OUT_NOW: iso(now), OUT_SINCE: iso(since), OUT_DAYS: days, OUT_EXCLUDED: EXCLUDED,
            OUT_WINDOW_HOURS: {OUT_BEFORE: BEFORE_HOURS, OUT_AFTER: AFTER_HOURS},
            OUT_PER_DAY: list(table.values()), OUT_RERECORDS: rows}


def duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return NOT_SHOWN
    minutes = int(seconds // SECONDS_PER_MINUTE)
    return f"{minutes // SECONDS_PER_MINUTE}h{minutes % SECONDS_PER_MINUTE:02d}m"


def share(side: Optional[Dict[str, object]]) -> str:
    if side is None:
        return NOT_SHOWN
    percent = side[OUT_SERVED_TOKEN_PERCENT]
    text = NOT_SHOWN if percent is None else f"{percent}%"
    unread = f", {side[OUT_UNREAD_BUILDS]} unread" if side[OUT_UNREAD_BUILDS] else ""
    return f"{text} ({side[OUT_RUNS]} runs{unread})"


def render(report: Dict[str, object]) -> str:
    """The report as text: the per-day table, then a row per re-record."""
    lines = [f"Re-records since {report[OUT_SINCE]} ({report[OUT_DAYS]} days); {report[OUT_EXCLUDED]}.",
             "day         re-records  lease     running  no build  served share of replaying presubmits (runs)"]
    for d in report[OUT_PER_DAY]:  # type: ignore[union-attr]
        lines.append(f"{d[OUT_DAY]}  {d[OUT_RERECORDS]:<10}  {duration(d[OUT_LEASE_SECONDS]):<8}  {d[RUNNING]:<7}  "
                     f"{d[NO_BUILD]:<8}  {share(d.get(OUT_PRESUBMITS))}")
    rows = report[OUT_RERECORDS]
    if rows:
        hours = report[OUT_WINDOW_HOURS]
        lines.append(f"Served share of replaying presubmits started up to {hours[OUT_BEFORE]:g} h before each "  # type: ignore[index]
                     f"re-record's first publish and up to {hours[OUT_AFTER]:g} h after, "  # type: ignore[index]
                     "cut at other recordings:")
        for r in rows:  # type: ignore[union-attr]
            lines.append(f"  {r[OUT_BUILD]}  claimed {r[OUT_CLAIMED]}  {r[OUT_STATUS]}  "
                         f"lease {duration(r[OUT_LEASE_SECONDS])}  published {r[OUT_PUBLISHED] or NOT_SHOWN}  "
                         f"root {r[OUT_ROOT] or NOT_SHOWN}  before {share(r[OUT_BEFORE])}  "
                         f"after {share(r[OUT_AFTER])}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None, run: Run = G.default_run,
         clock: Callable[[], float] = time.time) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--cache-bucket", default=G.DEFAULT_CACHE_BUCKET)
    parser.add_argument("--shadow-bucket", default=G.DEFAULT_SHADOW_BUCKET)
    parser.add_argument("--cases-file", default=G.DEFAULT_CASES_FILE, help="the cases presubmits replay")
    parser.add_argument("--logs-root", default=DEFAULT_LOGS_ROOT, help="where Prow uploads the job's builds")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="claims created in this many days back")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    for name in ("cache_bucket", "shadow_bucket"):
        if not P.BUCKET_RE.match(getattr(args, name)):
            parser.error(f"--{name.replace('_', '-')} is not a bucket name")
    logs_bucket = args.logs_root[len(LOGS_ROOT_PREFIX):].split("/", 1)[0]
    if not args.logs_root.startswith(LOGS_ROOT_PREFIX) or not P.BUCKET_RE.match(logs_bucket):
        parser.error(f"--logs-root is not a {LOGS_ROOT_PREFIX} URL")
    if args.days < 1:
        parser.error("--days must be at least 1")
    try:
        with open(args.cases_file, encoding=TEXT_ENCODING) as handle:
            cases = G.parse_case_list(handle.read())
    except OSError:
        parser.error(f"--cases-file {args.cases_file} cannot be read")
    if cases is None:
        parser.error(f"--cases-file {args.cases_file} names an entry that is not a case id")
    report = Report(cache_bucket=args.cache_bucket, shadow_bucket=args.shadow_bucket, run=run, days=args.days,
                    logs_root=args.logs_root, cases=cases or [], clock=clock)
    try:
        out = report.collect()
    except ReportError as exc:
        error, phase = exc.args
        failure = {OUT_EVENT: EVENT, OUT_ERROR: error, OUT_PHASE: phase}
        print(json.dumps(failure, sort_keys=True) if args.json else f"error: {error} (reading {phase})",
              file=sys.stdout if args.json else sys.stderr)
        return EXIT_ERROR
    print(json.dumps(out, indent=2, sort_keys=True) if args.json else render(out))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
