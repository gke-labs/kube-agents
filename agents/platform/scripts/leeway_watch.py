#!/usr/bin/env python3
"""leeway_watch.py - sweep fleet clusters daily with `leeway report` and
surface new, worsened, or weekly-refreshed topology skew findings.

The `topology-drift` skill diagnoses single-cluster and fleet-wide topology
findings (`leeway.contract_violated`, `leeway.placement_drift`,
`leeway.domain_unavailable`) and ComputeClass priority-rank findings
(`leeway.rank_wedged`, `leeway.rank_degraded`, `leeway.rank_no_migration`,
`leeway.rank_tier_unused`) on demand. This job runs once
a day from the Platform Agent's cron roster (`no_agent: true`, `deliver:
"chat"`) so the fleet learns about single-zone blast-radius concentration and
broken spread constraints before a zone outage or node drain exposes them.

Which clusters. Target clusters are resolved on the agent pod:
1. `LEEWAY_WATCH_CLUSTERS` when set (comma-separated `project/location/cluster`
   triples), less any clusters the declared scope excludes
   (`spec.scope.exclude.clusters`), read in batches as a project's clusters
   are.
2. On an install with a declared scope (`spec.scope`), the resolved projects
   from `fleet_scope_targets.py` (`fleet_scope.json` / `ScopeTargets.projects`),
   less any clusters in `ScopeTargets.excluded_clusters`.
3. Otherwise `LEEWAY_WATCH_PROJECTS` when set, or the management project
   (`GCP_PROJECT_ID`) together with every project a Cluster Agent profile's
   `cluster_identity` names; with neither, the sandbox's `gcloud config
   get-value project`; and with nothing at all the tick fails closed rather
   than enumerate every project the credential can list. A project whose
   clusters the Cluster Agent profiles name is swept by those
   `<project>/<location>/<cluster>` triples; any other project is enumerated
   first with `gcloud container clusters list --project <project>` in the
   sandbox and swept by the triples that returns, less any clusters in
   `ScopeTargets.excluded_clusters`. Every `leeway report` run is a `--clusters`
   run: in the sandbox each triple becomes a
   `kubectl --context=gke_<project>_<location>_<cluster>` read through the
   credential-proxy shim, which is the one route the sandbox has to a
   cluster.
4. Under `spec.mode: next` (`KUBEAGENTS_RESOLVED_SCOPE_FILE` set), steps 2
   and 3 read the scope publisher's resolved scope instead
   (`fleet_scope_targets.list_scope_clusters`, #5621): the management and
   explicit projects are enumerated with `gcloud` as above, a member
   project is swept by the triples the publisher listed for it, and a
   member it holds no list for is a scan error, not an empty project. No
   Cluster Agent profile is read.
5. Run as a profile's script task (#5622), the clusters are the gateway's
   sweep window in the run's delegate targets file (`scopeClustersSweep`),
   and each is read by a `leeway-cluster` script child on the
   `helpers-cluster` profile (`delegated_sweep`), not in this process. (The
   child's entry point and its spec.scripts entry come with the row that
   enables it; this file holds the parent and the child-side helpers,
   `part_to_child_text` and the kubectl observer.) Up to the advertised
   rounds (roundsMax) of at most the advertised width go out a tick, least
   recently checked first by `delegate_client`'s cursor, which the ledger
   keeps under `delegate_cursor`; the rest are not reached and go first
   next run. A
   child prints one compact versioned part for its cluster
   (`part_to_child_text`): a child that did not complete, or whose part is
   missing, cut, unreadable or another version, fails its cluster. A
   project the page names as unlisted is a scan error. The window is
   today's slice of the listed clusters (at most 1024, rotating daily): a
   cluster read clean retires its absent findings as on the roster's run,
   but a finding on a cluster outside the window is held, not a failure,
   and a cluster gone from its project's list retires as gone only when the
   window is the whole list (nothing outside it, the count exact, and every
   unlisted project named). No delegate socket, no sweep part, or no
   children advertised fails the tick. A script run has no writable home:
   its ledger and last failure live in helper_state's run record on the
   `leeway-watch` stream (`run_as_script`), unpacked into a scratch home for
   the tick and saved back held to the ledger's own bounds (`bound_state`).
   A run whose children's ends came back saves as a good run even when no
   child read anything; one that couldn't start a round (no socket, no
   sweep part, no children advertised, a refused first round) saves as
   failed, keeping the state it loaded. A run that started no round for
   want of time or of clusters is still a good run: nothing failed. A full lap of the cursor with no clean read
   posts one line of its own (`count_outage`). The cutover from the
   roster's job is one bounded lap (`advance_cutover`), started only by a
   run on a stream with no good run yet: in each run of it, the findings on
   a cluster read clean for the first time in the lap are recorded as
   reported and listed once as already open, not as new
   (`cutover_message`); any other due finding posts as usual, a new one on
   a cluster read earlier in the lap included. A run that reads nothing
   clean neither counts nor labels. The lap's run cap is fixed at its first
   run: cap_runs = ceil(listed clusters / clusters a run asks for, rounds x
   width) + 3. The lap ends at
   the first of: every cluster listed that run has had its first clean
   read; it has counted cap_runs runs; 14 days after it started. From then
   on every finding posts as usual, so one on a cluster never read in the
   lap posts as new.

Where it runs. `leeway` is baked into `agent-sandbox` at `/usr/local/bin/leeway`
and routes Kubernetes object reads through the sandbox's `kubectl`
`credential-proxy` shim (`CREDENTIAL_PROXY_URL`). `leeway_watch.py` invokes
`leeway report --topology-tier-c-signals --parallelism 2 --timeout <n>s` in the
sandbox through `sandbox_exec.run` and parses the `leeway.report/v1alpha1` JSON
document from stdout. `--timeout` is leeway's per-cluster deadline (its own
default is one minute, which a large cluster can exceed); it is sized so every
cluster in the call can use its share of the call's sandbox timeout, capped so
one stuck cluster cannot spend the tick (`cluster_timeout_seconds`).

Batches and turns. A project's clusters (or `LEEWAY_WATCH_CLUSTERS`) are read
in calls of at most `CLUSTERS_PER_BATCH` (12), each with its own 15-minute
sandbox timeout (or what is left of the 45-minute tick), so a call that fails
costs only its own clusters. No call gives a cluster less than
`CONSERVATIVE_CLUSTER_READ_SECONDS` (two minutes), and the last deadline ends
`LEEWAY_OVERHEAD_SECONDS` or more before the sandbox would kill the call: a call
started late holds only the waves that fit (`batch_size`), and none starts
with less than one wave left. Clusters after that point are not reached this
run. Every cluster in a call is stamped in `cluster_runs` however the call
ended; the least recently stamped go first, and clusters stamped together are
shuffled by the run's date so batch membership changes from run to run. On a
tick that swept at least one target, `cluster_runs` entries for clusters outside
the current sweep's targets (`LEEWAY_WATCH_CLUSTERS` or the target projects)
whose timestamp is unparseable or older than twice the refresh window
(`2 * LEEWAY_WATCH_REFRESH_DAYS`) are dropped so clusters removed from
`LEEWAY_WATCH_CLUSTERS` or from projects that leave the scope do not accumulate.
Projects go least recently swept first (`project_runs`). A project whose turn
starts with a full call's time is stamped then, so it rotates behind the
others whatever the turn produces. Its turn ends at its first sandbox timeout,
so a project whose calls hang costs one call. A tick in which no call returned
a report still saves the stamps.

Scan errors and the partial-scan line. Each target (a project, or "the
configured clusters") has at most one entry. A target whose one call held all
its clusters and raised or timed out keeps that call's message; a target no
call started for keeps "tick budget exhausted before <target> could run",
which only the report shows, since a budget gap posts nothing. Any other is
summarised by counts, its parts joined by " — " (`p1: 72 of 100 clusters read
— 12 failed (<cause>) — 16 not reached (out of time this run)`). Error rows
are folded in, naming up to MAX_NAMED_ERROR_CLUSTERS clusters (`c00, c01 and
c02 returned an error (forbidden)`) and counting more (`4 clusters returned an
error (<cause>)`). A row is matched to its call's cluster by its `source`,
then its context name, then a short name no two of the call's clusters share;
a row whose `source` names a cluster the call did not hold, or that matches
nothing, is counted (`1 cluster returned an error (<cause>)`) and never named.
Only ok rows count as read. A target only the budget kept from being read in
full is not a failure: it posts nothing and is listed under the report's "Not
Reached This Run". The partial-scan line posts when a target fails that has
no open episode, naming the targets that failed this run (up to
MAX_NAMES_IN_LINE, then "+N more"), while the per-target detail is logged to
`logs/leeway_watch.log`. An episode remembers the clusters that
failed (in a call that raised or timed out, or as an error row) and, with
WHOLE_TARGET_MARKER, whether the target failed as a whole (its list could not
be read, or an error row matched none of its clusters). It closes once each
remembered cluster has returned an ok row since or left its project's list
and, when marked, a call for the target has started in a run where nothing
failed for it. The recovery line posts when the last episode closes; a target
that leaves the sweep drops its episode without a line. An older ledger's
signature of error kinds is read in the first run after the upgrade and then
removed, without a line: a target failing in that run with a kind it holds
opens its episode silently, and one failing with another kind posts.

When a tick fails, it posts one plain line saying what did not happen, why,
and whether it tries again tomorrow (or at its next scheduled run) or needs
an admin, while the raw detail goes to `logs/leeway_watch.log`. `last-failure.txt`
is keyed on the plain reason (taking an older marker's no-report sentence as
its reason). When no call returned a report, the reason says only whether the
reads timed out, failed, or both; while the tick keeps failing it keeps the
kinds the last line named, so the rotation does not change the line and it
posts once while the condition lasts. Exit code is 0 on every path, a ledger
or report that cannot be written included, so the scheduler never replaces the
tick's failure line with its own retry promise.

Threshold filtering and environment knobs. Before ledger gating,
`filter_report_findings` drops `unknown`-cause topology findings at their
pigeonhole floor (`observedSkew - minAchievableSkew < 1`, e.g. `[0, 1, 1]` or
`[1, 1, 2]` across three zones) by default while keeping attributed findings,
`selector_confined` single-zone pool confinement, `leeway.domain_unavailable`,
and stackable skews above the floor (`[4, 0]`). Findings still present in the
unfiltered `leeway` report but suppressed by active thresholds remain silently
in `ledger.json` rather than retiring as resolved. `LEEWAY_WATCH_MIN_SEVERITY`,
`LEEWAY_WATCH_MIN_DRIFT`, `LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE` (topology
findings), `LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR`, and
`LEEWAY_WATCH_REFRESH_DAYS` reach the scheduled run from the `PlatformAgent`
CR's `spec.deployment.env`, which the operator's allowlist carries. A script
run on the helpers profile (#5622), whose environment is cleared, reads each
from its task parameter first (`KA_PARAM_` and the name without
`LEEWAY_WATCH_`, as `KA_PARAM_MIN_SEVERITY`), and the management project from
`KA_PARAM_MANAGEMENT_PROJECT`.
`LEEWAY_WATCH_CLUSTERS`, `LEEWAY_WATCH_PROJECTS`, and `LEEWAY_WATCH_HOME` are
not carried; they are overrides for runs started by hand in the pod. Pass
`--dry-run` when probing narrower or wider thresholds by hand: it previews the
exact `due_message` and `resolved_message` blocks a scheduled run would post,
prefixed with `dry run (nothing posted):` (and prints a failing tick's raw
detail to stderr), without mutating `ledger.json`, `reports/latest.*`,
`last-failure.txt`, or `logs/leeway_watch.log`.

State ledger, blackboard topic, and 7-day reminder gate. Under
`<profile home>/leeway/`:
- `ledger.json`: tracks each active finding by its six-part key
  (`<cluster>/<namespace>/<subject_kind>/<subject_name>/<topology_key>/<finding_kind>`)
  with `first_seen`, `last_report_at`, `suspected_cause`, `severity`, `tier`,
  `max_domain_share`, and `observed_skew`; `project_runs` and `cluster_runs`,
  which order the sweep; and the targets with an open partial-scan episode.
- `reports/<timestamp>.md` and `reports/<timestamp>.json` (with `latest.md` and
  `latest.json` symlinks, keeping the newest 10 pairs): written whenever at
  least one finding is due, with that run's report, partial or not. The JSON
  carries a `coverage` block (clusters swept and read, and the targets not
  reached or with scan errors), since `summary` counts only clusters read; a
  cluster missing from a partial report is unread, not clean. Retired
  findings, a deferred refresh and a changed threshold override rewrite them
  only in a run that read every target in full without failing: a failure or
  clusters not reached hold that refresh back, though not reached posts
  nothing. On a fleet too big for one run, `latest.*` and the topic therefore
  change only when a finding comes due, and otherwise keep the previous report
  until a run reads every project in full. When
  `NATS_URL` is set, the JSON report is also published to the A2A blackboard
  topic `topology-skew` (`a2a.topics.agent.platform.topology-skew`), logging
  any `a2a` error and remediation commands to `logs/leeway_watch.log` and
  retrying silently on a later tick that reads every target in full without
  failing. A report too large for one bus message
  (`TOPIC_ARTIFACT_BUDGET_BYTES`: the NATS limit less the envelope reserve and
  encoding slack) is published capped (`cap_topic_report`): the fleet's most
  severe findings in order, up to the first that does not fit, each kept in its
  cluster, the full report's `summary`, a `truncated` block with the counts
  left out and the full report's path (the bare clusters too, counted, when
  even they do not fit), and a `--text` suffix naming the cap.
A finding is due for reporting when:
1. It is **new** (not present in `ledger.json`),
2. Its **suspected cause changed or severity escalated** since the last report,
   or
3. Its **7-day scheduled refresh** window has elapsed (`now - last_report_at >=
   7 days - 10m`).
The chat message for due findings opens with a bold headline (how many pod
placement problems, on which cluster or how many, and how many are new,
changed or still open), then names up to three of them, most severe and most
concentrated first, each as its workload, zone, compute class or node pool
(named as one), its cluster, leeway's suspected cause in plain words
(`CAUSE_PHRASES`; a workload leeway marks `platform_managed` says the
addon manager can undo edits to it), and a share where it has one (a workload's pods or a node
pool's nodes in one zone; a compute class's time on its last machine choice),
with "and N more" past that. It closes by pointing at the
agent for fixes, and with the date its findings are next posted if still
open; the report's path on the pod is not in it. Findings on clusters
whose scan succeeded (`status == "ok"`) and that are no longer present are
retired from `ledger.json` under their own headline in the same post, counting
the cleared problems, then up to three of them by name. Lines about the scan
itself (a partial scan, a recovery) follow both in plain text. A finding on a cluster its
project's cluster list no longer names retires once that list was read.
Clusters whose scan failed (`status == "error"`), that were not reached, or
whose project could not be scanned retain their existing ledger entries so a
transient outage does not erase state and re-page as new tomorrow. A quiet
tick prints nothing. Run as a profile's script task (#5622), a quiet tick
prints the silence marker, `[SILENT]`, since the gateway posts an empty
result, and `KA_PARAM_DRY_RUN` set to anything but an explicit false makes it
print only the marker, its text going to stderr: exactly `true` is the canary
row, which runs a real tick and saves on its own `-canary` stream but reaches
no topic and no log; any other true value is a dry run that saves nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import contextlib
import io
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, overload

sys.path.insert(0, str(Path(__file__).resolve().parent))
# delegate_client's one copy in the worker image is the script root's lib
# directory (a2a/Dockerfile.worker), beside this script's helpers directory.
# Appended, so a module beside this script is found first; both directories
# are root-owned and read-only to the worker's user, which
# tests/test_worker_helper_scripts.py holds. In the repository the directory
# doesn't exist and delegate_client is found beside this file.
sys.path.append(str(Path(__file__).resolve().parent.parent / "lib"))
import cron_schedule  # noqa: E402
import fleet_scope_targets  # noqa: E402
import gitops_workspace  # noqa: E402
import sandbox_exec  # noqa: E402
import script_log  # noqa: E402

# Where the job keeps its ledger and reports, under the agent home.
HOME_ENV = "HERMES_HOME"
DEFAULT_HOME = "/opt/data"
PROFILE_HOME = Path("profiles") / "platform"
WATCH_HOME_ENV = "LEEWAY_WATCH_HOME"
WATCH_DIR_NAME = "leeway"
LEDGER_FILE_NAME = "ledger.json"
LEDGER_TMP_SUFFIX = ".tmp"
LEDGER_SCHEMA_KEY = "schema_version"
LEDGER_SCHEMA_VERSION = 1
REPORTS_DIR_NAME = "reports"
REPORT_MARKDOWN_SUFFIX = ".md"
REPORT_JSON_SUFFIX = ".json"
REPORT_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
LATEST_MD_LINK_NAME = "latest.md"
LATEST_JSON_LINK_NAME = "latest.json"
REPORTS_KEPT = 10
JSON_INDENT = 2

# Refresh cadence: report once on appearance or cause/severity escalation, then
# once a week while the finding persists.
REFRESH_DAYS_ENV = "LEEWAY_WATCH_REFRESH_DAYS"
REFRESH_DAYS_DEFAULT = 7
REFRESH_DAYS_MAX = 365
REFRESH_SLACK_SECONDS = 10 * 60
# Age-based retention multiplier for `cluster_runs` rotation stamps (`2 * refresh_days()`).
CLUSTER_RUNS_RETENTION_MULTIPLIER = 2

# Alert filtering thresholds (optional environment overrides).
MIN_SEVERITY_ENV = "LEEWAY_WATCH_MIN_SEVERITY"
MIN_SEVERITY_DEFAULT = "info"
MIN_DRIFT_ENV = "LEEWAY_WATCH_MIN_DRIFT"
MIN_DRIFT_DEFAULT = 0.0
MIN_DRIFT_MAX = 1.0
MIN_MAX_DOMAIN_SHARE_ENV = "LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE"
MIN_MAX_DOMAIN_SHARE_DEFAULT = 0.0
MIN_MAX_DOMAIN_SHARE_MAX = 1.0
MIN_EXCESS_OVER_FLOOR_ENV = "LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR"
MIN_EXCESS_OVER_FLOOR_DEFAULT = 1
MIN_EXCESS_OVER_FLOOR_MAX = 10000
ZERO_FLOAT = 0.0
SCORE_ROUND_DECIMALS = 4
PERCENT_SCALE = 100

# Cluster and project discovery.
CLUSTERS_ENV = "LEEWAY_WATCH_CLUSTERS"
PROJECTS_ENV = "LEEWAY_WATCH_PROJECTS"
CSV_SEPARATOR = ","
MANAGEMENT_PROJECT_ENV = "GCP_PROJECT_ID"
# A script run on the helpers profile (#5622) gets a cleared environment: the
# worker's hand-off variables and its schedule's parameters as KA_PARAM_<NAME>
# (a2a/worker-adapter/script.go). So each setting above is read from its
# parameter first, KA_PARAM_ plus the name without LEEWAY_WATCH_
# (KA_PARAM_MIN_SEVERITY), and the management project from KA_PARAM_MANAGEMENT_PROJECT,
# then from the container's environment as the roster's run reads it.
PARAM_ENV_PREFIX = "KA_PARAM_"
# What a quiet script-run tick prints: the scheduled-report silence marker.
SILENT_MARKER = "[SILENT]"
# Set only on a profile worker, for a script task: where a quiet tick must say
# the marker (the gateway posts an empty result) and KA_PARAM_DRY_RUN counts.
SCRIPT_MODE_ENV = "CREDENTIAL_PROXY_TASK_TOKEN_FILE"
DRY_RUN_PARAM_ENV = "KA_PARAM_DRY_RUN"
# Only an explicit false (or no value) makes a script run live: a misspelled
# true is a dry run, not one that writes.
DRY_RUN_PARAM_FALSE = frozenset({"", "0", "false", "no", "off"})
WATCH_ENV_PREFIX = "LEEWAY_WATCH_"
# Not KA_PARAM_PROJECT: dispatch admission reads a `project` parameter as part
# of a cluster target and refuses one without location and cluster
# (a2a/dispatch/admission.go, taskTarget).
MANAGEMENT_PROJECT_PARAM_ENV = "KA_PARAM_MANAGEMENT_PROJECT"
# What a management project must look like before it reaches an argv: plain,
# numeric, domain-scoped (example.com:proj) or partitioned, as the CRD's
# projectId patterns admit. One starting with "-" would read as a flag.
PROJECT_PATTERN = re.compile(r"^([a-z0-9][a-z0-9.-]*:)?[a-z0-9][a-z0-9-]*$")
CONFIG_PROJECT_ARGV = ("gcloud", "config", "get-value", "project")
PROJECT_LOOKUP_TIMEOUT_SECONDS = 30
NO_PROJECT_DETAIL = (
    f"no GCP project: set {CLUSTERS_ENV}, {PROJECTS_ENV}, or {MANAGEMENT_PROJECT_ENV}, "
    "onboard a cluster, or configure gcloud in the sandbox; "
    "refusing to let the sweep enumerate every project the credential can list"
)

# How `leeway report` runs in the sandbox. Every target is a
# `<project>/<location>/<cluster>` triple passed with `--clusters`: inside the
# sandbox leeway reads each one as `kubectl --context=gke_<project>_<location>_<cluster>`
# through the credential-proxy shim. `--clusters-from <project>` is not used
# there: it lists the project through the GKE API over the proxy's
# `/v1/gcp/container.googleapis.com/` route, which the proxy's api_policy does
# not relay. A project's clusters are enumerated with `gcloud container
# clusters list` instead, which the sandbox's gcloud shim does relay.
LEEWAY_EXECUTABLE = "leeway"
LEEWAY_REPORT_SUBCOMMAND = "report"
TIER_C_FLAG = "--topology-tier-c-signals"
PARALLELISM_FLAG = "--parallelism"
PARALLELISM = 2
PARALLELISM_VALUE = str(PARALLELISM)
CLUSTER_TIMEOUT_FLAG = "--timeout"
CLUSTER_TIMEOUT_FORMAT = "{seconds}s"
# leeway's own `--timeout` default (`DefaultClusterTimeout`), kept as the floor
# so a short call never gives a cluster less than leeway would on its own.
MIN_CLUSTER_TIMEOUT_SECONDS = 60
# The ceiling, so one cluster whose read stalls rather than fails spends at most
# this much of the tick: five projects each with one stalled cluster still fit
# TICK_BUDGET_SECONDS.
MAX_CLUSTER_TIMEOUT_SECONDS = 300
# Held back from the call's sandbox timeout, so the last per-cluster deadline
# fires this long before the sandbox kills the call. It covers the ssh hop
# into the sandbox, leeway's start-up under gVisor and its report assembly.
# Process start-up alone has measured over 30 s under gVisor on a busy node,
# so this is three times that rather than the bare start-up time.
LEEWAY_OVERHEAD_SECONDS = 90
CLUSTER_SEPARATOR = ","
CLUSTERS_FLAG = "--clusters"
LIST_CLUSTERS_ARGV = ("gcloud", "container", "clusters", "list", "--format=value(name,location)", "--project")
LIST_CLUSTERS_FAILED_DETAIL = "gcloud container clusters list --project {project} exited {code}: {error}"
LIST_CLUSTERS_TIMED_OUT_DETAIL = "gcloud container clusters list --project {project} timed out after {seconds}s"
# The sandbox timeout of one `leeway report` call.
PROJECT_TIMEOUT_SECONDS = 900
TICK_BUDGET_SECONDS = 2700
# A conservative wall time for one cluster's read: about twice the slowest
# read measured (a ~23k-pod cluster at 44-66 s without gVisor; small clusters
# read in 14-43 s each under gVisor).
CONSERVATIVE_CLUSTER_READ_SECONDS = 120
# Clusters per `leeway report` call: the waves of PARALLELISM that fit a full
# call at the conservative read time, (900 - 90) // 120 = 6 waves, so 12
# clusters with a 135 s `--timeout` each. A project of up to this many
# clusters is one call.
CLUSTERS_PER_BATCH = PARALLELISM * (
    (PROJECT_TIMEOUT_SECONDS - LEEWAY_OVERHEAD_SECONDS) // CONSERVATIVE_CLUSTER_READ_SECONDS
)
# The least a call is started with: one wave at the conservative read time
# plus the overhead. With less left, the rest waits for a later run.
MIN_PROJECT_RUN_SECONDS = CONSERVATIVE_CLUSTER_READ_SECONDS + LEEWAY_OVERHEAD_SECONDS
STDERR_EXCERPT_CHARS = 300
TIMED_OUT_DETAIL = "the sandbox run timed out after {seconds}s"
LEEWAY_NO_REPORT_DETAIL = "leeway exited {code} without a report: {excerpt}"
# The attribute a failed call's exception carries leeway's bare stderr on.
SHORT_CAUSE_ATTR = "short_cause"
BUDGET_EXHAUSTED_DETAIL = "tick budget exhausted before {target} could run"
SCAN_FAILED_DETAIL = "leeway scan for {target} failed: {error}"
# A target is one entry by counts, unless one call held all its clusters and
# raised. Causes are leeway's stderr line, cut to CAUSE_MAX_CHARS. Parts are
# joined by GAP_SEPARATOR, which the line's list of entries (", ") and its
# tail ("; ") do not use, so a reader sees where one target ends.
TARGET_SUMMARY_DETAIL = "{read} of {total} clusters read — {gaps}"
FAILED_PART = "{count} failed ({cause})"
CLUSTER_ERRORS_PART = "{count} clusters returned an error ({cause})"
ONE_CLUSTER_ERROR_PART = "1 cluster returned an error ({cause})"
# Up to this many clusters that returned an error row are named; past it, or
# when a row matched no cluster of its call, counted.
MAX_NAMED_ERROR_CLUSTERS = 3
NAMED_CLUSTER_ERRORS_PART = "{names} returned an error ({cause})"
NAMED_CLUSTERS_SEPARATOR = ", "
NAMED_CLUSTERS_LAST_SEPARATOR = " and "
NOT_REACHED_PART = "{count} not reached (out of time this run)"
TURN_ENDED_PART = "{count} not tried this run (reading stops at the first timeout)"
OTHER_CAUSES_SUFFIX = " + {count} other cause(s)"
GAP_SEPARATOR = " — "
# The tick-failure detail when no call returned, unless the run was one call
# (or one cluster-list read) for one target: which targets fail, their counts
# and their causes change with the rotation, so it names none of them, only
# whether reads timed out, failed, or both. Which kinds a run meets can change
# with the rotation too, so while the tick keeps failing the kinds the last
# line named are kept, and the line repeats word for word.
NO_REPORT_DETAIL = "no cluster could be read this run: {cause}; it will try again next run"
NO_REPORT_TIMED_OUT_CAUSE = "the reads timed out"
NO_REPORT_FAILED_CAUSE = "the reads failed"
NO_REPORT_MIXED_CAUSE = "some reads timed out and others failed"
# A cluster's kubeconfig context name, as leeway may print it on a row.
GKE_CONTEXT_FORMAT = "gke_{project}_{location}_{cluster}"
# The parts of a `<project>/<location>/<cluster>` triple.
TRIPLE_PART_COUNT = 3
CAUSE_MAX_CHARS = 160
CAUSE_ELLIPSIS = "…"
# How LEEWAY_WATCH_CLUSTERS is named when it takes more than one call.
EXPLICIT_TARGET_LABEL = "the configured clusters"
# How an unresolved declared scope (`fleet_scope_targets.UNRESOLVED_SCOPE_ROW`) is named in chat.
UNRESOLVED_SCOPE_TARGET_LABEL = "the declared scope's member projects"
# A project the resolved scope names but holds no cluster list for (spec.mode: next).
UNREAD_PROJECT_DETAIL = "{target} was not swept: {reason}"

# Scan-error kinds. A budget_exhausted target was not reached this run: not a
# failure, so it posts nothing and holds no episode open.
ERROR_KIND_BUDGET_EXHAUSTED = "budget_exhausted"
ERROR_KIND_TIMEOUT = "timeout"
ERROR_KIND_SCAN_FAILED = "scan_failed"
ERROR_KIND_CLUSTER_ERROR = "cluster_error"
# Kinds an older ledger's `announced.partial` signature held for a budget gap,
# which is no failure under the per-target episodes.
LEGACY_NOT_REACHED_KINDS = frozenset({ERROR_KIND_BUDGET_EXHAUSTED, "cut_short"})

# `leeway.report/v1alpha1` schema vocabulary and normalization defaults.
SCHEMA_VERSION_VALUE = "leeway.report/v1alpha1"
STATUS_OK = "ok"
STATUS_ERROR = "error"
GKE_SOURCE_PREFIX = "gke:"
CLUSTER_KEY_SEPARATOR = "/"
CLUSTER_WIDE_NAMESPACE = "_cluster"
DEFAULT_SUBJECT_KIND_CLUSTER = "Cluster"
DEFAULT_SUBJECT_KIND_COMPUTE_CLASS = "ComputeClass"
DEFAULT_UNKNOWN = "unknown"
DEFAULT_DOMAIN_UNKNOWN = "?"
# A finding without a `kind` is malformed; it is keyed under "unknown" rather
# than under a real kind it never claimed. leeway's kinds are
# leeway.contract_violated / placement_drift / baseline_breach /
# domain_unavailable and leeway.rank_wedged / rank_degraded /
# rank_no_migration / rank_tier_unused (pkg/leeway/finding.go).
DEFAULT_FINDING_KIND_DRIFT = DEFAULT_UNKNOWN
DEFAULT_FINDING_KIND_RANK = DEFAULT_UNKNOWN
FINDING_KIND_DOMAIN_UNAVAILABLE = "leeway.domain_unavailable"
CAUSE_SELECTOR_CONFINED = "selector_confined"
# A rank finding's axis for the ledger key: its judging `rule` (`last-rank`,
# `rank0-floor`, ...), which is what distinguishes two findings on one class.
DEFAULT_TOPOLOGY_KEY_COMPUTE_CLASS = "compute-class"
DEFAULT_SEVERITY = "warning"
DEFAULT_DISPLAY_NA = "n/a"
DEFAULT_CLUSTER_SCAN_FAILED = "cluster scan failed"
DEFAULT_NO_OUTPUT = "no output"
CLUSTERS_FIELD = "clusters"
STATUS_FIELD = "status"
ERROR_FIELD = "error"
TOPOLOGY_FINDINGS_FIELD = "topology_findings"
RANK_FINDINGS_FIELD = "rank_findings"
SUMMARY_FIELD = "summary"
CLUSTERS_TOTAL_FIELD = "clusters_total"
CLUSTERS_SUCCEEDED_FIELD = "clusters_succeeded"
CLUSTERS_FAILED_FIELD = "clusters_failed"
# What the run covered, added to the JSON report (`latest.json` and the topic):
# its `summary` counts only the clusters this run read, so a reader needs these
# to tell a cluster not read this run from one read clean.
COVERAGE_FIELD = "coverage"
COVERAGE_CLUSTERS_SWEPT_FIELD = "clusters_swept"
COVERAGE_CLUSTERS_READ_FIELD = "clusters_read"
COVERAGE_NOT_REACHED_FIELD = "not_reached"
COVERAGE_SCAN_ERRORS_FIELD = "scan_errors"
BY_SEVERITY_FIELD = "by_severity"
BY_TIER_FIELD = "by_tier"
SCORE_FIELD = "score"
OBSERVED_SKEW_RAW_FIELD = "observedSkew"
MIN_ACHIEVABLE_SKEW_FIELD = "minAchievableSkew"
DRIFT_FIELD = "drift"
MAX_DOMAIN_SHARE_RAW_FIELD = "maxDomainShare"
KEY_FIELD = "key"
CLUSTER_FIELD = "cluster"
SOURCE_FIELD = "source"
KIND_FIELD = "kind"
NAMESPACE_FIELD = "namespace"
SUBJECT_KIND_FIELD = "subject_kind"
SUBJECT_NAME_FIELD = "subject_name"
SEVERITY_FIELD = "severity"
TIER_FIELD = "tier"
SUSPECTED_CAUSE_FIELD = "suspected_cause"
REMEDIATION_FIELD = "remediation"
OBSERVED_SKEW_FIELD = "observed_skew"
EXCESS_OVER_FLOOR_KEY = "excess_over_floor"
DRIFT_KEY = "drift"
HAS_DRIFT_KEY = "has_drift"
MAX_DOMAIN_SHARE_KEY = "max_domain_share"
HAS_MAX_DOMAIN_SHARE_KEY = "has_max_domain_share"

# A2A blackboard topic (`a2a.topics.agent.platform.topology-skew`).
NATS_URL_ENV = "NATS_URL"
A2A_EXECUTABLE = "a2a"
A2A_TOPICS_SUBCOMMAND = "topics"
A2A_WRITE_VERB = "write"
A2A_TEXT_FLAG = "--text"
A2A_DATA_FLAG = "--data"
A2A_DATA_FILE_PREFIX = "@"
A2A_TOPIC_NAME = "topology-skew"
A2A_TOPIC_SUBJECT = "a2a.topics.agent.platform.topology-skew"
A2A_PUBLISH_TIMEOUT_SECONDS = 30
A2A_PUBLISH_FAILED_DETAIL = "a2a topics write {topic} exited {code}: {error}"
A2A_PUBLISH_TIMED_OUT_DETAIL = "TimeoutExpired: a2a topics write {topic} timed out after {seconds}s"
A2A_PUBLISH_EXCEPTION_DETAIL = "{error_type}: {error}"
A2A_RETRY_SUMMARY = "{prefix}: topology-skew blackboard report refreshed"
ERROR_KIND_TOPIC_PUBLISH = "topic_publish_failed"
A2A_DATA_STDIN = "-"

# The topic write's size cap. The bus refuses a message over its max_payload,
# headers included. `a2a topics write --data` parses the JSON and re-encodes it
# compactly with Go's encoder inside the topic artifact (`name`, `parts`: the
# `--text` part, then the data part) inside the envelope, so the check measures
# that encoding, not the indented file on disk.
# NATS's default max_payload. The operator's nats.conf render sets none;
# test_leeway_watch reads the render's fixture and fails if one appears.
NATS_MAX_PAYLOAD_BYTES = 1024 * 1024
# The envelope's fields outside the artifact (protocol, ids, timestamp, writer,
# kind) and the Nats-Msg-Id header come to about 400 bytes with 63-character
# session and profile names.
A2A_ENVELOPE_RESERVE_BYTES = 4 * 1024
# What the estimate of Go's encoding can still miss (float formatting, escapes
# Go writes longer than Python). A compact finding is 2.0-2.4 KB, so this costs
# about 25 findings of the ~400 that fit.
A2A_ENCODING_SLACK_BYTES = 60 * 1024
TOPIC_ARTIFACT_BUDGET_BYTES = NATS_MAX_PAYLOAD_BYTES - A2A_ENVELOPE_RESERVE_BYTES - A2A_ENCODING_SLACK_BYTES
COMPACT_JSON_SEPARATORS = (",", ":")
UTF8 = "utf-8"
# Go's encoder escapes <, > and & as \u003c (6 bytes for 1) and U+2028 and
# U+2029 as \u2028 (6 bytes for 3); Python's leaves them as they are.
GO_HTML_ESCAPED_CHARS = ("<", ">", "&")
GO_HTML_ESCAPE_EXTRA_BYTES = 5
GO_LINE_SEPARATOR_CHARS = ("\u2028", "\u2029")
GO_LINE_SEPARATOR_EXTRA_BYTES = 3
# lib.Artifact and lib.Part field names and part kinds (a2a/lib/payload.go).
ARTIFACT_NAME_FIELD = "name"
ARTIFACT_PARTS_FIELD = "parts"
PART_KIND_FIELD = "kind"
PART_TEXT_FIELD = "text"
PART_DATA_FIELD = "data"
PART_KIND_TEXT = "text"
PART_KIND_DATA = "data"
# A comma between two findings in a list, counted for every finding kept.
JSON_LIST_SEPARATOR_BYTES = 1
# The capped document: the report's own fields keeping the fleet's most severe
# findings (severity, then tier, then report order) up to the first that does not
# fit, in their clusters, the
# full report's summary unchanged, and this block saying what was left out.
TRUNCATED_FIELD = "truncated"
TRUNCATED_REASON_FIELD = "reason"
TRUNCATED_REASON = "the full report is over the A2A bus's {limit}-byte message limit"
TRUNCATED_FULL_REPORT_FIELD = "full_report"
TRUNCATED_FINDINGS_TOTAL_FIELD = "findings_total"
TRUNCATED_FINDINGS_PUBLISHED_FIELD = "findings_published"
TRUNCATED_FINDINGS_OMITTED_FIELD = "findings_omitted"
TRUNCATED_OMITTED_BY_SEVERITY_FIELD = "omitted_by_severity"
TRUNCATED_CLUSTERS_OMITTED_FIELD = "clusters_omitted"
CAPPED_TEXT_SUFFIX = " (topic copy capped at {published} of {total} findings, most severe first; full report: {path})"
FINDING_LIST_FIELDS = (TOPOLOGY_FINDINGS_FIELD, RANK_FINDINGS_FIELD)
# A finding without a tier sorts after every tier.
NO_TIER_SORT_KEY = (True, "")
SPACE_CHAR = " "
BACKTICK_CHAR = "`"
SINGLE_QUOTE_CHAR = "'"

# Severity ordering for escalation detection.
SEVERITY_RANKS: dict[str, int] = {
    "info": 1,
    "warning": 2,
    "critical": 3,
}

# Trigger reasons.
REASON_NEW = "new finding"
REASON_CHANGED = "cause/severity change"
REASON_REFRESH = "scheduled refresh"
REASON_ALL_RESOLVED = "all findings resolved"

# Ledger keys.
FINDINGS_KEY = "findings"
FIRST_SEEN_KEY = "first_seen"
LAST_REPORT_KEY = "last_report_at"
LAST_TICK_KEY = "last_tick"
PROJECT_RUNS_KEY = "project_runs"
# When each cluster was last in a `leeway report` call, however it ended.
CLUSTER_RUNS_KEY = "cluster_runs"
SCAN_ERRORS_KEY = "scan_errors"
ANNOUNCED_KEY = "announced"
# An older ledger's partial-scan signature: a list of error kinds.
ANNOUNCED_PARTIAL_KEY = "partial"
# The targets whose failure was announced and has not read cleanly since, each
# mapped to the clusters that failed (a call that raised or timed out, or an
# error row), plus WHOLE_TARGET_MARKER when the target also failed as a whole
# (its cluster list could not be read, or an error row matched none of its
# clusters). A target that failed only as a whole is stored as null. An older
# ledger holds a plain list of targets.
ANNOUNCED_FAILED_TARGETS_KEY = "failed_targets"
# Not a cluster name (no `/`, and GKE names are lowercase letters, digits and `-`).
WHOLE_TARGET_MARKER = "*"
ANNOUNCED_TOPIC_PUBLISH_KEY = "topic_publish"
ANNOUNCED_DEFERRED_REFRESH_KEY = "deferred_report_refresh"
ANNOUNCED_OVERRIDE_THRESHOLDS_KEY = "override_report_thresholds"
FAILURE_MARKER_FILE_NAME = "last-failure.txt"

# Output lines (stdout is `deliver: "chat"`).
LINE_PREFIX = "leeway"
RECOVERED_LINE = "**The topology skew check is running again.**"
FAILED_TICK_LINE = "**The topology skew check didn't run today.** {reason}. {next}"
FAILED_WRITE_LINE = "**The topology skew check didn't finish today.** {reason}. {next}"
FAILED_NEXT_DAILY = "It will try again tomorrow."
FAILED_NEXT_UNKNOWN = "It will try again at its next scheduled run."
FAILED_NEEDS_ADMIN = "An admin needs to fix this before it can run; the details are in the agent's log."
WATCH_JOB_ID = "leeway-watch"
WATCH_LOG_FILE = "leeway_watch.log"
FAILED_REASON_SCOPE_UNREADABLE = "It couldn't read the install's scope"
FAILED_REASON_WRITE = "It couldn't save its report"
FAILED_REASON_TIMED_OUT = "Reading the clusters took too long"
FAILED_REASON_MIXED = "Some cluster reads timed out and others failed"
FAILED_REASON_NO_PROJECT = "It has no GCP project to read"
FAILED_REASON_LEDGER = "Its record of earlier runs can't be read"
FAILED_REASON_ERROR = "Reading the clusters failed"
FAILED_REASONS_NEED_ADMIN = frozenset(
    {
        FAILED_REASON_SCOPE_UNREADABLE,
        FAILED_REASON_WRITE,
        FAILED_REASON_NO_PROJECT,
        FAILED_REASON_LEDGER,
    }
)
# Legacy `last-failure.txt` markers from before plain-text reasons held the raw
# `NO_REPORT_DETAIL` sentence; normalize them so the first tick after upgrade
# suppresses a duplicate post when the underlying no-report failure continues.
LEGACY_NO_REPORT_REASONS: dict[str, str] = {
    NO_REPORT_DETAIL.format(cause=NO_REPORT_TIMED_OUT_CAUSE): FAILED_REASON_TIMED_OUT,
    NO_REPORT_DETAIL.format(cause=NO_REPORT_FAILED_CAUSE): FAILED_REASON_ERROR,
    NO_REPORT_DETAIL.format(cause=NO_REPORT_MIXED_CAUSE): FAILED_REASON_MIXED,
}
FAILED_LINE = "{prefix} watch: {what} failed: {detail}"
FAILED_WHAT_TICK = "the tick"
FAILED_WHAT_WRITE = "writing the ledger or the report"
# The due and resolved messages: a bold headline that answers, then at most
# MAX_CHAT_ITEMS items, most severe and most concentrated first, then
# "and N more". Names and items are cut so the message stays bounded however
# many findings or however long a workload name.
CHAT_HEADLINE = "**{text}**"
CHAT_HEADLINE_PLACEHOLDER = "{text}"
CHAT_ITEM = "- {text}"
CHAT_MORE_ITEM = "- and {count} more"
CHAT_LINE_SEPARATOR = "\n"
MAX_CHAT_ITEMS = 3
CHAT_NAME_MAX_CHARS = 60
CHAT_ITEM_MAX_CHARS = 160
# An over-long item is cut in its name first and then, if it is still too long,
# in its cluster, so the share and cause that follow always survive; each part
# cut keeps at least this much.
CHAT_SUBJECT_MIN_CHARS = 20
# Every subject template ends "... on {cluster}".
SUBJECT_CLUSTER_JOIN = " on "
CHAT_ELLIPSIS = "…"
PROBLEM_NOUN = ("pod placement problem", "pod placement problems")
CLUSTER_NOUN = ("cluster", "clusters")
HAS_VERB = ("has", "have")
DUE_HEADLINE = "{count} {problems} on {where} ({breakdown})"
DUE_WHERE_CLUSTER = "cluster {cluster}"
DUE_WHERE_CLUSTERS = "{count} {clusters}"
RESOLVED_HEADLINE = "{count} {problems} {has} cleared"
# Where the detail is: the agent's topology-drift skill runs `leeway report`
# again on request. The ledger re-posts these findings on the first run after
# their refresh window ends that reads their cluster: usually the daily run on
# that date, later when that run starts early or the cluster is not read.
DUE_FOLLOW_UP = "Ask me how to fix any of these. If they're still open, I'll post them again on or after {next_date}."
# The cutover from the roster's job: during the lap that starts on an empty
# run record, the findings on a cluster's first clean read are listed once, as
# already open, rather than each posted as new. Its items are the findings'
# labels, capped as the due list is (MAX_CHAT_ITEMS). The follow-up's last
# sentence is the due list's, left off when a due list follows in the post.
CUTOVER_HEADLINE = "{count} {problems} on {where} (already open, not new)"
CUTOVER_NOTE = "These were open before this check started keeping its own record, so none is posted as new."
CUTOVER_FOLLOW_UP = CUTOVER_NOTE + " " + DUE_FOLLOW_UP
# The lap's ledger entry and its keys.
CUTOVER_KEY = "cutover"
CUTOVER_STARTED_KEY = "started"
CUTOVER_RUNS_KEY = "runs"
CUTOVER_CAP_RUNS_KEY = "cap_runs"
CUTOVER_FIRST_READ_KEY = "first_read"
# The lap's bounds past one turn of the cursor: three runs of slack for
# clusters that failed their first turn, and two weeks whatever the schedule.
CUTOVER_SLACK_RUNS = 3
CUTOVER_MAX_DAYS = 14
# Why a finding is in this message, in the order the headline lists them.
REASON_LABELS: dict[str, str] = {
    REASON_NEW: "new",
    REASON_CHANGED: "changed",
    REASON_REFRESH: "still open",
}
BREAKDOWN_PART = "{count} {label}"
# One reason for every item: "(new)" for one, "(all new)" for several.
BREAKDOWN_ALL = "all {label}"
# How an item names what it is about.
SUBJECT_NAMESPACED = "{name} ({namespace}) on {cluster}"
SUBJECT_CLUSTER_WIDE = "{name} on {cluster}"
# A cluster-scoped subject names its kind, so a node pool is not read as a
# workload; leeway's NodeGroup is a node pool, and its share counts nodes.
SUBJECT_NODE_POOL = "node pool {name} on {cluster}"
SUBJECT_KIND_NAMED = "{kind} {name} on {cluster}"
SUBJECT_KIND_NODE_GROUP = "NodeGroup"
SUBJECT_ZONE = "zone {name} on {cluster}"
SUBJECT_COMPUTE_CLASS = "compute class {name} on {cluster}"
RANK_KIND_PREFIX = "leeway.rank_"
# What it says about it: the share of pods in the fullest zone (a rank
# finding's share is the time spent on the class's last machine choice).
ITEM_WORKLOAD = "{subject}: {pct}% of its pods in one zone; {cause}"
ITEM_CLUSTER_WIDE = "{subject}: {pct}% in one zone; {cause}"
ITEM_NODE_POOL = "{subject}: {pct}% of its nodes in one zone; {cause}"
ITEM_ZONE = "{subject}: {cause}"
ITEM_RANK = "{subject}: {cause}"
ITEM_RANK_WITH_SHARE = "{subject}: {cause} (last choice {pct}% of the time)"
# leeway's suspectedCause (pkg/leeway/cause.go) and, for a rank finding, its
# judging rule (pkg/leeway/rankjudge.go), in plain words. On a workload,
# taint_exclusion and domain_outage are about an under-filled zone behind its
# skew, not the zone it sits in, and say only what leeway measured there: a node
# cordoned or tainted as the skew began, or at least half the nodes not ready.
CAUSE_PHRASES: dict[str, str] = {
    "constraint_ignored": "its zone spread rule is not being kept",
    "volume_pinning": "zonal disks hold the pods there",
    "domain_capacity_shortfall": "the other zones are out of room",
    "taint_exclusion": "a node in another zone was cordoned or tainted",
    "domain_outage": "another zone has nodes that are not ready",
    "consolidation": "node consolidation packed the pods together",
    "rollout_bias": "a rollout placed the pods unevenly",
    "selector_confined": "its node selector allows only one zone",
    "unknown": "no clear cause found",
    "wedged": "pods are stuck with no allowed machines to run on",
    "rank0-share": "too little time on its first machine choice",
    "last-rank": "running on its last machine choice too long",
    "no-migration": "not moving back to its preferred machines",
    "tier-unused": "one of its machine choices is never used",
    "rank-baseline": "running on lower machine choices than usual",
}
CAUSE_PHRASE_FALLBACK = "cause not identified"
# leeway (v0.1.7+) sets remediation.kind platform_managed where it would
# otherwise offer a manifest patch on a workload labelled
# addonmanager.kubernetes.io/mode: Reconcile, which the cluster's addon manager
# can revert; saying so tells the reader not to patch it. It replaces the
# no-cause phrase and follows a cause leeway did name.
REMEDIATION_KIND_PLATFORM_MANAGED = "platform_managed"
PLATFORM_MANAGED_PHRASE = "the addon manager can undo edits to it"
PLATFORM_MANAGED_WITH_CAUSE = "{cause}; " + PLATFORM_MANAGED_PHRASE
# On a zone finding the cause is about the zone itself (pkg/leeway/domain.go);
# leeway's consolidation there only means the zone has no nodes, a guess at why.
ZONE_CAUSE_PHRASES: dict[str, str] = {
    "taint_exclusion": "it takes no new pods because every node is cordoned or tainted",
    "domain_outage": "it takes no new pods because its nodes are not ready",
    "consolidation": "it has no nodes left",
}
TOPIC_PUBLISH_FAILED_LOG = (
    "{prefix} watch: publishing to blackboard topic {topic} failed ({detail}); "
    "on upgraded installs, check `kubectl describe platformagent` for TopicsStateSubjectMissing "
    "and append {subject} with `nats stream edit TOPICS-STATE`"
)
PARTIAL_LINE = (
    "**The topology skew check couldn't read {targets}.** "
    "Existing findings there are kept until the next clean read."
)
PARTIAL_LOG = (
    "{prefix} watch: the fleet scan was partial ({errors} error(s)): {reasons}; "
    "findings on unreadable clusters are retained until read again"
)
PARTIAL_CLEARED_LINE = "**The topology skew check read every project cleanly again.**"
REPORT_NOT_REACHED_HEADING = "## Not Reached This Run"
REPORT_NOT_REACHED_INTRO = (
    "The run's time ran out before these were read. Their unread clusters go first on their next turn, "
    "and their findings are kept until they are read."
)
DRY_RUN_PREFIX = "dry run (nothing posted):\n"
DRY_RUN_NOTHING_DUE = "dry run: nothing due; active findings: {count}"
LIST_SEPARATOR = ", "
MAX_NAMES_IN_LINE = 6
NAMES_OVERFLOW = ", +{more} more"
DATE_FORMAT = "%Y-%m-%d"

# Script mode's delegated sweep (#5622): the parent reads no cluster itself.
# Each cluster's `leeway report` is a script child on the helpers-cluster
# profile, one child a cluster, asked of the gateway through the worker's
# delegate client; the parent keeps the ledger, the thresholds and every post.
CHILD_PROFILE = "helpers-cluster"
CHILD_SCRIPT = "leeway-cluster"
CHILD_TARGET_PARAMS = ("project", "location", "cluster")
# One round's width when the gateway advertises none (defaultDelegationWidthMax
# in a2a/gateway/config.go), and the most any round carries (DelegateBatchMax
# in a2a/lib/payload.go).
DEFAULT_ROUND_WIDTH = 10
DELEGATE_BATCH_MAX = 16
# How many delegate rounds a tick may ask for: the gateway's advertised
# roundsMax (DelegateTargets.RoundsMax, at most DelegateRoundsCeiling in
# a2a/lib/payload.go), else one, which is what an absent field means. The
# cursor carries whatever the rounds don't reach to the next tick.
DEFAULT_ROUNDS = 1
# The end of the script's own bound, unix seconds, which the worker passes to
# every script (a2a/worker-adapter, #11251) and kills it at.
SCRIPT_DEADLINE_ENV = "KA_SCRIPT_DEADLINE"
DELEGATE_ROUNDS_CEILING = 16
# The child end the delegate client reports for a child that finished, and the
# one this parent gives a child that finished without a readable part.
CHILD_COMPLETED = "completed"
CHILD_FAILED = "failed"
# The ends the worker gives a child of a refused round, and one still running
# when its reserve fired (a2a/lib/scriptdelegate.go). They are stamped with
# completed and failed, so a cluster that never reads goes behind the others
# rather than holding the front of the queue every run; unchecked() still
# names each.
CHILD_REFUSED = "refused"
CHILD_UNREPORTED = "unreported"
CHILD_STAMPED_ENDS = (CHILD_COMPLETED, CHILD_FAILED, CHILD_REFUSED, CHILD_UNREPORTED)
# The targets file's parts the parent lists its clusters from: the gateway's
# scope-checked sweep window, and the page beside it naming the projects in
# scope that no listing covers (a2a/lib/payload.go ScopeClusters). The window
# is today's slice of every listed cluster, at most 1024, rotating daily so
# consecutive days cover the list: `count` is every listed cluster,
# `notListed` those outside today's window, and `unknown` says the count is
# only a lower bound (a project in scope had no listing).
SWEEP_PART = "scopeClustersSweep"
PAGE_PART = "scopeClusters"
DELEGATE_TARGETS_PART = "delegateTargets"
SWEEP_CLUSTERS_FIELD = "clusters"
SWEEP_COUNT_FIELD = "count"
SWEEP_TRUNCATED_FIELD = "truncated"
SWEEP_UNKNOWN_FIELD = "unknown"
SWEEP_NOT_LISTED_FIELD = "notListed"
PAGE_UNLISTED_FIELD = "unlistedProjects"
# How many projects are unlisted in all: the page names at most
# ScopeClustersUnlistedMax of them (a2a/lib/payload.go).
PAGE_UNLISTED_COUNT_FIELD = "unlistedCount"
TARGETS_SCRIPT_CHILDREN_FIELD = "scriptChildren"
TARGETS_LIST_FIELD = "targets"
TARGETS_NAME_FIELD = "name"
TARGETS_SCRIPTS_FIELD = "scripts"
TARGETS_WIDTH_FIELD = "widthMax"
TARGETS_ROUNDS_FIELD = "roundsMax"
# An unlisted project's scan error (the page's unlistedProjects).
NOT_LISTED_REASON = "in scope, but no cluster listing names it"
# A partial window's one not-reached entry: no cluster outside today's window
# is vouched gone, so this entry keeps can_retire_finding from retiring one
# by absence. It is not a failure: it posts nothing and opens no episode.
WINDOW_CUT_TARGET = "the clusters outside today's window"
WINDOW_CUT_DETAIL = "today's window held {window} of {count} clusters in scope; the rest are read on other days"
WINDOW_UNKNOWN_DETAIL = "the scope's cluster count is only a lower bound, so no cluster is vouched gone"
NOT_DELEGATED_PART = "{count} not reached (left for a later run)"
# A project with an open episode and no cluster in a cut window: not reached,
# so its episode stays open rather than dropping as a target that left.
NOT_IN_WINDOW_DETAIL = "{target} had no cluster in this run's cut listing"
# The cursor's place in the ledger: delegate_client's rotation record, saved
# with the ledger so the script keeps one state file.
DELEGATE_CURSOR_KEY = "delegate_cursor"
# A child's printed part: its schema version, and its keys.
CHILD_PART_VERSION = 1
CHILD_PART_VERSION_KEY = "v"
# The worker's marker on a script's stdout cut at its cap (scriptTruncated in
# a2a/worker-adapter/script.go).
SCRIPT_TRUNCATED_MARKER = "[output truncated]"
# The parent's worker cuts a child's text again past ChildResultTextCap
# (a2a/lib/payload.go), ending it with truncateMark
# (a2a/worker-adapter/childwait.go childText), so that marker at about the
# cap is a cut too. The margin covers the cut's rune boundary and the
# scrubbing that follows it.
CHILD_RESULT_TEXT_CAP = 64 * 1024
CHILD_RESULT_CUT_MARK = "\u2026"
CHILD_RESULT_CUT_MARGIN_BYTES = 1024
# The most a child's part may hold: under the 64 KiB stdout cap with room for
# the worker's own framing, so a part too big for one result is said as an
# error part rather than cut.
CHILD_PART_MAX_BYTES = 60 * 1024
CHILD_PART_TOO_LARGE_ERROR = "the report is too large for one child result"
CHILD_DUPLICATE_CAUSE = "its leeway child brought back more than one result"

# Script mode's run state (#5622): a script run has no writable home, so the
# ledger lives in helper_state's run record on the "leeway-watch" stream, and
# the run's home is a scratch directory the record is unpacked into and read
# back from. The state is {"ledger": <the ledger as ledger.json holds it>,
# "last_failure": <the plain reason last-failure.txt holds, or null>}.
STATE_STREAM = "leeway-watch"
# The run record's state key (helper_state.STATE_KEY).
RECORD_STATE_KEY = "state"
STATE_LEDGER_KEY = "ledger"
STATE_LAST_FAILURE_KEY = "last_failure"
SCRATCH_HOME_PREFIX = "leeway-watch-"
# The worker keeps at most this much of a script's stderr, so a preview there
# is cut to it, the cut marked.
STDERR_PREVIEW_MAX_BYTES = 16 * 1024
STDERR_PREVIEW_CUT_MARK = "\n[preview cut]\n"
# What a canary run must not reach: the blackboard topic (no bus URL), and the
# agent's log (pointed into the scratch home, which is discarded).
CANARY_UNSET_ENV = (NATS_URL_ENV,)
AGENT_HOME_ENV = "PLATFORM_AGENT_HOME"
# helper_state failure stages: plain tokens.
STAGE_DELEGATE = "delegate-unavailable"
STAGE_TICK = "tick"
STAGE_STATE = "state"
# The good run's summary: kept to a count, since the ledger is the state.
SUMMARY_OPEN_FINDINGS_KEY = "open_findings"
# The whole state-<task> record is capped at 1 MiB (report_status.STATE_MAX_BYTES);
# the state keeps 4 KiB of it for the record's own keys and a failure.
STATE_BUDGET_BYTES = (1 << 20) - 4 * 1024
# The ledger's own bounds, each past what a fleet carries and together about
# 900 KB at the longest names GKE and Kubernetes allow, under the budget (the
# size test holds them there). Open findings: 300, at about 1.3 KB each at
# those names (half that at typical ones), is dozens of findings on each of
# ten clusters, and a dropped one costs a repeat post, never a lost hold. Open
# episodes: one a project, so 64 projects failing at once, each remembering up
# to 8 clusters; one with more is held open as a whole instead. Cluster stamps
# (cluster_runs, project_runs, and each map of the delegate cursor): 1024, one
# sweep window; a dropped stamp only sends that cluster to the front of the
# rotation. Scan errors: one a project, 128, each cut to 300 characters.
FINDINGS_MAX = 300
EPISODES_MAX = 64
EPISODE_CLUSTERS_MAX = 8
STAMPS_MAX = 1024
SCAN_ERRORS_MAX = 128
SCAN_ERROR_DETAIL_MAX = 300
# What one pass of the last-resort fit drops of the remaining findings.
FIT_DROP_SHARE = 0.1
CURSOR_STAMP_MAPS = ("checked", "seen")
TRIMMED_LINE = "The topology skew check's record was full, so it dropped {parts}."
TRIMMED_FINDINGS_PART = "{count} open findings (posted again as new if still there)"
TRIMMED_EPISODES_PART = "{count} open scan-failure records"
TRIMMED_STAMPS_PART = "{count} rotation stamps"
TRIMMED_SCAN_ERRORS_PART = "{count} scan-error entries"
# The fleet-wide-outage counter: since when no child has read a cluster
# clean, and whether its line was posted. A full lap of the cursor (every
# listed cluster asked since then) with no clean read trips it once.
OUTAGE_KEY = "outage"
OUTAGE_SINCE_KEY = "since"
OUTAGE_ANNOUNCED_KEY = "announced"
OUTAGE_LINE = (
    "**The topology skew check couldn't read any of its {count} clusters in a full pass.** "
    "Its access to the clusters may be broken; existing findings are kept until a clean read."
)
CHILD_NO_RESULT_CAUSE = "its leeway child brought back no result"
CHILD_ENDED_CAUSE = "its leeway child ended {state}"
CHILD_CUT_CAUSE = "its leeway child's output was cut"
CHILD_UNREADABLE_CAUSE = "its leeway child printed no readable report"
CHILD_NO_ROW_ERROR = "leeway returned no row for the cluster"
# The child's kubectl observer. leeway v0.1.9 drops a failed LeewayPolicy or
# ComputeClass read (pkg/report/collector.go keeps only err == nil), so a
# refused read would leave a row that reads clean with the declared intent
# missing. The child puts a one-file `kubectl` first on leeway's PATH. It runs
# the kubectl the child's own PATH resolved before the shim was added, so the
# admission and routing in front of kubectl are the same, and it adds no
# authority: it only notes, per call, a refusal's code and the call's
# `--context`. It keeps no argv, stdout or stderr; stderr passes through as
# it comes and is only scanned for the server's Forbidden marker.
# The codes: the worker's kubectl admission refusing a read (3), the
# admission or the broker busy (75), a broker policy refusal (126), and a
# server-side Forbidden, which kubectl exits 1 with as it does for NotFound
# (noted as 403). NotFound stays clean: no CRD is no policy.
KUBECTL_EXECUTABLE = "kubectl"
KUBECTL_SHIM_DIR = "leeway-kubectl"
KUBECTL_SHIM_RECORD = "refusals"
KUBECTL_REFUSED_CODES = (3, 75, 126)
KUBECTL_FORBIDDEN_CODE = 403
KUBECTL_FORBIDDEN_MARKER = b"(Forbidden)"
KUBECTL_CONTEXT_FLAG = "--context"
# A recorded context that is none of the child's clusters, or a call with no
# context at all: every cluster of the child errors.
KUBECTL_NO_CONTEXT = "other"
KUBECTL_RECORD_LINE = re.compile(r"^(3|75|126|403) ([A-Za-z0-9._:-]{1,512})$")
KUBECTL_RECORD_MAX_BYTES = 64 << 10
KUBECTL_REFUSED_ERROR = "a kubectl read was refused in the sandbox (code {code})"
KUBECTL_RECORD_UNREADABLE_ERROR = "the kubectl refusal record could not be read"
KUBECTL_SHIM_UNAVAILABLE_ERROR = "no kubectl to observe: {why}"


class SandboxTimedOut(RuntimeError):
    """The sandbox run hit the client-side timeout."""


class NoProject(RuntimeError):
    """No source names a GCP project (`NO_PROJECT_DETAIL`)."""


class LedgerUnusable(RuntimeError):
    """The ledger could not be read or parsed; it is refused rather than overwritten."""


class NoReportReturned(RuntimeError):
    """No call returned a report. `kinds` holds the kinds of the listings and
    calls that failed; the message is the tick-failure detail they give."""

    def __init__(self, kinds: set[str]) -> None:
        self.kinds = frozenset(kinds)
        super().__init__(no_report_detail(self.kinds))


class WriteFailed(Exception):
    """The ledger or a report file could not be written; the tick's result must not be claimed."""


