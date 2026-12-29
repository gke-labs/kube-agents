#!/usr/bin/env python3
"""Track a check that failed and then passed on a re-run of the same commit.

A re-run that turns green without a new commit is a flake by construction: the
tree did not change between the two attempts, so whatever failed the first one
was not the code. Nothing records that today. The person who clicked re-run
moves on once the check is green, the failed attempt drops off the pull request
page behind the successful one, and the next person to hit the same failure
starts from nothing. `Python Unit Tests` failed three attempts across two runs
in two days in September 2026 (34233173585 once, 34297433610 twice) on pull
requests that did not touch Python, each attempt naming a different test of
the same class, and each re-run was an isolated event until someone read the
logs together and found one cause behind them.

So this writes it down. `.github/workflows/flaky-check-notify.yml` runs
`--sweep` every fifteen minutes: it lists each watched workflow's successful
runs created in the last few days, and a run whose latest attempt is not its
first is a re-run that went green. For each one not already on an issue it
decides whether the pair of attempts is a flake:

    attempt N passed, an earlier attempt failed, same commit -> record it
    anything else                                            -> nothing to say

Every earlier failed attempt, not only the one just before: a check that took
two re-runs to pass failed twice, each failure is a row, and the first one's
log is the half of the evidence a per-class fingerprint exists to collect. A
cancelled attempt in the chain is skipped rather than ending it.

One issue per flaky *container*, not per occurrence and not per run. The failed
attempts' job logs are read for the test ids that failed (unittest, go test and
pytest output are recognised), each id is reduced to its container -- the
unittest class, the top-level Go test, the pytest file -- and every container
gets an issue of its own keyed on the workflow plus that container. Keyed on
the id, a flaky shared fixture that surfaces through whichever test happens to
run first would file each surfacing separately, which is what the two-run
episode above would have got; keyed on the whole set of containers a run
failed, the same flake would file a second issue whenever another failure
happened alongside it. Each occurrence keeps the ids of its own container and
the issue lists their union. When no test id can be found the failing job and
step names stand in, one issue per job-and-step. A flake that recurs adds a
row to the issue it already has, so the issue accumulates the evidence --
dates, runs, pull requests, who re-ran -- that finding the cause needs, and a
reader sees one issue with three occurrences rather than three re-runs nobody
connected.

It never closes an issue. A flake is fixed by a change, not by a green run, and
every green run of a flaky check is exactly what a flake looks like from the
outside. Close it by hand when the cause is fixed; a recurrence after that opens
a fresh issue that links back to the closed one.

It reconciles rather than appends. Each occurrence is stored in the issue body
as a hidden line, the visible table is rebuilt from those lines on every update,
and an occurrence is identified by its run id and failed attempt -- so handling
the same event twice cannot add a second row, and a hand-edited body is restored
by the next occurrence. The title is written once and left alone after that,
so a rename that says what the cause turned out to be survives.

What this trusts: that a re-run is a human's decision. The sweep acts on
`run_attempt > 1`, which only a re-run produces, and this repository re-runs
nothing automatically. If something ever does, every retry it makes on a real
break becomes a row here.

Why a sweep and not the `workflow_run` event: the event fires on every
completion of every watched workflow, pull-request runs included, and the job
gate skipped six hundred of those runs a day for the one or two that were a
re-run (gke-labs/kube-agents#2943). The sweep is ninety-six runs a day that
read a few pages each. What it gives up: a re-run more than `SWEEP_WINDOW_DAYS`
after its run was created, which the list endpoint, filtering on creation
alone, cannot be asked for cheaply; and a green re-run that someone re-runs
again and that fails, since the sweep lists successes and reads a run's latest
attempt, so that run is not seen until an attempt after the red goes green,
and then every failed attempt behind it is a row.

Which issues it has written is kept between runs, by number. The issue list
(`GET /issues?labels=ci:flaky`) is not current after a write: on 2026-12-02 it
did not show the tracker its own earlier issues for about 95 minutes, nor the
runs recorded on an issue closed that hour, and six sweeps in a row each opened
a new issue for the same two runs (gke-labs/kube-agents#7972). A read of one
issue by number was current at once in every measurement; no form of the list
was. So `--index-file` (or `FLAKY_CHECK_INDEX_FILE`) names a JSON file holding
the numbers of the tracker's issues, which the workflow carries from one run
to the next in the Actions cache. When a workflow's issues are listed, its
indexed issues are read by number, once per run, and laid over the list. The
file is rewritten after every issue write and at the end of the run: what was
loaded, what this run wrote, and the tracker's issues the lists showed, so a
healthy list rebuilds a lost index. An open issue stays in it; a closed one
leaves `SWEEP_WINDOW_DAYS` plus a day after its close, when no run the sweep
can still list was recorded on it; one that is gone or transferred leaves at
once. Without the file, or with one that cannot be read, a run trusts the list
as before. A run that finds no file asks the Actions cache whether an entry
exists for its branch: if one does, the restore failed, and the run leaves the
index unsaved so that its thinner file does not become the newest entry in
place of the one the next run can still restore. What the index does not cover is beside `INDEX_CLOSED_KEEP_DAYS`
and `MAX_INDEX_ISSUES` below, and in the workflow's comment on concurrency.

Setup: none. It writes to this repository with the workflow's own `GITHUB_TOKEN`
and creates the `ci:flaky` label the first time it needs it.

Run:  python3 scripts/notify_flaky_check.py --sweep --dry-run
      python3 scripts/notify_flaky_check.py --run-id 123456789 --attempt 2 --dry-run
Test: cd scripts && python3 -m unittest test_notify_flaky_check
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from github_api import (
    API_ROOT,
    CONNECTION_ERRORS,
    REQUEST_ATTEMPTS,
    REQUEST_RETRY_SECONDS,
    SERVER_ERROR_FLOOR,
    TOO_MANY_REQUESTS,
    TRANSPORT_ERRORS,
    GitHubAPI as BaseGitHubAPI,
    _rate_limited,
    _retry_delay,
    is_refusal,
    log,
)

# What a first attempt has to have concluded for its re-run's green to mean
# anything. `cancelled` is a person or a concurrency group stopping the run, not
# the run failing, and `startup_failure` is a workflow file that will not parse,
# which a re-run cannot fix -- neither is a flake.
FAILING_CONCLUSIONS = frozenset({"failure", "timed_out"})
SUCCESS = "success"

# A job that hits its `timeout-minutes` is reported as `cancelled` by the
# jobs API while the run around it concludes `failure`, and a matrix leg
# stopped because a sibling failed reads `cancelled` too. So when no job of a
# failed attempt carries a failing conclusion, every job that did not pass
# or skip stands in, and the step that was running when it stopped names it.
JOB_FALLBACK_EXCLUDED = frozenset({SUCCESS, "skipped", None})
STEP_FAILING_CONCLUSIONS = FAILING_CONCLUSIONS | frozenset({"cancelled"})

ISSUE_OPEN = "open"
ISSUE_CLOSED = "closed"
# The fields of an issue the write overlay reads: what identifies it, which
# listing it belongs in, and the text that carries its workflow's marker.
ISSUE_NUMBER_FIELD = "number"
ISSUE_STATE_FIELD = "state"
ISSUE_BODY_FIELD = "body"
# What GitHub answers for an issue that was deleted. The overlay reads issues
# by number and has nothing to lay over for one of these.
ISSUE_GONE_STATUSES = (404, 410)
ISSUE_CLOSED_AT_FIELD = "closed_at"
ISSUE_LABELS_FIELD = "labels"
ISSUE_LABEL_NAME_FIELD = "name"
# The key the issue endpoints put on a pull request and on nothing else.
ISSUE_PULL_REQUEST_FIELD = "pull_request"
ISSUE_UPDATED_AT_FIELD = "updated_at"
UNKNOWN_LOGIN = "unknown"

# Lines in a job log that name what failed, each with one capture group holding
# the identifier. Read in order; the first family that matches anything wins,
# so a suite that prints both a pytest and a unittest style line does not get
# counted twice.
TEST_ID_PATTERNS = (
    # unittest: `FAIL: test_x (module.Class.test_x)` / `ERROR: test_x (...)`,
    # with a subTest's label and parameters after it: `... [alpha]`,
    # `... (conclusion='cancelled')`, `... [lbl] (k=1)`. Neither is part of
    # the id; one test with forty subTests is one test.
    re.compile(r"^(?:FAIL|ERROR): (\S+ \([\w.]+\))(?: \[.*\])?(?: \(.*\))?$"),
    # go test: `--- FAIL: TestX (0.01s)`, indented for subtests
    re.compile(r"^\s*--- FAIL: (\S+)"),
    # pytest: `FAILED tests/test_x.py::test_y - AssertionError`, and
    # `ERROR tests/test_x.py::test_y - ...` for a fixture that failed to set
    # up, which is the shape a flaky fixture takes.
    # The id runs to the end of its `[...]` parameter part when it has one,
    # so a parameter id holding a space, or ` - `, stays whole; the lazy
    # bracket match stops at the first `]` that ` - ` or the line end
    # follows, which is the id's own `]` rather than one in the message.
    # The path and name segments exclude `:`, so each `::` is consumed
    # where it stands and a long crafted line costs linear time, not the
    # quadratic retry a `\S+::` prefix would pay at every `::`.
    re.compile(r"^(?:FAILED|ERROR) ([^\s\[:]+(?:::[^\s\[:]+)+(?:\[.*?\])?)(?: - .*)?$"),
)

# Every line of a downloaded job log starts with an ISO timestamp, and the
# first line of the file also carries a UTF-8 byte order mark.
LOG_LINE_PREFIX = re.compile(r"^﻿?\d{4}-\d{2}-\d{2}T[\d:.]+Z ")

# How a test id maps to the container the issue is keyed on. Each pattern's
# first group is the container; an id no pattern matches is its own container.
CONTAINER_PATTERNS = (
    # unittest class and module fixtures name the container itself:
    # `setUpClass (pkg.module.Class)` -> `pkg.module.Class`. Before the
    # generic pattern, which would strip `Class` as though it were a method.
    re.compile(r"^(?:setUpClass|tearDownClass|setUpModule|tearDownModule) \(([\w.]+)\)$"),
    # unittest `test_x (pkg.module.Class.test_x)` -> `pkg.module.Class`
    re.compile(r"^\S+ \(([\w.]+)\.\w+\)$"),
    # pytest `path/test_x.py::Class::test_y` -> `path/test_x.py`. Before the
    # Go pattern, whose `/` would otherwise cut the path at its first segment.
    re.compile(r"^([^:\s]+)::"),
    # go `TestX/sub/case` -> `TestX`
    re.compile(r"^([^/\s]+)/"),
)

# How many identifiers one fingerprint keeps, how many ids one occurrence
# keeps, how many occurrences one issue keeps, and how long an id may be. A
# run whose whole suite failed names hundreds of ids, and past a handful the
# extra ones add nothing to the key. Together the four caps keep the body
# under GitHub's issue-body limit -- `test_a_body_at_every_cap_fits_github`
# renders the worst case and checks -- because an update over the limit is
# refused and every later occurrence of the fingerprint lost with it. Ids
# come out of a log the pull request's own code wrote, so besides being
# bounded they have the markdown and comment delimiters that could break out
# of a code span or the hidden lines neutralised (`_plain`).
GITHUB_ISSUE_BODY_LIMIT = 65536
MAX_OCCURRENCE_IDS = 8
MAX_OCCURRENCES = 20
MAX_ID_LENGTH = 160

# How many containers one failed attempt may key on before the failure is
# treated as the job's rather than the tests': an attempt that failed sixty
# classes is a broken environment, and sixty issues for it would be noise
# that hides the flakes. Past this the attempt keys on job and step names.
MAX_CONTAINERS_PER_ATTEMPT = 5

# Control characters in log text: stripped, because JSON escapes each one to
# six characters whatever `ensure_ascii` says, and none belongs in a test id.
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_REPO = "gke-labs/kube-agents"
USER_AGENT = "kube-agents-notify-flaky-check"

# The cap applies to what is stored and shown, not to what the container is
# derived from: a fifth of this repository's unittest ids are longer than
# MAX_ID_LENGTH, and a class name read off a truncated id is the truncated
# id. In memory an id is bounded only against a pathological log line.
MAX_RAW_ID_LENGTH = 4096

# How undecodable bytes in a job log are handled.
DECODE_ERRORS = "replace"
COMMENT_CLOSE = "-->"
COMMENT_CLOSE_NEUTRAL = "-- >"
# HTML5 parsers also close a comment at `--!>`.
COMMENT_CLOSE_BANG = "--!>"
COMMENT_CLOSE_BANG_NEUTRAL = "--! >"

# A matrix leg's job name carries its parameters: `validate (macos-14)`.
# The fallback fingerprint drops them, so the same flake on two legs of one
# matrix is one issue, the way two legs failing the same test already are.
MATRIX_SUFFIX = re.compile(r"\s*\(.*\)$")

# Non-matrix upstream jobs that feed an `if: always()` join job in a watched
# workflow, keyed by the join job's name. Matrix legs sharing the join's base
# name are matched automatically through `MATRIX_SUFFIX`; upstream jobs with
# their own names are listed here so their failures suppress the join's gate
# step rather than opening a second issue. `WatchListTest` in
# `test_notify_flaky_check.py` verifies this table against `WATCHED_WORKFLOWS`.
JOIN_INPUTS = {
    "Run Python Unit Tests": frozenset({"Run Bench Harness Tests"}),
}

# The attempt number a re-run produces; anything below it has no earlier
# attempt to compare against.
FIRST_RERUN_ATTEMPT = 2
PULL_STATE_ALL = "all"
# What the commit-to-pulls lookup answers for a commit GitHub cannot place.
NOT_FOUND_STATUSES = (404, 422)

# Hex characters of the fingerprint digest kept in the issue marker.
FINGERPRINT_DIGEST_LENGTH = 12

# Page size for the list endpoints. Job listings and the pull-request lookup
# read one page: a run with more than a hundred jobs, or a branch with a
# hundred pull requests, is not a state worth writing pagination for. Issue
# listings read every page, because the closed list only grows and the link
# back to an old recurrence depends on it.
PAGE_SIZE = 100


# A job log is read through a redirect to blob storage, and the redirect target
# is pre-signed: following it with the GitHub token attached is refused with
# 401, so the two steps are separate requests and the redirect is recognised
# by its status.
REDIRECT_STATUS_MIN = 300
REDIRECT_STATUS_MAX = 399
LOG_ENCODING = "utf-8"

# Rendering: the abbreviated commit in a table cell, the date part of an ISO
# timestamp, and the occurrence count a --dry-run shows for the comment it
# would post if an issue were already open (the smallest count that comment
# can carry).
SHORT_SHA_LENGTH = 7
DATE_LENGTH = len("2026-09-09")
DRY_RUN_COMMENT_COUNT = 2

GITHUB_WEB_ROOT = "https://github.com"
ACCEPT_JSON = "application/vnd.github+json"

LABEL = "ci:flaky"
LABEL_COLOR = "fbca04"
LABEL_DESCRIPTION = "A check failed and passed when re-run on the same commit"

MARKER_PREFIX = "<!-- flaky-check "
OCCURRENCE_PREFIX = "<!-- flaky-occurrence "
OCCURRENCE_SUFFIX = " -->"
# One more hidden line: every (run, failed attempt, green attempt) key the
# issue has ever held, whichever rows the table still shows. The rows stop at
# MAX_OCCURRENCES, and the sweep revisits every run in its window on every
# pass, so a key that left the rows and nothing else would be read in full,
# added back and announced again four times an hour until it left the window.
# Keys are a few bytes each; a thousand of them is a fraction of the body
# limit and more re-runs than any flake has produced.
SEEN_PREFIX = "<!-- flaky-seen "
SEEN_KEY_SEPARATOR = ","
SEEN_FIELD_SEPARATOR = ":"
# run id, failed attempt, green attempt: what `seen_key` writes, and the only
# shape `seen_in` admits, so a hand-edited line cannot raise inside the sweep.
SEEN_KEY_FIELDS = 3
MAX_SEEN_KEYS = 1000

# The workflow id inside an issue's marker line: which workflow's listing an
# indexed issue belongs to, so a run reads only the indexed issues of the
# workflows it lists.
MARKER_WORKFLOW = re.compile(re.escape(MARKER_PREFIX) + r"workflow=(\d+) ")

WORKFLOW_FILE = ".github/workflows/flaky-check-notify.yml"

# The workflows `--sweep` reads, by the `name:` each declares. What may go on
# the list: a check whose result should not depend on the attempt, which is
# every check that reads the tree and nothing else. Left off on purpose:
# `Validate PR Title`, which a title edit legitimately turns green without a
# commit, and `UX Evidence`, which a body edit does; `Security Scanning`, whose advisory database moves between attempts,
# so a green re-run there is the database changing rather than the check
# flaking; `Image Vulnerability Scan`, a report on registries and the
# vulnerability data of the day that gates nothing and shows a failure of
# those in its summary; and the `pull_request_target` automations (`Risk Classification`,
# `Hold Unresolved Threads`, `Merge Gate`, `Auto Enqueue`), which are not checks
# on the tree at all; and `Scale Lane`, a measurement lane that downloads a
# control plane and seeds a cluster, gates nothing, and reports a red of its
# own fixture through its job and artifact rather than as a flake.
# `test_integration_contracts.py` holds every pull-request check to this list
# or to its exclusion list, and
# `test_notify_flaky_check.py` checks that every name here is a workflow's.
# A rename silently drops one; the sweep goes red on a name it cannot find.
WATCHED_WORKFLOWS = (
    "A2A Module Tests",
    "Actionlint",
    "Bench Harness Tests on the self-hosted pool",
    "Bus nats-server Version Tests",
    "Bus nats-server Version Tests on the self-hosted pool",
    "Chart Release Size Encoder Tests",
    "CodeQL",
    "CodeQL on the self-hosted pool",
    "Conformance",
    "Core-agent Harness Isolation Canary",
    "Docker Build",
    "Docs Build",
    "Documentation Checks",
    "Documentation Freshness Check",
    "GHES Proxy Tests",
    "Go Tests on the self-hosted pool",
    "Installer Cross-OS Validation Matrix",
    "Installer tests on bash 3.2",
    "License Check",
    "LiteLLM TLS Check",
    "Mock Fleet Nightly",
    "Mock Fleet Tests",
    "Operator Tests",
    "Prettier Check",
    "Python Unit Tests",
    "Replay Proxy Tests",
    "Step 0 on bash 3.2",
    "Validate Repo Structure",
    "k8s-api-proxy Tests",
    "kube-proxy Tests",
)

# How far back in run creation the sweep lists. A re-run keeps its run's
# `created_at`, and the list endpoint filters on nothing else. Of the sixteen
# flakes recorded by 2026-10-13 the latest green came twenty hours after its
# run was created, the median under one; three days is that with room. The
# window is listed a day at a time, because the endpoint returns at most
# `RUNS_LIST_CAP` runs for one query and the busiest workflow's three days
# were already past half of that.
SWEEP_WINDOW_DAYS = 3
SLICE_DAYS = 1
# The list endpoint returns at most this many runs however many match.
RUNS_LIST_CAP = 1000
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# The index of the tracker's issues that survives between runs (the module
# docstring says why). The file is one JSON object:
#
#     {"version": 1,
#      "issues": {"7861": {"workflow": 283093120, "state": "open", "closed_at": null}}}
#
# keyed on the issue number, with what pruning and the per-workflow read need
# and nothing a run could not rebuild from the issue itself. It holds no time
# of writing, so a run that changes nothing leaves the bytes alone and the
# workflow saves no new cache entry for it.
INDEX_FILE_ENV = "FLAKY_CHECK_INDEX_FILE"
INDEX_VERSION = 1
INDEX_VERSION_FIELD = "version"
INDEX_ISSUES_FIELD = "issues"
INDEX_WORKFLOW_FIELD = "workflow"
INDEX_STATE_FIELD = "state"
INDEX_CLOSED_AT_FIELD = "closed_at"
INDEX_ENCODING = "utf-8"
INDEX_TEMP_SUFFIX = ".tmp"
# The most of the file a run reads, and the most digits an issue number in it
# may have. At MAX_INDEX_ISSUES entries the file is about ten kilobytes; a
# larger one, or a longer number, is not something this script wrote, and
# parsing either could cost the run (Python refuses to convert a digit string
# past a few thousand characters).
INDEX_MAX_BYTES = 1 << 20
INDEX_MAX_NUMBER_DIGITS = 18
# How a run that found no index file tells a first run from a failed restore:
# the key prefix the workflow saves the index under, and the run's own ref,
# which is the cache scope its saves go to. The cache list endpoint takes
# both -- `key` matches as a prefix -- and answers with a count, so one entry
# a page is all the question needs.
INDEX_CACHE_PREFIX_ENV = "FLAKY_CHECK_INDEX_CACHE_PREFIX"
REF_ENV = "GITHUB_REF"
CACHE_LIST_PATH = "/repos/{repo}/actions/caches"
CACHE_KEY_PARAMETER = "key"
CACHE_REF_PARAMETER = "ref"
CACHE_PAGE_SIZE_PARAMETER = "per_page"
CACHE_QUESTION_PAGE_SIZE = 1
CACHE_COUNT_FIELD = "total_count"
# How long a closed issue stays indexed after its close. The tracker adds
# rows to open issues only, so every run recorded on a closed issue was
# created before the close, and the sweep lists runs created in the last
# SWEEP_WINDOW_DAYS: past that long after the close no run it lists can be on
# the issue. The extra day is margin for clocks and for a sweep that started
# before the close was stamped. After that the issue is found through the
# list alone, as every closed issue was before the index: what that can cost
# is the link back from a recurrence opened while the closed list is stale,
# and a second issue for a run older than the window that someone dispatches
# by id while it is.
INDEX_CLOSED_MARGIN_DAYS = 1
INDEX_CLOSED_KEEP_DAYS = SWEEP_WINDOW_DAYS + INDEX_CLOSED_MARGIN_DAYS
# The most issues the index keeps. Each indexed issue of a workflow costs one
# read by number in every run that lists that workflow's issues. What that
# is spent from: GitHub's REST rate-limit page gives `GITHUB_TOKEN` 1,000
# requests an hour per repository, and 15,000 for resources that belong to a
# GitHub Enterprise Cloud account, which this repository's organisation is
# (its plan reads `enterprise`). Measured on 2026-12-03, a dry-run sweep of
# this repository cost 235 requests with no index and 268 with an index of
# 33 issues, so four sweeps an hour are about 940 and 1,070; an index at the
# bound with every workflow listed adds at most 400 an hour to the first
# figure. That fits the 15,000 with room and would not fit the 1,000, so a
# repository on the lower limit needs a smaller bound or a longer interval.
# On 2026-12-03 three `ci:flaky` issues were open and 152 closed in all. Past the
# bound the closed issues go first, the longest closed first, then the open
# ones with the lowest numbers; an issue dropped this way is found through
# the list, and comes back into the index when the list shows it and there
# is room.
MAX_INDEX_ISSUES = 100

# `warn` writes a runner annotation as well as a log line when this is set:
# the sweep's "left to the next one" outcomes are worth a yellow mark on the
# job without a red.
WARNING_PREFIX = "::warning::"
ANNOTATE_ENV = "FLAKY_CHECK_ANNOTATE"


# --------------------------------------------------------------------------- #
# Deciding whether the pair of attempts is a flake
# --------------------------------------------------------------------------- #


def warn(message):
    """A log line that, when the workflow asks, also annotates the job. Stdout,
    where the runner reads workflow commands."""
    if os.environ.get(ANNOTATE_ENV):
        print(f"{WARNING_PREFIX}{message}", flush=True)
    log(message)


def _utcnow():
    return datetime.now(timezone.utc)


def failed_before(current, earlier):
    """The attempts in `earlier` that failed on `current`'s commit, oldest first.

    A cancelled attempt is skipped, not a stop: attempt 1 red, 2 cancelled, 3
    green is still a same-commit flake. The commit check cannot fail for a
    re-run, which is by definition the same commit, but the whole argument
    rests on it, so it is checked rather than assumed.
    """
    return sorted(
        (
            attempt
            for attempt in earlier
            if attempt is not None
            and attempt.get("conclusion") in FAILING_CONCLUSIONS
            and attempt.get("head_sha") == current.get("head_sha")
        ),
        key=lambda attempt: attempt["run_attempt"],
    )


def decide(current, failed_attempts):
    """Why `current` is not a flake, or None when it is one.

    `failed_attempts` is what `failed_before` returned for the attempts ahead
    of it. The reason string is for the log; the sweep's success filter has already
    filtered most of these, and reading them back off the API is what makes a
    hand-run on the wrong run id harmless.
    """
    if current.get("run_attempt", 1) < FIRST_RERUN_ATTEMPT:
        return "first attempt; nothing to compare against"
    if current.get("conclusion") != SUCCESS:
        return f"attempt {current['run_attempt']} concluded {current.get('conclusion')}, not success"
    if not failed_attempts:
        return "no earlier attempt failed on this commit"
    return None


# --------------------------------------------------------------------------- #
# Fingerprinting what failed
# --------------------------------------------------------------------------- #


def strip_log_prefix(line):
    return LOG_LINE_PREFIX.sub("", line, count=1)


def _neutral(text):
    """Log-derived text with the delimiters that would close a code span or a
    hidden comment replaced. The log was written by the pull request's own
    code, so nothing in it is trusted to render as markdown."""
    # The double quote and the backslash are replaced as well: the hidden
    # occurrence lines are JSON, where each would escape to two characters
    # and the body-size arithmetic would be off by up to a factor of two.
    return (
        CONTROL_CHARS.sub(" ", text[:MAX_RAW_ID_LENGTH])
        .replace("`", "'")
        .replace('"', "'")
        .replace("\\", "/")
        .replace(COMMENT_CLOSE_BANG, COMMENT_CLOSE_BANG_NEUTRAL)
        .replace(COMMENT_CLOSE, COMMENT_CLOSE_NEUTRAL)
    )


def _plain(text):
    """`_neutral`, bounded: the form that is stored in and shown on an issue."""
    return _neutral(text)[:MAX_ID_LENGTH]


def extract_test_ids(log_text):
    """The identifiers of the tests a job log says failed, sorted, or []."""
    lines = [strip_log_prefix(line).rstrip() for line in log_text.splitlines()]
    for pattern in TEST_ID_PATTERNS:
        found = {_neutral(match.group(1)) for line in lines for match in [pattern.match(line)] if match}
        if found:
            return sorted(found)
    return []


def container(test_id):
    """The class, top-level test or file a test id belongs to, or the id."""
    for pattern in CONTAINER_PATTERNS:
        match = pattern.match(test_id)
        if match:
            return match.group(1)
    return test_id


def failed_steps(job):
    return [step["name"] for step in job.get("steps") or [] if step.get("conclusion") in STEP_FAILING_CONCLUSIONS]


def all_test_ids(failed_jobs):
    """Every test id the failing jobs' logs name, pooled and sorted."""
    return sorted({test_id for job in failed_jobs for test_id in job["test_ids"]})


