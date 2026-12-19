"""Decide whether the re-record job records now: main's prompts moved since the newest recording.

The re-record job (hack/replay-proxy/README.md, "Re-recording after main's
prompts move") runs every half hour. This decides, from reads of the two
buckets alone, whether that tick spends a lease and model calls on recording
the cases presubmits replay (hack/eval/replay-presubmit-cases.txt), and prints
one JSON line saying so and why. The job records only when `trigger` is true.

The checks, in order, each a `reason` when it stops the tick:
- `switched_off`: EVAL_REPLAY_RERECORD is not `true` (the job's kill switch).
- `skip_window`: the nightly's checkout (NIGHTLY_HOUR_UTC) is less than
  SKIP_BEFORE_NIGHTLY_HOURS away (or less than SKIP_AFTER_NIGHTLY_HOURS past,
  zero by default): the nightly records the same main then.
- `cap_reached`: CAP claims were written in the last CAP_WINDOW_HOURS (below).
- `no_cases`: the case list names none.
- `no_record`: no trusted record in the window graded a listed case, so there
  is no recording to compare with; the nightly is the fix for that.
- `no_evidence`: no front-door or platform root absent from the recordings
  was seen in runs of MIN_PRS different pull requests. A root a claim in the
  window named does not count once a recording whose Prow build started after
  the claim lacks it (settled_roots()): main is taken not to produce it, as
  when stacked pull requests share an unmerged prompt change.
- `new_root`: one was, and this tick triggers.

The recordings: the publish records under gs://<cache>/replay-cache/builds/
younger than `--max-age-hours`, of the presubmit's mode and forge, whose
newest record lists a graded run of a listed case: the builds a presubmit's
fetch keeps (fetch_cache.py --cases). Only the recorder can write that bucket.
Their roots are the union of each build's newest `root_counts`
(publish_cache.RECORD_ROOT_COUNTS), every normalizer version; a root carries
the LiteLLM setup and the normalizer version in its settings hash, so a
normalizer or LiteLLM change shows as new roots too. The newest recording is
the build among them whose first record is newest; its first record's
creation time is T0.

The evidence: presubmit runs' shadow lines under
gs://<shadow>/replay-shadow/presubmit/<day>/<build>/logs/, for builds whose
Prow build id (a snowflake that dates the job's start) is at or after T0. A
presubmit's base is main's head when the job is created, and every recording
runs a checkout of main made before its first record, so such a run's base
descends from the newest recording's commit: a root it shows that no recording
has is main's change, or the pull request's own. Only lines of the front door
(eval_agent profile `default`) and the platform agent (`platform`) whose eval
run tag names a listed case count: replay serves only those, and the recorder
publishes no untagged request's answer, so an untagged conversation's root (a
platform session no card or run started) is in no recording however often it
runs. A line's root is `<diag_settings_hash>-<diag_message_hashes[0]>`, the
root the recorder counts. A run shows a root when MIN_LINES_PER_RUN of its lines carry
it. A root triggers when runs of MIN_PRS different pull requests show it: a
pull request's own prompt change shows in its own runs alone. The newest
builds are read first, from their earliest segments: each for its first
FIRST_BYTES_PER_BUILD (at least the first segment), and on to MAX_BYTES_PER_BUILD only once those show a
replaying run on the recording's model; at most MAX_BUILDS builds with lines to
count, MAX_BUILDS_EXAMINED looked at and MAX_BYTES_PER_TICK in all. A segment
larger than MAX_SEGMENT_BYTES is none the collector writes: it is skipped and
counted. Reading stops once a root triggers.

These lines are pull-request data: a pull request's code writes them, and a
pull request could fake runs of other pull requests under its own prefix, so
faked lines can choose when the capped re-records happen. They never become
answers: the re-record runs main's code as the recorder.

The cap: before it triggers, this writes a claim,
gs://<cache>/rerecord-claims/<build>.json (`--build`, the job's BUILD_ID), and
counts the claims created in the last CAP_WINDOW_HOURS. A claim is written once
(`--no-clobber`), when the job holds its lease and before the install, so a run
that fails later still counts, and a claim that cannot be written or listed
back, or that a racing tick's would push past the cap, stops the tick as an
error. The prefix is outside replay-cache/, so no fetch lists it; the bucket's
lifecycle deletes claims with everything else.

`--dry-run` decides without writing a claim (`trigger` then says what the job
would do): the job's first call, before it leases, so a tick that gets no
project spends none of the cap; the second call, holding the lease, decides
again and claims. Exits 0 on a decision, 1 on an error (`error` names its
class: a listing or read that failed, a record or key outside the layout, a
claim that did not stick), with `trigger` false. A claim that cannot be read
is `read_claims_failed_*`.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import collect_shadow
import fetch_cache as FC
import publish_cache as P
import schema as F
import spool

DEFAULT_CACHE_BUCKET = "kube-agents-replay-cache"
DEFAULT_SHADOW_BUCKET = "kube-agents-replay-shadow"
SHADOW_ROOT = collect_shadow.BUCKET_ROOT
PRESUBMIT_KIND = "presubmit"
LOGS_DIR = "logs"
# The cases presubmits replay, relative to the repository root (hack/ci-env.sh's REPLAY_PRESUBMIT_CASES_FILE).
DEFAULT_CASES_FILE = "hack/eval/replay-presubmit-cases.txt"
COMMENT = "#"
# The job's kill switch: anything but this value in it stops the tick.
SWITCH_ENV = "EVAL_REPLAY_RERECORD"
SWITCH_ON = "true"
# The claims, one object per triggering tick, and the cap on them.
CLAIMS_DIR = "rerecord-claims"
CLAIM_KEY_RE = re.compile(rf"^{CLAIMS_DIR}/({P.BUILD_PATTERN})\.json\Z")
CAP = 4
CAP_WINDOW_HOURS = 24.0
# The nightly's checkout (ci-kube-agents-eval-nightly's cron, 00:00 UTC) and
# the hours before it a tick never triggers, since the nightly records the same
# main soon after. None after it: fetch_cache keeps a re-record build out of
# every night (RERECORD_JOB_NAME), so one landing beside the nightly's shards
# never joins their night.
NIGHTLY_HOUR_UTC = 0
SKIP_BEFORE_NIGHTLY_HOURS = 2.0
SKIP_AFTER_NIGHTLY_HOURS = 0.0
HOURS_PER_DAY = 24
SECONDS_PER_HOUR = FC.SECONDS_PER_HOUR
# The evidence rule.
MIN_PRS = 2
MIN_LINES_PER_RUN = 3
# eval_agent's profile (`<profile>;<source>`, deploy/docker/patches/eval_run_tag.py):
# the front door, which runs as Hermes' default profile, and the platform agent.
AGENTS = ("default", "platform")
AGENT_SEPARATOR = ";"
# eval_run: `<run>/<case>/<rep>` (replay_proxy.EVAL_RUN_RE); the case is the middle part.
TAG_SEPARATOR = "/"
TAG_PARTS = 3
TAG_CASE_INDEX = 1
# How much of the presubmit traffic a tick reads. A pull request can create
# folders under its prefix, so each build is first read for its earliest
# FIRST_BYTES_PER_BUILD only (at least its first segment, which can be larger:
# MAX_SEGMENT_BYTES below), and read on to MAX_BYTES_PER_BUILD only once that
# shows it is a replaying run on the recording's model (a line in replay mode
# that model answered, for this build); a build that does not takes no slot.
# Reading stops at MAX_BUILDS builds that had lines to count, at
# MAX_BUILDS_EXAMINED builds looked at, or at MAX_BYTES_PER_TICK read, so a
# tick reads at most that much however many folders are planted. No line past
# MAX_LINE_CHARS is parsed (a request line holds hashes, a few KiB).
MAX_BUILDS = 30
MAX_BUILDS_EXAMINED = 400
FIRST_BYTES_PER_BUILD = 1024 * 1024
MAX_BYTES_PER_BUILD = 8 * 1024 * 1024
MAX_BYTES_PER_TICK = 256 * 1024 * 1024
MAX_LINE_CHARS = 256 * 1024
# The largest segment the collector writes: spool.py closes one once it has
# reached spool.SEGMENT_MAX_BYTES, so a segment closed by size runs past that by
# part of a line. A segment larger than this plus a whole parsable line is no
# segment the collector wrote; it is skipped and counted, never read.
MAX_SEGMENT_BYTES = spool.SEGMENT_MAX_BYTES + MAX_LINE_CHARS
# A build id dated later than now by more than this is no job that ran (a
# pull request can name any folder under its prefix): it is skipped and counted.
FUTURE_SLACK_SECONDS = 10 * 60
# Only lines a replaying presubmit wrote count (schema MODE_REPLAY: the main
# smoke under EVAL_REPLAY_PRESUBMIT; the -alt, -flash and forge lanes run in
# shadow mode), and of those only the ones LiteLLM answered with the model the
# newest recording's own lines name (litellm_model_name): a root another model
# pair answers is one no re-record can record. The recording's model is read
# from its trusted lines under replay-shadow/nightly/, from the day its
# collector can have started (RECORDING_COLLECTOR_LAG_HOURS before its first
# record, at most) to the day of that record, RECORDING_SAMPLE_BYTES of them
# (at least the first segment).
REPLAY_MODE = F.MODE_REPLAY
RECORD_MODE = F.MODE_RECORD
RECORDING_KIND = "nightly"
RECORDING_COLLECTOR_LAG_HOURS = 6.0
RECORDING_SAMPLE_BYTES = 1024 * 1024
# The re-record job's own name, which fetch_cache.py keeps out of every night.
RERECORD_JOB_NAME = FC.RERECORD_JOB_NAME
# A Prow build id: a 19-digit snowflake, milliseconds since this epoch shifted
# left this many bits (scripts/eval_dashboard/nightly.py reads it the same way).
PROW_BUILD_ID_RE = re.compile(r"^[0-9]{19}\Z")
PROW_BUILD_ID_EPOCH_MS = 1288834974657
PROW_BUILD_ID_TIME_SHIFT = 22
MS_PER_SECOND = 1000
DAY_FORMAT = "%Y-%m-%d"
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SECONDS_PER_DAY = FC.SECONDS_PER_DAY
# A segment the collector uploads: `<pod>-<start ms>-<seq>.jsonl` (spool.py), read in that order.
SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*-([0-9]{1,16})-([0-9]{1,9})\.jsonl\Z")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}\Z")
# How many characters of a root the summary names.
ROOT_SHOWN_CHARS = 12
GCLOUD_TIMEOUT_SECONDS = FC.GCLOUD_TIMEOUT_SECONDS
GCLOUD_ENV = FC.GCLOUD_ENV
TEXT_ENCODING = "utf-8"
STAGING_PREFIX = "rerecord-gate-"
EXIT_DECIDED = 0
EXIT_ERROR = 1

SWITCHED_OFF = "switched_off"
SKIP_WINDOW = "skip_window"
CAP_REACHED = "cap_reached"
NO_CASES = "no_cases"
NO_RECORD = "no_record"
NO_EVIDENCE = "no_evidence"
NEW_ROOT = "new_root"
ERROR = "error"
CLAIM_FAILED = "claim_failed"
REFUSED = "refused"
RECORDING_MODEL_UNKNOWN = "recording_model_unknown"
# The kinds of the parallel copies (read_objects()), which name their error classes.
READ_SEGMENTS = "read_segments"
READ_CLAIMS = "read_claims"

Run = Callable[..., Optional[subprocess.CompletedProcess]]


class GateError(Exception):
    """A read or write the decision needs failed; `args[0]` is its class, never a tool's own text."""


