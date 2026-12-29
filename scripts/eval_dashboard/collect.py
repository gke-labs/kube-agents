#!/usr/bin/env python3
"""Collect eval smoke-test runs from Prow build logs into data.json.

The presubmit (hack/ci-eval-pr.sh, run by pull-kube-agents-smoke-test) prints
a final verdict line into the job log, which Prow archives as build-log.txt
next to started.json and finished.json under the lanes' log bucket,
gs://kube-agents-evals-presubmit-logs (runs from before the move sit in
gs://kube-agents-prow), and writes one `Task <name> Result:` block per bench
case to artifacts/eval-grading.log beside it (builds from before the artifact
existed carry the blocks in the log itself). Nothing structured survives the
run, so this collector re-derives structure from those lines and writes the
data.json the dashboard renders.

data.json is a CONTRACT: the renderer and the publisher are built against the
exact shape documented in SCHEMA.md. Changes must be additive optional fields
only, with schema_version bumped on anything else. The additive fields this
collector emits beyond the v1 core: `tasks[].reps` (per-repetition grading
detail, present only when the log carries `rep N:` grading lines),
`runs[].pr_merged` (whether the run's PR had merged at collection time,
resolved best-effort through `gh`), `runs[].tier` / `runs[].job` (which job
produced the run: the presubmit gate, or the nightly periodic below),
`runs[].has_build_log` plus the `runs[].pod_*` trio (how the build ended,
from Prow's podinfo.json -- read only for a build that looks like a lost
pod, below), `runs[].merge_conflict` (below), `runs[].eval_outcome` with
`runs[].not_evaluated` (the suite's own not-evaluated verdict, below) and
`releases[]` (release-candidate eval runs, below).

Three tiers, one schema. The presubmit (pull-kube-agents-smoke-test) runs the
gate matrix on every pull request; the nightly periodic
(ci-kube-agents-eval-nightly, EVAL_TIER=nightly in the same script) runs the
full catalogue against main once a day, with no pull request. Both archive
the same artifact layout, so both parse through build_run; the tier travels
on the run so every consumer can keep the nightly out of the gate's verdicts
(tiers.py). Prow's build ids are one global, start-ordered sequence, so the
newest presubmit id sits far above every nightly id and a shared watermark
would skip every night: each source keeps its own. The GitLab lane
(pull-kube-agents-smoke-test-gitlab, --gitlab-pr-glob) is a third source of
the same shape as the presubmit's -- pull-request builds, read through the
job's directory index -- tagged tier `gitlab` with a watermark of its own,
for the same reason: it runs rarely, so its newest id sits far below the
presubmit's.

A build whose node went NotReady mid-run (2026-09-11: twelve runs on five
nodes, #1478) leaves finished.json (`failure`), podinfo.json and no
build-log.txt at all; it lands here as a zero-task FAILURE of any duration
and is indistinguishable from a clone failure without the pod's last event.
So when a build has no build log, or concluded FAILURE with no tasks,
podinfo.json is read as well -- one extra object per such build, none for a
build that ran -- and the pod's phase, node and last event are recorded.

A pull request that will not merge into main leaves the same zero-task
FAILURE (2026-09-15: #1569, #1572, #1575, reported as an infrastructure
degradation; #1608). clone-records.json is read for those builds too, and
`merge_conflict` says which of the two it was.

A run the suite could not evaluate -- an admitted case, or every case, lost
every repetition to infrastructure -- ends with the same `PR Smoke Test
Evaluation Failed` anchors on its final line, with `NOT EVALUATED` between
them, and `outcome: not_evaluated` in the `eval-verdict.json` that
`bench-gate suite` wrote into the job's artifacts (hack/ci-eval-pr.sh,
announce_suite_verdict). The line alone is not trusted: for a build whose
final line carries the marker, that one artifact is read as well, and only
when its `outcome` agrees and it names at least one case id under
`not_evaluated` does the run carry `eval_outcome: "not_evaluated"` and those
ids -- the same double check the script makes before it prints the marker,
plus the list: the suite names every gradable case or the admitted ones it
lost on that shape (scoring.py, grade_suite), both non-empty, so an artifact
with the outcome word and no usable id is hand-written or corrupted, and
recording it would headline "0 gate cases lost". The same outcome word and marker also end an
inject-lane run whose every case was set aside as not graded on its
transport (scoring.py, `nothing_gradable`): that artifact names nothing
under `not_evaluated` and the cases under `not_graded`, and the script's
final line says so instead of naming infrastructure. Nothing was lost on
such a run and a retest would not change it, so the collector keeps it on
the plain RED (graded_nothing, with a note on stderr) rather than recording
an infrastructure loss the pages would tell the author to retest; a lane
for that shape is the next-mode view's (#2008). `eval_verdict` stays `RED`
in every case, so a reader of that field alone keeps working; the consumers
that tell a not-evaluated run from a red one (classify.py, gate_comment.py)
read `eval_outcome`.

A red run (final line `Failed`, no `NOT EVALUATED`) reads the same artifact
for one thing: the rungs of its blocking cases (`cases[].rung` where
`blocking` is true), recorded as `runs[].eval_red_rungs`, integers sorted and
once each, never the case ids. gate_comment.py tells a judged regression
(rung 6 alone) from an absolute check by it. A missing or malformed
artifact, or one naming no blocking case, leaves the field out, and the run
reads as before.

Release candidates are collected separately and land in `releases[]`, never
in `runs[]`. post-kube-agents-eval-rc drives the same hack/ci-eval-pr.sh, so
its build log parses identically -- but a candidate is judged against main's
window rather than added to it (hack/ci-eval-pr.sh:1998: "the baseline store
is read, never written"), and folding an RC into runs[] would feed it to
build_cases and move the pass rates the candidate is being measured against.

Sources:
  --nightly-prefix  Prow's log prefix for the nightly periodic,
              gs://<bucket>/logs/<job>/: for a periodic that prefix IS the
              directory index -- one directory per build plus a
              `latest-build.txt` this collector ignores -- so one `gcloud storage
              ls` of it names every build. Given without a value it is the
              live nightly's prefix (DEFAULT_NIGHTLY_PREFIX); omitted, no
              nightly scan happens. A prefix that does not list is read
              three ways. One that holds no objects (gcloud: "matched no
              objects") is a job that has not run there yet -- before its
              first night, or after its bucket moved -- and is a note and
              no nightly runs this scan whether or not a night is on
              record, not the refusal line below: the nightly is evidence
              beside the gate, and a missing night must not stop the gate's
              dashboard from publishing (a prefix emptied or mistyped reads
              the same way, and shows as "no night" on the digest and the
              Nightly page instead). Any other failure with no night on
              record is the same note. Once a night is on record, any other
              failure IS the refusal line: a stall, not an absent job.
  --nightly-job  the job name recorded on nightly runs (`runs[].job`);
              defaults to the prefix's last path segment.
  --nightly-writers-prefix  the same, for the nightly's writers periodic
              (a night split across jobs; nightly.py joins the
              builds into one night). Given without a value it is
              DEFAULT_NIGHTLY_WRITERS_PREFIX; omitted, no writers scan. It
              is read the three ways above against a watermark of its own,
              so until a writers build is on record a listing failure other
              than a hang is a note, and its job is always the prefix's
              last segment. nightly.py files a run as the writers part only
              under DEFAULT_NIGHTLY_WRITERS_JOB, so a prefix ending in any
              other job is collected but reported as the main part, and is
              warned about. Among --nightly-prefix and the part flags, each
              job and each prefix is listed once, under the first flag that
              names it, --nightly-prefix first: a part flag naming a job or
              a prefix an earlier flag already lists is warned about and not
              read (a trailing `/` does not make a prefix another one).
  --nightly-main-b-prefix  the same, for the periodic that runs the
              main part's main-b shard (EVAL_NIGHTLY_PART=main-b; the main
              job runs main-a). Given without a value it is
              DEFAULT_NIGHTLY_MAIN_B_PREFIX; read, watermarked and warned
              about as the writers prefix is, against
              DEFAULT_NIGHTLY_MAIN_B_JOB.
  --nightly-main-c-prefix, --nightly-main-d-prefix, --nightly-main-e-prefix
              the same, for the periodics that run the main part's other
              shards (EVAL_NIGHTLY_PART=main-c, main-d, main-e); read,
              watermarked and warned about as the main-b prefix is, against
              DEFAULT_NIGHTLY_MAIN_C_JOB, _D_JOB and _E_JOB.
  --nightly-writers-b-prefix, --nightly-writers-c-prefix  the same, for
              the two periodics that run the writers part's second and
              third thirds (EVAL_NIGHTLY_PART=writers-b and writers-c; the
              writers job runs writers-a). Given without a value they are
              DEFAULT_NIGHTLY_WRITERS_B_PREFIX and
              DEFAULT_NIGHTLY_WRITERS_C_PREFIX; read, watermarked and warned
              about as the writers prefix is, against
              DEFAULT_NIGHTLY_WRITERS_B_JOB and DEFAULT_NIGHTLY_WRITERS_C_JOB.
  --index-prefix  Prow's per-job directory index, gs://<bucket>/pr-logs/
              directory/<job>/: one small `<build_id>.txt` object per build
              holding the gs:// path of that build's directory (plus a
              `latest-build.txt` this collector ignores). One `gcloud storage ls`
              of the prefix names every build the job ever ran in seconds,
              however many PRs the archive spans, so this is how an
              incremental scan discovers what is new: list the index once,
              keep the ids above the watermark, read those pointers, then
              read the builds. Defaults to the index derived from each
              --pr-glob's bucket and job; an empty string disables it. It
              changes how a --pr-glob scan discovers builds, not whether
              one happens: --pr-glob is still what asks for a GCS scan, and
              --merge-with alone still recomputes without touching the
              bucket.
  --pr-glob   gs:// glob(s) of Prow build directories (read-only; requires
              gcloud on PATH). Repeatable. One `gcloud storage ls` of a whole-archive
              glob walks every PR directory and grows with the archive (past
              the per-call timeout at ~1700 builds), so the glob itself is
              listed only for a cold sweep -- no watermark; with a watermark
              the index above is listed instead.
  --from-dir  a local directory whose immediate subdirectories each hold a
              build's build-log.txt / started.json / finished.json -- the
              offline path the unit tests use.
  --rc-glob / --rc-from-dir
              the same two shapes, for the release-candidate job. Bounded to
              the newest --rc-limit builds rather than by a watermark: RC
              runs are cut per staging promotion, so there are few of them.
              --merge-with still applies -- a recorded release is final, so
              the prior file's releases are carried forward and only the
              build ids it does not cover are read.

Incremental mode (what the 15-minute refresh job runs):
  --merge-with  a previously written data.json (local path or gs:// URL).
              Its runs are carried over verbatim, the GCS scan skips every
              build at or below the newest build id already on record, and
              cases/coverage are recomputed from the merged run list. The
              cold sweep is ~3 gcloud storage calls per archived build (READ_WORKERS
              at a time) -- tens of minutes over two weeks of history -- so
              a periodic job MUST ride this watermark. Prow build ids are
              monotonic in START order, not finish order, so a build still
              in flight when a later, shorter build gets recorded would sit
              below the watermark forever; the prior file's pending_builds
              list is how those get back in: every listed-but-unrecorded
              build rides it and is re-read on the next scan regardless of
              the watermark, until it finishes or PENDING_RETRY_DAYS passes.
              A missing, unreadable or implausible prior file is a warning
              that degrades to a fresh sweep bounded by --since-days
              (default 14 in that case), never a crash: the first armed
              run has no prior file at all.
  --since-days  skip GCS builds whose started.json is older than N days.
              Costs one probe read per candidate build and saves the other
              two; the watermark filter above is free and runs first.

A failed or timed-out listing -- index or glob -- is a `warning: gcloud storage ls
... failed` line and an otherwise well-formed document with nothing new;
the refresh workflow greps for that line and refuses to publish, so a
stalled archive is never republished under a fresh generated_at.

Builds with no finished.json are still running (or never finished uploading)
and are skipped. Everything else is parsed best-effort: a truncated log
yields a partial run, an unparseable build is skipped with a warning, and a
task name with no bench/tasks/<name>/task.yaml on the current checkout (a
historical, since-renamed case) gets domain "unknown" rather than a crash.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import re
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

try:
    from . import links, nightly, tiers
    from .storm_text import clip_spans, split_marks
except ImportError:  # run as a script: python3 scripts/eval_dashboard/collect.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import links
    import nightly
    import tiers
    from storm_text import clip_spans, split_marks
try:
    import eval_rosters
except ImportError:  # run as a script: scripts/ is not on sys.path yet
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    import eval_rosters

SCHEMA_VERSION = 1

# The nightly periodic (oss-test-infra: ci-kube-agents-eval-nightly, the
# EVAL_TIER=nightly companion of the presubmit, on spec.mode next like it)
# and where Prow archives it.
# A periodic's log prefix holds one directory per build and a
# latest-build.txt, so listing it is the directory index; there is no
# pointer object to follow. The bucket is the nightly's own, not the
# cluster default gs://kube-agents-prow (the presubmit has its own as well,
# and the RC lane moves from the cluster default into that one, under
# logs/): the nightly runs as an identity that cannot write that one (night one
# died in initupload on a 403), so its job overrides the bucket and
# github-actions@kube-agents-prow reads it as objectViewer. Only the bucket
# differs; Prow's path strategy still puts a periodic under logs/<job>/.
DEFAULT_NIGHTLY_JOB = "ci-kube-agents-eval-nightly"
NIGHTLY_LOGS_ROOT = "gs://kube-agents-evals-nightly-logs/logs"
DEFAULT_NIGHTLY_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_JOB}/"
# The nightly's writers periodic when a night is split across pool
# projects (#2467): the cases that request a pull request, on a project of
# their own, logging to the same bucket. Its runs are tier `nightly` too,
# told apart by their job (nightly.py, NIGHTLY_WRITERS_JOB), and it keeps a
# watermark of its own: both jobs start at 00:00 UTC, and the shorter
# writers build, recorded first, must not lift the main job's watermark
# over a main build the listing has not named yet.
DEFAULT_NIGHTLY_WRITERS_JOB = "ci-kube-agents-eval-nightly-writers"
DEFAULT_NIGHTLY_WRITERS_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_WRITERS_JOB}/"
# The nightly's third periodic when the main part runs as shards
# (#3384, #4238): the main job keeps its name and runs main-a, this one runs
# main-b. Told apart and watermarked as the writers job is
# (nightly.py, NIGHTLY_MAIN_B_JOB).
DEFAULT_NIGHTLY_MAIN_B_JOB = "ci-kube-agents-eval-nightly-main-b"
DEFAULT_NIGHTLY_MAIN_B_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_MAIN_B_JOB}/"
# The main part's other shards (#4238), told apart and watermarked as main-b
# is (nightly.py, NIGHTLY_MAIN_C_JOB, NIGHTLY_MAIN_D_JOB, NIGHTLY_MAIN_E_JOB).
DEFAULT_NIGHTLY_MAIN_C_JOB = "ci-kube-agents-eval-nightly-main-c"
DEFAULT_NIGHTLY_MAIN_C_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_MAIN_C_JOB}/"
DEFAULT_NIGHTLY_MAIN_D_JOB = "ci-kube-agents-eval-nightly-main-d"
DEFAULT_NIGHTLY_MAIN_D_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_MAIN_D_JOB}/"
DEFAULT_NIGHTLY_MAIN_E_JOB = "ci-kube-agents-eval-nightly-main-e"
DEFAULT_NIGHTLY_MAIN_E_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_MAIN_E_JOB}/"
# The writers part's other two periodics when it runs as
# three thirds (#4238): the writers job keeps its name and runs writers-a,
# these two run writers-b and writers-c. Told apart and watermarked as the
# writers job is (nightly.py, NIGHTLY_WRITERS_B_JOB, NIGHTLY_WRITERS_C_JOB).
DEFAULT_NIGHTLY_WRITERS_B_JOB = "ci-kube-agents-eval-nightly-writers-b"
DEFAULT_NIGHTLY_WRITERS_B_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_WRITERS_B_JOB}/"
DEFAULT_NIGHTLY_WRITERS_C_JOB = "ci-kube-agents-eval-nightly-writers-c"
DEFAULT_NIGHTLY_WRITERS_C_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_NIGHTLY_WRITERS_C_JOB}/"
# The GitLab lane's nightly (kube-agents#2832): the lane's list once a night,
# archived as a periodic beside the GitHub nightly, tier gitlab, pr null.
DEFAULT_GITLAB_NIGHTLY_JOB = "ci-kube-agents-eval-nightly-gitlab"
DEFAULT_GITLAB_NIGHTLY_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{DEFAULT_GITLAB_NIGHTLY_JOB}/"
# The Slack lane's nightly (oss-test-infra: ci-kube-agents-eval-nightly-slack)
# writes the night's Slack overhead (hack/slack-lane/overhead.py) into its
# artifacts; slack_overheads_from_gcs reads the newest SLACK_OVERHEAD_NIGHTS of
# them into data.json's slack_overhead (SCHEMA.md), which nightly.py turns into
# each case's estimated end-to-end Slack time (slack_estimate.py). Read only
# with --slack-lane-prefix, and carried forward from --merge-with's file.
SLACK_LANE_JOB = "ci-kube-agents-eval-nightly-slack"
SLACK_LANE_PREFIX = f"{NIGHTLY_LOGS_ROOT}/{SLACK_LANE_JOB}/"
SLACK_OVERHEAD_FILE = "artifacts/slack-lane/slack-overhead.json"
SLACK_OVERHEAD_NIGHTS = 14
SLACK_OVERHEAD_KEYS = ("delivery_lag_s", "post_s", "first_ack_p50_s", "first_ack_p95_s")
# Where Prow's Spyglass shows a build directory (links.py).
SPYGLASS_VIEW = links.SPYGLASS_VIEW
# What `gcloud storage ls` says about a prefix that exists but holds nothing
# yet ("One or more URLs matched no objects."), as distinct from a bucket or
# a grant failing (a 403, a bucket "not found: 404", a timeout): the
# nightly's prefix reads that way from the day its bucket moves until the
# first night lands there. `cat` and `cp` say "matched no objects or files"
# of an absent object, so the one phrase covers every verb.
_NO_OBJECTS = re.compile(r"matched no objects")
# What a build's job is called, read from the build directory's URL: the
# segment before the build id, for a presubmit
# (.../pull/<org_repo>/<pr>/<job>/<build>/) and a periodic
# (.../logs/<job>/<build>/) alike. A --from-dir build has no URL and no job.
_JOB_IN_PATH = re.compile(r"/(?P<job>[^/]+)/\d+/?$")
# What a commit id looks like, and how much of one runs[].head_sha keeps.
_SHA_SHAPE = re.compile(r"^[0-9a-f]{7,40}$")
HEAD_SHA_CHARS = 7
# started.json's `repos` maps "org/repo" to "<base ref>:<base sha>,<pr>:<head sha>,...";
# the first segment names the main commit the run was built on.
STARTED_REPOS_KEY = "repos"
REPOS_SEGMENT_SEP = ","
REPOS_REF_SEP = ":"
# The validated-capabilities lane's record (validated_capabilities.py), with --validated-capabilities.
VALIDATED_FIELD = "validated_capabilities"

# The shape of a Prow presubmit build-directory glob,
# gs://<bucket>/pr-logs/pull/<org_repo>/<pr or *>/<job>/*, from which the
# job's directory index is derived: <root>/directory/<job>/. Prow keeps that
# index as one `<build_id>.txt` object per build holding the gs:// path of
# the build's directory. Listing it is one flat prefix (~3 s at 1700 builds)
# where the glob is a walk of every PR directory (past GCLOUD_TIMEOUT_S at
# the same size).
_PR_GLOB_SHAPE = re.compile(
    r"^(?P<root>gs://[^/]+/pr-logs)/pull/[^/]+/[^/]+/(?P<job>[^/*]+)/\*$"
)
INDEX_DIRECTORY_SEGMENT = "directory"

# The suffix of a per-build pointer in the index. `latest-build.txt` shares
# it and is skipped because its stem is not a build id.
INDEX_POINTER_SUFFIX = ".txt"

# What a pointer must start with to be followed, and how much of one that
# does not is quoted in the warning.
GS_SCHEME = links.GS_SCHEME
POINTER_EXCERPT_CHARS = 80

# What separates the segments of a gs:// path. A prefix names one place in the
# bucket with or without a trailing one.
GS_PATH_SEPARATOR = "/"

# Every bucket read is `gcloud storage ls` or `gcloud storage cat` through
# this binary (--gcloud overrides it; the tests point it at a fake).
DEFAULT_GCLOUD = "gcloud"
STORAGE_GROUP = "storage"
# Ceiling on one gcloud storage call. A listing or read past it is reported as timed
# out and the sweep carries on without it; the refresh workflow's budget must
# stay larger than this.
GCLOUD_TIMEOUT_S = 300

# Concurrent gcloud storage reads while resolving index pointers and reading builds.
# One build is ~3 sequential reads of a second or two each, so eight workers
# bring a 150-build catch-up from ~10 minutes to well under two, within the
# refresh workflow's collect budget, without hammering the bucket. Output
# order does not depend on completion order: results come back in build-id
# order.
READ_WORKERS = 8

# Cap on the free-text reason kept from a per-repetition grading line. Fail
# reasons quote whole grader checklists and run past 1000 chars; the dashboard
# needs a tooltip-sized excerpt, not the full transcript, and the cap keeps a
# pathological line from bloating data.json.
REP_REASON_MAX_CHARS = 300

# Cap on the agent's report excerpt kept from a `rep N report:` line. The gate
# (bench/kube_agents_bench/gate.py, REPORT_EXCERPT_MAX_CHARS) already cuts
# the line to this many characters; the cap here is the belt for a foreign
# or hand-edited log.
REP_EXCERPT_MAX_CHARS = 300

# The literal hack/ci-eval-pr.sh stamps on a repetition it excluded as an
# infrastructure failure. The `infra` verdict token on the grading line is the
# primary signal; the marker is the fallback for lines that carry the literal
# under another token.
INFRA_FAILURE_MARKER = "KUBE_AGENTS_INFRA_FAILURE"

# Prow's podinfo.json: `{"pod": <v1.Pod>, "events": [<v1.Event>]}`, uploaded
# by crier when the pod is done. Read only for a build with no build-log.txt
# or a zero-task FAILURE (module docstring); the three keys below are what
# the health adjudicator needs to tell a lost pod from a clone failure.
PODINFO_FILE = "podinfo.json"
BUILD_LOG_FILE = "build-log.txt"
# The grading detail hack/ci-eval-pr.sh keeps out of the job log
# (EVAL_GRADING_LOG there): the `Task <name> Result:` blocks with their
# `rep N:` lines, and `bench-gate suite`'s table with its pass-rate line.
# Read for every build and parsed ahead of build-log.txt, whose final verdict
# line closes the grading; a build from before the file existed parses as it
# always did.
EVAL_GRADING_FILE = "artifacts/eval-grading.log"
# Buckets Deck has no read on (links.py): the smoke lanes' and the
# nightly's. A run read from one records its directory (runs[].gcs_base)
# and the pages, the health bot and the nightly issues link the Cloud
# Console instead. A run in any other bucket keeps the Spyglass link, which
# still renders it.
PRIVATE_LOG_BUCKETS = links.PRIVATE_LOG_BUCKETS
# The suite's own verdict, written by `bench-gate suite --json-out` into
# the job's artifacts and uploaded by Prow beside the log (module
# docstring). Read only for a build whose final line carries the marker
# between its anchors -- one extra object for those builds, none for any
# other -- and honoured only when its `outcome` is the word below, which is
# scoring.py's SUITE_OUTCOME_NOT_EVALUATED and hack/ci-eval-pr.sh's
# EVAL_VERDICT_OUTCOME_NOT_EVALUATED.
EVAL_VERDICT_FILE = "artifacts/eval-verdict.json"
NOT_EVALUATED_MARKER = "NOT EVALUATED"
EVAL_OUTCOME_NOT_EVALUATED = "not_evaluated"
# A red suite's outcome word in eval-verdict.json (scoring.py's SUITE_OUTCOME_RED),
# its per-case records, and the runs[] field the blocking cases' rungs land in.
EVAL_OUTCOME_RED = "red"
EVAL_CASES_KEY = "cases"
RED_RUNGS_KEY = "eval_red_rungs"
# The rungs scoring.py's Rung enum has (1-6) and room for a few more; an
# integer outside this is not the suite's and is dropped.
MAX_RUNG = 20
# The artifact's two lists (scoring.py, SuiteVerdict.to_dict). Two writers
# share the outcome word: weather that took an admitted case or every case
# names the lost cases under `not_evaluated`; an inject-lane run whose every
# case was set aside as not graded on its transport names nothing there and
# the cases under `not_graded`. hack/ci-eval-pr.sh's announce_suite_verdict
# tells them apart on the two lists before it prints its final line, and
# graded_nothing() below is that test; only the first shape is recorded.
NOT_EVALUATED_KEY = "not_evaluated"
NOT_GRADED_KEY = "not_graded"
# The artifact is written by the checkout under test, so its `not_evaluated[]`
# strings are the pull request's to choose, and they end up in backticks in
# the comment the health bot posts. Only a string shaped like a case id is
# kept -- the case-id grammar SCHEMA.md states for the pages (`caseIdRe` in
# template/pages.js): the charset a `bench/tasks/<id>` directory name draws
# from, with no whitespace, no backtick and no `@`, at most 80 characters, so
# an id the pages link is one the collector keeps -- and the list is cut at
# the size a suite could name; the rest is dropped as malformed detail, the
# way a non-string entry already is. Same idea as the log parser's `\S+`
# task names. Matched with
# `fullmatch`: a `$` anchor under `match` admits one trailing newline.
_CASE_ID_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
NOT_EVALUATED_MAX_CASES = 64
# Prow's clone-records.json: `[{refs, commands[], failed}]`. Read for the
# zero-task FAILURE builds, to separate a pull request that would not merge
# into its base from a setup crash.
CLONE_RECORDS_FILE = "clone-records.json"
# The clonerefs command that merges the pull request into the base ref.
# Spaced: an unspaced needle also matches a path ending in "git".
CLONE_MERGE_COMMAND = " git merge "
# git prints it once per conflicted path. Required, because a merge can also
# fail on a full disk or a broken workspace -- a build-cluster outage, which
# must stay a setup death rather than being charged to the author.
CLONE_CONFLICT_MARKER = "CONFLICT"
# Prow's uploader container. A pod the kubelet stopped reporting on is
# frozen with its sidecar `running`, and nothing ever uploaded a log; every
# other sidecar state means a log exists somewhere -- `terminated` uploaded
# it on the way out, `waiting` means the clone stage failed and initupload
# wrote it -- so a missing log is then a failed read, not a lost pod.
SIDECAR_CONTAINER = "sidecar"
CONTAINER_RUNNING = "running"
# The build log is the largest object read; a transient gcloud storage failure on it
# alone would otherwise look exactly like a pod that never uploaded one.
LOG_READ_ATTEMPTS = 2
# The verdict artifact gets the same second attempt: a transient miss on it
# would otherwise record a not-evaluated run as the hard red for good, since
# a recorded build is never re-read.
VERDICT_READ_ATTEMPTS = LOG_READ_ATTEMPTS
# Prow's job verdict for a failed build, as finished.json spells it (also
# seen lowercase in the wild; compared case-insensitively).
FINISHED_FAILURE = "FAILURE"

# runs[].pr_merged is resolved against this repository. The collector only
# reads this repo's Prow archive (the --pr-glob defaults in the CI scripts),
# so the repo is a constant rather than a flag.
GH_PR_REPO = "gke-labs/kube-agents"

# Ceiling on one `gh pr view`; past it that PR's pr_merged degrades to null.
GH_TIMEOUT_S = 60

# pr_merged is resolved (and re-resolved, for a run carrying false/null from
# an earlier collection) only while the run's build started within this
# window -- the depth the dashboard displays. It is what bounds the gh spend
# of one collect however large the archive grows: without it a full sweep
# would pay one gh call per distinct PR ever archived. Older runs keep the
# value they carry, or get null without a call. true is terminal and is never
# re-asked at any age.
PR_MERGED_WINDOW_DAYS = 14

# The sweep bound a degraded --merge-with falls back to when the prior file
# is missing or unusable. Two weeks matches the depth the dashboard displays;
# unbounded would mean re-reading every archived build ever.
DEGRADED_SINCE_DAYS = 14.0

# How long a listed-but-unfinished build stays on pending_builds before the
# scan stops re-reading it. Prow's job deadline caps a real run at a few
# hours, and 2 days of retries also rides out a transiently unreadable
# finished.json; a build still unfinished after that is a pod that died
# without uploading, and dropping it is what keeps the retry list -- and the
# reads it costs every sweep -- bounded.
PENDING_RETRY_DAYS = 2.0

# How many release-candidate builds the RC sweep reads, newest first. The RC
# job has no incremental watermark (see the module docstring), so this is the
# only thing bounding its cost as the archive grows: one promotion a day for
# a year is 365 build dirs at ~3 serial gcloud storage reads each.
RC_RELEASES_MAX = 20

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
TASKS_DIR = REPO_ROOT / "bench" / "tasks"
DOMAINS_YAML = REPO_ROOT / "docs" / "designs" / "domains.yaml"

# One line per evaluated case, printed by hack/ci-eval-pr.sh. Observed shapes:
#   Task reliability-pdb-probe Result: [PASSED] exact checks green; \
#       OutcomeValidity recorded: 1.0 (Duration: 182s)
#   Task capacity-pinned-pool-probe Result: [FAILED] \
#       VerificationCorrectness=0.0 (floor 1.0) | \
#       OutcomeValidity recorded: 0.0 (Duration: 129s)
#   Task compliance-rbac-overgrant Result: [RESOURCE_PREPARATION_FAILED] \
#       Infrastructure setup/teardown or agent transport error (Duration: 41s)
# and, since the multi-repetition eval (2026-08-28; parallel fan-out
# 2026-08-31 -- both print the same verdict and grading lines):
#   Task reliability-pdb-probe Result: [PASSED] passed all 3 repetitions
#   Task upgrades-lagging-master-probe Result: [UNSTABLE] passed 2 of 3 \
#       repetitions (not admitted, so it cannot collapse)
#   Task security-overgrant-probe Result: [FAILED] repetition 3: <reason>
_TASK_LINE = re.compile(
    r"^Task (?P<name>\S+) Result: "
    r"\[(?P<verdict>PASSED|FAILED|UNSTABLE|RESOURCE_PREPARATION_FAILED)\]"
    r"(?P<rest>.*)$"
)
# One line per graded repetition, indented under its `Task <name> Result:`
# line; serial and parallel fan-out runs print the same grading block.
# Observed verdict tokens: pass, fail, infra, blocked. The reason may itself
# contain ` -- `, so only the first separator splits verdict from reason.
#   rep 2: fail -- VerificationCorrectness=0.5 (floor 1.0) -- <check>: ... \
#       [OutcomeScore=0.5 OutcomeValidity=0.8 ToolInvocation=0.0]
# The verdict class is wider than the observed tokens on purpose: a token
# this collector has never seen must still match, so it can grade as fail
# rather than silently vanish from reps[].
_REP_LINE = re.compile(
    r"^\s+rep (?P<n>\d+): (?P<verdict>[A-Za-z0-9_-]+)(?: -- (?P<rest>.*))?$"
)
# The agent's own words: one optional line right under a repetition's grading
# line, printed by `bench-gate case` (since 2026-09-15) for a repetition that
# did not pass and whose report was not empty -- the first 300 characters of
# the final report, whitespace collapsed, `<` dropped, an ellipsis where it
# was cut. Its own shape, `rep N report:`, so `_REP_LINE` never matches it.
#   rep 2 report: I looked for a pool named pinned-inference-pool and found ...
_REP_REPORT_LINE = re.compile(r"^\s+rep (?P<n>\d+) report: (?P<text>.*)$")
# How long a repetition took: one optional line right under a repetition's
# grading line, printed by `bench-gate case` with each value it knows, one
# decimal each. Kept: `agent_s` the agent run's wall clock
# (results.json's `latency`: no provisioning, verification or judge in it),
# `turn1_s` the opening chat turn (on the inject transport, the opening task
# to its terminal). The line can also carry `llm_s`, the seconds the model
# calls of the run's opening turn and workers took, which is not collected: it is not in `_REP_TIMING_KEYS`,
# and an unknown key is skipped. Its own shape, `rep N timing:`, so
# `_REP_LINE` never matches it.
#   rep 2 timing: agent_s=143.2 turn1_s=6.4 llm_s=61.0
_REP_TIMING_LINE = re.compile(r"^\s+rep (?P<n>\d+) timing: (?P<fields>.*)$")
_REP_TIMING_KEYS = ("agent_s", "turn1_s")
# What a repetition billed: one optional line right under its timing line,
# printed by `bench-gate case` with each count the record carried
# (results.json's top-level `tokens.input`, `tokens.output`, `tokens.total`),
# plus `partial=1` when the record says the counts are short (the inject
# transport's `tokens.usage_partial`, a worker in `tokens.workers.unbilled`,
# or `tokens.workers` null: the run delegated and no worker was billed).
# After `total` come `cached`, `cache_write` and `reasoning` when the
# record's `input` excludes cache reads (the api transport with the front
# door's session row read; never the inject transport), absent otherwise and
# on every line printed before they existed.
# Its own shape, `rep N tokens:`, so `_REP_LINE` never matches it.
#   rep 2 tokens: input=60468 output=79 total=60547 partial=1
#   rep 1 tokens: input=10 output=672 total=135281 cached=125204 cache_write=9395 reasoning=0
_REP_TOKENS_LINE = re.compile(r"^\s+rep (?P<n>\d+) tokens: (?P<fields>.*)$")
_REP_TOKENS_KEYS = ("input", "output", "total")
_REP_TOKENS_SPLIT_KEYS = ("cached", "cache_write", "reasoning")
_REP_TOKENS_PARTIAL = "partial=1"
# The shape of the reply the run delivered: one optional line under the
# tokens line, printed by `bench-gate case` from the harness's shape.json
# (bench/kube_agents_bench/chat_shape.py): `opens_on_verdict` and `apology`
# as 1 or 0, then three counts. Reported, never graded. Its own shape,
# `rep N shape:`, so `_REP_LINE` never matches it.
#   rep 2 shape: opens_on_verdict=1 apology=0 bot_messages=2 words_before_answer=0 answer_words=48
_REP_SHAPE_LINE = re.compile(r"^\s+rep (?P<n>\d+) shape: (?P<fields>.*)$")
_REP_SHAPE_FLAGS = ("opens_on_verdict", "apology")
_REP_SHAPE_COUNTS = ("bot_messages", "words_before_answer", "answer_words")
# Longer than any real count, and far inside int()'s digit limit, which a
# forged line would otherwise trip.
_REP_SHAPE_MAX_DIGITS = 9
# The bracketed per-rep score dump ending most grading lines: structured
# metrics, not reason text.
_REP_SCORES_TAIL = re.compile(r"\s*\[OutcomeScore=[^\]]*\]\s*$")
_OUTCOME_VALIDITY = re.compile(r"OutcomeValidity recorded:\s*([0-9]*\.?[0-9]+)")
_DURATION = re.compile(r"\(Duration:\s*(\d+)s\)")
_LEASE = re.compile(r"Successfully leased project:\s*(\S+)")
# `=== [ts] PR Smoke Test Evaluation Succeeded (Total Duration: 383s) ===` or
# `❌ [ts] PR Smoke Test Evaluation Failed for tasks: a b (Total Duration: 5793s)`
_FINAL_VERDICT = re.compile(
    r"PR Smoke Test Evaluation (?P<verdict>Succeeded|Failed)"
    r".*\(Total Duration:\s*(?P<duration>\d+)s\)"
)

# The release-candidate banner hack/ci-eval-rc.sh prints once per run, between
# two rules of `=`:
#   🏷️ RELEASE CANDIDATE EVAL
#   Candidate:   staging_2609092307_0707070 (0707070707070707070707070707070707070707)
#   Tier:        nightly
#   Verdict:     GREEN (GREEN promotes this candidate to staging)
#   Artifacts:   https://oss.gprow.dev/view/gs/kube-agents-prow/logs/<job>/<build>
# The Artifacts line is the Console's bucket browser instead for a build in a
# private bucket (links.py); either way it is one token, taken as it is. It
# is absent when the driver ran outside Prow (no JOB_NAME or BUILD_ID), so it
# is optional here. The whole banner is absent when the
# driver exited on one of its early guards, which build_release reports as a
# release with no verdict rather than dropping -- a resolver that has been
# broken for a month must not read as a month with no releases.
#
# Anchored at the end of the line on purpose: hack/resolve-rc-target.sh
# prints its own "🏷️ RELEASE CANDIDATE EVAL TARGET" banner earlier in the
# same log, and a substring match would open the block on that one instead.
_RC_BANNER = re.compile(r"RELEASE CANDIDATE EVAL$")
_RC_CANDIDATE = re.compile(r"^Candidate:\s+(?P<tag>\S+)\s+\((?P<sha>[0-9a-fA-F]{7,40})\)\s*$")
_RC_TIER = re.compile(r"^Tier:\s+(?P<tier>\S+)\s*$")
_RC_VERDICT = re.compile(r"^Verdict:\s+(?P<verdict>GREEN|RED|NOT RUN)\b")
_RC_ARTIFACTS = re.compile(r"^Artifacts:\s+(?P<url>\S+)\s*$")
# bench-gate's aggregate line, printed into the log by `bench-gate suite` and
# also written to eval-verdict.md. Two shapes, per gate.py's _markdown:
#   Admitted-case pass rate: 90.0% (no baseline at the current version key -- advisory)
#   Admitted-case pass rate: 90.0% (main: 92.5%, margin -2.5%)
_ADMITTED_RATE = re.compile(
    r"^Admitted-case pass rate: (?P<rate>-?[0-9.]+)%"
    r"(?:\s*\(main:\s*(?P<baseline>-?[0-9.]+)%,\s*margin\s*(?P<margin>-?[0-9.]+)%\))?"
)

# hack/ci-eval-pr.sh's line for a case the inject lane drops from the matrix
# before the fan-out (hack/eval/inject-lane-exclusions.txt). A next-mode
# nightly never records those cases, so the run carries their names
# (`lane_excluded`) and nightly.py does not count them as missing.
_LANE_EXCLUDED = re.compile(r"^AGENT_TRANSPORT=\S+: (?P<name>\S+) leaves the matrix -- excluded on this lane")

_RESULT_BY_VERDICT = {
    "PASSED": "pass",
    "FAILED": "fail",
    # A multi-repetition case that passed some but not all graded reps. Not a
    # clean pass, so it grades as fail here; reps[] carries the split, and the
    # schema's result vocabulary (pass|fail|infra) stays closed.
    "UNSTABLE": "fail",
    # Infrastructure (resource prep, teardown, agent transport) failed before
    # the case could be graded; the case is skipped, not failed.
    "RESOURCE_PREPARATION_FAILED": "infra",
}

# Per-rep verdict tokens map the same way: pass and infra verbatim, and
# everything else -- fail, blocked (an inadmissible record, e.g. an empty
# trajectory), or a token this collector has never seen -- grades as fail.
_REP_RESULT_BY_VERDICT = {"pass": "pass", "infra": "infra"}

# The final verdict line's word, as runs[].eval_verdict records it (the
# release record's GREEN/RED vocabulary). The run gets None when the log has
# no such line: the job ended before its verdict -- Prow's deadline (SIGTERM;
# hack/ci-eval-pr.sh's EXIT trap prints `Eval ended before its verdict: N of
# M cases graded ...`, which carries neither anchor word on purpose, so the
# night reads as truncated with its graded cases counted), a death before
# the cases, or step 0's revalidation, which is a SUCCESS.
_EVAL_VERDICT_BY_WORD = {"Succeeded": "GREEN", "Failed": "RED"}

# Replay in presubmits (EVAL_REPLAY_PRESUBMIT, hack/replay-proxy/README.md):
# hack/ci-env.sh's resolve_replay_presubmit_cases prints this line when the
# proxy replays the trusted nightlies' answers for the cases the base's
# hack/eval/replay-presubmit-cases.txt lists, comma-separated after the base
# sha. Every other case's requests go live, so only these cases' repetitions
# have their `results_<case>_rep<N>.json` copy read (one object per
# repetition, none for a build without the line). Each case id must have the
# script's REPLAY_PRESUBMIT_CASE_RE shape, or the whole line is ignored.
_REPLAY_PRESUBMIT_LINE = re.compile(
    r"^Replay in presubmits: the proxy replays the nightly's answers for \d+ case\(s\) \S+"
    r" lists at PULL_BASE_SHA=\S+: (?P<cases>\S+); every other request goes live\."
)
# hack/ci-env.sh's _replay_presubmit_live prints this when the run falls back
# to live after the line above: no cache was seeded, so every request goes live
# and nothing can have been served. On the paths before the keep directory is
# set no collector writes counts, so without it every listed case's copies
# would read `not_recorded`. The build then marks no repetition.
_REPLAY_PRESUBMIT_LIVE_LINE = re.compile(
    r"^WARNING: replay in presubmits: .*; the run goes on with no cache seeded, so every request goes live\.$"
)
_REPLAY_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
REPLAY_CASES_SEPARATOR = ","
# The harness's copy of a repetition's results.json in the job's artifacts
# (hack/ci-eval-pr.sh grade_case; hack/ci-env.sh collect_bench_results copies
# it again once the replay collector has written its counts into it).
RESULTS_COPY_FILE = "artifacts/results_{case}_rep{rep}.json"
# The fields hack/replay-proxy/replay_records.py writes at the top level of
# that record (FIELD_SERVED_REQUESTS, FIELD_ABSENT and the ABSENT_* reasons
# there; scripts/test_eval_dashboard_collect.py pins them to that file).
RECORD_SERVED_REQUESTS = "replay_served_requests"
RECORD_REQUESTS = "replay_requests"
RECORD_COUNTS_ABSENT = "replay_counts_absent"
RECORD_ABSENT_REASONS = ("no_proxy_lines", "no_line_matched_this_run", "collection_incomplete")
# `reps[].replay` (SCHEMA.md): served, with the record's request counts, or
# unavailable with a reason: one of RECORD_ABSENT_REASONS, `not_recorded` when the copy is missing, unreadable
# or carries neither field (the collector was stopped before it wrote them),
# or `unrecognised` for a reason outside that vocabulary. A labelling field:
# nothing grades on it.
REPLAY_KEY = "replay"
REPLAY_STATE_KEY = "state"
REPLAY_REASON_KEY = "reason"
REPLAY_STATE_SERVED = "served"
REPLAY_SERVED_REQUESTS_KEY = "served_requests"
REPLAY_REQUESTS_KEY = "requests"
REPLAY_STATE_UNAVAILABLE = "unavailable"
REPLAY_REASON_NOT_RECORDED = "not_recorded"
REPLAY_REASON_UNRECOGNISED = "unrecognised"
# The results record's turn list; empty in the stub of a repetition that never
# started (hack/ci-eval-pr.sh record_unit_not_run).
RECORD_TRAJECTORY = "trajectory"
# A lost repetition's `reps[].result` (SCHEMA.md).
REP_RESULT_INFRA = "infra"


# --------------------------------------------------------------------------
# Build-log parsing
# --------------------------------------------------------------------------


def _rep_from_match(m: re.Match) -> dict:
    """One reps[] entry from a matched grading line."""
    verdict = m.group("verdict")
    rest = m.group("rest") or ""
    result = _REP_RESULT_BY_VERDICT.get(verdict, "fail")
    if verdict != "pass" and INFRA_FAILURE_MARKER in rest:
        # Belt and braces: an infra-excluded rep carries the literal marker
        # even if the verdict token in front of it ever changes.
        result = "infra"
    reason = None
    spans: list[list[int]] = []
    if result != "pass":
        # The text after the first ` -- `, scores tail stripped, the case-span
        # marks read off into spans (#9885), capped. A pass needs no reason and
        # dropping it keeps data.json lean.
        text, spans = split_marks(_REP_SCORES_TAIL.sub("", rest).strip())
        reason = text[:REP_REASON_MAX_CHARS] or None
        spans = clip_spans(spans, len(reason or ""))
    rep = {"n": int(m.group("n")), "result": result, "reason": reason}
    if spans:
        rep["case_spans"] = spans
    return rep


def _attach_excerpt(task: dict, n: int, text: str) -> None:
    """Record a `rep N report:` line as ``excerpt`` on the rep it follows.

    The line rides under its own grading line, so the rep is already in
    reps[]; a report line for a repetition the log never graded is dropped,
    never fabricated into an entry, and a blank one adds no key -- absence
    means the log carried no report, and consumers read it that way.
    """
    excerpt = text.strip()[:REP_EXCERPT_MAX_CHARS]
    if not excerpt:
        return
    for rep in reversed(task.get("reps") or []):
        if rep["n"] == n:
            rep["excerpt"] = excerpt
            return


def _attach_timing(task: dict, n: int, fields: str) -> None:
    """Record a `rep N timing:` line's known values on the rep it follows.

    Only `_REP_TIMING_KEYS` with a finite value above zero are kept, as
    floats; an unknown key or a value that does not parse is skipped, never
    raised on. A key is absent when the line did not carry it -- absence
    means unknown -- and a line for a repetition the log never graded is
    dropped.
    """
    values = {}
    for pair in fields.split():
        key, _, raw = pair.partition("=")
        if key not in _REP_TIMING_KEYS:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value) and value > 0:
            values[key] = value
    for rep in reversed(task.get("reps") or []):
        if rep["n"] == n:
            rep.update(values)
            return


def _attach_tokens(task: dict, n: int, fields: str) -> None:
    """Record a `rep N tokens:` line as ``tokens`` on the rep it follows.

    ``{"input", "output", "total"}`` each an int, or None when the line did
    not carry it or its value is not a whole number at or above zero, and
    ``partial`` true when the line says the counts are short. Each of
    ``_REP_TOKENS_SPLIT_KEYS`` is added only when the line carried it as such
    a count. A line with no count that parses adds no key -- absence means
    unknown -- and a line for a repetition the log never graded is dropped.
    """
    words = fields.split()
    counts: dict = {key: None for key in _REP_TOKENS_KEYS}
    split: dict = {}
    for pair in words:
        key, _, raw = pair.partition("=")
        target = counts if key in counts else split if key in _REP_TOKENS_SPLIT_KEYS else None
        if target is not None and raw.isascii() and raw.isdigit():
            # int() refuses a digit run past the interpreter's limit; a
            # count that size is not one, and must not drop the build.
            try:
                target[key] = int(raw)
            except ValueError:
                pass
    if all(value is None for value in counts.values()) and not split:
        return
    counts.update(split)
    counts["partial"] = _REP_TOKENS_PARTIAL in words
    for rep in reversed(task.get("reps") or []):
        if rep["n"] == n:
            rep["tokens"] = counts
            return


def _attach_shape(task: dict, n: int, fields: str) -> None:
    """Record a `rep N shape:` line as ``shape`` on the rep it follows.

    A flag is kept as a bool when its value is ``1`` or ``0``, a count as an
    int when it is a whole number at or above zero; anything else, and an
    unknown key, is skipped, never raised on. A line with nothing that parses
    adds no key -- absence means unknown -- and a line for a repetition the
    log never graded is dropped.
    """
    shape: dict = {}
    for pair in fields.split():
        key, _, raw = pair.partition("=")
        if key in _REP_SHAPE_FLAGS and raw in ("0", "1"):
            shape[key] = raw == "1"
        elif key in _REP_SHAPE_COUNTS and raw.isascii() and raw.isdigit() and len(raw) <= _REP_SHAPE_MAX_DIGITS:
            shape[key] = int(raw)
    if not shape:
        return
    for rep in reversed(task.get("reps") or []):
        if rep["n"] == n:
            rep["shape"] = shape
            return


def read_retrying(read, name: str) -> str | None:
    """One file, read up to LOG_READ_ATTEMPTS times. A recorded build is
    never re-read, so a transient miss on a file that carries its tasks
    would otherwise record the build with none for good."""
    text = None
    for _attempt in range(LOG_READ_ATTEMPTS):
        text = read(name)
        if text is not None:
            break
    return text


def with_grading(grading_text: str | None, log_text: str | None) -> str:
    """The grading artifact's lines ahead of the build log's, as one text.

    The blocks come first, where they sat when the log carried them, so the
    log's final verdict line still closes the grading, and its banners still
    end any block a truncated artifact left open.
    """
    return (grading_text or "") + "\n" + (log_text or "")


def parse_build_log(text: str) -> dict:
    """Extract the eval facts from one build-log.txt, best effort.

    Never raises on malformed content: a truncated log simply yields fewer
    tasks and no final verdict. `rep N:` grading lines attach to the `Task
    <name> Result:` line they follow; a task whose log has none (single-rep
    era, or a log truncated before grading) simply gets no `reps` key --
    absence means unknown, never fabricated. A `rep N report:` line under a
    grading line becomes that rep's `excerpt`, the agent's own words, a
    `rep N timing:` line its `agent_s` and `turn1_s`, a `rep N tokens:`
    line its `tokens`, and a `rep N shape:` line its `shape`.
    """
    project = None
    tasks = []
    current = None  # the task the next rep grading line belongs to
    eval_verdict = None
    eval_duration_s = None
    not_evaluated_line = False
    lane_excluded: list[str] = []
    replay_cases: list[str] = []
    replay_went_live = False
    for line in text.splitlines():
        # The agent's own words first, and consumed whole: every other
        # pattern below that is an unanchored `search` (the lease, the final
        # verdict) would otherwise read the report as if the log had said
        # it. A report line that follows no grading block is dropped, and so
        # is a timing, tokens or shape line.
        m = _REP_REPORT_LINE.match(line)
        if m:
            if current is not None:
                _attach_excerpt(current, int(m.group("n")), m.group("text"))
            continue
        m = _REP_TIMING_LINE.match(line)
        if m:
            if current is not None:
                _attach_timing(current, int(m.group("n")), m.group("fields"))
            continue
        m = _REP_TOKENS_LINE.match(line)
        if m:
            if current is not None:
                _attach_tokens(current, int(m.group("n")), m.group("fields"))
            continue
        m = _REP_SHAPE_LINE.match(line)
        if m:
            if current is not None:
                _attach_shape(current, int(m.group("n")), m.group("fields"))
            continue
        m = _LEASE.search(line)
        if m:
            project = m.group(1)
            continue
        m = _LANE_EXCLUDED.match(line)
        if m:
            if m.group("name") not in lane_excluded:
                lane_excluded.append(m.group("name"))
            continue
        if _REPLAY_PRESUBMIT_LIVE_LINE.match(line):
            replay_went_live = True
            continue
        m = _REPLAY_PRESUBMIT_LINE.match(line)
        if m:
            names = m.group("cases").split(REPLAY_CASES_SEPARATOR)
            if all(_REPLAY_CASE_ID.match(name) for name in names):
                replay_cases.extend(name for name in names if name not in replay_cases)
            continue
        m = _TASK_LINE.match(line)
        if m:
            rest = m.group("rest")
            ov = _OUTCOME_VALIDITY.search(rest)
            dur = _DURATION.search(rest)
            current = {
                "name": m.group("name"),
                "result": _RESULT_BY_VERDICT[m.group("verdict")],
                "duration_s": int(dur.group(1)) if dur else None,
                "outcome_validity": float(ov.group(1)) if ov else None,
            }
            tasks.append(current)
            continue
        if current is not None:
            m = _REP_LINE.match(line)
            if m:
                current.setdefault("reps", []).append(_rep_from_match(m))
                continue
            if line.startswith((">>>", "===", "---")):
                # A section header (a launch or grading marker, a stage
                # banner, a profile line) closes the grading block, so a
                # stray rep-shaped line deeper in the log cannot attach to a
                # task it does not belong to.
                current = None
        m = _FINAL_VERDICT.search(line)
        if m:
            eval_verdict = m.group("verdict")
            eval_duration_s = int(m.group("duration"))
            # The classification words sit between the anchors (module
            # docstring); the line only says which builds to read the
            # verdict file for.
            not_evaluated_line = NOT_EVALUATED_MARKER in line
            current = None  # nothing after the verdict is grading detail
    return {
        "project": project,
        "tasks": tasks,
        "eval_verdict": eval_verdict,
        "eval_duration_s": eval_duration_s,
        "not_evaluated_line": not_evaluated_line,
        "lane_excluded": lane_excluded,
        "replay_cases": [] if replay_went_live else replay_cases,
    }


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def replay_state(text: str | None) -> dict | None:
    """One repetition's `reps[].replay` from its results copy (module
    constants): served, with `served_requests` and, when the record has it,
    `requests`, when `replay_served_requests` is a count above zero; None
    when it is zero (every request went live); unavailable with the
    record's own reason when it carries `replay_counts_absent`; and
    unavailable `not_recorded` when the copy is missing, unreadable or
    carries neither."""
    unrecorded = {REPLAY_STATE_KEY: REPLAY_STATE_UNAVAILABLE, REPLAY_REASON_KEY: REPLAY_REASON_NOT_RECORDED}
    if text is None:
        return unrecorded
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return unrecorded
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        return unrecorded
    served = data.get(RECORD_SERVED_REQUESTS)
    if _is_count(served):
        if not served:
            return None
        state = {REPLAY_STATE_KEY: REPLAY_STATE_SERVED, REPLAY_SERVED_REQUESTS_KEY: served}
        if _is_count(data.get(RECORD_REQUESTS)):
            state[REPLAY_REQUESTS_KEY] = data[RECORD_REQUESTS]
        return state
    if RECORD_COUNTS_ABSENT in data:
        reason = data[RECORD_COUNTS_ABSENT]
        return {REPLAY_STATE_KEY: REPLAY_STATE_UNAVAILABLE, REPLAY_REASON_KEY: reason if reason in RECORD_ABSENT_REASONS else REPLAY_REASON_UNRECOGNISED}
    return unrecorded


def _never_ran(text: str) -> bool:
    """Whether a results copy is a repetition that sent no request: the stub
    hack/ci-eval-pr.sh's record_unit_not_run writes, whose trajectory is an
    empty list."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if isinstance(data, list):
        data = data[0] if data else None
    return isinstance(data, dict) and data.get(RECORD_TRAJECTORY) == []