class DelegateUnavailable(RuntimeError):
    """A script run cannot ask for leeway children at all: no delegate socket
    (an older worker), no sweep part (an older gateway, or a card without
    delegates), children not advertised, or a refused round. The tick's one
    failure, never one per cluster and never a sweep of nothing."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment: datetime) -> str:
    return moment.isoformat()


def parse_iso(value: object) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def setting(env: str) -> str:
    """A LEEWAY_WATCH_* setting: its script-run parameter, else the container's variable."""
    param = PARAM_ENV_PREFIX + env.removeprefix(WATCH_ENV_PREFIX)
    return os.environ.get(param, "").strip() or os.environ.get(env, "").strip()


def management_project() -> str:
    """The management project, from KA_PARAM_MANAGEMENT_PROJECT or GCP_PROJECT_ID, "" when
    neither is set. Raises NoProject, naming the variable and not the value,
    for one that isn't a project id."""
    for name in (MANAGEMENT_PROJECT_PARAM_ENV, MANAGEMENT_PROJECT_ENV):
        value = os.environ.get(name, "").strip()
        if value:
            if not PROJECT_PATTERN.match(value):
                raise NoProject(f"{name} is not a GCP project id")
            return value
    return ""


def refresh_days() -> int:
    raw = setting(REFRESH_DAYS_ENV)
    try:
        value = int(raw)
    except ValueError:
        return REFRESH_DAYS_DEFAULT
    return value if 0 < value <= REFRESH_DAYS_MAX else REFRESH_DAYS_DEFAULT