def job_keys(job):
    """The job/step keys one failing job files under when its log names no
    test: one per failed step, or the job itself when no step is marked."""
    name = MATRIX_SUFFIX.sub("", job["name"])
    steps = failed_steps(job)
    return [f"{name} / {step}" for step in steps] or [name]


def keys(failed_jobs):
    """What one failed attempt files under, as key -> the test ids behind it.
    Each key is one issue.

    `failed_jobs` is one attempt's failing jobs, dicts with `name`, `steps` and
    `test_ids`. A job whose log names tests files under their containers --
    pooled across jobs, so two legs of a matrix failing the same test are one
    flake, and two attempts failing different tests of one class are one flake
    too. A job whose log names none files under its job and step, in the same
    attempt as the others: a leg that died downloading is not the same flake as
    the leg that failed a test. One exception: a job with no matrix suffix that
    names no test drops out when a matrix leg of the same name failed, or when
    an upstream job listed for it in `JOIN_INPUTS` failed. That is a join over
    its inputs, such as `Run Python Unit Tests` over its `(shard k/n)` shards
    and `Run Bench Harness Tests`, failing because an input did; its log names
    no test, and filing it would open an issue per failed join step on every
    upstream failure. A failure of the join's own, such as a coverage download,
    beside a failed input drops out with it: the tracker cannot tell it from
    the join steps that fail because an input did. A join that fails alone
    still files under its steps, and so does a matrix leg that names no test
    beside one that does. When one attempt names more containers than
    MAX_CONTAINERS_PER_ATTEMPT the failure is the jobs', not the tests', and
    every job files under its name with the ids it named -- except the join,
    which drops out beside its failed inputs on this side of the cap as on the
    other: sixty classes red in a shard or upstream job fail the join for the
    same reason one class does.
    """

    with_ids = [job for job in failed_jobs if job["test_ids"]]
    without = [job for job in failed_jobs if not job["test_ids"]]
    ids = all_test_ids(with_ids)
    containers = sorted({container(test_id) for test_id in ids})
    found = {}
    failed_legs = {MATRIX_SUFFIX.sub("", job["name"]) for job in failed_jobs if MATRIX_SUFFIX.search(job["name"])}
    failed_names = {MATRIX_SUFFIX.sub("", job["name"]) for job in failed_jobs}
    # Before the cap is read, not under one side of it: past the cap every
    # job files by name, and the join would be one of them.
    joins = [
        job
        for job in without
        if not MATRIX_SUFFIX.search(job["name"])
        and (
            job["name"] in failed_legs
            or bool(JOIN_INPUTS.get(job["name"], frozenset()) & (failed_names - {job["name"]}))
        )
    ]
    if len(containers) > MAX_CONTAINERS_PER_ATTEMPT:
        without = failed_jobs
    else:
        for key in containers:
            found[key] = [test_id for test_id in ids if container(test_id) == key]
    for job in without:
        if any(job is join for join in joins):
            continue
        for key in job_keys(job):
            found[key] = sorted(set(found.get(key, [])) | set(job["test_ids"]))
    return found