def attach_replay(tasks: list[dict], replay_cases: list[str], read) -> None:
    """Mark each graded repetition of a replayed case (`reps[].replay`).

    Only the cases the replay line named, and only repetitions the grading
    log recorded; a lost (`infra`) repetition with no copy, or whose copy is
    the never-started stub, ran nothing to replay and gets no key. A build
    whose log says the run fell back to live marks nothing. Display only: no result or reason moves.
    """
    for task in tasks:
        if task["name"] not in replay_cases:
            continue
        for rep in task.get("reps") or []:
            text = read_retrying(read, RESULTS_COPY_FILE.format(case=task["name"], rep=rep["n"]))
            if rep["result"] == REP_RESULT_INFRA and (text is None or _never_ran(text)):
                continue
            state = replay_state(text)
            if state is not None:
                rep[REPLAY_KEY] = state


def load_eval_verdict(text: str | None) -> dict | None:
    """The parsed `eval-verdict.json` when it is an object whose `outcome`
    is `not_evaluated`, else None: a missing or malformed file, or any other
    outcome. The caller then records the run as the plain RED its final
    line's `Failed` word already says, never a not-evaluated one on the
    line's word alone."""
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        # The artifact is the checkout's own. json.loads raises
        # RecursionError, not ValueError, past its nesting depth, and an
        # exception here would escape build_run and drop the build from the
        # sweep; malformed means the plain RED, whatever the malformation.
        return None
    if not isinstance(doc, dict) or doc.get("outcome") != EVAL_OUTCOME_NOT_EVALUATED:
        return None
    return doc


