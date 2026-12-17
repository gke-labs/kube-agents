"""Report the re-record job's runs per UTC day: how many, their lease time, and the served share around each.

Read-only; nothing calls it. It answers whether the re-record job
(hack/replay-proxy/README.md, "Re-recording after main's prompts move") earns
its leases: run it over a week with the job on and a week with it off.

A re-record is a claim, gs://<cache>/rerecord-claims/<build>.json, created in
the last `--days` days: the gate writes one only on a tick that triggers,
holding the lease, so a tick that stopped at the gate wrote none and is no
re-record. A claim's run that failed later is still one, with its result.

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
  presubmit builds (Prow build id dated) from BEFORE_HOURS before it, or the
  previous re-record's first record if later, up to it; and from it up to
  AFTER_HOURS later, the next re-record's first record, or now, whichever is
  first. Lines of cases REPLAY_SERVE_CASES does not list are left out, as
  summarize leaves them out. Each side reports its runs, presubmit builds with
  a replay-mode line, so a reader sees how thin the sample is, and builds left
  unread (over MAX_BYTES_PER_BUILD, or past MAX_BYTES_PER_REPORT).

Exits 0 with the report, 1 on a read that failed or a key or record outside the
layout, naming its class and phase, never a tool's own text.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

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
# The served-share windows around a re-record's first publish record.
BEFORE_HOURS = 24.0
AFTER_HOURS = 24.0
# Each presubmit build is read for its earliest FIRST_BYTES_PER_BUILD (its
# whole first segment at least, G.within), and on only when that holds a
# replay-mode line of the build: the shadow-mode lanes take no more. A build
# over MAX_BYTES_PER_BUILD, or once the report has read MAX_BYTES_PER_REPORT,
# is left unread and counted.
FIRST_BYTES_PER_BUILD = G.FIRST_BYTES_PER_BUILD
MAX_BYTES_PER_BUILD = 64 * 1024 * 1024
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
EXCLUDED = "ticks that wrote no claim did not record and are not listed"
NOT_SHOWN = "-"

PASSED = "passed"
FAILED = "failed"
ABORTED = "aborted"
RUNNING = "running"
NO_BUILD = "no_build"
PROW_ABORTED = "ABORTED"
PROW_PASSED = "passed"

PHASE_CLAIMS = "claims"
PHASE_BUILDS = "prow_builds"
PHASE_RECORDS = "publish_records"
PHASE_PRESUBMITS = "presubmits"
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
    """A presubmit build's replay-mode lines, or that it was left unread."""

    lines: List[AR.Line] = field(default_factory=list)
    unread: bool = False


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
    """Fill `side` from the builds started in it: runs, requests and the served share summarize computes."""
    lines = [line for b in builds for line in b.lines]
    side.runs = sum(1 for b in builds if b.lines)
    side.unread_builds = sum(1 for b in builds if b.unread)
    if lines:
        report = AR.summarize(sorted(lines, key=lambda line: line.ts), top=0)
        side.requests = report["requests"]
        side.served_token_percent = report["served_token_percent"] if report["requests"] else None
    return side


def windows(published: float, previous: Optional[float], following: Optional[float],
            now: float) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """([start, end) before, [start, end) after) a first publish record at `published`."""
    before_start = published - BEFORE_HOURS * SECONDS_PER_HOUR
    if previous is not None:
        before_start = max(before_start, previous)
    after_end = min(published + AFTER_HOURS * SECONDS_PER_HOUR, now)
    if following is not None:
        after_end = min(after_end, following)
    return (before_start, published), (published, after_end)


def day_of(epoch: float) -> str:
    return time.strftime(DAY_FORMAT, time.gmtime(epoch))


