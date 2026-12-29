#!/usr/bin/env python3
"""Measure how long CI runs wait before they get a pod, and say why when it is long.

The evaluation pool has a fixed number of projects. When demand outgrows it, the
symptom is not a failure -- every run still passes -- it is that runs sit in the
queue longer and longer, and nobody notices until someone happens to look at a
pull request that took three hours to start. GoogleCloudPlatform/oss-test-infra#2666
was found that way, by hand, after the fact; the runs that queued for an hour on
the other days of that fortnight were never looked at.

This measures the wait directly, from data Prow already writes, and prints:

  * a per-day table of p50/p95/max over the window, so a bad Tuesday does not
    disappear into a quiet week;
  * a roll-call of individual runs that waited too long, because a single
    75-minute wait among five runs moves no percentile and is exactly the case
    that goes unseen;
  * the runs Boskos refused a project outright, which no percentile sees
    either: they stop at the acquire and never wait;
  * whether a breach is the pool being full (onboard another project) or the
    Prow control plane not dispatching (oss-test-infra#2666, where onboarding
    would spend money and fix nothing).

That last distinction is the one worth being careful about. A long wait with an
*idle* pool is not a capacity problem, and the only way to tell from outside is
to ask Boskos how many projects are actually leased at the time.

Three sources, three questions, and each degrades on its own rather than taking
the run down with it:

  GCS     pr-logs/, the trend over the window.        The onboarding gauge.
  Deck    prowjobs.js, what is queued right now.      The incident alarm.
  Boskos  /metric, how much of the pool is leased.    The capacity verdict.

Only GCS is required. Deck and Boskos each add a question this cannot answer
without them, and their absence is reported rather than assumed away.

Usage:
    python3 scripts/pool_pressure.py
    python3 scripts/pool_pressure.py --as-of 2026-08-26 --window-days 1
"""

import argparse
import concurrent.futures
import json
import ssl
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# The presubmit whose queue wait this measures. Every job in the pool leases
# from it, but this is the one that runs often enough, and under a concurrency
# cap, for its wait to say anything about capacity.
JOB_NAME = "pull-kube-agents-smoke-test"

# Prow writes one tiny object per build under pr-logs/directory/<job>/, holding
# the full path of that build's artifact directory. Listing it is the only cheap
# way to enumerate builds: a recursive listing of pr-logs/pull/ takes seven
# minutes and a wildcard over the per-build subdirectories takes two, against
# under ten seconds to copy every object in here.
GCS_BUCKET = "kube-agents-evals-presubmit-logs"
GCS_BUILD_INDEX = f"gs://{GCS_BUCKET}/pr-logs/directory/{JOB_NAME}"
BUILD_INDEX_SUFFIX = ".txt"
# The index files, and only them. `latest-build.txt` sits under the same prefix
# and Prow rewrites it at every smoke start, so a bulk copy that includes it
# can 404 mid-copy and turn the hour into "could not measure" for a file the
# check never reads (2 of 716 runs by 2026-10-08).
GCS_BUILD_INDEX_GLOB = f"{GCS_BUILD_INDEX}/[0-9]*{BUILD_INDEX_SUFFIX}"
# Prow rewrites a build's pointer while the build runs and when it finishes,
# so one can vanish between the copy's listing and its fetch. gcloud copies
# the rest and exits 1 with this line, the object name percent-encoded, among
# the Copying lines (2 of 30 runs on 2026-10-14). That build is reported
# unreadable and the hour is still measured; any other error still fails it.
GCS_CP_ERROR_PREFIX = "ERROR: "
GCS_CP_PROGRESS_DOT = "."
GCS_OBJECT_NOT_FOUND = re.compile(r"^ERROR: (gs://\S+) not found: 404\.?$")
INDEX_POINTER_VANISHED = "index pointer rewritten during the copy (404)"
# gcloud's exit status when some operations failed and the rest completed;
# a signal or a crash exits otherwise and may print no error line, so only
# this status is read as a partial copy.
GCLOUD_PARTIAL_FAILURE_EXIT = 1
# Prow's rewrite touches one or two pointers an hour. More vanishing in one
# copy is something removing index objects in bulk, and the hour is not
# measured over whatever subset landed.
VANISHED_POINTER_LIMIT = 10
# How many of gcloud's error lines a refusal quotes; over the ceiling there
# is one per vanished object, and the message lands in the JSON, the report
# and four JUnit cells.
REFUSAL_ERROR_LINES = 3

# The three artifacts setup time is read from, in the order the run writes
# them. Only prowjob.json is required: initupload writes it when the pod starts,
# so it exists for every build that got one -- and for no build that did not,
# which is the blind spot the Deck source covers. A build missing either of the
# other two loses those segments, not the whole sample.
PROWJOB_ARTIFACT = "prowjob.json"
STARTED_ARTIFACT = "started.json"
BUILD_LOG_ARTIFACT = "build-log.txt"

# The two JSON artifacts are read in one call and come back concatenated, so
# each is recognised by its own shape rather than by the order they arrive in.
PROWJOB_KIND = "ProwJob"
STARTED_TIMESTAMP_KEY = "timestamp"

# How Boskos is reached. These are --boskos-via's choices and they are compared
# against in fetch_pool_state, so the argument parser and the dispatch read from
# one list rather than two spellings that can drift apart.
BOSKOS_VIA_KUBECTL = "kubectl"
BOSKOS_VIA_HTTP = "http"
BOSKOS_VIA_NONE = "none"
BOSKOS_VIA_CHOICES = (BOSKOS_VIA_KUBECTL, BOSKOS_VIA_HTTP, BOSKOS_VIA_NONE)
KUBECTL_BINARY = "kubectl"

# Unit conversions.
MILLIS_PER_SECOND = 1000.0
SECONDS_PER_HOUR = 3600
PERCENT_SCALE = 100.0

# --from-dir mirrors the bucket, one directory per artifact, named by build ID.
FIXTURE_PROWJOBS_DIR = "prowjobs"
FIXTURE_STARTED_DIR = "started"
FIXTURE_LOGS_DIR = "logs"
FIXTURE_LOG_SUFFIX = ".txt"

# How much of build-log.txt to read. The lease banner pair sat 6.8 kB into a
# 457 kB log on the worst build of oss-test-infra#2666, and `gcloud storage
# cat -r` transfers only the range, so the head costs a round trip rather than a
# download. Ten times that offset, for whatever the job prints before it leases.
BUILD_LOG_HEAD_BYTES = 65536
# The range ends on a byte count, so the cut can land inside a multi-byte
# character (#2477). The banner lookup only needs the text before the cut.
BUILD_LOG_ENCODING = "utf-8"
BUILD_LOG_DECODE_ERRORS = "replace"

# Every phase boundary in the presubmit's script prints a banner:
#
#     === [2026-08-26T17:10:10Z] Leasing GCP Project from Boskos ===
#
# from prow/prowjobs/gke-labs/kube-agents/kube-agents-presubmits.yaml in
# GoogleCloudPlatform/oss-test-infra -- another repository, whose editors have no
# reason to know this parses it. So match the grammar and pick the lease banner
# out by keyword: a reworded line still parses while it still says Boskos. When
# it stops, SEGMENT_MIN_COVERAGE prints "not measured" rather than a median over
# whatever survived.
BANNER_PATTERN = re.compile(r"^===\s*\[([^]]+)\]\s*(.*?)\s*===\s*$", re.MULTILINE)
BANNER_LEASE_KEYWORD = "boskos"
# What boskosctl prints when the acquire gives up with nothing free: its
# failure prefix with Boskos's not-found answer. The whole line, because the
# prefix alone is also what an unreachable Boskos prints (with a dial error
# for a tail), and that is an acquire nobody can read, not a full pool. It is
# the last line of a run that failed at the lease: the job stops there and no
# banner follows, so the run has no lease segment and, uncounted, its wait is
# the minute it spent before asking (#2747).
LEASE_FAILURE_PHRASE = "failed to acquire a resource: resources not found"

# The four segments of setup time, in the order a run goes through them, with
# the label the report prints. Keys rather than prose because --json emits them.
SEGMENT_QUEUE = "queue"
SEGMENT_POD = "pod"
SEGMENT_SETUP = "setup"
SEGMENT_LEASE = "lease"
SEGMENT_LABELS = (
    (SEGMENT_QUEUE, "ProwJob queued  -> pod created"),
    (SEGMENT_POD, "pod created     -> container start"),
    (SEGMENT_SETUP, "container start -> lease requested"),
    (SEGMENT_LEASE, "Boskos acquire"),
)

# Below this share of the window's runs, a segment prints as unmeasured rather
# than a median. A median over three of ninety runs is a wrong answer with a
# number attached.
SEGMENT_MIN_COVERAGE = 0.5

# Whether the reader works now is judged on the newest builds the sweep saw,
# not on a day or on the window: a day is empty at 01:00 and holds single
# digits at a weekend, and a failure that starts today is a small share of a
# week for days. Above this share of the newest UNREADABLE_SAMPLE_BUILDS
# raising, the run is reported as unmeasured. Every unreadable build, however
# old, is named and left out of the numbers (#2477).
UNREADABLE_SAMPLE_BUILDS = 10
UNREADABLE_SHARE_LIMIT = 0.5

# What a segment prints in place of a median, and the two column widths the
# breakdown is laid out on. The label column clears the longest label by a
# space on purpose: "container start -> lease requested" is exactly as wide as
# this string, so a fixed width equal to the label runs the two together.
SEGMENT_UNMEASURED = "not measured"
SEGMENT_LABEL_WIDTH = max(len(label) for _, label in SEGMENT_LABELS) + 1
SEGMENT_VALUE_WIDTH = len(SEGMENT_UNMEASURED)

# What the per-day table and the recent row print in place of percentiles drawn
# from too few runs.
TOO_FEW_RUNS = "(too few runs to judge)"

# Prow build IDs are Twitter snowflakes: the top bits are milliseconds since a
# fixed epoch. That makes a build ID a timestamp, so the window can be narrowed
# before a single object is read -- the difference between reading 400 files and
# reading 1000. Empirically the encoded time tracks status.pendingTime rather
# than metadata.creationTimestamp, within a second, so it is a sound filter for
# the end of the wait and NOT for its start. SNOWFLAKE_SLACK covers both that
# jitter and a wait that straddles the window edge.
SNOWFLAKE_EPOCH_MS = 1288834974657
# Every Prow build ID is a 19-digit snowflake, as BUILD_ID_IN_OWNER reads
# them; a longer decimal stem is not one and would take snowflake_time past
# the datetime range, so the index grammar stops at this length.
BUILD_ID_DIGITS = 19
SNOWFLAKE_TIMESTAMP_SHIFT = 22
SNOWFLAKE_SLACK = timedelta(hours=6)

# Deck serves every tenant's prowjobs from one endpoint, unauthenticated. The
# omit list drops the pod spec and the label maps, which are most of the payload
# and none of what is read here.
DECK_PROWJOBS_URL = "https://oss.gprow.dev/prowjobs.js?omit=pod_spec,annotations,labels"

# prow/oss/config.yaml sets sinker.max_prowjob_age to 48h, so Deck cannot answer
# anything about a run older than that. It is the live view, not a history.
DECK_HORIZON = timedelta(hours=48)

# Boskos exposes pool occupancy on an unauthenticated endpoint, but only on a
# ClusterIP, so reaching it from outside the cluster means a port-forward.
BOSKOS_NAMESPACE = "boskos"
BOSKOS_SERVICE = "svc/boskos"
BOSKOS_SERVICE_PORT = 80
BOSKOS_RESOURCE_TYPE = "kube-agents-evals-project"
BOSKOS_METRIC_PATH = "/metric?type=" + BOSKOS_RESOURCE_TYPE
# Which project each lease holder has: Boskos keeps one `resources.boskos.k8s.io`
# object per project in its namespace (name, status.state, status.owner,
# status.lastUpdate), which /metric aggregates away. Read from inside the
# cluster through the API server with the pod's own token (--boskos-via
# http), through kubectl for a hand run, or from `boskos-resources.json`
# under --from-dir. The job's service account needs the namespace's
# `boskos-crd-reader` role bound to it (docs/ci-health.md, "A backed-up
# pool"); until then the read fails and the artifact says so.
BOSKOS_RESOURCES_API_PATH = "/apis/boskos.k8s.io/v1/namespaces/boskos/resources"
BOSKOS_RESOURCES_KIND = "resources.boskos.k8s.io"
BOSKOS_RESOURCES_FILE = "boskos-resources.json"
IN_CLUSTER_HOST_ENV = "KUBERNETES_SERVICE_HOST"
IN_CLUSTER_PORT_ENV = "KUBERNETES_SERVICE_PORT"
IN_CLUSTER_TOKEN_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/token"
IN_CLUSTER_CA_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
# The summary keys the health bot reads them under (health.POOL_HELD_KEY).
HELD_KEY = "held"
HELD_ERROR_KEY = "held_error"
HELD_KEY_OWNER = "owner"
HELD_KEY_STATE = "state"
HELD_KEY_SINCE = "since"
BOSKOS_IN_CLUSTER_URL = (
    f"http://boskos.{BOSKOS_NAMESPACE}.svc.cluster.local{BOSKOS_METRIC_PATH}"
)
PROW_BUILD_CLUSTER_CONTEXT = "gke_kube-agents-prow_us-west1-b_kube-agents-prow"

