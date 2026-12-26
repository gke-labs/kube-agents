#!/usr/bin/env python3
"""The Prow periodics that keep the pool in shape, read for the CI health bot.

The pull sweep and the seeded-fleet reconciles run on the build cluster and
report nowhere but TestGrid. This module reads each one's latest finished build
from the bucket it logs to, gs://kube-agents-periodic-logs for the pool jobs and
the nightlies' bucket for the validated-capabilities jobs and the replay lane, each entry's `logs_root`
(`latest-build.txt`, then `finished.json`, then the report the job wrote and any
extra report the entry names, on every finished build) and turns a failed or overdue run into
a note health.py carries and post_health.py posts once, with the job's history
link and the report's detail: for the reconcile the projects it refused or
could not finish, for the sweep the projects whose sweep failed and what the run
left for the next one. A passed build's report becomes the one-line summary the
recovery message carries (`periodics_runs`).

    fetch --out-dir DIR      one <job>.json per watched periodic that has a
                             finished build; a job that has never run writes
                             nothing, and nothing here fails the tick.

Which jobs are watched is WATCHED below; adding a periodic is one entry.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

try:
    from . import collect
except ImportError:  # run as a script: python3 scripts/eval_dashboard/periodics.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import collect

# Where Prow's pod utilities publish a periodic's builds, and Deck's history
# page for one (the link every message carries).
# The bucket these jobs log to, not the Prow archive: they run under their
# own identities, which cannot write gs://kube-agents-prow.
LOGS_ROOT = "gs://kube-agents-periodic-logs/logs"
# Where the eval lanes that share the nightlies' decoration log: the
# validated-capabilities jobs and the replay lane write there, beside the nightlies,
# not to the periodic-logs bucket the other watched jobs use.
EVAL_NIGHTLY_LOGS_ROOT = collect.NIGHTLY_LOGS_ROOT
# Deck's job-history page for a logs root: the gs:// prefix becomes a path
# under this host, so a job logged in another bucket links to its own page.
JOB_HISTORY_HOST = "https://oss.gprow.dev/job-history/gs/"
GS_SCHEME = "gs://"
JOB_HISTORY_ROOT = f"{JOB_HISTORY_HOST}{LOGS_ROOT[len(GS_SCHEME):]}"
POINTER = "latest-build.txt"
FINISHED = "finished.json"
ARTIFACTS_DIR = "artifacts"
# What Prow writes beside a build's finished.json: the pod it ran in (its node
# and events) and its log. Read for a failed build only, for the note's cause.
PODINFO = "podinfo.json"
BUILD_LOG = "build-log.txt"
# How much of a failed build's log is read, from the end: the last few lines
# of any job here fit, and the whole log of a long reconcile does not.
BUILD_LOG_TAIL_BYTES = 4096
# The last log line is quoted in a Chat message; longer is cut with an ellipsis.
LAST_LINE_MAX_CHARS = 200
LAST_LINE_ELLIPSIS = "…"
# podinfo.json as Prow's sidecar writes it: the pod and its events. Only an
# event Kubernetes itself classed as a Warning (NodeNotReady, Evicted,
# OOMKilling) says how a build died; Normal ones are the pod's life. Prow's
# list is not time-ordered, so the last Warning is taken wherever it sits.
PODINFO_KEY_POD = "pod"
PODINFO_KEY_SPEC = "spec"
PODINFO_KEY_NODE_NAME = "nodeName"
PODINFO_KEY_EVENTS = "events"
EVENT_KEY_REASON = "reason"
EVENT_KEY_TYPE = "type"
EVENT_TYPE_WARNING = "Warning"
# The log tail is read as bytes and decoded leniently: a range cut inside a
# multibyte character must cost one character, not the line (as
# scripts/pool_pressure.py reads its head).
BUILD_LOG_ENCODING = "utf-8"
BUILD_LOG_DECODE_ERRORS = "replace"
# What makes a log line the cause rather than the script's own stdout summary
# (which the report already carries): a line that starts like an error
# (`ERROR:`, `fatal:`, `KeyError:`, `urllib.error.HTTPError:`) or ends like
# one (`: not found`, `denied`, `Killed`, `timed out`). Anchored, not a
# substring: a sweep line naming a branch such as `agent/fix-imagepull-error`
# is not an error. A traceback's header is not a shape: the exception line
# under it is the cause, and a tail cut above it falls to the last-line rule.
# The last such line is quoted; with none, the last line only when the build
# wrote no report, which is a script that died before its summary.
ERROR_LINE_RE = re.compile(
    r"^(?:ERROR|FATAL|[\w.]*(?:Error|Exception))\b|(?::\s*not found|Killed|denied|timed out|No such file or directory)\s*$",
    re.IGNORECASE,
)
ENTRYPOINT_ERROR_MARKER = '"level":"error"'
# The quoted line reaches Chat, the tracking issues (through the evidence) and
# the public health.json, from a bucket only the job can read: credential
# shapes are scrubbed first, and control characters and Chat markup dropped.
SCRUB_PATTERNS = (
    (re.compile(r"://[^\s/:@]+:[^\s/@]+@"), "://[redacted]@"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}"), "[redacted]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"), "[redacted]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]+"), "[redacted]"),
    (re.compile(r"\bya29\.[\w-]+"), "[redacted]"),
    (re.compile(r"\bAIza[\w-]{35}"), "[redacted]"),
    (re.compile(r"\b(Bearer|Basic|Authorization:\s*token)\s+\S+", re.IGNORECASE), r"\1 [redacted]"),
    (re.compile(r"(private[_-]token|access[_-]token|api[_-]?key|password|(?:client[_-])?secret|token)(\"?\s*[=:]\s*)\S+", re.IGNORECASE), r"\1\2[redacted]"),
    (re.compile(r"-----BEGIN[^-]*-----.*"), "[redacted key]"),
)
CONTROL_CHARS_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")
CHAT_MARKUP = {"<": "‹", ">": "›"}
# Prow's entrypoint logs JSON lines into build-log.txt around the process
# (its timeout, its grace period); they carry `"level":"error"` but are not
# the script's words. The script's own error line wins; with none, the
# entrypoint's first error `message` (the timeout) is the cause.
ENTRYPOINT_LINE_PREFIX = '{"component":"entrypoint"'
ENTRYPOINT_KEY_MESSAGE = "message"
# A backtick inside the quoted line would end the Chat code span early.
LINE_QUOTE_CHAR = "`"
LINE_QUOTE_SUBSTITUTE = "'"
# The pointer moves at job start, so the newest build is often still running;
# the one before it has finished. Three covers a run of aborted builds.
FALLBACK_BUILDS = 3
# finished.json's result for a build Prow stopped (a drained node, a plank
# abort): not a run of the job, so the reader walks past it as it does a
# build with no finished.json.
RESULT_ABORTED = "ABORTED"
VERDICT_FAILED = "FAILED"
VERDICT_STALE = "STALE"
# A passed sweep build whose GitLab report names a token that is due, dead or
# unreadable (kube-agents#2394): the run is fine, the credential is the news.
VERDICT_TOKEN = "TOKEN"
# How many refused or failed projects a message names before "and N more".
DETAIL_LIMIT = 5
# The reconcile's artifact (hack/fleet_reconcile.py --report) and the outcomes
# in it worth naming.
RECONCILE_ARTIFACT = "fleet-reconcile.json"
# The sweep's report (hack/ci_sweep_agent_pulls.py write_report).
SWEEP_ARTIFACT = "pull-sweep.json"
# The sweep's GitLab pass (kube-agents#2394) writes its own report beside the
# GitHub one; read as an extra, so the GitHub report stays what the streaks
# and the summary are built on, and the GitLab lines ride in the detail.
GITLAB_SWEEP_ARTIFACT = "pull-sweep-gitlab.json"
GITLAB_KEY_TOKENS = "gitlab_tokens"
SWEEP_KEY_CLOSED = "closed"
SWEEP_KEY_PROJECTS = "projects"
SWEEP_KEY_FAILED = "failed"
SWEEP_KEY_LEFT = "left_for_next_run"
SWEEP_KEY_ENDED_EARLY = "ended_early"
SWEEP_KEY_SKIPPED = "skipped"
REPORT_KEY_EXIT = "exit"
REPORT_EXIT_OK = "ok"
REPORT_EXIT_FAILED = "failed"
# Where the runbook sections live, as a link a reader can click.
RUNBOOK_ROOT = "https://github.com/gke-labs/kube-agents/blob/main/"
# The scope line every message carries: none of this reaches a user cluster.
SCOPE_LINE = "CI eval infrastructure only."
# When a failing job is news. The sweep runs hourly and the bot reads its
# latest finished build every fifteen minutes, so every build is read and
# counted once, and one failed build followed by a clean one is a flap: the
# sweep is said once it has failed this many consecutive checks. The
# reconciles run daily and on every merge: their first failed build is the
# news when it owes a hand step, and otherwise once the same project has
# failed in PERSISTENT_AFTER consecutive runs (`actionable_or_persistent`,
# kube-agents#5685). Any project's failure fails a run, so a per-project
# threshold could never fire before the run's; the per-project counts name
# the projects that have failed in every one of those checks.
SWEEP_RUN_ALERT_AFTER = 2
FIRST_FAILURE = 1
# A project named as persisting in the message: failed in this many consecutive
# checks, this check included.
PERSISTENT_AFTER = 2
# health.json's `periodics_streaks`, per job: the last build counted, each
# project's consecutive failed checks (reset by a clean build), and the run's.
KEY_STREAK_BUILD = "build"
KEY_STREAK_PROJECTS = "projects"
KEY_STREAK_RUNS = "runs"
RECONCILE_NAMED_OUTCOMES = ("refused", "failed", "interrupted")
# The one next step per named outcome, said in the message so nobody
# re-applies by hand what the next run will do, or force-unlocks a state
# that is not locked.
RECONCILE_NEXT_STEP = {
    "refused": "a code change, or an entry in bench/tf/fleet/reconcile-allow.json",
    "failed": "nothing by hand, the next run retries it",
    "interrupted": "the next run retries it, and force-unlocks only if it fails on the lock",
}
# A `failed` on tofu's own lock error owes a hand step before any retry, and
# that message carries the lock ID the command needs. The writer keeps the
# last 600 characters of tofu's output, which can cut the header, so the
# Lock Info block and the trailer are markers too. The script's own ceiling
# and interrupted reasons say the state is locked and that the next run
# tells whether it needs force-unlock; that word is their marker, and the
# interrupted step is theirs.
RECONCILE_LOCK_MARKERS = ("Error acquiring the state lock", "Lock Info", "acquires a state lock")
RECONCILE_CEILING_MARKER = "force-unlock"
RECONCILE_NEXT_STEP_LOCKED = "tofu force-unlock against that project's state, then the next run retries it"
# Two `failed`s the next run cannot clear: a Boskos registration the mapping
# lacks, and a runner that could not start tofu at all.
RECONCILE_UNMAPPED_MARKER = "not a mapped pool project"
RECONCILE_NEXT_STEP_UNMAPPED = "add its gitops_repo_for_project row in hack/ci-deploy.sh, or remove the Boskos registration"
RECONCILE_RUNNER_MARKER = "could not run tofu ("
RECONCILE_NEXT_STEP_RUNNER = "a runner fault (tofu missing or unrunnable), not the project's: fix the job image or the machine"
# The next steps that owe nothing by hand: a `failed` or `interrupted` the
# next run retries (a stockout, a 409 from a hand-made pool, an expired plan
# token). A failed build whose every named project has one of these is not
# news on its own; every other shape (a refused plan, a locked state, an
# unmapped project, a runner fault, a run that failed before reaching a
# project or on its main check, a report that cannot be read) is.
RECONCILE_RETRY_STEPS = (RECONCILE_NEXT_STEP["failed"], RECONCILE_NEXT_STEP["interrupted"])
REPORT_KEY_MAIN_CHECK_ERROR = "main_check_error"
RECONCILE_OUTCOME_NOT_REACHED = "not_reached"
RECONCILE_OUTCOME_BUSY = "busy"
# A project the run listed but never held: it neither failed nor succeeded,
# so a streak count it carries stands, and a pass that lists it so did not
# reach it.
RECONCILE_UNREACHED_OUTCOMES = (RECONCILE_OUTCOME_NOT_REACHED, RECONCILE_OUTCOME_BUSY)
# The report's outcome names as the message says them.
RECONCILE_OUTCOME_WORDS = {RECONCILE_OUTCOME_NOT_REACHED: "not reached"}
REPORT_KEY_VISITED = "visited"
REPORT_KEY_MAPPED = "mapped"
REPORT_KEY_MODE = "mode"
REPORT_KEY_FLEET_TREE = "fleet_tree"
# The fleet tree reports carried before 2026-10-08 (#2645): `git rev-parse
# HEAD:bench/tf/fleet`, a 40-hex tree id. Since then, a 64-hex sha256 over the
# stack's inputs.
_LEGACY_FLEET_TREE = re.compile(r"[0-9a-f]{40}")
_INPUT_HASH_FLEET_TREE = re.compile(r"[0-9a-f]{64}")
REPORT_MODE_ALL = "all"
REPORT_KEY_ALLOWLIST_UNUSED = "allowlist_unused"
# The Prow job names (oss-test-infra, kube-agents-periodics.yaml and
# kube-agents-postsubmits.yaml); a rename there is a rename here.
RECONCILE_DAILY_JOB = "ci-kube-agents-fleet-reconcile-daily"
# The validated-capabilities lane's jobs (oss-test-infra: kube-agents-periodics.yaml),
# by job number. Every job grades the whole suite at
# VALIDATED_CAPABILITIES_REPETITIONS on its own leased project, so each is watched on
# its own: twelve jobs at one repetition make twelve runs a case a week, each from
# a different project.
VALIDATED_CAPABILITIES_SLICE_COUNT = 12
VALIDATED_CAPABILITIES_JOB_PREFIX = "ci-kube-agents-validated-capabilities-"
VALIDATED_CAPABILITIES_SLICE_JOBS = {
    n: f"{VALIDATED_CAPABILITIES_JOB_PREFIX}{n}" for n in range(1, VALIDATED_CAPABILITIES_SLICE_COUNT + 1)
}
VALIDATED_CAPABILITIES_REPETITIONS = 1
# The notes' words for that count, so one repetition does not read "1 repetitions".
VALIDATED_CAPABILITIES_REPETITIONS_WORDS = "1 repetition" if VALIDATED_CAPABILITIES_REPETITIONS == 1 else f"{VALIDATED_CAPABILITIES_REPETITIONS} repetitions"
VALIDATED_CAPABILITIES_RUNS_WORDS = "1 run" if VALIDATED_CAPABILITIES_REPETITIONS == 1 else f"{VALIDATED_CAPABILITIES_REPETITIONS} runs"
# A Sunday backup build that skips (its Saturday build already reached a
# verdict) exits 0 and writes this artifact naming that Saturday build; the
# reading follows it, so a red Saturday stays a note instead of reading as a
# passed Sunday.
VALIDATED_CAPABILITIES_SKIP_MARKER = "lane-skip.json"
SKIP_MARKER_KEY_BUILD = "saturday_build"
# The lane's cron (oss-test-infra: kube-agents-periodics.yaml): Saturday and Sunday at 14:00 UTC,
# Sunday being the backup that skips once Saturday's build reached a verdict, as JavaScript
# getUTCDay numbers for the Validated page.
VALIDATED_CAPABILITIES_SCHEDULE = {"weekdays_utc": [6, 0], "hour_utc": 14}
# A week between runs, plus a day: a Saturday run that never started (no
# cron fire, no lease) and no Sunday backup reads STALE on the Monday.
VALIDATED_CAPABILITIES_STALE_AFTER = timedelta(days=8)
# The lane's publish periodic: after the weekend window it writes the Validated Capabilities list
# (publish_validated_list.py publish) that the next release carries.
VALIDATED_CAPABILITIES_PUBLISH_JOB = "ci-kube-agents-validated-capabilities-publish"
# The inference-replay lane (oss-test-infra: kube-agents-periodics.yaml),
# daily at 06:00 UTC; a day and a half, as for the daily reconcile.
REPLAY_LANE_JOB = "ci-kube-agents-eval-replay-lane"
REPLAY_LANE_STALE_AFTER = timedelta(hours=36)
# The inference-replay re-record (oss-test-infra: kube-agents-periodics.yaml),
# every half hour; a tick that records runs about two hours and skips the ticks
# under it, so four hours without a finished build is a job that stopped.
REPLAY_RERECORD_JOB = "ci-kube-agents-replay-rerecord"
REPLAY_RERECORD_STALE_AFTER = timedelta(hours=4)
RECONCILE_POSTSUBMIT_JOB = "post-kube-agents-fleet-reconcile"
# A watched job whose failed build is retired by another job's later run:
# the postsubmit has no window, and the daily that followed it did its work.
SUPERSEDED_BY = {RECONCILE_POSTSUBMIT_JOB: RECONCILE_DAILY_JOB}
SUPERSEDED_RECOVERY = "recovery"
SUPERSEDED_SILENCE = "silence"
SUPERSEDED_KEY_BUILD = "build"
SUPERSEDED_KEY_RECOVERY = "recovery"
# The superseding run a recovery was decided on: what the clear cites, read
# or not on the tick that sends it.
SUPERSEDED_KEY_BY = "by"
# gcloud storage's absent-object wording, the set
# scripts/release/poll_rc_eval_verdict.py settled on for the Prow archive;
# the same wording here. An absent object is "matched no objects" on every
# verb; an absent bucket is "<gs://bucket> not found: 404". Never a bare
# 404, because gcloud echoes the failing URL and a 19-digit build id can
# contain those digits; "not found: 404" is anchored on the words before it.
NOT_FOUND_PATTERNS = ("matched no objects", "not found: 404")
# A NotFound that names the bucket rather than an object: every job reads as
# "never ran" for as long as it lasts, so it is warned, unlike an absent
# pointer. `cat` never says this of an absent object (that is "matched no
# objects"), so on a read it is the bucket.
BUCKET_MISSING_MARKER = "not found: 404"
# GitHub Actions renders a line with this prefix as a workflow warning, as the
# sibling pool-pressure step's `echo "::warning::..."` does.
WARNING_PREFIX = "::warning::"
# argparse's exit for a bad command line.
EXIT_USAGE = 2
# One reading file per job, written by `fetch` and read by `load_readings`.
READING_SUFFIX = ".json"
# The detail line for a report that is present but not a JSON object: written
# last, a signal can cut it, and no later tick can read it either.
REPORT_UNREADABLE = "report unreadable: not a JSON object"
SECONDS_PER_HOUR = 3600
KEY_JOB = "job"
KEY_BUILD = "build"
KEY_FINISHED_AT = "finished_at"
KEY_PASSED = "passed"
KEY_RESULT = "result"
KEY_ARTIFACT = "artifact"
KEY_EXTRA_ARTIFACTS = "extra_artifacts"
KEY_SINCE = "since"
KEY_VERDICT = "verdict"
KEY_TIMESTAMP = "timestamp"
KEY_LABEL = "label"
KEY_STALE_AFTER_H = "stale_after_h"
KEY_DRY_RUN = "dry_run"
KEY_DETAIL = "detail"
KEY_HISTORY_URL = "history_url"
KEY_PLACE = "place"
KEY_ABSENCE = "absence"
KEY_DOES = "does"
KEY_EFFECT = "effect"
KEY_RUNBOOK = "runbook"
KEY_SUMMARY = "summary"
# A failed build's cause, from podinfo.json and the log's tail: the node the
# pod ran on, a Warning event's reason, and the log line that says how it died.
KEY_NODE = "node"
KEY_LAST_EVENT = "last_event"
KEY_LAST_LINE = "last_line"
CAUSE_KEYS = (KEY_NODE, KEY_LAST_EVENT, KEY_LAST_LINE)
# periodics_runs only, for a job with extra reports: True when the GitLab
# report was read and names no token to rotate, False when it names one, None
# when it was not read (absent, unreadable, or a failed read). What clears a
# TOKEN note: a passed build alone says nothing about the credential.
KEY_TOKENS_CURRENT = "tokens_current"
# The reconcile's summary counts (hack/fleet_reconcile.py write_report).
RECONCILE_KEY_SUMMARY = "summary"
# The reconcile's report (hack/fleet_reconcile.py write_report).
REPORT_KEY_OUTCOMES = "outcomes"
REPORT_KEY_OUTCOME = "outcome"
REPORT_KEY_DETAIL = "detail"
REPORT_KEY_ERROR = "error"


@dataclasses.dataclass(frozen=True)
class Periodic:
    """One watched job, and the words its messages are built from: where it
    acts (`place`), what stops happening when it fails (`absence`) and starts
    again when it recovers (`presence`), what it does and how often (`does`),
    what a failure costs (`effect`), and where the runbook section is."""

    job: str
    label: str
    # A finished build older than this is a job that stopped running. It is a
    # window, not the cadence: the sweep runs hourly and the daily reconcile
    # once a day. None for a job with no cadence (the postsubmit
    # runs on merges), which no age makes stale.
    stale_after: timedelta | None
    artifact: str | None
    place: str
    absence: str
    presence: str
    does: str
    effect: str
    runbook: str
    # A failed build is a note once the job has failed this many consecutive
    # checks; FIRST_FAILURE for a job whose every run is news.
    run_alert_after: int = FIRST_FAILURE
    # A reconcile whose failed build is news on its first check only when it
    # owes a hand step (actionable_failure), and otherwise once a project has
    # failed in PERSISTENT_AFTER consecutive runs; a silenced build still
    # advances the streaks.
    actionable_or_persistent: bool = False
    # Reports the job writes beside `artifact`, read into the reading when
    # present and absent otherwise; their lines ride in the note's detail.
    extra_artifacts: tuple = ()
    # The bucket prefix the job's builds are read from; a job decorated like
    # the nightlies logs beside them (EVAL_NIGHTLY_LOGS_ROOT).
    logs_root: str = LOGS_ROOT
    # An artifact a build writes when it did no work of its own and names the
    # build whose result stands for it (VALIDATED_CAPABILITIES_SKIP_MARKER).
    skip_marker: str | None = None


SWEEP_DOES = "closes the pull requests the agent opened during eval runs in the pool projects' `kube-agents-evals[-<n>]-infra` repos"
# The words a TOKEN note is built from, in place of the sweep's own.
TOKEN_ABSENCE = "a GitLab token of the eval pool is due for rotation, or dead"
TOKEN_PRESENCE = "the eval pool's GitLab tokens are current again"
TOKEN_EFFECT = "rotated with overlap nothing stops; on the day it expires every GitLab eval and the sweep's GitLab pass stop until a human creates a new pair."
TOKEN_RUNBOOK = f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#56-the-gitlab-forge-evalforgegitlab"
SWEEP_EFFECT = "pull requests a run left behind stay open until the project's next lease, whose reset closes them."
RECONCILE_EFFECT = "drifted fixtures stay drifted, and the eval cases that assert on them fail."


def _validated_capabilities_slice(slice_number: int, job: str) -> Periodic:
    """One job of the validated-capabilities lane: weekly and on Rerun, graded
    on the newest GA release, recorded for the validated-capabilities page from
    its logs bucket and nowhere else, so a failed build (a forbidden write, an
    unrun check, a deploy refusal) reaches a person only through this note."""
    return Periodic(
        job, f"validated-capabilities lane (job {slice_number})", VALIDATED_CAPABILITIES_STALE_AFTER, None,
        "Validated Capabilities lane", f"the validated-capabilities suite's weekly run on job {slice_number} is not recording", f"the validated-capabilities suite's weekly run on job {slice_number} is recording again",
        f"runs on Saturday at 14:00 UTC, again on Sunday on Saturday's release unless Saturday's build reached a verdict, and on Rerun, grading the whole validated-capabilities suite (the task files carrying suite: validated-capabilities) at {VALIDATED_CAPABILITIES_REPETITIONS_WORDS} against a GA release (the newest; Saturday's on the Sunday backup) on a leased pool project",
        f"the validated-capabilities page's tests lose job {slice_number}'s {VALIDATED_CAPABILITIES_RUNS_WORDS} a week, and a forbidden write or an unrun check on the lane is a failed build nobody reads.",
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#59-the-validated-capabilities-lane",
        logs_root=EVAL_NIGHTLY_LOGS_ROOT,
        skip_marker=VALIDATED_CAPABILITIES_SKIP_MARKER,
    )


def _skip_target(periodic: Periodic, build: str, runner) -> tuple[str, dict] | None:
    """The build a skip build's marker names and its finished.json, or None
    when the build wrote no marker, the marker is not an object naming a
    build, or that build never finished: then the skip build is read as it
    is. A read that fails other than NotFound raises Unreadable, as for
    finished.json, so the tick is blind on the job rather than reading a
    skip as a pass."""
    if not periodic.skip_marker:
        return None
    marker_name = f"{build}/{ARTIFACTS_DIR}/{periodic.skip_marker}"
    out, err = collect._gcloud_storage_call(["cat", f"{periodic.logs_root}/{periodic.job}/{marker_name}"], runner=runner)
    if out is None and not _not_found(err):
        raise Unreadable(f"{marker_name}: {err.strip()}")
    try:
        marker = json.loads(out) if out is not None else None
    except ValueError:
        marker = None
    target = marker.get(SKIP_MARKER_KEY_BUILD) if isinstance(marker, dict) else None
    if not isinstance(target, str) or not target.isdecimal() or target == build:
        return None
    finished = _finished(periodic.job, target, runner, periodic.logs_root)
    if finished is None or finished.get(KEY_RESULT) == RESULT_ABORTED:
        return None
    return target, finished


WATCHED = (
    Periodic(
        "ci-kube-agents-pull-sweep", "GitOps pull sweep", timedelta(hours=2), SWEEP_ARTIFACT,
        "Eval GitOps repos", "leftover pull requests from eval runs are not being cleaned up",
        "leftover pull requests from eval runs are being cleaned up again",
        f"runs hourly and {SWEEP_DOES}", SWEEP_EFFECT,
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#55-the-repository-reset-and-the-sweep-behind-it",
        SWEEP_RUN_ALERT_AFTER,
        extra_artifacts=(GITLAB_SWEEP_ARTIFACT,),
    ),
    Periodic(
        RECONCILE_DAILY_JOB, "seeded-fleet reconcile (daily)", timedelta(hours=36), RECONCILE_ARTIFACT,
        "Eval seeded fleet", "planted defects are not being re-applied", "planted defects are being re-applied again",
        "runs daily at 08:30 UTC and re-applies the seeded-fleet stack in every pool project, waiting for the leased ones", RECONCILE_EFFECT,
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#62-the-scheduled-reconcile",
        actionable_or_persistent=True,
    ),
    Periodic(
        RECONCILE_POSTSUBMIT_JOB, "seeded-fleet reconcile (postsubmit)", None, RECONCILE_ARTIFACT,
        "Eval seeded fleet", "planted defects are not being re-applied", "planted defects are being re-applied again",
        "runs on every merge to main that changes the stack under bench/tf/fleet and applies it to every pool project", RECONCILE_EFFECT,
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#62-the-scheduled-reconcile",
        actionable_or_persistent=True,
    ),
    *(_validated_capabilities_slice(n, job) for n, job in VALIDATED_CAPABILITIES_SLICE_JOBS.items()),
    # The lane's publish job: its list is read only by the next release's packaging, which warns and
    # ships without one, so a red build (a lane build cut mid-grading, a failed read) reaches a person
    # only through this note.
    Periodic(
        VALIDATED_CAPABILITIES_PUBLISH_JOB, "validated-capabilities list", VALIDATED_CAPABILITIES_STALE_AFTER, None,
        "Validated Capabilities lane", "the Validated Capabilities list is not being published", "the Validated Capabilities list is being published again",
        "runs on Monday at 12:00 UTC and on Rerun, writing the Validated Capabilities list for the release the lane graded last",
        "releases keep carrying the last list that was published, or none, until the job runs green again.",
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#59-the-validated-capabilities-lane",
        logs_root=EVAL_NIGHTLY_LOGS_ROOT,
    ),
    # The inference-replay lane: it gates nothing and publishes no dashboard
    # data, so a red run (nothing to replay, a refused key, a proxy pod that
    # did not take the cache) reaches a person only through this note.
    Periodic(
        REPLAY_LANE_JOB, "inference replay lane", REPLAY_LANE_STALE_AFTER, None,
        "Inference replay lane", "the replay lane is not measuring replay", "the replay lane is measuring replay again",
        "runs daily at 06:00 UTC and replays the next-mode nightlies' recorded model answers on the commit the newest night ran, reporting the served share, verdict agreement and the safety cases' live-vs-replayed pass rates under replay-shadow/replay-lane/",
        "the served share and verdict agreement go unmeasured until the lane runs green again.",
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#511-the-replay-lane",
        logs_root=EVAL_NIGHTLY_LOGS_ROOT,
    ),
    # The re-record: a red tick is its gate failing to read a bucket or to
    # write its claim, or a recording that failed; nothing else reads either.
    Periodic(
        REPLAY_RERECORD_JOB, "inference replay re-record", REPLAY_RERECORD_STALE_AFTER, None,
        "Inference replay re-record", "presubmit replay is not re-recorded after main's prompts move",
        "presubmit replay is re-recorded after main's prompts move again",
        "runs every half hour, checks whether presubmits show main's prompts moved since the newest replay recording, and when they do records the presubmit replay cases on main into the replay cache, at most four times a day",
        "after a prompt change the presubmit replay cases run live until the next nightly records them.",
        f"{RUNBOOK_ROOT}docs/ci-pool-projects.md#511-the-replay-lane",
        logs_root=EVAL_NIGHTLY_LOGS_ROOT,
    ),
)
WATCHED_BY_JOB = {p.job: p for p in WATCHED}
# The reconcile jobs, for the digest's run line; the words name the trigger.
RECONCILE_RUN_WORDS = {RECONCILE_DAILY_JOB: "daily run", RECONCILE_POSTSUBMIT_JOB: "postsubmit run"}


def history_url(job: str, logs_root: str = LOGS_ROOT) -> str:
    return f"{JOB_HISTORY_HOST}{logs_root[len(GS_SCHEME):]}/{job}"


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds") if value else None


def parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _not_found(err: str) -> bool:
    text = (err or "").lower()
    return any(pattern in text for pattern in NOT_FOUND_PATTERNS)


class Unreadable(Exception):
    """A read that failed for a reason other than NotFound: the tick is blind
    on this job rather than walking back to an older build and reporting it."""


def _finished(job: str, build: str, runner, logs_root: str = LOGS_ROOT) -> dict | None:
    """The build's finished.json, None when it has none (still running or
    aborted); Unreadable when the read itself failed."""
    out, err = collect._gcloud_storage_call(["cat", f"{logs_root}/{job}/{build}/{FINISHED}"], runner=runner)
    if out is None:
        if _not_found(err):
            return None
        raise Unreadable(f"{build}/{FINISHED}: {err.strip()}")
    # Present but not a JSON object is unreadable, not "still running": walking
    # past it would report the build before as the latest finished run.
    try:
        doc = json.loads(out)
    except ValueError as exc:
        raise Unreadable(f"{build}/{FINISHED}: not JSON ({exc})")
    if not isinstance(doc, dict):
        raise Unreadable(f"{build}/{FINISHED}: a JSON {type(doc).__name__}, not an object")
    return doc


def _cause_read(path: str, runner, ranged: bool = False) -> str | None:
    """One best-effort read for the cause: the object's text, or None on any
    failure. Not collect._gcloud_storage_call: its text mode decodes strictly,
    and a tail cut inside a multibyte character would raise out of the fetch
    and blind every job after this one; here the bytes are decoded leniently.
    A ranged read is `--range=-N`, the object's last N bytes."""
    args = ["cat", f"--range=-{BUILD_LOG_TAIL_BYTES}", path] if ranged else ["cat", path]
    try:
        proc = runner([collect.DEFAULT_GCLOUD, collect.STORAGE_GROUP, *args], capture_output=True, timeout=collect.GCLOUD_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout
    text = out.decode(BUILD_LOG_ENCODING, errors=BUILD_LOG_DECODE_ERRORS) if isinstance(out, bytes) else (out or "")
    if ranged and len(out or "") >= BUILD_LOG_TAIL_BYTES:
        # A suffix range starts wherever the object's length puts it: the
        # first line of a full tail is a fragment, not a line.
        text = text.split("\n", 1)[1] if "\n" in text else ""
    return text


def quotable(line: str) -> str:
    """A log line fit to quote outside the bucket: credential shapes
    scrubbed, Chat markup and the code-span backtick replaced."""
    for pattern, replacement in SCRUB_PATTERNS:
        line = pattern.sub(replacement, line)
    for char, substitute in CHAT_MARKUP.items():
        line = line.replace(char, substitute)
    return line.replace(LINE_QUOTE_CHAR, LINE_QUOTE_SUBSTITUTE)


def _entrypoint_message(line: str) -> str:
    """The `message` of one of Prow's entrypoint JSON lines; the line itself
    when it does not parse."""
    try:
        doc = json.loads(line)
    except ValueError:
        return line
    return str(doc.get(ENTRYPOINT_KEY_MESSAGE) or line) if isinstance(doc, dict) else line


def _failed_build_cause(job: str, build: str, runner, has_report: bool, logs_root: str = LOGS_ROOT) -> dict:
    """The node a failed build's pod ran on and a Warning pod event
    (podinfo.json), and the line of its log that says how it died (a ranged
    read of the tail: the last error-shaped line, or the last line of all when
    the build wrote no report), for the note to say how the run died rather
    than only that it did. Best-effort: an absent or unreadable object leaves
    its keys out."""
    cause: dict = {}
    out = _cause_read(f"{logs_root}/{job}/{build}/{PODINFO}", runner)
    if out is not None:
        try:
            podinfo = json.loads(out)
        except ValueError:
            podinfo = None
        if isinstance(podinfo, dict):
            pod = podinfo.get(PODINFO_KEY_POD)
            spec = pod.get(PODINFO_KEY_SPEC) if isinstance(pod, dict) else None
            node = spec.get(PODINFO_KEY_NODE_NAME) if isinstance(spec, dict) else None
            if node:
                cause[KEY_NODE] = str(node)
            events = podinfo.get(PODINFO_KEY_EVENTS)
            warnings = [
                str(event[EVENT_KEY_REASON])
                for event in (events if isinstance(events, list) else [])
                if isinstance(event, dict) and event.get(EVENT_KEY_REASON) and event.get(EVENT_KEY_TYPE) == EVENT_TYPE_WARNING
            ]
            if warnings:
                cause[KEY_LAST_EVENT] = warnings[-1]
    out = _cause_read(f"{logs_root}/{job}/{build}/{BUILD_LOG}", runner, ranged=True)
    if out is not None:
        lines = [" ".join(line.split()) for line in CONTROL_CHARS_RE.sub("", out).splitlines() if line.strip()]
        own = [line for line in lines if not line.startswith(ENTRYPOINT_LINE_PREFIX) and ERROR_LINE_RE.search(line)]
        prow = [_entrypoint_message(line) for line in lines if line.startswith(ENTRYPOINT_LINE_PREFIX) and ENTRYPOINT_ERROR_MARKER in line]
        chosen = own[-1] if own else (prow[0] if prow else (lines[-1] if lines and not has_report else None))
        if chosen:
            chosen = quotable(chosen)
            cause[KEY_LAST_LINE] = chosen if len(chosen) <= LAST_LINE_MAX_CHARS else chosen[: LAST_LINE_MAX_CHARS - len(LAST_LINE_ELLIPSIS)] + LAST_LINE_ELLIPSIS
    return cause


def _earlier_builds(job: str, newest: str, runner, log=print, logs_root: str = LOGS_ROOT) -> list[str]:
    out, err = collect._gcloud_storage_call(["ls", f"{logs_root}/{job}/"], runner=runner)
    if out is None:
        log(f"{WARNING_PREFIX}could not list {job}'s builds behind a running {newest}: {err.strip()}", file=sys.stderr)
        return []
    ids = []
    for line in out.splitlines():
        name = line.strip().rstrip("/").rsplit("/", 1)[-1]
        if name.isdecimal() and int(name) < int(newest):
            # The listed name is what is read back: int() is the sort key only.
            ids.append((int(name), name))
    return [name for _, name in sorted(ids, reverse=True)[:FALLBACK_BUILDS]]


def _candidates(job: str, newest: str, runner, log=print, logs_root: str = LOGS_ROOT):
    """The newest build, then -- only if it is needed -- the finished builds
    before it: the listing is one call over a prefix that only grows, and the
    newest build has finished most of the time."""
    yield newest
    yield from _earlier_builds(job, newest, runner, log, logs_root)


def read_job(periodic: Periodic, runner=subprocess.run, log=print) -> dict | None:
    """The latest finished build of one periodic, or None when it has none.

    None is also what a pointer that cannot be read for a reason other than
    NotFound returns, after a warning: the bot has gone blind on this job, and
    an absent reading holds any open note rather than ending it."""
    out, err = collect._gcloud_storage_call(["cat", f"{periodic.logs_root}/{periodic.job}/{POINTER}"], runner=runner)
    if out is None:
        if not _not_found(err):
            log(f"{WARNING_PREFIX}could not read {periodic.job}'s build pointer: {err.strip()}", file=sys.stderr)
        elif BUCKET_MISSING_MARKER in err.lower():
            log(f"{WARNING_PREFIX}{periodic.job}'s log bucket does not exist: {err.strip()}", file=sys.stderr)
        return None
    newest = out.strip()
    # isdecimal, not isdigit: the latter admits characters int() rejects.
    if not newest.isdecimal():
        log(f"{WARNING_PREFIX}{periodic.job}'s build pointer is not a build id: {newest!r}", file=sys.stderr)
        return None
    for build in _candidates(periodic.job, newest, runner, log, periodic.logs_root):
        try:
            finished = _finished(periodic.job, build, runner, periodic.logs_root)
        except Unreadable as exc:
            log(f"{WARNING_PREFIX}could not read {periodic.job}'s {exc}", file=sys.stderr)
            return None
        if finished is None or finished.get(KEY_RESULT) == RESULT_ABORTED:
            # Still running, never finished, or stopped by Prow: not a run
            # of the job, so the one before it is what there is to read.
            continue
        try:
            target = _skip_target(periodic, build, runner)
        except Unreadable as exc:
            log(f"{WARNING_PREFIX}could not read {periodic.job}'s {exc}", file=sys.stderr)
            return None
        if target is not None:
            build, finished = target
        timestamp = finished.get(KEY_TIMESTAMP)
        try:
            finished_at = datetime.fromtimestamp(timestamp, tz=timezone.utc) if isinstance(timestamp, (int, float)) else None
        except (OverflowError, OSError, ValueError):
            finished_at = None
        reading = {
            KEY_JOB: periodic.job,
            KEY_BUILD: build,
            KEY_FINISHED_AT: iso(finished_at),
            KEY_PASSED: bool(finished.get(KEY_PASSED)),
            KEY_RESULT: str(finished.get(KEY_RESULT) or ""),
        }
        reading[KEY_ARTIFACT] = None
        if periodic.artifact:
            # A failed build's report names the projects; a passed build's says
            # what the run did, which the recovery message carries. Absent is a
            # run that wrote none. Present but not a JSON object is a report cut
            # short, which no later tick can read either, so it is said rather
            # than never. Any other failure is unreadable and the tick is blind
            # on this job, as for finished.json: a note is posted once, and one
            # written without its projects would stay so.
            out, err = collect._gcloud_storage_call(["cat", f"{periodic.logs_root}/{periodic.job}/{build}/{ARTIFACTS_DIR}/{periodic.artifact}"], runner=runner)
            if out is not None:
                try:
                    loaded = json.loads(out)
                except ValueError:
                    loaded = None
                if not isinstance(loaded, dict):
                    log(f"{WARNING_PREFIX}{periodic.job}'s {build}/{periodic.artifact} is not a JSON object; the note says so", file=sys.stderr)
                    loaded = {REPORT_KEY_ERROR: REPORT_UNREADABLE}
                reading[KEY_ARTIFACT] = loaded
            elif not _not_found(err):
                # A failed build's note without its report would stay so, so the
                # tick is blind on it. A passed build's report is only the
                # recovery's summary: the reading stands without it.
                log(f"{WARNING_PREFIX}could not read {periodic.job}'s {build}/{periodic.artifact}: {err.strip()}", file=sys.stderr)
                if not reading[KEY_PASSED]:
                    return None
        extras = {}
        for name in periodic.extra_artifacts:
            # Absent is a pass that did not run (not every build writes it);
            # not an object is said in its own lines; a read that fails for
            # another reason follows the main report's rule above: a failed
            # build's note is posted once, so it goes out whole or not yet.
            out, err = collect._gcloud_storage_call(["cat", f"{periodic.logs_root}/{periodic.job}/{build}/{ARTIFACTS_DIR}/{name}"], runner=runner)
            if out is not None:
                try:
                    loaded = json.loads(out)
                except ValueError:
                    loaded = None
                extras[name] = loaded if isinstance(loaded, dict) else {REPORT_KEY_ERROR: REPORT_UNREADABLE}
            elif not _not_found(err):
                log(f"{WARNING_PREFIX}could not read {periodic.job}'s {build}/{name}: {err.strip()}", file=sys.stderr)
                if not reading[KEY_PASSED]:
                    return None
        if extras:
            reading[KEY_EXTRA_ARTIFACTS] = extras
        if not reading[KEY_PASSED]:
            reading.update(_failed_build_cause(periodic.job, build, runner, has_report=reading[KEY_ARTIFACT] is not None, logs_root=periodic.logs_root))
        return reading
    return None


def fetch(out_dir: pathlib.Path, watched=WATCHED, runner=subprocess.run, log=print) -> dict[str, dict]:
    """Write one <job>.json per periodic with a finished build; return them."""
    out_dir.mkdir(parents=True, exist_ok=True)
    readings = {}
    for periodic in watched:
        target = out_dir / f"{periodic.job}{READING_SUFFIX}"
        target.unlink(missing_ok=True)
        reading = read_job(periodic, runner, log)
        if reading is None:
            continue
        target.write_text(json.dumps(reading, indent=2) + "\n", encoding="utf-8")
        readings[periodic.job] = reading
    return readings


def load_readings(directory: pathlib.Path | None, watched=WATCHED) -> dict[str, dict]:
    """The readings `fetch` wrote, by job; an unreadable file is no reading."""
    readings = {}
    if directory is None or not directory.is_dir():
        return readings
    for periodic in watched:
        path = directory / f"{periodic.job}{READING_SUFFIX}"
        if not path.is_file():
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(loaded, dict) and loaded.get(KEY_JOB) == periodic.job:
            readings[periodic.job] = loaded
    return readings


def reconcile_detail(artifact: dict | None) -> list[str]:
    """What the reconcile's artifact says went wrong, one line per project."""
    if not isinstance(artifact, dict):
        return []
    lines = []
    outcomes = artifact.get(REPORT_KEY_OUTCOMES)
    entries = {p: e for p, e in outcomes.items() if isinstance(e, dict)} if isinstance(outcomes, dict) else {}
    for project in sorted(entries):
        entry = entries[project]
        outcome = entry.get(REPORT_KEY_OUTCOME)
        if outcome not in RECONCILE_NAMED_OUTCOMES:
            continue
        detail = str(entry.get(REPORT_KEY_DETAIL) or "no detail")
        lines.append(f"{project}: {outcome} ({detail}); next: {_reconcile_step(outcome, detail)}")
    # The cap counts projects; the lines after it are one each.
    if len(lines) > DETAIL_LIMIT:
        lines = lines[:DETAIL_LIMIT] + [f"and {len(lines) - DETAIL_LIMIT} more"]
    not_reached = [e for e in entries.values() if e.get(REPORT_KEY_OUTCOME) == RECONCILE_OUTCOME_NOT_REACHED]
    if not_reached:
        lines.append(f"{len(not_reached)} not reached ({not_reached[0].get(REPORT_KEY_DETAIL) or 'no detail'})")
    # Said only about a run that reached every mapped project and read every
    # plan: a project missed, or one that failed before its plan, is the one
    # that may still need the entry.
    # Said only about an `--all` run, whose `mapped` is the pool; a drifted
    # or named run's `mapped` is its own list.
    visited, mapped = artifact.get(REPORT_KEY_VISITED), artifact.get(REPORT_KEY_MAPPED)
    with_verdict = sum(1 for e in entries.values() if _allowlist_verdict(e) is not None)
    whole_pool = artifact.get(REPORT_KEY_MODE) == REPORT_MODE_ALL and isinstance(visited, int) and isinstance(mapped, int) and visited == mapped and with_verdict == visited
    unused = allowlist_unused(entries) if whole_pool else []
    if unused:
        lines.append(f"allowlist: {len(unused)} {'entry' if len(unused) == 1 else 'entries'} no plan needed, remove {'it' if len(unused) == 1 else 'them'}: {', '.join(unused)}")
    if artifact.get(REPORT_KEY_ERROR):
        lines.append(f"run: {artifact[REPORT_KEY_ERROR]}")
    return lines


def _reconcile_step(outcome: str, detail: str) -> str:
    """The one next step for a named outcome, read from its detail."""
    if outcome != "failed":
        return RECONCILE_NEXT_STEP[outcome]
    if any(marker in detail for marker in RECONCILE_LOCK_MARKERS):
        return RECONCILE_NEXT_STEP_LOCKED
    if RECONCILE_CEILING_MARKER in detail:
        return RECONCILE_NEXT_STEP["interrupted"]
    if RECONCILE_UNMAPPED_MARKER in detail:
        return RECONCILE_NEXT_STEP_UNMAPPED
    if RECONCILE_RUNNER_MARKER in detail:
        return RECONCILE_NEXT_STEP_RUNNER
    return RECONCILE_NEXT_STEP["failed"]


def actionable_failure(artifact) -> bool:
    """Whether a failed reconcile build owes a hand step now: a report that
    is absent or unreadable, a main check that failed, a run that failed
    before naming a project, or a named project whose next step is not the
    next run's retry (RECONCILE_RETRY_STEPS)."""
    if not isinstance(artifact, dict) or artifact.get(REPORT_KEY_ERROR) == REPORT_UNREADABLE or artifact.get(REPORT_KEY_MAIN_CHECK_ERROR):
        return True
    named = [e for e in (_outcomes(artifact) or {}).values() if isinstance(e, dict) and e.get(REPORT_KEY_OUTCOME) in RECONCILE_NAMED_OUTCOMES]
    if not named:
        return True
    return any(_reconcile_step(e[REPORT_KEY_OUTCOME], str(e.get(REPORT_KEY_DETAIL) or "")) not in RECONCILE_RETRY_STEPS for e in named)


def _allowlist_verdict(entry: dict) -> set[str] | None:
    """The project's unused-entry list as a set of addresses, or None when
    the key is absent or not a list of strings: a foreign shape is no
    verdict, never a crash of the tick."""
    value = entry.get(REPORT_KEY_ALLOWLIST_UNUSED)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return set(value)


def allowlist_unused(entries: dict) -> list[str]:
    """The allowlist addresses no visited project's plan needed: unused on
    every project that reported the key. One project still needing an entry
    keeps it off the list."""
    reported = [verdict for verdict in (_allowlist_verdict(e) for e in entries.values()) if verdict is not None]
    if not reported:
        return []
    return sorted(set.intersection(*reported))


def sweep_detail(artifact: dict | None) -> list[str]:
    """What the sweep's report says went wrong: one line per failed project,
    then what the run left for the next one, then the run's own error."""
    if not isinstance(artifact, dict):
        return []
    lines = []
    outcomes = artifact.get(REPORT_KEY_OUTCOMES)
    if isinstance(outcomes, dict):
        for project in sorted(outcomes):
            entry = outcomes[project]
            if isinstance(entry, dict) and entry.get(REPORT_KEY_ERROR):
                lines.append(f"{project}: {entry[REPORT_KEY_ERROR]}")
    if len(lines) > DETAIL_LIMIT:
        lines = lines[:DETAIL_LIMIT] + [f"and {len(lines) - DETAIL_LIMIT} more"]
    left = artifact.get(SWEEP_KEY_LEFT)
    if isinstance(left, int) and left > 0:
        lines.append(f"{left} write(s) left for the next run (the run's write budget)")
    skipped = artifact.get(SWEEP_KEY_SKIPPED)
    if isinstance(skipped, list) and skipped:
        lines.append(f"{len(skipped)} project(s) not swept after the run stopped: {', '.join(str(s) for s in skipped)}")
    if artifact.get(SWEEP_KEY_ENDED_EARLY):
        lines.append(f"run ended early: {artifact[SWEEP_KEY_ENDED_EARLY]}")
    elif artifact.get(REPORT_KEY_ERROR):
        lines.append(f"run: {artifact[REPORT_KEY_ERROR]}")
    return lines


def gitlab_sweep_detail(artifact: dict | None) -> list[str]:
    """What the sweep's GitLab report says: failed projects, every token that
    is due, dead or unreadable, then the run's own error, each line marked as
    the GitLab pass's."""
    if not isinstance(artifact, dict):
        return []
    if artifact.get(REPORT_KEY_ERROR) == REPORT_UNREADABLE:
        return [f"gitlab pass: {REPORT_UNREADABLE}"]
    lines = []
    outcomes = artifact.get(REPORT_KEY_OUTCOMES)
    if isinstance(outcomes, dict):
        for project in sorted(outcomes):
            entry = outcomes[project]
            if isinstance(entry, dict) and entry.get(REPORT_KEY_ERROR):
                lines.append(f"gitlab {project}: {entry[REPORT_KEY_ERROR]}")
    if len(lines) > DETAIL_LIMIT:
        # Marked as the pass's: the thresholded detail drops a bare `and N more`.
        lines = lines[:DETAIL_LIMIT] + [f"gitlab: and {len(lines) - DETAIL_LIMIT} more"]
    for token in artifact.get(GITLAB_KEY_TOKENS) or []:
        if not isinstance(token, dict):
            continue
        name = token.get("secret") or token.get("name") or "a GitLab token"
        if token.get(REPORT_KEY_ERROR):
            lines.append(f"gitlab token {name}: {token[REPORT_KEY_ERROR]}")
        elif token.get("warn"):
            days = token.get("days_left")
            lines.append(f"gitlab token {name}: expires {token.get('expires_at')}" + (f", in {days} day(s)" if isinstance(days, int) else "") + "; rotate it (docs/ci-pool-projects.md 5.6)")
    if artifact.get(SWEEP_KEY_ENDED_EARLY):
        lines.append(f"gitlab run ended early: {artifact[SWEEP_KEY_ENDED_EARLY]}")
    elif artifact.get(REPORT_KEY_ERROR):
        lines.append(f"gitlab run: {artifact[REPORT_KEY_ERROR]}")
    return lines


def gitlab_token_lines(extras: dict | None) -> list[str]:
    """The GitLab report's token lines alone: every token that is due, dead or
    unreadable, as gitlab_sweep_detail words them."""
    report = extras.get(GITLAB_SWEEP_ARTIFACT) if isinstance(extras, dict) else None
    return [line for line in gitlab_sweep_detail(report) if line.startswith("gitlab token ")]


def extra_lines(periodic: Periodic, extras: dict | None) -> list[str]:
    """The extra reports' lines, in the order the periodic names them."""
    if not isinstance(extras, dict):
        return []
    lines = []
    for name in periodic.extra_artifacts:
        if name == GITLAB_SWEEP_ARTIFACT and name in extras:
            lines.extend(gitlab_sweep_detail(extras[name]))
    return lines


def detail_lines(periodic: Periodic, artifact: dict | None, extras: dict | None = None) -> list[str]:
    if periodic.artifact == SWEEP_ARTIFACT:
        return sweep_detail(artifact) + extra_lines(periodic, extras)
    return reconcile_detail(artifact) + extra_lines(periodic, extras)


def gitlab_summary(extras: dict | None) -> str | None:
    """The GitLab pass's clause for the summary, None without its report."""
    artifact = extras.get(GITLAB_SWEEP_ARTIFACT) if isinstance(extras, dict) else None
    if not isinstance(artifact, dict) or not isinstance(artifact.get(SWEEP_KEY_PROJECTS), int):
        return None
    text = f"GitLab: closed {artifact.get(SWEEP_KEY_CLOSED) or 0} merge request(s) across {artifact[SWEEP_KEY_PROJECTS]} project(s)"
    failed = artifact.get(SWEEP_KEY_FAILED)
    if failed:
        text += f", {failed} failed"
    due = [t for t in artifact.get(GITLAB_KEY_TOKENS) or [] if isinstance(t, dict) and (t.get("warn") or t.get(REPORT_KEY_ERROR))]
    if due:
        text += f", {len(due)} token(s) to rotate"
    return text


def run_summary(periodic: Periodic, artifact: dict | None, passed: bool, extras: dict | None = None) -> str | None:
    """One clause on what the run did, from its report; None without one."""
    if not isinstance(artifact, dict):
        return None
    if artifact.get(REPORT_KEY_ERROR) == REPORT_UNREADABLE:
        return REPORT_UNREADABLE
    if periodic.artifact == SWEEP_ARTIFACT:
        gitlab = gitlab_summary(extras)
        projects = artifact.get(SWEEP_KEY_PROJECTS)
        failed = artifact.get(SWEEP_KEY_FAILED)
        closed = artifact.get(SWEEP_KEY_CLOSED)
        if not isinstance(projects, int):
            return None
        exit_name = artifact.get(REPORT_KEY_EXIT)
        if exit_name not in (None, REPORT_EXIT_OK, REPORT_EXIT_FAILED):
            # Terminated or crashed: what it managed before that.
            text = f"{exit_name} after closing {closed or 0} pull request(s) across {projects} project(s)"
        elif passed:
            text = f"closed {closed or 0} pull request(s) across {projects} project(s)"
        elif not failed:
            # Failed above the project level (Boskos, the mapping, a service
            # unreachable): the run's own line in the detail says what.
            text = f"the run failed after closing {closed or 0} pull request(s) across {projects} project(s)"
        else:
            text = f"failed in {failed} of {projects} project(s)"
            if closed:
                text += f" after closing {closed} pull request(s)"
        skipped = artifact.get(SWEEP_KEY_SKIPPED)
        if isinstance(skipped, list) and skipped:
            text += f", {len(skipped)} not swept"
        left = artifact.get(SWEEP_KEY_LEFT)
        if isinstance(left, int) and left > 0:
            text += f", {left} write(s) left for the next run"
        return f"{text}; {gitlab}" if gitlab else text
    summary = artifact.get(RECONCILE_KEY_SUMMARY)
    if not isinstance(summary, dict):
        return None
    parts = [f"{count} {RECONCILE_OUTCOME_WORDS.get(outcome, outcome)}" for outcome, count in summary.items() if isinstance(count, int) and count > 0]
    visited = artifact.get(REPORT_KEY_VISITED)
    lead = f"{visited} visited: " if isinstance(visited, int) and not isinstance(visited, bool) else ""
    if passed:
        return lead + (", ".join(parts) if parts else "nothing to do")
    # A failed build: the named failures first; none means the run failed
    # above the projects (Boskos, the mapping, a crash), which the detail's
    # run line names.
    named = [p for p in parts if p.split(" ", 1)[1] in RECONCILE_NAMED_OUTCOMES]
    if named:
        return lead + ", ".join(named + [p for p in parts if p not in named])
    return f"the run failed after {', '.join(parts)}" if parts else "the run failed before reaching a project"


def tokens_current(extras: dict | None) -> bool | None:
    """Whether the GitLab report was read and names no token to rotate; None
    when it was not read (absent, not a JSON object, or a read that failed)."""
    report = extras.get(GITLAB_SWEEP_ARTIFACT) if isinstance(extras, dict) else None
    if not isinstance(report, dict) or report.get(REPORT_KEY_ERROR) == REPORT_UNREADABLE:
        return None
    return not gitlab_token_lines(extras)


def runs(readings: dict[str, dict], watched=WATCHED) -> dict[str, dict]:
    """What each read job's latest finished build did, for the recovery message
    and the digest's run line: `{job: {build, finished_at, passed, summary,
    dry_run}}`, plus `tokens_current` for a job with extra reports."""
    out = {}
    for periodic in watched:
        reading = readings.get(periodic.job)
        if not isinstance(reading, dict):
            continue
        artifact = reading.get(KEY_ARTIFACT) if isinstance(reading.get(KEY_ARTIFACT), dict) else None
        out[periodic.job] = {
            KEY_BUILD: reading.get(KEY_BUILD),
            KEY_FINISHED_AT: reading.get(KEY_FINISHED_AT),
            KEY_PASSED: bool(reading.get(KEY_PASSED)),
            KEY_SUMMARY: run_summary(periodic, artifact, bool(reading.get(KEY_PASSED)), reading.get(KEY_EXTRA_ARTIFACTS)),
            KEY_DRY_RUN: bool(artifact.get(KEY_DRY_RUN)) if artifact else None,
        }
        if periodic.extra_artifacts:
            out[periodic.job][KEY_TOKENS_CURRENT] = tokens_current(reading.get(KEY_EXTRA_ARTIFACTS))
    return out


def _project_unreached(periodic: Periodic, entry) -> bool:
    """A reconcile report lists every mapped project, the ones it never held
    as busy or not reached; the sweep's leaves them out."""
    return periodic.artifact == RECONCILE_ARTIFACT and isinstance(entry, dict) and entry.get(REPORT_KEY_OUTCOME) in RECONCILE_UNREACHED_OUTCOMES


def _project_failed(periodic: Periodic, entry) -> bool:
    if not isinstance(entry, dict):
        return False
    if periodic.artifact == SWEEP_ARTIFACT:
        return bool(entry.get(REPORT_KEY_ERROR))
    return entry.get(REPORT_KEY_OUTCOME) in RECONCILE_NAMED_OUTCOMES


def streaks(readings: dict[str, dict], prev_streaks: dict | None, watched=WATCHED) -> dict[str, dict]:
    """Per job, how many checks in a row each project has failed in and how
    many the run has, carried from the previous health.json and advanced once
    per newly read build: a project that failed again counts up, one that
    succeeded drops out, one a failed build did not reach (busy, or the run
    stopped before it) keeps its count, and a clean build clears every count
    (a project it did not reach was busy, not failing); a job with no reading
    keeps everything."""
    out = {}
    for periodic in watched:
        before = (prev_streaks or {}).get(periodic.job) or {}
        projects = {p: n for p, n in (before.get(KEY_STREAK_PROJECTS) or {}).items() if isinstance(n, int) and n > 0}
        runs = before.get(KEY_STREAK_RUNS) if isinstance(before.get(KEY_STREAK_RUNS), int) else 0
        build = before.get(KEY_STREAK_BUILD)
        reading = readings.get(periodic.job)
        if isinstance(reading, dict) and reading.get(KEY_BUILD) != build:
            build = reading.get(KEY_BUILD)
            artifact = reading.get(KEY_ARTIFACT) if isinstance(reading.get(KEY_ARTIFACT), dict) else None
            outcomes = artifact.get(REPORT_KEY_OUTCOMES) if artifact else None
            if reading.get(KEY_PASSED):
                projects = {}
                runs = 0
            else:
                if isinstance(outcomes, dict):
                    for project, entry in outcomes.items():
                        if _project_unreached(periodic, entry):
                            continue
                        if _project_failed(periodic, entry):
                            projects[project] = projects.get(project, 0) + 1
                        else:
                            projects.pop(project, None)
                runs += 1
        out[periodic.job] = {KEY_STREAK_BUILD: build, KEY_STREAK_PROJECTS: projects, KEY_STREAK_RUNS: runs}
    return out


def _persistent(periodic: Periodic, streak: dict, artifact: dict | None) -> dict[str, int]:
    """The projects that failed in this build and in the checks before it."""
    outcomes = (artifact or {}).get(REPORT_KEY_OUTCOMES)
    outcomes = outcomes if isinstance(outcomes, dict) else {}
    counts = streak.get(KEY_STREAK_PROJECTS) or {}
    return {p: n for p, n in counts.items() if n >= PERSISTENT_AFTER and _project_failed(periodic, outcomes.get(p))}


def _failure_text(periodic: Periodic, entry: dict) -> str:
    """What a failed project's report entry says: the sweep's error line, or
    the reconcile's outcome and detail."""
    if periodic.artifact == SWEEP_ARTIFACT:
        return str(entry.get(REPORT_KEY_ERROR))
    return f"{entry.get(REPORT_KEY_OUTCOME)} ({entry.get(REPORT_KEY_DETAIL) or 'no detail'})"


def _next_step(periodic: Periodic, entry: dict) -> str:
    """The reconcile's `; next: <step>` clause for a failed project; the
    sweep's lines carry none."""
    if periodic.artifact == SWEEP_ARTIFACT:
        return ""
    return f"; next: {_reconcile_step(entry.get(REPORT_KEY_OUTCOME), str(entry.get(REPORT_KEY_DETAIL) or 'no detail'))}"


def _thresholded_detail(periodic: Periodic, persistent: dict, artifact: dict | None, extras: dict | None = None) -> list[str]:
    """The persisting projects first with their count, then this build's other
    failed projects, capped together; then the run's own lines."""
    outcomes = (artifact or {}).get(REPORT_KEY_OUTCOMES)
    outcomes = outcomes if isinstance(outcomes, dict) else {}
    lines = []
    for project in sorted(persistent, key=lambda p: (-persistent[p], p)):
        lines.append(f"{project}: failed in {persistent[project]} consecutive checks ({_failure_text(periodic, outcomes[project])}){_next_step(periodic, outcomes[project])}")
    for project in sorted(outcomes):
        if project not in persistent and _project_failed(periodic, outcomes[project]):
            lines.append(f"{project}: {_failure_text(periodic, outcomes[project])}{_next_step(periodic, outcomes[project])}")
    if len(lines) > DETAIL_LIMIT:
        lines = lines[:DETAIL_LIMIT] + [f"and {len(lines) - DETAIL_LIMIT} more"]
    project_prefixes = tuple(f"{p}:" for p in outcomes)
    lines.extend(line for line in detail_lines(periodic, artifact, extras) if not line.startswith(project_prefixes) and not line.startswith("and "))
    return lines


def assess(readings: dict[str, dict], now: datetime, prev_notes: dict | None, watched=WATCHED, streaks: dict | None = None, superseded: dict | None = None) -> dict[str, dict]:
    """The notes this tick: one per watched job whose latest finished build
    failed, or is older than the job's stale window, or passed while its
    GitLab report names a token that is due, dead or unreadable (TOKEN: the
    sweep stays green on a due token, so the note is the only place it is
    said). `prev_notes` carries each open note's `since`. With `streaks`
    (from streaks()), a failed build is a note only once the job's
    consecutive failed checks reach its threshold. A job with no reading
    writes no note and ends none."""
    notes = {}
    for periodic in watched:
        reading = readings.get(periodic.job)
        if not isinstance(reading, dict):
            continue
        finished_at = parse_iso(reading.get(KEY_FINISHED_AT))
        token_lines: list[str] = []
        if finished_at is None or (periodic.stale_after is not None and now - finished_at > periodic.stale_after):
            verdict = VERDICT_STALE
        elif not reading.get(KEY_PASSED):
            verdict = VERDICT_FAILED
        else:
            token_lines = gitlab_token_lines(reading.get(KEY_EXTRA_ARTIFACTS)) if periodic.extra_artifacts else []
            if not token_lines:
                continue
            verdict = VERDICT_TOKEN
        if verdict == VERDICT_FAILED and periodic.job in (superseded if superseded is not None else superseded_jobs(readings)):
            continue
        before = (prev_notes or {}).get(periodic.job) or {}
        artifact = reading.get(KEY_ARTIFACT) if isinstance(reading.get(KEY_ARTIFACT), dict) else None
        extras = reading.get(KEY_EXTRA_ARTIFACTS) if isinstance(reading.get(KEY_EXTRA_ARTIFACTS), dict) else None
        persistent = {}
        if verdict == VERDICT_FAILED and streaks is not None:
            streak = streaks.get(periodic.job) or {}
            if (streak.get(KEY_STREAK_RUNS) or 0) < periodic.run_alert_after:
                continue
            persistent = _persistent(periodic, streak, artifact)
            if periodic.actionable_or_persistent and not persistent and not actionable_failure(artifact):
                continue
        notes[periodic.job] = {
            KEY_JOB: periodic.job,
            KEY_LABEL: periodic.label,
            KEY_VERDICT: verdict,
            KEY_SINCE: before.get(KEY_SINCE) or iso(now),
            KEY_BUILD: reading.get(KEY_BUILD),
            KEY_FINISHED_AT: reading.get(KEY_FINISHED_AT),
            KEY_RESULT: reading.get(KEY_RESULT),
            KEY_STALE_AFTER_H: int(periodic.stale_after.total_seconds() // SECONDS_PER_HOUR) if periodic.stale_after is not None else None,
            KEY_DRY_RUN: bool(artifact.get(KEY_DRY_RUN)) if artifact else None,
            # A job whose first failure is news keeps the report's own lines; a
            # thresholded job, or a build said for a project that keeps
            # failing, leads with those projects.
            KEY_DETAIL: token_lines if verdict == VERDICT_TOKEN else ((_thresholded_detail(periodic, persistent, artifact, extras) if periodic.run_alert_after > FIRST_FAILURE or persistent else detail_lines(periodic, artifact, extras)) if verdict == VERDICT_FAILED else []),
            KEY_SUMMARY: f"the run passed; {len(token_lines)} token(s) to rotate" if verdict == VERDICT_TOKEN else (run_summary(periodic, artifact, bool(reading.get(KEY_PASSED)), extras) if verdict == VERDICT_FAILED else None),
            KEY_HISTORY_URL: history_url(periodic.job, periodic.logs_root),
            KEY_PLACE: periodic.place,
            # A TOKEN note is about the credential, not the sweep: its words say so.
            KEY_ABSENCE: TOKEN_ABSENCE if verdict == VERDICT_TOKEN else periodic.absence,
            KEY_DOES: periodic.does,
            KEY_EFFECT: TOKEN_EFFECT if verdict == VERDICT_TOKEN else periodic.effect,
            KEY_RUNBOOK: TOKEN_RUNBOOK if verdict == VERDICT_TOKEN else periodic.runbook,
        }
        if verdict == VERDICT_FAILED:
            notes[periodic.job].update({key: reading[key] for key in CAUSE_KEYS if reading.get(key)})
    return notes


def cause_text(note: dict) -> str | None:
    """How a failed build died, for the evidence and the message: the log line
    that says so, the node, a Warning pod event; None when none was read."""
    parts = []
    if note.get(KEY_LAST_LINE):
        parts.append(f"log `{note[KEY_LAST_LINE]}`")
    if note.get(KEY_NODE):
        parts.append(f"node `{note[KEY_NODE]}`")
    if note.get(KEY_LAST_EVENT):
        parts.append(f"pod event {note[KEY_LAST_EVENT]}")
    return ", ".join(parts) if parts else None


def _named_failures(artifact) -> list[str]:
    """The projects a reconcile report names as refused, failed or interrupted."""
    outcomes = artifact.get(REPORT_KEY_OUTCOMES) if isinstance(artifact, dict) else None
    if not isinstance(outcomes, dict):
        return []
    return sorted(p for p, e in outcomes.items() if isinstance(e, dict) and e.get(REPORT_KEY_OUTCOME) in RECONCILE_NAMED_OUTCOMES)


def _outcomes(artifact) -> dict | None:
    """The report's per-project outcomes, or None for a report without them
    (absent, cut short, or not a reconcile's)."""
    outcomes = artifact.get(REPORT_KEY_OUTCOMES) if isinstance(artifact, dict) else None
    return outcomes if isinstance(outcomes, dict) else None


def _whole_pass(artifact: dict) -> bool:
    """An `--all` run that visited every mapped project: its report lists the pool."""
    visited, mapped = artifact.get(REPORT_KEY_VISITED), artifact.get(REPORT_KEY_MAPPED)
    return artifact.get(REPORT_KEY_MODE) == REPORT_MODE_ALL and isinstance(visited, int) and isinstance(mapped, int) and visited == mapped


def _reached(artifact, projects: list[str], applied: bool = False) -> bool:
    """True when the report holds every named project with an outcome that
    means it was held and planned (not busy, not not_reached); with
    `applied`, one that is not a failure either, which is what a run that
    failed elsewhere has to show. A project a whole pass does not list at
    all has left the pool (a stray registration removed, a mapping row
    retired), and counts as dealt with."""
    outcomes = _outcomes(artifact)
    if outcomes is None:
        return False
    whole = _whole_pass(artifact)
    for project in projects:
        entry = outcomes.get(project)
        if entry is None:
            if not whole:
                return False
            continue
        if not isinstance(entry, dict) or entry.get(REPORT_KEY_OUTCOME) in RECONCILE_UNREACHED_OUTCOMES:
            return False
        if applied and entry.get(REPORT_KEY_OUTCOME) in RECONCILE_NAMED_OUTCOMES:
            return False
    return True


def _supersession(job: str, readings: dict[str, dict]) -> str | None:
    """How the superseding job's latest build relates to this job's failed
    one: SUPERSEDED_RECOVERY when a later run reached every project the
    failed build named at the same fleet tree (a failed build's
    pre-input-hash git id is not compared): a pass that held and planned
    them, or a run that failed elsewhere and applied them (a build naming
    none needs a whole pass that passed); SUPERSEDED_SILENCE when it failed
    later on a build that owes a hand step and did not do that (its own note
    is the current story); None otherwise. A later run that never reached
    them (busy, not reached), applied another tree of the same kind, or
    carries the git id against a hashed failure, is no recovery; a later
    failure the next run retries writes no note of its own (unless a project
    persists, and then both stories stand) and silences nothing."""
    other = SUPERSEDED_BY.get(job)
    if not other:
        return None
    mine, theirs = readings.get(job), readings.get(other)
    if not isinstance(mine, dict) or not isinstance(theirs, dict):
        return None
    when, later = parse_iso(mine.get(KEY_FINISHED_AT)), parse_iso(theirs.get(KEY_FINISHED_AT))
    if when is None or later is None or later <= when:
        return None
    passed = bool(theirs.get(KEY_PASSED))
    # What a later failed run is when it did not recover this one: its own
    # note when it owes a hand step, nothing otherwise.
    otherwise = None if passed else (SUPERSEDED_SILENCE if actionable_failure(theirs.get(KEY_ARTIFACT)) else None)
    if _outcomes(mine.get(KEY_ARTIFACT)) is None:
        # A failed build whose report is absent or cut short names no project
        # because nothing can be read, not because nothing failed: a later
        # pass cannot be shown to have reached what it does not name.
        return otherwise
    tree, later_tree = _fleet_tree(mine.get(KEY_ARTIFACT)), _fleet_tree(theirs.get(KEY_ARTIFACT))
    if not tree or not later_tree:
        return otherwise
    legacy = bool(_LEGACY_FLEET_TREE.fullmatch(tree) and _INPUT_HASH_FLEET_TREE.fullmatch(later_tree))
    if not legacy and tree != later_tree:
        # A daily that reached the project at another tree (one it started
        # from before the merge the failed build applied) proves nothing
        # about this one; the same tree from main, or the next merge's own
        # build, does. The one exception is a failed build whose report
        # predates the input hash (a 40-hex git tree id) against a daily
        # that carries the hash: no such daily could match, and it checked
        # out main after that build's merge, so the reach check decides
        # alone. The other way round (an old-kind daily, a new-kind failure)
        # is a daily from before the merge, and proves nothing.
        return otherwise
    named = _named_failures(mine.get(KEY_ARTIFACT))
    if not named:
        # Failed above the projects (busy for its whole budget, a Boskos or
        # mapping fault): nothing was reached, so only a whole pass at this
        # tree has done what it did not.
        return SUPERSEDED_RECOVERY if passed and _whole_pass(theirs.get(KEY_ARTIFACT) or {}) else otherwise
    return SUPERSEDED_RECOVERY if _reached(theirs.get(KEY_ARTIFACT), named, applied=not passed) else otherwise


def _fleet_tree(artifact) -> str | None:
    """The fleet tree a run applied (the report's `fleet_tree`: the hash of the stack's inputs, or the git tree id reports carried before it); None when it carries none."""
    tree = artifact.get(REPORT_KEY_FLEET_TREE) if isinstance(artifact, dict) else None
    return tree if isinstance(tree, str) and tree else None


def superseded_jobs(readings: dict[str, dict], carried: dict | None = None) -> dict[str, dict]:
    """`{job: {build, recovery[, by]}}` for the watched jobs whose latest
    failed build a later build of their superseding job has dealt with; `by`
    is the run a recovery was decided on (build, finished_at, summary,
    passed), what the clear cites. Carried in health.json and handed back as `carried`
    next tick, so the decision sticks for as long as the failed build is the
    job's latest: a tick blind to either job, or a later failing daily, does
    not re-open a retired failure as news. A silence becomes a recovery once
    a later run reaches the projects (a pass, or a run that failed elsewhere
    and applied them), and ends when a later pass does not reach them, or a
    later failing daily neither reaches them nor owes a hand step, and so
    writes no note to stand in (the failure is back in the notes, not as
    news); a new failed build is decided afresh."""
    carried = carried if isinstance(carried, dict) else {}
    latest = runs(readings)
    out = {}
    for job in sorted(set(readings) | set(carried)):
        if job not in SUPERSEDED_BY:
            continue
        reading = readings.get(job)
        if not isinstance(reading, dict):
            # Blind to this job this tick: the decision stands, as an open
            # note's start does, until a reading shows a newer or passed build.
            if isinstance(carried.get(job), dict):
                out[job] = carried[job]
            continue
        if reading.get(KEY_PASSED):
            continue
        build = reading.get(KEY_BUILD)
        before = carried.get(job) if isinstance(carried.get(job), dict) and carried[job].get(SUPERSEDED_KEY_BUILD) == build else None
        ground = _supersession(job, readings)
        if ground is None and before is None:
            continue
        other = SUPERSEDED_BY[job]
        theirs = readings.get(other)
        if ground is None and before is not None and not before.get(SUPERSEDED_KEY_RECOVERY) and isinstance(theirs, dict) and (theirs.get(KEY_PASSED) or not actionable_failure(theirs.get(KEY_ARTIFACT))):
            # The daily that silenced this failure has passed without
            # reaching its projects, or failed again on a build the next run
            # retries: its own note clears or is not written, and the
            # failure it hid is still open.
            continue
        entry = {SUPERSEDED_KEY_BUILD: build, SUPERSEDED_KEY_RECOVERY: bool((before or {}).get(SUPERSEDED_KEY_RECOVERY)) or ground == SUPERSEDED_RECOVERY}
        if ground == SUPERSEDED_RECOVERY:
            run = latest.get(other) or {}
            entry[SUPERSEDED_KEY_BY] = {key: run.get(key) for key in (KEY_BUILD, KEY_FINISHED_AT, KEY_SUMMARY, KEY_PASSED)}
        elif isinstance((before or {}).get(SUPERSEDED_KEY_BY), dict):
            entry[SUPERSEDED_KEY_BY] = before[SUPERSEDED_KEY_BY]
        out[job] = entry
    return out


def evidence(note: dict) -> str:
    if note[KEY_VERDICT] == VERDICT_STALE:
        if not note[KEY_FINISHED_AT]:
            window = f"the {note[KEY_STALE_AFTER_H]}h window cannot be measured" if note.get(KEY_STALE_AFTER_H) is not None else "it cannot be placed in time"
            return f"{note[KEY_LABEL]}: build {note[KEY_BUILD]} finished at a time its finished.json does not give, so {window}"
        return f"{note[KEY_LABEL]}: no finished run since {note[KEY_FINISHED_AT]} ({note[KEY_JOB]} has finished nothing in {note[KEY_STALE_AFTER_H]}h)"
    detail = f": {'; '.join(note[KEY_DETAIL])}" if note.get(KEY_DETAIL) else ""
    if note[KEY_VERDICT] == VERDICT_TOKEN:
        return f"{note[KEY_LABEL]}: build {note[KEY_BUILD]} passed at {note[KEY_FINISHED_AT]}{detail}"
    cause = cause_text(note)
    return f"{note[KEY_LABEL]}: build {note[KEY_BUILD]} failed at {note[KEY_FINISHED_AT]}{detail}" + (f" ({cause})" if cause else "")


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = sub.add_parser("fetch", help="write one <job>.json per watched periodic with a finished build")
    fetch_cmd.add_argument("--out-dir", type=pathlib.Path, required=True)
    fetch_cmd.add_argument("--job", action="append", help="watch only this job (repeatable; default: every watched job)")
    return parser.parse_args(argv)


def main(argv=None, runner=subprocess.run) -> int:
    args = parse_args(argv)
    watched = WATCHED
    if args.job:
        unknown = [job for job in args.job if job not in WATCHED_BY_JOB]
        if unknown:
            print(f"ERROR: not a watched periodic: {', '.join(unknown)}", file=sys.stderr)
            return EXIT_USAGE
        watched = tuple(WATCHED_BY_JOB[job] for job in args.job)
    readings = fetch(args.out_dir, watched, runner=runner)
    for job in sorted(readings):
        reading = readings[job]
        print(f"{job}: build {reading[KEY_BUILD]} {reading[KEY_RESULT] or ('passed' if reading[KEY_PASSED] else 'failed')} at {reading[KEY_FINISHED_AT]}")
    for periodic in watched:
        if periodic.job not in readings:
            print(f"{periodic.job}: no finished build")
    return 0


if __name__ == "__main__":
    sys.exit(main())