class Report:
    def __init__(self, *, cache_bucket: str, shadow_bucket: str, run: Run, days: int = DEFAULT_DAYS,
                 logs_root: str = DEFAULT_LOGS_ROOT, clock: Callable[[], float] = time.time):
        self.cache_bucket = cache_bucket
        self.days = days
        self.logs_root = logs_root.rstrip("/")
        self.run = run
        self.clock = clock
        self.gate = G.Gate(cache_bucket=cache_bucket, shadow_bucket=shadow_bucket, cases=[], build="", run=run,
                           clock=clock)
        self.bytes_read = 0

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
        bodies = self._phase(PHASE_CLAIMS, lambda: self.gate.read_objects(urls))
        out = []
        for (created, key), text in zip(listed, bodies):
            build = G.CLAIM_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            try:
                body = json.loads(text)
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            root, agent = body.get("root"), body.get("agent")
            out.append(Rerecord(build=build, claimed=created,
                                root=root[:ROOT_SHOWN_CHARS] if isinstance(root, str) and P.ROOT_RE.match(root) else "",
                                agent=agent if agent in G.AGENTS else ""))
        return out

    # ─── The Prow builds ─────────────────────────────────────────────────────

    def _prow_file(self, build: str, name: str) -> Optional[Dict[str, object]]:
        """A build's Prow file as a map, None when it does not exist."""
        url = f"{self.logs_root}/{RERECORD_JOB_NAME}/{build}/{name}"
        proc = self.run("read_build", ["gcloud", "storage", "cat", url], GCLOUD_TIMEOUT_SECONDS, env=GCLOUD_ENV)
        if proc is None:
            raise ReportError("read_build_failed", PHASE_BUILDS)
        if proc.returncode != 0:
            if FC.LS_MATCHED_NOTHING_RE.search((proc.stderr or b"").decode(TEXT_ENCODING, "replace")):
                return None
            raise ReportError(f"read_build_failed_{collect_shadow.error_class(proc.stderr)}", PHASE_BUILDS)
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
        if finished.get(PROW_RESULT) == PROW_ABORTED:
            rerecord.status = ABORTED
        else:
            rerecord.status = PASSED if finished.get(PROW_PASSED) is True else FAILED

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

    def build_lines(self, day: str, build: str) -> BuildLines:
        """A presubmit build's replay-mode lines, read as FIRST_BYTES_PER_BUILD says."""
        listed = self.gate.segments(day, build, G.Evidence(), budget=LIST_EVERY_SEGMENT)
        first = G.within(listed, FIRST_BYTES_PER_BUILD)
        if not first:
            return BuildLines()
        size = sum(s for _, s in first)
        if size > MAX_BYTES_PER_BUILD or self.bytes_read + size > MAX_BYTES_PER_REPORT:
            return BuildLines(unread=True)
        self.bytes_read += size
        text = self.gate.read_segments([url for url, _ in first])
        if not replay_lines(text, build):
            return BuildLines()
        rest = listed[len(first):]
        more = sum(s for _, s in rest)
        if size + more > MAX_BYTES_PER_BUILD or self.bytes_read + more > MAX_BYTES_PER_REPORT:
            return BuildLines(unread=True)
        if rest:
            self.bytes_read += more
            text += self.gate.read_segments([url for url, _ in rest])
        return BuildLines(lines=replay_lines(text, build))

    def shares(self, rerecords: Sequence[Rerecord]) -> None:
        """Fill each published re-record's before and after sides."""
        published = sorted(r.published for r in rerecords if r.published is not None)
        if not published:
            return
        now = self.clock()
        sides: List[Tuple[Rerecord, Side, Side]] = []
        for r in rerecords:
            if r.published is None:
                continue
            at = published.index(r.published)
            previous = published[at - 1] if at > 0 else None
            following = published[at + 1] if at + 1 < len(published) else None
            (b0, b1), (a0, a1) = windows(r.published, previous, following, now)
            sides.append((r, Side(b0, b1), Side(a0, a1)))
        since = min(side.start for _, side, _ in sides)
        builds = self._phase(PHASE_PRESUBMITS, lambda: self.gate.presubmit_builds(since, G.Evidence()))
        cache: Dict[str, BuildLines] = {}

        def lines_in(side: Side) -> List[BuildLines]:
            out = []
            for stamp, build in builds:
                started = G.snowflake_seconds(build)
                if started is None or not side.start <= started < side.end:
                    continue
                if build not in cache:
                    cache[build] = self._phase(PHASE_PRESUBMITS, lambda: self.build_lines(stamp, build))
                out.append(cache[build])
            return out

        for r, before, after in sides:
            r.before = served_share(before, lines_in(before))
            r.after = served_share(after, lines_in(after))

    # ─── The report ──────────────────────────────────────────────────────────

    def collect(self) -> Dict[str, object]:
        """The report as a map; ReportError on a read that failed."""
        now = self.clock()
        since = now - self.days * SECONDS_PER_DAY
        rerecords = self.rerecords(since)
        for r in rerecords:
            self.prow_build(r)
        self.first_publish(rerecords)
        self.shares(rerecords)
        return summary(rerecords, since, now, self.days)


def prow_time(doc: Dict[str, object]) -> float:
    """A Prow file's timestamp in epoch seconds; ReportError when it has none."""
    value = doc.get(PROW_TIMESTAMP)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReportError(BUILD_RECORD_UNREADABLE, PHASE_BUILDS)
    return float(value)


def iso(epoch: Optional[float]) -> Optional[str]:
    return G.iso(epoch) if epoch is not None else None


def side_map(side: Optional[Side]) -> Optional[Dict[str, object]]:
    if side is None:
        return None
    return {"start": iso(side.start), "end": iso(side.end), "runs": side.runs, "requests": side.requests,
            "served_token_percent": side.served_token_percent, "unread_builds": side.unread_builds}