def signature(failed_jobs):
    """The keys of `keys`, sorted."""
    return sorted(keys(failed_jobs))


def digest(workflow_id, lines):
    material = f"{workflow_id}\n" + "\n".join(lines)
    return hashlib.sha256(material.encode()).hexdigest()[:FINGERPRINT_DIGEST_LENGTH]


def issue_marker(workflow_id, fingerprint):
    """The hidden line that ties an issue to one distinct failure of one
    workflow. Matching on this rather than on the title means a renamed issue
    is still found."""
    return f"{MARKER_PREFIX}workflow={workflow_id} fingerprint={fingerprint}{OCCURRENCE_SUFFIX}"


def workflow_marker(workflow_id):
    return f"{MARKER_PREFIX}workflow={workflow_id} "


# --------------------------------------------------------------------------- #
# Occurrences
# --------------------------------------------------------------------------- #


def occurrence(current, previous, pull_request, test_ids=()):
    """One flake, as the row the issue keeps for it.

    `pull_request` is the number the commit belongs to, or None on a push.
    `test_ids` are what this attempt's logs named, kept per occurrence so the
    issue can list every test the flake has surfaced through.
    `triggering_actor` on the green attempt is whoever clicked re-run, which
    on a re-run is a person -- unlike `actor`, which is who opened the pull
    request or, on `main`, the merge queue's bot. A re-run made by `/retest`
    (`rerun_failed_checks.py`) carries the Actions bot here; the comment on
    the pull request names the person.
    """
    return {
        "failed": [_plain(test_id) for test_id in list(test_ids)[:MAX_OCCURRENCE_IDS]],
        "run_id": current["id"],
        "run_number": current["run_number"],
        "failed_attempt": previous["run_attempt"],
        "passed_attempt": current["run_attempt"],
        "sha": current["head_sha"],
        "date": (previous.get("run_started_at") or previous.get("created_at") or "")[:DATE_LENGTH],
        "pull_request": pull_request,
        # A fork names its own branch, so it is log-grade text and is bounded
        # here, before it reaches the hidden occurrence line as well as the
        # table.
        "branch": _plain(current.get("head_branch") or ""),
        "rerun_by": (current.get("triggering_actor") or {}).get("login") or UNKNOWN_LOGIN,
    }