@dataclass
class Recordings:
    """The trusted builds a presubmit's fetch keeps, their roots, and the newest of them."""

    builds: List[str] = field(default_factory=list)
    roots: Set[str] = field(default_factory=set)
    newest_build: str = ""
    newest_commit: str = ""
    # The newest build's first record's creation time (T0).
    newest_started: float = 0.0
    # The model LiteLLM answered the newest build's own lines with (recording_model()).
    model: str = ""
    # Roots a claim named that a recording whose build started after the claim still lacks (settled_roots()).
    settled: Set[str] = field(default_factory=set)


@dataclass
class Evidence:
    """What the presubmit lines since T0 showed."""

    builds_read: int = 0
    builds_examined: int = 0
    bytes_read: int = 0
    off_layout: int = 0
    future_builds: int = 0
    # Segments larger than MAX_SEGMENT_BYTES, skipped unread.
    oversized_segments: int = 0
    # Lines too long, or that would not parse, skipped.
    skipped_lines: int = 0
    # (agent, root) absent from the recordings -> the pull requests whose runs showed it, and those runs.
    absent: Dict[Tuple[str, str], Set[str]] = field(default_factory=dict)
    absent_builds: Dict[Tuple[str, str], Set[str]] = field(default_factory=dict)

    def triggering(self) -> Optional[Tuple[str, str]]:
        """The absent root shown by the most pull requests, when that is MIN_PRS or more."""
        ranked = sorted(self.absent.items(), key=lambda item: (-len(item[1]), item[0]))
        if ranked and len(ranked[0][1]) >= MIN_PRS:
            return ranked[0][0]
        return None