def summary(rerecords: Sequence[Rerecord], since: float, now: float, days: int) -> Dict[str, object]:
    """Per UTC day from `since` to `now`: re-records, lease time and builds running or missing; then each re-record."""
    table: Dict[str, Dict[str, object]] = {}

    def row_of(stamp: str) -> Dict[str, object]:
        return table.setdefault(stamp, {"day": stamp, "rerecords": 0, "lease_seconds": 0.0, RUNNING: 0, NO_BUILD: 0})

    day = since - since % SECONDS_PER_DAY
    while day <= now:
        row_of(day_of(day))
        day += SECONDS_PER_DAY
    rows = []
    for r in rerecords:
        entry = row_of(day_of(r.claimed))
        entry["rerecords"] += 1  # type: ignore[operator]
        if r.lease_seconds is not None:
            entry["lease_seconds"] += r.lease_seconds  # type: ignore[operator]
        if r.status in (RUNNING, NO_BUILD):
            entry[r.status] += 1  # type: ignore[operator]
        rows.append({"build": r.build, "claimed": iso(r.claimed), "day": day_of(r.claimed), "root": r.root,
                     "agent": r.agent, "status": r.status, "started": iso(r.started), "finished": iso(r.finished),
                     "lease_seconds": r.lease_seconds, "published": iso(r.published),
                     "before": side_map(r.before), "after": side_map(r.after)})
    return {"event": EVENT, "now": iso(now), "since": iso(since), "days": days, "excluded": EXCLUDED,
            "window_hours": {"before": BEFORE_HOURS, "after": AFTER_HOURS},
            "per_day": list(table.values()), "rerecords": rows}


def duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return NOT_SHOWN
    minutes = int(seconds // SECONDS_PER_MINUTE)
    return f"{minutes // SECONDS_PER_MINUTE}h{minutes % SECONDS_PER_MINUTE:02d}m"


def share(side: Optional[Dict[str, object]]) -> str:
    if side is None:
        return NOT_SHOWN
    percent = side["served_token_percent"]
    text = NOT_SHOWN if percent is None else f"{percent}%"
    unread = f", {side['unread_builds']} unread" if side["unread_builds"] else ""
    return f"{text} ({side['runs']} runs{unread})"


def render(report: Dict[str, object]) -> str:
    """The report as text: the per-day table, then a row per re-record."""
    lines = [f"Re-records since {report['since']} ({report['days']} days); {report['excluded']}.",
             "day         re-records  lease     running  no build"]
    for d in report["per_day"]:  # type: ignore[union-attr]
        lines.append(f"{d['day']}  {d['rerecords']:<10}  {duration(d['lease_seconds']):<8}  {d[RUNNING]:<7}  "
                     f"{d[NO_BUILD]}")
    rows = report["rerecords"]
    if rows:
        hours = report["window_hours"]
        lines.append(f"Served share of replaying presubmits, {hours['before']:g} h before each re-record's first "  # type: ignore[index]
                     f"publish and up to {hours['after']:g} h after:")  # type: ignore[index]
        for r in rows:  # type: ignore[union-attr]
            lines.append(f"  {r['build']}  claimed {r['claimed']}  {r['status']}  lease {duration(r['lease_seconds'])}"
                         f"  root {r['root'] or NOT_SHOWN}  before {share(r['before'])}  after {share(r['after'])}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None, run: Run = G.default_run,
         clock: Callable[[], float] = time.time) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--cache-bucket", default=G.DEFAULT_CACHE_BUCKET)
    parser.add_argument("--shadow-bucket", default=G.DEFAULT_SHADOW_BUCKET)
    parser.add_argument("--logs-root", default=DEFAULT_LOGS_ROOT, help="where Prow uploads the job's builds")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="claims created in this many days back")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    for name in ("cache_bucket", "shadow_bucket"):
        if not P.BUCKET_RE.match(getattr(args, name)):
            parser.error(f"--{name.replace('_', '-')} is not a bucket name")
    if not args.logs_root.startswith(LOGS_ROOT_PREFIX):
        parser.error(f"--logs-root is not a {LOGS_ROOT_PREFIX} URL")
    if args.days < 1:
        parser.error("--days must be at least 1")
    report = Report(cache_bucket=args.cache_bucket, shadow_bucket=args.shadow_bucket, run=run, days=args.days,
                    logs_root=args.logs_root, clock=clock)
    try:
        out = report.collect()
    except ReportError as exc:
        error, phase = exc.args
        failure = {"event": EVENT, "error": error, "phase": phase}
        print(json.dumps(failure, sort_keys=True) if args.json else f"error: {error} (reading {phase})",
              file=sys.stdout if args.json else sys.stderr)
        return EXIT_ERROR
    print(json.dumps(out, indent=2, sort_keys=True) if args.json else render(out))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