def occurrence_key(record):
    return (record["run_id"], record["failed_attempt"])


def seen_key(record):
    """The compact key the hidden `flaky-seen` line keeps for one record."""
    return (record["run_id"], record["failed_attempt"], record.get("passed_attempt"))


def seen_in(body):
    """Every key the issue's hidden `flaky-seen` line holds, oldest first."""
    for line in (body or "").splitlines():
        line = line.strip()
        if line.startswith(SEEN_PREFIX) and line.endswith(OCCURRENCE_SUFFIX):
            raw = line[len(SEEN_PREFIX) : -len(OCCURRENCE_SUFFIX)]
            found = []
            for item in filter(None, raw.split(SEEN_KEY_SEPARATOR)):
                fields = item.split(SEEN_FIELD_SEPARATOR)
                if len(fields) != SEEN_KEY_FIELDS:
                    continue
                try:
                    found.append(tuple(int(field) for field in fields))
                except ValueError:
                    continue
            return found
    return []


def occurrences_in(body):
    """The occurrences an issue body already records, oldest first.

    Only an object carrying the two fields the merge keys on counts; a hand
    edit can leave anything else, and the sweep must not raise on it.
    """
    found = []
    for line in (body or "").splitlines():
        line = line.strip()
        if line.startswith(OCCURRENCE_PREFIX) and line.endswith(OCCURRENCE_SUFFIX):
            raw = line[len(OCCURRENCE_PREFIX) : -len(OCCURRENCE_SUFFIX)]
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and "run_id" in record and "failed_attempt" in record:
                found.append(record)
    return found


def merge_occurrences(existing, new_records, seen=()):
    """`existing` plus whichever of `new_records` are not already there.

    Returns the merged list, oldest first and trimmed to the most recent
    MAX_OCCURRENCES, and the records that were in fact new. Identity is the
    run and its failed attempt, so the same event handled twice is one row.
    `seen` is the issue's hidden key line: a record whose row the trim took
    is still known, and is not a new row.
    """
    keys = {occurrence_key(record) for record in existing}
    keys.update((key[0], key[1]) for key in seen)
    added = []
    for record in new_records:
        if occurrence_key(record) not in keys:
            keys.add(occurrence_key(record))
            added.append(record)
    return (list(existing) + added)[-MAX_OCCURRENCES:], added


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _attempt_url(repo, record, attempt):
    return f"{GITHUB_WEB_ROOT}/{repo}/actions/runs/{record['run_id']}/attempts/{attempt}"


def _commit_link(repo, sha):
    return f"[`{sha[:SHORT_SHA_LENGTH]}`]({GITHUB_WEB_ROOT}/{repo}/commit/{sha})"


def failed_across(records):
    """Every test id any occurrence named, sorted; the issue's "what failed"."""
    return sorted({test_id for record in records for test_id in record.get("failed") or []})


def _where(record):
    """The pull request, bare so GitHub autolinks it, or the branch."""
    if record.get("pull_request"):
        return f"#{record['pull_request']}"
    return f"`{_cell(record['branch'])}`" if record.get("branch") else ""


def _cell(text):
    return str(text).replace("|", "\\|")


def render_title(workflow_name, lines):
    first = _plain(lines[0]) if lines else "unknown failure"
    return f"🎲 flaky check: {workflow_name}: {first}"


def render_body(repo, workflow_name, lines, records, marker, previously=None, seen=()):
    """The issue body, rebuilt from scratch on every update."""
    count = len(records)
    plural = "" if count == 1 else "s"
    out = [
        f"🎲 **`{workflow_name}`** failed and then passed on a re-run of the same commit, {count} time{plural}.",
        "",
        "The tree did not change between the two attempts, so the code was not the cause. "
        "Each row is one failed-then-passed pair; the run link opens the failed attempt.",
        "",
        "**What failed**",
        "",
    ]
    # The key lines (classes, files, or job/step names) and, when the logs
    # named tests, every test any occurrence surfaced through.
    tests = failed_across(records)
    out += [f"- `{_cell(_plain(line))}`" for line in lines] or ["- (no test id or step name could be read from the logs)"]
    if tests and tests != lines:
        out += ["", "Tests named across the occurrences:", ""]
        out += [f"- `{_cell(_plain(test_id))}`" for test_id in tests[:MAX_OCCURRENCE_IDS]]
        if len(tests) > MAX_OCCURRENCE_IDS:
            out.append(f"- (+{len(tests) - MAX_OCCURRENCE_IDS} more)")
    out += [
        "",
        "| date | run | commit | where | re-run by |",
        "| --- | --- | --- | --- | --- |",
    ]
    for record in records:
        out.append(
            f"| {record['date']} "
            f"| [{record['run_number']} attempt {record['failed_attempt']} → {record['passed_attempt']}]"
            f"({_attempt_url(repo, record, record['failed_attempt'])}) "
            f"| {_commit_link(repo, record['sha'])} "
            f"| {_where(record)} "
            f"| {_cell(record['rerun_by'])} |"
        )
    out.append("")
    if count >= MAX_OCCURRENCES:
        out += [f"The table keeps at most the {MAX_OCCURRENCES} most recent occurrences; any earlier ones are not shown.", ""]
    if previously:
        out += [f"Previously tracked in #{previously['number']}, which was closed; this is a recurrence.", ""]
    out += [
        f"Opened and updated automatically by "
        f"[`flaky-check-notify.yml`]({GITHUB_WEB_ROOT}/{repo}/blob/main/{WORKFLOW_FILE}) "
        f"whenever a re-run of `{workflow_name}` passes where an earlier attempt on the same commit failed. "
        "It never closes an issue: a flake is fixed by a change, not by a green run. "
        "Close it when the cause is fixed; a recurrence after that opens a new issue that links back here. "
        f"Keep the `{LABEL}` label on it: the label is how the next occurrence finds this issue.",
        "",
        marker,
    ]
    # ensure_ascii=False: GitHub's limit counts characters, and an escaped
    # non-ASCII character is six of them.
    out += [
        f"{OCCURRENCE_PREFIX}{json.dumps(record, sort_keys=True, ensure_ascii=False)}{OCCURRENCE_SUFFIX}"
        for record in records
    ]
    # Every key ever held, the rows' included, newest last, bounded on its own.
    keys = list(dict.fromkeys(list(seen) + [seen_key(record) for record in records]))[-MAX_SEEN_KEYS:]
    out += [
        SEEN_PREFIX
        + SEEN_KEY_SEPARATOR.join(SEEN_FIELD_SEPARATOR.join(str(field) for field in key) for key in keys)
        + OCCURRENCE_SUFFIX
    ]
    return "\n".join(out)


def render_comment(repo, added, count):
    """What to add when an existing issue gains occurrences. An issue body
    edit notifies nobody, so without this a subscriber never learns the flake
    is still live. `added` is one run's worth of new rows -- one per failed
    attempt -- so it shares a pull request and a re-runner."""
    first = added[0]
    where = _where(first)
    where = f" on {where}" if where else ""
    attempts = " and ".join(
        f"[run {record['run_number']} attempt {record['failed_attempt']}]({_attempt_url(repo, record, record['failed_attempt'])})"
        for record in added
    )
    return f"Flaked again: {attempts}{where}, re-run by {_cell(first['rerun_by'])}.\n\n{count} occurrences."