def snowflake_seconds(build: str) -> Optional[float]:
    """The start a Prow build id encodes, in epoch seconds; None for an id that is not a snowflake."""
    if not PROW_BUILD_ID_RE.match(build):
        return None
    return ((int(build) >> PROW_BUILD_ID_TIME_SHIFT) + PROW_BUILD_ID_EPOCH_MS) / MS_PER_SECOND


def in_skip_window(now: float, nightly_hour: float = NIGHTLY_HOUR_UTC, before: float = SKIP_BEFORE_NIGHTLY_HOURS,
                   after: float = SKIP_AFTER_NIGHTLY_HOURS) -> bool:
    """Whether `now` is less than `before` hours ahead of the nightly's checkout, or less than `after` past it."""
    offset = ((now % SECONDS_PER_DAY) / SECONDS_PER_HOUR - nightly_hour) % HOURS_PER_DAY
    return offset >= HOURS_PER_DAY - before or offset < after


def claims_in_window(claims: Sequence[Tuple[float, str]], now: float, hours: float = CAP_WINDOW_HOURS) -> int:
    """How many claims were created in the last `hours`."""
    oldest = now - hours * SECONDS_PER_HOUR
    return sum(1 for created, _ in claims if created > oldest)


def parse_case_list(text: str) -> Optional[List[str]]:
    """The case ids of a roster file's text (`#` comments, blank lines skipped); None when one is not a case id."""
    out: List[str] = []
    for raw in text.splitlines():
        entry = raw.split(COMMENT, 1)[0].strip()
        if not entry:
            continue
        if not FC.CASE_ID_RE.match(entry):
            return None
        if entry not in out:
            out.append(entry)
    return out