def min_severity_rank() -> int:
    raw = setting(MIN_SEVERITY_ENV).lower()
    return SEVERITY_RANKS.get(raw, SEVERITY_RANKS[MIN_SEVERITY_DEFAULT])


def min_drift() -> float:
    raw = setting(MIN_DRIFT_ENV)
    if not raw:
        return MIN_DRIFT_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        return MIN_DRIFT_DEFAULT
    return value if math.isfinite(value) and ZERO_FLOAT <= value <= MIN_DRIFT_MAX else MIN_DRIFT_DEFAULT


def min_max_domain_share() -> float:
    raw = setting(MIN_MAX_DOMAIN_SHARE_ENV)
    if not raw:
        return MIN_MAX_DOMAIN_SHARE_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        return MIN_MAX_DOMAIN_SHARE_DEFAULT
    return (
        value
        if math.isfinite(value) and ZERO_FLOAT <= value <= MIN_MAX_DOMAIN_SHARE_MAX
        else MIN_MAX_DOMAIN_SHARE_DEFAULT
    )


def min_excess_over_floor() -> int:
    raw = setting(MIN_EXCESS_OVER_FLOOR_ENV)
    if not raw:
        return MIN_EXCESS_OVER_FLOOR_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return MIN_EXCESS_OVER_FLOOR_DEFAULT
    return value if 0 <= value <= MIN_EXCESS_OVER_FLOOR_MAX else MIN_EXCESS_OVER_FLOOR_DEFAULT


def profile_home() -> Path:
    """The platform profile's home: HERMES_HOME itself under the ticker, or the
    profile directory beneath it from a shell in the container."""
    home = Path(os.environ.get(HOME_ENV, DEFAULT_HOME))
    beneath = home / PROFILE_HOME
    return beneath if beneath.is_dir() else home


def watch_home() -> Path:
    override = os.environ.get(WATCH_HOME_ENV, "").strip()
    if override:
        return Path(override)
    return profile_home() / WATCH_DIR_NAME


# --- cluster & project discovery ---------------------------------------------


def explicit_clusters() -> list[str]:
    """Explicit cluster triples from LEEWAY_WATCH_CLUSTERS, when set."""
    raw = os.environ.get(CLUSTERS_ENV, "").strip()
    if not raw:
        return []
    return sorted({c.strip() for c in raw.split(CSV_SEPARATOR) if c.strip()})


def roster_clusters_by_project() -> dict[str, list[str]]:
    """Map each project to its sorted `<project>/<location>/<cluster>` triples
    from Cluster Agent profiles: the profiles walk
    `fleet_scope_targets.list_scope_clusters` makes outside spec.mode: next.
    A project only incomplete identities name maps to no triple."""
    scope = fleet_scope_targets.list_scope_clusters(gitops_workspace.agent_home())
    return {entry.project: [CLUSTER_KEY_SEPARATOR.join(t) for t in entry.clusters or ()] for entry in scope.projects}


def roster_projects() -> set[str]:
    """The projects the Cluster Agent profiles' identities name."""
    return set(roster_clusters_by_project().keys())


def declared_scope(agent_home: str | os.PathLike | None = None) -> fleet_scope_targets.ScopeTargets | None:
    """The install's declared scope as the reconcile resolved it, or None on an install
    that declares none. An unreadable scope render is a fault that must fail the tick,
    not an undeclared install."""
    return fleet_scope_targets.declared_scope_targets(agent_home)


def excluded_clusters(scope: fleet_scope_targets.ScopeTargets | None = None) -> set[str]:
    """`<project>/<location>/<cluster>` triples that `spec.scope.exclude.clusters` leaves out."""
    targets = scope if scope is not None else declared_scope()
    if targets is None or not targets.excluded_clusters:
        return set()
    return {"/".join(ref) for ref in targets.excluded_clusters}