# --------------------------------------------------------------------------- #
# The index of the tracker's issues that survives between runs
# --------------------------------------------------------------------------- #


def _parse_time(text):
    """An API timestamp as a datetime, or None for anything else."""
    try:
        return datetime.strptime(text, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def marker_workflow(body):
    """The workflow id in an issue body's marker, or None when it has none."""
    match = MARKER_WORKFLOW.search(body or "")
    return int(match.group(1)) if match else None


def has_label(issue):
    """Whether an issue read by number carries the `ci:flaky` label, which is
    what the list filters on: an issue someone took the label off is no more
    the tracker's by number than by list."""
    labels = issue.get(ISSUE_LABELS_FIELD) or []
    return LABEL in [label.get(ISSUE_LABEL_NAME_FIELD) if isinstance(label, dict) else label for label in labels]


def index_entry(issue, previous, now):
    """What the index keeps for one issue, from a copy of the issue.

    `previous` is the entry it replaces, if any. A closed issue always carries
    the time of its close on GitHub; a copy that does not keeps the time the
    index already had, or takes `now`, so the entry still leaves on schedule.
    """
    closed_at = None
    state = ISSUE_OPEN
    if issue.get(ISSUE_STATE_FIELD) == ISSUE_CLOSED:
        state = ISSUE_CLOSED
        closed_at = issue.get(ISSUE_CLOSED_AT_FIELD)
        if _parse_time(closed_at) is None:
            closed_at = (previous or {}).get(INDEX_CLOSED_AT_FIELD)
        if _parse_time(closed_at) is None:
            closed_at = now.strftime(TIMESTAMP_FORMAT)
    return {
        INDEX_WORKFLOW_FIELD: marker_workflow(issue.get(ISSUE_BODY_FIELD)),
        INDEX_STATE_FIELD: state,
        INDEX_CLOSED_AT_FIELD: closed_at,
    }


def load_index(path):
    """The index file as (number -> entry, whether a file was there). Never
    raises: a file that is missing, empty, too large or not an index is an
    empty index, and one log line says which. Whatever else a file can do to
    the parser is caught here too: a run that died on its index would leave
    the file as it was, restore it again, and die on every later run."""
    if not path:
        return {}, False
    try:
        return _read_index(path)
    except Exception as error:  # noqa: BLE001 -- see the docstring
        log(f"index: {path} could not be loaded ({type(error).__name__}: {error}); this run trusts the issue list alone")
        return {}, True


def _read_index(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read(INDEX_MAX_BYTES + 1)
    except FileNotFoundError:
        log(f"index: {path} does not exist; this run trusts the issue list alone")
        return {}, False
    except OSError as error:
        log(f"index: {path} cannot be read ({error}); this run trusts the issue list alone")
        return {}, True
    if len(data) > INDEX_MAX_BYTES:
        log(f"index: {path} is larger than {INDEX_MAX_BYTES} bytes; this run trusts the issue list alone")
        return {}, True
    try:
        raw = data.decode(INDEX_ENCODING)
    except UnicodeDecodeError as error:
        log(f"index: {path} cannot be read ({error}); this run trusts the issue list alone")
        return {}, True
    if not raw.strip():
        log(f"index: {path} is empty; this run trusts the issue list alone")
        return {}, True
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError) as error:
        # RecursionError: nesting deeper than the parser's stack.
        log(f"index: {path} is not JSON ({type(error).__name__}: {error}); this run trusts the issue list alone")
        return {}, True
    issues = document.get(INDEX_ISSUES_FIELD) if isinstance(document, dict) else None
    if not isinstance(issues, dict) or document.get(INDEX_VERSION_FIELD) != INDEX_VERSION:
        log(f"index: {path} is not a version {INDEX_VERSION} index; this run trusts the issue list alone")
        return {}, True
    entries = {}
    for key, value in issues.items():
        # A hand edit can leave anything; an entry is a positive issue number
        # of a believable length and an object, and each field falls back to
        # the value that costs a read rather than a miss.
        if not (
            isinstance(key, str)
            and len(key) <= INDEX_MAX_NUMBER_DIGITS
            and key.isascii()
            and key.isdigit()
            and int(key)
            and isinstance(value, dict)
        ):
            continue
        workflow = value.get(INDEX_WORKFLOW_FIELD)
        closed = value.get(INDEX_STATE_FIELD) == ISSUE_CLOSED
        closed_at = value.get(INDEX_CLOSED_AT_FIELD)
        entries[int(key)] = {
            INDEX_WORKFLOW_FIELD: workflow if isinstance(workflow, int) and not isinstance(workflow, bool) else None,
            INDEX_STATE_FIELD: ISSUE_CLOSED if closed else ISSUE_OPEN,
            INDEX_CLOSED_AT_FIELD: closed_at if closed and isinstance(closed_at, str) else None,
        }
    log(f"index: {len(entries)} issue(s) from {path}")
    return entries, True


def prune_index(entries, now):
    """The entries worth keeping: every open issue, and a closed one until
    INDEX_CLOSED_KEEP_DAYS after its close, MAX_INDEX_ISSUES at most."""
    kept = {}
    for number, entry in entries.items():
        if entry[INDEX_STATE_FIELD] == ISSUE_CLOSED:
            closed_at = _parse_time(entry[INDEX_CLOSED_AT_FIELD])
            if closed_at is None:
                # A close with no readable time is kept as though just closed.
                entry = dict(entry, **{INDEX_CLOSED_AT_FIELD: now.strftime(TIMESTAMP_FORMAT)})
            elif now - closed_at >= timedelta(days=INDEX_CLOSED_KEEP_DAYS):
                continue
        kept[number] = entry
    if len(kept) > MAX_INDEX_ISSUES:
        # First to go first: closed, longest closed first; then open, oldest first.
        order = sorted(
            kept,
            key=lambda number: (
                kept[number][INDEX_STATE_FIELD] != ISSUE_CLOSED,
                kept[number][INDEX_CLOSED_AT_FIELD] or "",
                number,
            ),
        )
        kept = {number: kept[number] for number in order[-MAX_INDEX_ISSUES:]}
    return kept


def render_index(entries):
    """The index file's text: the same entries give the same bytes."""
    document = {
        INDEX_VERSION_FIELD: INDEX_VERSION,
        INDEX_ISSUES_FIELD: {str(number): entries[number] for number in sorted(entries)},
    }
    return json.dumps(document, indent=1) + "\n"


def write_index(path, entries):
    """Write the index file, whole or not at all. Never raises: the index is
    an aid, and a run that cannot keep it has still recorded its flakes.

    The text goes to a temporary file beside the target and is renamed over
    it, so a run killed mid-write leaves the earlier file. An unchanged index
    is not rewritten, and an index with no issue does not create the file: a
    file is what the workflow saves, and an empty one carries nothing a miss
    does not.
    """
    text = render_index(entries)
    try:
        try:
            with open(path, encoding=INDEX_ENCODING) as handle:
                if handle.read() == text:
                    return
        except FileNotFoundError:
            if not entries:
                return
        except UnicodeDecodeError:
            pass
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=directory, suffix=INDEX_TEMP_SUFFIX)
        try:
            with os.fdopen(descriptor, "w", encoding=INDEX_ENCODING) as handle:
                handle.write(text)
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
    except OSError as error:
        log(f"index: {path} could not be written ({error}); the next run trusts the issue list for this run's issues")