def red_rungs(text: str | None) -> list[int] | None:
    """The rungs of the blocking cases in a red `eval-verdict.json`, sorted
    and once each, or None: a missing or malformed file, another outcome, or
    no blocking case with an integer rung (an aggregate-only red, whose
    reason names no case). Integers only: the case ids stay on the run page,
    off the public comment (gate_comment.py)."""
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get("outcome") != EVAL_OUTCOME_RED or not isinstance(doc.get(EVAL_CASES_KEY), list):
        return None
    rungs = {
        case.get("rung")
        for case in doc[EVAL_CASES_KEY]
        if isinstance(case, dict)
        and case.get("blocking") is True
        and type(case.get("rung")) is int
        and 1 <= case["rung"] <= MAX_RUNG
    }
    return sorted(rungs) or None


def graded_nothing(doc: dict) -> bool:
    """True for the inject lane's shape of the outcome: nothing under
    `not_evaluated` and something under `not_graded` (NOT_GRADED_KEY). The
    same test hack/ci-eval-pr.sh makes before it prints the "not graded on
    this transport" final line rather than the infrastructure one; the two
    ask for opposite actions (a roster, or a rerun), so that shape is not
    recorded as an infrastructure loss."""
    return not doc.get(NOT_EVALUATED_KEY) and bool(doc.get(NOT_GRADED_KEY))


def not_evaluated_ids(doc: dict) -> list[str]:
    """The case ids under `not_evaluated`. A list that is absent or
    malformed reads as empty, and an entry that is not shaped like a case id
    (`_CASE_ID_SHAPE`) is dropped. Empty is not recorded: build_run keeps
    such a build on the plain RED (module docstring), because the suite
    always names a case on the infrastructure shape."""
    named = doc.get(NOT_EVALUATED_KEY)
    if not isinstance(named, list):
        return []
    return [case for case in named if isinstance(case, str) and _CASE_ID_SHAPE.fullmatch(case)][:NOT_EVALUATED_MAX_CASES]