# The state a lease is in while a run holds it. Boskos omits states with a zero
# count from `current` rather than reporting them as 0, so a missing key means
# none, not unknown.
BOSKOS_STATE_BUSY = "busy"
BOSKOS_STATE_FREE = "free"
# Boskos files unleased resources under the empty-string owner. It is a count of
# nobody, not a real lease, and including it would make every idle pool look
# like it had one mystery holder.
BOSKOS_NO_OWNER = ""
# The one invariant the owner classification rests on: a lease taken by a
# Prow run, of any job and any lane, carries that run's build ID somewhere in
# its owner (`<job>-<build>`, `<job>-<build>-gitlab`, ...). A Prow build ID is a
# snowflake (SNOWFLAKE_* below): 19 digits since 2018 and until the epoch runs
# out, so the first run of exactly 19 digits after a dash is the build: a
# run's owner joins the build to the job name with one, and anything after
# it is the lane's. Nothing here knows job names or lane suffixes; a new job
# needs nothing from this file. A hand hold must not name a build: the check
# cannot tell a quoted build from a run's own, and the runbook says so.
BUILD_ID_IN_OWNER = re.compile(r"(?<=-)([0-9]{19})(?![0-9])")
# How long after Deck's completionTime a lease may still be held while the
# pod tears down and the wrapper releases the project; in between the lease
# is releasing, not leaked. On an abort Deck sets the stamp at the abort but
# to startTime + 30:00 (see fetch_live_queue), so an early-aborted run reads
# as releasing for up to 45 minutes after the abort, and a run aborted later
# than that is already outside the grace and reads as leaked for its teardown
# minutes: the stamp is the only clock Deck offers, and this is the price of
# not naming every abort.
RELEASE_GRACE = timedelta(minutes=15)
# The fixed owners the hack/ scripts that lease through boskos_pool.py fall
# back to when nothing names the build (test_integration_contracts.py pins
# the list to those scripts). In Prow only the fleet reconcile leases this
# way today; the pull sweep's job passes `<job>-<build>` and `-gitlab` to its
# two passes. Deck cannot vouch for a lease with no build ID in it, so these
# are reported as a job's, apart from the rest, and never compared against it.
BOSKOS_JOB_OWNERS = (
    "fleet-reconcile",
    "ci-kube-agents-compute-sweep",
    "ci-kube-agents-pull-sweep",
    "pool-install-reconcile",
)

# The policy in docs/ci-pool-projects.md. A breach
# of either is the signal to onboard the next project -- if, and only if, the
# pool was actually full at the time.
DEFAULT_P50_THRESHOLD_MINUTES = 15
DEFAULT_P95_THRESHOLD_MINUTES = 45

# Reported one run at a time rather than as a percentile. A day with five runs,
# one of which waited 75 minutes, has a p95 that never leaves the noise -- the
# aggregate is the wrong instrument for a rare long wait, and a rare long wait
# is what nobody notices.
DEFAULT_OUTLIER_THRESHOLD_MINUTES = 45

# A week, because a rolling day cannot survive a weekend: Saturdays and Sundays
# here run single-digit numbers of builds, so a rolling-day percentile over a
# weekend is computed from one or two samples and says nothing either way.
DEFAULT_WINDOW_DAYS = 7

# A ceiling on the sweep. Volume only goes up: the smoke test now runs on every
# pull request, and development is getting faster, so more runs land at once. A
# sweep that reaches the periodic's timeout is killed with no output, reddening
# TestGrid without saying anything about the queue. On hitting this the sweep
# stops and reports the window it actually covered. Checked between days, never
# inside one, so a day is always whole.
DEFAULT_DEADLINE_SECONDS = 600

# Below this, a day's percentiles are printed but not allowed to trip the
# threshold on their own. Two samples can put any number at p95.
MIN_SAMPLES_FOR_DAILY_VERDICT = 5

# What the alert quotes, against the seven-day window the verdict is judged on:
# one bad Monday otherwise prints its numbers under a Thursday incident. Three
# hours because the periodic is hourly, so an hour-wide window is as old as it
# is wide, and because a two-hour jam is two thirds of three hours and moves
# the median where six hours moves only p95. A quiet stretch holds too few runs
# to judge, which costs nothing: the alert fires on Deck's live queue and takes
# its remedy from Boskos, and neither samples.
RECENT_WINDOW_HOURS = 3

# Withholds the recent percentiles as MIN_SAMPLES_FOR_DAILY_VERDICT withholds a
# day's, for the same reason and at the same count.
MIN_SAMPLES_FOR_RECENT_VERDICT = MIN_SAMPLES_FOR_DAILY_VERDICT

PERCENTILE_P50 = 50
PERCENTILE_P95 = 95

SECONDS_PER_MINUTE = 60

# One `gcloud storage cat` per build, so the wall clock is round trips rather
# than bytes. Measured at roughly nine objects a second serially; sixteen at a
# time brings a seven-day window under a minute. Higher does not help -- the
# ceiling is gcloud process startup, not the network.
DEFAULT_WORKERS = 16

# No single call here should come close to these. They exist so that a hung
# read fails the run instead of hanging a cron job until the next one starts.
GCLOUD_TIMEOUT_SECONDS = 120
GCS_INDEX_TIMEOUT_SECONDS = 300
DECK_TIMEOUT_SECONDS = 120
BOSKOS_TIMEOUT_SECONDS = 30

# kubectl port-forward prints its "Forwarding from" line before the tunnel is
# reliably accepting connections, so the port is polled rather than slept on.
PORT_FORWARD_STARTUP_TIMEOUT_SECONDS = 30
PORT_FORWARD_POLL_INTERVAL_SECONDS = 0.25
PORT_FORWARD_SHUTDOWN_TIMEOUT_SECONDS = 5

# Ask the kernel for a free port rather than picking one: a fixed port collides
# with a second copy of this script, and a collision would silently read the
# other run's tunnel.
EPHEMERAL_PORT = 0
LOOPBACK = "127.0.0.1"

RFC3339_Z = "Z"
UTC_OFFSET = "+00:00"

DATE_FORMAT = "%Y-%m-%d"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

REPORT_WIDTH = 78

# Lines the segment split up under an outlier's headline, so the two read as one
# entry rather than two.
OUTLIER_DETAIL_INDENT = 16

# The three causes of a long queue, plus the case where the pool could not be
# read. Named rather than left as prose because --json emits them and an alert
# policy filters on them, so the string is an interface and not a wording
# choice. CAPACITY is the only one that justifies onboarding a project.
CAUSE_UNKNOWN = "UNKNOWN"
CAUSE_CAPACITY = "CAPACITY"
CAUSE_CONCURRENCY_CAP = "CONCURRENCY_CAP"
CAUSE_CONTROL_PLANE = "CONTROL_PLANE"

VERDICT_OK = "OK"
VERDICT_BREACH = "BREACH"
VERDICT_UNMEASURED = "UNMEASURED"

EXIT_OK = 0
EXIT_BREACH = 1
# Distinct from both: the thresholds were not crossed because the measurement
# did not happen. A gauge that cannot read reports louder than one reading zero,
# because a silent unmeasured gauge is indistinguishable from a healthy one --
# which is the failure this whole check exists to remove.
EXIT_UNMEASURED = 2
# argparse exits 2 on a bad command line, which would be indistinguishable from
# a run that could not measure. 64 is EX_USAGE from sysexits.h.
EXIT_USAGE = 64

# The --junit file, one <testcase> per row, is what the TestGrid tab reads: its
# `testgrid-in-cell-metric: value` annotation names a JUnit property, and where
# a case carries one TestGrid prints the number in the cell and graphs it over
# time. Row names are a published interface -- TestGrid keys a row's history on
# the name, so renaming one starts a new row and abandons the old one's history.
# Only the verdict row can fail: TestGrid counts consecutive failures per row,
# so a metric row that could also fail would alert about the breach the verdict
# row is already alerting about. A number the run could not measure is a
# skipped row, never a zero, because a zero graphs as a healthy reading.
JUNIT_SUITE_NAME = "pool-pressure"
JUNIT_METRIC_PROPERTY = "value"
JUNIT_ROW_VERDICT = "pool pressure within threshold"
JUNIT_ROW_P50 = "setup p50 minutes"
JUNIT_ROW_P95 = "setup p95 minutes"
JUNIT_ROW_QUEUE = "longest live queue minutes"
JUNIT_ROW_FREE = "free pool projects"
# The three rows after the first five are what a full pool looks like when the
# percentiles do not move: runs refused a project in the recent window, and
# the projects that are leased without a run behind them.
JUNIT_ROW_LEASE_FAILURES = "recent lease failures"
# Renamed from "projects held by hand" in #2929, which starts a new TestGrid
# row: the old name claimed a person behind every owner without a build ID.
JUNIT_ROW_NO_BUILD_ID = "leases with no build ID in the owner"
JUNIT_ROW_OUT_OF_ROTATION = "projects out of rotation"
JUNIT_ROW_NAMES = (
    JUNIT_ROW_VERDICT,
    JUNIT_ROW_P50,
    JUNIT_ROW_P95,
    JUNIT_ROW_QUEUE,
    JUNIT_ROW_FREE,
    JUNIT_ROW_LEASE_FAILURES,
    JUNIT_ROW_NO_BUILD_ID,
    JUNIT_ROW_OUT_OF_ROTATION,
)
# The setup rows are also skipped, not graphed, when the number does not cover
# the window the row names: a sweep that read GCS and found no runs has
# percentiles of zero, and a sweep the deadline cut short has percentiles over
# fewer days that would sit on the graph beside whole-window points and read as
# one of them. The trend source carries no error string in either case.
JUNIT_NO_RUNS_MESSAGE = "no runs were created in the window"
# A window whose every run was refused a project has runs and no percentile.
JUNIT_ALL_REFUSED_MESSAGE = "every run in the window was refused a project"
JUNIT_TRUNCATED_MESSAGE = (
    "the sweep ran out of time and covers only {window_start} onward, "
    "not the whole window"
)
JUNIT_ENCODING = "utf-8"
JUNIT_INDENT = "  "
JUNIT_DECLARATION = "<?xml version='1.0' encoding='{encoding}'?>"
JUNIT_TAG_FAILURE = "failure"
JUNIT_TAG_SKIPPED = "skipped"
# The file is written by hand rather than through the standard library's
# `xml` package: the repository's semgrep audit rejects that import wholesale
# because its parsers accept external entities, and nothing here parses. The
# layout and escaping follow ElementTree's, so a reader gets the same bytes.
# `&` is replaced first so a later entity is not escaped again; an attribute
# value also escapes the quote and the whitespace a parser would otherwise fold.
XML_TEXT_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"))
XML_ATTRIBUTE_ESCAPES = XML_TEXT_ESCAPES + (
    ('"', "&quot;"),
    ("\r", "&#13;"),
    ("\n", "&#10;"),
    ("\t", "&#09;"),
)
# Skip messages and the failure body carry raw stderr from kubectl and gcloud.
# Escaping covers markup but passes any other control byte through, and one
# escape sequence makes the whole file unparseable -- every row gone on exactly
# the run that had a source failure to report. Everything outside XML 1.0's
# Char production is dropped before it reaches an attribute or text node.
XML_INVALID_CHARS = re.compile(
    r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)