def record_roots(record: Dict[str, object]) -> Set[str]:
    """Every root a record counts more than 0 times, at any normalizer version; FC.Refused on a field out of shape."""
    counts = record.get(P.RECORD_ROOT_COUNTS)
    if counts is None:
        return set()
    if not isinstance(counts, dict):
        raise FC.Refused("a record's root counts are not a map")
    out: Set[str] = set()
    for roots in counts.values():
        if not isinstance(roots, dict):
            raise FC.Refused("a record's root counts are not a map")
        for root, count in roots.items():
            if not (isinstance(root, str) and P.ROOT_RE.match(root)) or not isinstance(count, int) \
                    or isinstance(count, bool) or count < 0:
                raise FC.Refused("a record counts a root that is not one")
            if count > 0:
                out.add(root)
    return out


def graded_cases(record: Dict[str, object]) -> Set[str]:
    """The cases a record lists a graded run of; a case that is not a string matches nothing."""
    runs = record.get(P.RECORD_RUNS)
    if not isinstance(runs, list):
        return set()
    return {r[P.RUN_CASE] for r in runs if isinstance(r, dict) and isinstance(r.get(P.RUN_CASE), str)}


def line_root(entry: Dict[str, object]) -> str:
    """A shadow line's conversation root, as publish_cache.entry_root names a saved entry's; empty without one."""
    settings = entry.get(F.DIAG_SETTINGS_HASH)
    hashes = entry.get(F.DIAG_MESSAGE_HASHES)
    first = hashes[0] if isinstance(hashes, list) and hashes else None
    root = f"{settings}{P.ROOT_SEPARATOR}{first}" if isinstance(settings, str) and isinstance(first, str) else ""
    return root if P.ROOT_RE.match(root) else ""


def line_agent(entry: Dict[str, object]) -> str:
    """The profile a line's eval_agent names when it is one of AGENTS, else empty."""
    value = entry.get(F.EVAL_AGENT)
    profile = value.split(AGENT_SEPARATOR, 1)[0] if isinstance(value, str) and AGENT_SEPARATOR in value else ""
    return profile if profile in AGENTS else ""


def line_case(entry: Dict[str, object]) -> str:
    """The case a line's eval run tag names, or empty for a line with no tag or one out of shape."""
    value = entry.get(F.EVAL_RUN)
    parts = value.split(TAG_SEPARATOR) if isinstance(value, str) else []
    case = parts[TAG_CASE_INDEX] if len(parts) == TAG_PARTS else ""
    return case if FC.CASE_ID_RE.match(case) else ""


def parse_line(raw: str) -> Optional[Dict[str, object]]:
    """A request line's fields, or None for a line too long, out of shape or not a request (pull-request data)."""
    if len(raw) > MAX_LINE_CHARS:
        return None
    try:
        entry = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or entry.get(F.EVENT) != F.REQUEST_EVENT:
        return None
    return entry


@dataclass
class RunRoots:
    """What one presubmit build's lines showed (run_roots())."""

    pr: str = ""
    counts: Dict[Tuple[str, str], int] = field(default_factory=dict)
    skipped: int = 0
    # Whether any line is this build's, in replay mode and answered by the recording's model.
    replaying: bool = False


def run_roots(text: str, build: str, cases: Set[str], model: str) -> RunRoots:
    """A presubmit build's pull request, its counted lines per (agent, root), and how many lines it skipped.

    Only request lines tagged as this build's presubmit count, written in
    replay mode and answered by `model`, and of those only the front door's
    and the platform agent's whose eval run tag names one of `cases`; the pull
    request is the one most of them name (empty when none does). A line too
    long or that would not parse is skipped and counted.
    """
    out = RunRoots()
    counts = out.counts
    prs: Dict[str, int] = {}
    for raw in text.splitlines():
        entry = parse_line(raw)
        if entry is None:
            out.skipped += 1 if raw.strip() else 0
            continue
        if entry.get(F.MODE) != REPLAY_MODE or entry.get(F.LITELLM_MODEL_NAME) != model:
            continue
        job = entry.get(F.JOB)
        if not isinstance(job, dict) or job.get(F.JOB_KIND) != PRESUBMIT_KIND or job.get(F.JOB_BUILD) != build:
            continue
        pr = job.get(F.JOB_PR)
        if not (isinstance(pr, str) and PR_RE.match(pr)):
            continue
        out.replaying = True
        agent, root = line_agent(entry), line_root(entry)
        if not agent or not root or line_case(entry) not in cases:
            continue
        prs[pr] = prs.get(pr, 0) + 1
        counts[(agent, root)] = counts.get((agent, root), 0) + 1
    out.pr = max(sorted(prs), key=lambda p: prs[p]) if prs else ""
    return out