def parse_eval_verdict(text: str | None) -> list[str] | None:
    """The case ids a not-evaluated `eval-verdict.json` names, or None.

    None for a missing or malformed file, for any other `outcome`, for the
    inject lane's graded-nothing shape (graded_nothing), and for an
    infrastructure-shape artifact that names no case id: the caller then
    records the run as the plain RED its final line's `Failed` word already
    says. build_run reads the pieces itself so its stderr line can say
    which of the three it was.
    """
    doc = load_eval_verdict(text)
    if doc is None or graded_nothing(doc):
        return None
    return not_evaluated_ids(doc) or None


def _iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _event_time(event: dict) -> str:
    """The sortable timestamp of one v1.Event: lastTimestamp, else eventTime,
    else the object's creation; "" when none, which sorts first."""
    for key in ("lastTimestamp", "eventTime"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    meta = event.get("metadata")
    created = meta.get("creationTimestamp") if isinstance(meta, dict) else None
    return created if isinstance(created, str) else ""


def parse_podinfo(text: str | None) -> dict | None:
    """{pod_phase, pod_node, pod_last_event, sidecar_state} from podinfo.json
    text, or None when there is no parseable document. Each value is None
    when the pod record lacks it. The last event is the newest by timestamp
    (list order breaks ties, so an unstamped list reads in upload order).
    `sidecar_state` is the state key of Prow's uploader container (running,
    waiting, terminated) -- read by build_run, not written."""
    if text is None:
        return None
    try:
        info = json.loads(text)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    pod = info.get("pod") if isinstance(info.get("pod"), dict) else {}
    status = pod.get("status") if isinstance(pod.get("status"), dict) else {}
    spec = pod.get("spec") if isinstance(pod.get("spec"), dict) else {}
    events = [e for e in (info.get("events") or []) if isinstance(e, dict)] if isinstance(info.get("events"), list) else []
    # Scheduled, Pulled, Created and Started all land in one second; among
    # equal timestamps upload order decides, so the max is taken over the
    # reversed list and the later-uploaded event wins the tie.
    last = max(reversed(events), key=_event_time) if events else None
    reason = last.get("reason") if last else None
    sidecar_state = None
    for container in status.get("containerStatuses") or []:
        if isinstance(container, dict) and container.get("name") == SIDECAR_CONTAINER:
            state = container.get("state") if isinstance(container.get("state"), dict) else {}
            sidecar_state = next(iter(state), None)
    return {
        "pod_phase": status.get("phase") if isinstance(status.get("phase"), str) else None,
        "pod_node": spec.get("nodeName") if isinstance(spec.get("nodeName"), str) else None,
        "pod_last_event": reason if isinstance(reason, str) else None,
        "sidecar_state": sidecar_state if isinstance(sidecar_state, str) else None,
    }


def parse_base_sha(repos, repo: str = GH_PR_REPO) -> str | None:
    """The main commit a run was built on, from started.json's `repos`: the
    sha of the first (base) segment of `repo`'s entry, HEAD_SHA_CHARS long;
    None when the map or the entry is absent or carries no sha-shaped value
    there. Only that repo's entry: an extra_ref's commit would read the same
    on every run of the day and make any two of them "the same base"."""
    value = repos.get(repo) if isinstance(repos, dict) else None
    if not isinstance(value, str):
        return None
    first = value.split(REPOS_SEGMENT_SEP, 1)[0]
    _, _, sha = first.rpartition(REPOS_REF_SEP)
    return sha[:HEAD_SHA_CHARS] if _SHA_SHAPE.match(sha) else None


def parse_clone_records(text: str | None) -> bool | None:
    """Whether the clone failed on the merge, from clone-records.json text.

    True only for a record that carries pull requests, failed, and whose
    merge command reported a conflict. A base-ref clone that fails, a merge
    record that failed earlier on a fetch, and a merge that failed without a
    conflict are all False: those are the pool's problem, not the author's.
    None when there is no parseable document."""
    if text is None:
        return None
    try:
        records = json.loads(text)
    except ValueError:
        return None
    if not isinstance(records, list):
        return None
    conflict = False
    for record in records:
        if not isinstance(record, dict) or not record.get("failed"):
            continue
        refs = record.get("refs") if isinstance(record.get("refs"), dict) else {}
        if not refs.get("pulls"):
            continue
        for command in record.get("commands") or []:
            if not isinstance(command, dict) or not command.get("error"):
                continue
            if CLONE_MERGE_COMMAND in str(command.get("command") or "") and CLONE_CONFLICT_MARKER in str(command.get("output") or ""):
                conflict = True
    return conflict


def build_run(
    build_id: str,
    read,
    pr_hint: int | None = None,
    tier: str = tiers.TIER_PRESUBMIT,
    job: str | None = None,
    periodic: bool = False,
) -> dict | None:
    """Assemble one `runs[]` entry.

    `read(name)` returns the text of a file in the build directory, or None.
    Returns None when the build has no parseable finished.json -- the run is
    still in flight or never finished uploading, so there is nothing final to
    record. `tier` and `job` are the source's, not the build's: the same
    artifact layout parses for every tier, and a nightly build has no pull
    request whatever its metadata says.
    """
    finished_text = read("finished.json")
    if finished_text is None:
        return None
    try:
        finished = json.loads(finished_text)
        if not isinstance(finished, dict):
            raise ValueError("finished.json is not an object")
    except ValueError as exc:
        print(f"warning: build {build_id}: bad finished.json ({exc}); skipping", file=sys.stderr)
        return None

    started = {}
    started_text = read("started.json")
    if started_text is not None:
        try:
            started = json.loads(started_text)
            if not isinstance(started, dict):
                started = {}
        except ValueError:
            started = {}

    log_text = read_retrying(read, BUILD_LOG_FILE)
    parsed = parse_build_log(with_grading(read_retrying(read, EVAL_GRADING_FILE), log_text))
    attach_replay(parsed["tasks"], parsed["replay_cases"], read)
    result = finished.get("result")

    # The suite's own verdict (module docstring): one read of the artifact
    # for a build whose final line says NOT EVALUATED, recorded only when
    # the artifact agrees, or for a red build (final line `Failed`), whose
    # blocking rungs it records; a green build never reads it. A line without an agreeing file
    # is the plain RED the line's `Failed` word already says, with a
    # warning so a renamed artifact cannot silently turn every such run
    # back into a hard failure.
    suite: dict = {}
    if parsed["not_evaluated_line"]:
        verdict_text = None
        for _attempt in range(VERDICT_READ_ATTEMPTS):
            verdict_text = read(EVAL_VERDICT_FILE)
            if verdict_text is not None:
                break
        doc = load_eval_verdict(verdict_text)
        if doc is None:
            print(
                f"warning: build {build_id}: the final line says {NOT_EVALUATED_MARKER} but"
                f" {EVAL_VERDICT_FILE} is missing or does not agree; recorded as a plain RED",
                file=sys.stderr,
            )
        elif graded_nothing(doc):
            # The inject lane's shape (module docstring): not weather, and
            # the run page and the comment have no lane for it yet, so it
            # stays the plain RED rather than telling the author to retest.
            print(
                f"note: build {build_id}: {EVAL_VERDICT_FILE} says every case was not graded on"
                f" its transport ({NOT_GRADED_KEY} named, {NOT_EVALUATED_KEY} empty); recorded as a"
                " plain RED, which is not an infrastructure loss",
                file=sys.stderr,
            )
        elif not not_evaluated_ids(doc):
            # The infrastructure shape with nothing usable under the key
            # (module docstring): the suite names at least one case there,
            # so this is not its artifact. Recording it would headline
            # "0 gate cases lost" and tell the author to retest.
            print(
                f"warning: build {build_id}: {EVAL_VERDICT_FILE} says {EVAL_OUTCOME_NOT_EVALUATED} but"
                f" names no case id under {NOT_EVALUATED_KEY}; recorded as a plain RED",
                file=sys.stderr,
            )
        else:
            suite = {"eval_outcome": EVAL_OUTCOME_NOT_EVALUATED, NOT_EVALUATED_KEY: not_evaluated_ids(doc)}
    elif _EVAL_VERDICT_BY_WORD.get(parsed["eval_verdict"]) == "RED":
        # A red run: the blocking cases' rungs, so the comment can tell a
        # judged regression (rung 6) from an absolute check (module
        # docstring). Left out when the artifact is missing or names none,
        # which keeps such a run on the comment's existing arms.
        # One attempt: most red builds before the field have no artifact, and a
        # miss only leaves the field out.
        rungs = red_rungs(read(EVAL_VERDICT_FILE))
        if rungs:
            suite = {RED_RUNGS_KEY: rungs}

    # How the build ended (module docstring). A build that ran has a log and
    # costs no extra read; the two shapes a lost pod leaves -- no log at all,
    # or a zero-task FAILURE -- pay one read of podinfo.json. `has_build_log`
    # is written as False only when the pod record corroborates it: the
    # sidecar is still `running` (SIDECAR_CONTAINER), so nothing was ever
    # uploaded. Any other sidecar state means a log exists and a miss on it
    # is a failed read; a bucket that served neither file is unreachable.
    # Both leave the field out (unknown) rather than guessed.
    ended: dict = {}
    zero_task_failure = not parsed["tasks"] and str(result or "").upper() == FINISHED_FAILURE
    if log_text is None or zero_task_failure:
        pod = parse_podinfo(read(PODINFO_FILE))
        if pod is not None:
            sidecar_state = pod.pop("sidecar_state")
            if log_text is not None:
                ended = {"has_build_log": True, **pod}
            elif sidecar_state == CONTAINER_RUNNING:
                ended = {"has_build_log": False, **pod}
            else:
                print(
                    f"warning: build {build_id}: build-log.txt could not be read but the pod's sidecar is"
                    f" {sidecar_state or 'unrecorded'}, so one was uploaded; how it ended is unknown",
                    file=sys.stderr,
                )
                ended = dict(pod)
        elif log_text is not None:
            ended = {"has_build_log": True}
        else:
            print(f"warning: build {build_id}: no build-log.txt and no readable podinfo.json; how it ended is unknown", file=sys.stderr)
        # Second read, for the zero-task FAILURE subset: that is also the
        # shape a conflicted merge leaves. A pod that uploaded no log
        # uploaded no clone record either, so skip it rather than spend a
        # round trip per lost pod on a build-cluster event.
        if zero_task_failure and ended.get("has_build_log") is not False:
            conflict = parse_clone_records(read(CLONE_RECORDS_FILE))
            if conflict is not None:
                ended["merge_conflict"] = conflict
    else:
        ended = {"has_build_log": True}

    pr = pr_hint
    pull = started.get("pull")
    if isinstance(pull, (int, str)) and str(pull).isdigit():
        pr = int(pull)
    if periodic:
        # A periodic runs main; the number a hint or a stray `pull` key
        # might carry is nobody's pull request.
        pr = None

    # finished.json's `revision` is the tested commit on a presubmit; on a
    # periodic Prow writes the branch name ("main") there and the commit in
    # started.json's `repo-commit`, so take whichever one looks like a sha.
    head_sha = None
    for candidate in (finished.get("revision"), started.get("repo-commit")):
        if isinstance(candidate, str) and _SHA_SHAPE.match(candidate):
            head_sha = candidate[:HEAD_SHA_CHARS]
            break

    base_sha = parse_base_sha(started.get(STARTED_REPOS_KEY))

    started_ts = started.get("timestamp")
    finished_ts = finished.get("timestamp")
    # The verdict line's Total Duration covers only the eval loop; the
    # timestamp delta (which also counts provisioning) is the fallback a
    # truncated log leaves us.
    duration_s = parsed["eval_duration_s"]
    if duration_s is None and isinstance(started_ts, int) and isinstance(finished_ts, int):
        duration_s = finished_ts - started_ts

    return {
        "build_id": str(build_id),
        "tier": tier,
        "job": job,
        "pr": pr,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "project": parsed["project"],
        "started": _iso(started_ts),
        "finished": _iso(finished_ts),
        "result": result,
        "eval_verdict": _EVAL_VERDICT_BY_WORD.get(parsed["eval_verdict"]),
        "duration_s": duration_s,
        "tasks": parsed["tasks"],
        # Only on a run whose matrix dropped cases on the inject lane, so
        # every other run's document is unchanged.
        **({"lane_excluded": parsed["lane_excluded"]} if parsed["lane_excluded"] else {}),
        **suite,
        **ended,
    }


def _percent(text: str | None) -> float | None:
    """A percentage string from the aggregate line as a 0..1 fraction."""
    if text is None:
        return None
    try:
        return float(text) / 100.0
    except ValueError:
        return None


def parse_rc_banner(text: str) -> dict:
    """The release-candidate facts from one build-log.txt, best effort.

    Every field is None when the log does not carry it: a driver that exited
    on an early guard prints no banner at all, and one run outside Prow
    prints no Artifacts line. `banner` says which of those happened.
    """
    found = False
    rc_tag = commit = tier = verdict = artifacts_url = None
    pass_rate = baseline_rate = margin = None
    for line in text.splitlines():
        line = line.rstrip()
        if _RC_BANNER.search(line):
            found = True
            continue
        m = _ADMITTED_RATE.match(line)
        if m:
            # The last one wins: `bench-gate suite` prints the aggregate once,
            # but the summary markdown is echoed as well on some paths.
            pass_rate = _percent(m.group("rate"))
            baseline_rate = _percent(m.group("baseline"))
            margin = _percent(m.group("margin"))
            continue
        if not found:
            continue
        m = _RC_CANDIDATE.match(line)
        if m:
            rc_tag = m.group("tag")
            commit = m.group("sha")
            continue
        m = _RC_TIER.match(line)
        if m:
            tier = m.group("tier")
            continue
        m = _RC_VERDICT.match(line)
        if m:
            verdict = m.group("verdict")
            continue
        m = _RC_ARTIFACTS.match(line)
        if m:
            artifacts_url = m.group("url")
    return {
        "banner": found,
        "rc_tag": rc_tag,
        "commit": commit,
        "tier": tier,
        "verdict": verdict,
        "artifacts_url": artifacts_url,
        "pass_rate": pass_rate,
        "baseline_rate": baseline_rate,
        "margin": margin,
    }


def build_release(build_id: str, read) -> dict | None:
    """Assemble one `releases[]` entry, or None for a build still in flight.

    `read(name)` is build_run's reader. The eval detail is parsed by the same
    parse_build_log the presubmit uses -- the RC job runs the same
    hack/ci-eval-pr.sh -- and only the banner on top of it is RC-specific.
    """
    run = build_run(build_id, read)
    if run is None:
        return None
    banner = parse_rc_banner(with_grading(read_retrying(read, EVAL_GRADING_FILE), read(BUILD_LOG_FILE)))
    return {
        "build_id": run["build_id"],
        "rc_tag": banner["rc_tag"],
        # The banner's commit is the candidate's; run["head_sha"] is the ref
        # Prow checked out, which for a tag-push postsubmit is the same
        # commit. Prefer the banner: it is what the driver actually measured.
        "commit": (banner["commit"] or run["head_sha"] or "")[:7] or None,
        "tier": banner["tier"],
        "verdict": banner["verdict"],
        # Prow's own verdict on the job, which is not the eval's. They agree on
        # a red candidate now that the job no longer swallows the driver's exit
        # code, and part on a lane that broke before measuring anything: a
        # failed deploy exits non-zero with a NOT RUN banner, so the job is red
        # while the verdict says nothing about the candidate. It is here for
        # the case where the banner is missing entirely, where it is the only
        # thing that says whether the job survived.
        "result": run["result"],
        "started": run["started"],
        "finished": run["finished"],
        "duration_s": run["duration_s"],
        "project": run["project"],
        "artifacts_url": banner["artifacts_url"],
        "pass_rate": banner["pass_rate"],
        "baseline_rate": banner["baseline_rate"],
        "margin": banner["margin"],
        "tasks": run["tasks"],
    }


# --------------------------------------------------------------------------
# Repo-derived facts: task domains, active TASKS entries, domain coverage
# --------------------------------------------------------------------------


def task_domain(name: str, repo_root: pathlib.Path = REPO_ROOT) -> str:
    """The `domain:` field of bench/tasks/<name>/task.yaml, on THIS checkout.

    A task that no longer exists (historical run of a since-renamed case)
    gets "unknown" -- never a crash, whatever the name looks like.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""):
        return "unknown"
    path = repo_root / "bench" / "tasks" / name / "task.yaml"
    try:
        text = path.read_text()
    except OSError:
        return "unknown"
    m = re.search(r"^domain:\s*([A-Za-z0-9_-]+)\s*$", text, re.MULTILINE)
    return m.group(1) if m else "unknown"


def _case_file_names(path: pathlib.Path) -> set[str]:
    """The case ids one roster file under hack/eval/ names."""
    return set(eval_rosters.case_names(path.read_text()))


def active_task_names(repo_root: pathlib.Path = REPO_ROOT) -> set[str]:
    """Case names the presubmit actually runs: hack/eval/presubmit-cases.txt.

    The same parse scripts/eval_rosters.py gives scripts/test_domain_coverage.py
    and the registration lint, so the dashboard and the lints cannot disagree
    about what runs.
    """
    return _case_file_names(repo_root / "hack" / "eval" / "presubmit-cases.txt")


def nightly_task_names(repo_root: pathlib.Path = REPO_ROOT) -> set[str]:
    """Case names the nightly runs: the presubmit file plus hack/eval/nightly-cases.txt,
    plus hack/eval/fleet-audit-lane-cases.txt when the tree has it.

    EVAL_TIER=nightly appends the nightly file to the presubmit one in
    hack/ci-eval-pr.sh, so the nightly matrix is the presubmit's superset by
    construction. The fleet-audit lane's cases run on the nightly's main-c
    shard (#7832), on no other roster, so they are nightly cases too; a tree
    without the file (a test fixture) has none.
    """
    names = active_task_names(repo_root) | _case_file_names(
        repo_root / "hack" / "eval" / "nightly-cases.txt"
    )
    lane = repo_root / "hack" / "eval" / "fleet-audit-lane-cases.txt"
    if lane.exists():
        names |= _case_file_names(lane)
    return names


def coverage(repo_root: pathlib.Path = REPO_ROOT) -> dict:
    """The `coverage` block, from docs/designs/domains.yaml.

    Line-scanned rather than yaml.safe_load so the collector stays
    stdlib-only; the file's shape is owned by scripts/test_domain_coverage.py
    and the unit tests here assert this parse agrees with it.
    """
    text = (repo_root / "docs" / "designs" / "domains.yaml").read_text()
    # Each top-level list's `- slug: x` items: the domain rows under
    # `domains:`, the allowlist records under `allowlist:`. A record's other
    # keys (since, issue, owner, expires, ...) are indented lines and skipped;
    # a new top-level key ends the list it follows.
    slugs: list[str] = []
    uncovered: list[str] = []
    section = None
    for line in text.splitlines():
        top = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):", line)
        if top:
            section = top.group(1)
            continue
        m = re.match(r"^\s*-\s*slug:\s*([A-Za-z0-9_-]+)", line)
        if m and section == "domains":
            slugs.append(m.group(1))
        elif m and section == "allowlist":
            uncovered.append(m.group(1))
    return {
        "domains_total": len(slugs),
        "domains_covered": len(slugs) - len(uncovered),
        "uncovered": uncovered,
    }


# --------------------------------------------------------------------------
# Case aggregation
# --------------------------------------------------------------------------


def _case_history(runs: list[dict]) -> dict[str, list[tuple[dict, dict]]]:
    history: dict[str, list[tuple[dict, dict]]] = {}
    for run in runs:
        for task in run["tasks"]:
            history.setdefault(task["name"], []).append((run, task))
    return history


def _graded_pass_rate(results: list[str]) -> float | None:
    """pass / (pass + fail); None when nothing on record was graded."""
    graded = [r for r in results if r != "infra"]
    passes = sum(1 for r in graded if r == "pass")
    return round(passes / len(graded), 4) if graded else None


def build_cases(runs: list[dict], repo_root: pathlib.Path = REPO_ROOT) -> list[dict]:
    """Derive per-case history from chronologically ordered runs.

    INFRA results never count against a case: they are excluded from the
    pass_rate denominator and from the duration stats, though they do appear
    in runs_on_record and last3 (they are still history). Nor do they count
    in `latency`, the reps' timing (nightly.latency_rollup), which is absent
    when no graded presubmit rep carries one.

    The per-case fields are the PRESUBMIT's record, as they were before the
    nightly existed; the nightly's record sits beside them under `nightly`,
    never pooled into them, so a hold-out's admission evidence and the
    gate's own history stay two numbers. A case only the nightly has run is
    still on record, with an empty presubmit side.
    """
    active = active_task_names(repo_root)
    nightly_active = nightly_task_names(repo_root)
    history = _case_history(tiers.presubmit_runs(runs))
    nightly_history = _case_history(tiers.nightly_runs(runs))

    cases = []
    for name in sorted(set(history) | set(nightly_history)):
        entries = history.get(name, [])
        results = [task["result"] for _, task in entries]
        durations = [
            task["duration_s"]
            for _, task in entries
            if task["result"] != "infra" and task["duration_s"] is not None
        ]
        nightly_results = [task["result"] for _, task in nightly_history.get(name, [])]
        latency = nightly.latency_rollup([rep for _, task in entries for rep in task.get("reps") or []])
        cases.append(
            {
                "name": name,
                "domain": task_domain(name, repo_root),
                "active": name in active,
                "nightly_active": name in nightly_active,
                "runs_on_record": len(entries),
                # null when every run on record was an infra failure: there
                # is nothing graded to rate.
                "pass_rate": _graded_pass_rate(results),
                "last3": results[-3:],
                "durations": {
                    "min": min(durations) if durations else None,
                    "med": int(round(statistics.median(durations))) if durations else None,
                    "max": max(durations) if durations else None,
                },
                "ov_history": [
                    {"build_id": run["build_id"], "value": task["outcome_validity"]}
                    for run, task in entries
                    if task["outcome_validity"] is not None
                ],
                "nightly": {
                    "runs_on_record": len(nightly_results),
                    "pass_rate": _graded_pass_rate(nightly_results),
                    "last3": nightly_results[-3:],
                },
            }
        )
        if latency:
            cases[-1]["latency"] = latency
    return cases


# --------------------------------------------------------------------------
# PR merged-state enrichment (runs[].pr_merged)
# --------------------------------------------------------------------------


class _GhUnavailable(Exception):
    """gh cannot be spawned, or hangs: systemic, not a per-PR failure."""


def _pr_merged_via_gh(pr: int, gh: str) -> bool | None:
    """Whether the PR has merged, per `gh pr view`; None when gh cannot say.

    A non-zero exit (auth, rate limit, deleted PR) and unparseable output
    degrade to None; a missing binary or a call that hits GH_TIMEOUT_S raises
    _GhUnavailable so the caller can stop paying for calls that cannot
    succeed (or that each cost a full timeout).
    """
    try:
        proc = subprocess.run(
            [gh, "pr", "view", str(pr), "--repo", GH_PR_REPO, "--json", "state,mergedAt"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _GhUnavailable(str(exc)) from exc
    if proc.returncode != 0:
        return None
    try:
        info = json.loads(proc.stdout)
        return info.get("state") == "MERGED" or bool(info.get("mergedAt"))
    except (ValueError, AttributeError):
        return None


def _started_since(run: dict, cutoff: datetime) -> bool:
    try:
        return datetime.fromisoformat(run["started"]) >= cutoff
    except (KeyError, TypeError, ValueError):
        # Unknown age reads as old: the bounded path keeps whatever value the
        # run already carries rather than paying a gh call forever.
        return False


def annotate_pr_merged(runs: list[dict], gh: str, now: datetime | None = None) -> None:
    """Set run["pr_merged"] in place, best effort: true, false, or null.

    One `gh pr view` per DISTINCT PR, cached for this invocation, and only
    for runs whose build started within PR_MERGED_WINDOW_DAYS -- the depth
    the dashboard displays -- so the gh spend of one collect stays bounded
    however many builds the sweep covers. A run outside the window keeps the
    value it already carries (an earlier collection's answer) or gets null
    without a call. Merged is terminal: a run already carrying true is never
    re-asked at any age. Any gh failure leaves runs at null and the whole
    pass emits at most one warning naming how many PRs went unresolved --
    never a crash -- and the first missing-binary or timed-out call stops
    further calls, so a dead network costs one timeout, not one per PR.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=PR_MERGED_WINDOW_DAYS)
    cache: dict[int, bool | None] = {}
    unresolved: set[int] = set()
    gh_usable = True
    for run in runs:
        if run.get("pr_merged") is True:
            continue
        if not _started_since(run, cutoff):
            if "pr_merged" not in run:
                run["pr_merged"] = None
            continue
        pr = run.get("pr")
        if not isinstance(pr, int):
            run["pr_merged"] = None
            continue
        if pr not in cache:
            answer = None
            if gh_usable:
                try:
                    answer = _pr_merged_via_gh(pr, gh)
                except _GhUnavailable:
                    gh_usable = False
            if answer is None:
                unresolved.add(pr)
            cache[pr] = answer
        run["pr_merged"] = cache[pr]
    if unresolved:
        print(
            f"warning: pr_merged unresolved for {len(unresolved)} PR(s)"
            f" ({gh} failed or unavailable); left null",
            file=sys.stderr,
        )


# --------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------


def _gcloud_storage_call(args: list[str], gcloud: str = DEFAULT_GCLOUD, runner=subprocess.run) -> tuple[str | None, str]:
    """(stdout, stderr) of one gcloud storage call; stdout None when it failed."""
    try:
        proc = runner(
            [gcloud, STORAGE_GROUP, *args],
            capture_output=True,
            text=True,
            timeout=GCLOUD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"warning: {gcloud} {STORAGE_GROUP} {' '.join(args)}: {exc}", file=sys.stderr)
        return None, str(exc)
    if proc.returncode != 0:
        return None, proc.stderr
    return proc.stdout, proc.stderr


def _gcloud_storage(args: list[str], gcloud: str = DEFAULT_GCLOUD) -> str | None:
    return _gcloud_storage_call(args, gcloud)[0]


_PR_IN_PATH = re.compile(r"/pull/[^/]+/(\d+)/")

# What one build read came back as; _read_builds turns UNFINISHED into a
# pending_builds entry and FILTERED (older than --since-days) into nothing.
_RECORDED, _UNFINISHED, _FILTERED = "recorded", "unfinished", "filtered"


def _started_at(started_text: str | None) -> datetime | None:
    """The build's start time from started.json text, or None when unknowable."""
    if started_text is None:
        return None
    try:
        started = json.loads(started_text)
        return datetime.fromtimestamp(int(started["timestamp"]), tz=timezone.utc)
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        return None


def _admitted(build_id: str, after_build: int | None, retry_builds: frozenset[str]) -> bool:
    """The incremental watermark: whether a listed build is worth reading.

    Prow build ids are monotonic in START order, so a build at or below the
    newest RECORDED id may still be in flight (started earlier, outlived the
    build the watermark came from) -- skipping on the id alone would drop it
    from the dashboard permanently once the watermark climbs past it.
    retry_builds carries exactly those ids (the prior file's pending_builds)
    back through the filter; everything else at or below the watermark is
    already on record and costs zero reads.
    """
    return after_build is None or int(build_id) > after_build or build_id in retry_builds


def _job_from_base(base: str) -> str | None:
    """The job name in a build directory's URL, or None when it has none."""
    m = _JOB_IN_PATH.search(base)
    return m.group("job") if m else None


def _build_dirs(listing: str) -> list[tuple[str, str]]:
    """(build_id, directory URL) pairs from one `gcloud storage ls` listing.

    `gcloud storage ls a/*` expands the wildcard and prints each matched directory as
    a `gs://.../<id>/:` header over its contents; `gcloud storage ls a/` prints plain
    `gs://.../<id>/` lines. Accept both, and drop everything that is not a
    numerically-named directory (latest-build.txt, per-object lines).
    """
    dirs = []
    seen = set()
    for line in listing.splitlines():
        line = line.strip()
        if line.endswith("/:"):
            line = line[:-1]
        if not line.endswith("/") or line in seen:
            continue
        seen.add(line)
        build_id = line.rstrip("/").rsplit("/", 1)[-1]
        if build_id.isdigit():
            dirs.append((build_id, line))
    return dirs


def _gcs_reader(base: str, gcloud: str):
    """A build_run/build_release reader over one GCS build directory.

    Caches per file: build_run asks for finished.json, started.json,
    artifacts/eval-grading.log and build-log.txt (plus podinfo.json and
    clone-records.json for a build that ended with no tasks), and
    build_release re-asks for the log and the grading file. A failed read is
    not cached, so build_run's retries are real second attempts; an absent
    object is, so a file a build never wrote costs one call.
    """
    cache: dict[str, str | None] = {}

    def reader(name: str) -> str | None:
        if name not in cache:
            text, stderr = _gcloud_storage_call(["cat", base + name], gcloud)
            if text is None:
                # A definitive absence (the object is not there) is cached as
                # None, so a retry costs no second process; any other failure
                # is not cached and the retry is a real attempt.
                if _NO_OBJECTS.search(stderr or ""):
                    cache[name] = None
                return None
            cache[name] = text
        return cache[name]

    return reader


def slack_overheads_from_gcs(gcloud: str = DEFAULT_GCLOUD, prefix: str = SLACK_LANE_PREFIX,
                             limit: int = SLACK_OVERHEAD_NIGHTS, known: frozenset = frozenset()) -> list[dict]:
    """The Slack lane's recorded overhead per build, newest first: ``{build_id, date, ...}``
    with SLACK_OVERHEAD_KEYS. A build with no overhead file, one that records an error, or
    no lane at all yields nothing, so the pages stay quiet until the lane runs. A build in
    ``known`` (already in the prior data.json) is not read again."""
    listing = _gcloud_storage(["ls", prefix], gcloud)
    out = []
    newest = sorted(_build_dirs(listing or ""), key=lambda b: int(b[0]), reverse=True)[:limit]
    for build_id, base in [(b, base) for b, base in newest if b not in known]:
        read = _gcs_reader(base, gcloud)
        started, text = _started_at(read("started.json")), read(SLACK_OVERHEAD_FILE)
        try:
            doc = json.loads(text) if started and text else None
        except ValueError:
            doc = None
        if isinstance(doc, dict) and "error" not in doc:
            # Dated as the nightlies are (nightly.night_day), so it meets its own night.
            day = nightly.night_day(started)
            out.append(_slack_overhead_entry(build_id, day.isoformat(), doc))
    return out


def _slack_overhead_entry(build_id: str, date, doc: dict) -> dict:
    """One slack_overhead entry, each SLACK_OVERHEAD_KEYS value a finite number or None:
    json.loads accepts NaN and Infinity, and json.dumps would write them into the inlined
    page, where JSON.parse refuses them (trend._mean's rule)."""
    def finite(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
    return {"build_id": build_id, "date": date, **{k: finite(doc.get(k)) for k in SLACK_OVERHEAD_KEYS}}


def records_location(base: str) -> bool:
    """Whether a run read from `base` carries `gcs_base`: only for a bucket
    Deck cannot read (PRIVATE_LOG_BUCKETS); elsewhere Spyglass still renders
    the build and the pages keep that link."""
    return links.is_private(base)


def spyglass_url(base: str) -> str | None:
    """Spyglass's page for the build directory at gs:// URL `base`, or None
    for anything that is not one. The nightly's runs and pending entries
    carry it (`log_url`) so the report links follow the bucket the build was
    listed in rather than a bucket the renderer assumes."""
    if not isinstance(base, str) or not base.startswith(GS_SCHEME):
        return None
    return SPYGLASS_VIEW + base[len(GS_SCHEME):].rstrip("/")


def _read_build(
    build_id: str,
    base: str,
    gcloud: str,
    since_cutoff: datetime | None,
    tier: str = tiers.TIER_PRESUBMIT,
    job: str | None = None,
    periodic: bool = False,
) -> tuple[str, dict | None, str]:
    """One build's reads: (build_id, run or None, _RECORDED/_UNFINISHED/_FILTERED).

    `base` is the build directory's gs:// URL with its trailing slash. Runs
    on a worker thread, so it touches nothing shared: every outcome travels
    back in the return value. `job` overrides the name read from the URL.
    """
    m = _PR_IN_PATH.search(base)
    pr_hint = int(m.group(1)) if m else None
    job = job or _job_from_base(base)
    reader = _gcs_reader(base, gcloud)
    if since_cutoff is not None:
        # One probe read decides whether to pay the other two. An
        # unparseable started.json keeps the build: build_run makes the
        # final call, and a build with no readable metadata is skipped
        # there anyway.
        started_at = _started_at(reader("started.json"))
        if started_at is not None and started_at < since_cutoff:
            return build_id, None, _FILTERED
    try:
        run = build_run(build_id, reader, pr_hint, tier=tier, job=job, periodic=periodic)
    except Exception as exc:  # noqa: BLE001 -- one bad build must not kill the sweep
        print(f"warning: build {build_id}: {exc}; skipping", file=sys.stderr)
        return build_id, None, _UNFINISHED
    if run is None:
        print(f"note: build {build_id}: no finished.json; skipping", file=sys.stderr)
        return build_id, None, _UNFINISHED
    if periodic:
        run["log_url"] = spyglass_url(base)
    # Where the run was read from, when that is a bucket Deck cannot read, so
    # its links follow it (SCHEMA.md, runs[].gcs_base).
    if records_location(base):
        run["gcs_base"] = base
    return build_id, run, _RECORDED


def _read_builds(
    candidates: list[tuple[str, str]],
    gcloud: str,
    since_cutoff: datetime | None,
    unfinished: set[str] | None,
    tier: str = tiers.TIER_PRESUBMIT,
    job: str | None = None,
    periodic: bool = False,
) -> list[dict]:
    """Read `(build_id, base_url)` candidates READ_WORKERS at a time.

    The result is in ascending build-id order whatever order the reads
    finish in: candidates are sorted first and the pool's map keeps input
    order, so two collects over the same archive write the same runs[].
    """
    candidates = sorted(candidates, key=lambda c: int(c[0]))
    runs = []
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        results = pool.map(
            lambda c: _read_build(c[0], c[1], gcloud, since_cutoff, tier=tier, job=job, periodic=periodic),
            candidates,
        )
        for build_id, run, status in results:
            if status == _RECORDED:
                runs.append(run)
            elif status == _UNFINISHED and unfinished is not None:
                unfinished.add(build_id)
    return runs


def _index_build_ids(listing: str) -> list[str]:
    """The build ids named by a `gcloud storage ls` of the directory index.

    Every `<digits>.txt` object is a build; `latest-build.txt` and anything
    else under the prefix is not.
    """
    ids = []
    for line in listing.splitlines():
        name = line.strip().rsplit("/", 1)[-1]
        if not name.endswith(INDEX_POINTER_SUFFIX):
            continue
        build_id = name[: -len(INDEX_POINTER_SUFFIX)]
        if build_id.isdigit():
            ids.append(build_id)
    return ids


def _resolve_pointer(
    prefix: str, build_id: str, gcloud: str
) -> tuple[str, str | None, bool]:
    """(build_id, build directory URL with trailing slash, retry) from one pointer.

    The pointer is a one-line object holding the build directory's gs://
    path; the build id comes from the pointer's NAME, so the index decides
    which build this is and the pointer only says where it lives (a PR
    directory the collector never has to guess). The URL is None when the
    pointer cannot be read (retry: the build goes on pending_builds) or does
    not hold a gs:// path (no retry: re-reading it would not change it).
    """
    pointer = f"{prefix}{build_id}{INDEX_POINTER_SUFFIX}"
    text = _gcloud_storage(["cat", pointer], gcloud)
    if text is None:
        # The object was in the listing a moment ago, so this is a read
        # failure, not a missing build. Said in the shape the refresh
        # workflow refuses to publish on; the build lands on pending_builds
        # and is re-read next scan.
        print(
            f"warning: gcloud storage cat failed for {pointer}; build {build_id}"
            " deferred to the next scan",
            file=sys.stderr,
        )
        return build_id, None, True
    path = text.strip()
    if not path.startswith(GS_SCHEME):
        print(
            f"warning: build {build_id}: index pointer {pointer} does not hold a"
            f" {GS_SCHEME} path ({path[:POINTER_EXCERPT_CHARS]!r}); skipping",
            file=sys.stderr,
        )
        return build_id, None, False
    return build_id, path.rstrip("/") + "/", False


def discovery_index(glob: str, index_prefix: str | None) -> str | None:
    """The index prefix an incremental scan of `glob` lists, or None.

    An explicit --index-prefix wins; the default (None) derives the job's
    index from the glob's bucket and job name; an empty string disables the
    index, and so does a glob whose shape names no job -- both list the
    glob itself, as a cold sweep does.
    """
    if index_prefix == "":
        return None
    if index_prefix is not None:
        return index_prefix.rstrip("/") + "/"
    m = _PR_GLOB_SHAPE.match(glob)
    if m is None:
        print(
            f"note: no directory index derivable from {glob}; listing the glob itself",
            file=sys.stderr,
        )
        return None
    return f"{m.group('root')}/{INDEX_DIRECTORY_SEGMENT}/{m.group('job')}/"


def _unlisted_is_note(allowed: bool, after_build: int | None, stderr: str | None) -> bool:
    """The nightly's rule (runs_from_periodic), for a source that must never
    stop the gate's dashboard publishing: with nothing of it on record any
    failed listing is a note (the job may not exist yet); with a watermark,
    only a listing that matched no objects is (its index purged or moved,
    the job renamed, while a run from before sits on record) -- any other
    failure is the bucket or the grant failing, the warning line. A timeout
    is the warning line either way, from _gcloud_storage_call."""
    if not allowed:
        return False
    return after_build is None or bool(_NO_OBJECTS.search(stderr or ""))


def runs_from_index(
    index_prefix: str,
    gcloud: str = DEFAULT_GCLOUD,
    after_build: int | None = None,
    since_cutoff: datetime | None = None,
    retry_builds: frozenset[str] = frozenset(),
    unfinished: set[str] | None = None,
    tier: str = tiers.TIER_PRESUBMIT,
    unlisted_is_note: bool = False,
    empty_is_note: bool = False,
) -> list[dict]:
    """Discover builds through Prow's per-job directory index, then read them.

    One `gcloud storage ls` of the index prefix, the watermark filter on the ids it
    names, one pointer read per admitted build (concurrent), then the same
    per-build reads as the glob path. A failed listing is a warning and an
    empty result -- the refresh workflow greps for that warning and refuses
    to publish, so a stall never republishes old runs as fresh -- unless
    `unlisted_is_note` and the listing is the kind _unlisted_is_note allows,
    or `empty_is_note` and it matched no objects.
    """
    prefix = index_prefix.rstrip("/") + "/"
    listing, stderr = _gcloud_storage_call(["ls", prefix], gcloud)
    if listing is None:
        if _unlisted_is_note(unlisted_is_note, after_build, stderr) or (empty_is_note and _NO_OBJECTS.search(stderr or "")):
            print(f"note: directory index {prefix} did not list (no builds yet, or moved); nothing from it this scan", file=sys.stderr)
        else:
            print(f"warning: gcloud storage ls failed for {prefix}; nothing new this scan", file=sys.stderr)
        return []
    wanted = sorted(
        (b for b in _index_build_ids(listing) if _admitted(b, after_build, retry_builds)),
        key=int,
    )
    print(
        f"note: directory index {prefix}: {len(wanted)} build(s) to read"
        f" (watermark {after_build}, {len(retry_builds)} pending)",
        file=sys.stderr,
    )
    candidates: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        for build_id, base, retry in pool.map(
            lambda b: _resolve_pointer(prefix, b, gcloud), wanted
        ):
            if base is not None:
                candidates.append((build_id, base))
            elif retry and unfinished is not None:
                unfinished.add(build_id)
    return _read_builds(candidates, gcloud, since_cutoff, unfinished, tier=tier)


def runs_from_gcs(
    pr_globs: list[str],
    gcloud: str = DEFAULT_GCLOUD,
    after_build: int | None = None,
    since_cutoff: datetime | None = None,
    retry_builds: frozenset[str] = frozenset(),
    unfinished: set[str] | None = None,
    tier: str = tiers.TIER_PRESUBMIT,
    unlisted_is_note: bool = False,
    empty_is_note: bool = False,
) -> list[dict]:
    """Discover builds by listing the build-directory glob(s), then read them.

    The whole-archive listing grows with the archive and times out past
    ~1700 builds, so this is the cold-sweep path; an incremental scan goes
    through runs_from_index. A glob that does not list is the `warning:
    gcloud storage ls ... failed` line the refresh workflow refuses on, unless
    `unlisted_is_note` and the listing is the kind _unlisted_is_note allows,
    or `empty_is_note` and it matched no objects.
    """
    runs = []
    for glob in pr_globs:
        listing, stderr = _gcloud_storage_call(["ls", glob], gcloud)
        if listing is None:
            if _unlisted_is_note(unlisted_is_note, after_build, stderr) or (empty_is_note and _NO_OBJECTS.search(stderr or "")):
                print(f"note: glob {glob} did not list (no builds yet, or unreadable); nothing from it this scan", file=sys.stderr)
            else:
                print(f"warning: gcloud storage ls failed for {glob}; skipping", file=sys.stderr)
            continue
        candidates = _build_dirs_in_listing(listing, after_build, retry_builds)
        runs.extend(_read_builds(candidates, gcloud, since_cutoff, unfinished, tier=tier))
    return runs


def _build_dirs_in_listing(
    listing: str, after_build: int | None, retry_builds: frozenset[str]
) -> list[tuple[str, str]]:
    """The admitted `(build_id, directory URL)` pairs in a `gcloud storage ls` listing."""
    return [
        (build_id, line)
        for build_id, line in _build_dirs(listing)
        if _admitted(build_id, after_build, retry_builds)
    ]


def _periodic_job(prefix: str) -> str:
    """A periodic's job name: its log prefix's last segment."""
    return prefix.rstrip("/").rsplit("/", 1)[-1]


def _prefix_key(prefix: str) -> str:
    """What two spellings of one log prefix share: it without a trailing separator."""
    return prefix.rstrip(GS_PATH_SEPARATOR)


def runs_from_periodic(
    prefix: str,
    gcloud: str = DEFAULT_GCLOUD,
    after_build: int | None = None,
    since_cutoff: datetime | None = None,
    retry_builds: frozenset[str] = frozenset(),
    unfinished: set[str] | None = None,
    job: str | None = None,
    tier: str = tiers.TIER_NIGHTLY,
) -> list[dict]:
    """The nightly periodic's builds: list its log prefix, then read them.

    For a periodic the prefix is the directory index -- one `<build_id>/`
    per build beside `latest-build.txt` -- so the one listing names every
    build and the watermark filter runs on it directly; there is no pointer
    to resolve. Every run comes back tagged tier `nightly`, `pr` null and
    `job` = `job` (default: the prefix's last segment). A prefix that does
    not list is read three ways. A prefix with no objects (gcloud says so:
    "matched no objects") is a job that has not run there yet -- before its
    first night, or after its bucket moved while nights from the old one are
    on record -- and the nightly must never be what stops the gate's
    dashboard publishing, so that is a note and no runs, deliberately NOT
    the `warning: gcloud storage ls ... failed` line the refresh workflow refuses
    on. Any other failure with no nightly on record (no watermark) is the
    same note: the job may simply not exist yet. Once a night IS on record,
    a prefix that listed yesterday and fails today for any other reason is
    the bucket or the grant failing, and republishing would freeze the
    nightly record under a fresh generated_at with nothing said -- so that
    one is the warning line. A listing that hangs past GCLOUD_TIMEOUT_S is
    the warning line either way.
    """
    prefix = prefix.rstrip("/") + "/"
    job = job or _periodic_job(prefix)
    listing, stderr = _gcloud_storage_call(["ls", prefix], gcloud)
    if listing is None:
        if after_build is not None and not _NO_OBJECTS.search(stderr or ""):
            print(
                f"warning: gcloud storage ls failed for {prefix}; the nightly record is not"
                " refreshed this scan",
                file=sys.stderr,
            )
        else:
            print(
                f"note: nightly prefix {prefix} did not list (no builds yet, or"
                " unreadable); no nightly runs this scan",
                file=sys.stderr,
            )
        return []
    candidates = _build_dirs_in_listing(listing, after_build, retry_builds)
    print(
        f"note: nightly prefix {prefix}: {len(candidates)} build(s) to read"
        f" (watermark {after_build}, {len(retry_builds)} pending)",
        file=sys.stderr,
    )
    return _read_builds(
        candidates, gcloud, since_cutoff, unfinished, tier=tier, job=job, periodic=True
    )


def _dir_reader(base: pathlib.Path):
    """A build_run/build_release reader over one local build directory."""

    def reader(name: str) -> str | None:
        try:
            return (base / name).read_text()
        except OSError:
            return None

    return reader


def runs_from_dir(root: pathlib.Path) -> list[dict]:
    runs = []
    for build_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            run = build_run(build_dir.name, _dir_reader(build_dir))
        except Exception as exc:  # noqa: BLE001
            print(f"warning: build {build_dir.name}: {exc}; skipping", file=sys.stderr)
            continue
        if run is not None:
            runs.append(run)
    return runs


def _release_sort_key(release: dict):
    """Newest first: started time, then build id for same-second ties.

    Both halves are coerced rather than trusted. A carried-forward release
    comes from a prior data.json that only had its `build_id` validated, so
    a hand-edited file can put an int in `started` -- and comparing that to
    another entry's str raises TypeError mid-sort, losing the whole merge.
    """
    try:
        build_num = int(release["build_id"])
    except (ValueError, TypeError, KeyError):
        build_num = 0
    return (str(release.get("started") or ""), build_num)


def releases_from_gcs(
    rc_globs: list[str],
    gcloud: str = DEFAULT_GCLOUD,
    limit: int = RC_RELEASES_MAX,
    known: frozenset[str] = frozenset(),
) -> list[dict]:
    """The newest `limit` release-candidate builds under the given globs.

    The listing is free and the per-build reads are not, so both filters
    happen on the build id before anything is read: the trim to `limit`, and
    `known` -- the build ids the caller already has records for. A recorded
    release is final (build_release records nothing without a finished.json),
    so re-reading one buys nothing and costs three gcloud storage calls.
    """
    # Every glob is listed before anything is read, and the trim to `limit`
    # is taken across them all, by build id: it is the same trim the caller
    # applies to releases[] (collect's rc_limit), so a build the caller would
    # drop is never read. Trimming each glob on its own would re-read, on
    # every tick, the old bucket's builds that the newer bucket's had already
    # pushed out of releases[].
    dirs = []
    for glob in rc_globs:
        listing, stderr = _gcloud_storage_call(["ls", glob], gcloud)
        if listing is None:
            # An empty prefix is the lane's archive before its first build
            # lands there, or the old one once its builds are reaped: a
            # note, not a failed listing.
            if _NO_OBJECTS.search(stderr or ""):
                print(f"note: {glob}: no release-candidate builds listed", file=sys.stderr)
            else:
                print(f"warning: gcloud storage ls failed for {glob}; skipping", file=sys.stderr)
            continue
        dirs.extend(_build_dirs(listing))
    dirs = sorted(dirs, key=lambda d: int(d[0]), reverse=True)
    if len(dirs) > limit:
        print(
            f"note: {len(dirs)} release-candidate builds listed under {len(rc_globs)} prefix(es),"
            f" reading the newest {limit}",
            file=sys.stderr,
        )
        dirs = dirs[:limit]
    dirs = [d for d in dirs if d[0] not in known]
    releases = []
    for build_id, line in dirs:
        try:
            release = build_release(build_id, _gcs_reader(line, gcloud))
        except Exception as exc:  # noqa: BLE001 -- one bad build must not kill the sweep
            print(f"warning: rc build {build_id}: {exc}; skipping", file=sys.stderr)
            continue
        if release is None:
            print(f"note: rc build {build_id}: no finished.json; skipping", file=sys.stderr)
            continue
        # Where the build lives, by the same rule as runs[] (SCHEMA.md,
        # releases[].gcs_base): only for a bucket Deck cannot read, so the
        # Brief's row links the Console; a release in the old bucket
        # keeps its Spyglass artifacts_url, which still renders it.
        if records_location(line):
            release["gcs_base"] = line
        releases.append(release)
    return releases


def releases_from_dir(root: pathlib.Path) -> list[dict]:
    releases = []
    for build_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            release = build_release(build_dir.name, _dir_reader(build_dir))
        except Exception as exc:  # noqa: BLE001
            print(f"warning: rc build {build_dir.name}: {exc}; skipping", file=sys.stderr)
            continue
        if release is not None:
            releases.append(release)
    return releases


# --------------------------------------------------------------------------
# Incremental merge (--merge-with)
# --------------------------------------------------------------------------


def _plausible_run(run) -> bool:
    """Whether a prior run carries every field the aggregation indexes.

    build_cases subscripts run["tasks"], task["name"], task["result"],
    task["duration_s"] and task["outcome_validity"]; a prior file missing any
    of them would crash mid-merge, so an implausible run distrusts the WHOLE
    prior file (it is self-written -- any anomaly means corruption).
    """
    if not isinstance(run, dict) or not isinstance(run.get("build_id"), str):
        return False
    tasks = run.get("tasks")
    if not isinstance(tasks, list):
        return False
    return all(
        isinstance(task, dict)
        and isinstance(task.get("name"), str)
        and task.get("result") in ("pass", "fail", "infra")
        and "duration_s" in task
        and "outcome_validity" in task
        for task in tasks
    )


def load_prior(source: str, gcloud: str = DEFAULT_GCLOUD) -> dict | None:
    """An existing data.json parsed whole, or None when it cannot be trusted.

    None -- never an exception -- for every failure mode: file or object
    missing (the first armed run has no prior), unreadable, truncated by a
    partial download, not schema v1, or runs that do not look like this
    collector's output. The caller degrades to a bounded fresh sweep.
    """
    if source.startswith("gs://"):
        text = _gcloud_storage(["cat", source], gcloud)
        if text is None:
            print(
                f"warning: --merge-with {source}: gcloud storage cat failed (missing object"
                " or unreadable bucket); treating as a first run",
                file=sys.stderr,
            )
            return None
    else:
        try:
            text = pathlib.Path(source).read_text()
        except OSError as exc:
            print(
                f"warning: --merge-with {source}: {exc}; treating as a first run",
                file=sys.stderr,
            )
            return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        print(
            f"warning: --merge-with {source}: not valid JSON ({exc});"
            " discarding the prior data",
            file=sys.stderr,
        )
        return None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        version = data.get("schema_version") if isinstance(data, dict) else "n/a"
        print(
            f"warning: --merge-with {source}: schema_version {version!r} is not"
            f" {SCHEMA_VERSION}; discarding the prior data",
            file=sys.stderr,
        )
        return None
    runs = data.get("runs")
    if not isinstance(runs, list) or not all(_plausible_run(run) for run in runs):
        print(
            f"warning: --merge-with {source}: runs[] does not look like this"
            " collector's output; discarding the prior data",
            file=sys.stderr,
        )
        return None
    return data


def load_prior_runs(source: str, gcloud: str = DEFAULT_GCLOUD) -> list[dict] | None:
    """The runs of an existing data.json, or None when it cannot be trusted."""
    data = load_prior(source, gcloud)
    return None if data is None else data["runs"]


def pending_from_prior(data: dict) -> dict[str, str]:
    """The prior file's pending_builds as {build_id: first_seen}.

    pending_builds is a retry hint, not history: dropping it merely delays
    the listed builds until the next cold sweep re-finds them. So unlike an
    implausible runs[] -- which distrusts the whole file -- a malformed
    entry only discards this field, with a warning.
    """
    entries = data.get("pending_builds")
    if entries is None:
        return {}
    pending: dict[str, str] = {}
    valid = isinstance(entries, list)
    if valid:
        for entry in entries:
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("build_id"), str)
                and entry["build_id"].isdigit()
                and isinstance(entry.get("first_seen"), str)
            ):
                pending[entry["build_id"]] = entry["first_seen"]
            else:
                valid = False
                break
    if not valid:
        print(
            "warning: prior pending_builds is malformed; ignoring it (the"
            " affected builds return on the next cold sweep)",
            file=sys.stderr,
        )
        return {}
    return pending


def _pending_expired(first_seen: str, now: datetime) -> bool:
    """Whether a pending entry is past PENDING_RETRY_DAYS (unparseable == yes)."""
    try:
        seen = datetime.fromisoformat(first_seen)
    except ValueError:
        return True
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return now - seen > timedelta(days=PENDING_RETRY_DAYS)


def _forge_lane_sources(
    lane_globs: dict[str, list[str]] | None,
    lane_nightly_prefixes: dict[str, list[str]] | None,
    gitlab_globs: list[str] | None,
    gitlab_nightly_prefix: str | None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Each forge tier's pull-request globs and nightly prefixes, the GitLab
    lane's own arguments folded in, each listed once in the order given.
    A tier that is not a forge lane's is refused: its runs would be tagged
    with a tier no section reads, and so be collected and shown nowhere."""
    globs: dict[str, list[str]] = {}
    prefixes: dict[str, list[str]] = {}
    for target, given in ((globs, lane_globs or {}), (prefixes, lane_nightly_prefixes or {})):
        for tier, values in given.items():
            if tier not in tiers.FORGE_TIERS:
                raise ValueError(f"{tier!r} is not a forge lane's tier ({', '.join(tiers.FORGE_TIERS)})")
            for value in values or []:
                if value not in target.setdefault(tier, []):
                    target[tier].append(value)
    for glob in gitlab_globs or []:
        if glob not in globs.setdefault(tiers.TIER_GITLAB, []):
            globs[tiers.TIER_GITLAB].append(glob)
    if gitlab_nightly_prefix and gitlab_nightly_prefix not in prefixes.setdefault(tiers.TIER_GITLAB, []):
        prefixes[tiers.TIER_GITLAB].append(gitlab_nightly_prefix)
    return globs, prefixes


def _glob_job(glob: str) -> str | None:
    """The job a pull-request glob names (its directory before the build), or
    None for a glob not of that shape."""
    match = _PR_GLOB_SHAPE.match(glob)
    return match.group("job") if match else None


def _forge_lane_watermarks(prior: list[dict]) -> dict[tuple[str, str | None, bool], int | None]:
    """(tier, job, night) -> the newest build on record for that forge lane
    job, plus (tier, None, night) over the whole tier for a glob that names
    no job. A night is a run with no pull request."""
    groups: dict[tuple[str, str | None, bool], list[dict]] = {}
    for run in prior:
        if not tiers.is_forge(run):
            continue
        night = run.get("pr") is None
        tier = tiers.run_tier(run)
        groups.setdefault((tier, None, night), []).append(run)
        if isinstance(run.get("job"), str) and run["job"]:
            groups.setdefault((tier, run["job"], night), []).append(run)
    return {key: newest_build_id(runs) for key, runs in groups.items()}


def _forge_lane_pull_runs(
    tier: str,
    globs: list[str],
    gcloud: str,
    lane_after: dict[tuple[str, str | None, bool], int | None],
    since_cutoff: datetime | None,
    retry_builds: frozenset[str],
    unfinished: set[str],
    index_prefix: str | None,
    notes: list[str] | None = None,
) -> list[dict]:
    """One forge lane's pull-request builds, each job above its own
    watermark, read through the job's directory index (one per job, however
    many globs name it), else the glob itself.

    An explicit --index-prefix is the presubmit's index; a lane's is derived
    from its own glob (an empty string still disables both). Unlike the
    presubmit, a lane takes its index on the cold path too: the archive-wide
    glob walks every pull request's directory (minutes, growing with the
    archive, past the listing timeout near 1,700) on every tick until the
    lane's first run is on record, which for an on-demand lane is
    indefinitely, and a timeout is the refusal line. The index answers
    "nothing yet" in one flat listing, and that is a note. A lane that has
    not run yet, or whose index was purged or moved while a run sits on
    record, lists nothing: a note on either path (_unlisted_is_note)."""
    lane_index = index_prefix if index_prefix == "" else None
    by_job: dict[str | None, tuple[list[str], list[str]]] = {}
    for glob in globs:
        job = _glob_job(glob)
        indexes, glob_only = by_job.setdefault(job, ([], []))
        prefix = discovery_index(glob, lane_index)
        if prefix is None:
            glob_only.append(glob)
        elif prefix not in indexes:
            indexes.append(prefix)
    out: list[dict] = []
    for job, (indexes, glob_only) in by_job.items():
        after = lane_after.get((tier, job, False))
        before = len(out)
        for prefix in indexes:
            out.extend(
                runs_from_index(
                    prefix, gcloud, after_build=after, since_cutoff=since_cutoff,
                    retry_builds=retry_builds, unfinished=unfinished, tier=tier,
                    unlisted_is_note=True,
                )
            )
        if glob_only:
            out.extend(
                runs_from_gcs(
                    glob_only, gcloud, after_build=after, since_cutoff=since_cutoff,
                    retry_builds=retry_builds, unfinished=unfinished, tier=tier,
                    unlisted_is_note=True,
                )
            )
        if notes is not None:
            named = f" {job}" if len(by_job) > 1 and job else ""
            notes.append(f"{tier} scan{named} resumed above build {after}, {len(out) - before} new")
    return out


def _forge_lane_night_runs(
    tier: str,
    prefixes: list[str],
    gcloud: str,
    lane_after: dict[tuple[str, str | None, bool], int | None],
    since_cutoff: datetime | None,
    retry_builds: frozenset[str],
    unfinished: set[str],
    notes: list[str] | None = None,
) -> list[dict]:
    """One forge lane's nights: each nightly read as a periodic (its prefix
    is its index, pr null, log_url set) above its own job's watermark; the
    nightly's rule on a listing that fails (runs_from_periodic) applies, so
    a night that has not run yet is a note."""
    out: list[dict] = []
    for prefix in prefixes:
        job = _periodic_job(prefix)
        after = lane_after.get((tier, job, True))
        before = len(out)
        out.extend(
            runs_from_periodic(
                prefix, gcloud, after_build=after,
                since_cutoff=since_cutoff, retry_builds=retry_builds, unfinished=unfinished, tier=tier,
            )
        )
        if notes is not None:
            named = f" {job}" if len(prefixes) > 1 else ""
            notes.append(f"{tier} nights{named} resumed above build {after}, {len(out) - before} new")
    return out


def newest_build_id(runs: list[dict]) -> int | None:
    """The numeric watermark the incremental GCS scan resumes above."""
    ids = [int(r["build_id"]) for r in runs if str(r.get("build_id", "")).isdigit()]
    return max(ids) if ids else None


def merge_runs(prior: list[dict], fresh: list[dict]) -> list[dict]:
    """Union by build_id, freshly parsed wins, sorted oldest first.

    Fresh wins so a re-read of an overlapping build (a --from-dir merge, or a
    watermark edge case) reflects what the source says NOW; a finished build
    never changes, so the choice only matters when the prior copy was bad.
    """
    by_id = {run["build_id"]: run for run in prior}
    for run in fresh:
        by_id[run["build_id"]] = run
    return sorted(by_id.values(), key=_run_sort_key)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def _run_sort_key(run: dict):
    started = run.get("started") or ""
    try:
        build_num = int(run["build_id"])
    except (ValueError, TypeError):
        build_num = 0
    return (started, build_num)


def collect(
    pr_globs: list[str] | None = None,
    from_dir: pathlib.Path | None = None,
    repo_root: pathlib.Path = REPO_ROOT,
    gcloud: str = DEFAULT_GCLOUD,
    gh: str | None = None,
    merge_with: str | None = None,
    since_days: float | None = None,
    now: datetime | None = None,
    stale_after_s: int | None = None,
    index_prefix: str | None = None,
    nightly_prefix: str | None = None,
    nightly_job: str | None = None,
    nightly_writers_prefix: str | None = None,
    nightly_main_b_prefix: str | None = None,
    nightly_main_c_prefix: str | None = None,
    nightly_main_d_prefix: str | None = None,
    nightly_main_e_prefix: str | None = None,
    nightly_writers_b_prefix: str | None = None,
    nightly_writers_c_prefix: str | None = None,
    rc_globs: list[str] | None = None,
    rc_from_dir: pathlib.Path | None = None,
    rc_limit: int = RC_RELEASES_MAX,
    gitlab_globs: list[str] | None = None,
    gitlab_nightly_prefix: str | None = None,
    lane_globs: dict[str, list[str]] | None = None,
    lane_nightly_prefixes: dict[str, list[str]] | None = None,
    slack_lane_prefix: str | None = None,
    validated_capabilities: bool = False,
    validated_runner=None,
) -> dict:
    # gh=None skips pr_merged resolution entirely (runs carry no key), which
    # keeps library callers and unit tests hermetic; the CLI passes its --gh
    # default so a normal collect resolves best-effort. `now` anchors the
    # pr_merged resolution window and the pending-build/--since-days clocks
    # (tests pin it; the CLI leaves it None). index_prefix is the
    # --index-prefix tri-state: None derives each glob's job index, "" turns
    # the index off, anything else is listed as given. nightly_prefix is
    # what asks for the nightly periodic to be scanned at all (None: it is
    # not), the way --pr-glob asks for the presubmit; nightly_job labels
    # the runs it yields. The other nightly_*_prefix arguments ask the same
    # for the writers, main-b to main-e, writers-b and writers-c periodics,
    # whose job is each prefix's last segment. lane_globs and lane_nightly_prefixes map a
    # forge tier (tiers.FORGE_TIERS) to its pull-request globs and its
    # nightlies' prefixes; gitlab_globs and gitlab_nightly_prefix are the
    # GitLab lane's, folded in.
    now_dt = now or datetime.now(timezone.utc)
    lane_globs, lane_nightly_prefixes = _forge_lane_sources(
        lane_globs, lane_nightly_prefixes, gitlab_globs, gitlab_nightly_prefix
    )
    prior: list[dict] = []
    retry: dict[str, str] = {}  # build_id -> first_seen, still worth re-reading
    # The retry ids the nightly's listing named (or the prior tagged): their
    # pending_builds entry carries the tier, so a consumer whose columns are
    # the presubmit's (the Grid) can keep a night in flight off them.
    nightly_pending: set[str] = set()
    # The forge lanes' retry ids, each with its lane's tier: the lane that
    # listed a build retries it, and its pending entry carries the tier.
    lane_pending: dict[str, str] = {}
    # And where each of those sits, as Spyglass shows it: the prior's entry
    # when it carried one, else the prefix this scan listed the build under.
    nightly_pending_urls: dict[str, str] = {}
    # One watermark per source. Prow's build ids are one global sequence
    # ordered by start, so the newest presubmit id (dozens of builds a day)
    # is normally above every nightly id (one a day); the newest id on
    # record says what one source has seen, not the other. The nightly's
    # periodics are separate sources (DEFAULT_NIGHTLY_WRITERS_JOB,
    # DEFAULT_NIGHTLY_MAIN_B_JOB to DEFAULT_NIGHTLY_MAIN_E_JOB, DEFAULT_NIGHTLY_WRITERS_B_JOB,
    # DEFAULT_NIGHTLY_WRITERS_C_JOB): a nightly run of a part's job counts
    # towards that job's watermark, every other nightly run towards the
    # main one's, as all of them did before the split.
    writers_job = _periodic_job(nightly_writers_prefix) if nightly_writers_prefix else DEFAULT_NIGHTLY_WRITERS_JOB
    main_b_job = _periodic_job(nightly_main_b_prefix) if nightly_main_b_prefix else DEFAULT_NIGHTLY_MAIN_B_JOB
    main_c_job = _periodic_job(nightly_main_c_prefix) if nightly_main_c_prefix else DEFAULT_NIGHTLY_MAIN_C_JOB
    main_d_job = _periodic_job(nightly_main_d_prefix) if nightly_main_d_prefix else DEFAULT_NIGHTLY_MAIN_D_JOB
    main_e_job = _periodic_job(nightly_main_e_prefix) if nightly_main_e_prefix else DEFAULT_NIGHTLY_MAIN_E_JOB
    writers_b_job = _periodic_job(nightly_writers_b_prefix) if nightly_writers_b_prefix else DEFAULT_NIGHTLY_WRITERS_B_JOB
    writers_c_job = _periodic_job(nightly_writers_c_prefix) if nightly_writers_c_prefix else DEFAULT_NIGHTLY_WRITERS_C_JOB
    # One row per part flag, in the order the flags are listed; the dedupe
    # below rewrites a row's prefix and job in place.
    part_sources = [
        ["--nightly-writers-prefix", nightly_writers_prefix, writers_job, DEFAULT_NIGHTLY_WRITERS_JOB],
        ["--nightly-main-b-prefix", nightly_main_b_prefix, main_b_job, DEFAULT_NIGHTLY_MAIN_B_JOB],
        ["--nightly-main-c-prefix", nightly_main_c_prefix, main_c_job, DEFAULT_NIGHTLY_MAIN_C_JOB],
        ["--nightly-main-d-prefix", nightly_main_d_prefix, main_d_job, DEFAULT_NIGHTLY_MAIN_D_JOB],
        ["--nightly-main-e-prefix", nightly_main_e_prefix, main_e_job, DEFAULT_NIGHTLY_MAIN_E_JOB],
        ["--nightly-writers-b-prefix", nightly_writers_b_prefix, writers_b_job, DEFAULT_NIGHTLY_WRITERS_B_JOB],
        ["--nightly-writers-c-prefix", nightly_writers_c_prefix, writers_c_job, DEFAULT_NIGHTLY_WRITERS_C_JOB],
    ]
    # A part flag naming a job an earlier flag already lists (the main
    # job, or the writers job under --nightly-main-b-prefix) would list it
    # twice and take that job's runs out of its own watermark: list each
    # job once, under the first flag that names it, and drop the later one.
    # --nightly-job renames the main flag's job, so a part flag can name the
    # main flag's prefix under another job: list that prefix once as well,
    # or its runs are read twice and filed under the part flag's job. Only
    # the main flag can collide this way: a part flag's job is its prefix's
    # last segment, so two part flags naming one prefix name one job. The
    # runs of a flag dropped for its prefix are the main flag's, under the
    # main flag's job, so that flag gets no warning about the part its
    # runs file as.
    main_job = (nightly_job or _periodic_job(nightly_prefix)) if nightly_prefix else None
    main_prefix_key = _prefix_key(nightly_prefix) if nightly_prefix else None
    listed_by: dict[str, str] = {main_job: "--nightly-prefix"} if main_job is not None else {}
    for source in part_sources:
        flag, prefix, job, default = source
        if not prefix:
            continue
        names_main_prefix = job not in listed_by and _prefix_key(prefix) == main_prefix_key
        if job != default and not names_main_prefix:
            # nightly.py tells the part by this job name alone.
            part = nightly.night_part({"job": job})
            print(
                f"warning: {flag} {prefix} names job {job}, not {default};"
                f" the report files its runs as the {part} part",
                file=sys.stderr,
            )
        if job in listed_by:
            print(f"warning: {flag} names job {job}, as {listed_by[job]} does; listing it once", file=sys.stderr)
            source[1], source[2] = None, default
        elif names_main_prefix:
            print(f"warning: {flag} names prefix {prefix}, as --nightly-prefix does; listing it once", file=sys.stderr)
            source[1], source[2] = None, default
        else:
            listed_by[job] = flag
    (_, nightly_writers_prefix, writers_job, _), (_, nightly_main_b_prefix, main_b_job, _), (_, nightly_main_c_prefix, main_c_job, _), (_, nightly_main_d_prefix, main_d_job, _), (_, nightly_main_e_prefix, main_e_job, _), (_, nightly_writers_b_prefix, writers_b_job, _), (_, nightly_writers_c_prefix, writers_c_job, _) = part_sources
    # The mirror case: --nightly-prefix itself naming a part's job. Its runs
    # are the main source here, so only the part jobs it does not name are
    # kept out of the main watermark; otherwise every run it lists would be.
    part_jobs = {j for j in (writers_job, main_b_job, main_c_job, main_d_job, main_e_job, writers_b_job, writers_c_job) if j != main_job}
    if main_job is not None and main_job in (DEFAULT_NIGHTLY_WRITERS_JOB, DEFAULT_NIGHTLY_MAIN_B_JOB, DEFAULT_NIGHTLY_MAIN_C_JOB, DEFAULT_NIGHTLY_MAIN_D_JOB, DEFAULT_NIGHTLY_MAIN_E_JOB, DEFAULT_NIGHTLY_WRITERS_B_JOB, DEFAULT_NIGHTLY_WRITERS_C_JOB):
        print(f"warning: --nightly-prefix names job {main_job}, a part's job; the report files its runs as the {nightly.night_part({'job': main_job})} part", file=sys.stderr)
    after_build = None
    nightly_after = None
    writers_after = None
    main_b_after = None
    main_c_after = None
    main_d_after = None
    main_e_after = None
    writers_b_after = None
    writers_c_after = None
    # Each forge lane job's own watermark, (tier, job, night) -> newest id:
    # a lane's jobs (its pull-request job, a today and a next nightly) run on
    # their own schedules, so one watermark per tier would skip the slower
    # job's builds once the faster one is past them.
    lane_after: dict[tuple[str, str | None, bool], int | None] = {}
    prior_data: dict | None = None
    if merge_with is not None:
        prior_data = load_prior(merge_with, gcloud)
        if prior_data is not None:
            prior = prior_data["runs"]
            after_build = newest_build_id(tiers.presubmit_runs(prior))
            nightly_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") not in part_jobs])
            writers_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == writers_job])
            main_b_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == main_b_job])
            main_c_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == main_c_job])
            main_d_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == main_d_job])
            main_e_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == main_e_job])
            writers_b_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == writers_b_job])
            writers_c_after = newest_build_id([r for r in tiers.nightly_runs(prior) if r.get("job") == writers_c_job])
            lane_after = _forge_lane_watermarks(prior)
            for build_id, first_seen in pending_from_prior(prior_data).items():
                if _pending_expired(first_seen, now_dt):
                    print(
                        f"note: build {build_id}: still unfinished after"
                        f" {PENDING_RETRY_DAYS:g} days on pending_builds;"
                        " giving up on it",
                        file=sys.stderr,
                    )
                else:
                    retry[build_id] = first_seen
            for entry in prior_data.get("pending_builds") if isinstance(prior_data.get("pending_builds"), list) else []:
                if isinstance(entry, dict) and entry.get("build_id") in retry and tiers.is_nightly(entry):
                    nightly_pending.add(entry["build_id"])
                    if isinstance(entry.get("log_url"), str):
                        nightly_pending_urls[entry["build_id"]] = entry["log_url"]
                elif isinstance(entry, dict) and entry.get("build_id") in retry and tiers.is_forge(entry):
                    lane_pending[entry["build_id"]] = tiers.run_tier(entry)
        # No usable prior -- or a prior that yields no numeric watermark --
        # means the incremental scan cannot resume, and an unbounded cold
        # sweep is ~3 gcloud storage calls per archived build. Bound the recovery
        # unless the caller already did.
        if after_build is None and since_days is None:
            since_days = DEGRADED_SINCE_DAYS
            print(
                f"warning: no incremental watermark from --merge-with; bounding"
                f" the fresh sweep to the last {DEGRADED_SINCE_DAYS:g} days",
                file=sys.stderr,
            )

    since_cutoff = None
    if since_days is not None:
        since_cutoff = now_dt - timedelta(days=since_days)

    fresh: list[dict] = []
    unfinished: set[str] = set()
    if from_dir is not None:
        fresh.extend(runs_from_dir(from_dir))
    # GCS discovery. --pr-glob is still what asks for a GCS scan at all
    # (--merge-with alone recomputes without touching the bucket); the index
    # decides HOW that scan finds builds once there is a watermark to resume
    # above: one flat listing of the glob's job index, then only the new
    # builds. Without a watermark -- a cold sweep -- or with the index
    # disabled or underivable, the glob is listed as before. A job's index
    # is listed once however many globs name it, and a build is never read
    # through both paths.
    indexes: list[str] = []
    glob_only: list[str] = []
    for glob in pr_globs or []:
        prefix = discovery_index(glob, index_prefix) if after_build is not None else None
        if prefix is None:
            glob_only.append(glob)
        elif prefix not in indexes:
            indexes.append(prefix)
    # The presubmit's retries are its own pending builds; a forge lane's or a
    # nightly one is retried by its source, which knows where it lives.
    presubmit_retry = frozenset(b for b in retry if b not in lane_pending and b not in nightly_pending)
    # An index that matched no objects is a note here: the lanes moved
    # buckets, so the new index holds nothing until their first run lands and
    # the old one may be purged later. Any other failure keeps the warning the
    # refresh workflow refuses to publish on (`empty_is_note`, not the lane
    # rule `unlisted_is_note`, which on a cold sweep would note every failure).
    for prefix in indexes:
        fresh.extend(
            runs_from_index(
                prefix,
                gcloud,
                after_build=after_build,
                since_cutoff=since_cutoff,
                retry_builds=presubmit_retry,
                unfinished=unfinished,
                empty_is_note=True,
            )
        )
    # The cold sweep (no watermark) lists the globs; a glob that matched no
    # objects is the same note as the index above, for the same reason.
    if glob_only:
        fresh.extend(
            runs_from_gcs(
                glob_only,
                gcloud,
                after_build=after_build,
                since_cutoff=since_cutoff,
                retry_builds=presubmit_retry,
                unfinished=unfinished,
                empty_is_note=True,
            )
        )
    # The forge lanes (tiers.FORGE_TIERS): each lane's pull-request builds
    # and nights, tagged with its tier, each job above its own watermark;
    # their unfinished builds are tagged the same on pending_builds, so the
    # lane that listed them retries them and they never raise the presubmit's
    # watermark.
    lane_notes: list[str] = []
    for tier in tiers.FORGE_TIERS:
        globs = lane_globs.get(tier) or []
        prefixes = lane_nightly_prefixes.get(tier) or []
        if not globs and not prefixes:
            continue
        lane_retry = frozenset(b for b in retry if lane_pending.get(b) == tier)
        listed_before = set(unfinished)
        lane_fresh = _forge_lane_pull_runs(
            tier, globs, gcloud, lane_after, since_cutoff, lane_retry, unfinished, index_prefix, lane_notes
        )
        night_fresh = _forge_lane_night_runs(
            tier, prefixes, gcloud, lane_after, since_cutoff, lane_retry, unfinished, lane_notes
        )
        for build_id in unfinished - listed_before:
            lane_pending[build_id] = tier
        fresh.extend(lane_fresh)
        fresh.extend(night_fresh)
    # The nightly periodics, each above its own watermark. The shared retry
    # list is safe to hand over whole: a pending id is only re-read where
    # its source's listing names it, and no id is in two listings.
    nightly_fresh: list[dict] = []
    writers_fresh: list[dict] = []
    main_b_fresh: list[dict] = []
    main_c_fresh: list[dict] = []
    main_d_fresh: list[dict] = []
    main_e_fresh: list[dict] = []
    writers_b_fresh: list[dict] = []
    writers_c_fresh: list[dict] = []
    for prefix, job, after, out in (
        (nightly_prefix, nightly_job, nightly_after, nightly_fresh),
        (nightly_writers_prefix, None, writers_after, writers_fresh),
        (nightly_main_b_prefix, None, main_b_after, main_b_fresh),
        (nightly_main_c_prefix, None, main_c_after, main_c_fresh),
        (nightly_main_d_prefix, None, main_d_after, main_d_fresh),
        (nightly_main_e_prefix, None, main_e_after, main_e_fresh),
        (nightly_writers_b_prefix, None, writers_b_after, writers_b_fresh),
        (nightly_writers_c_prefix, None, writers_c_after, writers_c_fresh),
    ):
        if not prefix:
            continue
        listed_before = set(unfinished)
        out.extend(
            runs_from_periodic(
                prefix,
                gcloud,
                after_build=after,
                since_cutoff=since_cutoff,
                retry_builds=frozenset(retry),
                unfinished=unfinished,
                job=job,
            )
        )
        nightly_pending |= unfinished - listed_before
        for build_id in unfinished - listed_before:
            nightly_pending_urls.setdefault(build_id, spyglass_url(prefix.rstrip("/") + f"/{build_id}/"))
        fresh.extend(out)
    if merge_with is not None:
        print(
            f"note: merged {len(prior)} prior runs with {len(fresh)} newly"
            f" collected (GCS scan resumed above build {after_build}"
            f" via {'the directory index' if indexes else 'the build-dir glob'},"
            f" retrying {len(retry)} pending"
            + (
                f"; nightly scan resumed above build {nightly_after},"
                f" {len(nightly_fresh)} new"
                if nightly_prefix
                else ""
            )
            + (
                f"; writers scan resumed above build {writers_after},"
                f" {len(writers_fresh)} new"
                if nightly_writers_prefix
                else ""
            )
            + (
                f"; main-b scan resumed above build {main_b_after},"
                f" {len(main_b_fresh)} new"
                if nightly_main_b_prefix
                else ""
            )
            + (
                f"; main-c scan resumed above build {main_c_after},"
                f" {len(main_c_fresh)} new"
                if nightly_main_c_prefix
                else ""
            )
            + (
                f"; main-d scan resumed above build {main_d_after},"
                f" {len(main_d_fresh)} new"
                if nightly_main_d_prefix
                else ""
            )
            + (
                f"; main-e scan resumed above build {main_e_after},"
                f" {len(main_e_fresh)} new"
                if nightly_main_e_prefix
                else ""
            )
            + (
                f"; writers-b scan resumed above build {writers_b_after},"
                f" {len(writers_b_fresh)} new"
                if nightly_writers_b_prefix
                else ""
            )
            + (
                f"; writers-c scan resumed above build {writers_c_after},"
                f" {len(writers_c_fresh)} new"
                if nightly_writers_c_prefix
                else ""
            )
            + "".join(f"; {note}" for note in lane_notes)
            + ")",
            file=sys.stderr,
        )
    runs = merge_runs(prior, fresh)
    if gh is not None:
        # After merge_runs so runs carried forward from --merge-with are
        # covered too: a prior false/null within PR_MERGED_WINDOW_DAYS is
        # re-asked, a prior true is terminal and never re-asked.
        annotate_pr_merged(runs, gh, now=now)

    # The next scan's retry list: every build listed but not (yet) recorded
    # -- still running, or its finished.json unreadable this sweep -- keeps
    # its original first_seen so the PENDING_RETRY_DAYS clock runs from the
    # first sighting, and anything that made it into runs[] drops off.
    recorded = {run["build_id"] for run in runs}
    pending = {b: seen for b, seen in retry.items() if b not in recorded}
    for build_id in unfinished - recorded:
        pending.setdefault(build_id, now_dt.isoformat())

    data = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "logs",
        "runs": runs,
        "cases": build_cases(runs, repo_root),
        "coverage": coverage(repo_root),
    }
    if pending:
        data["pending_builds"] = [
            {
                "build_id": build_id,
                "first_seen": pending[build_id],
                **({tiers.TIER_KEY: tiers.TIER_NIGHTLY} if build_id in nightly_pending else {tiers.TIER_KEY: lane_pending[build_id]} if build_id in lane_pending else {}),
                **({"log_url": nightly_pending_urls[build_id]} if nightly_pending_urls.get(build_id) else {}),
            }
            for build_id in sorted(pending, key=int)
        ]
    if stale_after_s is not None:
        # The renderer's freshness badge trips this many seconds after
        # generated_at. The publisher sets it to its own cadence with slack,
        # so the badge means "the refresh job missed ticks", not jitter.
        data["stale_after_s"] = stale_after_s

    # releases[] rides --merge-with the way runs[] does, for the same reason
    # and by a simpler rule: a recorded release is final, so the prior file's
    # list is carried forward and the RC sweep only reads the build ids it
    # does not already cover. A run given no RC source at all still carries
    # the prior list forward untouched -- the refresh job is armed with
    # --rc-glob separately from --pr-glob, and an unarmed tick must not
    # silently empty the Releases section of a dashboard that had one.
    prior_releases = []
    if merge_with is not None and prior_data is not None:
        raw = prior_data.get("releases")
        if isinstance(raw, list):
            prior_releases = [
                r for r in raw if isinstance(r, dict) and isinstance(r.get("build_id"), str)
            ]
    by_id = {r["build_id"]: r for r in prior_releases}
    if rc_from_dir is not None:
        for release in releases_from_dir(rc_from_dir):
            by_id[release["build_id"]] = release
    if rc_globs:
        for release in releases_from_gcs(
            rc_globs, gcloud, limit=rc_limit, known=frozenset(by_id)
        ):
            by_id[release["build_id"]] = release
    if by_id:
        # Trimmed as well as read-bounded: without this the carried-forward
        # list grows without limit as the RC archive does.
        data["releases"] = sorted(by_id.values(), key=_release_sort_key, reverse=True)[:rc_limit]
    # The Slack lane's overhead, newest first: this scan's read merged over the
    # prior file's by build, so a failed read keeps what was there.
    prior_overhead = (prior_data or {}).get("slack_overhead")
    known = [_slack_overhead_entry(o["build_id"], o.get("date"), o) for o in prior_overhead if isinstance(o, dict)
             and isinstance(o.get("build_id"), str) and o["build_id"].isdecimal()] if isinstance(prior_overhead, list) else []
    fresh = slack_overheads_from_gcs(gcloud, slack_lane_prefix, known=frozenset(o["build_id"] for o in known)) if slack_lane_prefix else []
    by_build = {o["build_id"]: o for o in known} | {o["build_id"]: o for o in fresh}
    if by_build:
        data["slack_overhead"] = sorted(by_build.values(), key=lambda o: int(o["build_id"]), reverse=True)[:SLACK_OVERHEAD_NIGHTS]
    prior_validated = (prior_data or {}).get(VALIDATED_FIELD)
    if validated_capabilities:
        # Imported here: validated_capabilities reaches periodics, which imports this module.
        try:
            from . import validated_capabilities as validated
        except ImportError:
            import validated_capabilities as validated
        runner = validated_runner or subprocess.run
        data[VALIDATED_FIELD] = validated.collect_field(prior_validated, now_dt, repo_root, runner=runner)
    elif isinstance(prior_validated, dict):
        data[VALIDATED_FIELD] = prior_validated
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--pr-glob",
        action="append",
        default=[],
        metavar="GS_GLOB",
        help="gs:// glob of Prow build dirs, e.g. gs://kube-agents-evals-presubmit-logs/"
        "pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test/*"
        " (repeatable). Discovers builds only for a cold sweep (no watermark"
        " from --merge-with); with a watermark, --index-prefix is listed"
        " instead",
    )
    parser.add_argument(
        "--gitlab-pr-glob",
        action="append",
        default=[],
        metavar="GS_GLOB",
        help="gs:// glob of the GitLab lane's Prow build dirs, e.g."
        " gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/*/"
        "pull-kube-agents-smoke-test-gitlab/* (repeatable). Read through"
        " the job's own directory index, whole on a cold sweep and above its"
        " own watermark after; its runs carry tier=gitlab and count in no"
        " gate verdict",
    )
    parser.add_argument(
        "--index-prefix",
        default=None,
        metavar="GS_PREFIX",
        help="Prow's per-job directory index (one <build_id>.txt pointer per"
        " build), listed once to find the builds above the watermark instead"
        " of walking every PR directory. Default: derived from each --pr-glob"
        " as gs://<bucket>/pr-logs/directory/<job>/. Pass an empty string to"
        " disable it and list the glob even with a watermark",
    )
    parser.add_argument(
        "--nightly-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the nightly periodic from this Prow log prefix"
        " (gs://<bucket>/logs/<job>/, one directory per build; for a periodic"
        " the prefix is its own directory index). Given without a value:"
        f" {DEFAULT_NIGHTLY_PREFIX}. Omitted: no nightly scan. Its runs carry"
        " tier=nightly, pr=null, and their own incremental watermark",
    )
    parser.add_argument(
        "--gitlab-nightly-prefix",
        nargs="?",
        const=DEFAULT_GITLAB_NIGHTLY_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the GitLab lane's nightly periodic from this Prow log"
        f" prefix (given without a value: {DEFAULT_GITLAB_NIGHTLY_PREFIX}). Its"
        " runs carry tier=gitlab, pr=null, job the prefix's last segment, and"
        " their own watermark apart from the lane's pull-request builds",
    )
    parser.add_argument(
        "--lane-pr-glob",
        action="append",
        default=[],
        metavar="TIER=GS_GLOB",
        help="a forge lane's pull-request build dirs, as --gitlab-pr-glob is the"
        " GitLab lane's, with the lane's tier first: one of "
        + ", ".join(tiers.FORGE_TIERS)
        + " (repeatable). Its runs carry that tier and count in no gate verdict",
    )
    parser.add_argument(
        "--lane-nightly-prefix",
        action="append",
        default=[],
        metavar="TIER=GS_PREFIX",
        help="a forge lane's scheduled job at any cadence, as"
        " --gitlab-nightly-prefix is the GitLab lane's nightly, with the lane's"
        " tier first (repeatable: a lane may run a today and a next nightly)."
        " Its runs carry that tier, pr=null and their own watermark",
    )
    parser.add_argument(
        "--nightly-job",
        default=None,
        metavar="NAME",
        help="the job name recorded on nightly runs (runs[].job); default: the"
        f" last path segment of --nightly-prefix (i.e. {DEFAULT_NIGHTLY_JOB}"
        " for the default prefix)",
    )
    parser.add_argument(
        "--nightly-writers-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_WRITERS_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the nightly's writers periodic (a job of a night"
        " split across jobs) from this Prow log prefix. Given without a"
        f" value: {DEFAULT_NIGHTLY_WRITERS_PREFIX}. Omitted: no writers scan."
        " Its runs are tier=nightly with the prefix's last segment as job, on"
        " a watermark of their own",
    )
    parser.add_argument(
        "--nightly-main-b-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_MAIN_B_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the periodic that runs the nightly main part's"
        " main-b shard from this Prow log prefix. Given without a"
        f" value: {DEFAULT_NIGHTLY_MAIN_B_PREFIX}. Omitted: no main-b scan."
        " Its runs are tier=nightly with the prefix's last segment as job, on"
        " a watermark of their own",
    )
    parser.add_argument(
        "--nightly-main-c-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_MAIN_C_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the periodic that runs the nightly main part's"
        " main-c shard from this Prow log prefix. Given without a"
        f" value: {DEFAULT_NIGHTLY_MAIN_C_PREFIX}. Omitted: no main-c scan."
        " Its runs are tier=nightly with the prefix's last segment as job, on"
        " a watermark of their own",
    )
    parser.add_argument(
        "--nightly-main-d-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_MAIN_D_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="the same for the main-d shard. Given without a value:"
        f" {DEFAULT_NIGHTLY_MAIN_D_PREFIX}. Omitted: no main-d scan",
    )
    parser.add_argument(
        "--nightly-main-e-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_MAIN_E_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="the same for the main-e shard. Given without a value:"
        f" {DEFAULT_NIGHTLY_MAIN_E_PREFIX}. Omitted: no main-e scan",
    )
    parser.add_argument(
        "--nightly-writers-b-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_WRITERS_B_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the periodic that runs the nightly writers part's"
        " second third (writers-b) from this Prow log prefix. Given without a"
        f" value: {DEFAULT_NIGHTLY_WRITERS_B_PREFIX}. Omitted: no writers-b"
        " scan. Its runs are tier=nightly with the prefix's last segment as"
        " job, on a watermark of their own",
    )
    parser.add_argument(
        "--validated-capabilities",
        action="store_true",
        help=f"also read the newest release (GA or release candidate) the validated-capabilities lane graded into {VALIDATED_FIELD}"
        " (validated_capabilities.py; a full lane read only when a lane job's newest build changed)."
        " Omitted: none read, and --merge-with's field is carried forward",
    )
    parser.add_argument(
        "--slack-lane-prefix",
        nargs="?",
        const=SLACK_LANE_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also read the Slack lane's per-night overhead (slack-overhead.json) from this"
        f" Prow log prefix into slack_overhead. Given without a value: {SLACK_LANE_PREFIX}."
        " Omitted: none read, and --merge-with's list is carried forward",
    )
    parser.add_argument(
        "--nightly-writers-c-prefix",
        nargs="?",
        const=DEFAULT_NIGHTLY_WRITERS_C_PREFIX,
        default=None,
        metavar="GS_PREFIX",
        help="also collect the periodic that runs the nightly writers part's"
        " third third (writers-c) from this Prow log prefix. Given without a"
        f" value: {DEFAULT_NIGHTLY_WRITERS_C_PREFIX}. Omitted: no writers-c"
        " scan. Its runs are tier=nightly with the prefix's last segment as"
        " job, on a watermark of their own",
    )
    parser.add_argument(
        "--from-dir",
        type=pathlib.Path,
        help="local directory of <build_id>/ subdirs with build-log.txt,"
        " started.json and finished.json (offline/testing source)",
    )
    parser.add_argument(
        "--rc-glob",
        action="append",
        default=[],
        metavar="GS_GLOB",
        help="gs:// glob of release-candidate build dirs:"
        " gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/*"
        " (the lane's bucket) and, for the builds from before it moved there,"
        " gs://kube-agents-prow/logs/post-kube-agents-eval-rc/* . Collected"
        " into releases[], never into runs[]: a candidate is judged against"
        " main's window, not added to it (repeatable)",
    )
    parser.add_argument(
        "--rc-from-dir",
        type=pathlib.Path,
        help="local directory of release-candidate <build_id>/ subdirs, the"
        " offline counterpart of --rc-glob",
    )
    parser.add_argument(
        "--rc-limit",
        type=int,
        default=RC_RELEASES_MAX,
        metavar="N",
        help=f"read at most the newest N release-candidate builds per"
        f" --rc-glob (default {RC_RELEASES_MAX}); the RC sweep has no"
        " incremental watermark, so this is what bounds its cost",
    )
    parser.add_argument(
        "--merge-with",
        metavar="DATA_JSON",
        help="existing data.json (local path or gs:// URL) to merge into: its"
        " runs are kept, the GCS scan only reads builds newer than its newest"
        " build id, and cases/coverage are recomputed. Missing or corrupt"
        f" degrades to a fresh sweep bounded to --since-days"
        f" {DEGRADED_SINCE_DAYS:g}",
    )
    parser.add_argument(
        "--since-days",
        type=float,
        metavar="N",
        help="skip GCS builds whose started.json is older than N days"
        " (bounds a sweep; --from-dir sources are never filtered)",
    )
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("data.json"))
    parser.add_argument(
        "--repo-root",
        type=pathlib.Path,
        default=REPO_ROOT,
        help="checkout to read bench/tasks, hack/ci-eval-pr.sh and"
        " docs/designs/domains.yaml from",
    )
    parser.add_argument("--gcloud", default=DEFAULT_GCLOUD, help="gcloud binary to invoke; every bucket read is a `gcloud storage ls` or `gcloud storage cat` through it")
    parser.add_argument(
        "--gh",
        default="gh",
        help="gh binary used to resolve runs[].pr_merged, best-effort (one"
        " `gh pr view` per distinct PR; failures degrade to null). Pass an"
        " empty string to skip resolution",
    )
    parser.add_argument(
        "--stale-after-s",
        type=int,
        metavar="SECONDS",
        help="write stale_after_s into data.json: how long after generated_at"
        " the rendered page's freshness badge turns amber. Set by the refresh"
        " job to its cadence plus slack; omitted, the renderer's default"
        " applies",
    )
    args = parser.parse_args(argv)

    if (
        not args.pr_glob
        and args.from_dir is None
        and args.merge_with is None
        and args.nightly_prefix is None
        and args.nightly_writers_prefix is None
        and args.nightly_main_b_prefix is None
        and args.nightly_main_c_prefix is None
        and args.nightly_main_d_prefix is None
        and args.nightly_main_e_prefix is None
        and args.nightly_writers_b_prefix is None
        and args.nightly_writers_c_prefix is None
        and not args.rc_glob
        and args.rc_from_dir is None
        and not args.gitlab_pr_glob
        and args.gitlab_nightly_prefix is None
        and not args.lane_pr_glob
        and not args.lane_nightly_prefix
        and not args.validated_capabilities
    ):
        parser.error(
            "nothing to collect: pass --pr-glob, --gitlab-pr-glob, --gitlab-nightly-prefix,"
            " --lane-pr-glob, --lane-nightly-prefix,"
            " --nightly-prefix, --nightly-writers-prefix, --nightly-main-b-prefix,"
            " --nightly-main-c-prefix, --nightly-main-d-prefix, --nightly-main-e-prefix,"
            " --nightly-writers-b-prefix, --nightly-writers-c-prefix,"
            " --from-dir, --rc-glob,"
            " --rc-from-dir, --validated-capabilities and/or --merge-with"
        )
    if args.rc_limit < 1:
        parser.error("--rc-limit must be at least 1")
    lane_globs: dict[str, list[str]] = {}
    lane_prefixes: dict[str, list[str]] = {}
    for flag, given, target in (
        ("--lane-pr-glob", args.lane_pr_glob, lane_globs),
        ("--lane-nightly-prefix", args.lane_nightly_prefix, lane_prefixes),
    ):
        for value in given:
            tier, sep, url = value.partition("=")
            if not sep or not url.startswith(GS_SCHEME) or tier not in tiers.FORGE_TIERS:
                parser.error(f"{flag} {value!r}: expected TIER=gs://..., TIER one of {', '.join(tiers.FORGE_TIERS)}")
            target.setdefault(tier, []).append(url)

    data = collect(
        pr_globs=args.pr_glob,
        from_dir=args.from_dir,
        repo_root=args.repo_root,
        gcloud=args.gcloud,
        gh=args.gh or None,
        merge_with=args.merge_with,
        slack_lane_prefix=args.slack_lane_prefix,
        validated_capabilities=args.validated_capabilities,
        since_days=args.since_days,
        stale_after_s=args.stale_after_s,
        index_prefix=args.index_prefix,
        nightly_prefix=args.nightly_prefix,
        nightly_job=args.nightly_job,
        nightly_writers_prefix=args.nightly_writers_prefix,
        nightly_main_b_prefix=args.nightly_main_b_prefix,
        nightly_main_c_prefix=args.nightly_main_c_prefix,
        nightly_main_d_prefix=args.nightly_main_d_prefix,
        nightly_main_e_prefix=args.nightly_main_e_prefix,
        nightly_writers_b_prefix=args.nightly_writers_b_prefix,
        nightly_writers_c_prefix=args.nightly_writers_c_prefix,
        rc_globs=args.rc_glob,
        rc_from_dir=args.rc_from_dir,
        rc_limit=args.rc_limit,
        gitlab_globs=args.gitlab_pr_glob,
        gitlab_nightly_prefix=args.gitlab_nightly_prefix,
        lane_globs=lane_globs,
        lane_nightly_prefixes=lane_prefixes,
    )
    args.out.write_text(json.dumps(data, indent=2) + "\n")
    nightly = len(tiers.nightly_runs(data["runs"]))
    lanes = {tier: len(tiers.forge_runs(data["runs"], tier)) for tier in tiers.FORGE_TIERS}
    print(
        f"wrote {args.out}: {len(data['runs'])} runs ({len(data['runs']) - nightly - sum(lanes.values())} presubmit,"
        f" {nightly} nightly, " + ", ".join(f"{n} {tier}" for tier, n in lanes.items()) + f"), {len(data['cases'])} cases,"
        f" {len(data.get('releases') or [])} releases,"
        f" {data['coverage']['domains_covered']}/{data['coverage']['domains_total']}"
        " domains covered",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