# --------------------------------------------------------------------------- #
# GitHub API
# --------------------------------------------------------------------------- #


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface a 3xx as the HTTPError it is rather than following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubAPI(BaseGitHubAPI):
    def __init__(
        self,
        repo,
        token,
        root=API_ROOT,
        user_agent=USER_AGENT,
        opener=urllib.request.urlopen,
        sleep=time.sleep,
        redirect_opener=None,
    ):
        super().__init__(repo=repo, token=token, root=root, user_agent=user_agent, opener=opener, sleep=sleep)
        self.redirect_opener = redirect_opener or urllib.request.build_opener(_NoRedirect).open
        # Every issue this process created or updated: its number, and the
        # body the write left, which says whose workflow it is. The issue list is not read-after-write consistent: on 2026-11-25 one
        # sweep opened #7236, listed again seven seconds later for the next
        # run of the same fingerprint, did not find it, and opened #7237.
        # `issues_for_workflow` reads this workflow's again by number and lays
        # the answer over the list, so a later run in the same process sees the
        # issue and the body its own earlier write left.
        self.written = {}
        # The same overlay for issues an earlier process wrote (`use_index`):
        # `index` is the file's entries by number, `index_unread` the loaded
        # numbers not yet read by number in this run, and `indexed` the copy
        # each read returned. An indexed issue is read once per run, when its
        # workflow's issues are first listed, and that copy is reused by every
        # later listing; once this process writes the issue it moves to
        # `written` and is read again each time, as above.
        self.index_path = None
        self.index_writable = False
        self.index = {}
        self.index_unread = set()
        self.indexed = {}

    def use_index(self, path, writable, cache_prefix=None, ref=None):
        """Load the index file at `path`. `writable` is False under --dry-run,
        which reads the index and leaves the file alone.

        `cache_prefix` and `ref` are the key prefix and the branch the
        workflow saves the index under. With a prefix, a run that finds no
        file asks the cache whether an entry exists there (`_restore_failed`). One that does was not
        restored -- the cache service refused the download, or the workflow's
        segment timeout cut it short -- and a file saved by this run would be
        the newest entry, restored by every later run in place of the fuller
        one. So this run keeps no file: the workflow has nothing to save, and
        the next run restores the entry that is still there.
        """
        self.index_path = path
        entries, found = load_index(path)
        self.index_writable = bool(path) and writable
        if self.index_writable and not found and cache_prefix and self._restore_failed(cache_prefix, ref):
            self.index_writable = False
        self.index = prune_index(entries, _utcnow())
        self.index_unread = set(self.index)

    def _restore_failed(self, cache_prefix, ref):
        """Whether the cache holds, or may hold, an index entry this run
        should have been given.

        Only a count of zero is a first run. Whatever leaves the question
        unanswered counts as yes, and the run saves nothing: no ref to ask
        about (a runner always sets one), a failure that may pass, an answer
        that is not a count. The next run asks again, and what this one risks
        is its own issues' numbers, not the entry. The one exception is a
        question GitHub refuses: a token that may not ask would otherwise
        mean no index is ever saved, which is the larger loss, so that run
        saves as a first run would and the warning says so.
        """
        if not ref:
            warn(f"index: ${REF_ENV} is not set, so the cache cannot be asked about; this run does not save its index")
            return True
        query = urllib.parse.urlencode(
            {
                CACHE_KEY_PARAMETER: cache_prefix,
                CACHE_REF_PARAMETER: ref,
                CACHE_PAGE_SIZE_PARAMETER: CACHE_QUESTION_PAGE_SIZE,
            }
        )
        try:
            answer = self.get(f"{CACHE_LIST_PATH.format(repo=self.repo)}?{query}")
        except TRANSPORT_ERRORS as error:
            if is_refusal(error):
                warn(
                    f"index: GitHub refused the cache list ({error}), so a failed restore cannot be told from a first run; "
                    "this run saves its index as a first run would"
                )
                return False
            warn(f"index: the cache list could not be read ({type(error).__name__}: {error}); this run does not save its index")
            return True
        count = answer.get(CACHE_COUNT_FIELD) if isinstance(answer, dict) else None
        if not isinstance(count, int) or isinstance(count, bool):
            warn("index: the cache list answered without a count; this run does not save its index")
            return True
        if count:
            warn(
                f"index: the cache holds an entry under {cache_prefix} for {ref} and none was restored; "
                "this run trusts the issue list alone and does not save its index, so the next run restores that entry"
            )
            return True
        return False

    def save_index(self):
        """Write the index: what was loaded and is still worth keeping, what
        this run wrote, and the tracker's issues the lists showed."""
        if self.index_writable:
            self.index = prune_index(self.index, _utcnow())
            self.index_unread &= set(self.index)
            write_index(self.index_path, self.index)

    def _note(self, issue):
        """Keep the index entry of one of the tracker's issues current."""
        number = issue[ISSUE_NUMBER_FIELD]
        self.index[number] = index_entry(issue, self.index.get(number), _utcnow())

    def _read_indexed(self, workflow_id):
        """Read by number, once per run, the indexed issues of one workflow
        (and any whose workflow the file does not say).

        An issue that is gone, that answers under another number (a transfer),
        or that no longer carries a marker or the label is not the tracker's
        any more and leaves the index. A read that fails raises like a failed listing, and
        the number stays unread for the next listing or the next run: going
        on without it is how a second issue gets opened.
        """
        for number in sorted(self.index_unread, reverse=True):
            if self.index[number][INDEX_WORKFLOW_FIELD] not in (workflow_id, None):
                continue
            issue = self.get(f"/repos/{self.repo}/issues/{number}", tolerate=ISSUE_GONE_STATUSES)
            self.index_unread.discard(number)
            if (
                not issue
                or issue.get(ISSUE_NUMBER_FIELD) != number
                or ISSUE_PULL_REQUEST_FIELD in issue
                or not has_label(issue)
                or marker_workflow(issue.get(ISSUE_BODY_FIELD)) is None
            ):
                log(f"index: #{number} is gone, moved, or without its marker or label; dropping it")
                del self.index[number]
                continue
            self.indexed[number] = issue
            self._note(issue)

    def _current(self, listed, reread):
        """The copy to use for an issue the list returned: the one just read
        again by number if this process wrote it, else whichever of the listed
        copy and this run's indexed read GitHub changed last."""
        number = listed.get(ISSUE_NUMBER_FIELD)
        if number in reread:
            return reread[number]
        held = self.indexed.get(number)
        if held is None:
            return listed
        if (listed.get(ISSUE_UPDATED_AT_FIELD) or "") > (held.get(ISSUE_UPDATED_AT_FIELD) or ""):
            self.indexed[number] = listed
            return listed
        return held

    def run(self, run_id):
        return self.get(f"/repos/{self.repo}/actions/runs/{run_id}")

    def successful_runs_between(self, workflow_id, start, end):
        """Successful runs of one workflow created from `start` to `end`
        inclusive, newest first, every page. Each run carries its latest
        attempt's fields, so `run_attempt` on one of these is the attempt that
        went green.

        `created` is the only time filter the endpoint has, and a re-run does
        not move it, which is why the caller's window is days wide. The
        endpoint lists at most `RUNS_LIST_CAP` runs however many match, so the
        caller asks a day at a time; a day that holds more is read to the cap
        and the log says so.
        """
        found = []
        page = 1
        while True:
            query = urllib.parse.urlencode(
                {"status": SUCCESS, "created": f"{start}..{end}", "per_page": PAGE_SIZE, "page": page}
            )
            batch = self.get(f"/repos/{self.repo}/actions/workflows/{workflow_id}/runs?{query}")
            runs = batch["workflow_runs"]
            found.extend(runs)
            if len(runs) < PAGE_SIZE:
                return found
            if len(found) >= RUNS_LIST_CAP:
                # Exactly the cap was read whole; only a larger count lost runs.
                if (batch.get("total_count") or 0) > RUNS_LIST_CAP:
                    warn(
                        f"workflow {workflow_id}: {batch.get('total_count')} successful runs from {start} to {end}, "
                        f"more than the {RUNS_LIST_CAP} the endpoint lists; the oldest are not swept"
                    )
                return found
            page += 1

    def attempt(self, run_id, number):
        """The run as of one attempt. 404 for an attempt that does not exist."""
        return self.get(f"/repos/{self.repo}/actions/runs/{run_id}/attempts/{number}", tolerate=(404,))

    def attempt_jobs(self, run_id, number):
        query = urllib.parse.urlencode({"per_page": PAGE_SIZE})
        return self.get(f"/repos/{self.repo}/actions/runs/{run_id}/attempts/{number}/jobs?{query}")["jobs"]

    def job_log(self, job_id):
        """The plain-text log of one job, or "" when it cannot be read.

        GitHub answers with a 302 to a pre-signed blob URL. The token must not
        travel with the second request -- the blob store refuses it -- so the
        redirect is taken by hand: one authenticated request that is not
        followed, then one anonymous request to wherever it pointed. A log
        that is gone (expired, or the job never produced one) is not a reason
        to fail; the fingerprint falls back to the job and step names.
        """
        request = urllib.request.Request(
            f"{self.root}/repos/{self.repo}/actions/jobs/{job_id}/logs",
            headers={
                "Accept": ACCEPT_JSON,
                "Authorization": f"Bearer {self.token}",
                "User-Agent": self.user_agent,
            },
        )
        # The first hop cannot go through the base client's `request`, whose
        # opener follows the redirect with the token attached, so it carries
        # its own copy of the base client's retry: a transient 5xx here would
        # otherwise swap a class-keyed fingerprint for a job/step one and open
        # a second issue for a known flake.
        location = None
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                with self.redirect_opener(request) as response:
                    # No redirect: the body is the log.
                    return response.read().decode(LOG_ENCODING, DECODE_ERRORS)
            except urllib.error.HTTPError as error:
                if REDIRECT_STATUS_MIN <= error.code <= REDIRECT_STATUS_MAX:
                    location = (getattr(error, "headers", None) or {}).get("Location")
                    break
                retryable = error.code >= SERVER_ERROR_FLOOR or error.code == TOO_MANY_REQUESTS or _rate_limited(error)
                if not retryable or attempt == REQUEST_ATTEMPTS:
                    log(f"job {job_id} log: {error.code}; fingerprint falls back to job and step names")
                    return ""
                delay = _retry_delay(error)
            except CONNECTION_ERRORS as error:
                if attempt == REQUEST_ATTEMPTS:
                    reason = getattr(error, "reason", None) or error
                    log(f"job {job_id} log: {reason}; fingerprint falls back to job and step names")
                    return ""
                delay = REQUEST_RETRY_SECONDS
            self.sleep(delay)
        if not location:
            log(f"job {job_id} log: redirect without a location; fingerprint falls back to job and step names")
            return ""
        # The second hop gets the same retry as the first, for the same
        # reason: one 503 from the blob store would otherwise swap the
        # fingerprint. Pre-signed URLs outlive three short retries.
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                with self.opener(urllib.request.Request(location, headers={"User-Agent": self.user_agent})) as response:
                    return response.read().decode(LOG_ENCODING, DECODE_ERRORS)
            except urllib.error.HTTPError as error:
                if error.code < SERVER_ERROR_FLOOR or attempt == REQUEST_ATTEMPTS:
                    log(f"job {job_id} log redirect: {error.code}; fingerprint falls back to job and step names")
                    return ""
            except CONNECTION_ERRORS as error:
                if attempt == REQUEST_ATTEMPTS:
                    reason = getattr(error, "reason", None) or error
                    log(f"job {job_id} log redirect: {reason}; fingerprint falls back to job and step names")
                    return ""
            self.sleep(REQUEST_RETRY_SECONDS)
        return ""

    def pull_requests_for(self, run):
        """Numbers of the pull requests whose head is this run's commit.

        Neither of the obvious sources works for a fork pull request, which is
        every pull request here: the run's own `pull_requests` list is empty,
        and `GET /commits/{sha}/pulls` returns nothing for the head of an
        *open* fork pull request (it lists #1289 once merged, and nothing for
        #1331 while open). Listing pulls by `head=<fork owner>:<branch>` does
        resolve them, and both halves are on the run. The commit lookup stays
        as the fallback for a run with no head repository recorded.

        The pull request whose head is this commit comes first. When none is
        -- the author pushed again between the failed attempt and now -- the
        open pull request on that branch is still the one the commit was
        tested for, so it is returned rather than nothing.
        """
        sha = run["head_sha"]
        owner = ((run.get("head_repository") or {}).get("owner") or {}).get("login")
        branch = run.get("head_branch")
        # The number is a decoration on the row; the run's log evidence is
        # what cannot be recovered later. A lookup that fails past the base
        # client's retries costs the number, not the record.
        try:
            if owner and branch:
                query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": PULL_STATE_ALL, "per_page": PAGE_SIZE})
                pulls = self.get(f"/repos/{self.repo}/pulls?{query}") or []
            else:
                pulls = self.get(f"/repos/{self.repo}/commits/{sha}/pulls", tolerate=NOT_FOUND_STATUSES) or []
        except TRANSPORT_ERRORS as error:
            log(f"pull request lookup for {sha[:SHORT_SHA_LENGTH]}: {error}; the row shows the branch instead")
            return []
        at_head = [pull["number"] for pull in pulls if (pull.get("head") or {}).get("sha") == sha]
        moved_on = [pull["number"] for pull in pulls if pull.get("state") == ISSUE_OPEN and (pull.get("head") or {}).get("sha") != sha]
        return at_head + moved_on

    def issues_for_workflow(self, workflow_id, state):
        """`ci:flaky` issues carrying this workflow's marker, newest first.

        The list endpoint returns pull requests too, so anything carrying a
        `pull_request` key is dropped. The list can trail a write, by seconds
        or by more than an hour (2026-11-25 in `__init__`'s comment, 2026-12-02
        in the module docstring), and a
        stale copy would open a second issue or rebuild a body without the
        row just added. So every issue this process wrote for this workflow
        is read again by number, and that copy stands in for the listed one
        or is added where the list does not hold it yet. The read is GitHub's
        current copy, not this process's memory: a row another writer added,
        or a person closing the issue, shows in it. An answer under another
        number is a transferred issue, which the read follows to its new
        repository; it is left out, like one that is gone.

        The issues earlier processes wrote come from the index the same way,
        at one read each per run, not per listing (`_read_indexed`). Such a
        copy can be minutes old by a later listing, so where the list also
        returns the issue the copy GitHub updated last is the one used. Where
        the list does not return it, the held copy is used as it was read: a
        list that trails and an issue a person closed since the read look the
        same from here. So a run can add a row to an issue that was closed
        after this run read it, where a fresh read would have opened a
        recurrence; the next run reads the close. Every issue returned is
        noted in the index, which is how the index starts and how it recovers
        what a lost or older file did not hold.
        """
        # Every page: the closed list is the one the link back to an old
        # recurrence depends on, and it only grows.
        query = urllib.parse.urlencode({"labels": LABEL, "state": state})
        listed = self.get_all(f"/repos/{self.repo}/issues?{query}", per_page=PAGE_SIZE)
        prefix = workflow_marker(workflow_id)
        self._read_indexed(workflow_id)
        reread = {}
        for number in sorted(self.written, reverse=True):
            if prefix not in self.written[number]:
                continue
            issue = self.get(f"/repos/{self.repo}/issues/{number}", tolerate=ISSUE_GONE_STATUSES)
            if issue and issue.get(ISSUE_NUMBER_FIELD) == number:
                reread[number] = issue
            else:
                self.index.pop(number, None)
        listed_numbers = {issue.get(ISSUE_NUMBER_FIELD) for issue in listed}
        by_number = {**self.indexed, **reread}
        issues = [by_number[number] for number in sorted(by_number, reverse=True) if number not in listed_numbers]
        issues += [self._current(issue, reread) for issue in listed]
        found = [
            issue
            for issue in issues
            if issue.get(ISSUE_STATE_FIELD, state) == state
            and ISSUE_PULL_REQUEST_FIELD not in issue
            and prefix in (issue.get(ISSUE_BODY_FIELD) or "")
        ]
        for issue in found:
            if isinstance(issue.get(ISSUE_NUMBER_FIELD), int):
                self._note(issue)
        return found

    def ensure_label(self):
        """422 is what GitHub returns for a label that already exists."""
        self.request(
            "POST",
            f"/repos/{self.repo}/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
            tolerate=(422,),
        )

    def _remember(self, issue):
        """Note a written issue for `issues_for_workflow` to read again, and
        put it in the index file at once: a run that dies after this write
        has still told the next run the issue's number."""
        if isinstance(issue, dict) and ISSUE_NUMBER_FIELD in issue:
            number = issue[ISSUE_NUMBER_FIELD]
            self.written[number] = issue.get(ISSUE_BODY_FIELD) or ""
            self.indexed.pop(number, None)
            self.index_unread.discard(number)
            self._note(issue)
            self.save_index()
        return issue

    def create_issue(self, title, body):
        return self._remember(
            self.request("POST", f"/repos/{self.repo}/issues", {"title": title, "body": body, "labels": [LABEL]})
        )

    def update_issue(self, number, **fields):
        return self._remember(self.request("PATCH", f"/repos/{self.repo}/issues/{number}", fields))

    def comment(self, number, body):
        return self.request("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body})


# --------------------------------------------------------------------------- #
# Reconciling the issue with the new occurrence
# --------------------------------------------------------------------------- #


def _timed_out_join_inputs(listed, failing):
    """Upstream jobs of a failing join that concluded outside `JOB_FALLBACK_EXCLUDED`
    (such as `cancelled` on `timeout-minutes`).

    When an upstream job times out, GitHub reports it as `cancelled` while an
    `if: always()` join over it concludes `failure`. That leaves `failing`
    non-empty, so the attempt-wide fallback does not run and the timed-out
    upstream job would otherwise disappear behind the join's gate step.
    Matrix legs are recovered only when no leg of that matrix is already in
    `failing`, so a sibling cancelled by `fail-fast` is not pulled in.
    """
    failing_ids = {job["id"] for job in failing}
    failing_legs = {MATRIX_SUFFIX.sub("", job["name"]) for job in failing if MATRIX_SUFFIX.search(job["name"])}
    join_names = {job["name"] for job in failing if not MATRIX_SUFFIX.search(job["name"])}
    upstream_names = set()
    for join_name in join_names:
        upstream_names.update(JOIN_INPUTS.get(join_name, frozenset()))
    extra = []
    for job in listed:
        if job["id"] in failing_ids or job.get("conclusion") in JOB_FALLBACK_EXCLUDED:
            continue
        base_name = MATRIX_SUFFIX.sub("", job["name"])
        is_matrix_leg = bool(MATRIX_SUFFIX.search(job["name"]))
        is_cancelled_leg = is_matrix_leg and base_name in join_names and base_name not in failing_legs
        is_cancelled_input = base_name in upstream_names and (not is_matrix_leg or base_name not in failing_legs)
        if is_cancelled_leg or is_cancelled_input:
            extra.append(job)
    return extra


def failed_jobs_with_ids(api, run_id, attempt_number):
    """The failing jobs of one attempt, each with the test ids its log names.

    The attempt is known to have failed, so when no job says so in as many
    words -- a job stopped by its timeout reads `cancelled` -- whichever jobs
    did not pass or skip are the failing ones. When a join job concludes
    `failure` because an upstream job timed out (`cancelled`), that upstream
    job is recovered too so it files and suppresses the join.
    """
    listed = api.attempt_jobs(run_id, attempt_number)
    failing = [job for job in listed if job.get("conclusion") in FAILING_CONCLUSIONS]
    if not failing:
        failing = [job for job in listed if job.get("conclusion") not in JOB_FALLBACK_EXCLUDED]
    else:
        failing.extend(_timed_out_join_inputs(listed, failing))
    jobs = []
    for job in failing:
        jobs.append(
            {
                "name": job["name"],
                "steps": job.get("steps") or [],
                "test_ids": extract_test_ids(api.job_log(job["id"])),
            }
        )
    return jobs


def workflow_listings(api, workflow_id):
    """The open and closed `ci:flaky` issues carrying this workflow's marker."""
    return api.issues_for_workflow(workflow_id, ISSUE_OPEN), api.issues_for_workflow(workflow_id, ISSUE_CLOSED)


def recorded_greens(listings):
    """Every (run id, green attempt) an occurrence on these issues names,
    open or closed, from the occurrence rows and from the hidden key line
    that outlives them.

    The sweep's cheap test for "already handled": a green attempt on any of
    its workflow's issues was read in full once, and `reconcile` would find
    every row again. Keyed on the attempt as well as the run so that a run
    re-run a second time -- red again, then green on a later attempt -- is
    read again for its new failure. A run recorded under one key and refused
    under another reads as handled too; the event path had the same gap, and
    the refusal is a red run both ways. What completes it is a dispatch with
    that run's id: `record` reconciles every key of the run, and `reconcile`
    dedupes per issue, so the written key adds nothing and the refused one is
    written.
    """
    found = set()
    for issues in listings:
        for issue in issues:
            body = issue.get("body")
            for record in occurrences_in(body):
                if "run_id" in record:
                    found.add((record["run_id"], record.get("passed_attempt")))
            # The rows stop at MAX_OCCURRENCES; the key line does not.
            found.update((key[0], key[-1]) for key in seen_in(body) if len(key) > 1)
    return found


def reconcile(api, repo, workflow_id, workflow_name, lines, records, listings=None):
    """Bring the issue for this fingerprint into line with the new occurrences.

    `records` is one run's worth: a row per failed attempt behind one green.
    `listings` is the (open, closed) issue lists for this workflow when the
    caller has them already -- a run with several keys lists once and passes
    them in -- else they are fetched here.

    Returns a human-readable account of what it did, for the log.
    """
    fingerprint = digest(workflow_id, lines)
    marker = issue_marker(workflow_id, fingerprint)
    open_issues, closed = listings or workflow_listings(api, workflow_id)
    current = next((issue for issue in open_issues if marker in (issue.get("body") or "")), None)
    # The closed list is read on every path, not only when opening: the body
    # is rebuilt from scratch on each update and nothing else remembers the
    # link back.
    previously = next((issue for issue in closed if marker in (issue.get("body") or "")), None)

    if current is None:
        merged, _ = merge_occurrences([], records)
        body = render_body(repo, workflow_name, lines, merged, marker, previously)
        api.ensure_label()
        created = api.create_issue(render_title(workflow_name, lines), body)
        return f"opened #{created['number']}" + (f" (recurrence of #{previously['number']})" if previously else "")

    existing = occurrences_in(current.get("body"))
    # The key line plus the rows: a body written before the line existed, or
    # hand-edited without it, still knows every row it shows, and the rows
    # this write trims must leave their keys behind.
    seen = list(dict.fromkeys(seen_in(current.get("body")) + [seen_key(record) for record in existing]))
    merged, added = merge_occurrences(existing, records, seen)
    if not added:
        return f"#{current['number']} already records run {records[0]['run_id']}"
    # Body only. The title was written when the issue opened, and whoever
    # renamed it since knows more about the cause than this script does.
    body = render_body(repo, workflow_name, lines, merged, marker, previously, seen)
    api.update_issue(current["number"], body=body)
    api.comment(current["number"], render_comment(repo, added, len(merged)))
    return f"updated #{current['number']} ({len(merged)} occurrences)"


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--run-id", type=int, help="one workflow run whose latest attempt completed")
    what.add_argument(
        "--sweep",
        action="store_true",
        help=f"record every green re-run of a watched workflow created in the last {SWEEP_WINDOW_DAYS} days",
    )
    parser.add_argument(
        "--attempt",
        type=int,
        default=None,
        help="the attempt to read as the green one (default: the run's latest)",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO),
        help="owner/name (default: $GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--index-file",
        default=os.environ.get(INDEX_FILE_ENV) or None,
        help=f"JSON file of the tracker's issue numbers, kept between runs (default: ${INDEX_FILE_ENV}; none: trust the issue list)",
    )
    parser.add_argument(
        "--index-cache-prefix",
        default=os.environ.get(INDEX_CACHE_PREFIX_ENV) or None,
        help=(
            "Actions cache key prefix the index file is saved under; with it, a run that finds no file "
            f"saves none when the cache holds an entry it was not given (default: ${INDEX_CACHE_PREFIX_ENV})"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="print the issue instead of writing it or the index file")
    return parser.parse_args(argv)


def record(api, repo, run_id, attempt, dry_run):
    """Decide whether one run's latest attempt is a flake and write it down.

    `attempt` pins the attempt to read as the green one; None reads the run's
    latest. The workflow's issues are listed here, just before the first
    write, never handed in: two runs recorded in one sweep must each see the
    other's writes, which the client reads again by number because the list
    can trail them, as it reads the indexed issues of earlier processes. Returns the exit status: 1 when a write was refused, so
    the run shows it.
    """
    current = api.attempt(run_id, attempt) if attempt else api.run(run_id)
    if current is None:
        log(f"run {run_id} attempt {attempt} does not exist")
        return 0
    if current["name"] not in WATCHED_WORKFLOWS:
        # The sweep only reads watched workflows; a run id typed into the
        # dispatch can name any. `WATCHED_WORKFLOWS` says why the others are
        # not watched, and a flake filed for one of them would be wrong.
        log(f"run {run_id} belongs to {current['name']}, which is not watched; nothing to record")
        return 0
    earlier = [api.attempt(run_id, number) for number in range(1, current.get("run_attempt", 1))]
    failed_attempts = failed_before(current, earlier)

    reason = decide(current, failed_attempts)
    if reason:
        log(f"run {run_id}: {reason}; nothing to record")
        return 0

    workflow_id = current["workflow_id"]
    workflow_name = current["name"]
    pulls = api.pull_requests_for(current)
    pull_request = pulls[0] if pulls else None

    # One issue per key, and each failed attempt keyed on its own evidence: an
    # attempt whose log names tests joins those classes' issues, one whose log
    # names none joins its job-and-step issue, and no attempt is attached to
    # an issue it did not fail in. Keys are gathered in attempt order so the
    # rows come out oldest first.
    by_key = {}
    for failed in failed_attempts:
        jobs = failed_jobs_with_ids(api, run_id, failed["run_attempt"])
        for key, ids in (keys(jobs) or {None: []}).items():
            by_key.setdefault(key, []).append(occurrence(current, failed, pull_request, ids))

    # Each key's issue is written on its own: one refused update must not
    # leave the other keys of this run unrecorded, since nothing comes back
    # for them. The run still fails at the end so the refusal is visible.
    failures = 0
    listings = None if dry_run else workflow_listings(api, workflow_id)
    for key, records in by_key.items():
        lines = [key] if key is not None else []
        if dry_run:
            marker = issue_marker(workflow_id, digest(workflow_id, lines))
            log(f"--dry-run: flake in {workflow_name}, fingerprint {marker}")
            log(f"\n# {render_title(workflow_name, lines)}\n\n{render_body(repo, workflow_name, lines, records, marker)}")
            log(f"\n--- comment, if an issue is open ---\n{render_comment(repo, records, DRY_RUN_COMMENT_COUNT)}")
            continue
        try:
            log(reconcile(api, repo, workflow_id, workflow_name, lines, records, listings))
        except TRANSPORT_ERRORS as error:
            failures += 1
            log(f"key {key!r}: {error}; not recorded")
    return 1 if failures else 0


def sweep(api, repo, dry_run):
    """Record every green re-run of a watched workflow inside the window.

    Returns the exit status. A watched name no workflow carries is a rename,
    which silently stops it being swept, so the sweep goes red to say so
    after sweeping the rest. A read that failed past the client's retries is
    left to the next sweep with a warning, not a red: an API incident would
    otherwise red the schedule four times an hour. A request GitHub refused
    is ours to fix, and reds.

    The workflow list keeps an entry for a file that no longer exists, so a
    renamed file leaves two workflows carrying one name. Both are listed:
    the ghost's runs are frozen, so inside the window it costs one request
    and finds nothing.
    """
    now = _utcnow()
    slices = [
        (
            (now - timedelta(days=day + SLICE_DAYS)).strftime(TIMESTAMP_FORMAT),
            (now - timedelta(days=day)).strftime(TIMESTAMP_FORMAT),
        )
        for day in range(0, SWEEP_WINDOW_DAYS, SLICE_DAYS)
    ]
    # Only the client's own failures are classified and survived: a refusal
    # reds, anything transient waits for the next sweep. A defect in this
    # script on some run's shape raises out and reds the run instead, where
    # a warning four times an hour on a green job would hide it.
    try:
        workflows = api.workflows()
    except TRANSPORT_ERRORS as error:
        if is_refusal(error):
            log(f"GitHub refused the workflow list ({error}); that is a fault in this repository")
            return 1
        warn(f"The workflow list could not be read ({type(error).__name__}: {error}); leaving this sweep to the next one")
        return 0
    carriers = {}
    for workflow in workflows:
        if workflow["name"] in WATCHED_WORKFLOWS:
            carriers.setdefault(workflow["name"], []).append(workflow)

    missing = []
    failed = []
    broken = []
    refused_writes = 0
    for name in WATCHED_WORKFLOWS:
        if not carriers.get(name):
            missing.append(name)
            continue
        for workflow in carriers[name]:
            try:
                # The slices meet at a second a run can sit on, so a run can
                # list twice; `seen` keeps it to one read.
                seen = set()
                candidates = []
                for start, end in slices:
                    for run in api.successful_runs_between(workflow["id"], start, end):
                        if run.get("run_attempt", 1) >= FIRST_RERUN_ATTEMPT and run["id"] not in seen:
                            seen.add(run["id"])
                            candidates.append(run)
                if not candidates:
                    continue
                # Newest first is how the endpoint lists; the rows should land
                # in the order the runs happened.
                candidates.sort(key=lambda run: run["id"])
                # Issues are listed only for a workflow with a candidate: every
                # sweep sees the same re-runs for the whole window, and the
                # bodies say which it has already read in full. The listing is
                # not handed on to `record`, which lists again before it
                # writes: two candidates sharing a fingerprint would otherwise
                # both see the state before either wrote, and open two issues
                # for one container. The list can trail a write, so the client
                # reads again by number what this process wrote, and once per
                # run what the index says earlier ones did
                # (`issues_for_workflow`).
                known = recorded_greens(workflow_listings(api, workflow["id"]))
                for run in candidates:
                    if (run["id"], run["run_attempt"]) in known:
                        log(f"{name}: run {run['id']} attempt {run['run_attempt']} is already on an issue; skipping")
                        continue
                    log(f"{name}: run {run['id']} went green on attempt {run['run_attempt']}; reading it")
                    refused_writes += record(api, repo, run["id"], run["run_attempt"], dry_run)
            except TRANSPORT_ERRORS as error:
                log(f"{name}: {type(error).__name__}: {error}")
                (broken if is_refusal(error) else failed).append(name)

    if missing:
        log(f"No workflow is named {', '.join(missing)}: renamed or removed, so nothing sweeps it")
    if failed:
        warn(f"Sweeping {', '.join(failed)} failed; the rest were swept, and the next sweep retries")
    if broken:
        log(f"GitHub refused a request while sweeping {', '.join(broken)}; that is a fault in this repository")
    return 1 if missing or broken or refused_writes else 0


def run(api, args):
    if args.sweep:
        return sweep(api, args.repo, args.dry_run)
    return record(api, args.repo, args.run_id, args.attempt, args.dry_run)


def main(argv=None):
    args = parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        log("GITHUB_TOKEN (or GH_TOKEN) is not set")
        return 1

    api = GitHubAPI(args.repo, token)
    if not args.index_file:
        return run(api, args)
    api.use_index(
        args.index_file,
        writable=not args.dry_run,
        cache_prefix=args.index_cache_prefix,
        ref=os.environ.get(REF_ENV),
    )
    # The file is also written after each issue write; this is the write that
    # carries what the lists showed and drops what the run found gone, and it
    # runs when the sweep raises too.
    try:
        return run(api, args)
    finally:
        api.save_index()


if __name__ == "__main__":
    sys.exit(main())