def recording_model(text: str) -> str:
    """The model LiteLLM answered most of a recording's record-mode lines with, or empty."""
    models: Dict[str, int] = {}
    for raw in text.splitlines():
        entry = parse_line(raw)
        name = entry.get(F.LITELLM_MODEL_NAME) if entry is not None and entry.get(F.MODE) == RECORD_MODE else None
        if isinstance(name, str) and name:
            models[name] = models.get(name, 0) + 1
    return max(sorted(models), key=lambda m: models[m]) if models else ""


def default_run(kind: str, cmd: Sequence[str], timeout: float, input: Optional[bytes] = None,
                env: Optional[Dict[str, str]] = None) -> Optional[subprocess.CompletedProcess]:
    merged = dict(os.environ)
    merged.update(env or {})
    try:
        return subprocess.run(list(cmd), input=input, capture_output=True, timeout=timeout, env=merged,
                              stdin=None if input is not None else subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        return None


class Gate:
    def __init__(self, *, cache_bucket: str, shadow_bucket: str, cases: Sequence[str], build: str, run: Run,
                 clock: Callable[[], float] = time.time, max_age_hours: float = FC.DEFAULT_MAX_AGE_HOURS,
                 dry_run: bool = False):
        self.cache_bucket = cache_bucket
        self.shadow_bucket = shadow_bucket
        self.cases = frozenset(cases)
        self.build = build
        self.run = run
        self.clock = clock
        self.max_age_hours = max_age_hours
        self.dry_run = dry_run

    def _gcloud(self, kind: str, args: Sequence[str], input: Optional[bytes] = None) -> subprocess.CompletedProcess:
        """A gcloud storage call that succeeded; GateError with the failure's class otherwise."""
        proc = self.run(kind, ["gcloud", "storage", *args], GCLOUD_TIMEOUT_SECONDS, input=input, env=GCLOUD_ENV)
        if proc is None:
            raise GateError(f"{kind}_failed")
        if proc.returncode != 0:
            raise GateError(f"{kind}_failed_{collect_shadow.error_class(proc.stderr)}")
        return proc

    def _ls(self, kind: str, url: str, long: bool) -> str:
        """A listing's text; empty when it matched nothing."""
        proc = self.run(kind, ["gcloud", "storage", "ls", *(["-l"] if long else []), url], GCLOUD_TIMEOUT_SECONDS,
                        env=GCLOUD_ENV)
        if proc is None:
            raise GateError(f"{kind}_failed")
        if proc.returncode != 0:
            if FC.LS_MATCHED_NOTHING_RE.search((proc.stderr or b"").decode(TEXT_ENCODING, "replace")):
                return ""
            raise GateError(f"{kind}_failed_{collect_shadow.error_class(proc.stderr)}")
        return proc.stdout.decode(TEXT_ENCODING, "replace")

    # ─── The cap ─────────────────────────────────────────────────────────────

    def claims(self) -> List[Tuple[float, str]]:
        """(created, key) of every claim; FC.Refused on an object under the prefix that is not one."""
        prefix = f"gs://{self.cache_bucket}/"
        out = []
        for raw in self._ls("list_claims", f"{prefix}{CLAIMS_DIR}/**", long=True).splitlines():
            line = raw.strip()
            if not line or line.startswith(FC.LS_TOTAL_PREFIX):
                continue
            match = FC.LS_LINE_RE.match(raw)
            key = match.group(3)[len(prefix):] if match and match.group(3).startswith(prefix) else ""
            if not CLAIM_KEY_RE.match(key):
                raise FC.Refused("an object under the claims prefix is not a claim")
            out.append((float(calendar.timegm(time.strptime(match.group(2), FC.TIME_FORMAT))), key))
        return out

    def claim(self, summary: Dict[str, object], root: str) -> None:
        """Write this tick's claim, naming the whole `root`, once, and see it listed back; GateError(CLAIM_FAILED) otherwise."""
        key = f"{CLAIMS_DIR}/{self.build}.json"
        body = json.dumps({"build": self.build, "created": self.clock(), "reason": summary.get("reason"),
                           "root": root, "agent": summary.get("agent")}, sort_keys=True)
        try:
            self._gcloud("write_claim", ["cp", "--no-clobber", "-", f"gs://{self.cache_bucket}/{key}"],
                         input=body.encode(TEXT_ENCODING))
            listed = self.claims()
        except GateError:
            raise GateError(CLAIM_FAILED)
        if key not in {k for _, k in listed}:
            raise GateError(CLAIM_FAILED)
        if claims_in_window(listed, self.clock()) > CAP:
            raise GateError(CLAIM_FAILED)

    def settled_roots(self, claims: Sequence[Tuple[float, str]], recordings: Recordings) -> Set[str]:
        """The roots claims in the window named that a recording whose Prow build started after the claim still lacks.

        That build checked out main after the claim, so a root it lacks is taken
        as one main does not produce, such as stacked pull requests' shared
        prompt change. Any such kept build counts, even one that did not run the
        root's case (a nightly shard), so a failed re-record's root can wait for
        its claim to leave the window. The start is the build id's (snowflake_seconds()); a build id
        that is not a snowflake dates nothing and settles nothing. A night that
        checked out before the claim and published after it does not count, nor
        does the claimed re-record itself, which checked out before it claimed:
        the next re-record or night does. The root counts again once its claims
        are older than the window, so a root main cannot produce costs about
        two re-records (the claimed one and the one that settles it) per window.
        """
        oldest = self.clock() - self.max_age_hours * SECONDS_PER_HOUR
        starts = [start for start in map(snowflake_seconds, recordings.builds) if start is not None]
        after = [key for created, key in claims if created >= oldest and any(start > created for start in starts)]
        if not after:
            return set()
        out: Set[str] = set()
        for text in self.read_objects([f"gs://{self.cache_bucket}/{key}" for key in after], READ_CLAIMS):
            try:
                root = json.loads(text).get("root")
            except (ValueError, AttributeError):
                continue
            if isinstance(root, str) and P.ROOT_RE.match(root) and root not in recordings.roots:
                out.add(root)
        return out

    # ─── The recordings ──────────────────────────────────────────────────────

    def recordings(self) -> Recordings:
        """The trusted builds a presubmit's fetch of the listed cases keeps (module docstring)."""
        fetcher = FC.Fetcher(bucket=self.cache_bucket, version="", run=self._fetch_run, clock=self.clock,
                             max_age_hours=self.max_age_hours)
        try:
            listed = fetcher.listed()
        except FC.ListFailed as exc:
            raise GateError(str(exc))
        oldest = self.clock() - self.max_age_hours * SECONDS_PER_HOUR
        first: Dict[str, float] = {}
        newest: Dict[str, Tuple[float, str]] = {}
        for created, key in listed:
            build = FC.RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            first[build] = min(first.get(build, created), created)
            if created >= oldest and (build not in newest or (created, key) > newest[build]):
                newest[build] = (created, key)
        out = Recordings()
        if not newest:
            return out
        with tempfile.TemporaryDirectory(prefix=STAGING_PREFIX) as stage:
            records = fetcher._read_records([key for _, key in newest.values()], stage)
        for build, (_, key) in sorted(newest.items()):
            record = records.get(key)
            # A record that lists a graded run of a listed case is a graded build (FC.graded).
            if not isinstance(record, dict) or not fetcher._same_job(record):
                continue
            if not graded_cases(record) & self.cases:
                continue
            commit = fetcher._commit(record)
            out.builds.append(build)
            out.roots |= record_roots(record)
            if (first[build], build) > (out.newest_started, out.newest_build):
                out.newest_build, out.newest_started, out.newest_commit = build, first[build], commit
        return out

    def _fetch_run(self, kind: str, cmd: Sequence[str], timeout: float, input: Optional[bytes] = None,
                   env: Optional[Dict[str, str]] = None) -> Optional[subprocess.CompletedProcess]:
        """The fetcher's calls: a failed record copy is an error here, since a record left out could hold the root."""
        proc = self.run(kind, cmd, timeout, input=input, env=env)
        if kind == "fetch_records" and (proc is None or proc.returncode != 0):
            raise GateError("read_records_failed" if proc is None
                            else f"read_records_failed_{collect_shadow.error_class(proc.stderr)}")
        return proc

    # ─── The evidence ────────────────────────────────────────────────────────

    def presubmit_builds(self, since: float, evidence: Evidence) -> List[Tuple[str, str]]:
        """(day, build) of the presubmit builds started from `since` to now (FUTURE_SLACK_SECONDS on), newest first."""
        found: Dict[str, str] = {}
        latest = self.clock() + FUTURE_SLACK_SECONDS
        day = since - since % SECONDS_PER_DAY
        while day <= self.clock():
            stamp = time.strftime(DAY_FORMAT, time.gmtime(day))
            prefix = f"gs://{self.shadow_bucket}/{SHADOW_ROOT}/{PRESUBMIT_KIND}/{stamp}/"
            for raw in self._ls("list_presubmits", prefix, long=False).splitlines():
                line = raw.strip()
                if not line:
                    continue
                build = line[len(prefix):].rstrip("/") if line.startswith(prefix) and line.endswith("/") else ""
                started = snowflake_seconds(build)
                if started is None or "/" in build:
                    evidence.off_layout += 1
                    continue
                if started > latest:
                    evidence.future_builds += 1
                    continue
                if started >= since:
                    found.setdefault(build, stamp)
            day += SECONDS_PER_DAY
        ordered = sorted(found, key=lambda b: (snowflake_seconds(b), b), reverse=True)
        return [(found[b], b) for b in ordered]

    def segments(self, day: str, build: str, evidence: Evidence, kind: str = PRESUBMIT_KIND,
                 budget: int = MAX_BYTES_PER_BUILD) -> List[Tuple[str, int]]:
        """(URL, size) of a build's earliest segments, in order, up to `budget` bytes and the first whatever its size.

        The collector closes a segment by size once it has reached
        spool.SEGMENT_MAX_BYTES, so one closed that way is larger than a
        MAX_BYTES_PER_BUILD budget on its own. A segment larger than
        MAX_SEGMENT_BYTES is none the collector writes: skipped and counted.
        """
        prefix = f"gs://{self.shadow_bucket}/{SHADOW_ROOT}/{kind}/{day}/{build}/{LOGS_DIR}/"
        found = []
        for raw in self._ls("list_segments", prefix, long=True).splitlines():
            line = raw.strip()
            if not line or line.startswith(FC.LS_TOTAL_PREFIX):
                continue
            match = FC.LS_LINE_RE.match(raw)
            name = match.group(3)[len(prefix):] if match and match.group(3).startswith(prefix) else ""
            segment = SEGMENT_RE.match(name)
            if not segment:
                evidence.off_layout += 1
                continue
            found.append(((int(segment.group(1)), int(segment.group(2)), name), int(match.group(1))))
        urls, spent = [], 0
        for (_, _, name), size in sorted(found):
            if size > MAX_SEGMENT_BYTES:
                evidence.oversized_segments += 1
                continue
            if urls and spent + size > budget:
                break
            spent += size
            urls.append((prefix + name, size))
        return urls

    def read_segments(self, urls: Sequence[str]) -> str:
        """The segments' lines, in order (read_objects())."""
        return "".join(self.read_objects(urls, READ_SEGMENTS))

    def read_objects(self, urls: Sequence[str], kind: str) -> List[str]:
        """Each object's text, copied in one parallel `cp -I` into a private directory; GateError if any fails.

        The error's class starts with `kind` (READ_SEGMENTS or READ_CLAIMS).

        segments() took each name from the collector's layout (SEGMENT_RE), and
        claims() each claim's from CLAIM_KEY_RE, so its base name is a safe file
        name, and the names of one call are unique.
        """
        with tempfile.TemporaryDirectory(prefix=STAGING_PREFIX) as stage:
            self._gcloud(kind, ["cp", "-I", stage + os.sep], input=("\n".join(urls) + "\n").encode())
            parts = []
            for url in urls:
                try:
                    with open(os.path.join(stage, url.rsplit("/", 1)[1]), encoding=TEXT_ENCODING,
                              errors="replace") as handle:
                        parts.append(handle.read())
                except OSError:
                    raise GateError(f"{kind}_failed_missing")
        return parts

    def recording_model(self, recordings: Recordings) -> str:
        """The model the newest recording's own trusted lines name; GateError(RECORDING_MODEL_UNKNOWN) without one."""
        days = sorted({time.strftime(DAY_FORMAT, time.gmtime(recordings.newest_started - lag))
                       for lag in (RECORDING_COLLECTOR_LAG_HOURS * SECONDS_PER_HOUR, 0)})
        for stamp in days:
            urls = [url for url, _ in within(self.segments(stamp, recordings.newest_build, Evidence(),
                                                           kind=RECORDING_KIND), RECORDING_SAMPLE_BYTES)]
            model = recording_model(self.read_segments(urls)) if urls else ""
            if model:
                return model
        raise GateError(RECORDING_MODEL_UNKNOWN)

    def evidence(self, recordings: Recordings) -> Evidence:
        """Front-door and platform roots absent from the recordings, by the pull requests whose runs showed them."""
        out = Evidence()
        known = recordings.roots | recordings.settled
        for day, build in self.presubmit_builds(recordings.newest_started, out):
            left = MAX_BYTES_PER_TICK - out.bytes_read
            if out.builds_read >= MAX_BUILDS or out.builds_examined >= MAX_BUILDS_EXAMINED \
                    or left < FIRST_BYTES_PER_BUILD:
                break
            out.builds_examined += 1
            listed = self.segments(day, build, out, budget=min(MAX_BYTES_PER_BUILD, left))
            first = within(listed, min(FIRST_BYTES_PER_BUILD, left))
            if not first:
                continue
            # A first segment past the build budget (segments()) can be past what the tick has left.
            if sum(size for _, size in first) > left:
                break
            text = self.read_segments([url for url, _ in first])
            out.bytes_read += sum(size for _, size in first)
            run = run_roots(text, build, set(self.cases), recordings.model)
            if not run.replaying:
                out.skipped_lines += run.skipped
                continue
            rest = listed[len(first):]
            if rest:
                text += self.read_segments([url for url, _ in rest])
                out.bytes_read += sum(size for _, size in rest)
                run = run_roots(text, build, set(self.cases), recordings.model)
            out.skipped_lines += run.skipped
            if not run.pr:
                continue
            pr, counts = run.pr, run.counts
            out.builds_read += 1
            for pair, count in counts.items():
                if count >= MIN_LINES_PER_RUN and pair[1] not in known:
                    out.absent.setdefault(pair, set()).add(pr)
                    out.absent_builds.setdefault(pair, set()).add(build)
            if out.triggering() is not None:
                break
        return out

    # ─── The decision ────────────────────────────────────────────────────────

    def decide(self, switch: str) -> Tuple[int, Dict[str, object]]:
        """(exit status, the summary line's fields)."""
        now = self.clock()
        summary: Dict[str, object] = {"event": "rerecord_gate", "trigger": False, "now": iso(now),
                                      "build": self.build, "dry_run": self.dry_run}
        if switch != SWITCH_ON:
            summary["reason"] = SWITCHED_OFF
            return EXIT_DECIDED, summary
        if in_skip_window(now):
            summary["reason"] = SKIP_WINDOW
            return EXIT_DECIDED, summary
        try:
            claims = self.claims()
            claimed = claims_in_window(claims, now)
            summary.update(claims_in_window=claimed, cap=CAP)
            if claimed >= CAP:
                summary["reason"] = CAP_REACHED
                return EXIT_DECIDED, summary
            if not self.cases:
                summary["reason"] = NO_CASES
                return EXIT_DECIDED, summary
            recordings = self.recordings()
            summary.update(record_builds=len(recordings.builds), record_roots=len(recordings.roots))
            if not recordings.newest_build:
                summary["reason"] = NO_RECORD
                return EXIT_DECIDED, summary
            summary.update(newest_record_build=recordings.newest_build, newest_record_commit=recordings.newest_commit,
                           newest_record_started=iso(recordings.newest_started))
            recordings.settled = self.settled_roots(claims, recordings)
            summary["settled_roots"] = len(recordings.settled)
            recordings.model = self.recording_model(recordings)
            summary["recording_model"] = recordings.model
            evidence = self.evidence(recordings)
            summary.update(presubmit_builds_read=evidence.builds_read, presubmit_builds_examined=evidence.builds_examined,
                           presubmit_bytes_read=evidence.bytes_read,
                           off_layout=evidence.off_layout, future_builds=evidence.future_builds,
                           oversized_segments=evidence.oversized_segments,
                           skipped_lines=evidence.skipped_lines,
                           absent_roots=[{"agent": agent, "root": root[:ROOT_SHOWN_CHARS], "prs": len(prs),
                                          "builds": len(evidence.absent_builds[(agent, root)])}
                                         for (agent, root), prs in sorted(evidence.absent.items())])
            pick = evidence.triggering()
            if pick is None:
                summary["reason"] = NO_EVIDENCE
                return EXIT_DECIDED, summary
            summary.update(reason=NEW_ROOT, agent=pick[0], root=pick[1][:ROOT_SHOWN_CHARS])
            if not self.dry_run:
                self.claim(summary, pick[1])
            summary["trigger"] = True
            return EXIT_DECIDED, summary
        except FC.Refused as exc:
            summary.update(reason=ERROR, error=REFUSED, detail=str(exc))
        except GateError as exc:
            summary.update(reason=ERROR, error=str(exc))
        summary["trigger"] = False
        return EXIT_ERROR, summary


def within(segments: Sequence[Tuple[str, int]], budget: int) -> List[Tuple[str, int]]:
    """The leading segments whose sizes add up to no more than `budget`, and the first one whatever its size.

    The collector closes a segment at spool.SEGMENT_MAX_BYTES, above `budget`,
    so a busy run's first segment can be larger than the sample on its own.
    """
    out, spent = [], 0
    for url, size in segments:
        if out and spent + size > budget:
            break
        spent += size
        out.append((url, size))
    return out


def iso(epoch: float) -> str:
    return time.strftime(ISO_FORMAT, time.gmtime(epoch))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--cache-bucket", default=DEFAULT_CACHE_BUCKET)
    parser.add_argument("--shadow-bucket", default=DEFAULT_SHADOW_BUCKET)
    parser.add_argument("--cases-file", default=DEFAULT_CASES_FILE, help="the cases presubmits replay")
    parser.add_argument("--build", required=True, help="this job's BUILD_ID, which names its claim")
    parser.add_argument("--max-age-hours", type=float, default=FC.DEFAULT_MAX_AGE_HOURS,
                        help="the recordings' window, a presubmit fetch's")
    parser.add_argument("--dry-run", action="store_true", help="decide, but write no claim")
    args = parser.parse_args(argv)
    for name in ("cache_bucket", "shadow_bucket"):
        if not P.BUCKET_RE.match(getattr(args, name)):
            parser.error(f"--{name.replace('_', '-')} is not a bucket name")
    if not P.BUILD_RE.match(args.build):
        parser.error("--build is not a build id")
    try:
        with open(args.cases_file, encoding=TEXT_ENCODING) as handle:
            cases = parse_case_list(handle.read())
    except OSError:
        parser.error(f"--cases-file {args.cases_file} cannot be read")
    if cases is None:
        parser.error(f"--cases-file {args.cases_file} names an entry that is not a case id")
    gate = Gate(cache_bucket=args.cache_bucket, shadow_bucket=args.shadow_bucket, cases=cases or [], build=args.build,
                run=default_run, max_age_hours=args.max_age_hours, dry_run=args.dry_run)
    status, summary = gate.decide(os.environ.get(SWITCH_ENV, ""))
    print(json.dumps(summary, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