def projects(scope: fleet_scope_targets.ScopeTargets | None = None) -> list[str]:
    """The projects to sweep: from the declared scope when present, else from
    LEEWAY_WATCH_PROJECTS, Cluster Agent profiles, or the management project."""
    targets = scope if scope is not None else declared_scope()
    explicit = [p.strip() for p in os.environ.get(PROJECTS_ENV, "").split(CSV_SEPARATOR) if p.strip()]
    if targets is not None:
        # A declared scope is in force: sweep its resolved projects.
        if explicit:
            return sorted(set(explicit) & set(targets.projects))
        return list(targets.projects)

    if explicit:
        return sorted(set(explicit))
    found = roster_projects()
    management = management_project()
    if management:
        found.add(management)
    if found:
        return sorted(found)
    try:
        completed = sandbox_exec.run(list(CONFIG_PROJECT_ARGV), timeout=PROJECT_LOOKUP_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        raise SandboxTimedOut(TIMED_OUT_DETAIL.format(seconds=PROJECT_LOOKUP_TIMEOUT_SECONDS)) from None
    configured = (completed.stdout or "").strip()
    if not configured:
        raise NoProject(NO_PROJECT_DETAIL)
    return [configured]


def order_by_least_recent(items: list[str], stamps: dict[str, Any]) -> list[str]:
    """Order targets so those never run or run longest ago go first."""
    return sorted(items, key=lambda item: (str(stamps.get(item) or ""), item))


# --- sandbox execution -------------------------------------------------------


def cluster_timeout_seconds(call_timeout: int, cluster_count: int) -> int:
    """leeway's per-cluster `--timeout` for a call of `cluster_count` clusters.

    leeway reads `PARALLELISM` clusters at a time, so the call runs in
    `ceil(cluster_count / PARALLELISM)` waves; each wave gets an equal share of
    the call's sandbox timeout, less `LEEWAY_OVERHEAD_SECONDS`, between
    `MIN_CLUSTER_TIMEOUT_SECONDS` and `MAX_CLUSTER_TIMEOUT_SECONDS`. A slow
    cluster then ends as a per-cluster `error` row instead of the sandbox
    killing the whole call and discarding the clusters that finished.
    `batch_size` keeps every call above the floor, so the waves' deadlines end
    at least LEEWAY_OVERHEAD_SECONDS inside the call's sandbox timeout.
    """
    waves = math.ceil(max(cluster_count, 1) / PARALLELISM)
    share = (call_timeout - LEEWAY_OVERHEAD_SECONDS) // waves
    return max(MIN_CLUSTER_TIMEOUT_SECONDS, min(MAX_CLUSTER_TIMEOUT_SECONDS, share))


def run_leeway_report(flag: str, value: str, *, timeout: int = PROJECT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Run `leeway report --topology-tier-c-signals --parallelism 2 --timeout <n>s <flag> <value>` in the sandbox."""
    per_cluster = cluster_timeout_seconds(timeout, len(value.split(CLUSTER_SEPARATOR)))
    argv = [
        LEEWAY_EXECUTABLE,
        LEEWAY_REPORT_SUBCOMMAND,
        TIER_C_FLAG,
        PARALLELISM_FLAG,
        PARALLELISM_VALUE,
        CLUSTER_TIMEOUT_FLAG,
        CLUSTER_TIMEOUT_FORMAT.format(seconds=per_cluster),
        flag,
        value,
    ]
    try:
        completed = sandbox_exec.run(argv, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise SandboxTimedOut(TIMED_OUT_DETAIL.format(seconds=timeout)) from None
    stdout = (completed.stdout or "").strip()
    if not stdout:
        stderr = (completed.stderr or "").strip()
        excerpt = stderr[-STDERR_EXCERPT_CHARS:] if stderr else DEFAULT_NO_OUTPUT
        error = RuntimeError(LEEWAY_NO_REPORT_DETAIL.format(code=completed.returncode, excerpt=excerpt))
        setattr(error, SHORT_CAUSE_ATTR, excerpt)
        raise error
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"leeway output was not valid JSON: {exc}") from exc
    if not isinstance(report, dict) or not isinstance(report.get("clusters"), list):
        raise RuntimeError("leeway report JSON is missing the 'clusters' list")
    return report


def project_cluster_triples(project: str, *, timeout: int = PROJECT_LOOKUP_TIMEOUT_SECONDS) -> list[str]:
    """`<project>/<location>/<cluster>` for every cluster `gcloud` lists in the project.

    Read in the sandbox, where the gcloud shim relays `container clusters list`
    and the GKE API route leeway's own `--clusters-from <project>` would take is
    not relayed. `--format=value(name,location)` prints one tab-separated
    `name location` pair per line; anything else on a line is skipped.
    """
    argv = [*LIST_CLUSTERS_ARGV, project]
    try:
        completed = sandbox_exec.run(argv, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise SandboxTimedOut(TIMED_OUT_DETAIL.format(seconds=timeout)) from None
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        raise RuntimeError(
            LIST_CLUSTERS_FAILED_DETAIL.format(
                project=project,
                code=completed.returncode,
                error=stderr[-STDERR_EXCERPT_CHARS:] if stderr else "no output",
            )
        )
    triples: set[str] = set()
    for line in (completed.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        name, location = parts
        triples.add(CLUSTER_KEY_SEPARATOR.join([project, location, name]))
    return sorted(triples)


def canonical_cluster_name(cr: dict[str, Any]) -> str:
    """Return `<project>/<location>/<cluster>` from `cr['source']` when present, else `cr['cluster']`."""
    raw_source = str(cr.get("source") or "").strip()
    if raw_source.startswith(GKE_SOURCE_PREFIX):
        triple = raw_source[len(GKE_SOURCE_PREFIX) :].strip()
        if triple.count(CLUSTER_KEY_SEPARATOR) == 2:
            return triple
    return str(cr.get("cluster") or "").strip()


def merge_reports(reports: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Combine per-project `leeway.report/v1alpha1` documents into one."""
    clusters_by_name: dict[str, dict[str, Any]] = {}
    for rep in reports:
        for cr in rep.get("clusters", []):
            if not isinstance(cr, dict):
                continue
            cname = canonical_cluster_name(cr)
            if cname:
                normalized_cr = dict(cr)
                normalized_cr["cluster"] = cname
                clusters_by_name[cname] = normalized_cr
    merged_clusters = [clusters_by_name[k] for k in sorted(clusters_by_name)]
    succeeded = 0
    failed = 0
    topo_total = 0
    rank_total = 0
    by_severity: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    for cr in merged_clusters:
        if cr.get("status") == STATUS_OK:
            succeeded += 1
        else:
            failed += 1
        t_findings = cr.get("topology_findings") or []
        r_findings = cr.get("rank_findings") or []
        topo_total += len(t_findings)
        rank_total += len(r_findings)
        for f in list(t_findings) + list(r_findings):
            if not isinstance(f, dict):
                continue
            sev = str(f.get("severity") or "")
            tier = str(f.get("tier") or "")
            if sev:
                by_severity[sev] = by_severity.get(sev, 0) + 1
            if tier:
                by_tier[tier] = by_tier.get(tier, 0) + 1
    summary: dict[str, Any] = {
        "clusters_total": len(merged_clusters),
        "clusters_succeeded": succeeded,
        "clusters_failed": failed,
        "topology_findings": topo_total,
        "rank_findings": rank_total,
    }
    if by_severity:
        summary["by_severity"] = by_severity
    if by_tier:
        summary["by_tier"] = by_tier
    return {
        "schema_version": SCHEMA_VERSION_VALUE,
        "generated_at": iso(now),
        "clusters": merged_clusters,
        "summary": summary,
    }


# --- findings extraction & gate ----------------------------------------------


@overload
def _int(value: object, default: int = 0) -> int: ...


@overload
def _int(value: object, default: None) -> int | None: ...


def _int(value: object, default: int | None = 0) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


@overload
def _float(value: object, default: float = 0.0) -> float: ...


@overload
def _float(value: object, default: None) -> float | None: ...


def _float(value: object, default: float | None = 0.0) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if math.isfinite(parsed) and math.isfinite(parsed * 100.0) else default


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if v is not None and str(v).strip()]


def normalize_topology_finding(cluster: str, finding: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single topology_findings entry with its canonical ledger key."""
    subject = finding.get("subject") if isinstance(finding.get("subject"), dict) else {}
    ns = str(subject.get("namespace") or CLUSTER_WIDE_NAMESPACE)
    s_kind = str(subject.get("kind") or DEFAULT_SUBJECT_KIND_CLUSTER)
    s_name = str(subject.get("name") or finding.get("kind") or DEFAULT_UNKNOWN)
    replicas = _int(subject.get("replicas"), 0)
    topo_key = str(finding.get("topologyKey") or DEFAULT_UNKNOWN)
    f_kind = str(finding.get("kind") or DEFAULT_FINDING_KIND_DRIFT)
    key = CLUSTER_KEY_SEPARATOR.join([cluster, ns, s_kind, s_name, topo_key, f_kind])

    score = finding.get(SCORE_FIELD) if isinstance(finding.get(SCORE_FIELD), dict) else {}
    domains = finding.get("domains") if isinstance(finding.get("domains"), list) else []
    max_actual = 0
    total_actual = 0
    domain_parts: list[str] = []
    for d in domains:
        if not isinstance(d, dict):
            continue
        d_name = str(d.get("domain") or DEFAULT_DOMAIN_UNKNOWN)
        actual = _int(d.get("actual"), 0)
        if actual > max_actual:
            max_actual = actual
        total_actual += actual
        domain_parts.append(f"{d_name}: {actual}")
    denom = replicas if replicas > 0 else total_actual
    raw_share_opt = _float(score.get(MAX_DOMAIN_SHARE_RAW_FIELD), None)
    fallback_share = max_actual / denom if denom > 0 else 0.0
    max_share = raw_share_opt if raw_share_opt is not None else fallback_share
    has_max_share = raw_share_opt is not None or denom > 0
    blast_pct = round(max_share * 100)
    blast_radius = f"{max_actual}/{denom} ({blast_pct}%)" if denom > 0 else DEFAULT_DISPLAY_NA

    raw_observed_skew = _int(score.get(OBSERVED_SKEW_RAW_FIELD), None)
    raw_min_skew = _int(score.get(MIN_ACHIEVABLE_SKEW_FIELD), None)
    raw_drift = _float(score.get(DRIFT_FIELD), None)
    remediation = finding.get("remediation") if isinstance(finding.get("remediation"), dict) else {}
    return {
        "key": key,
        "cluster": cluster,
        "kind": f_kind,
        "namespace": ns,
        "subject_kind": s_kind,
        "subject_name": s_name,
        "topology_key": topo_key,
        "tier": str(finding.get("tier") or ""),
        "severity": str(finding.get("severity") or DEFAULT_SEVERITY),
        "suspected_cause": str(finding.get("suspectedCause") or DEFAULT_UNKNOWN),
        "contributing_factors": _str_list(finding.get("contributingFactors")),
        "observed_skew": _int(raw_observed_skew, 0),
        EXCESS_OVER_FLOOR_KEY: (
            raw_observed_skew - raw_min_skew
            if raw_observed_skew is not None and raw_min_skew is not None
            else None
        ),
        DRIFT_KEY: round(raw_drift if raw_drift is not None else ZERO_FLOAT, SCORE_ROUND_DECIMALS),
        HAS_DRIFT_KEY: raw_drift is not None,
        MAX_DOMAIN_SHARE_KEY: round(max_share, SCORE_ROUND_DECIMALS),
        HAS_MAX_DOMAIN_SHARE_KEY: has_max_share,
        "distribution_display": ", ".join(domain_parts) if domain_parts else DEFAULT_DISPLAY_NA,
        "blast_radius_display": blast_radius,
        "remediation": {
            "kind": str(remediation.get("kind") or ""),
            "summary": str(remediation.get("summary") or ""),
            "yaml": str(remediation.get("yaml") or ""),
        },
    }


def normalize_rank_finding(cluster: str, finding: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single rank_findings entry with its canonical ledger key.

    A `leeway.RankFinding` (pkg/leeway/rankfinding.go) carries `subject`
    (`{kind: "PreferenceAxis", name: <class>}`), `objectKind` (`ComputeClass`),
    `rule` (the judging rule, e.g. `last-rank`), `observed` (`rank0Share`,
    `lastRank`, `lastRankShare`, `meanRank`, `pendingPods`, ...), `ranks[]`
    (`rank`, `rules`, `share`, `pods`) and `reason`; it has no
    `suspectedCause`, `contributingFactors` or `remediation`. The rule stands
    in for the cause in the ledger's change detection, and the last-rank share
    -- the fraction of the window the class spent on its last-resort rank --
    stands in for the blast-radius share.
    """
    subject = finding.get("subject") if isinstance(finding.get("subject"), dict) else {}
    cc_name = str(subject.get("name") or DEFAULT_UNKNOWN)
    s_kind = str(finding.get("objectKind") or DEFAULT_SUBJECT_KIND_COMPUTE_CLASS)
    f_kind = str(finding.get("kind") or DEFAULT_FINDING_KIND_RANK)
    rule = str(finding.get("rule") or "")
    topo_key = f"rule:{rule}" if rule else DEFAULT_TOPOLOGY_KEY_COMPUTE_CLASS
    key = CLUSTER_KEY_SEPARATOR.join([cluster, CLUSTER_WIDE_NAMESPACE, s_kind, cc_name, topo_key, f_kind])
    observed = finding.get("observed") if isinstance(finding.get("observed"), dict) else {}
    last_rank = _int(observed.get("lastRank"), 0)
    last_rank_share = _float(observed.get("lastRankShare"), 0.0)
    rank0_share = _float(observed.get("rank0Share"), 0.0)
    mean_rank = _float(observed.get("meanRank"), 0.0)
    pending = _int(observed.get("pendingPods"), 0)
    ranks = finding.get("ranks") if isinstance(finding.get("ranks"), list) else []
    rank_parts = [
        f"rank {_int(r.get('rank'), 0)} ({r.get('rules') or 'no rules'}): {round(_float(r.get('share'), 0.0) * 100)}%"
        for r in ranks
        if isinstance(r, dict)
    ]
    reason = str(finding.get("reason") or "").strip()
    return {
        "key": key,
        "cluster": cluster,
        "kind": f_kind,
        "namespace": CLUSTER_WIDE_NAMESPACE,
        "subject_kind": s_kind,
        "subject_name": cc_name,
        "topology_key": topo_key,
        "tier": str(finding.get("tier") or ""),
        "severity": str(finding.get("severity") or DEFAULT_SEVERITY),
        "suspected_cause": rule or DEFAULT_UNKNOWN,
        "contributing_factors": [reason] if reason else [],
        "observed_skew": last_rank,
        "max_domain_share": round(last_rank_share, 4),
        "distribution_display": (
            ", ".join(rank_parts)
            if rank_parts
            else f"rank0Share={round(rank0_share * 100)}%, lastRankShare={round(last_rank_share * 100)}%, meanRank={mean_rank:g}"
        ),
        "blast_radius_display": f"lastRankShare {round(last_rank_share * 100)}%" + (f", {pending} pending" if pending else ""),
        "remediation": {"kind": "", "summary": "", "yaml": ""},
    }


def passes_topology_thresholds(
    norm: dict[str, Any],
    *,
    min_sev_rank: int | None = None,
    min_d: float | None = None,
    min_share: float | None = None,
    min_excess: int | None = None,
) -> bool:
    """Return True when a normalized topology finding passes configured alert thresholds."""
    sev_floor = min_severity_rank() if min_sev_rank is None else min_sev_rank
    if SEVERITY_RANKS.get(norm[SEVERITY_FIELD], SEVERITY_RANKS[DEFAULT_SEVERITY]) < sev_floor:
        return False
    if norm[KIND_FIELD] == FINDING_KIND_DOMAIN_UNAVAILABLE:
        return True
    excess_floor = min_excess_over_floor() if min_excess is None else min_excess
    excess = norm.get(EXCESS_OVER_FLOOR_KEY)
    if (
        norm[SUSPECTED_CAUSE_FIELD] == DEFAULT_UNKNOWN
        and excess is not None
        and excess < excess_floor
    ):
        return False
    drift_floor = min_drift() if min_d is None else min_d
    if (
        norm[SUSPECTED_CAUSE_FIELD] != CAUSE_SELECTOR_CONFINED
        and norm[HAS_DRIFT_KEY]
        and norm[DRIFT_KEY] < drift_floor
    ):
        return False
    share_floor = min_max_domain_share() if min_share is None else min_share
    if norm[HAS_MAX_DOMAIN_SHARE_KEY] and norm[MAX_DOMAIN_SHARE_KEY] < share_floor:
        return False
    return True


def passes_rank_thresholds(norm: dict[str, Any], *, min_sev_rank: int | None = None) -> bool:
    """Return True when a normalized rank finding passes configured alert thresholds.

    ComputeClass rank findings (`rank_wedged`, `rank0-share` on >=3-tier classes,
    `rank_no_migration`) can legitimately have `lastRankShare == 0.0`, so
    `LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE` applies to topology findings only.
    """
    sev_floor = min_severity_rank() if min_sev_rank is None else min_sev_rank
    return SEVERITY_RANKS.get(norm[SEVERITY_FIELD], SEVERITY_RANKS[DEFAULT_SEVERITY]) >= sev_floor


def filter_report_findings(report: dict[str, Any]) -> dict[str, Any]:
    """Filter a merged report's findings and summary through the active alert thresholds."""
    min_sev_rank = min_severity_rank()
    min_d = min_drift()
    min_share = min_max_domain_share()
    min_excess = min_excess_over_floor()
    filtered_clusters: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    topo_total = 0
    rank_total = 0
    by_severity: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    for cr in report.get(CLUSTERS_FIELD, []):
        if not isinstance(cr, dict):
            continue
        cluster = canonical_cluster_name(cr)
        entry = dict(cr)
        if entry.get(STATUS_FIELD) == STATUS_OK:
            succeeded += 1
            kept_topo: list[dict[str, Any]] = []
            for tf in entry.get(TOPOLOGY_FINDINGS_FIELD) or []:
                if isinstance(tf, dict) and passes_topology_thresholds(
                    normalize_topology_finding(cluster, tf),
                    min_sev_rank=min_sev_rank,
                    min_d=min_d,
                    min_share=min_share,
                    min_excess=min_excess,
                ):
                    kept_topo.append(tf)
            kept_rank: list[dict[str, Any]] = []
            for rf in entry.get(RANK_FINDINGS_FIELD) or []:
                if isinstance(rf, dict) and passes_rank_thresholds(
                    normalize_rank_finding(cluster, rf),
                    min_sev_rank=min_sev_rank,
                ):
                    kept_rank.append(rf)
            entry[TOPOLOGY_FINDINGS_FIELD] = kept_topo
            entry[RANK_FINDINGS_FIELD] = kept_rank
            topo_total += len(kept_topo)
            rank_total += len(kept_rank)
            for item in kept_topo + kept_rank:
                sev = str(item.get(SEVERITY_FIELD) or "")
                tier = str(item.get(TIER_FIELD) or "")
                if sev:
                    by_severity[sev] = by_severity.get(sev, 0) + 1
                if tier:
                    by_tier[tier] = by_tier.get(tier, 0) + 1
        else:
            failed += 1
        filtered_clusters.append(entry)
    summary: dict[str, Any] = {
        CLUSTERS_TOTAL_FIELD: len(filtered_clusters),
        CLUSTERS_SUCCEEDED_FIELD: succeeded,
        CLUSTERS_FAILED_FIELD: failed,
        TOPOLOGY_FINDINGS_FIELD: topo_total,
        RANK_FINDINGS_FIELD: rank_total,
    }
    if by_severity:
        summary[BY_SEVERITY_FIELD] = by_severity
    if by_tier:
        summary[BY_TIER_FIELD] = by_tier
    updated = dict(report)
    updated[CLUSTERS_FIELD] = filtered_clusters
    updated[SUMMARY_FIELD] = summary
    return updated


def extract_findings(
    report: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], set[str], dict[str, str]]:
    """Extract normalized findings, ok clusters, and per-cluster errors from a report."""
    findings: dict[str, dict[str, Any]] = {}
    ok_clusters: set[str] = set()
    cluster_errors: dict[str, str] = {}
    for cr in report.get(CLUSTERS_FIELD, []):
        if not isinstance(cr, dict):
            continue
        cluster = canonical_cluster_name(cr)
        if not cluster:
            continue
        if cr.get(STATUS_FIELD) == STATUS_OK:
            ok_clusters.add(cluster)
            for tf in cr.get(TOPOLOGY_FINDINGS_FIELD) or []:
                if isinstance(tf, dict):
                    norm = normalize_topology_finding(cluster, tf)
                    findings[norm[KEY_FIELD]] = norm
            for rf in cr.get(RANK_FINDINGS_FIELD) or []:
                if isinstance(rf, dict):
                    norm = normalize_rank_finding(cluster, rf)
                    findings[norm[KEY_FIELD]] = norm
        else:
            cluster_errors[cluster] = str(cr.get(ERROR_FIELD) or DEFAULT_CLUSTER_SCAN_FAILED)
    return findings, ok_clusters, cluster_errors


def finding_trigger_reason(
    item: dict[str, Any],
    prior: dict[str, Any] | None,
    now: datetime,
    days: int,
) -> str | None:
    """Return why a finding is due to be reported on this tick, or None if not due."""
    if not prior or not isinstance(prior, dict):
        return REASON_NEW
    prior_cause = str(prior.get("suspected_cause") or "")
    prior_sev = str(prior.get("severity") or "")
    cur_cause = str(item.get("suspected_cause") or "")
    cur_sev = str(item.get("severity") or "")
    if cur_cause != prior_cause or SEVERITY_RANKS.get(cur_sev, 0) > SEVERITY_RANKS.get(prior_sev, 0):
        return REASON_CHANGED
    last_reported = parse_iso(prior.get(LAST_REPORT_KEY))
    if last_reported is None:
        return REASON_NEW
    window = timedelta(days=days) - timedelta(seconds=REFRESH_SLACK_SECONDS)
    if now - last_reported >= window:
        return REASON_REFRESH
    return None


def clip_text(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, the cut marked with an ellipsis."""
    if len(text) <= limit:
        return text
    return text[: limit - len(CHAT_ELLIPSIS)] + CHAT_ELLIPSIS


def plural(nouns: tuple[str, str], count: int) -> str:
    return nouns[count != 1]


def is_rank_finding(item: dict[str, Any]) -> bool:
    return str(item.get(KIND_FIELD) or "").startswith(RANK_KIND_PREFIX)


def cause_phrase(cause: object, *, zone: bool = False) -> str:
    """leeway's cause code (or a rank finding's rule) in plain words, worded for
    a zone finding when `zone` is set."""
    code = str(cause or DEFAULT_UNKNOWN)
    if zone and code in ZONE_CAUSE_PHRASES:
        return ZONE_CAUSE_PHRASES[code]
    return CAUSE_PHRASES.get(code, CAUSE_PHRASE_FALLBACK)


def short_finding_label(item: dict[str, Any]) -> str:
    """What a finding is about, in plain words: the workload, zone, compute
    class or node pool and the cluster it is on (`kube-dns (kube-system) on
    prod-east`)."""
    cluster = clip_text(str(item.get(CLUSTER_FIELD) or "").rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1], CHAT_NAME_MAX_CHARS)
    ns = str(item.get(NAMESPACE_FIELD) or "")
    name = clip_text(str(item.get(SUBJECT_NAME_FIELD) or DEFAULT_UNKNOWN), CHAT_NAME_MAX_CHARS)
    if str(item.get(KIND_FIELD) or "") == FINDING_KIND_DOMAIN_UNAVAILABLE:
        return SUBJECT_ZONE.format(name=name, cluster=cluster)
    if is_rank_finding(item):
        return SUBJECT_COMPUTE_CLASS.format(name=name, cluster=cluster)
    if ns and ns != CLUSTER_WIDE_NAMESPACE:
        return SUBJECT_NAMESPACED.format(name=name, namespace=clip_text(ns, CHAT_NAME_MAX_CHARS), cluster=cluster)
    kind = str(item.get(SUBJECT_KIND_FIELD) or "")
    if kind == SUBJECT_KIND_NODE_GROUP:
        return SUBJECT_NODE_POOL.format(name=name, cluster=cluster)
    if kind:
        return SUBJECT_KIND_NAMED.format(kind=clip_text(kind, CHAT_NAME_MAX_CHARS), name=name, cluster=cluster)
    return SUBJECT_CLUSTER_WIDE.format(name=name, cluster=cluster)


def is_platform_managed(item: dict[str, Any]) -> bool:
    """Whether leeway marked the finding's workload as one the cluster platform
    reconciles (remediation.kind platform_managed)."""
    remediation = item.get(REMEDIATION_FIELD)
    return isinstance(remediation, dict) and remediation.get(KIND_FIELD) == REMEDIATION_KIND_PLATFORM_MANAGED


def due_chat_item(item: dict[str, Any]) -> str:
    """One due finding as a chat item: what it is about, how concentrated, and why."""
    subject = short_finding_label(item)
    is_zone = str(item.get(KIND_FIELD) or "") == FINDING_KIND_DOMAIN_UNAVAILABLE
    cause = cause_phrase(item.get(SUSPECTED_CAUSE_FIELD), zone=is_zone)
    if is_platform_managed(item):
        code = str(item.get(SUSPECTED_CAUSE_FIELD) or DEFAULT_UNKNOWN)
        known = code != DEFAULT_UNKNOWN and code in CAUSE_PHRASES
        cause = PLATFORM_MANAGED_WITH_CAUSE.format(cause=cause) if known else PLATFORM_MANAGED_PHRASE
    pct = round(_float(item.get(MAX_DOMAIN_SHARE_KEY), ZERO_FLOAT) * PERCENT_SCALE)
    ns = str(item.get(NAMESPACE_FIELD) or "")
    if is_zone:
        text = ITEM_ZONE.format(subject=subject, cause=cause)
    elif is_rank_finding(item):
        template = ITEM_RANK_WITH_SHARE if pct > 0 else ITEM_RANK
        text = template.format(subject=subject, cause=cause, pct=pct)
    elif ns and ns != CLUSTER_WIDE_NAMESPACE:
        text = ITEM_WORKLOAD.format(subject=subject, pct=pct, cause=cause)
    elif str(item.get(SUBJECT_KIND_FIELD) or "") == SUBJECT_KIND_NODE_GROUP:
        text = ITEM_NODE_POOL.format(subject=subject, pct=pct, cause=cause)
    else:
        text = ITEM_CLUSTER_WIDE.format(subject=subject, pct=pct, cause=cause)
    if len(text) > CHAT_ITEM_MAX_CHARS:
        head, join, cluster = subject.rpartition(SUBJECT_CLUSTER_JOIN)
        rest = text[len(subject) :]
        room = max(CHAT_ITEM_MAX_CHARS - len(join + cluster + rest), CHAT_SUBJECT_MIN_CHARS)
        head = clip_text(head, room)
        over = len(head + join + cluster + rest) - CHAT_ITEM_MAX_CHARS
        if over > 0:
            cluster = clip_text(cluster, max(len(cluster) - over, CHAT_SUBJECT_MIN_CHARS))
        text = head + join + cluster + rest
    return clip_text(text, CHAT_ITEM_MAX_CHARS)


def chat_item_order(item: dict[str, Any]) -> tuple[int, bool, float, str]:
    """Most severe first; at one severity a zone that takes no pods (the cause
    of the skew around it), then the most concentrated; then by key."""
    return (
        -SEVERITY_RANKS.get(str(item.get(SEVERITY_FIELD) or ""), 0),
        str(item.get(KIND_FIELD) or "") != FINDING_KIND_DOMAIN_UNAVAILABLE,
        -_float(item.get(MAX_DOMAIN_SHARE_KEY), ZERO_FLOAT),
        str(item.get(KEY_FIELD) or ""),
    )


def topic_summary(message: str) -> str:
    """A chat message's headline as plain text: the summary other agents read
    on the blackboard topic, which carries the report itself as data."""
    headline = message.split(CHAT_LINE_SEPARATOR, 1)[0]
    bold_open, bold_close = CHAT_HEADLINE.split(CHAT_HEADLINE_PLACEHOLDER)
    if headline.startswith(bold_open) and headline.endswith(bold_close):
        headline = headline[len(bold_open) : len(headline) - len(bold_close)]
    return headline


def plain_status_line(line: str) -> str:
    """Strip the bold headline markers from a status line that follows an earlier line in the post."""
    bold_open, bold_close = CHAT_HEADLINE.split(CHAT_HEADLINE_PLACEHOLDER)
    if line.startswith(bold_open):
        end = line.find(bold_close, len(bold_open))
        if end != -1:
            return line[len(bold_open) : end] + line[end + len(bold_close) :]
    return line


def chat_message(headline: str, items: list[str], tail: str = "") -> str:
    """A bold headline, at most MAX_CHAT_ITEMS items and "and N more", then `tail`."""
    lines = [CHAT_HEADLINE.format(text=headline)]
    lines.extend(CHAT_ITEM.format(text=text) for text in items[:MAX_CHAT_ITEMS])
    if len(items) > MAX_CHAT_ITEMS:
        lines.append(CHAT_MORE_ITEM.format(count=len(items) - MAX_CHAT_ITEMS))
    if tail:
        lines.append(tail)
    return CHAT_LINE_SEPARATOR.join(lines)


def resolved_message(labels: list[str]) -> str:
    """The chat message for findings that cleared, named by `short_finding_label`."""
    count = len(labels)
    headline = RESOLVED_HEADLINE.format(count=count, problems=plural(PROBLEM_NOUN, count), has=plural(HAS_VERB, count))
    return chat_message(headline, labels)


def due_where(due_items: list[dict[str, Any]]) -> str:
    """Where due findings are: the one cluster by name, or how many clusters."""
    clusters = sorted({str(item.get(CLUSTER_FIELD) or "") for item in due_items})
    if len(clusters) == 1:
        return DUE_WHERE_CLUSTER.format(
            cluster=clip_text(clusters[0].rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1], CHAT_NAME_MAX_CHARS)
        )
    return DUE_WHERE_CLUSTERS.format(count=len(clusters), clusters=plural(CLUSTER_NOUN, len(clusters)))


def cutover_message(due_items: list[dict[str, Any]], next_date: str, *, follow_up: bool = True) -> str:
    """The cutover list: findings on clusters read clean for the first time in
    the lap, by their labels, as already open rather than new. Without
    `follow_up` (a due list follows with its own) it ends on the note alone."""
    count = len(due_items)
    headline = CUTOVER_HEADLINE.format(count=count, problems=plural(PROBLEM_NOUN, count), where=due_where(due_items))
    items = [short_finding_label(item) for item in sorted(due_items, key=chat_item_order)]
    tail = CUTOVER_FOLLOW_UP.format(next_date=next_date) if follow_up else CUTOVER_NOTE
    return chat_message(headline, items, tail)


def report_message(due_items: list[dict[str, Any]], due_reasons: list[str], next_date: str) -> str:
    """The post for this tick's due findings. A new finding on a cluster read
    clean for the first time in the cutover lap (`_cutover_clusters`) goes in
    the cutover list; every other due finding, a new one on a cluster read
    clean earlier in the lap included, goes in `due_message` after it."""
    first = [
        i for i, (item, reason) in enumerate(zip(due_items, due_reasons))
        if reason == REASON_NEW and str(item.get(CLUSTER_FIELD) or "") in _cutover_clusters
    ]
    if not first:
        return due_message(due_items, due_reasons, next_date)
    rest = [i for i in range(len(due_items)) if i not in set(first)]
    parts = [cutover_message([due_items[i] for i in first], next_date, follow_up=not rest)]
    if rest:
        parts.append(due_message([due_items[i] for i in rest], [due_reasons[i] for i in rest], next_date))
    return CHAT_LINE_SEPARATOR.join(parts)


def due_message(due_items: list[dict[str, Any]], due_reasons: list[str], next_date: str) -> str:
    """The chat message for findings due this tick: how many, where, and why."""
    count = len(due_items)
    where = due_where(due_items)
    labels = [(label, due_reasons.count(reason)) for reason, label in REASON_LABELS.items() if reason in due_reasons]
    if len(labels) == 1:
        label = labels[0][0]
        breakdown = label if count == 1 else BREAKDOWN_ALL.format(label=label)
    else:
        breakdown = LIST_SEPARATOR.join(BREAKDOWN_PART.format(count=n, label=label) for label, n in labels)
    headline = DUE_HEADLINE.format(count=count, problems=plural(PROBLEM_NOUN, count), where=where, breakdown=breakdown)
    items = [due_chat_item(item) for item in sorted(due_items, key=chat_item_order)]
    return chat_message(headline, items, DUE_FOLLOW_UP.format(next_date=next_date))


def format_name_list(names: list[str], limit: int = MAX_NAMES_IN_LINE) -> str:
    if len(names) <= limit:
        return ", ".join(names)
    shown = ", ".join(names[:limit])
    return shown + NAMES_OVERFLOW.format(more=len(names) - limit)


# --- ledger & report persistence ---------------------------------------------


def empty_ledger() -> dict[str, Any]:
    return {LEDGER_SCHEMA_KEY: LEDGER_SCHEMA_VERSION, FINDINGS_KEY: {}}


def load_ledger(home: Path) -> dict[str, Any]:
    path = home / LEDGER_FILE_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_ledger()
    except OSError as exc:
        raise LedgerUnusable(f"ledger at {path} could not be read ({exc}); refusing to overwrite it") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise LedgerUnusable(f"ledger at {path} is not valid JSON ({exc}); refusing to overwrite it") from None
    if not isinstance(data, dict) or (FINDINGS_KEY in data and not isinstance(data.get(FINDINGS_KEY), dict)):
        raise LedgerUnusable(f"ledger at {path} is not this job's ledger; refusing to overwrite it")
    data.setdefault(FINDINGS_KEY, {})
    data[LEDGER_SCHEMA_KEY] = LEDGER_SCHEMA_VERSION
    return data


def save_ledger(home: Path, ledger: dict[str, Any]) -> None:
    try:
        home.mkdir(parents=True, exist_ok=True)
        target = home / LEDGER_FILE_NAME
        tmp = home / (LEDGER_FILE_NAME + LEDGER_TMP_SUFFIX)
        tmp.write_text(json.dumps(ledger, indent=JSON_INDENT, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        raise WriteFailed(f"cannot write ledger at {home / LEDGER_FILE_NAME}: {exc}") from exc


def render_markdown_report(
    report: dict[str, Any],
    findings: dict[str, dict[str, Any]],
    due_reasons: dict[str, str],
    scan_errors: dict[str, str],
    now: datetime,
    days: int,
    not_reached: dict[str, str] | None = None,
) -> str:
    next_date = (now + timedelta(days=days)).strftime(DATE_FORMAT)
    reasons_counts: dict[str, int] = {}
    for reason in due_reasons.values():
        reasons_counts[reason] = reasons_counts.get(reason, 0) + 1
    reasons_summary = (
        ", ".join(f"{count} {reason}" for reason, count in sorted(reasons_counts.items())) or REASON_ALL_RESOLVED
    )

    lines: list[str] = [
        "# Topology Skew & Leeway Report",
        "",
        (
            f"Produced {iso(now)} by the `leeway-watch` job ({reasons_summary}). "
            f"The next scheduled refresh is after {next_date} while any finding persists."
        ),
        "",
        "## Fleet Summary",
        "",
        "| Cluster | Status | Topology Findings | Rank Findings | Due This Tick |",
        "| ------- | ------ | ----------------: | ------------: | ------------: |",
    ]
    for cr in report.get("clusters", []):
        if not isinstance(cr, dict):
            continue
        c_name = str(cr.get("cluster") or "")
        status = str(cr.get("status") or "")
        t_count = len(cr.get("topology_findings") or [])
        r_count = len(cr.get("rank_findings") or [])
        c_due = sum(1 for k, f in findings.items() if f["cluster"] == c_name and k in due_reasons)
        lines.append(f"| `{c_name}` | `{status}` | {t_count} | {r_count} | {c_due} |")

    lines.extend(
        [
            "",
            "## Findings",
            "",
            "| Cluster | Workload / Subject | Axis | Tier | Severity | Blast Radius | Distribution | Suspected Cause | Trigger |",
            "| ------- | ------------------ | ---- | :--: | -------- | ------------ | ------------ | --------------- | ------- |",
        ]
    )
    for key in sorted(findings):
        item = findings[key]
        subj = (
            f"`{item['namespace']}/{item['subject_kind']}/{item['subject_name']}`"
            if item["namespace"] != CLUSTER_WIDE_NAMESPACE
            else f"`{item['subject_kind']}/{item['subject_name']}`"
        )
        trigger = due_reasons.get(key, "active")
        lines.append(
            f"| `{item['cluster']}` | {subj} | `{item['topology_key']}` | {item['tier'] or '—'} | "
            f"`{item['severity']}` | {item['blast_radius_display']} | {item['distribution_display']} | "
            f"`{item['suspected_cause']}` | {trigger} |"
        )

    lines.extend(["", "## Remediation Details", ""])
    for key in sorted(findings):
        item = findings[key]
        subj = (
            f"{item['namespace']}/{item['subject_kind']}/{item['subject_name']}"
            if item["namespace"] != CLUSTER_WIDE_NAMESPACE
            else f"{item['subject_kind']}/{item['subject_name']}"
        )
        rem = item.get("remediation") or {}
        lines.append(f"### `{item['cluster']}` — `{subj}` (`{item['kind']}`)")
        lines.append("")
        lines.append(f"- **Severity / Tier:** `{item['severity']}` (Tier {item['tier'] or '—'})")
        lines.append(f"- **Topology Key:** `{item['topology_key']}`")
        lines.append(f"- **Replica Distribution:** {item['distribution_display']}")
        lines.append(f"- **Single-Zone Blast Radius:** {item['blast_radius_display']}")
        lines.append(f"- **Suspected Cause:** `{item['suspected_cause']}`")
        if item.get("contributing_factors"):
            lines.append(f"- **Contributing Factors:** {', '.join(item['contributing_factors'])}")
        if rem.get("kind") or rem.get("summary"):
            lines.append(f"- **Remediation (`{rem.get('kind') or 'action'}`):** {rem.get('summary')}")
        if rem.get("yaml"):
            lines.extend(["", "```yaml", str(rem["yaml"]).rstrip(), "```"])
        lines.append("")

    if scan_errors:
        lines.extend(["## Scan Errors", ""])
        for target, err in sorted(scan_errors.items()):
            lines.append(f"- `{target}`: {err}")
        lines.append("")
    if not_reached:
        lines.extend([REPORT_NOT_REACHED_HEADING, "", REPORT_NOT_REACHED_INTRO, ""])
        for target, gap in sorted(not_reached.items()):
            lines.append(f"- `{target}`: {gap}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def update_symlink(link: Path, target_name: str) -> None:
    tmp = link.with_name(link.name + LEDGER_TMP_SUFFIX)
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target_name)
    os.replace(tmp, link)


def prune_old_reports(reports_dir: Path) -> None:
    md_files = sorted(
        p for p in reports_dir.glob(f"*{REPORT_MARKDOWN_SUFFIX}") if not p.is_symlink()
    )
    excess = len(md_files) - REPORTS_KEPT
    if excess <= 0:
        return
    for old_md in md_files[:excess]:
        old_json = old_md.with_suffix(REPORT_JSON_SUFFIX)
        for p in (old_md, old_json):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def write_report_files(
    home: Path,
    report: dict[str, Any],
    markdown: str,
    now: datetime,
) -> Path:
    reports_dir = home / REPORTS_DIR_NAME
    stamp = now.strftime(REPORT_TIMESTAMP_FORMAT)
    md_name = stamp + REPORT_MARKDOWN_SUFFIX
    json_name = stamp + REPORT_JSON_SUFFIX
    md_path = reports_dir / md_name
    json_path = reports_dir / json_name
    try:
        reports_dir.mkdir(parents=True, exist_ok=True)
        md_path.write_text(markdown, encoding="utf-8")
        json_path.write_text(json.dumps(report, indent=JSON_INDENT, sort_keys=True) + "\n", encoding="utf-8")
        update_symlink(reports_dir / LATEST_MD_LINK_NAME, md_name)
        update_symlink(reports_dir / LATEST_JSON_LINK_NAME, json_name)
        prune_old_reports(reports_dir)
    except OSError as exc:
        raise WriteFailed(f"cannot write report under {reports_dir}: {exc}") from exc
    return md_path


def a2a_encoded_size(value: Any) -> int:
    """Estimate the bytes Go's json.Marshal writes for `value`, as `a2a topics write` re-encodes it."""
    text = json.dumps(value, ensure_ascii=False, separators=COMPACT_JSON_SEPARATORS)
    size = len(text.encode(UTF8))
    size += GO_HTML_ESCAPE_EXTRA_BYTES * sum(text.count(c) for c in GO_HTML_ESCAPED_CHARS)
    size += GO_LINE_SEPARATOR_EXTRA_BYTES * sum(text.count(c) for c in GO_LINE_SEPARATOR_CHARS)
    return size


def topic_artifact(summary_text: str, data: Any) -> dict[str, Any]:
    """The artifact `a2a topics write` publishes for `--text` and `--data` (lib.NewTopicArtifact)."""
    parts: list[dict[str, Any]] = []
    if summary_text:
        parts.append({PART_KIND_FIELD: PART_KIND_TEXT, PART_TEXT_FIELD: summary_text})
    parts.append({PART_KIND_FIELD: PART_KIND_DATA, PART_DATA_FIELD: data})
    return {ARTIFACT_NAME_FIELD: A2A_TOPIC_NAME, ARTIFACT_PARTS_FIELD: parts}


def topic_artifact_size(summary_text: str, data: Any) -> int:
    return a2a_encoded_size(topic_artifact(summary_text, data))


def finding_severity(finding: object) -> str:
    if not isinstance(finding, dict):
        return DEFAULT_UNKNOWN
    return str(finding.get(SEVERITY_FIELD) or DEFAULT_SEVERITY)


def finding_sort_key(finding: object) -> tuple[int, tuple[bool, str]]:
    """Most severe first, then tier A before B before C, then findings without a tier."""
    if not isinstance(finding, dict):
        return 0, NO_TIER_SORT_KEY
    tier = str(finding.get(TIER_FIELD) or "")
    return -SEVERITY_RANKS.get(finding_severity(finding), 0), ((False, tier) if tier else NO_TIER_SORT_KEY)


def cap_topic_report(
    report: dict[str, Any],
    summary_text: str,
    full_report_path: Path,
) -> tuple[str, dict[str, Any]]:
    """Cut `report` to its most severe findings whose topic artifact fits under TOPIC_ARTIFACT_BUDGET_BYTES.

    Every finding left out is no more severe than every finding kept. The
    summary stays the full report's; `truncated` names what was left out and
    where the full report is. When the clusters alone do not fit, they are
    left out too.
    """
    clusters = report.get(CLUSTERS_FIELD)
    if not isinstance(clusters, list):
        clusters = []
    # (sort key, cluster index, list index, finding index, finding)
    candidates: list[tuple[Any, int, int, int, Any]] = []
    for ci, cr in enumerate(clusters):
        if not isinstance(cr, dict):
            continue
        for li, field in enumerate(FINDING_LIST_FIELDS):
            items = cr.get(field)
            if isinstance(items, list):
                for fi, finding in enumerate(items):
                    candidates.append((finding_sort_key(finding), ci, li, fi, finding))
    candidates.sort(key=lambda c: c[:4])
    severity_totals: dict[str, int] = {}
    for c in candidates:
        sev = finding_severity(c[4])
        severity_totals[sev] = severity_totals.get(sev, 0) + 1
    total = len(candidates)
    path = str(full_report_path)

    def build(
        kept: list[tuple[Any, int, int, int, Any]],
        keep_clusters: bool,
        *,
        widest: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        placed: list[Any] = []
        if keep_clusters:
            for cr in clusters:
                if isinstance(cr, dict):
                    entry = dict(cr)
                    for field in FINDING_LIST_FIELDS:
                        if isinstance(cr.get(field), list):
                            entry[field] = []
                    placed.append(entry)
                else:
                    placed.append(cr)
            for c in sorted(kept, key=lambda c: c[1:4]):
                placed[c[1]][FINDING_LIST_FIELDS[c[2]]].append(c[4])
        # widest: every count at the most digits it can take, for sizing.
        published = total if widest else len(kept)
        omitted = total if widest else total - published
        omitted_by_severity = dict(severity_totals)
        if not widest:
            for c in kept:
                sev = finding_severity(c[4])
                omitted_by_severity[sev] -= 1
                if not omitted_by_severity[sev]:
                    del omitted_by_severity[sev]
        truncated: dict[str, Any] = {
            TRUNCATED_REASON_FIELD: TRUNCATED_REASON.format(limit=NATS_MAX_PAYLOAD_BYTES),
            TRUNCATED_FULL_REPORT_FIELD: path,
            TRUNCATED_FINDINGS_TOTAL_FIELD: total,
            TRUNCATED_FINDINGS_PUBLISHED_FIELD: published,
            TRUNCATED_FINDINGS_OMITTED_FIELD: omitted,
            TRUNCATED_OMITTED_BY_SEVERITY_FIELD: omitted_by_severity,
        }
        if not keep_clusters:
            truncated[TRUNCATED_CLUSTERS_OMITTED_FIELD] = len(clusters)
        doc = dict(report)
        doc[CLUSTERS_FIELD] = placed
        doc[TRUNCATED_FIELD] = truncated
        text = summary_text + CAPPED_TEXT_SUFFIX.format(published=published, total=total, path=path)
        return text, doc

    # Size the document with every count at its widest, so adding findings
    # costs only their own bytes and a comma each.
    bound_text, bound_doc = build([], True, widest=True)
    room = TOPIC_ARTIFACT_BUDGET_BYTES - topic_artifact_size(bound_text, bound_doc)
    keep_clusters = room >= 0
    kept: list[tuple[Any, int, int, int, Any]] = []
    if keep_clusters:
        for c in candidates:
            cost = a2a_encoded_size(c[4]) + JSON_LIST_SEPARATOR_BYTES
            if cost > room:
                break
            room -= cost
            kept.append(c)
    text, doc = build(kept, keep_clusters)
    while kept and topic_artifact_size(text, doc) > TOPIC_ARTIFACT_BUDGET_BYTES:
        kept.pop()
        text, doc = build(kept, keep_clusters)
    return text, doc


def capped_topic_payload(summary_text: str, json_path: Path) -> tuple[str, dict[str, Any]] | None:
    """The capped `--text` and data for a report too large for one bus message, or None to publish it as is."""
    try:
        report = json.loads(json_path.read_text(encoding=UTF8))
    except (OSError, ValueError):
        # `a2a topics write` reads the same file and reports what is wrong with it.
        return None
    if not isinstance(report, dict) or topic_artifact_size(summary_text, report) <= TOPIC_ARTIFACT_BUDGET_BYTES:
        return None
    return cap_topic_report(report, summary_text, json_path.resolve())


def publish_blackboard_topic(summary_text: str, json_path: Path) -> tuple[bool, str | None]:
    """Publish the latest leeway report to `agent.platform.topology-skew` when the A2A bus is configured.

    A report too large for one bus message is published capped
    (`cap_topic_report`) on stdin instead.
    """
    if not os.environ.get(NATS_URL_ENV, "").strip() or not shutil.which(A2A_EXECUTABLE):
        return False, None
    data_arg = f"{A2A_DATA_FILE_PREFIX}{json_path}"
    stdin_data = None
    capped = capped_topic_payload(summary_text, json_path)
    if capped is not None:
        summary_text, payload = capped
        data_arg = A2A_DATA_STDIN
        stdin_data = json.dumps(payload, separators=COMPACT_JSON_SEPARATORS)
    argv = [
        A2A_EXECUTABLE,
        A2A_TOPICS_SUBCOMMAND,
        A2A_WRITE_VERB,
        A2A_TOPIC_NAME,
        A2A_TEXT_FLAG,
        summary_text,
        A2A_DATA_FLAG,
        data_arg,
    ]
    try:
        completed = subprocess.run(
            argv,
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=A2A_PUBLISH_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, A2A_PUBLISH_TIMED_OUT_DETAIL.format(
            topic=A2A_TOPIC_NAME,
            seconds=A2A_PUBLISH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        exc_raw = SPACE_CHAR.join(str(exc).split()).replace(BACKTICK_CHAR, SINGLE_QUOTE_CHAR)
        exc_excerpt = exc_raw[:STDERR_EXCERPT_CHARS] if exc_raw else DEFAULT_NO_OUTPUT
        return False, A2A_PUBLISH_EXCEPTION_DETAIL.format(
            error_type=type(exc).__name__,
            error=exc_excerpt,
        )
    if completed.returncode == 0:
        return True, None
    err_raw = SPACE_CHAR.join((completed.stderr or completed.stdout or "").split()).replace(
        BACKTICK_CHAR, SINGLE_QUOTE_CHAR
    )
    excerpt = err_raw[-STDERR_EXCERPT_CHARS:] if err_raw else DEFAULT_NO_OUTPUT
    detail = A2A_PUBLISH_FAILED_DETAIL.format(
        topic=A2A_TOPIC_NAME,
        code=completed.returncode,
        error=excerpt,
    )
    return False, detail


def record_topic_publish_result(
    err_detail: str | None,
    announced: dict[str, Any],
) -> None:
    """Record blackboard topic publish failure in the ledger's announced map for retry and log details."""
    if err_detail is not None:
        script_log.append(
            WATCH_LOG_FILE,
            [
                TOPIC_PUBLISH_FAILED_LOG.format(
                    prefix=LINE_PREFIX,
                    topic=A2A_TOPIC_NAME,
                    detail=err_detail,
                    subject=A2A_TOPIC_SUBJECT,
                )
            ],
        )
        announced[ANNOUNCED_TOPIC_PUBLISH_KEY] = ERROR_KIND_TOPIC_PUBLISH
    elif ANNOUNCED_TOPIC_PUBLISH_KEY in announced:
        del announced[ANNOUNCED_TOPIC_PUBLISH_KEY]


# --- failure marker ----------------------------------------------------------


def no_report_kinds(kinds: frozenset[str] | set[str], previous: str = "") -> tuple[bool, bool]:
    """Return `(timed_out, failed)` for a no-report sweep, merging `kinds` with `previous`."""
    mixed = NO_REPORT_DETAIL.format(cause=NO_REPORT_MIXED_CAUSE)
    timed_out = ERROR_KIND_TIMEOUT in kinds or previous in (
        mixed,
        NO_REPORT_DETAIL.format(cause=NO_REPORT_TIMED_OUT_CAUSE),
        FAILED_REASON_MIXED,
        FAILED_REASON_TIMED_OUT,
    )
    failed = bool(kinds - {ERROR_KIND_TIMEOUT}) or previous in (
        mixed,
        NO_REPORT_DETAIL.format(cause=NO_REPORT_FAILED_CAUSE),
        FAILED_REASON_MIXED,
        FAILED_REASON_ERROR,
    )
    return timed_out, failed


def failure_detail(exc: Exception, previous: str = "") -> str:
    """A tick failure's detail for the agent's log: the exception's class and
    message, or the plain sentence alone when no call returned a report, naming
    the kinds the `previous` marker named as well."""
    if isinstance(exc, NoReportReturned):
        return no_report_detail(exc.kinds, previous)
    return f"{type(exc).__name__}: {exc}"


def failure_reason(exc: Exception, previous: str = "") -> str:
    """Why a tick failed, in the channel's words: the kind of failure, never its text."""
    if isinstance(exc, WriteFailed):
        return FAILED_REASON_WRITE
    if isinstance(exc, fleet_scope_targets.ScopeRenderUnreadable):
        return FAILED_REASON_SCOPE_UNREADABLE
    if isinstance(exc, NoProject):
        return FAILED_REASON_NO_PROJECT
    if isinstance(exc, LedgerUnusable):
        return FAILED_REASON_LEDGER
    if isinstance(exc, SandboxTimedOut):
        return FAILED_REASON_TIMED_OUT
    if isinstance(exc, NoReportReturned):
        timed_out, failed = no_report_kinds(exc.kinds, previous)
        if timed_out and failed:
            return FAILED_REASON_MIXED
        return FAILED_REASON_TIMED_OUT if timed_out else FAILED_REASON_ERROR
    return FAILED_REASON_ERROR


def needs_admin(reason: str) -> bool:
    """Whether a person has to act before the tick can succeed."""
    return reason in FAILED_REASONS_NEED_ADMIN


def next_attempt(admin: bool) -> str:
    """What happens after a failure, in the channel's words: a person acts, or
    the watch tries again tomorrow for a daily roster entry, else at its next run."""
    if admin:
        return FAILED_NEEDS_ADMIN
    return FAILED_NEXT_DAILY if cron_schedule.job_runs_daily(profile_home(), WATCH_JOB_ID) else FAILED_NEXT_UNKNOWN


def previous_tick_failure(home: Path) -> str:
    """The reason (or legacy detail) the failure marker holds; empty when the last tick ran."""
    try:
        raw = (home / FAILURE_MARKER_FILE_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return LEGACY_NO_REPORT_REASONS.get(raw, raw)


def record_tick_failure(home: Path, exc: Exception, *, dry_run: bool) -> list[str]:
    write = isinstance(exc, WriteFailed)
    previous = previous_tick_failure(home)
    detail = str(exc) if write else failure_detail(exc, previous)
    reason = failure_reason(exc, previous)
    log_line = FAILED_LINE.format(
        prefix=LINE_PREFIX,
        what=FAILED_WHAT_WRITE if write else FAILED_WHAT_TICK,
        detail=detail,
    )
    chat_line = (FAILED_WRITE_LINE if write else FAILED_TICK_LINE).format(
        reason=reason,
        next=next_attempt(needs_admin(reason)),
    )
    if dry_run:
        print(log_line, file=sys.stderr)
        return [chat_line]
    script_log.append(WATCH_LOG_FILE, [log_line])
    marker = home / FAILURE_MARKER_FILE_NAME
    try:
        if previous == reason:
            return []
        home.mkdir(parents=True, exist_ok=True)
        marker.write_text(reason + "\n", encoding="utf-8")
    except OSError:
        pass
    return [chat_line]


def clear_tick_failure(home: Path, *, dry_run: bool) -> list[str]:
    marker = home / FAILURE_MARKER_FILE_NAME
    if dry_run or not marker.is_file():
        return []
    try:
        marker.unlink()
    except OSError:
        return []
    return [RECOVERED_LINE]


# --- main tick ---------------------------------------------------------------


@dataclass
class BatchSweep:
    """What reading one target's clusters in batches produced."""

    reports: list[dict[str, Any]] = field(default_factory=list)
    # The target's one scan-error entry and its kind; None when every cluster
    # was in a call that returned without an error row for it.
    detail: str | None = None
    kind: str | None = None
    # The first failure, for a target where no call returned a report.
    first_error: Exception | None = None
    # How many calls were started, and whether every cluster was in one.
    calls: int = 0
    every_cluster_called: bool = True
    # The clusters returned as ok rows, and those that failed: in a call that
    # raised or timed out, or returned as an error row.
    clean: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    # Whether an error row matched no cluster of its call, so the failure
    # cannot be pinned to a cluster.
    unattributed_failure: bool = False
    # The kinds of the calls that raised or timed out.
    call_failure_kinds: set[str] = field(default_factory=set)


@dataclass
class TargetRead:
    """A target this tick read: its cluster list, and what its calls returned."""

    listed: set[str] = field(default_factory=set)
    clean: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    unattributed_failure: bool = False


def batch_size(call_timeout: int) -> int:
    """Clusters for a call started with `call_timeout` seconds: CLUSTERS_PER_BATCH
    at the full call timeout, else only the waves of PARALLELISM that fit at
    CONSERVATIVE_CLUSTER_READ_SECONDS each."""
    waves = max((call_timeout - LEEWAY_OVERHEAD_SECONDS) // CONSERVATIVE_CLUSTER_READ_SECONDS, 1)
    return min(CLUSTERS_PER_BATCH, PARALLELISM * waves)


def short_cause(raw: object) -> str:
    """One line of a failure's cause, cut to CAUSE_MAX_CHARS."""
    cause = SPACE_CHAR.join(str(raw).split())
    if len(cause) <= CAUSE_MAX_CHARS:
        return cause
    return cause[: CAUSE_MAX_CHARS - len(CAUSE_ELLIPSIS)] + CAUSE_ELLIPSIS


def first_cause(causes: list[str]) -> str:
    """The first cause, and how many different ones followed it."""
    others = len(set(causes) - {causes[0]})
    return causes[0] + (OTHER_CAUSES_SUFFIX.format(count=others) if others else "")


@dataclass
class CallRows:
    """What one call's report returned: the batch's clusters returned as ok
    rows, those returned as error rows with their cause, and the rows that
    matched no cluster of the call (no name, or a short name two of its
    clusters share), which are counted but never named or remembered."""

    ok: set[str] = field(default_factory=set)
    errors: dict[str, str] = field(default_factory=dict)
    unmatched_ok: int = 0
    unmatched_errors: list[str] = field(default_factory=list)


def is_triple(value: str) -> bool:
    """Whether `value` is a `<project>/<location>/<cluster>` triple."""
    parts = value.split(CLUSTER_KEY_SEPARATOR)
    return len(parts) == TRIPLE_PART_COUNT and all(parts)


def row_cluster(row: dict[str, Any], batch: set[str], aliases: dict[str, str]) -> str | None:
    """The call's triple a row is for: by its `source` (`gke:<triple>`), else by
    its `cluster` as a triple, a context name or a short name no two of the
    call's clusters share; None when nothing matches, or when the source is a
    triple the call did not hold."""
    source = str(row.get(SOURCE_FIELD) or "").strip()
    if source.startswith(GKE_SOURCE_PREFIX):
        triple = source[len(GKE_SOURCE_PREFIX) :].strip()
        if triple in batch:
            return triple
        if is_triple(triple):
            return None
    return aliases.get(str(row.get(CLUSTER_FIELD) or "").strip())


def batch_rows(rep: dict[str, Any], batch: list[str]) -> CallRows:
    """Sort a report's rows by the call's clusters (`row_cluster`). A row
    neither ok nor error is neither."""
    held = set(batch)
    aliases: dict[str, str] = {}
    short: dict[str, list[str]] = {}
    for triple in batch:
        aliases[triple] = triple
        parts = triple.split(CLUSTER_KEY_SEPARATOR)
        if len(parts) == TRIPLE_PART_COUNT:
            project, location, cluster = parts
            aliases[GKE_CONTEXT_FORMAT.format(project=project, location=location, cluster=cluster)] = triple
        short.setdefault(parts[-1], []).append(triple)
    aliases.update({name: triples[0] for name, triples in short.items() if len(triples) == 1 and name not in aliases})
    aliases.pop("", None)
    rows = CallRows()
    for row in rep.get(CLUSTERS_FIELD, []):
        if not isinstance(row, dict) or row.get(STATUS_FIELD) not in (STATUS_OK, STATUS_ERROR):
            continue
        name = row_cluster(row, held, aliases)
        cause = short_cause(row.get(ERROR_FIELD) or DEFAULT_CLUSTER_SCAN_FAILED)
        if name is None:
            if row.get(STATUS_FIELD) == STATUS_OK:
                rows.unmatched_ok += 1
            else:
                rows.unmatched_errors.append(cause)
        elif row.get(STATUS_FIELD) == STATUS_OK:
            rows.ok.add(name)
        else:
            rows.errors.setdefault(name, cause)
    rows.ok -= set(rows.errors)
    return rows


def join_names(names: list[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    if len(names) <= 1:
        return "".join(names)
    return NAMED_CLUSTERS_SEPARATOR.join(names[:-1]) + NAMED_CLUSTERS_LAST_SEPARATOR + names[-1]


def order_clusters(triples: list[str], cluster_runs: dict[str, Any], now: datetime) -> list[str]:
    """Least recently stamped first. Clusters with the same stamp are shuffled
    by a hash of the run's date, so batch membership changes from run to run
    and a cluster that hangs its call does not take the same batch-mates down
    every time."""
    salt = now.strftime(DATE_FORMAT)

    def key(triple: str) -> tuple[str, str]:
        mixed = hashlib.sha256(f"{salt}{CLUSTER_KEY_SEPARATOR}{triple}".encode()).hexdigest()
        return str(cluster_runs.get(triple) or ""), mixed

    return sorted(triples, key=key)


def sweep_in_batches(
    label: str,
    triples: list[str],
    deadline: float,
    cluster_runs: dict[str, Any],
    now: datetime,
    *,
    full_names: bool = False,
) -> BatchSweep:
    """Read `triples` in `leeway report` calls of at most `batch_size` clusters.

    Every started call stamps its clusters in `cluster_runs`, however it ends.
    No call starts with less than MIN_PROJECT_RUN_SECONDS left; the clusters
    after that point are not reached. The target's turn ends at its first
    sandbox timeout, so a target whose calls hang costs one call. A failure or
    a gap is one entry named `label`: a target whose one call held every
    cluster and raised keeps that call's own message; any other is summarised
    by counts, naming up to MAX_NAMED_ERROR_CLUSTERS clusters that returned an
    error row (by cluster name, or by triple when `full_names`).
    """
    result = BatchSweep()
    ordered = order_clusters(triples, cluster_runs, now)
    position = read = failed = 0
    causes: list[str] = []
    # (cluster, cause) per error row; the cluster is None for a row that
    # matched no cluster of its call.
    row_errors: list[tuple[str | None, str]] = []
    one_call_detail: str | None = None
    timed_out = False
    while position < len(ordered) and not timed_out:
        remaining = int(deadline - time.monotonic())
        if remaining < MIN_PROJECT_RUN_SECONDS:
            result.first_error = result.first_error or RuntimeError(BUDGET_EXHAUSTED_DETAIL.format(target=label))
            break
        timeout = min(PROJECT_TIMEOUT_SECONDS, remaining)
        batch = ordered[position : position + batch_size(timeout)]
        holds_every_cluster = position == 0 and len(batch) == len(ordered)
        position += len(batch)
        result.calls += 1
        cluster_runs.update(dict.fromkeys(batch, iso(now)))
        try:
            rep = run_leeway_report(CLUSTERS_FLAG, CLUSTER_SEPARATOR.join(sorted(batch)), timeout=timeout)
        except SandboxTimedOut as exc:
            error: Exception = exc
            detail = TIMED_OUT_DETAIL.format(seconds=timeout)
            kind = ERROR_KIND_TIMEOUT
            timed_out = True
        except Exception as exc:  # noqa: BLE001
            error = exc
            detail = SCAN_FAILED_DETAIL.format(target=label, error=f"{type(exc).__name__}: {exc}")
            kind = ERROR_KIND_SCAN_FAILED
        else:
            result.reports.append(rep)
            rows = batch_rows(rep, batch)
            # A report never accounts for more clusters than its call held:
            # rows matched to the batch come first, then the unmatched ones,
            # each counted once, error rows before ok rows.
            room = len(batch) - len(rows.ok) - len(rows.errors)
            unmatched_errors = rows.unmatched_errors[: max(room, 0)]
            unmatched_ok = min(rows.unmatched_ok, max(room - len(unmatched_errors), 0))
            read += len(rows.ok) + unmatched_ok
            result.clean.update(rows.ok)
            result.failed.update(rows.errors)
            result.unattributed_failure = result.unattributed_failure or bool(unmatched_errors)
            row_errors.extend(sorted(rows.errors.items()))
            row_errors.extend((None, cause) for cause in unmatched_errors)
            continue
        result.first_error = result.first_error or error
        result.call_failure_kinds.add(kind)
        failed += len(batch)
        result.failed.update(batch)
        causes.append(short_cause(getattr(error, SHORT_CAUSE_ATTR, None) or error))
        result.kind = result.kind or kind
        one_call_detail = detail if holds_every_cluster else None

    left = len(ordered) - position
    result.every_cluster_called = not left
    if not failed and not row_errors and not left:
        return result
    result.kind = result.kind or (ERROR_KIND_CLUSTER_ERROR if row_errors else ERROR_KIND_BUDGET_EXHAUSTED)
    if result.calls == 0:
        result.detail = BUDGET_EXHAUSTED_DETAIL.format(target=label)
    elif one_call_detail is not None:
        result.detail = one_call_detail
    else:
        left_part = (TURN_ENDED_PART if timed_out else NOT_REACHED_PART).format(count=left) if left else ""
        result.detail = target_summary(
            read, len(ordered), failed, causes, row_errors, left_part, full_names=full_names
        )
    return result


def target_summary(
    read: int,
    total: int,
    failed: int,
    causes: list[str],
    row_errors: list[tuple[str | None, str]],
    left_part: str,
    *,
    full_names: bool = False,
) -> str:
    """A target's counted scan-error entry: how many of its clusters were read,
    then each gap (failed, error rows, `left_part` for those not reached)."""
    gaps: list[str] = []
    if failed:
        gaps.append(FAILED_PART.format(count=failed, cause=first_cause(causes)))
    if row_errors:
        cause = first_cause([row_cause for _, row_cause in row_errors])
        named = [name for name, _ in row_errors if name is not None]
        if len(named) == len(row_errors) <= MAX_NAMED_ERROR_CLUSTERS:
            names = [name if full_names else name.rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1] for name in named]
            gaps.append(NAMED_CLUSTER_ERRORS_PART.format(names=join_names(names), cause=cause))
        elif len(row_errors) == 1:
            gaps.append(ONE_CLUSTER_ERROR_PART.format(cause=cause))
        else:
            gaps.append(CLUSTER_ERRORS_PART.format(count=len(row_errors), cause=cause))
    if left_part:
        gaps.append(left_part)
    return TARGET_SUMMARY_DETAIL.format(read=read, total=total, gaps=GAP_SEPARATOR.join(gaps))


def no_report_detail(kinds: frozenset[str] | set[str], previous: str = "") -> str:
    """The no-report sentence for the kinds of failure a run met: timeouts,
    other failures, or both, together with those the `previous` no-report
    sentence or plain reason named. It names no target and no count."""
    timed_out, failed = no_report_kinds(kinds, previous)
    if timed_out and failed:
        return NO_REPORT_DETAIL.format(cause=NO_REPORT_MIXED_CAUSE)
    return NO_REPORT_DETAIL.format(cause=NO_REPORT_TIMED_OUT_CAUSE if timed_out else NO_REPORT_FAILED_CAUSE)


def ledger_cluster_runs(ledger: dict[str, Any]) -> dict[str, Any]:
    """A copy of the ledger's per-cluster stamps; empty in a ledger written before batching."""
    stamps = ledger.get(CLUSTER_RUNS_KEY)
    return dict(stamps) if isinstance(stamps, dict) else {}


def forget_unlisted_clusters(cluster_runs: dict[str, Any], project: str, triples: list[str]) -> None:
    """Drop the stamps of `project`'s clusters that its cluster list no longer names."""
    prefix = project + CLUSTER_KEY_SEPARATOR
    listed = set(triples)
    for stale in [t for t in cluster_runs if t.startswith(prefix) and t not in listed]:
        del cluster_runs[stale]


def prune_stale_cluster_runs(
    cluster_runs: dict[str, Any],
    now: datetime,
    *,
    active_clusters: set[str] | None = None,
    active_projects: set[str] | None = None,
) -> None:
    """Drop `cluster_runs` stamps for out-of-scope clusters that are unparseable
    or older than `CLUSTER_RUNS_RETENTION_MULTIPLIER * refresh_days()`."""
    cutoff = now - timedelta(days=CLUSTER_RUNS_RETENTION_MULTIPLIER * refresh_days())
    kept_clusters = active_clusters or set()
    kept_prefixes = tuple(p + CLUSTER_KEY_SEPARATOR for p in (active_projects or ()))
    for cluster in [
        c
        for c, raw in cluster_runs.items()
        if c not in kept_clusters
        and not c.startswith(kept_prefixes)
        and ((stamped := parse_iso(raw)) is None or stamped < cutoff)
    ]:
        del cluster_runs[cluster]


def sweep_fleet(
    ledger: dict[str, Any],
    now: datetime,
    deadline: float,
    cluster_runs: dict[str, Any] | None = None,
    project_runs: dict[str, Any] | None = None,
    target_reads: dict[str, TargetRead] | None = None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, str], set[str], set[str]]:
    """Run `leeway report` across configured clusters or projects.

    Each target is read in batches (`sweep_in_batches`) and has at most one
    scan-error entry. Projects go least recently swept first; one whose turn
    starts with a full call's time is stamped then, so it rotates behind the
    others whatever its turn produces. `scanned_projects` holds the projects
    whose cluster list was read. `cluster_runs`, `project_runs` and
    `target_reads` (the targets at least one call was started for, or whose
    list was empty, with what their calls returned), when given, are updated
    in place.
    """
    cluster_runs = ledger_cluster_runs(ledger) if cluster_runs is None else cluster_runs
    project_runs = dict(ledger.get(PROJECT_RUNS_KEY) or {}) if project_runs is None else project_runs
    target_reads = {} if target_reads is None else target_reads
    scope = declared_scope()
    excluded = excluded_clusters(scope)
    clusters = [c for c in explicit_clusters() if c not in excluded]
    scan_errors: dict[str, str] = {}
    error_kinds: dict[str, str] = {}
    reports: list[dict[str, Any]] = []
    scanned_projects: set[str] = set()
    requested_clusters: set[str] = set(clusters)
    # Calls started across the sweep, and those that held every cluster of
    # their target.
    calls = whole_calls = 0
    # The kinds of every listing and call that failed, for the no-report line.
    failure_kinds: set[str] = set()

    if clusters:
        label = EXPLICIT_TARGET_LABEL if len(clusters) > CLUSTERS_PER_BATCH else CLUSTER_SEPARATOR.join(clusters)
        swept = sweep_in_batches(label, clusters, deadline, cluster_runs, now, full_names=True)
        if not swept.reports and swept.first_error is not None:
            # No call read anything: fail the tick. One call that held every
            # cluster keeps its cause, as before batching; otherwise the cause
            # depends on which batch went first, so the detail names none.
            if swept.calls > 1 or not swept.every_cluster_called:
                raise NoReportReturned(swept.call_failure_kinds)
            raise swept.first_error
        reports.extend(swept.reports)
        target_reads[EXPLICIT_TARGET_LABEL] = TargetRead(set(clusters), swept.clean, swept.failed, swept.unattributed_failure)
        if swept.detail is not None and swept.kind is not None:
            scan_errors[EXPLICIT_TARGET_LABEL] = swept.detail
            error_kinds[EXPLICIT_TARGET_LABEL] = swept.kind
        prune_stale_cluster_runs(cluster_runs, now, active_clusters=requested_clusters)
        return (
            merge_reports(reports, now),
            project_runs,
            scan_errors,
            error_kinds,
            scanned_projects,
            requested_clusters,
        )

    # Under spec.mode: next the resolved scope names the projects and each
    # member project's clusters (#5621); the management and explicit projects
    # are listed live, and a member nothing listed is recorded unread.
    # Outside it the profiles' triples sweep their projects, as before.
    entries: dict[str, fleet_scope_targets.ProjectClusters] = {}
    if fleet_scope_targets.resolved_scope_file():
        cluster_scope = fleet_scope_targets.list_scope_clusters(gitops_workspace.agent_home())
        entries = cluster_scope.by_project()
        excluded |= {CLUSTER_KEY_SEPARATOR.join(ref) for ref in cluster_scope.excluded_clusters}
        known_triples_by_proj = {
            proj: [CLUSTER_KEY_SEPARATOR.join(t) for t in entry.clusters or ()] for proj, entry in entries.items()
        }
        explicit = {p.strip() for p in os.environ.get(PROJECTS_ENV, "").split(CSV_SEPARATOR) if p.strip()}
        # LEEWAY_WATCH_PROJECTS narrows the sweep, but never past the row an
        # unusable resolved scope leaves for the members it could not name:
        # that row is a scan error, so nothing a member holds is retired.
        names = [
            proj for proj in entries
            if not explicit or proj in explicit or proj == fleet_scope_targets.UNRESOLVED_SCOPE_ROW
        ]
        target_projects = order_by_least_recent(names, project_runs)
    else:
        known_triples_by_proj = roster_clusters_by_project()
        target_projects = order_by_least_recent(projects(scope), project_runs)
    for proj in target_projects:
        entry = entries.get(proj)
        if entry is not None and entry.status == fleet_scope_targets.STATUS_UNREAD:
            scan_errors[proj] = UNREAD_PROJECT_DETAIL.format(target=proj, reason=entry.reason)
            error_kinds[proj] = ERROR_KIND_SCAN_FAILED
            failure_kinds.add(ERROR_KIND_SCAN_FAILED)
            continue
        remaining = int(deadline - time.monotonic())
        if remaining < MIN_PROJECT_RUN_SECONDS:
            scan_errors[proj] = BUDGET_EXHAUSTED_DETAIL.format(target=proj)
            error_kinds[proj] = ERROR_KIND_BUDGET_EXHAUSTED
            continue
        # A turn that starts with a full call's time rotates the project behind
        # the others, whatever it produces; one the budget reached late is
        # stamped only if every cluster got a call.
        if remaining >= PROJECT_TIMEOUT_SECONDS:
            project_runs[proj] = iso(now)
        triples = [t for t in (known_triples_by_proj.get(proj) or []) if t not in excluded]
        try:
            if not triples and (entry is None or entry.status == fleet_scope_targets.STATUS_LIST_LIVE):
                triples = [t for t in project_cluster_triples(proj) if t not in excluded]
        except SandboxTimedOut:
            scan_errors[proj] = LIST_CLUSTERS_TIMED_OUT_DETAIL.format(
                project=proj, seconds=PROJECT_LOOKUP_TIMEOUT_SECONDS
            )
            error_kinds[proj] = ERROR_KIND_TIMEOUT
            failure_kinds.add(ERROR_KIND_TIMEOUT)
            continue
        except Exception as exc:  # noqa: BLE001
            scan_errors[proj] = SCAN_FAILED_DETAIL.format(target=proj, error=f"{type(exc).__name__}: {exc}")
            error_kinds[proj] = ERROR_KIND_SCAN_FAILED
            failure_kinds.add(ERROR_KIND_SCAN_FAILED)
            continue
        forget_unlisted_clusters(cluster_runs, proj, triples)
        scanned_projects.add(proj)
        if not triples:
            # A project with no clusters is a clean, empty read.
            target_reads[proj] = TargetRead()
            project_runs[proj] = iso(now)
            continue
        requested_clusters.update(triples)
        swept = sweep_in_batches(proj, triples, deadline, cluster_runs, now)
        calls += swept.calls
        failure_kinds |= swept.call_failure_kinds
        whole_calls += int(swept.calls == 1 and swept.every_cluster_called)
        reports.extend(swept.reports)
        if swept.calls:
            target_reads[proj] = TargetRead(set(triples), swept.clean, swept.failed, swept.unattributed_failure)
        if swept.detail is not None and swept.kind is not None:
            scan_errors[proj] = swept.detail
            error_kinds[proj] = swept.kind
        if swept.every_cluster_called:
            project_runs[proj] = iso(now)

    failures = {k: v for k, v in scan_errors.items() if error_kinds.get(k) != ERROR_KIND_BUDGET_EXHAUSTED}
    if not reports and failures:
        # No call returned: fail the tick. A run of one target whose cluster
        # list failed, or whose one call held every cluster, keeps that
        # target's entry in the log, as before batching. Any
        # other names no target and no count, since the rotation changes
        # which targets fail, how far each got and why, and the line must
        # repeat word for word while the condition lasts; it names only the
        # kinds of failure.
        if len(scan_errors) == 1 and calls == whole_calls <= 1:
            detail = format_name_list([f"{k}: {v}" for k, v in sorted(failures.items())])
            if failure_kinds == {ERROR_KIND_TIMEOUT}:
                raise SandboxTimedOut(detail)
            raise RuntimeError(detail)
        raise NoReportReturned(failure_kinds)

    if target_reads:
        prune_stale_cluster_runs(
            cluster_runs,
            now,
            active_clusters=requested_clusters,
            active_projects=set(target_projects),
        )

    return merge_reports(reports, now), project_runs, scan_errors, error_kinds, scanned_projects, requested_clusters


# --- script mode: delegated sweep --------------------------------------------

# A cluster as the targets file lists it: (project, location, cluster).
Cluster = tuple[str, str, str]

# What this script run's tick did, for run_as_script's save: whether a round's
# ends came back, the exception the tick's failure path caught, and the
# cluster count when the outage counter tripped this run.
_round_reached = False
_tick_failure: Exception | None = None
_outage_clusters: int | None = None
# Whether this tick is a script run on an empty run record, which starts the
# cutover lap (set only by run_as_script, for its tick alone), and the
# clusters this run read clean for the first time in the lap, whose new
# findings post as already open (report_message).
_cutover_start = False
_cutover_clusters: frozenset[str] = frozenset()


class LedgerCursorStore:
    """delegate_client's CursorStore over a key in the ledger dict: the
    rotation record is saved with the ledger by the tick's own save (or the
    failed tick's save_stamps), and not at all on a dry run."""

    def __init__(self, ledger: dict[str, Any]) -> None:
        self.ledger = ledger

    def load(self) -> dict:
        raw = self.ledger.get(DELEGATE_CURSOR_KEY)
        return raw if isinstance(raw, dict) else {}

    def save(self, state: dict) -> bool:
        self.ledger[DELEGATE_CURSOR_KEY] = state
        return True


@dataclass
class DelegatedListing:
    """A script run's clusters, from the gateway's sweep window."""

    clusters: list[Cluster] = field(default_factory=list)
    # Projects in scope that no listing names: each is a scan error.
    unlisted: list[str] = field(default_factory=list)
    # Whether the window is less than the whole list (clusters outside
    # today's window, a lower-bound count, more unlisted projects than the
    # page names, or an entry this parent can't read): then no cluster is
    # retired by its absence.
    cut: bool = False
    # Whether the count is only a lower bound, and the count itself (None
    # when the part gives none).
    unknown: bool = False
    count: int | None = None


class ChildPartCut(ValueError):
    """A child's stdout the worker cut at its cap: never a part."""


def _delegate_targets_part(targets: object) -> dict[str, Any]:
    """The targets file's delegateTargets part, or {} when it carries none."""
    part = targets.get(DELEGATE_TARGETS_PART) if isinstance(targets, dict) else None
    return part if isinstance(part, dict) else {}


def script_children_advertised(targets: object) -> bool:
    """Whether the targets advertise script children and list the child
    profile with the child script. The client refuses a script entry
    otherwise; asking first keeps that refusal one failure, not one per
    cluster."""
    part = _delegate_targets_part(targets)
    if part.get(TARGETS_SCRIPT_CHILDREN_FIELD) is not True:
        return False
    for entry in part.get(TARGETS_LIST_FIELD) or []:
        if (
            isinstance(entry, dict)
            and entry.get(TARGETS_NAME_FIELD) == CHILD_PROFILE
            and CHILD_SCRIPT in (entry.get(TARGETS_SCRIPTS_FIELD) or [])
        ):
            return True
    return False


def round_width(targets: object) -> int:
    """How many children one round may ask for: the gateway's advertised
    widthMax, at most the batch cap (a larger one is read as the cap, not
    dropped, so a writer raising its ceiling costs this parent nothing), else
    its default."""
    width = _delegate_targets_part(targets).get(TARGETS_WIDTH_FIELD)
    if isinstance(width, int) and not isinstance(width, bool) and width > 0:
        return min(width, DELEGATE_BATCH_MAX)
    return DEFAULT_ROUND_WIDTH


def round_count(targets: object) -> int:
    """How many rounds this tick may ask for: the gateway's advertised
    roundsMax, at most the ceiling (a larger one is read as the ceiling), else
    one. The gateway leaves the field out when it is one."""
    rounds = _delegate_targets_part(targets).get(TARGETS_ROUNDS_FIELD)
    if isinstance(rounds, int) and not isinstance(rounds, bool) and rounds > 0:
        return min(rounds, DELEGATE_ROUNDS_CEILING)
    return DEFAULT_ROUNDS


def script_bound_seconds(started_at: float) -> float:
    """The round gate's bound for a tick that started at `started_at` (unix
    seconds): the tick's own budget, held to the worker's kill. The worker
    passes that as KA_SCRIPT_DEADLINE, unix seconds floored (#11251), and
    without it the gate could plan a round past the kill. A missing or
    malformed value leaves the budget; one already past gives no time."""
    raw = os.environ.get(SCRIPT_DEADLINE_ENV, "")
    try:
        end = int(raw)
    except ValueError:
        return float(TICK_BUDGET_SECONDS)
    return float(max(0.0, min(TICK_BUDGET_SECONDS, end - started_at)))


def delegated_listing(targets: object) -> DelegatedListing:
    """The sweep window's clusters and the page's unlisted projects. The
    gateway applied the scope's exclusions before cutting the window. No sweep
    part is DelegateUnavailable, never a sweep of nothing."""
    part = targets.get(SWEEP_PART) if isinstance(targets, dict) else None
    if not isinstance(part, dict) or not isinstance(part.get(SWEEP_CLUSTERS_FIELD), list):
        raise DelegateUnavailable(f"the gateway sends no {SWEEP_PART} part, so this run has no clusters to sweep")
    page = targets.get(PAGE_PART)
    listing = DelegatedListing()
    if not isinstance(page, dict):
        # No page (the gateway attaches it separately and drops it when it
        # can't be built): nothing names the unlisted projects, so the window
        # vouches for nothing missing from it.
        page = {}
        listing.cut = True
    clusters: set[Cluster] = set()
    for entry in part[SWEEP_CLUSTERS_FIELD]:
        values = [entry.get(k) if isinstance(entry, dict) else None for k in CHILD_TARGET_PARAMS]
        if all(isinstance(v, str) and v and CLUSTER_KEY_SEPARATOR not in v for v in values):
            clusters.add((values[0], values[1], values[2]))
        else:
            # An entry this parent can't key leaves a hole in the window, so
            # the window vouches for nothing missing from it.
            listing.cut = True
    listing.clusters = sorted(clusters)
    unlisted = page.get(PAGE_UNLISTED_FIELD)
    listing.unlisted = sorted({p for p in unlisted if isinstance(p, str) and p}) if isinstance(unlisted, list) else []
    not_listed = part.get(SWEEP_NOT_LISTED_FIELD)
    not_listed = not_listed if isinstance(not_listed, int) and not isinstance(not_listed, bool) else 0
    count = part.get(SWEEP_COUNT_FIELD)
    listing.count = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
    listing.unknown = part.get(SWEEP_UNKNOWN_FIELD) is True
    # More unlisted projects than the page names: the unnamed ones can't be
    # held by name, so the window vouches for nothing.
    unlisted_count = page.get(PAGE_UNLISTED_COUNT_FIELD)
    unlisted_count = unlisted_count if isinstance(unlisted_count, int) and not isinstance(unlisted_count, bool) else 0
    listing.cut = (
        listing.cut
        or part.get(SWEEP_TRUNCATED_FIELD) is True
        or listing.unknown
        or not_listed > 0
        or unlisted_count > len(listing.unlisted)
    )
    return listing


def child_task(cluster: Cluster) -> dict[str, Any]:
    """One cluster's read as a delegate entry: a script child, no text, its
    target in parameters (the gateway checks the script against the child
    profile's spec.scripts and the target against the run's scope)."""
    return {
        "addressee": CHILD_PROFILE,
        "script": CHILD_SCRIPT,
        "parameters": dict(zip(CHILD_TARGET_PARAMS, cluster)),
    }


def part_from_child(cluster: str, text: object) -> dict[str, Any]:
    """A child's printed part, read as data, as its cluster's report row.

    The row's cluster and source are this parent's, never the child's: the
    part names no cluster, so one child can neither add nor clear another
    cluster's rows, and its findings are keyed to `cluster` when normalized.
    Raises ChildPartCut for stdout the worker cut, and ValueError for text
    that is not a part of this version: either way the cluster failed, never
    read clean.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("no part")
    if text.rstrip().endswith(SCRIPT_TRUNCATED_MARKER) or (
        text.endswith(CHILD_RESULT_CUT_MARK)
        and len(text.encode()) >= CHILD_RESULT_TEXT_CAP - CHILD_RESULT_CUT_MARGIN_BYTES
    ):
        raise ChildPartCut("the child's output was cut")
    data = json.loads(text)
    version = data.get(CHILD_PART_VERSION_KEY) if isinstance(data, dict) else None
    if type(version) is not int or version != CHILD_PART_VERSION:
        raise ValueError("not a leeway-cluster part of this version")
    status = data.get(STATUS_FIELD)
    row: dict[str, Any] = {CLUSTER_FIELD: cluster, SOURCE_FIELD: GKE_SOURCE_PREFIX + cluster, STATUS_FIELD: status}
    if status == STATUS_ERROR:
        error = data.get(ERROR_FIELD)
        row[ERROR_FIELD] = short_cause(error if isinstance(error, str) and error.strip() else DEFAULT_CLUSTER_SCAN_FAILED)
        return row
    if status != STATUS_OK:
        raise ValueError("a part's status is neither ok nor error")
    # An ok part must carry both lists, every finding an object: a part this
    # parent can't read in full is not a clean read.
    for list_field in FINDING_LIST_FIELDS:
        found = data.get(list_field)
        if not isinstance(found, list) or not all(isinstance(f, dict) for f in found):
            raise ValueError(f"{list_field} is not a list of findings")
        row[list_field] = found
    return row


def part_to_child_text(report: dict[str, Any], cluster: str, refused: str | None = None) -> str:
    """What a leeway-cluster child prints for its one cluster: the row its
    `leeway report` returned for `cluster` (matched as `batch_rows` matches,
    an error row over an ok one), as a compact versioned part for
    `part_from_child`. Only the status, a short error, and the findings go
    in; thresholds and filtering stay with the parent. A report with no row
    for the cluster is an error part, so it is never read clean."""
    part: dict[str, Any] = {CHILD_PART_VERSION_KEY: CHILD_PART_VERSION, STATUS_FIELD: STATUS_ERROR, ERROR_FIELD: CHILD_NO_ROW_ERROR}
    if refused is not None:
        # A kubectl read the shim saw refused (kubectl_refusals): leeway may
        # have dropped it and still returned an ok row, so the row is not read.
        part[ERROR_FIELD] = refused
        return json.dumps(part, separators=COMPACT_JSON_SEPARATORS, sort_keys=True)
    rows = report.get(CLUSTERS_FIELD) if isinstance(report, dict) else None
    ok_row: dict[str, Any] | None = None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        matched = batch_rows({CLUSTERS_FIELD: [row]}, [cluster])
        if cluster in matched.errors:
            part[ERROR_FIELD] = matched.errors[cluster]
            break
        if cluster in matched.ok and ok_row is None:
            ok_row = row
    else:
        if ok_row is not None:
            part = {CHILD_PART_VERSION_KEY: CHILD_PART_VERSION, STATUS_FIELD: STATUS_OK}
            for list_field in FINDING_LIST_FIELDS:
                found = ok_row.get(list_field)
                part[list_field] = [f for f in found if isinstance(f, dict)] if isinstance(found, list) else []
    text = json.dumps(part, separators=COMPACT_JSON_SEPARATORS, sort_keys=True)
    if len(text.encode()) > CHILD_PART_MAX_BYTES:
        # Said, not cut: a cut part fails the cluster without saying why.
        # Findings are never shortened to fit, so the parent never reads a
        # partial cluster as whole.
        text = json.dumps(
            {CHILD_PART_VERSION_KEY: CHILD_PART_VERSION, STATUS_FIELD: STATUS_ERROR, ERROR_FIELD: CHILD_PART_TOO_LARGE_ERROR},
            separators=COMPACT_JSON_SEPARATORS,
            sort_keys=True,
        )
    return text


# The shim's source; the fields other than {python_path} are repr()s. The
# child's own Python by absolute path, isolated (-I: one shebang argument,
# which implies -E and -s), so nothing on PATH or in the environment picks the
# interpreter or its imports.
KUBECTL_SHIM_SOURCE = """#!{python_path} -I
import os, re, subprocess, sys
REAL = {kubectl}
RECORD = {record}
REFUSED = {refused}
MARKER = {marker}
FORBIDDEN = {forbidden}
NO_CONTEXT = {no_context}
FLAG = {flag}
SAFE = re.compile(r"^[A-Za-z0-9._:-]{{1,512}}$")
args = sys.argv[1:]
context = NO_CONTEXT
for i, arg in enumerate(args):
    if arg == "--":
        break
    if arg == FLAG and i + 1 < len(args):
        context = args[i + 1]
        break
    if arg.startswith(FLAG + "="):
        context = arg[len(FLAG) + 1:]
        break
if not SAFE.match(context):
    context = NO_CONTEXT
proc = subprocess.Popen([REAL] + args, stderr=subprocess.PIPE)
tail = b""
seen = False
while True:
    chunk = os.read(proc.stderr.fileno(), 65536)
    if not chunk:
        break
    os.write(2, chunk)
    window = tail + chunk
    seen = seen or MARKER in window
    tail = window[-(len(MARKER) - 1):]
code = proc.wait()
note = code if code in REFUSED else (FORBIDDEN if code != 0 and seen else None)
if note is not None:
    try:
        with open(RECORD, "a", encoding="utf-8") as fh:
            fh.write("%d %s\\n" % (note, context))
    except OSError:
        # A refusal that can't be noted must not read clean: no record is
        # an unreadable record, which errors every cluster.
        try:
            os.unlink(RECORD)
        except OSError:
            pass
sys.exit(code if code >= 0 else 128 - code)
"""


class KubectlShimUnavailable(RuntimeError):
    """The child has no kubectl to observe, or would observe itself."""


@dataclass(frozen=True)
class KubectlObserver:
    """The PATH leeway runs with, and the record its shim appends to."""

    path: str
    record: Path


def install_kubectl_observer(home: Path, path: str | None) -> KubectlObserver:
    """Write the kubectl shim under `home` and return the PATH that puts it
    first, with an empty refusal record. `path` is the PATH the child runs
    with: its kubectl, resolved here before the shim is added, is the one the
    shim runs. Raises KubectlShimUnavailable when that PATH has no kubectl or
    resolves to the shim itself, so the child errors every cluster rather
    than reading any clean unobserved."""
    shim_dir = home / KUBECTL_SHIM_DIR
    shim = shim_dir / KUBECTL_EXECUTABLE
    real = shutil.which(KUBECTL_EXECUTABLE, path=path or "")
    if real is None:
        raise KubectlShimUnavailable(KUBECTL_SHIM_UNAVAILABLE_ERROR.format(why="none on PATH"))
    real_resolved = os.path.realpath(real)
    if real_resolved == os.path.realpath(shim) or Path(real_resolved).parent == Path(os.path.realpath(shim_dir)):
        raise KubectlShimUnavailable(KUBECTL_SHIM_UNAVAILABLE_ERROR.format(why="PATH resolves to the shim"))
    shim_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = shim_dir / KUBECTL_SHIM_RECORD
    record.write_bytes(b"")
    shim.write_text(
        KUBECTL_SHIM_SOURCE.format(
            python_path=sys.executable,
            kubectl=repr(real),
            record=repr(str(record)),
            refused=repr(KUBECTL_REFUSED_CODES),
            marker=repr(KUBECTL_FORBIDDEN_MARKER),
            forbidden=repr(KUBECTL_FORBIDDEN_CODE),
            no_context=repr(KUBECTL_NO_CONTEXT),
            flag=repr(KUBECTL_CONTEXT_FLAG),
        ),
        encoding=UTF8,
    )
    shim.chmod(0o700)
    return KubectlObserver(path=os.pathsep.join([str(shim_dir), path] if path else [str(shim_dir)]), record=record)


def kubectl_refusals(record: Path, clusters: list[str]) -> dict[str, str]:
    """Each of `clusters` (`<project>/<location>/<cluster>`) that the shim saw
    refused, with its error. A refusal of a context that is none of
    `clusters`, or of a call with no context, errors all of them; so does a
    record that is missing, too large, or has a line that isn't a note."""
    contexts: dict[str, str] = {}
    for triple in clusters:
        parts = triple.split(CLUSTER_KEY_SEPARATOR)
        if len(parts) == TRIPLE_PART_COUNT:
            project, location, cluster = parts
            contexts[GKE_CONTEXT_FORMAT.format(project=project, location=location, cluster=cluster)] = triple
    everyone = dict.fromkeys(clusters, KUBECTL_RECORD_UNREADABLE_ERROR)
    try:
        with record.open("rb") as fh:
            data = fh.read(KUBECTL_RECORD_MAX_BYTES + 1)
    except OSError:
        return everyone
    if len(data) > KUBECTL_RECORD_MAX_BYTES:
        return everyone
    try:
        lines = data.decode(UTF8).splitlines()
    except UnicodeDecodeError:
        return everyone
    refused: dict[str, str] = {}
    for line in lines:
        match = KUBECTL_RECORD_LINE.match(line)
        if match is None:
            return everyone
        error = KUBECTL_REFUSED_ERROR.format(code=match.group(1))
        triple = contexts.get(match.group(2))
        if triple is None:
            return dict.fromkeys(clusters, error)
        refused.setdefault(triple, error)
    return refused


def advance_cutover(ledger: dict[str, Any], listed: list[str], clean: set[str], reach: int, now: datetime) -> None:
    """Keep the cutover lap in `ledger`, and set `_cutover_clusters` to the
    clusters this run read clean for the first time in it.

    The lap starts on a stream with no good run yet (`_cutover_start`), with its run cap
    fixed then: ceil(listed / reach) + CUTOVER_SLACK_RUNS, one turn of the
    cursor and some slack. A run that read nothing clean neither counts nor
    labels. The lap ends, and its entry is dropped, when every cluster listed
    this run has had its first clean read, when it has counted cap_runs runs,
    or CUTOVER_MAX_DAYS after it started (checked first, so a run past it
    labels nothing). After it, a cluster never read in it is posted as usual:
    when unsure, its findings post as new."""
    global _cutover_clusters
    _cutover_clusters = frozenset()
    lap = ledger.get(CUTOVER_KEY)
    if lap is None and _cutover_start:
        lap = {
            CUTOVER_STARTED_KEY: iso(now),
            CUTOVER_RUNS_KEY: 0,
            CUTOVER_CAP_RUNS_KEY: -(-len(listed) // max(1, reach)) + CUTOVER_SLACK_RUNS,
            CUTOVER_FIRST_READ_KEY: [],
        }
    if not isinstance(lap, dict):
        ledger.pop(CUTOVER_KEY, None)
        return
    started = parse_iso(lap.get(CUTOVER_STARTED_KEY))
    runs = lap.get(CUTOVER_RUNS_KEY)
    cap = lap.get(CUTOVER_CAP_RUNS_KEY)
    first_read = lap.get(CUTOVER_FIRST_READ_KEY)
    if (
        started is None
        or now - started >= timedelta(days=CUTOVER_MAX_DAYS)
        or not isinstance(runs, int)
        or not isinstance(cap, int)
        or not isinstance(first_read, list)
    ):
        # Over, or an entry this run can't read: normal rules from here.
        ledger.pop(CUTOVER_KEY, None)
        return
    seen = {str(c) for c in first_read}
    if clean:
        new = frozenset(clean - seen)
        _cutover_clusters = new
        seen |= new
        runs += 1
    if (listed and set(listed) <= seen) or runs >= cap:
        ledger.pop(CUTOVER_KEY, None)
        return
    ledger[CUTOVER_KEY] = {**lap, CUTOVER_RUNS_KEY: runs, CUTOVER_FIRST_READ_KEY: sorted(seen)}


def count_outage(ledger: dict[str, Any], listed: list[Cluster], read_clean: bool, checks_from: float) -> None:
    """Keep the fleet-wide-outage counter in `ledger`: reset by any clean
    read, and tripped once, setting `_outage_clusters`, when every listed
    cluster's cursor stamp is at or after its start: a full lap with no
    clean read, as a broken credential path gives, said once rather than as
    one failure a cluster. An error row is not a clean read."""
    global _outage_clusters
    if read_clean:
        ledger[OUTAGE_KEY] = {OUTAGE_SINCE_KEY: time.time(), OUTAGE_ANNOUNCED_KEY: False}
        return
    held = ledger.get(OUTAGE_KEY)
    held = held if isinstance(held, dict) else {}
    since = held.get(OUTAGE_SINCE_KEY)
    if isinstance(since, bool) or not isinstance(since, (int, float)) or not math.isfinite(since):
        # No counter yet: this run's checks are its first.
        since = checks_from
    announced = held.get(OUTAGE_ANNOUNCED_KEY) is True
    cursor = ledger.get(DELEGATE_CURSOR_KEY)
    checked = cursor.get(CURSOR_STAMP_MAPS[0]) if isinstance(cursor, dict) else None
    checked = checked if isinstance(checked, dict) else {}

    def after(key: str) -> bool:
        stamp = checked.get(key)
        return isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp >= since

    if listed and not announced and all(after(CLUSTER_KEY_SEPARATOR.join(c)) for c in listed):
        _outage_clusters = len(listed)
        announced = True
    ledger[OUTAGE_KEY] = {OUTAGE_SINCE_KEY: since, OUTAGE_ANNOUNCED_KEY: announced}


def delegated_sweep(
    ledger: dict[str, Any],
    now: datetime,
    deadline: float,
    cluster_runs: dict[str, Any] | None = None,
    project_runs: dict[str, Any] | None = None,
    target_reads: dict[str, TargetRead] | None = None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, str], set[str], set[str]]:
    """Script mode's sweep_fleet: each cluster's `leeway report` from a script
    child, returned in sweep_fleet's shape so the tick's ledger, filter and
    post are the roster's own.

    The clusters are the gateway's sweep window, least recently checked first
    by delegate_client's cursor (kept in the ledger); each round asks for at
    most round_width of them while the RoundGate says one fits the tick's
    budget. A target is a project, as on the roster's run.

    How nothing unread retires (can_retire_finding): a cluster read clean
    retires its absent findings by the normal per-cluster rule (it is in
    `ok_clusters`), whatever the window. Every listed cluster is in
    `requested_clusters`, so one whose child failed (any end but completed,
    no result, two results, cut, unreadable or another version) or that was
    never asked keeps its findings, being neither ok nor an error row; a
    failed child also counts in its project's failed and opens its episode.
    An unlisted project is a scan_failed entry, and its clusters in the
    window don't vouch its list complete.

    Absence (a cluster gone from its project's list) retires findings, and
    forgets or prunes stamps, only when the window is the whole list. A
    partial window (clusters outside today's window, a lower-bound count, or
    more unlisted projects than the page names) leaves `scanned_projects`
    empty and adds one not-reached entry, so neither "its project's list was
    read" nor "the whole sweep was clean" can retire a finding on a cluster
    outside the window; being not reached, it posts nothing. Its episodes
    keep their remembered clusters as listed, and a project with an open
    episode and no cluster in the window is a not-reached entry, so the
    episode neither closes nor drops.
    """
    global _round_reached
    cluster_runs = ledger_cluster_runs(ledger) if cluster_runs is None else cluster_runs
    project_runs = dict(ledger.get(PROJECT_RUNS_KEY) or {}) if project_runs is None else project_runs
    target_reads = {} if target_reads is None else target_reads
    try:
        # Imported here: it is in the worker image only, and the roster's run never imports it.
        import delegate_client

        targets = delegate_client.targets()
    except Exception as exc:  # No socket or no targets file: the tick's failure.
        raise DelegateUnavailable(f"{type(exc).__name__}: {exc}") from exc
    listing = delegated_listing(targets)
    if not script_children_advertised(targets):
        raise DelegateUnavailable(f"the gateway does not advertise {CHILD_SCRIPT} children on {CHILD_PROFILE}")

    store = LedgerCursorStore(ledger)
    started = deadline - TICK_BUDGET_SECONDS
    gate = delegate_client.RoundGate(script_bound_seconds(time.time() - (time.monotonic() - started)), started=started)
    # A window that rotates (fewer clusters than the count) passes the count
    # as sweep_plan's total, so a cluster's stamp outlives its days outside
    # the window.
    total = listing.count if listing.count is not None and listing.count > len(listing.clusters) else None
    plan = delegate_client.sweep_plan(listing.clusters, round_count(targets), round_width(targets), store, total=total)
    rows: dict[str, dict[str, Any]] = {}
    causes: dict[str, str] = {}
    ends: list[tuple[Cluster, str]] = []
    asked: set[str] = set()
    for round_clusters in plan:
        if not gate.may_start():
            break
        started = time.monotonic()
        try:
            delegate_client.delegate([child_task(c) for c in round_clusters])
            results = delegate_client.wait()
        except Exception as exc:  # A refused round.
            if asked:
                # A later round refused: what the earlier rounds read stands,
                # and the rest is not reached.
                break
            raise DelegateUnavailable(f"{type(exc).__name__}: {exc}") from exc
        gate.round_done(time.monotonic() - started)
        _round_reached = True
        keys = [CLUSTER_KEY_SEPARATOR.join(c) for c in round_clusters]
        asked.update(keys)
        cluster_runs.update(dict.fromkeys(keys, iso(now)))
        # Results pair with the tasks by entry, the task's 1-based place in
        # the round; every task goes to the same target, so position and
        # target say nothing.
        by_entry: dict[int, list[dict[str, Any]]] = {}
        for result in results if isinstance(results, list) else []:
            entry = result.get("entry") if isinstance(result, dict) else None
            if isinstance(entry, int) and not isinstance(entry, bool) and 1 <= entry <= len(keys):
                by_entry.setdefault(entry, []).append(result)
        for index, (cluster, key) in enumerate(zip(round_clusters, keys), start=1):
            got = by_entry.get(index) or []
            if not got:
                # Stamped as unreported, so it goes behind the others.
                ends.append((cluster, CHILD_UNREPORTED))
                causes[key] = CHILD_NO_RESULT_CAUSE
                continue
            if len(got) > 1:
                # Two ends for one task: neither can be trusted as its read.
                ends.append((cluster, CHILD_FAILED))
                causes[key] = CHILD_DUPLICATE_CAUSE
                continue
            result = got[0]
            state = str(result.get("state") or "")
            if state != CHILD_COMPLETED:
                ends.append((cluster, state))
                causes[key] = CHILD_ENDED_CAUSE.format(state=short_cause(state or DEFAULT_UNKNOWN))
                continue
            try:
                rows[key] = part_from_child(key, result.get("text"))
            except ChildPartCut:
                causes[key] = CHILD_CUT_CAUSE
            except (ValueError, TypeError, RecursionError):
                causes[key] = CHILD_UNREADABLE_CAUSE
            ends.append((cluster, CHILD_COMPLETED if key in rows else CHILD_FAILED))
    checks_from = time.time()
    delegate_client.record_checks(ends, store, stamp=CHILD_STAMPED_ENDS)
    count_outage(ledger, listing.clusters, any(r.get(STATUS_FIELD) == STATUS_OK for r in rows.values()), checks_from)
    advance_cutover(
        ledger,
        [CLUSTER_KEY_SEPARATOR.join(c) for c in listing.clusters],
        {k for k, r in rows.items() if r.get(STATUS_FIELD) == STATUS_OK},
        round_width(targets) * round_count(targets),
        now,
    )
    not_checked = {CLUSTER_KEY_SEPARATOR.join(c) for c in delegate_client.unchecked(listing.clusters, ends)}

    by_project: dict[str, list[str]] = {}
    for cluster in listing.clusters:
        by_project.setdefault(cluster[0], []).append(CLUSTER_KEY_SEPARATOR.join(cluster))
    requested_clusters = {key for keys in by_project.values() for key in keys}
    episodes = stored_episodes(dict(ledger.get(ANNOUNCED_KEY) or {}))
    scan_errors: dict[str, str] = {}
    error_kinds: dict[str, str] = {}
    failure_kinds: set[str] = set()
    for project, keys in sorted(by_project.items()):
        clean = {k for k in keys if rows.get(k, {}).get(STATUS_FIELD) == STATUS_OK}
        row_errors: list[tuple[str | None, str]] = [
            (k, rows[k][ERROR_FIELD]) for k in keys if rows.get(k, {}).get(STATUS_FIELD) == STATUS_ERROR
        ]
        failed = [k for k in keys if k in causes]
        # Not checked and not failed: never asked (past the rounds, or the gate).
        left = [k for k in keys if k in not_checked and k not in causes]
        if any(k in asked for k in keys):
            listed = set(keys)
            if listing.cut:
                listed |= {c for c in episodes.get(project, ()) if c != WHOLE_TARGET_MARKER}
            target_reads[project] = TargetRead(listed, clean, set(failed) | {k for k, _ in row_errors if k})
        if not (failed or row_errors or left):
            continue
        left_part = NOT_DELEGATED_PART.format(count=len(left)) if left else ""
        scan_errors[project] = target_summary(
            len(clean), len(keys), len(failed), [causes[k] for k in failed], row_errors, left_part
        )
        if failed:
            error_kinds[project] = ERROR_KIND_SCAN_FAILED
            failure_kinds.add(ERROR_KIND_SCAN_FAILED)
        else:
            error_kinds[project] = ERROR_KIND_CLUSTER_ERROR if row_errors else ERROR_KIND_BUDGET_EXHAUSTED
    for project in listing.unlisted:
        scan_errors[project] = UNREAD_PROJECT_DETAIL.format(target=project, reason=NOT_LISTED_REASON)
        error_kinds[project] = ERROR_KIND_SCAN_FAILED
        failure_kinds.add(ERROR_KIND_SCAN_FAILED)
    if listing.cut:
        scan_errors[WINDOW_CUT_TARGET] = (
            WINDOW_UNKNOWN_DETAIL
            if listing.unknown or listing.count is None
            else WINDOW_CUT_DETAIL.format(window=len(listing.clusters), count=listing.count)
        )
        error_kinds[WINDOW_CUT_TARGET] = ERROR_KIND_BUDGET_EXHAUSTED
        scanned_projects: set[str] = set()
        # A project whose episode is open and that has no cluster in the
        # window was not read, not dropped from the sweep: its not-reached
        # entry keeps it in announce_failed_targets' present set.
        for project in sorted(set(episodes) - set(by_project) - set(scan_errors)):
            scan_errors[project] = NOT_IN_WINDOW_DETAIL.format(target=project)
            error_kinds[project] = ERROR_KIND_BUDGET_EXHAUSTED
    else:
        # A project the page also names as unlisted has clusters elsewhere, so
        # the window's list of it is not complete.
        scanned_projects = set(by_project) - set(listing.unlisted)
        for project in scanned_projects:
            forget_unlisted_clusters(cluster_runs, project, by_project[project])

    failures = {k for k in scan_errors if error_kinds.get(k) != ERROR_KIND_BUDGET_EXHAUSTED}
    if not rows and failures:
        # No child read anything: fail the tick, as the roster's run does
        # when no call returned a report.
        raise NoReportReturned(failure_kinds)
    if target_reads and not listing.cut:
        prune_stale_cluster_runs(
            cluster_runs,
            now,
            active_clusters=requested_clusters,
            active_projects=set(by_project) | set(listing.unlisted),
        )
    report = merge_reports([{CLUSTERS_FIELD: list(rows.values())}], now)
    return report, project_runs, scan_errors, error_kinds, scanned_projects, requested_clusters


def can_retire_finding(
    key: str,
    prior_entry: dict[str, Any],
    ok_clusters: set[str],
    cluster_errors: dict[str, str],
    scanned_projects: set[str],
    scan_errors: dict[str, str],
    explicit_targets: set[str] | None = None,
) -> bool:
    """Return True when a prior finding's absence is backed by a clean read.

    A cluster read to a result without an error row retires its absent
    findings; a cluster a call was meant to read (`explicit_targets`) and that
    was not keeps them. A cluster its project's cluster list no longer names
    retires them once that list was read (`scanned_projects`).
    """
    cluster = str(prior_entry.get("cluster") or key.split(CLUSTER_KEY_SEPARATOR, 1)[0])
    is_bare_ledger_cluster = CLUSTER_KEY_SEPARATOR not in cluster
    bare_cluster = cluster.rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1]
    error_bare = {c.rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1] for c in cluster_errors}
    if cluster in cluster_errors or (is_bare_ledger_cluster and bare_cluster in error_bare):
        return False
    ok_bare = {c.rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1] for c in ok_clusters}
    if cluster in ok_clusters or (is_bare_ledger_cluster and bare_cluster in ok_bare):
        return True
    targets = explicit_targets or set()
    target_bare = {c.rsplit(CLUSTER_KEY_SEPARATOR, 1)[-1] for c in targets}
    if cluster in targets or (is_bare_ledger_cluster and bare_cluster in target_bare):
        # The cluster was explicitly requested via `--clusters` and omitted from
        # `report.clusters` (neither ok nor error); retain until cleanly read.
        return False
    if targets and not scanned_projects:
        return not scan_errors and not cluster_errors
    # Not a cluster this tick meant to read: retire when its project's cluster
    # list was read without it, or when the entire sweep succeeded with zero
    # scan/cluster errors.
    proj = cluster.split(CLUSTER_KEY_SEPARATOR, 1)[0] if not is_bare_ledger_cluster else ""
    if proj and proj in scanned_projects:
        return True
    if scanned_projects and not scan_errors and not cluster_errors:
        return True
    return False


def stored_episodes(announced: dict[str, Any]) -> dict[str, set[str]]:
    """The open episodes the ledger holds: each target's failed clusters, with
    WHOLE_TARGET_MARKER when it also failed as a whole. A null entry, and an
    older ledger's plain list of targets, open the target as a whole."""
    stored = announced.get(ANNOUNCED_FAILED_TARGETS_KEY)
    if isinstance(stored, dict):
        return {
            str(target): {str(c) for c in clusters} if isinstance(clusters, list) else {WHOLE_TARGET_MARKER}
            for target, clusters in stored.items()
        }
    if isinstance(stored, list):
        return {str(target): {WHOLE_TARGET_MARKER} for target in stored}
    return {}


def announce_failed_targets(
    announced: dict[str, Any],
    failures: dict[str, str],
    target_reads: dict[str, TargetRead],
    present: set[str],
    kinds: dict[str, str] | None = None,
) -> list[str]:
    """The partial-scan line when a target fails that has no open episode, and
    the recovery line when the last open episode closes.

    An episode remembers the clusters that failed, and whether the target
    also failed as a whole (its list could not be read, or an error row
    matched none of its clusters). It closes once each remembered cluster has
    returned an ok row since or left its target's cluster list and, when it
    failed as a whole, a call for the target has started in a run where
    nothing failed for it. A target no longer swept (absent from `present`)
    drops its episode silently.

    An older ledger's signature of error kinds is read once and removed: a
    target failing in that run with a kind the signature holds (`kinds` maps
    each failing target to its kind) opens its episode silently, since main
    announced it; one failing with another kind posts. No line marks the
    signature's removal.
    """
    episodes = stored_episodes(announced)
    legacy = announced.pop(ANNOUNCED_PARTIAL_KEY, None)
    legacy_kinds = {str(kind) for kind in legacy} - LEGACY_NOT_REACHED_KINDS if isinstance(legacy, list) else set()
    adopted = {t for t in failures if t not in episodes and (kinds or {}).get(t) in legacy_kinds}
    lines: list[str] = []
    new = sorted(set(failures) - set(episodes) - adopted)
    if new:
        named = new + sorted(set(failures) - set(new))
        reasons = format_name_list([f"{target}: {failures[target]}" for target in named])
        script_log.append(
            WATCH_LOG_FILE,
            [PARTIAL_LOG.format(prefix=LINE_PREFIX, errors=len(failures), reasons=reasons)],
        )
        display_targets = [
            UNRESOLVED_SCOPE_TARGET_LABEL if target == fleet_scope_targets.UNRESOLVED_SCOPE_ROW else target
            for target in named
        ]
        lines.append(PARTIAL_LINE.format(targets=format_name_list(display_targets)))
    still_open: dict[str, set[str]] = {}
    closed = False
    for target in sorted(set(episodes) | set(failures)):
        if target not in failures and target not in present:
            continue
        read = target_reads.get(target)
        remembered = set(episodes.get(target) or ())
        if read is not None:
            unlisted = {c for c in remembered if c != WHOLE_TARGET_MARKER and c not in read.listed}
            remembered -= read.clean | unlisted
        if target in failures:
            if read is None or read.unattributed_failure:
                remembered.add(WHOLE_TARGET_MARKER)
            if read is not None:
                remembered |= read.failed
            still_open[target] = remembered or {WHOLE_TARGET_MARKER}
            continue
        if read is not None:
            # A call started and nothing failed: the target is whole again.
            remembered.discard(WHOLE_TARGET_MARKER)
        if remembered:
            still_open[target] = remembered
        else:
            closed = True
    if closed and not still_open:
        lines.append(PARTIAL_CLEARED_LINE)
    if still_open:
        announced[ANNOUNCED_FAILED_TARGETS_KEY] = {
            target: None if clusters == {WHOLE_TARGET_MARKER} else sorted(clusters)
            for target, clusters in still_open.items()
        }
    else:
        announced.pop(ANNOUNCED_FAILED_TARGETS_KEY, None)
    return lines


def save_stamps(
    home: Path,
    ledger: dict[str, Any],
    project_runs: dict[str, Any],
    cluster_runs: dict[str, Any],
    cursor_at_load: object = None,
) -> None:
    """Keep a failed tick's sweep-order stamps, so the target that failed it
    does not go first again; nothing else in the ledger changes. In script
    mode the delegate cursor, which the sweep set in `ledger`, is a stamp too
    (`cursor_at_load` is what it held when the ledger was read)."""
    if (
        project_runs == (ledger.get(PROJECT_RUNS_KEY) or {})
        and cluster_runs == ledger_cluster_runs(ledger)
        and ledger.get(DELEGATE_CURSOR_KEY) == cursor_at_load
    ):
        return
    try:
        save_ledger(home, {**ledger, PROJECT_RUNS_KEY: project_runs, CLUSTER_RUNS_KEY: cluster_runs})
    except WriteFailed:
        pass


def tick(*, dry_run: bool = False, now: datetime | None = None) -> int:
    global _tick_failure
    moment = now or now_utc()
    home = watch_home()
    days = refresh_days()
    deadline = time.monotonic() + TICK_BUDGET_SECONDS

    ledger: dict[str, Any] | None = None
    cluster_runs: dict[str, Any] = {}
    project_runs: dict[str, Any] = {}
    target_reads: dict[str, TargetRead] = {}
    # The cursor as read: the store replaces it rather than editing it, so a
    # failed tick can tell whether the sweep moved it.
    cursor_at_load: object = None
    try:
        ledger = load_ledger(home)
        cursor_at_load = ledger.get(DELEGATE_CURSOR_KEY)
        cluster_runs = ledger_cluster_runs(ledger)
        project_runs = dict(ledger.get(PROJECT_RUNS_KEY) or {})
        # A script task reads its clusters through delegated children; the
        # roster's job reads them itself. Both return the same shape.
        sweep = delegated_sweep if script_mode() else sweep_fleet
        report, project_runs, scan_errors, error_kinds, scanned_projects, requested_clusters = sweep(
            ledger, moment, deadline, cluster_runs, project_runs, target_reads
        )
    except Exception as exc:  # noqa: BLE001
        _tick_failure = exc
        if ledger is not None and not dry_run:
            save_stamps(home, ledger, project_runs, cluster_runs, cursor_at_load)
        for line in record_tick_failure(home, exc, dry_run=dry_run):
            print(line)
        return 0

    raw_findings, ok_clusters, cluster_errors = extract_findings(report)
    report = filter_report_findings(report)
    active_findings, _, _ = extract_findings(report)
    # A target only the budget kept from being read in full is not a failure:
    # it posts nothing and holds no episode open. It still holds back the
    # report refresh and the topic retry below (`scan_errors`), since the
    # sweep did not read the whole fleet. Error rows are folded into their
    # target's entry.
    not_reached = {k: v for k, v in scan_errors.items() if error_kinds.get(k) == ERROR_KIND_BUDGET_EXHAUSTED}
    all_errors = {k: v for k, v in scan_errors.items() if k not in not_reached}
    report[COVERAGE_FIELD] = {
        COVERAGE_CLUSTERS_SWEPT_FIELD: len(requested_clusters),
        COVERAGE_CLUSTERS_READ_FIELD: len(ok_clusters),
        COVERAGE_NOT_REACHED_FIELD: dict(sorted(not_reached.items())),
        COVERAGE_SCAN_ERRORS_FIELD: dict(sorted(all_errors.items())),
    }

    prior_findings: dict[str, Any] = dict(ledger.get(FINDINGS_KEY) or {})
    next_findings: dict[str, Any] = {}
    due_reasons: dict[str, str] = {}
    retired_labels: list[str] = []

    # 1. Evaluate active findings against the ledger.
    for key, item in sorted(active_findings.items()):
        prior = prior_findings.get(key) if isinstance(prior_findings.get(key), dict) else None
        reason = finding_trigger_reason(item, prior, moment, days)
        if reason is not None:
            due_reasons[key] = reason
        first_seen = str(prior.get(FIRST_SEEN_KEY)) if prior and prior.get(FIRST_SEEN_KEY) else iso(moment)
        last_report_at = (
            iso(moment)
            if reason is not None
            else (str(prior.get(LAST_REPORT_KEY)) if prior and prior.get(LAST_REPORT_KEY) else iso(moment))
        )
        # Preserve the last reported severity and suspected_cause baseline on quiet
        # de-escalation ticks so a warning <-> critical oscillation does not re-page
        # inside the 7-day suppression window.
        baseline_severity = (
            item["severity"]
            if reason is not None or not prior
            else str(prior.get("severity") or item["severity"])
        )
        baseline_cause = (
            item["suspected_cause"]
            if reason is not None or not prior
            else str(prior.get("suspected_cause") or item["suspected_cause"])
        )
        entry: dict[str, Any] = {
            "cluster": item["cluster"],
            "kind": item["kind"],
            "namespace": item["namespace"],
            "subject_kind": item["subject_kind"],
            "subject_name": item["subject_name"],
            "topology_key": item["topology_key"],
            "tier": item["tier"],
            "severity": baseline_severity,
            "suspected_cause": baseline_cause,
            "observed_skew": item["observed_skew"],
            "max_domain_share": item["max_domain_share"],
            FIRST_SEEN_KEY: first_seen,
            LAST_REPORT_KEY: last_report_at,
        }
        if item.get(EXCESS_OVER_FLOOR_KEY) is not None:
            entry[EXCESS_OVER_FLOOR_KEY] = item[EXCESS_OVER_FLOOR_KEY]
        next_findings[key] = entry

    # 2. Check prior findings not seen in active_findings: retain silently if
    #    still emitted by leeway and suppressed only by active thresholds (unless
    #    an above-floor skew genuinely rebalanced down to the pigeonhole floor),
    #    retire if absent/rebalanced on a cleanly scanned cluster, or retain if
    #    the cluster/project scan failed.
    for key, prior in sorted(prior_findings.items()):
        if key in active_findings or not isinstance(prior, dict):
            continue
        raw_item = raw_findings.get(key)
        if raw_item is not None:
            raw_excess = raw_item.get(EXCESS_OVER_FLOOR_KEY)
            at_default_floor = (
                raw_item.get(SUSPECTED_CAUSE_FIELD) == DEFAULT_UNKNOWN
                and raw_excess is not None
                and raw_excess < MIN_EXCESS_OVER_FLOOR_DEFAULT
            )
            prior_cause = str(prior.get(SUSPECTED_CAUSE_FIELD) or DEFAULT_UNKNOWN)
            prior_excess = _int(prior.get(EXCESS_OVER_FLOOR_KEY), None)
            was_above_floor = prior_cause != DEFAULT_UNKNOWN or (
                prior_excess >= MIN_EXCESS_OVER_FLOOR_DEFAULT
                if prior_excess is not None
                else _int(prior.get(OBSERVED_SKEW_FIELD), 0) > raw_item[OBSERVED_SKEW_FIELD]
            )
            if not (at_default_floor and was_above_floor):
                next_findings[key] = prior
                continue
        if can_retire_finding(
            key, prior, ok_clusters, cluster_errors, scanned_projects, scan_errors, requested_clusters
        ):
            retired_labels.append(short_finding_label(prior))
        else:
            next_findings[key] = prior

    if dry_run:
        if due_reasons:
            due_items = [active_findings[k] for k in sorted(due_reasons)]
            next_date = (moment + timedelta(days=days)).strftime(DATE_FORMAT)
            print(
                DRY_RUN_PREFIX
                + report_message(due_items, [due_reasons[k] for k in sorted(due_reasons)], next_date)
            )
        if retired_labels:
            print(DRY_RUN_PREFIX + resolved_message(retired_labels))
        if not retired_labels and not due_reasons:
            print(DRY_RUN_NOTHING_DUE.format(count=len(active_findings)))
        return 0

    lines: list[str] = []
    announced = dict(ledger.get(ANNOUNCED_KEY) or {})
    lines.extend(
        announce_failed_targets(
            announced,
            all_errors,
            target_reads,
            set(scan_errors) | set(target_reads),
            error_kinds,
        )
    )

    current_thresholds: list[int | float] = [
        min_severity_rank(),
        min_drift(),
        min_max_domain_share(),
        min_excess_over_floor(),
    ]
    thresholds_overridden = current_thresholds != [
        SEVERITY_RANKS[MIN_SEVERITY_DEFAULT],
        MIN_DRIFT_DEFAULT,
        MIN_MAX_DOMAIN_SHARE_DEFAULT,
        MIN_EXCESS_OVER_FLOOR_DEFAULT,
    ]
    override_stale = (
        ANNOUNCED_OVERRIDE_THRESHOLDS_KEY in announced
        and announced.get(ANNOUNCED_OVERRIDE_THRESHOLDS_KEY) != current_thresholds
    )

    # The answer leads the post: what is due, then what cleared, then any
    # status lines about the scan itself.
    retired_line: str | None = None
    report_line: str | None = None
    try:
        if retired_labels:
            retired_line = resolved_message(retired_labels)
        if due_reasons:
            announced.pop(ANNOUNCED_DEFERRED_REFRESH_KEY, None)
            if thresholds_overridden:
                announced[ANNOUNCED_OVERRIDE_THRESHOLDS_KEY] = current_thresholds
            else:
                announced.pop(ANNOUNCED_OVERRIDE_THRESHOLDS_KEY, None)
            markdown = render_markdown_report(
                report, active_findings, due_reasons, all_errors, moment, days, not_reached=not_reached
            )
            md_path = write_report_files(home, report, markdown, moment)
            due_items = [active_findings[k] for k in sorted(due_reasons)]
            next_date = (moment + timedelta(days=days)).strftime(DATE_FORMAT)
            report_line = report_message(due_items, [due_reasons[k] for k in sorted(due_reasons)], next_date)
            _, err_detail = publish_blackboard_topic(
                topic_summary(report_line), md_path.with_suffix(REPORT_JSON_SUFFIX)
            )
            record_topic_publish_result(err_detail, announced)
        elif retired_labels and scan_errors:
            # A finding retired on a readable cluster during a partial scan (a
            # failure, or clusters not reached) makes `latest.json` stale; defer
            # refreshing and re-publishing until the whole fleet reads cleanly.
            announced[ANNOUNCED_DEFERRED_REFRESH_KEY] = REASON_ALL_RESOLVED
        elif (retired_labels or ANNOUNCED_DEFERRED_REFRESH_KEY in announced or override_stale) and not scan_errors:
            announced.pop(ANNOUNCED_DEFERRED_REFRESH_KEY, None)
            if thresholds_overridden:
                announced[ANNOUNCED_OVERRIDE_THRESHOLDS_KEY] = current_thresholds
            else:
                announced.pop(ANNOUNCED_OVERRIDE_THRESHOLDS_KEY, None)
            markdown = render_markdown_report(
                report, active_findings, due_reasons, all_errors, moment, days, not_reached=not_reached
            )
            md_path = write_report_files(home, report, markdown, moment)
            summary_line = (
                topic_summary(retired_line) if retired_line else A2A_RETRY_SUMMARY.format(prefix=LINE_PREFIX)
            )
            _, err_detail = publish_blackboard_topic(summary_line, md_path.with_suffix(REPORT_JSON_SUFFIX))
            record_topic_publish_result(err_detail, announced)
        elif ANNOUNCED_TOPIC_PUBLISH_KEY in announced and not scan_errors:
            latest_json = home / REPORTS_DIR_NAME / LATEST_JSON_LINK_NAME
            if latest_json.is_file():
                _, err_detail = publish_blackboard_topic(
                    A2A_RETRY_SUMMARY.format(prefix=LINE_PREFIX), latest_json
                )
                record_topic_publish_result(err_detail, announced)
            else:
                del announced[ANNOUNCED_TOPIC_PUBLISH_KEY]

        updated_ledger: dict[str, Any] = {
            LEDGER_SCHEMA_KEY: LEDGER_SCHEMA_VERSION,
            LAST_TICK_KEY: iso(moment),
            FINDINGS_KEY: next_findings,
            PROJECT_RUNS_KEY: project_runs,
        }
        if cluster_runs:
            updated_ledger[CLUSTER_RUNS_KEY] = cluster_runs
        if script_mode():
            for kept in (DELEGATE_CURSOR_KEY, OUTAGE_KEY, CUTOVER_KEY):
                if isinstance(ledger.get(kept), dict):
                    updated_ledger[kept] = ledger[kept]
        if scan_errors:
            updated_ledger[SCAN_ERRORS_KEY] = scan_errors
        if announced:
            updated_ledger[ANNOUNCED_KEY] = announced
        save_ledger(home, updated_ledger)
        messages = [message for message in (report_line, retired_line) if message]
        status_lines = clear_tick_failure(home, dry_run=dry_run) + lines
        if messages:
            status_lines = [plain_status_line(line) for line in status_lines]
        elif len(status_lines) > 1:
            status_lines = [status_lines[0], *(plain_status_line(line) for line in status_lines[1:])]
        lines = messages + status_lines
    except WriteFailed as exc:
        for line in record_tick_failure(home, exc, dry_run=dry_run):
            print(line)
        return 0

    for line in lines:
        print(line)
    return 0


def script_mode() -> bool:
    """Whether this run is a profile's script task rather than the roster's job."""
    return bool((os.environ.get(SCRIPT_MODE_ENV) or "").strip())


def dry_run_param() -> bool:
    """Whether a script task was asked to change nothing (KA_PARAM_DRY_RUN)."""
    return script_mode() and (os.environ.get(DRY_RUN_PARAM_ENV) or "").strip().lower() not in DRY_RUN_PARAM_FALSE


# --- script mode: run state ---------------------------------------------------


def unpack_state(state: object) -> tuple[dict[str, Any] | None, str]:
    """The ledger and the last failure's plain reason a run record's state
    holds; (None, "") for none. ValueError for a state that is not this
    script's, so it is kept as it was rather than started over."""
    if state is None:
        return None, ""
    if not isinstance(state, dict):
        raise ValueError("the run record's state is not an object")
    ledger = state.get(STATE_LEDGER_KEY)
    if ledger is not None and (
        not isinstance(ledger, dict) or (FINDINGS_KEY in ledger and not isinstance(ledger.get(FINDINGS_KEY), dict))
    ):
        raise ValueError("the run record's ledger is not this job's ledger")
    reason = state.get(STATE_LAST_FAILURE_KEY)
    if reason is not None and not isinstance(reason, str):
        raise ValueError("the run record's last failure is not text")
    return ledger, reason or ""


def _newest(stamps: dict[str, Any], limit: int) -> tuple[dict[str, Any], int]:
    """The `limit` newest of `stamps` (ISO strings or numbers, each map one
    kind), and how many were dropped; an unsortable stamp goes first."""
    if len(stamps) <= limit:
        return stamps, 0

    def key(item: tuple[str, Any]) -> tuple[int, str, str]:
        value = item[1]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return 1, f"{float(value):024.6f}", item[0]
        return (1, value, item[0]) if isinstance(value, str) else (0, "", item[0])

    kept = dict(sorted(stamps.items(), key=key, reverse=True)[:limit])
    return kept, len(stamps) - limit


def _finding_rank(item: tuple[str, Any]) -> tuple[int, str, str]:
    """Which open findings a full record keeps: most severe, then most
    recently posted, then by key."""
    key, entry = item
    entry = entry if isinstance(entry, dict) else {}
    return (
        SEVERITY_RANKS.get(str(entry.get(SEVERITY_FIELD) or ""), 0),
        str(entry.get(LAST_REPORT_KEY) or ""),
        key,
    )


def state_size(state: dict[str, Any]) -> int:
    """The state's bytes as helper_state encodes the record holding it."""
    return len(json.dumps(state, sort_keys=True, separators=COMPACT_JSON_SEPARATORS).encode())


def bound_state(ledger: dict[str, Any], last_failure: str) -> tuple[dict[str, Any], list[str]]:
    """The run state to save, held to the ledger's own bounds and then to
    STATE_BUDGET_BYTES, never left to the store to refuse; and the line
    saying what was dropped to fit, if anything was.

    Stamps for clusters no longer listed are already gone by the whole-list
    rule (delegated_sweep); these caps are for a fleet past them. An episode
    cut to its first EPISODE_CLUSTERS_MAX clusters is marked as failed as a
    whole, so it can't close on the clusters it no longer names."""
    ledger = dict(ledger)
    dropped = {"findings": 0, "episodes": 0, "stamps": 0, "scan_errors": 0}
    findings = ledger.get(FINDINGS_KEY)
    findings = findings if isinstance(findings, dict) else {}
    if len(findings) > FINDINGS_MAX:
        dropped["findings"] = len(findings) - FINDINGS_MAX
        findings = dict(sorted(findings.items(), key=_finding_rank, reverse=True)[:FINDINGS_MAX])
    ledger[FINDINGS_KEY] = findings
    announced = ledger.get(ANNOUNCED_KEY)
    if isinstance(announced, dict) and isinstance(announced.get(ANNOUNCED_FAILED_TARGETS_KEY), dict):
        announced = dict(announced)
        targets = announced[ANNOUNCED_FAILED_TARGETS_KEY]
        kept_targets = sorted(targets)[:EPISODES_MAX]
        dropped["episodes"] = len(targets) - len(kept_targets)
        episodes: dict[str, Any] = {}
        for target in kept_targets:
            clusters = targets[target]
            if isinstance(clusters, list) and len(clusters) > EPISODE_CLUSTERS_MAX:
                named = sorted(str(c) for c in clusters if c != WHOLE_TARGET_MARKER)[:EPISODE_CLUSTERS_MAX]
                clusters = sorted({*named, WHOLE_TARGET_MARKER})
            episodes[target] = clusters
        announced[ANNOUNCED_FAILED_TARGETS_KEY] = episodes
        ledger[ANNOUNCED_KEY] = announced
    for stamp_key in (CLUSTER_RUNS_KEY, PROJECT_RUNS_KEY):
        if isinstance(ledger.get(stamp_key), dict):
            ledger[stamp_key], gone = _newest(ledger[stamp_key], STAMPS_MAX)
            dropped["stamps"] += gone
    cursor = ledger.get(DELEGATE_CURSOR_KEY)
    if isinstance(cursor, dict):
        cursor = dict(cursor)
        for stamp_map in CURSOR_STAMP_MAPS:
            if isinstance(cursor.get(stamp_map), dict):
                cursor[stamp_map], gone = _newest(cursor[stamp_map], STAMPS_MAX)
                dropped["stamps"] += gone
        ledger[DELEGATE_CURSOR_KEY] = cursor
    lap = ledger.get(CUTOVER_KEY)
    if isinstance(lap, dict) and isinstance(lap.get(CUTOVER_FIRST_READ_KEY), list):
        first_read = lap[CUTOVER_FIRST_READ_KEY]
        if len(first_read) > STAMPS_MAX:
            # A cluster dropped here is labelled again on a re-read only if a
            # finding there is new to the ledger, and the lap still ends by
            # its run or day cap.
            dropped["stamps"] += len(first_read) - STAMPS_MAX
            ledger[CUTOVER_KEY] = {**lap, CUTOVER_FIRST_READ_KEY: sorted(map(str, first_read))[:STAMPS_MAX]}
    scan_errors = ledger.get(SCAN_ERRORS_KEY)
    if isinstance(scan_errors, dict):
        kept_errors = sorted(scan_errors)[:SCAN_ERRORS_MAX]
        dropped["scan_errors"] = len(scan_errors) - len(kept_errors)
        ledger[SCAN_ERRORS_KEY] = {k: clip_text(str(scan_errors[k]), SCAN_ERROR_DETAIL_MAX) for k in kept_errors}
    state = {STATE_LEDGER_KEY: ledger, STATE_LAST_FAILURE_KEY: last_failure or None}
    # The caps hold the state under the budget at the longest names; a ledger
    # that still doesn't fit sheds its lowest-ranked findings until it does.
    while state_size(state) > STATE_BUDGET_BYTES and ledger[FINDINGS_KEY]:
        ranked = sorted(ledger[FINDINGS_KEY].items(), key=_finding_rank, reverse=True)
        keep = min(len(ranked) - 1, int(len(ranked) * (1 - FIT_DROP_SHARE)))
        dropped["findings"] += len(ranked) - keep
        ledger[FINDINGS_KEY] = dict(ranked[:keep])
    parts = [
        part.format(count=dropped[name])
        for name, part in (
            ("findings", TRIMMED_FINDINGS_PART),
            ("episodes", TRIMMED_EPISODES_PART),
            ("stamps", TRIMMED_STAMPS_PART),
            ("scan_errors", TRIMMED_SCAN_ERRORS_PART),
        )
        if dropped[name]
    ]
    return state, [TRIMMED_LINE.format(parts=format_name_list(parts))] if parts else []


def redacted_detail(exc: BaseException) -> str:
    """A failure's detail for the run record, with credential shapes blanked
    (credential_shapes.redact, the scripts' one list). helper_state stores
    the detail as given, so without the redactor none is stored."""
    try:
        # Imported here: only the script-mode failure path needs it.
        import credential_shapes
    except ImportError:
        return ""
    return credential_shapes.redact(failure_detail(exc) if isinstance(exc, Exception) else str(exc))


def tick_failure_line(exc: Exception) -> str:
    """The failed tick's chat line, as record_tick_failure words it."""
    reason = failure_reason(exc)
    return FAILED_TICK_LINE.format(reason=reason, next=next_attempt(needs_admin(reason)))


def emit(text: str, *, quiet: bool) -> int:
    """A script task's result: the run's text, or SILENT_MARKER for none. The
    gateway posts an empty result, and only the exact marker is silent
    (a2a/gateway/scheduled_reports.go). A quiet run (a dry run or a canary)
    posts only the marker; its text goes to stderr as a preview, cut to what
    the worker keeps (STDERR_PREVIEW_MAX_BYTES)."""
    if quiet:
        preview = text.encode()
        if len(preview) > STDERR_PREVIEW_MAX_BYTES:
            room = STDERR_PREVIEW_MAX_BYTES - len(STDERR_PREVIEW_CUT_MARK.encode())
            text = preview[:room].decode(errors="ignore") + STDERR_PREVIEW_CUT_MARK
        sys.stderr.write(text)
        text = ""
    sys.stdout.write(text if text.strip() else SILENT_MARKER + "\n")
    return 0


def save_failed_run(
    helper_state: Any, stream: str, loaded: Any, stage: str, exc: Exception, *, preview: bool, quiet: bool
) -> int:
    """A run that never reached a round: helper_state keeps the loaded state
    unchanged and counts the failure, and the line posts only when the
    failure is new, so a standing one says nothing. A preview saves nothing;
    a quiet run (a canary) saves, and its line goes to stderr."""
    failure = {"stage": stage, "detail": redacted_detail(exc), "error_class": type(exc).__name__}
    if preview:
        return emit(tick_failure_line(exc) + "\n", quiet=True)
    transition = helper_state.classify(loaded, failure)
    text = tick_failure_line(exc) + "\n" if transition.new_failure else ""
    try:
        helper_state.save_failed(stream, loaded, transition.failure)
    except helper_state.RunAlreadySaved:
        # A retried run whose first attempt saved and posted: say nothing more.
        return emit("", quiet=quiet)
    except Exception as save_exc:  # noqa: BLE001 - an unsaved failure still posts its line
        sys.stderr.write(f"{LINE_PREFIX} watch: saving the failed run: {type(save_exc).__name__}\n")
    return emit(text, quiet=quiet)


def run_as_script(hand_dry_run: bool) -> int:
    """A script task's run: load the run record, unpack it into a scratch
    home, tick there, and save what the tick left through helper_state.

    The save follows what the run reached. One whose children's ends came
    back is a good run (save_ok), even if every child failed: the cursor
    moved, and the tick's own failure text posts as on the roster's run.
    One that couldn't start a round (no socket, no sweep part, no children
    advertised, a refused first round), or whose state is not this script's,
    is a failed run (save_failed), keeping the loaded state. One the gate
    or an empty window kept from starting any round failed nothing, and
    saves as a good run. The text is
    posted after the save, so a retried run that gets RunAlreadySaved posts
    nothing: its first attempt posted.

    A canary row (KA_PARAM_DRY_RUN exactly "true", so stream_name gives the
    -canary stream) runs a real tick and saves on its own stream, but posts
    only the marker, its text going to stderr, and reaches no blackboard
    topic and no log outside the scratch home. Any other true
    KA_PARAM_DRY_RUN, like the --dry-run flag, is a preview: a dry tick,
    nothing saved, the text on stderr. It is not a canary, so a save there
    would land on the real stream.

    A record that can't be loaded is not saved over: save_failed would store
    no state, and the next run would start from an empty ledger and post
    every open finding as new.
    """
    global _round_reached, _tick_failure, _outage_clusters, _cutover_start, _cutover_clusters
    # Imported here: it is in the worker image only, and the roster's run never imports it.
    import helper_state

    stream = helper_state.stream_name(STATE_STREAM)
    canary = stream != STATE_STREAM
    preview = hand_dry_run or (dry_run_param() and not canary)
    quiet = preview or canary
    try:
        loaded = helper_state.load(stream)
    except Exception as exc:  # noqa: BLE001 - the store, or a record that is not this script's
        sys.stderr.write(f"{LINE_PREFIX} watch: loading its run record: {type(exc).__name__}\n")
        return emit(tick_failure_line(LedgerUnusable(type(exc).__name__)) + "\n", quiet=quiet)
    try:
        ledger, last_failure = unpack_state(loaded[1].get(RECORD_STATE_KEY) if loaded is not None else None)
    except ValueError as exc:
        return save_failed_run(
            helper_state, stream, loaded, STAGE_STATE, LedgerUnusable(str(exc)), preview=preview, quiet=quiet
        )

    _round_reached, _tick_failure, _outage_clusters = False, None, None
    crashed: Exception | None = None
    said = io.StringIO()
    with tempfile.TemporaryDirectory(prefix=SCRATCH_HOME_PREFIX) as scratch:
        home = Path(scratch)
        if ledger is not None:
            save_ledger(home, ledger)
        if last_failure:
            (home / FAILURE_MARKER_FILE_NAME).write_text(last_failure + "\n", encoding="utf-8")
        overrides: dict[str, str | None] = {WATCH_HOME_ENV: scratch}
        if canary:
            overrides.update(dict.fromkeys(CANARY_UNSET_ENV))
            overrides[AGENT_HOME_ENV] = scratch
        before = {name: os.environ.get(name) for name in overrides}
        try:
            for name, value in overrides.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            # Only a stream with no good run yet starts the cutover lap: no
            # record, or only failed runs' records, which carry no ledger (a
            # failed run saves the state it loaded). A ledger that loads, even
            # an empty one, does not, and a load that failed never reaches here.
            _cutover_start = ledger is None
            _cutover_clusters = frozenset()
            with contextlib.redirect_stdout(said):
                tick(dry_run=preview)
        except Exception as exc:  # noqa: BLE001 - a tick that raised past its own failure path
            crashed = exc
        finally:
            _cutover_start, _cutover_clusters = False, frozenset()
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        if crashed is not None or (_tick_failure is not None and not _round_reached):
            failure = crashed or _tick_failure
            stage = STAGE_DELEGATE if isinstance(failure, DelegateUnavailable) else STAGE_TICK
            return save_failed_run(helper_state, stream, loaded, stage, failure, preview=preview, quiet=quiet)
        try:
            next_ledger = load_ledger(home)
        except LedgerUnusable as exc:
            return save_failed_run(helper_state, stream, loaded, STAGE_TICK, exc, preview=preview, quiet=quiet)
        next_failure = previous_tick_failure(home)

    lines = said.getvalue().splitlines()
    if _outage_clusters:
        lines.append(OUTAGE_LINE.format(count=_outage_clusters))
    if preview:
        return emit("".join(line + "\n" for line in lines), quiet=True)
    transition = helper_state.classify(loaded, None)
    if transition.recovered and RECOVERED_LINE not in lines:
        # The run before failed without a round, so its failure is in the
        # record, not in last-failure.
        lines.insert(0, RECOVERED_LINE)
    state, trimmed = bound_state(next_ledger, next_failure)
    lines.extend(trimmed)
    summary = {SUMMARY_OPEN_FINDINGS_KEY: len(state[STATE_LEDGER_KEY][FINDINGS_KEY])}
    try:
        helper_state.save_ok(stream, state, summary)
    except helper_state.RunAlreadySaved:
        return emit("", quiet=quiet)
    except Exception as exc:  # noqa: BLE001 - as the roster's run, an unsaved run posts only that it couldn't save
        sys.stderr.write(f"{LINE_PREFIX} watch: saving the run: {type(exc).__name__}\n")
        return emit(FAILED_WRITE_LINE.format(reason=FAILED_REASON_WRITE, next=next_attempt(False)) + "\n", quiet=quiet)
    return emit("".join(line + "\n" for line in lines), quiet=quiet)

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the daily fleet topology skew & leeway watch.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the fleet scan and gate without writing reports or modifying the ledger.",
    )
    args = parser.parse_args(argv)
    if not script_mode():
        # The roster's job: what the tick says goes straight out, and a quiet
        # tick says nothing, as before.
        try:
            return tick(dry_run=args.dry_run)
        except Exception as exc:  # noqa: BLE001
            for line in record_tick_failure(watch_home(), exc, dry_run=args.dry_run):
                print(line)
            return 0
    # A script task (#5622): its result is the post, and its state is
    # helper_state's run record (run_as_script).
    return run_as_script(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