def _gap(start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    """Seconds between two stamps, or None if either is missing.

    Clamped at zero, because adjacent stamps come from different writers: a run
    dispatched instantly can carry a pendingTime a few hundred milliseconds
    before its creationTimestamp, and a negative segment drags a median below
    anything a run actually experienced.
    """
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


class Wait:
    """One run's setup time, split into the four segments it is made of.

    Setup time is everything between the ProwJob being created and the test
    being able to run: queued for a pod, the pod starting, the job's own
    preamble, then blocking on a Boskos lease. Only the first is guaranteed --
    the rest need artifacts a run may not have got far enough to write. A
    segment that could not be read is None, never zero, so a run whose lease
    time is unreadable is not counted as having leased instantly.

    `lease_failed` is the run that asked and was refused. Its total is a
    lower bound on a wait that never ended, so the percentiles leave it out
    and it is counted on its own.
    """

    def __init__(
        self,
        build_id: int,
        pull: str,
        created: datetime,
        pending: datetime,
        max_concurrency: Optional[int],
        container_started: Optional[datetime] = None,
        lease_requested: Optional[datetime] = None,
        lease_acquired: Optional[datetime] = None,
        lease_failed: bool = False,
    ):
        self.build_id = build_id
        self.pull = pull
        self.created = created
        self.pending = pending
        self.max_concurrency = max_concurrency
        self.container_started = container_started
        self.lease_requested = lease_requested
        self.lease_acquired = lease_acquired
        self.lease_failed = lease_failed

    @property
    def queue_seconds(self) -> float:
        # The one segment that is never None: both stamps live in prowjob.json,
        # which a build has by virtue of being in the index at all.
        gap = _gap(self.created, self.pending)
        return 0.0 if gap is None else gap

    @property
    def pod_seconds(self) -> Optional[float]:
        return _gap(self.pending, self.container_started)

    @property
    def setup_seconds(self) -> Optional[float]:
        return _gap(self.container_started, self.lease_requested)

    @property
    def lease_seconds(self) -> Optional[float]:
        return _gap(self.lease_requested, self.lease_acquired)

    @property
    def segments(self) -> Dict[str, Optional[float]]:
        return {
            SEGMENT_QUEUE: self.queue_seconds,
            SEGMENT_POD: self.pod_seconds,
            SEGMENT_SETUP: self.setup_seconds,
            SEGMENT_LEASE: self.lease_seconds,
        }

    @property
    def total_seconds(self) -> float:
        """The segments that were measured, summed.

        An unmeasured segment is left out rather than guessed at, so on a run
        with incomplete artifacts this is a lower bound. That is the safe
        direction for a threshold: it under-reports rather than inventing time.
        """
        return sum(v for v in self.segments.values() if v is not None)

    @property
    def minutes(self) -> float:
        return self.total_seconds / SECONDS_PER_MINUTE

    @property
    def queue_minutes(self) -> float:
        return self.queue_seconds / SECONDS_PER_MINUTE

    @property
    def day(self) -> str:
        return self.created.strftime(DATE_FORMAT)


class LiveWait:
    """A run that has not got a pod yet, and how long it has been waiting.

    Prow assigns a build ID when it creates the pod, so a run still in
    `triggered` does not have one. It is identified by its pull request.
    """

    def __init__(self, pull: str, created: datetime, now: datetime):
        self.pull = pull
        self.created = created
        self.seconds = max(0.0, (now - created).total_seconds())

    @property
    def minutes(self) -> float:
        return self.seconds / SECONDS_PER_MINUTE


class LiveQueue:
    """What Deck says about this job right now.

    Two separate things, which it is worth not conflating. `waiting` is runs
    that have no pod. `running_build_ids` is runs that have one and are
    therefore holding a Boskos lease; comparing a lease-holder list against
    `waiting` instead would mark every real lease as leaked, since a waiting
    run holds none. Both are this job's. `all_running_build_ids` is every
    tenant's running job, and is what the holders are compared against: the
    nightlies and the next lane lease from the same pool, and against the
    smoke runs alone each of theirs read as leaked (#2747).
    `releasing_build_ids` is every tenant's job that completed within
    RELEASE_GRACE: its lease is on its way back, not leaked (#2929).
    """

    def __init__(
        self,
        waiting: List[LiveWait],
        running_build_ids: set,
        all_running_build_ids: Optional[set] = None,
        releasing_build_ids: Optional[set] = None,
        read_at: Optional[datetime] = None,
    ):
        self.waiting = waiting
        self.running_build_ids = running_build_ids
        self.all_running_build_ids = (
            set(running_build_ids) if all_running_build_ids is None else all_running_build_ids
        )
        self.releasing_build_ids = set() if releasing_build_ids is None else releasing_build_ids
        # The clock the waits and the release grace were measured against, so
        # a reader dating a backlog from a wait subtracts from the right stamp.
        self.read_at = read_at

    @property
    def running(self) -> int:
        return len(self.running_build_ids)


class PoolState:
    """How much of the Boskos pool is leased, and by whom."""

    def __init__(self, counts: Dict[str, int], owners: Dict[str, int]):
        self.counts = counts
        self.owners = owners

    @property
    def busy(self) -> int:
        return self.counts.get(BOSKOS_STATE_BUSY, 0)

    @property
    def free(self) -> int:
        return self.counts.get(BOSKOS_STATE_FREE, 0)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def in_transition(self) -> int:
        """Projects Boskos reports in neither `busy` nor `free`.

        Cleaning, dirty, leased. None of them can be handed out now, so with the
        concurrency cap equal to the pool size they are the mechanism by which a
        run blocks inside `boskosctl acquire` while the queue looks empty.
        """
        return max(0, self.total - self.busy - self.free)

    def lease_holders(self) -> List[str]:
        return sorted(k for k in self.owners if k != BOSKOS_NO_OWNER)

    def held_by_job(self) -> Dict[str, int]:
        """Owners in BOSKOS_JOB_OWNERS, with how many projects each holds."""
        return {
            owner: self.owners[owner]
            for owner in self.lease_holders()
            if owner in BOSKOS_JOB_OWNERS
        }

    def no_build_id(self) -> Dict[str, int]:
        """Owners that name no build and are not a known job's fixed owner,
        with how many projects each holds.

        A person leasing a project for a repair names the lease however they
        like, and so does a job that forgot the convention; Deck can vouch for
        neither, so they are reported by name rather than compared against it
        and called leaked. Which of the two it is, the name says.
        """
        return {
            owner: self.owners[owner]
            for owner in self.lease_holders()
            if build_of(owner) is None and owner not in BOSKOS_JOB_OWNERS
        }


class Source:
    """The result of reading one source, or the reason it could not be read.

    Every source here is allowed to be missing. Conflating "read it, found
    nothing wrong" with "could not read it" is the specific mistake that turns a
    broken gauge into a green one, so the two are separate fields and the report
    prints the second rather than skipping the line. Both can be set: a value
    that is not a measurement, with the error saying why, keeps its counts.
    """

    def __init__(self, value=None, error: Optional[str] = None):
        self.value = value
        self.error = error

    @property
    def ok(self) -> bool:
        return self.error is None


def run_cmd(
    cmd: Sequence[str], timeout: int = GCLOUD_TIMEOUT_SECONDS
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd), capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        # 124 is what GNU timeout(1) reports, so a caller that only reads the
        # code still sees a failure rather than a success.
        return 124, "", f"timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def parse_rfc3339(value: str) -> Optional[datetime]:
    """Parse a Prow timestamp into an aware UTC datetime, or None.

    Prow writes RFC 3339 with a literal Z, which fromisoformat does not accept
    before Python 3.11.
    """
    if not value:
        return None
    text = value.strip()
    if text.endswith(RFC3339_Z):
        text = text[: -len(RFC3339_Z)] + UTC_OFFSET
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def snowflake_time(build_id: int) -> datetime:
    """The time encoded in a Prow build ID."""
    millis = (build_id >> SNOWFLAKE_TIMESTAMP_SHIFT) + SNOWFLAKE_EPOCH_MS
    return datetime.fromtimestamp(millis / MILLIS_PER_SECOND, tz=timezone.utc)


def percentile(values: Sequence[float], pct: int) -> float:
    """Linear-interpolated percentile, matching what numpy and pandas report.

    Written out rather than taken from statistics.quantiles, which needs at
    least two data points and would raise on a day with a single build.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / PERCENT_SCALE)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def build_of(owner: str) -> Optional[str]:
    """The build ID a lease owner names, or None when it names none."""
    match = BUILD_ID_IN_OWNER.search(owner)
    return match.group(1) if match else None


def _pull_of(prowjob: dict) -> str:
    """The pull request number this build ran against, as a string."""
    pulls = (prowjob.get("spec") or {}).get("refs", {}).get("pulls") or []
    numbers = [str(p.get("number")) for p in pulls if p.get("number") is not None]
    return ",".join(numbers)


def started_time(document: Optional[dict]) -> Optional[datetime]:
    """When the container began running, from started.json's epoch seconds."""
    if not document:
        return None
    stamp = document.get(STARTED_TIMESTAMP_KEY)
    if not isinstance(stamp, (int, float)):
        return None
    return datetime.fromtimestamp(stamp, tz=timezone.utc)


def _timestamped_banners(text: str) -> List[re.Match]:
    """Every phase banner whose stamp parses, in order.

    The script prints a few untimestamped ones too, like
    `=== Target Cluster Context ===`. They do not match, which is what pinning
    the grammar to the bracketed stamp is for.
    """
    return [m for m in BANNER_PATTERN.finditer(text) if parse_rfc3339(m.group(1))]


def banners(text: str) -> List[Tuple[datetime, str]]:
    """Every timestamped phase banner in a build log, as (moment, label)."""
    return [(parse_rfc3339(m.group(1)), m.group(2)) for m in _timestamped_banners(text)]


def lease_window(text: str) -> Tuple[Optional[datetime], Optional[datetime]]:
    """When the run asked Boskos for a project, and when it moved on.

    The second stamp is the next phase banner rather than a line of its own, so
    it bounds `boskosctl acquire` from above by the few seconds of setup that
    follow it. Above is the useful direction: the question this answers is
    whether acquiring took minutes.

    Both None when the log never reaches the lease -- a run still in its
    preamble, or killed before it got there. The release banner names Boskos
    too, so the first match is taken rather than any of them.
    """
    lease, following = _lease_banners(text)
    if lease is None:
        return None, None
    return (
        parse_rfc3339(lease.group(1)),
        parse_rfc3339(following.group(1)) if following is not None else None,
    )


def _lease_banners(text: str) -> Tuple[Optional[re.Match], Optional[re.Match]]:
    """The first timestamped banner naming Boskos, and the banner after it."""
    found = _timestamped_banners(text)
    for index, match in enumerate(found):
        if BANNER_LEASE_KEYWORD in match.group(2).lower():
            following = found[index + 1] if index + 1 < len(found) else None
            return match, following
    return None, None


def _lease_output(text: str) -> str:
    """What the run printed between the lease banner and the banner after it."""
    lease, following = _lease_banners(text)
    if lease is None:
        return ""
    return text[lease.end() : following.start() if following is not None else len(text)]


def lease_failed(text: str) -> bool:
    """Whether the run asked Boskos for a project and was refused.

    Only LEASE_FAILURE_PHRASE says so, and only inside the acquire's own
    output. A log that stops at the banner with nothing after it is a run
    killed inside the acquire as often as anything else, so silence stays
    unmeasured rather than becoming a failure.
    """
    return LEASE_FAILURE_PHRASE in _lease_output(text)


def wait_from_prowjob(
    prowjob: dict,
    started: Optional[dict] = None,
    log_head: str = "",
) -> Optional[Wait]:
    """A Wait from a build's artifacts, or None if prowjob.json is unusable.

    prowjob.json is a snapshot initupload takes as the pod starts, so its status
    is always `pending` and pendingTime is always set; a record missing either
    stamp is malformed rather than interesting, and is dropped. The other two
    arguments are optional and each only adds segments.
    """
    status = prowjob.get("status") or {}
    spec = prowjob.get("spec") or {}
    created = parse_rfc3339((prowjob.get("metadata") or {}).get("creationTimestamp", ""))
    pending = parse_rfc3339(status.get("pendingTime", ""))
    if created is None or pending is None:
        return None
    try:
        build_id = int(status.get("build_id") or 0)
    except (TypeError, ValueError):
        build_id = 0
    max_concurrency = spec.get("max_concurrency")
    if not isinstance(max_concurrency, int):
        max_concurrency = None
    requested, acquired = lease_window(log_head)
    failed = lease_failed(log_head)
    return Wait(
        build_id,
        _pull_of(prowjob),
        created,
        pending,
        max_concurrency,
        container_started=started_time(started),
        lease_requested=requested,
        lease_acquired=None if failed else acquired,
        lease_failed=failed,
    )


def _index_entries_from_gcs(
    tmpdir: str,
) -> Tuple[Dict[int, str], Optional[str], List[Dict[str, str]]]:
    """Every build ID in the flat index, mapped to its artifact directory,
    with the builds whose pointer vanished mid-copy as unreadable entries.

    Copied in bulk rather than listed and read one at a time: one `gcloud
    storage cp` of the whole prefix is a few seconds, where a thousand
    individual reads is minutes.
    """
    dest = os.path.join(tmpdir, "index")
    os.makedirs(dest, exist_ok=True)
    # A wildcard, not `cp -r` on the directory, which exits 0 having copied
    # nothing; the build files only, for the reason beside the constant; and
    # the rest of the index after one failed object even when gcloud copies
    # sequentially (a parallel copy, the default, carries on regardless).
    rc, _, err = run_cmd(
        ["gcloud", "storage", "cp", GCS_BUILD_INDEX_GLOB, dest, "--continue-on-error"],
        timeout=GCS_INDEX_TIMEOUT_SECONDS,
    )
    if rc == 0:
        return _index_entries_from_dir(dest), None, []
    vanished, others, errors = _gcloud_errors(err)
    partial = (
        rc == GCLOUD_PARTIAL_FAILURE_EXIT and 0 < len(vanished) <= VANISHED_POINTER_LIMIT and not others
    )
    entries = _index_entries_from_dir(dest) if partial else {}
    if not entries:
        # What decided the refusal, then the error lines with the ones that
        # are not a vanished pointer first, or the last line when there is
        # none: the stderr is thousands of Copying lines, and a 404 line
        # alone would read as the case the hour survives.
        facts = [f"exit {rc}"]
        if others:
            facts.append(f"{len(others)} error(s) other than a vanished pointer")
        if len(vanished) > VANISHED_POINTER_LIMIT:
            facts.append(f"{len(vanished)} vanished pointers, over the ceiling of {VANISHED_POINTER_LIMIT}")
        if partial:
            facts.append("nothing landed")
        tail = err.strip().splitlines()
        quoted = others + [line for line in errors if line not in others]
        detail = "; ".join(quoted[:REFUSAL_ERROR_LINES]) or (tail[-1] if tail else "")
        if len(quoted) > REFUSAL_ERROR_LINES:
            detail += f" and {len(quoted) - REFUSAL_ERROR_LINES} more"
        reason = ", ".join(facts) + (f": {detail}" if detail else "")
        return {}, f"could not read the build index: {reason}", []
    return entries, None, [
        {"build_id": str(build), "error": INDEX_POINTER_VANISHED} for build in vanished
    ]


def _gcloud_errors(stderr: str) -> Tuple[List[int], List[str], List[str]]:
    """The build IDs whose index pointer gcloud reported missing, the error
    lines that say anything else, and every error line in stderr order."""
    vanished: List[int] = []
    others: List[str] = []
    errors: List[str] = []
    prefix = f"{GCS_BUILD_INDEX}/"
    for raw in stderr.splitlines():
        # Progress dots land at the start of about one line in eighty.
        line = raw.lstrip(GCS_CP_PROGRESS_DOT)
        if not line.startswith(GCS_CP_ERROR_PREFIX):
            continue
        errors.append(line)
        match = GCS_OBJECT_NOT_FOUND.match(line)
        name = urllib.parse.unquote(match.group(1)) if match else ""
        build_id = _build_id_of(name[len(prefix) :]) if name.startswith(prefix) else None
        if build_id is not None:
            vanished.append(build_id)
        else:
            others.append(line)
    return vanished, others, errors


def _build_id_of(name: str) -> Optional[int]:
    """The build ID an index file name carries, or None: the one grammar for
    the names the copy lands and the names gcloud reports missing."""
    if not name.endswith(BUILD_INDEX_SUFFIX):
        return None
    stem = name[: -len(BUILD_INDEX_SUFFIX)]
    # isdecimal, not isdigit: int() refuses the superscripts isdigit admits.
    return int(stem) if stem.isdecimal() and len(stem) == BUILD_ID_DIGITS else None


def _index_entries_from_dir(dest: str) -> Dict[int, str]:
    entries: Dict[int, str] = {}
    for name in os.listdir(dest):
        build_id = _build_id_of(name)
        if build_id is None:
            continue
        try:
            path = Path(dest, name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if path:
            entries[build_id] = path
    return entries


def _json_documents(text: str) -> List[dict]:
    """Every JSON object in a concatenation of them.

    `gcloud storage cat` given several objects writes their bodies end to end
    with nothing in between, and its `-d` separators go to stderr rather than
    stdout, so the split has to come from the JSON itself. started.json carries
    no trailing newline, so the two bodies are genuinely adjacent.
    """
    decoder = json.JSONDecoder()
    documents: List[dict] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            document, index = decoder.raw_decode(text, index)
        except ValueError:
            break
        if isinstance(document, dict):
            documents.append(document)
    return documents


def _read_build_artifacts(path: str) -> Tuple[Optional[dict], Optional[dict]]:
    """prowjob.json and started.json, in one gcloud invocation.

    Batched because the cost here is process startup, about a second a call,
    not bytes. The return code is deliberately ignored: a missing object makes
    gcloud exit 1 having still written the ones it found, and a build that has
    not finished starting has no started.json yet.
    """
    _, out, _ = run_cmd(
        [
            "gcloud", "storage", "cat",
            f"{path}/{PROWJOB_ARTIFACT}",
            f"{path}/{STARTED_ARTIFACT}",
        ],
        timeout=GCLOUD_TIMEOUT_SECONDS,
    )
    prowjob = started = None
    for document in _json_documents(out):
        if document.get("kind") == PROWJOB_KIND:
            prowjob = document
        elif STARTED_TIMESTAMP_KEY in document:
            started = document
    return prowjob, started


def _read_log_head(path: str) -> str:
    """The first BUILD_LOG_HEAD_BYTES of build-log.txt, or "".

    The return code is ignored here too, for a different reason: a log shorter
    than the range makes gcloud exit 1 with "Download not completed" after
    writing the whole object anyway. A build still running has no log at all.

    Not run_cmd: its text mode decodes strictly, and a range cut inside a
    character raised UnicodeDecodeError out of the sweep (#2477).
    """
    cmd = [
        "gcloud", "storage", "cat",
        "-r", f"0-{BUILD_LOG_HEAD_BYTES - 1}",
        f"{path}/{BUILD_LOG_ARTIFACT}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=GCLOUD_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""
    text = proc.stdout.decode(BUILD_LOG_ENCODING, errors=BUILD_LOG_DECODE_ERRORS)
    # What text mode did: a bare \r ends a line, so a banner printed after a
    # progress line still starts one for BANNER_PATTERN.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _wait_from_gcs(path: str) -> Optional[Wait]:
    prowjob, started = _read_build_artifacts(path)
    if prowjob is None:
        return None
    # The second round trip is only worth spending once the build is known to
    # have produced a usable prowjob.json.
    return wait_from_prowjob(prowjob, started, _read_log_head(path))


def _read_wait(path: str) -> Tuple[Optional[Wait], Optional[str]]:
    """_wait_from_gcs with a failing build reported rather than raised.

    pool.map re-raises a worker's exception at the caller, so without this one
    unreadable log ended the sweep with no output at all (#2477).
    """
    try:
        return _wait_from_gcs(path), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


class Sweep:
    """What the window walk found, and what it cost to find it.

    The cost travels with the result because it is the early warning: an
    `elapsed_seconds` climbing towards the deadline across successive TestGrid
    columns is visible long before a sweep is actually cut short.
    """

    def __init__(
        self,
        waits: List[Wait],
        builds_read: int,
        elapsed_seconds: float,
        window_start: datetime,
        truncated: bool = False,
        unreadable: Optional[List[Dict[str, str]]] = None,
    ):
        self.waits = waits
        self.builds_read = builds_read
        self.elapsed_seconds = elapsed_seconds
        self.window_start = window_start
        self.truncated = truncated
        # Builds whose read raised (counted in builds_read) or whose index
        # pointer vanished mid-copy (never read, so not counted), each as
        # {"build_id", "error"}; left out of waits.
        self.unreadable = unreadable or []


def collect_waits(
    window_start: datetime,
    window_end: datetime,
    workers: int = DEFAULT_WORKERS,
    from_dir: Optional[str] = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> Source:
    """Every measurable run created inside the window, newest day first.

    The snowflake prefilter is what makes this cheap, and it is applied with
    slack in both directions because the ID encodes the *end* of the queue wait:
    a run created just inside the window that waited an hour encodes an hour
    later, and an exact comparison would drop it. The authoritative filter is
    creationTimestamp, applied after the read.

    Days are walked newest first so that a sweep cut short by the deadline loses
    the oldest context rather than today's numbers. Because every run created on
    a given day is dispatched that day or later, finishing every snowflake day
    down to D means holding every run created on D or after -- so the window
    that was actually covered is a clean date boundary, not a ragged edge.
    """
    if from_dir is not None:
        return _collect_waits_from_dir(from_dir, window_start, window_end)

    if shutil.which("gcloud") is None:
        return Source(error="gcloud is not on PATH, so the trend cannot be measured")

    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pool-pressure-") as tmpdir:
        entries, err, vanished = _index_entries_from_gcs(tmpdir)
        if err:
            return Source(error=err)
        if not entries:
            return Source(error=f"the build index at {GCS_BUILD_INDEX} is empty")
        # A vanished pointer is a build the sweep never saw: named with the
        # unreadable builds when its ID falls in the window, left out of the
        # numbers, and not counted against the newest-builds share below,
        # which judges the reader, not Prow. Slack on the high side only (a
        # replay of a past day does not report today's); the ID encodes the
        # end of the wait, so one below window_start was created below it.
        vanished_in_window = [
            gone
            for gone in vanished
            if window_start
            <= snowflake_time(int(gone["build_id"]))
            <= window_end + SNOWFLAKE_SLACK
        ]

        candidates: Dict[str, List[int]] = {}
        for build_id in entries:
            moment = snowflake_time(build_id)
            if (
                window_start - SNOWFLAKE_SLACK
                <= moment
                <= window_end + SNOWFLAKE_SLACK
            ):
                candidates.setdefault(moment.strftime(DATE_FORMAT), []).append(build_id)
        if not candidates:
            return Source(
                value=Sweep(
                    [], 0, time.monotonic() - began, window_start, False, vanished_in_window
                )
            )

        collected: List[Wait] = []
        unreadable: List[Dict[str, str]] = []
        read = 0
        done: List[str] = []
        truncated = False
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for day in sorted(candidates, reverse=True):
                if time.monotonic() - began > deadline_seconds:
                    truncated = True
                    break
                builds = sorted(candidates[day])
                paths = [entries[build] for build in builds]
                for build, (wait, error) in zip(builds, pool.map(_read_wait, paths)):
                    read += 1
                    if error is not None:
                        unreadable.append({"build_id": str(build), "error": error})
                    elif wait is not None:
                        collected.append(wait)
                done.append(day)

    measured_start = window_start
    if truncated:
        # Everything older than the oldest day that finished is unread, so the
        # window shrinks to that boundary and the runs below it are dropped.
        # Keeping them would mix a whole day against a partial one and report
        # the result as a percentile over both.
        oldest = min(done) if done else window_end.strftime(DATE_FORMAT)
        measured_start = max(
            window_start,
            datetime.strptime(oldest, DATE_FORMAT).replace(tzinfo=timezone.utc),
        )

    waits = [w for w in collected if measured_start <= w.created <= window_end]
    # A vanished pointer below the window the sweep covered is not named
    # beside the days that were read, as the report says those days are
    # missing. No slack on this side: the ID encodes the end of the wait, so
    # one below measured_start was created below it too.
    unreadable = [
        gone
        for gone in vanished_in_window
        if snowflake_time(int(gone["build_id"])) >= measured_start
    ] + unreadable
    sweep = Sweep(
        waits, read, time.monotonic() - began, measured_start, truncated, unreadable
    )
    # Before the per-build catch this input crashed the job red; it must not
    # come out as a quiet window. The sweep travels with the error so what did
    # read is still reported, under the unmeasured verdict.
    # Builds after the window are read for the slack and dropped above; on an
    # --as-of replay they would otherwise be the newest ten.
    errors = {u["build_id"]: u["error"] for u in unreadable}
    newest = sorted(
        (b for day in done for b in candidates[day] if snowflake_time(b) <= window_end),
        reverse=True,
    )[:UNREADABLE_SAMPLE_BUILDS]
    bad = [str(build) for build in newest if str(build) in errors]
    if len(bad) > len(newest) * UNREADABLE_SHARE_LIMIT:
        return Source(
            value=sweep,
            error=f"{len(bad)} of the newest {len(newest)} builds could not be read; "
            f"first, build {bad[0]}: {errors[bad[0]]}",
        )
    return Source(value=sweep)


def _read_optional_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_optional_text(path: Path) -> str:
    try:
        # The same tolerance as _read_log_head: a fixture is cut at the same range.
        return path.read_text(encoding=BUILD_LOG_ENCODING, errors=BUILD_LOG_DECODE_ERRORS)
    except OSError:
        return ""


def _collect_waits_from_dir(
    from_dir: str, window_start: datetime, window_end: datetime
) -> Source:
    """The same, from captured artifacts on disk.

    Used by the tests, and by hand to reproduce a past window without spending a
    thousand GCS reads on it. Three directories named by build ID mirror the
    three objects the bucket holds; the logs are truncated to the same head the
    ranged read takes, so this exercises the parser the live path uses.
    """
    root = Path(from_dir, FIXTURE_PROWJOBS_DIR)
    if not root.is_dir():
        return Source(error=f"no {FIXTURE_PROWJOBS_DIR}/ directory under {from_dir}")
    waits: List[Wait] = []
    read = 0
    for path in sorted(root.glob("*.json")):
        prowjob = _read_optional_json(path)
        if prowjob is None:
            continue
        read += 1
        wait = wait_from_prowjob(
            prowjob,
            _read_optional_json(Path(from_dir, FIXTURE_STARTED_DIR, path.name)),
            _read_optional_text(
                Path(from_dir, FIXTURE_LOGS_DIR, path.stem + FIXTURE_LOG_SUFFIX)
            ),
        )
        if wait and window_start <= wait.created <= window_end:
            waits.append(wait)
    return Source(value=Sweep(waits, read, 0.0, window_start))


def fetch_live_queue(now: Optional[datetime], from_dir: Optional[str] = None) -> Source:
    """Runs that are queued right now and have not been given a pod.

    This is the half GCS structurally cannot see. A run waiting in `triggered`
    has written no artifacts, so during a stall the bucket stops gaining samples
    and the trend gets *quieter* as the queue gets longer.

    `now` is the clock the waits and the release grace are measured against:
    None on a live read, which takes the moment Deck is read, because the GCS
    sweep before it can run for minutes and a clock from the run's start would
    make every wait that much shorter and the grace that much longer.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if from_dir is not None:
        payload = Path(from_dir, "deck.json")
        if not payload.is_file():
            return Source(error=f"no deck.json under {from_dir}")
        try:
            document = json.loads(payload.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return Source(error=f"could not parse {payload}: {exc}")
    else:
        try:
            with urllib.request.urlopen(
                DECK_PROWJOBS_URL, timeout=DECK_TIMEOUT_SECONDS
            ) as response:
                document = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
            return Source(error=f"could not read Deck: {exc}")

    waiting: List[LiveWait] = []
    running: set = set()
    all_running: set = set()
    releasing: set = set()
    for item in document.get("items") or []:
        spec = item.get("spec") or {}
        status = item.get("status") or {}
        # A job that has finished is neither waiting nor holding anything,
        # however it finished. Reading "no pendingTime" as "still queued" counts
        # every aborted run as a live stall, and aborted runs outnumber every
        # other state here -- enough to invent an outage that is not happening.
        #
        # Read as a flag and never as a time. On an aborted ProwJob Deck reports
        # completionTime as exactly startTime + 30:00 whatever really happened:
        # six aborted builds whose artifacts put their real pod life at 6.8 to
        # 24.1 minutes all read 30.0 here. Aborts are the largest single state
        # in this job's history, so any duration derived from this field is
        # wrong for most of the runs it covers. Durations come from artifacts.
        # The one thing it is read for: a job whose stamp is inside
        # RELEASE_GRACE may still hold its lease while the pod tears down. A
        # stamp in the future (that start + 30:00) counts as inside it.
        if status.get("completionTime"):
            completed = parse_rfc3339(status["completionTime"])
            build_id = str(status.get("build_id") or "")
            if build_id and completed is not None and completed >= now - RELEASE_GRACE:
                releasing.add(build_id)
            continue
        ours = spec.get("job") == JOB_NAME
        if status.get("pendingTime"):
            # Every tenant's running job goes in the leak cross-reference;
            # only this job's go in its own count.
            build_id = str(status.get("build_id") or "")
            if build_id:
                all_running.add(build_id)
                if ours:
                    running.add(build_id)
            continue
        if not ours:
            continue
        created = parse_rfc3339((item.get("metadata") or {}).get("creationTimestamp", ""))
        if created is None:
            continue
        waiting.append(LiveWait(_pull_of(item), created, now))
    waiting.sort(key=lambda w: w.seconds, reverse=True)
    return Source(value=LiveQueue(waiting, running, all_running, releasing, read_at=now))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, EPHEMERAL_PORT))
        return sock.getsockname()[1]


def _await_port(port: int, process: subprocess.Popen) -> bool:
    deadline = time.monotonic() + PORT_FORWARD_STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(PORT_FORWARD_POLL_INTERVAL_SECONDS)
            if sock.connect_ex((LOOPBACK, port)) == 0:
                return True
        time.sleep(PORT_FORWARD_POLL_INTERVAL_SECONDS)
    return False


def _read_boskos_metric(url: str) -> Tuple[Optional[dict], Optional[str]]:
    try:
        with urllib.request.urlopen(url, timeout=BOSKOS_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8")), None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        return None, str(exc)


def fetch_pool_state(
    via: str, context: str, from_dir: Optional[str] = None
) -> Source:
    """How many pool projects are leased, and by which runs.

    Boskos is the only source that can tell a full pool from an idle one, which
    is the whole difference between "onboard another project" and
    "oss-test-infra#2666 again". Without it a breach has no verdict, so its
    absence is reported rather than defaulted either way.
    """
    if from_dir is not None:
        payload = Path(from_dir, "boskos.json")
        if not payload.is_file():
            return Source(error=f"no boskos.json under {from_dir}")
        try:
            document = json.loads(payload.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return Source(error=f"could not parse {payload}: {exc}")
        return Source(value=_pool_state_from(document))

    if via == BOSKOS_VIA_NONE:
        return Source(error="Boskos was not queried (--boskos-via none)")

    if via == BOSKOS_VIA_HTTP:
        document, err = _read_boskos_metric(BOSKOS_IN_CLUSTER_URL)
        if err:
            return Source(error=f"could not reach Boskos in-cluster: {err}")
        return Source(value=_pool_state_from(document))

    if shutil.which(KUBECTL_BINARY) is None:
        return Source(error="kubectl is not on PATH, so Boskos cannot be reached")

    port = _free_port()
    process = subprocess.Popen(
        [
            KUBECTL_BINARY,
            "--context",
            context,
            "-n",
            BOSKOS_NAMESPACE,
            "port-forward",
            BOSKOS_SERVICE,
            f"{port}:{BOSKOS_SERVICE_PORT}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        if not _await_port(port, process):
            detail = (process.stderr.read() or "").strip() if process.stderr else ""
            return Source(
                error=f"could not port-forward to Boskos: {detail or 'tunnel never opened'}"
            )
        document, err = _read_boskos_metric(
            f"http://{LOOPBACK}:{port}{BOSKOS_METRIC_PATH}"
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=PORT_FORWARD_SHUTDOWN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
    if err:
        return Source(error=f"could not read the Boskos metric: {err}")
    return Source(value=_pool_state_from(document))


def _held_from(document: dict) -> Dict[str, dict]:
    """{project: {owner, state, since}} for every Boskos resource object
    with a holder, from a `kubectl get -o json`-shaped list."""
    held: Dict[str, dict] = {}
    for item in document.get("items") or []:
        if not isinstance(item, dict):
            continue
        name = (item.get("metadata") or {}).get("name")
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        owner = status.get("owner")
        if not name or not owner:
            continue
        held[str(name)] = {
            HELD_KEY_OWNER: str(owner),
            HELD_KEY_STATE: str(status.get("state") or ""),
            HELD_KEY_SINCE: str(status.get("lastUpdate") or ""),
        }
    return held


def _read_in_cluster(path: str) -> Tuple[Optional[dict], Optional[str]]:
    """One GET against the API server the pod runs under, as the pod."""
    host, port = os.environ.get(IN_CLUSTER_HOST_ENV), os.environ.get(IN_CLUSTER_PORT_ENV)
    if not host or not port:
        return None, "not running in a cluster (no API server in the environment)"
    try:
        token = Path(IN_CLUSTER_TOKEN_FILE).read_text(encoding="utf-8").strip()
        context = ssl.create_default_context(cafile=IN_CLUSTER_CA_FILE)
    except (OSError, ssl.SSLError) as exc:
        return None, f"no service-account token or CA: {exc}"
    request = urllib.request.Request(f"https://{host}:{port}{path}", headers={"Authorization": f"Bearer {token}"})
    try:
        # The API server is inside the cluster: a proxy from the environment must
        # not be in the path of the read. The opener is built for each call, because
        # it carries this call's TLS context.
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )
        with opener.open(request, timeout=BOSKOS_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code} from the API server (the pod's service account may lack the boskos-crd-reader role)"
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        return None, str(exc)


def fetch_held(via: str, context: str, from_dir: Optional[str] = None) -> Source:
    """Which project each Boskos lease holder has right now.

    Separate from fetch_pool_state because /metric cannot answer it: the
    health bot needs the names to read a project the fleet reconcile holds as
    being applied rather than drifted. Missing is reported, never defaulted.
    """
    if from_dir is not None:
        payload = Path(from_dir, BOSKOS_RESOURCES_FILE)
        if not payload.is_file():
            return Source(error=f"no {BOSKOS_RESOURCES_FILE} under {from_dir}")
        try:
            document = json.loads(payload.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return Source(error=f"could not parse {payload}: {exc}")
        if not isinstance(document, dict):
            return Source(error=f"{payload} is not a JSON object")
        return Source(value=_held_from(document))
    if via == BOSKOS_VIA_NONE:
        return Source(error="Boskos was not queried (--boskos-via none)")
    if via == BOSKOS_VIA_HTTP:
        document, err = _read_in_cluster(BOSKOS_RESOURCES_API_PATH)
        if err:
            return Source(error=f"could not list Boskos resources in-cluster: {err}")
        if not isinstance(document, dict):
            return Source(error="could not list Boskos resources in-cluster: the API server's answer is not a JSON object")
        return Source(value=_held_from(document))
    if shutil.which(KUBECTL_BINARY) is None:
        return Source(error="kubectl is not on PATH, so Boskos resources cannot be listed")
    code, out, err = run_cmd([KUBECTL_BINARY, "--context", context, "-n", BOSKOS_NAMESPACE, "get", BOSKOS_RESOURCES_KIND, "-o", "json"], timeout=BOSKOS_TIMEOUT_SECONDS)
    if code != 0:
        return Source(error=f"kubectl get {BOSKOS_RESOURCES_KIND}: {(err or '').strip() or f'exit {code}'}")
    try:
        document = json.loads(out)
    except json.JSONDecodeError as exc:
        return Source(error=f"kubectl get {BOSKOS_RESOURCES_KIND}: not JSON ({exc})")
    if not isinstance(document, dict):
        return Source(error=f"kubectl get {BOSKOS_RESOURCES_KIND}: not a JSON object")
    return Source(value=_held_from(document))


def _pool_state_from(document: dict) -> PoolState:
    counts = {
        str(k): int(v)
        for k, v in (document.get("current") or {}).items()
        if isinstance(v, int)
    }
    owners = {
        str(k): int(v)
        for k, v in (document.get("owner") or {}).items()
        if isinstance(v, int)
    }
    return PoolState(counts, owners)


class DayRow:
    def __init__(self, day: str, waits: List[Wait]):
        measured = [w for w in waits if not w.lease_failed]
        minutes = [w.minutes for w in measured]
        self.day = day
        self.count = len(measured)
        # Runs refused a project. Not in `count` or the percentiles: a failed
        # run's wait is the minute before it asked, and four of them on a day
        # of thirty cannot move a p95 (#2747).
        self.lease_failures = len(waits) - len(measured)
        self.p50 = percentile(minutes, PERCENTILE_P50)
        self.p95 = percentile(minutes, PERCENTILE_P95)
        self.worst = max(minutes) if minutes else 0.0
        concurrencies = {w.max_concurrency for w in waits if w.max_concurrency}
        self.max_concurrency = max(concurrencies) if concurrencies else None

    def breached(self, p50_limit: float, p95_limit: float) -> bool:
        if self.count < MIN_SAMPLES_FOR_DAILY_VERDICT:
            return False
        return self.p50 > p50_limit or self.p95 > p95_limit


def daily_rows(waits: List[Wait]) -> List[DayRow]:
    by_day: Dict[str, List[Wait]] = {}
    for wait in waits:
        by_day.setdefault(wait.day, []).append(wait)
    return [DayRow(day, by_day[day]) for day in sorted(by_day)]


def recent_row(waits: List[Wait], window_end: datetime) -> dict:
    """The last RECENT_WINDOW_HOURS of the sweep, for the alert to quote.

    Filters the waits the sweep already holds, so it costs no reads. Below
    MIN_SAMPLES_FOR_RECENT_VERDICT the percentiles are None rather than a
    number over a handful of runs, and `runs` says why. `lease_failures` is
    the count behind the third breach trigger, and is not in `runs`.
    """
    start = window_end - timedelta(hours=RECENT_WINDOW_HOURS)
    recent = [w for w in waits if w.created >= start and not w.lease_failed]
    minutes = [w.minutes for w in recent]
    judged = len(recent) >= MIN_SAMPLES_FOR_RECENT_VERDICT
    return {
        "hours": RECENT_WINDOW_HOURS,
        "window_start": start.strftime(TIMESTAMP_FORMAT),
        "runs": len(recent),
        "lease_failures": len(recent_lease_failures(waits, window_end)),
        "judged": judged,
        "p50_minutes": round(percentile(minutes, PERCENTILE_P50), 1) if judged else None,
        "p95_minutes": round(percentile(minutes, PERCENTILE_P95), 1) if judged else None,
        "worst_minutes": round(max(minutes), 1) if judged else None,
    }


def recent_lease_failures(waits: List[Wait], window_end: datetime) -> List[Wait]:
    """Runs refused a project in the last RECENT_WINDOW_HOURS, newest first.

    Dated by the ask rather than by creation: a run can queue an hour before
    it reaches Boskos, and the failure is news for three hours from when it
    happened, not from when the run was created.
    """
    start = window_end - timedelta(hours=RECENT_WINDOW_HOURS)
    # Bounded above too: a replay's instant can fall between a run's creation
    # and its ask, and a refusal after the instant had not happened yet.
    failed = [
        w for w in waits
        if w.lease_failed
        and w.lease_requested is not None
        and start <= w.lease_requested <= window_end
    ]
    failed.sort(key=lambda w: w.lease_requested, reverse=True)
    return failed


def outliers(waits: List[Wait], threshold_minutes: float) -> List[Wait]:
    over = [w for w in waits if w.minutes > threshold_minutes]
    over.sort(key=lambda w: w.total_seconds, reverse=True)
    return over


def _segment_minutes(wait: Wait) -> Dict[str, Optional[float]]:
    return {
        key: None if value is None else round(value / SECONDS_PER_MINUTE, 1)
        for key, value in wait.segments.items()
    }


def segment_breakdown(waits: List[Wait]) -> List[dict]:
    """The median of each segment, and how many runs it was measured on.

    The count is not decoration. A segment whose source has moved goes quiet
    rather than wrong, and a median over the few runs that still parse reads
    exactly like a healthy number -- so under SEGMENT_MIN_COVERAGE the median is
    withheld and the row says it was not measured.
    """
    rows = []
    for key, label in SEGMENT_LABELS:
        present = [
            w.segments[key] / SECONDS_PER_MINUTE
            for w in waits
            if w.segments[key] is not None
        ]
        covered = bool(present) and len(present) >= len(waits) * SEGMENT_MIN_COVERAGE
        rows.append(
            {
                "segment": key,
                "label": label,
                "median_minutes": (
                    round(percentile(present, PERCENTILE_P50), 1) if covered else None
                ),
                "measured": len(present),
                "runs": len(waits),
            }
        )
    return rows


def leaked_leases(pool: Optional[PoolState], queue: Optional[LiveQueue]) -> List[str]:
    """Lease holders that no running prowjob accounts for.

    A leaked lease occupies a project as surely as a running test does, and from
    outside the pool looks equally full either way. Without this the verdict
    would read a leak as demand and recommend buying capacity to replace
    capacity that was never released.

    Compared against every tenant's running job, not this job's alone: the
    nightlies and the next lane lease from the same pool. A holder with no
    build ID anywhere in its name is a known job's fixed owner, a hand hold or
    a job that forgot the convention, and is reported by name, never as
    leaked: nothing in Deck can vouch for it either way. A holder whose run
    completed within RELEASE_GRACE is releasing (below), not leaked.

    Needs both sources: with no list of running jobs to compare against, every
    holder looks orphaned.
    """
    if pool is None or queue is None:
        return []
    orphaned = []
    for holder in pool.lease_holders():
        build = build_of(holder)
        if (
            build
            and build not in queue.all_running_build_ids
            and build not in queue.releasing_build_ids
        ):
            orphaned.append(holder)
    return orphaned


def releasing_leases(pool: Optional[PoolState], queue: Optional[LiveQueue]) -> List[str]:
    """Lease holders whose run's Deck completion stamp is inside RELEASE_GRACE:
    the wrapper releases the project after the pod's teardown, so these free
    themselves."""
    if pool is None or queue is None:
        return []
    return [h for h in pool.lease_holders() if build_of(h) in queue.releasing_build_ids]


def latest_max_concurrency(waits: List[Wait]) -> Optional[int]:
    """The concurrency cap the most recent run in the window ran under.

    Read per build rather than hardcoded: it has moved four times in three
    weeks here (1, 2, 6, 10), and a stale copy of it would misdiagnose every
    breach it was consulted on.
    """
    with_cap = [w for w in waits if w.max_concurrency]
    if not with_cap:
        return None
    return max(with_cap, key=lambda w: w.created).max_concurrency


def _fmt(minutes: float) -> str:
    return f"{minutes:.1f}"


def summarise(
    window_start: datetime,
    window_end: datetime,
    p50_limit: float,
    p95_limit: float,
    outlier_limit: float,
    trend: Source,
    live: Source,
    pool: Source,
) -> dict:
    """Everything the check concluded, as data.

    Split from the rendering below so the same run can be printed for a person
    and emitted as JSON for whatever delivers the alert. The alert is the reason
    the split matters: a notification that says only "exit 1" makes the reader
    go and run the check again, so the numbers have to travel with it.
    """
    # A sweep whose newest builds could not be read travels with its error:
    # the builds that did read are still reported, under that verdict.
    sweep: Optional[Sweep] = trend.value
    waits = sweep.waits if sweep else []
    # A run refused a project is counted and never measured: its wait is the
    # minute before it asked, and in the percentiles it reads as a fast run
    # on the afternoon the pool had nothing to give (#2747).
    measured = [w for w in waits if not w.lease_failed]
    failed = sorted(
        (w for w in waits if w.lease_failed), key=lambda w: w.lease_requested, reverse=True
    )
    recent_failed = recent_lease_failures(waits, window_end)
    rows = daily_rows(waits)
    breached_days = [r for r in rows if r.breached(p50_limit, p95_limit)]
    minutes = [w.minutes for w in measured]

    queue: Optional[LiveQueue] = live.value if live.ok else None
    live_breach = [w for w in queue.waiting if w.minutes > p95_limit] if queue else []
    # A backlog at the p50 bar, the bar the health bot and docs/ci-health.md
    # use for "runs are waiting now": what a refusal yields to in cause().
    live_backlog = any(w.minutes > p50_limit for w in queue.waiting) if queue else False

    pool_state: Optional[PoolState] = pool.value if pool.ok else None
    concurrency = latest_max_concurrency(waits)

    # The cap and the pool size are set in two different repositories, so
    # nothing keeps them in step. A cap below the pool leaves the extra projects
    # to the other jobs: they sit free while presubmit runs queue, which from
    # outside reads exactly like a control-plane stall.
    stranded = (
        max(0, pool_state.total - concurrency)
        if pool_state is not None and concurrency is not None
        else 0
    )

    # The third trigger is one refusal in the recent window: it needs no
    # sample floor, because one is Boskos saying the pool was full for the
    # whole acquire, and it ages out with the window rather than the week.
    breached = bool(breached_days or live_breach or recent_failed)
    if not trend.ok and not breached:
        verdict, exit_code = VERDICT_UNMEASURED, EXIT_UNMEASURED
    elif not breached:
        verdict, exit_code = VERDICT_OK, EXIT_OK
    else:
        verdict, exit_code = VERDICT_BREACH, EXIT_BREACH

    # Only diagnosed when there is something to diagnose. `cause` answers "why
    # are runs waiting", and on a green run the answer is that they are not --
    # emitting CONCURRENCY_CAP beside verdict OK reads as a live problem to
    # anything filtering on the label. What the cap and the pool size are is
    # still reported, under `max_concurrency` and `pool.stranded`.
    leaked = leaked_leases(pool_state, queue)
    releasing = releasing_leases(pool_state, queue)
    cause_label, cause_text = (
        cause(pool_state, queue, concurrency, len(recent_failed), leaked, live_backlog, releasing)
        if breached
        else (None, [])
    )

    return {
        "job": JOB_NAME,
        "window_start": window_start.strftime(TIMESTAMP_FORMAT),
        "window_end": window_end.strftime(TIMESTAMP_FORMAT),
        "thresholds": {
            "p50_minutes": p50_limit,
            "p95_minutes": p95_limit,
            "outlier_minutes": outlier_limit,
        },
        # Its percentiles are evidence, not a verdict: `breached` stays on the
        # daily rows, the live queue and this block's `lease_failures` count,
        # so TestGrid's row does not move with its p50 or p95.
        "recent": recent_row(waits, window_end),
        "trend": {
            "read": trend.ok,
            "error": trend.error,
            "runs": len(measured),
            "lease_failures": len(failed),
            "p50_minutes": round(percentile(minutes, PERCENTILE_P50), 1),
            "p95_minutes": round(percentile(minutes, PERCENTILE_P95), 1),
            "worst_minutes": round(max(minutes), 1) if minutes else 0.0,
            # What the sweep actually covered, which is the window it was asked
            # for unless the deadline cut it short, plus what it cost to do.
            "window_start": (
                sweep.window_start if sweep else window_start
            ).strftime(TIMESTAMP_FORMAT),
            "truncated": bool(sweep and sweep.truncated),
            "builds_read": sweep.builds_read if sweep else 0,
            "unreadable": sweep.unreadable if sweep else [],
            "elapsed_seconds": round(sweep.elapsed_seconds, 1) if sweep else 0.0,
            "segments": segment_breakdown(measured),
            "days": [
                {
                    "day": r.day,
                    "runs": r.count,
                    "lease_failures": r.lease_failures,
                    "p50_minutes": round(r.p50, 1),
                    "p95_minutes": round(r.p95, 1),
                    "worst_minutes": round(r.worst, 1),
                    "max_concurrency": r.max_concurrency,
                    "breached": r.breached(p50_limit, p95_limit),
                    "judged": r.count >= MIN_SAMPLES_FOR_DAILY_VERDICT,
                }
                for r in rows
            ],
            "breached_days": [r.day for r in breached_days],
        },
        "outliers": [
            {
                "minutes": round(w.minutes, 1),
                "created": w.created.strftime(TIMESTAMP_FORMAT),
                "pull": w.pull,
                "build_id": str(w.build_id),
                # "175 minutes, all of it in Prow's queue" and "175 minutes, 9
                # of them waiting for a project" are different incidents with
                # different remedies, so the split travels with each one.
                "segments": _segment_minutes(w),
            }
            for w in outliers(measured, outlier_limit)
        ],
        # Every refusal in the window, newest first; `recent` marks the ones
        # inside the trigger window, which `recent.lease_failures` counts.
        "lease_failures": [
            {
                "build_id": str(w.build_id),
                "pull": w.pull,
                "created": w.created.strftime(TIMESTAMP_FORMAT),
                "lease_requested": w.lease_requested.strftime(TIMESTAMP_FORMAT),
                "recent": w in recent_failed,
            }
            for w in failed
        ],
        "queue": {
            "read": live.ok,
            "error": live.error,
            # When Deck was read: the clock `waiting_runs[].minutes` counts
            # from, which on a live run is after the sweep, not window_end.
            "read_at": (
                queue.read_at.strftime(TIMESTAMP_FORMAT) if queue and queue.read_at else None
            ),
            "waiting": len(queue.waiting) if queue else None,
            "running": queue.running if queue else None,
            "over_threshold": len(live_breach),
            "waiting_runs": [
                {"minutes": round(w.minutes, 1), "pull": w.pull}
                for w in (queue.waiting if queue else [])
            ],
        },
        "pool": {
            "read": pool.ok,
            "error": pool.error,
            "busy": pool_state.busy if pool_state else None,
            "free": pool_state.free if pool_state else None,
            "total": pool_state.total if pool_state else None,
            "in_transition": pool_state.in_transition if pool_state else None,
            "stranded": stranded,
        },
        "max_concurrency": concurrency,
        # Boskos's states by name, and the owners that are not a Prow run,
        # each with its count; None when the pool was not read.
        "states": dict(pool_state.counts) if pool_state else None,
        "held_by_job": pool_state.held_by_job() if pool_state else None,
        "no_build_id": pool_state.no_build_id() if pool_state else None,
        "leaked_leases": leaked,
        "releasing_leases": releasing,
        "cause": cause_label,
        "cause_text": cause_text,
        "breached": breached,
        "verdict": verdict,
        "exit_code": exit_code,
    }


def render(summary: dict) -> str:
    """The human report, from the same data --json emits."""
    trend = summary["trend"]
    queue = summary["queue"]
    pool = summary["pool"]
    limits = summary["thresholds"]
    out: List[str] = []

    out.append("=" * REPORT_WIDTH)
    out.append(f" Evaluation pool queue wait: {summary['job']}")
    out.append(f" {summary['window_start']}  ->  {summary['window_end']}")
    out.append("=" * REPORT_WIDTH)

    if not trend["read"] and trend["days"]:
        out.append(
            f"\n[?] The newest builds could not be read, so this run is not a"
            f" measurement: {trend['error']}\n    The numbers below are over the"
            " builds that did read."
        )
    elif not trend["read"]:
        out.append(f"\n[?] Trend not measured: {trend['error']}")

    if trend["truncated"]:
        out.append(
            f"\n[!] The sweep ran out of time and covers {trend['window_start']}"
            " onward,\n    not the whole window above. Older days are missing"
            " from the table, not empty."
        )

    if trend["unreadable"]:
        names = ", ".join(u["build_id"] for u in trend["unreadable"])
        out.append(
            f"\n[!] {len(trend['unreadable'])} build(s) could not be read and are"
            f" left out of the numbers: {names}"
        )

    if trend["days"]:
        out.append(
            f"\nPer-day wait in minutes"
            f"  (thresholds: p50 > {_fmt(limits['p50_minutes'])},"
            f" p95 > {_fmt(limits['p95_minutes'])})\n"
        )
        out.append(
            f"{'day':<12}{'runs':>6}{'p50':>9}{'p95':>9}{'worst':>9}{'conc':>7}"
            f"{'refused':>9}   "
        )
        for row in trend["days"]:
            concurrency = "-" if row["max_concurrency"] is None else str(row["max_concurrency"])
            flag = "  BREACH" if row["breached"] else ""
            thin = "" if row["judged"] else f"  {TOO_FEW_RUNS}"
            out.append(
                f"{row['day']:<12}{row['runs']:>6}{_fmt(row['p50_minutes']):>9}"
                f"{_fmt(row['p95_minutes']):>9}{_fmt(row['worst_minutes']):>9}"
                f"{concurrency:>7}{row['lease_failures']:>9}{flag}{thin}"
            )
        out.append(
            f"\n{'window':<12}{trend['runs']:>6}{_fmt(trend['p50_minutes']):>9}"
            f"{_fmt(trend['p95_minutes']):>9}{_fmt(trend['worst_minutes']):>9}"
            f"{'':>7}{trend['lease_failures']:>9}"
        )
        # The stretch the chat alert quotes, on the same columns as the days
        # above it, so the two can be compared without arithmetic.
        recent = summary["recent"]
        label = f"last {recent['hours']}h"
        if recent["judged"]:
            out.append(
                f"{label:<12}{recent['runs']:>6}{_fmt(recent['p50_minutes']):>9}"
                f"{_fmt(recent['p95_minutes']):>9}{_fmt(recent['worst_minutes']):>9}"
                f"{'':>7}{recent['lease_failures']:>9}"
            )
        else:
            refused = f", {recent['lease_failures']} refused" if recent["lease_failures"] else ""
            out.append(f"{label:<12}{recent['runs']:>6}   {TOO_FEW_RUNS}{refused}")
        if trend["elapsed_seconds"]:
            out.append(
                f"{trend['builds_read']} builds read in "
                f"{trend['elapsed_seconds']}s."
            )
    elif trend["read"]:
        out.append("\nNo runs were created in this window.")

    if trend["runs"]:
        out.append("\nWhere the setup time goes (window median)\n")
        for row in trend["segments"]:
            value = (
                SEGMENT_UNMEASURED
                if row["median_minutes"] is None
                else f"{_fmt(row['median_minutes'])} min"
            )
            out.append(
                f"  {row['label']:<{SEGMENT_LABEL_WIDTH}}"
                f"{value:>{SEGMENT_VALUE_WIDTH}}"
                f"   ({row['measured']} of {row['runs']})"
            )

    over = summary["outliers"]
    out.append(
        f"\nIndividual runs that waited over "
        f"{_fmt(limits['outlier_minutes'])} minutes: {len(over)}"
    )
    if over:
        out.append("A long wait among a handful of runs moves no percentile, so these are")
        out.append("listed one by one rather than left to the table above.\n")
        for wait in over:
            out.append(
                f"  {_fmt(wait['minutes']):>8} min  {wait['created']}  "
                f"PR {wait['pull'] or '?':<6}  build {wait['build_id']}"
            )
            out.append(
                " " * OUTLIER_DETAIL_INDENT
                + "  ".join(
                    f"{key} {'-' if value is None else _fmt(value)}"
                    for key, value in wait["segments"].items()
                )
            )

    if not queue["read"]:
        out.append(f"\nQueued right now: not known -- {queue['error']}")
    else:
        out.append(
            f"\nQueued right now: {queue['waiting']} run(s) with no pod yet, "
            f"{queue['running']} running"
        )
        for wait in queue["waiting_runs"]:
            marker = "  BREACH" if wait["minutes"] > limits["p95_minutes"] else ""
            out.append(f"  {_fmt(wait['minutes']):>8} min  PR {wait['pull'] or '?'}{marker}")
        out.append(
            f"  (Deck keeps {int(DECK_HORIZON.total_seconds() // SECONDS_PER_HOUR)}h of history;"
            " a run older than that is invisible here.)"
        )

    if not pool["read"]:
        out.append(f"\nPool state: not known -- {pool['error']}")
    else:
        out.append(
            f"\nPool state: {pool['busy']} leased, {pool['free']} free, "
            f"{pool['total']} projects total"
        )
        if pool["in_transition"]:
            out.append(
                f"  {pool['in_transition']} project(s) out of rotation, not leasable:"
                f" {_states_text(summary['states'])}"
            )
        by_job = summary["held_by_job"]
        if by_job:
            out.append(
                f"  {sum(by_job.values())} project(s) held by a job without a run ID:"
                f" {_holders_text(by_job)}"
            )
        unnamed = summary["no_build_id"]
        if unnamed:
            out.append(
                f"  {sum(unnamed.values())} project(s) leased with no build ID in the owner:"
                f" {_holders_text(unnamed)}"
            )
    concurrency = summary["max_concurrency"]
    out.append(
        "Concurrency cap: "
        + ("not known" if concurrency is None else str(concurrency))
        + "  (max_concurrency, read from the newest run in the window)"
    )

    if pool["stranded"] > 0:
        out.append(
            f"\n[!] The cap ({concurrency}) is below the pool ({pool['total']}): "
            f"{pool['stranded']} project(s) are out of the presubmit's reach, the other jobs' room."
        )

    releasing = summary["releasing_leases"]
    if releasing:
        out.append(
            f"\n{len(releasing)} lease(s) held by runs whose Deck completion stamp is inside the"
            f" last {int(RELEASE_GRACE.total_seconds() // SECONDS_PER_MINUTE)} min, so still tearing"
            " down (an abort's stamp is start + 30:00, see docs/ci-pool-projects.md):"
        )
        for holder in releasing:
            out.append(f"      {holder}")
    orphans = summary["leaked_leases"]
    if orphans:
        out.append(f"\n[!] {len(orphans)} lease(s) held by runs Deck does not show running.")
        out.append("    A leaked lease occupies a project exactly as a running test does,")
        out.append("    so the pool reads as full without the demand to justify it. A hand")
        out.append("    hold named after a run reads the same: rename it rather than release it.")
        for holder in orphans:
            out.append(f"      {holder}")

    out.append("\n" + "-" * REPORT_WIDTH)
    if summary["verdict"] == VERDICT_UNMEASURED:
        if trend["days"]:
            out.append("COULD NOT MEASURE. The newest builds could not be read, so the current")
            out.append("wait is unknown; the numbers above are over the builds that did read.")
        else:
            out.append("COULD NOT MEASURE. The thresholds were not crossed because the wait")
            out.append("was not measured.")
        out.append("This is not a green run.")
        out.append("-" * REPORT_WIDTH)
        return "\n".join(out)

    if summary["verdict"] == VERDICT_OK:
        out.append("WITHIN THRESHOLD. No action.")
        out.append("-" * REPORT_WIDTH)
        return "\n".join(out)

    if trend["breached_days"]:
        out.append(
            f"THRESHOLD BREACHED on {len(trend['breached_days'])} day(s): "
            + ", ".join(trend["breached_days"])
        )
    if queue["over_threshold"]:
        out.append(
            f"QUEUE IS LONG RIGHT NOW: {queue['over_threshold']} run(s) waiting over "
            f"{_fmt(limits['p95_minutes'])} minutes."
        )
    refused = [f for f in summary["lease_failures"] if f["recent"]]
    if refused:
        out.append(
            f"LEASE FAILED: {len(refused)} run(s) asked Boskos for a project in the last"
            f" {summary['recent']['hours']}h and got none."
        )
        for failure in refused:
            out.append(
                f"  {failure['lease_requested']}  PR {failure['pull'] or '?':<6}"
                f"  build {failure['build_id']}"
            )

    out.append("")
    out.extend(summary["cause_text"])
    out.append("")
    out.append("Expansion is a human decision. This check does not provision anything.")
    out.append("-" * REPORT_WIDTH)
    return "\n".join(out)


def _states_text(states: Optional[Dict[str, int]]) -> str:
    """`rebuilding 2, cleaning 1`: the states that are neither busy nor free."""
    return ", ".join(
        f"{state} {count}"
        for state, count in sorted((states or {}).items())
        if state not in (BOSKOS_STATE_BUSY, BOSKOS_STATE_FREE) and count
    )


def _holders_text(held: Dict[str, int]) -> str:
    """`hangdng-rebuild (2)`: each hand owner with how many it holds."""
    return ", ".join(f"{owner} ({count})" for owner, count in sorted(held.items()))


def _pool_now_lines(
    pool_state: PoolState, leaked: Sequence[str], releasing: Sequence[str] = ()
) -> List[str]:
    """What the projects are doing, for a cause that turns on it."""
    lines = [
        f"Pool now: {pool_state.busy} leased, {pool_state.free} free,"
        f" {pool_state.total} total."
    ]
    rotation = _states_text(pool_state.counts)
    if rotation:
        lines.append(f"  out of rotation: {rotation}")
    by_job = pool_state.held_by_job()
    if by_job:
        lines.append(f"  held by a job without a run ID: {_holders_text(by_job)}")
    unnamed = pool_state.no_build_id()
    if unnamed:
        lines.append(f"  no build ID in the owner: {_holders_text(unnamed)}")
    if leaked:
        lines.append(f"  {len(leaked)} lease(s) leaked, named under leaked_leases")
    if releasing:
        lines.append(f"  {len(releasing)} lease(s) releasing, their run's Deck stamp inside the grace")
    return lines


def _cap_at_pool_caveat(
    pool_state: PoolState, concurrency: Optional[int]
) -> List[str]:
    """The extra sentence a saturated cap earns, if it is saturated.

    Appended to whatever cause was diagnosed rather than being a cause of its
    own: the labels are what the periodic and any alert policy filter on, and a
    fifth one would send readers to a remedy that does not exist.

    With the cap at or above the pool, Prow admits enough pods to claim every
    project, so nothing is held in reserve. One project cleaning, dirty, or
    leaked is then a pod that starts on time and blocks inside `boskosctl
    acquire` until its timeout. The Boskos acquire segment is where that shows.
    """
    if concurrency is None or concurrency < pool_state.total:
        return []
    lines = [
        "",
        f"Note: the cap ({concurrency}) is at or above the pool"
        f" ({pool_state.total}), so no",
        "project is held back for a late pod. Any project not free is a pod that"
        " waits",
        "inside `boskosctl acquire` rather than in Prow's queue -- read the Boskos",
        "acquire segment above, not the queue segment.",
    ]
    if pool_state.in_transition:
        lines.append(
            f"{pool_state.in_transition} project(s) are in neither state right now."
        )
    return lines


def cause(
    pool_state: Optional[PoolState],
    queue: Optional[LiveQueue],
    concurrency: Optional[int],
    lease_failures: int = 0,
    leaked: Sequence[str] = (),
    live_backlog: bool = False,
    releasing: Sequence[str] = (),
) -> Tuple[str, List[str]]:
    """Why runs are waiting, and therefore what to do about it.

    Returns the machine-readable label and the prose, together, so the two
    cannot drift: --json emits the label and an alert policy branches on it,
    while the report prints the prose underneath.

    Three causes look identical from the outside -- runs queue, nothing fails --
    and they call for three different things, one of which costs a project.

    Ordered by what can be ruled out cheapest. A full pool is unambiguous. A
    pool with free projects that nothing can reach is the concurrency cap, and
    checking that before blaming the control plane matters because the two are
    indistinguishable in the wait times alone: in both, runs sit in `triggered`
    while projects sit free.

    A refusal outranks the wait: `lease_failures` runs in the recent window
    asked Boskos and got nothing for the whole acquire, which is the pool full
    at that moment whatever it holds now. That is CAPACITY, and the text says
    what the projects are doing, because the remedy differs when two of them
    are a repair or a leak (#2747). It is evidence about that moment only, so
    a live reading that contradicts it wins: `live_backlog` (a run queued past
    the p50 limit right now) over projects sitting free is the control plane
    or the cap, diagnosed below with the refusal still stated first.
    """
    refused = [
        f"{lease_failures} run(s) in the last {RECENT_WINDOW_HOURS}h asked Boskos for a"
        " project and got none",
        "before the acquire gave up: nothing was free for that long.",
    ]
    if pool_state is None:
        return CAUSE_UNKNOWN, (refused + [""] if lease_failures else []) + [
            "Cause unknown: the pool's occupancy could not be read, and a long wait",
            "means opposite things depending on it. Do not onboard a project on the",
            "strength of this run alone -- the Boskos acquire segment above breaks",
            "the tie: late lease, real contention; prompt lease, control plane.",
        ]

    if lease_failures and not (live_backlog and pool_state.free > 0):
        # Not the cap caveat: a refused run never waited anywhere, and the
        # lines above already name what is out of rotation.
        return CAUSE_CAPACITY, ["CAPACITY. " + refused[0]] + refused[1:] + [
            "What the projects are doing decides the remedy: a repair ends, a leak is",
            "released, and demand needs the next project, per the pool runbook:",
            "docs/ci-pool-projects.md",
        ] + _pool_now_lines(pool_state, leaked, releasing)

    label, lines = _wait_cause(pool_state, queue, concurrency)
    return label, (refused + [""] + lines) if lease_failures else lines


def _wait_cause(
    pool_state: PoolState, queue: Optional[LiveQueue], concurrency: Optional[int]
) -> Tuple[str, List[str]]:
    """The ladder for a wait: full pool, then the cap, then the control plane."""
    if pool_state.free == 0:
        return CAUSE_CAPACITY, [
            "CAPACITY. Every project was leased while runs were waiting, so the",
            "queue is real demand. Onboard the next project, per the pool runbook:",
            "docs/ci-pool-projects.md",
        ] + _cap_at_pool_caveat(pool_state, concurrency)

    if concurrency is not None and pool_state.total > concurrency:
        lines = [
            f"CONCURRENCY CAP, not capacity. {pool_state.free} project(s) were free",
            f"while runs waited. max_concurrency is {concurrency} against a pool of",
            f"{pool_state.total}, so what holds the queue back is the cap rather than",
            "the number of projects.",
        ]
        if queue is not None and queue.running >= concurrency:
            lines.append(
                f"Deck confirms it: {queue.running} run(s) running, which is the cap."
            )
        lines += [
            "",
            "The pool is shared: the gap between the cap and the pool is the share the",
            "nightly, today, GitLab and reconcile jobs lease from. Moving the cap trades",
            "presubmit throughput against their room, and is a human decision.",
        ]
        return CAUSE_CONCURRENCY_CAP, lines

    return CAUSE_CONTROL_PLANE, [
        f"CONTROL PLANE, not capacity. {pool_state.free} project(s) were free while",
        "runs were waiting, and the concurrency cap was not what held them back, so",
        "there was nothing for them to wait for. This is the shape of",
        "GoogleCloudPlatform/oss-test-infra#2666, where prowjobs sat in `triggered`",
        "with an idle build cluster. Onboarding another project would spend money",
        "and change nothing. The Boskos acquire segment above confirms it: late",
        "lease, real contention; prompt lease, control plane.",
    ] + _cap_at_pool_caveat(pool_state, concurrency)


def _xml_escape(text: str, escapes: Sequence[Tuple[str, str]]) -> str:
    for char, entity in escapes:
        text = text.replace(char, entity)
    return text


def _xml_text(text: Optional[str]) -> str:
    return XML_INVALID_CHARS.sub("", text or "")


def _xml_open(tag: str, attributes: Dict[str, str]) -> str:
    """`<tag a="b"` without its closing bracket; attributes in the order given."""
    return f"<{tag}" + "".join(
        f' {name}="{_xml_escape(value, XML_ATTRIBUTE_ESCAPES)}"'
        for name, value in attributes.items()
    )


def _xml_element(tag: str, attributes: Dict[str, str], text: str = "") -> str:
    """One childless element on one line, self-closing when it has no text."""
    if not text:
        return _xml_open(tag, attributes) + " />"
    return f"{_xml_open(tag, attributes)}>{_xml_escape(text, XML_TEXT_ESCAPES)}</{tag}>"


def _junit_case(name: str, inner: Sequence[str]) -> List[str]:
    """A <testcase> as lines: self-closing when empty, else wrapping `inner`,
    which is indented one level further."""
    attributes = {"name": name, "classname": JUNIT_SUITE_NAME}
    if not inner:
        return [_xml_element("testcase", attributes)]
    return (
        [_xml_open("testcase", attributes) + ">"]
        + [JUNIT_INDENT + line for line in inner]
        + ["</testcase>"]
    )


def _junit_value(value) -> List[str]:
    metric = {"name": JUNIT_METRIC_PROPERTY, "value": str(value)}
    return [
        "<properties>",
        JUNIT_INDENT + _xml_element("property", metric),
        "</properties>",
    ]


def _junit_skip(message: Optional[str]) -> List[str]:
    # The reason goes in both places because JUnit readers differ on which
    # they show: the attribute is the schema's, the text is what several print.
    reason = _xml_text(message) or SEGMENT_UNMEASURED
    return [_xml_element(JUNIT_TAG_SKIPPED, {"message": reason}, reason)]


def _junit_failure(message: str, text: str) -> List[str]:
    attributes = {"message": _xml_text(message)}
    return [_xml_element(JUNIT_TAG_FAILURE, attributes, _xml_text(text))]


def junit_report(summary: dict) -> str:
    """The run as JUnit, one <testcase> per row, from the same data --json emits.

    The rows, what may fail, and why a number the run could not measure is a
    skipped row rather than a zero are with the JUNIT_* constants above.
    """
    trend = summary["trend"]
    queue = summary["queue"]
    pool = summary["pool"]

    # Each row is (name, tag of its one child or None, that child's lines).
    rows: List[Tuple[str, Optional[str], List[str]]] = []

    def add(name: str, tag: Optional[str] = None, inner: Sequence[str] = ()) -> None:
        rows.append((name, tag, list(inner)))

    if summary["exit_code"] != EXIT_OK:
        message = summary["verdict"]
        if summary["cause"]:
            message += f" ({summary['cause']})"
        body = "\n".join(summary["cause_text"]) or trend["error"]
        add(JUNIT_ROW_VERDICT, JUNIT_TAG_FAILURE, _junit_failure(message, body))
    else:
        add(JUNIT_ROW_VERDICT)

    # Skipped unless the percentile covers the window the row names; the
    # constants above say why an empty or a cut-short window is not graphed.
    if not trend["read"]:
        setup_measured, setup_skip = False, trend["error"]
    elif trend["truncated"]:
        setup_measured = False
        setup_skip = JUNIT_TRUNCATED_MESSAGE.format(window_start=trend["window_start"])
    elif trend["runs"] == 0 and trend["lease_failures"]:
        setup_measured, setup_skip = False, JUNIT_ALL_REFUSED_MESSAGE
    elif trend["runs"] == 0:
        setup_measured, setup_skip = False, JUNIT_NO_RUNS_MESSAGE
    else:
        setup_measured, setup_skip = True, None
    for name, key in ((JUNIT_ROW_P50, "p50_minutes"), (JUNIT_ROW_P95, "p95_minutes")):
        if setup_measured:
            add(name, "properties", _junit_value(trend[key]))
        else:
            add(name, JUNIT_TAG_SKIPPED, _junit_skip(setup_skip))

    # An empty queue is a measured zero: Deck was read and nothing was waiting.
    if queue["read"]:
        longest = max((run["minutes"] for run in queue["waiting_runs"]), default=0.0)
        add(JUNIT_ROW_QUEUE, "properties", _junit_value(longest))
    else:
        add(JUNIT_ROW_QUEUE, JUNIT_TAG_SKIPPED, _junit_skip(queue["error"]))

    if pool["read"]:
        add(JUNIT_ROW_FREE, "properties", _junit_value(pool["free"]))
    else:
        add(JUNIT_ROW_FREE, JUNIT_TAG_SKIPPED, _junit_skip(pool["error"]))

    # The recent window is the newest stretch, which a cut-short sweep still
    # covers unless the cut fell inside it: the sweep walks whole days and
    # drops the unfinished ones, so between 00:00 and 03:00 UTC a truncated
    # sweep can start after the window does, and a count over the remainder
    # would graph as a measured zero. Both stamps are TIMESTAMP_FORMAT, so the
    # string compare is the chronological one.
    recent = summary["recent"]
    if not trend["read"]:
        add(JUNIT_ROW_LEASE_FAILURES, JUNIT_TAG_SKIPPED, _junit_skip(trend["error"]))
    elif trend["truncated"] and trend["window_start"] > recent["window_start"]:
        add(
            JUNIT_ROW_LEASE_FAILURES,
            JUNIT_TAG_SKIPPED,
            _junit_skip(JUNIT_TRUNCATED_MESSAGE.format(window_start=trend["window_start"])),
        )
    else:
        add(JUNIT_ROW_LEASE_FAILURES, "properties", _junit_value(recent["lease_failures"]))
    unnamed = sum((summary["no_build_id"] or {}).values())
    for name, value in (
        (JUNIT_ROW_NO_BUILD_ID, unnamed),
        (JUNIT_ROW_OUT_OF_ROTATION, pool["in_transition"]),
    ):
        if pool["read"]:
            add(name, "properties", _junit_value(value))
        else:
            add(name, JUNIT_TAG_SKIPPED, _junit_skip(pool["error"]))

    suite = {
        "name": JUNIT_SUITE_NAME,
        "tests": str(len(rows)),
        "failures": str(sum(tag == JUNIT_TAG_FAILURE for _, tag, _ in rows)),
        "skipped": str(sum(tag == JUNIT_TAG_SKIPPED for _, tag, _ in rows)),
    }
    lines = [
        JUNIT_DECLARATION.format(encoding=JUNIT_ENCODING),
        _xml_open("testsuite", suite) + ">",
    ]
    for name, _, inner in rows:
        lines.extend(JUNIT_INDENT + line for line in _junit_case(name, inner))
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def write_junit(path: str, summary: dict) -> None:
    """Write junit_report() to `path`, creating the directory above it."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(junit_report(summary), encoding=JUNIT_ENCODING)


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser that exits EXIT_USAGE rather than argparse's own 2."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def measure(
    window_days: int = DEFAULT_WINDOW_DAYS,
    as_of: Optional[datetime] = None,
    p50_limit: float = DEFAULT_P50_THRESHOLD_MINUTES,
    p95_limit: float = DEFAULT_P95_THRESHOLD_MINUTES,
    outlier_limit: float = DEFAULT_OUTLIER_THRESHOLD_MINUTES,
    boskos_via: str = BOSKOS_VIA_KUBECTL,
    context: str = PROW_BUILD_CLUSTER_CONTEXT,
    workers: int = DEFAULT_WORKERS,
    from_dir: Optional[str] = None,
    as_json: bool = False,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    junit_path: Optional[str] = None,
) -> int:
    window_end = as_of or datetime.now(timezone.utc)
    window_start = window_end - timedelta(days=window_days)

    trend = collect_waits(window_start, window_end, workers, from_dir, deadline_seconds)

    # Deck and Boskos both answer about *now*, so replaying a past window with
    # them attached would pair an old trend with today's queue and read as if
    # they described the same moment.
    if as_of is not None and from_dir is None:
        replay = Source(error="not read: --as-of replays a past window, and this is live")
        live, pool = replay, replay
    else:
        # A fixture replay keeps the instant it was captured at; a live read
        # takes its own clock after the sweep (fetch_live_queue says why).
        live = fetch_live_queue(window_end if from_dir is not None else None, from_dir)
        pool = fetch_pool_state(boskos_via, context, from_dir)
    held = fetch_held(boskos_via, context, from_dir) if from_dir is not None or as_of is None else Source(error="not read: --as-of replays a past window")

    summary = summarise(
        window_start,
        window_end,
        p50_limit,
        p95_limit,
        outlier_limit,
        trend,
        live,
        pool,
    )
    # Which project each holder has, for the health bot's fixture rule;
    # None with the reason when the list could not be read.
    summary[HELD_KEY] = held.value if held.ok else None
    summary[HELD_ERROR_KEY] = held.error

    # Written before the report is printed, and a write that fails is reported
    # rather than raised: the exit code is the verdict, and the tab still shows
    # pass/fail from the job status when the file is missing.
    if junit_path is not None:
        try:
            write_junit(junit_path, summary)
        except OSError as exc:
            print(f"could not write --junit file {junit_path}: {exc}", file=sys.stderr)

    if as_json:
        # The rendered report travels inside the payload rather than beside it.
        # Whatever delivers the alert then has both without running the check
        # twice, and a seven-day window costs about a minute a run.
        print(json.dumps({**summary, "report": render(summary)}, indent=1))
    else:
        print(render(summary))
    return summary["exit_code"]


def main() -> int:
    parser = _Parser(
        description=(
            "Measure how long CI runs wait for a pool project, and report whether a "
            "long wait is the pool being full or the Prow control plane stalling."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0  the window measured, nothing over threshold\n"
            "  1  a threshold was crossed -- read the cause line before acting\n"
            "  2  the wait could not be measured; not a green run\n"
            " 64  bad command line\n"
        ),
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help=(
            f"days of history to measure (default: {DEFAULT_WINDOW_DAYS}). A rolling "
            "day cannot survive a weekend here, where Saturdays run single-digit "
            "numbers of builds."
        ),
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help=(
            "end the window at this UTC time (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ) "
            "instead of now, to replay a past day. Deck and Boskos describe the "
            "present, so they are not read in this mode."
        ),
    )
    parser.add_argument(
        "--p50-threshold-minutes",
        type=float,
        default=DEFAULT_P50_THRESHOLD_MINUTES,
        help=f"median wait that counts as a breach (default: {DEFAULT_P50_THRESHOLD_MINUTES})",
    )
    parser.add_argument(
        "--p95-threshold-minutes",
        type=float,
        default=DEFAULT_P95_THRESHOLD_MINUTES,
        help=f"95th-percentile wait that counts as a breach (default: {DEFAULT_P95_THRESHOLD_MINUTES})",
    )
    parser.add_argument(
        "--outlier-threshold-minutes",
        type=float,
        default=DEFAULT_OUTLIER_THRESHOLD_MINUTES,
        help=(
            "list every run that waited longer than this, whatever the percentiles "
            f"did (default: {DEFAULT_OUTLIER_THRESHOLD_MINUTES})"
        ),
    )
    parser.add_argument(
        "--boskos-via",
        choices=BOSKOS_VIA_CHOICES,
        default=BOSKOS_VIA_KUBECTL,
        help=(
            "how to reach the Boskos metric endpoint: port-forward with kubectl "
            "(default), direct HTTP when running inside the build cluster, or skip "
            "it and report the cause as unknown"
        ),
    )
    parser.add_argument(
        "--context",
        default=PROW_BUILD_CLUSTER_CONTEXT,
        help=f"kubectl context for the Prow build cluster (default: {PROW_BUILD_CLUSTER_CONTEXT})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"parallel GCS reads (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--deadline-seconds",
        type=float,
        default=DEFAULT_DEADLINE_SECONDS,
        help=(
            "stop sweeping after this long and report the window actually "
            f"covered (default: {DEFAULT_DEADLINE_SECONDS}). Days are walked "
            "newest first, so what a short sweep loses is the oldest history."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "print the findings as a JSON object instead of the table, with the "
            "rendered table under `report`. The exit code is unchanged. Intended "
            "for whatever delivers the alert: `cause` is one of "
            f"{CAUSE_CAPACITY}, {CAUSE_CONCURRENCY_CAP}, {CAUSE_CONTROL_PLANE}, "
            f"{CAUSE_UNKNOWN}, and only {CAUSE_CAPACITY} justifies onboarding."
        ),
    )
    parser.add_argument(
        "--junit",
        default=None,
        metavar="PATH",
        help=(
            "also write the findings as a JUnit file at this path, one test case "
            "per row, for the TestGrid tab's in-cell metric. Only the verdict row "
            "can fail; a number the run could not measure is a skipped row. The "
            "exit code is unchanged."
        ),
    )
    parser.add_argument(
        "--from-dir",
        default=None,
        help=(
            "read captured artifacts from this directory instead of the network. "
            "Expects prowjobs/*.json, and optionally deck.json and boskos.json."
        ),
    )
    args = parser.parse_args()

    as_of = None
    if args.as_of:
        as_of = parse_rfc3339(args.as_of)
        if as_of is None:
            try:
                as_of = datetime.strptime(args.as_of, DATE_FORMAT).replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                parser.error(f"--as-of is not a date or RFC 3339 timestamp: {args.as_of}")
    if args.window_days < 1:
        parser.error("--window-days must be at least 1")
    if args.deadline_seconds <= 0:
        parser.error("--deadline-seconds must be positive")
    # ThreadPoolExecutor raises on max_workers < 1, and the sweep catches its own
    # errors, so without this the run reports "could not measure" -- a usage
    # mistake wearing the exit code that means the pool could not be read.
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    return measure(
        window_days=args.window_days,
        as_of=as_of,
        p50_limit=args.p50_threshold_minutes,
        p95_limit=args.p95_threshold_minutes,
        outlier_limit=args.outlier_threshold_minutes,
        boskos_via=args.boskos_via,
        context=args.context,
        workers=args.workers,
        from_dir=args.from_dir,
        as_json=args.json,
        deadline_seconds=args.deadline_seconds,
        junit_path=args.junit,
    )


if __name__ == "__main__":
    sys.exit(main())
