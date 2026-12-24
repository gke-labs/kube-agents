#!/usr/bin/env python3
"""patch_readiness.py — Procedural collector for the Upgrade & Patch
Readiness Audit (`security-patch-orchestrator`).

See docs/designs/fleet-audit-collector-manifest.md for the manifest this
emits and governance/security_patch_orchestrator_sop.md for the checks.

This stream's own collector, like `fleet_drift.py`. Ten of its twelve checks
read only GKE control-plane and node-pool *metadata* through `gcloud
container`, with no kubeconfig at all, and that collection is flatter than
any `kubectl`-based stream's: one `clusters list` call per project already
returns every cluster's full resource, node pools included (the SOP's own
§1, point 2), so eight of those ten read data already in memory -- the one
per-pool `node-pools describe` the SOP's own §3 command lines show is never
actually issued, because `clusters list` already carries every field those
describes would return. Only the version-currency checks (`master-behind`,
`stale-image-type`) need a second call, `get-server-config`, and that one is
cached per distinct `(project, location)` pair, not re-issued per cluster --
the SOP's own §2 instruction. The eleventh, `upgrade-blocked`, reads
PodDisruptionBudgets through the fleet-upgrade-verification reporter, which
fetches a kubeconfig per member. The twelfth, `upgrade-surge-quota-insufficient`,
shares the regional GCE quota helper (`collector_run.fetch_region_quotas`, one
`gcloud compute regions describe --format=json(quotas)` call per distinct
`(project, region)` holding a Standard cluster, plus a best-effort `compute
instance-groups managed list` for live per-zone MIG sizes) to verify surge and
blue-green quota headroom before an upgrade runs; Autopilot clusters declare it
in `checks_not_applicable`, and failed quota reads land in `checks_unevaluated`.
The thirteenth, `upgrade-system-crd-webhook-block`, reads admission webhooks,
Services, EndpointSlices, Namespaces and `capacitybuffers.autoscaling.x-k8s.io`
on every cluster running or targeting GKE 1.35+.
After the sweep, with `--config-connector`, `main` also fetches credentials for each collected cluster
and makes one Config Connector read there (`kcc_health.py`), inside the
collector's time budget, as `kcc_unready` or `kcc_unread` on its entry.

Two GCP surfaces, so two manifest failure shapes:

- A project's `clusters list` failing means none of its clusters are known
  at all. The project gets one `gate-failed` `project/<id>` entry saying so,
  because a project that leaves no trace in the manifest reads exactly like
  one holding no clusters, and the document is then free to publish a
  fleet-wide verdict over clusters nobody enumerated.
- A location's `get-server-config` failing means its clusters are still
  fully collected for every check that does not need a baseline; the
  manifest's `commands` for that cluster simply has no entry for
  `master-behind`/`stale-image-type`, and the SOP tells the agent to write
  a `limitations` note naming those two rather than treating the cluster as
  unreachable. `cross_check_manifest` never objects to a `checks_run` that
  is a subset of a `"collected"` cluster's `commands` — only to one that
  claims more than the manifest backs.

A check absent from `commands` is therefore always a gap. No GKE cluster
shape rules any of the first ten checks out -- Autopilot node pools carry
every field the node-pool checks read -- so for those this collector never
writes `checks_not_applicable`; see the comment above `collect_one_cluster`.

The eleventh (`upgrade-blocked`) and twelfth (`upgrade-system-crd-webhook-block`)
are the two checks here that read in-cluster state and are inapplicable by
construction on clusters outside their scope: `upgrade-blocked` asks how the
upgrade a cluster needs would go, so a cluster with no `master-behind` or
`pool-skew` candidate -- current, or mid-upgrade with the version checks
suppressed -- has no upgrade to schedule and gets a `checks_not_applicable`
entry saying which; so does a behind cluster on no release channel whose only
lag is a pool ahead of its control plane, where no budget can hold the control
plane's move and the reporter row has no target version to grade the skew
ceiling against (the SOP's 3.11 lists both); on any other lag that cluster's
budget half is graded and the check runs. For each cluster that does, the
collector runs the fleet-upgrade-verification skill's reporter once, for that
cluster alone, instead of once per project with `--readiness` -- the grade
already exists there, with its PodDisruptionBudget and skew rules, and is not
re-implemented here -- and joins its `members[]` rows to the behind clusters;
see `collect_upgrade_blocked`. Check 3.13 (`upgrade-system-crd-webhook-block`)
is declared `checks_not_applicable` on clusters running below GKE 1.35 with no
channel target at or above 1.35, and runs on every cluster at or targeting
1.35+; see `collect_system_crd_webhooks`.

Discovery follows `fleet_drift.py`'s: the declared scope the agent passes
(`--scope-projects`) when it does, is in scope; a sandbox whose operator says a
scope is declared refuses a run without it; else every project the credential
can list is in scope, a project whose Kubernetes Engine API is off reads as empty, and
a scope that is short for any reason -- `projects list` failed or filtered,
or `--project` narrowed it on purpose -- is a `gate-failed`
`project/UNENUMERATED_PROJECTS` row rather than a quiet fleet of fewer
projects.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import re
import shlex
import os
import subprocess  # noqa: F401 -- the tests patch subprocess.run through this module's name
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple

MANIFEST_VERSION = 1

# The location a project-level target carries: it has no region of its own.
GLOBAL_LOCATION = "global"

# GKE supports node pools at most this many minors behind the control plane;
# at it the next control-plane upgrade is blocked, past it the pool is unsupported.
SKEW_CEILING_MINORS = 2
# §3.3: a fleet flags once its control planes span this many minors.
FLEET_SPREAD_MIN_MINORS = 2

# A digest of this file, published as `checks_revision`. The manifest contract
# (docs/designs/fleet-audit-collector-manifest.md §2) carries it unread today,
# reserved for the run-over-run comparison that tells a finding that stopped
# reproducing from a check that stopped looking. Long enough that two collector
# sources will not collide, short enough to read in a log line, and the same
# width in every collector: a file that truncated differently would report a
# moved collector on the run that changed it.
REVISION_DIGEST_CHARS = 12
CHECKS_REVISION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[
    :REVISION_DIGEST_CHARS
]

AUDIT_ID = "security-patch-orchestrator"
DEFAULT_TIMEOUT_S = 60
# How many clusters a sweep reads at once is broker_admission.sweep_width(),
# resolved in collect_fleet: what the credential broker admits, less headroom
# for chat (collect.py's comment above its own collect_fleet has the reasoning).
# How much of gcloud's stderr a `gate-failed` entry keeps: enough to carry the
# API's error sentence, short enough not to dominate the manifest.
ERROR_EXCERPT_CHARS = 300
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# How many cluster names the closing summary spells out per check before it
# counts the rest.
SUMMARY_MAX_CLUSTER_NAMES = 5

# The manifest contract's outcomes and the target name for a project whose
# `clusters list` failed.
OUTCOME_COLLECTED = "collected"
OUTCOME_GATE_FAILED = "gate-failed"
OUTCOME_OUT_OF_SCOPE = "out-of-scope"
PROJECT_TARGET_PREFIX = "project/"
# The target standing for the projects discovery never named. Uppercase
# because a GCP project id cannot be, so no real project collides with it.
UNENUMERATED_PROJECTS_TARGET = PROJECT_TARGET_PREFIX + "UNENUMERATED_PROJECTS"
# Where the image and the shell sandbox ship the scripts the collectors share
# (deploy/docker/Dockerfile and deploy/sandbox/Dockerfile copy them to
# /opt/defaults/scripts), then the checkout's own copy for a run from the
# repository.
# The checkout's copy only when there is a checkout: a file three or fewer
# directories below `/` has no parents[3], as collect.py guards the same path.
SHARED_SCRIPT_DIRS = (
    "/opt/defaults/scripts",
    "/opt/data/scripts",
    *([str(Path(__file__).resolve().parents[3] / "scripts")] if len(Path(__file__).resolve().parents) > 3 else []),
    *(
        [str(Path(__file__).resolve().parents[2] / "fleet-upgrade-verification" / "scripts")]
        if len(Path(__file__).resolve().parents) > 2
        else []
    ),
)

# The install's declared scope, handed in by the agent from the platform_control
# `fleet_scope` tool (the collectors run in the shell sandbox and cannot read
# the reconcile's snapshot themselves): the flags, their parsing and the note
# live in fleet_scope_args, shared with every collector. `--scope-projects` is
# the sweep, complete coverage; `--scope-unread` names each declared project
# the install could not read, recorded as a coverage gap. Without them the
# collector enumerates every project the identity can list, which is right on
# a checkout and on an install that declares no scope; on a sandbox whose
# operator says a scope is declared (KUBEAGENTS_SCOPE_DECLARED, forwarded into
# the session) a run without them refuses instead, and so does a --project
# the scope does not list.
for _shared_dir in SHARED_SCRIPT_DIRS:
    if _shared_dir not in sys.path:
        sys.path.append(_shared_dir)
import fleet_scope_args  # noqa: E402
import collector_run  # noqa: E402
import broker_admission  # noqa: E402
# The Config Connector read that `main` adds to the manifest: this stream's
# `manifest` fixes can edit Config Connector declarations, and `finish` says so
# on a fix whose object Config Connector does not apply.
import kcc_health  # noqa: E402
import upgrade_readiness  # noqa: E402
# The scope's cluster set, which tells the merge whether its records are every
# cluster of the run's projects, so it can make the sweep's fleet-wide claims.
import cluster_set  # noqa: E402

# covers_all's reason when the merge was given no set; merge_records' own
# parameter shadows the module's name there.
CLUSTER_SET_REASON_NO_SET = cluster_set.REASON_NO_SET
# The merge's reason when the set names a project the run doesn't (the
# smallest such, `{project}`) and that may hold clusters: covers_all judges
# only the projects it is given, and the run's come from a scope page that
# can be short. A project the set lists complete with no clusters isn't
# one: the gateway lists every in-scope project, but its delegate page (and
# so the run) leaves an empty one out, and it has no rows to judge.
CLUSTER_SET_REASON_PROJECT_NOT_RUN = "the scope's cluster set lists project {project}, which this run doesn't name"

# The scope this collector was handed, set by main from the scope flags.
declared_scope = fleet_scope_args.DeclaredScope()

# `--project` skips discovery, so a scoped run names no other project. Without
# a row saying so the manifest reads as a fleet of one project, and `finish`
# resolves every ledger finding on a cluster the run never looked at.
SCOPED_RUN_NOTE = (
    "scope narrowed to project {project!r} by `--project`: discovery was skipped, so no other "
    "project in this fleet was named or read, and this run cannot speak for their clusters."
)
# gcloud's words for a project whose Kubernetes Engine API is off. Such a
# project cannot hold a GKE cluster, so its failed `clusters list` is an empty
# project rather than a lost one -- otherwise every non-GKE project the
# credential can see is a coverage gap on every run. Permission denied is not
# here on purpose: a project this credential may not list may hold clusters.
# `fleet_drift.py` matches the same three forms for the same reason.
API_DISABLED_MARKERS = ("SERVICE_DISABLED", "accessNotConfigured", "has not been used in project")
# gcloud's words for a `clusters list` some zones did not answer. It exits 0
# with the clusters that did come back, so without this the missing ones read
# as clusters that do not exist.
ZONE_TIMEOUT_MARKER = "did not respond"

# Node images no longer serviced: the pre-containerd runtimes and Windows's
# retired servicing channel. See §3.9's table for the replacement each maps to.
DEPRECATED_IMAGE_TYPES = {"COS": "COS_CONTAINERD", "UBUNTU": "UBUNTU_CONTAINERD", "WINDOWS_SAC": "WINDOWS_LTSC_CONTAINERD"}
BLOCKING_EXCLUSION_SCOPES = {"NO_UPGRADES", "NO_MINOR_OR_NODE_UPGRADES"}
# A scope-less exclusion is a full freeze: `NO_UPGRADES` is the scope enum's zero
# value, and GKE's JSON omits a field at its zero value.
DEFAULT_EXCLUSION_SCOPE = "NO_UPGRADES"
# §3.8's "ends more than 30 days from now": time left, not the freeze's length.
LONG_FREEZE = timedelta(days=30)
# §3.8's escalation: a freeze beside a critical or major version finding.
# The severities the SOP grades in, as `finish` spells them.
CRITICAL, MAJOR, MINOR = "critical", "major", "minor"
VERSION_FINDING_SEVERITIES = {CRITICAL, MAJOR}
# §3.2's staged-rollout allowance: GKE upgrades the control plane first and
# drains pools after, so a pool this many patches behind (or on the same patch
# at an older build) is a rollout in flight rather than skew.
MAX_ROLLOUT_PATCH_LAG = 1
STATUS_RECONCILING = "RECONCILING"
STATUS_PROVISIONING = "PROVISIONING"
# GKE's second spelling of "no release channel".
UNSPECIFIED_CHANNEL = "UNSPECIFIED"
UPGRADE_AVAILABLE_EVENT = "UPGRADE_AVAILABLE_EVENT"
# Opens the excerpt of a `no-notifications` hit on a cluster that already
# publishes to a topic of its own and filters the upgrade event out.
FILTER_EXCLUDES_PREFIX = "pubsub filter excludes"
# What `attach_incumbent_topic` appends to a `no-notifications` excerpt,
# before the topic path.
INCUMBENT_TOPIC_HINT = "; other clusters in this fleet publish upgrade notifications to "
# Joins `<project>/<location>/<name>`, the manifest's name for a cluster.
QUALIFIED_TARGET_SEPARATOR = "/"

# Cloud Recommender `google.container.DiagnosisInsight` corroboration. Read once per
# distinct `(project, location)` across collected clusters with candidates, cached
# for the run, and attached strictly as corroborating evidence on existing readiness
# candidates (never creating new finding types). Permission denials, read failures,
# and disabled-API caveats go into `notes` (non-gap collector notes adopted by
# `finish`), never `limitations` (which turns the run into `partial: true` and blocks
# finding resolution on existing installs without `roles/recommender.viewer`) and
# never `scope.skipped`.
DIAGNOSIS_INSIGHT_TYPE = upgrade_readiness.DIAGNOSIS_INSIGHT_TYPE
DIAGNOSIS_INSIGHT_CATEGORY_WEBHOOK = upgrade_readiness.DIAGNOSIS_INSIGHT_CATEGORY_WEBHOOK
DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API = upgrade_readiness.DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API
DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL = upgrade_readiness.DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL
SKIP_DIAGNOSIS_INSIGHTS_FLAG = "--skip-diagnosis-insights"
CORROBORATION_KEY = "corroboration"
DIAGNOSIS_INSIGHT_NOTES_KEY = "notes"
DIAGNOSIS_INSIGHT_PERMISSION_DENIED_RE = collector_run.PERMISSION_DENIED_RE
_append_entry_text = collector_run.append_entry_text
DIAGNOSIS_INSIGHT_MIN_TIMEOUT_S = 1
DIAGNOSIS_INSIGHT_NODE_POOL_OBJECT_PREFIX = "NodePool/"
DIAGNOSIS_INSIGHT_STATUS_OK = "ok"
DIAGNOSIS_INSIGHT_STATUS_DENIED = "denied"
DIAGNOSIS_INSIGHT_STATUS_DISABLED = "disabled"
DIAGNOSIS_INSIGHT_STATUS_FAILED = "failed"
DIAGNOSIS_INSIGHT_DENIED_NOTE = (
    "Cloud Recommender DiagnosisInsight read skipped for project {project}: "
    "permission denied on recommender.containerDiagnosisInsights.list (grant roles/recommender.viewer)"
)
DIAGNOSIS_INSIGHT_FAILED_NOTE = "Cloud Recommender DiagnosisInsight read failed for project {project}: {why}"
DIAGNOSIS_INSIGHT_DISABLED_NOTE = "Recommender API is disabled in project {project}; DiagnosisInsight corroboration skipped"
DIAGNOSIS_INSIGHT_BUDGET_NOTE = "Cloud Recommender DiagnosisInsight read skipped for project {project}: fleet readiness budget spent"
DIAGNOSIS_INSIGHT_BUDGET_PARTIAL_DETAIL = "fleet readiness budget spent before remaining DiagnosisInsight reads completed"
CORROBORATION_MASTER_CATEGORIES = (
    DIAGNOSIS_INSIGHT_CATEGORY_WEBHOOK,
    DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API,
)
CORROBORATION_POOL_CHECKS = ("pool-skew", "stale-image-type", "no-autoupgrade")
CORROBORATION_FALLBACK_CHECKS = ("no-channel", "blocking-exclusion")

# `\Z`, not `$`: `$` also matches before a final newline, which made
# `1.31.2-gke.100\n` a version to the sweep and no version to a child's record
# (`record_version`), so the merge refused the record.
VERSION_RE = re.compile(r"\A(\d+)\.(\d+)\.(\d+)(?:-gke\.(\d+))?\Z")

# §1.5's skip list, verbatim. A cluster in one of these states is not a
# cluster this audit has an opinion about: mid-flight or broken means its
# version data is meaningless, and an alpha cluster cannot be upgraded and
# expires on its own. The SOP leaves both out of either scope list.
# 3.11 `upgrade-blocked`: the fleet-upgrade-verification reporter grades, per
# member, how the upgrade it needs would go. It lives two
# directories over, in that skill's `scripts/`; `Path(__file__).parents[2]`
# is the `skills/` directory both are installed under, in the image and in
# the repository alike.
UPGRADE_BLOCKED_CHECK = "upgrade-blocked"
READINESS_REPORTER = Path(__file__).resolve().parents[2] / "fleet-upgrade-verification" / "scripts" / "fleet_upgrade_report.py"
# The spec the collector hands the reporter and expects back under the report's
# `narrowed_to`: a report marked otherwise is not the one this invocation wrote.
CLUSTER_SPEC_FORMAT = "{location}/{name}"
REPORT_NARROWED_KEY = "narrowed_to"
# A cluster is "behind" for 3.11 when 3.1 or 3.2 produced a candidate on it:
# those are the two checks whose remedy is the upgrade this check asks about.
# §3.3's spread finding attaches to the laggard after every project is in,
# and names no upgrade of its own.
MASTER_BEHIND_CHECK = "master-behind"
CORROBORATION_TARGET_CHECKS = frozenset(
    {UPGRADE_BLOCKED_CHECK, MASTER_BEHIND_CHECK, *CORROBORATION_POOL_CHECKS, *CORROBORATION_FALLBACK_CHECKS}
)
BEHIND_CHECKS = (MASTER_BEHIND_CHECK, "pool-skew")
# One reporter run per behind cluster (`--cluster`) reads that cluster's
# objects with `kubectl`, which is why none is issued for a current one. The
# whole collector runs inside one foreground terminal call whose ceiling is
# 600 seconds (the SOP's §3 says to give it exactly that), after every
# project's metadata reads, so the runs share a budget and each run's cap
# has to leave room: a cluster whose run overruns it loses 3.11
# (unevaluated, below) rather than the manifest. After the reporter runs,
# `main` fetches credentials and makes one Config Connector read on each
# collected cluster (`kcc_health.py`). Those reads end by
# `kcc_health.RUN_DEADLINE_S` from the start of `main`, which leaves time to
# print the manifest before the terminal call ends.
READINESS_TIMEOUT_S = 240
# The reporter runs sit on `max_workers` threads, so a per-run cap bounds one
# project and not the sum: a fleet with more behind projects than workers
# queues the rest behind the first `max_workers`. This is the budget for all of them
# together, measured from the moment the fleet collection starts, and a
# reporter that would start with less than the floor left is not started.
READINESS_FLEET_BUDGET_S = 420
READINESS_MIN_TIMEOUT_S = 30
NOT_APPLICABLE_NO_TARGET_REASON = "no release channel, so the readiness grade has no target version to grade the control plane's move against, and no budget can hold that move; the version finding stands on its own"
UNEVALUATED_REPORTER_FAILED_FORMAT = "the readiness reporter failed (rc {rc}): {stderr}"
UNEVALUATED_UNREADABLE_FORMAT = "the readiness reporter exited {rc} but left no readable report ({error}); its stderr: {stderr}"
# The siblings' scratch root (audit_report.py, collect.py, report_status.py):
# a fixed path rather than $HERMES_HOME, which a cron worker sets to its
# profile directory and a chat session to /opt/data, so a path under it is
# written in one place and looked for in another. Overridable for the suite.
SCRATCH_DIR_ENV = "FLEET_AUDIT_SCRATCH_DIR"
DEFAULT_SCRATCH_DIR = "/opt/data/scratch"
# In scratch, beside the manifest the SOP redirects stdout into: one report per
# behind cluster, named by project, location and name. A GKE name is unique per
# location, not per project, so two behind twins named alike would otherwise
# share a file, and the first's recorded command would point at a file holding
# the second's row. The reporter keeps one record per target from its previous
# run for rollout tracking; the audit's call gets a state directory of its own,
# per project because projects are collected concurrently, so it neither reads
# nor rewrites the skill's own history.
READINESS_OUTPUT_FORMAT = "upgrade-readiness_{project}_{location}_{cluster}.json"
# Both files this check rewrites in place every run are written beside their
# path and moved onto it. The report: the reporter writes to the per-run file,
# and the collector moves it onto the report path once the row is graded, so a
# reporter that times out, fails or dies before writing leaves last week's
# report where the recorded command and the count forms point, and nothing
# stale is read back because the collector reads only the per-run file it
# handed the reporter. The rotation record (`last-run.json`): a kill or a
# failed write mid-dump leaves last week's record, not an empty or torn file
# that would read next week as a project never served.
PENDING_SUFFIX = ".tmp"
READINESS_STATE_SUBDIR = "upgrade-readiness-state"
READINESS_BLOCKED = "blocked"
READINESS_READY = "ready"
UNEVALUATED_REASON_FORMAT = "the readiness reporter could not grade this cluster ({why})"
# The wrapper for a cluster no reporter run was started for: the version
# checks did not judge it, the fleet budget was spent first, the scratch
# directory or the per-run file could not be prepared, or the phase crashed
# before reaching it. The reporter wrapper would blame a run that never was.
UNEVALUATED_NOT_RUN_FORMAT = "the readiness reporter was not run for this cluster ({why})"
UNEVALUATED_NO_ROW = "no members[] row for it in the reporter's report"
UNEVALUATED_SCRATCH_FORMAT = "the collector could not prepare its scratch directory {path} ({error})"
UNEVALUATED_PENDING_FORMAT = "the collector could not clear the per-run report file {path} left by an earlier run ({error})"
UNEVALUATED_EMPTY_REPORT = "the readiness reporter's listing did not include this cluster (deleted or renamed since the collector listed it, or in a zone that did not answer)"
UNEVALUATED_UNRECOGNISED_BLOCK = "graded blocked for a cause this check does not know"
# The reporter exits 1 when the run had an error -- the cluster's objects it
# could not read, a location whose server config it could not fetch -- and
# still writes the member it did grade. The exit code says nothing about
# whether the row is good; `read_error` and `status` on the row do.
READINESS_EXIT_PARTIAL = 1
NOT_BEHIND_REASON = "no master-behind or pool-skew candidate this run; there is no upgrade whose completion could be blocked"
# A RECONCILING cluster (or one with a RECONCILING/PROVISIONING pool) has an
# upgrade running now; §3 suppresses the version checks on it, so nothing is
# due to be scheduled and the drain this check grades is already under way.
NOT_APPLICABLE_IN_FLIGHT_REASON = "an upgrade is in flight (the cluster or a node pool is RECONCILING), so no further upgrade is due this run; whether the running one completes is the next run's to grade, when it has settled or is still in flight"
UNEVALUATED_VERSION_NOT_JUDGED = "master-behind or pool-skew was not judged on this cluster this run (no baseline, or a version that did not parse), so whether an upgrade is due is unknown"
UNEVALUATED_REPORT_ERROR_FORMAT = "the reporter could not read the cluster: {message}"
UNEVALUATED_BUDGET_SPENT = "the collector's readiness budget ({budget}s across the fleet) was spent before this cluster's reporter run could start"
# The same in a cluster child (`cluster_record`), whose one budget is its own
# deadline (`kcc_health.RUN_DEADLINE_S` from its start), not the sweep's.
UNEVALUATED_CHILD_BUDGET_SPENT = "the cluster child's budget ({budget}s from its start) was spent before this cluster's reporter run could start"
UNEVALUATED_TIMED_OUT = "the readiness reporter ran past its budget ({seconds}s) for this cluster and was stopped"
UNEVALUATED_REPORT_MALFORMED = "the readiness reporter's report was not in the shape this check reads ({error})"
# The crash fallback's reason: a cluster the 3.11 phase never reached has no
# reporter run and no report behind it, so the reason names the phase, not a
# report that does not exist.
UNEVALUATED_PHASE_CRASHED = "the collector's 3.11 phase crashed before reaching this cluster ({error})"
UNEVALUATED_REPORT_NOT_KEPT_FORMAT = "the collector could not move the reporter's report onto {path}, where the recorded command would point ({error})"
UNEVALUATED_REPORT_NOT_NARROWED_FORMAT = "the readiness reporter's report is not marked as narrowed to {spec} (narrowed_to: {found!r}), so its rows are not this cluster's to read"
UNEVALUATED_STATUS_FORMAT = "status {status!r}{note}"
UNEVALUATED_REPORT_MESSAGE_CHARS = 200
# One tail per cause. A budget does not stop the upgrade: a surge upgrade
# respects it for up to an hour per node and then evicts the workload anyway
# (the upgrade-failure catalogue's entry 1), so this arm warns of a held
# drain that ends in a forced eviction, never of an upgrade that does not
# finish. A skew ceiling does stop it: GKE refuses the control-plane move
# before any drain starts, so only that arm says "would not complete".
UPGRADE_BLOCKED_IMPACT_PDB_FORMAT = (
    "{cluster} is {lag} and its upgrade would be held, not stopped: {cause}, so GKE holds each node's drain for up to an hour and then evicts {workloads} anyway."
)
UPGRADE_BLOCKED_PDB_WORKLOADS_FALLBACK = "the workload"
UPGRADE_BLOCKED_IMPACT_SKEW_FORMAT = (
    "{cluster} is {lag} and its upgrade would not complete: {cause}, so GKE will not move the control plane until the pool moves."
)
# Both at once: the ceiling is the governing claim, since GKE refuses the move
# before any drain starts, and the budget is what waits behind it, so the tail
# says both in that order and never "held, not stopped".
UPGRADE_BLOCKED_IMPACT_BOTH_FORMAT = (
    "{cluster} is {lag} and its upgrade would not complete: {cause}, so GKE will not move the control plane until the pool moves, and once it has, holds each node's drain for up to an hour and then evicts {workloads} anyway."
)
# A per-entry readiness rule's block (the reporter's `rule_blocking` rows, each
# stamped with the rule's id and its one-line text): the rule's text is the
# claim, so this arm's tail adds none of its own. Alone or beside budgets it
# governs the sentence, since a rule's block stops the upgrade where a budget
# only holds it; under a skew ceiling the ceiling's tail stands, as it does
# over a budget, and the rule's clause sits in the cause.
UPGRADE_BLOCKED_IMPACT_RULES_FORMAT = "{cluster} is {lag} and its upgrade would not go through cleanly: {cause}."
UPGRADE_BLOCKED_PDB_CAUSE_FORMAT = "PodDisruptionBudget {pdb} ({field}, disruptionsAllowed {allowed}) refuses eviction of {workloads}"
UPGRADE_BLOCKED_SKEW_CAUSE_FORMAT = "node pool(s) {pools} would exceed the version-skew ceiling against the target control plane"
UPGRADE_BLOCKED_RULE_CAUSE_FORMAT = "readiness rule {rule} blocks it: {text}"
# The reporter's rule rows, as fleet_upgrade_report.assess_readiness writes
# them: `readiness.rule_blocking`, one dict per blocker with the registry's
# `rule` id and the rule's `text` stamped by the fold.
READINESS_RULE_BLOCKING_KEY = "rule_blocking"
RULE_ROW_RULE_KEY = "rule"
RULE_ROW_TEXT_KEY = "text"
# What the rule's mechanism holds, as the fold stamps it on the row (`holds`, a list of the
# reporter's readiness_rules.HOLDS_VALUES): the control-plane move, the node-pool move, or
# both. A block counts for a lag only when it holds a move that lag makes due, as a budget
# counts only where a node is drained; a row with no `holds` (a reporter older than the
# stamp) counts on every lag.
RULE_ROW_HOLDS_KEY = "holds"
HOLDS_CLUSTER = "cluster"
HOLDS_NODE_POOL = "node-pool"
HOLDS_BOTH = (HOLDS_CLUSTER, HOLDS_NODE_POOL)
# The reporter's `readiness.unknown` rows: a rule that could not read, each with the rule's id,
# whether it could have blocked (`can_block`) and the fold's `holds`. One from a rule that can
# block, on a move the lag makes due, is the gap a failed budget read is: unevaluated, never
# clean; a block on the row still wins.
READINESS_UNKNOWN_KEY = "unknown"
RULE_ROW_CAN_BLOCK_KEY = "can_block"
RULE_ROW_REASON_KEY = "reason"
# The rules first, so their ids survive the reason clip; then each rule's reason.
UNEVALUATED_RULE_UNKNOWN_FORMAT = "readiness rule(s) {rules} could not grade the move due: {reasons}"
UNEVALUATED_RULE_UNKNOWN_RULES_SEPARATOR = ", "
UNEVALUATED_RULE_UNKNOWN_SEPARATOR = "; "
# Joins the clauses of one cause: every blocking budget, with the skew clause
# before them when both block.
CAUSE_SEPARATOR = "; "
# The ledger clips `impact` at 1500 characters and the evidence excerpt at
# 2000 (audit_report.py's MAX_TEXT_CHARS and MAX_EXCERPT_CHARS, applied in the
# renderer and nowhere earlier), and the arm's tail -- the held drain and the
# forced eviction, or the refused move -- is the last thing in the impact. So
# both texts name a few budgets, pools and workloads and count the rest,
# stepping down a ladder until they fit under caps set below the renderer's,
# with a names-free form as the floor; every count points at the readiness
# report the collector keeps, which lists every one.
IMPACT_MAX_CHARS = 1400
IMPACT_NAMED_LADDER = (3, 1)
EXCERPT_MAX_CHARS = 1950
EXCERPT_NAMED_LADDER = (None, 8, 5, 3, 1)
EXCERPT_FORMAT = "readiness.status={status}: {cause}"
CAUSE_MORE_FORMAT = "and {n} more"
CAUSE_MORE_BUDGETS_FORMAT = "and {n} more drain-blocking PodDisruptionBudget(s); the readiness report at {path} lists every one"
CAUSE_MORE_RULES_FORMAT = "and {n} more readiness rule block(s); the readiness report at {path} lists every one"
CAUSE_RULES_COUNT_FORMAT = "{n} readiness rule block(s), listed in the readiness report at {path}"
CAUSE_COUNTED_FORMAT = "{n} (listed in the readiness report at {path})"
CAUSE_BUDGETS_COUNT_FORMAT = "{n} drain-blocking PodDisruptionBudget(s), listed in the readiness report at {path}, refuse eviction of {workloads}"
CAUSE_WORKLOADS_COUNT_FORMAT = "{n} workload(s)"
UPGRADE_BLOCKED_PDB_CLAUSE_WORKLOADS_FALLBACK = "its workload"
# Behind clusters run least recently reported first, so a budget spent inside
# a wide project lands on a different tail each week instead of the same
# clusters every Monday; the stamps live beside the reporter's per-project
# state, one file a project's runs own. Best effort: a file that cannot be
# read or written costs the ordering, never the check.
READINESS_LAST_RUN_FILE = "last-run.json"
LAST_RUN_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The lag phrase comes from the cluster's own candidate (what put it in
# `behind`), not from the reporter's row: the reporter's gap counts the
# lowest component against its target and reads 0 for a patch lag.
LAG_MINORS_FORMAT = "{n} minor(s) behind"
LAG_UNSUPPORTED = "running a version no channel at its location offers"
LAG_PATCH = "behind its channel default on the same minor"
LAG_POOL_ONLY = "running a node pool behind its control plane"
LAG_POOL_AHEAD = "running a node pool ahead of its control plane, so the control plane is what is due"
# The no-channel spellings the reporter's `NO_CHANNEL_VALUES` and this
# collector's `_release_channel` both read as no channel.
NO_CHANNEL_SPELLINGS = (None, "", UNSPECIFIED_CHANNEL)
LAG_POOL_MAJOR = "running a node pool on a different major version from its control plane"
_POOL_AHEAD_MARK = "ahead of control plane"
_POOL_MAJOR_MARK = "different major"
LAG_MAJOR = "a major version behind its channel default"
LAG_BEHIND = "behind"
_MASTER_MINORS_RE = re.compile(r"\bis (a|\d+) minors? behind\b")
_MASTER_MAJOR_MARK = "is a major behind"

_UNAUDITABLE_STATUSES = {
    "PROVISIONING": "cluster status is PROVISIONING; version data is not yet meaningful",
    "STOPPING": "cluster status is STOPPING; the object is mid-delete",
    "ERROR": "cluster status is ERROR; the object is broken and its reported version is not trustworthy",
}

# 3.12 `upgrade-surge-quota-insufficient`: cross-check each Standard node pool's
# live surge or blue-green quota delta against regional GCE quota headroom using
# the shared `collector_run` regional quota helper.
SURGE_QUOTA_CHECK = "upgrade-surge-quota-insufficient"
SURGE_CAPACITY_RULE_ID = "surge-capacity"
SURGE_QUOTA_FINDING_KEY = "finding"
SURGE_QUOTA_FINDING_KIND = "quota"
# Where a pool whose family's CPU quota went unmeasured is named: the target's
# non-gap `notes`, the field the DiagnosisInsight caveats share.
SURGE_QUOTA_NOTES_KEY = DIAGNOSIS_INSIGHT_NOTES_KEY
IN_FLIGHT_POOL_STATUSES = (STATUS_RECONCILING, STATUS_PROVISIONING)
AUTOPILOT_SURGE_QUOTA_NA_REASON = (
    "Autopilot cluster: Google manages node pools and surge quota capacity, so user node-pool surge quota headroom does not apply."
)
UNEVALUATED_SURGE_QUOTA_NO_REGION = "cluster location is empty, so no regional GCE quota could be read"
UNEVALUATED_SURGE_QUOTA_FAILED_FORMAT = "regional GCE quota read failed for {region} (rc={rc}: {detail})"
SURGE_QUOTA_IMPACT_FORMAT = (
    "Node pool {pool} needs more regional Compute Engine quota than remains ({summary}); "
    "the next {strategy} node-pool upgrade would stall in GCE_QUOTA_EXCEEDED until regional quota "
    "headroom is increased, the pool moves to a family with headroom, or the pool switches to an "
    "in-place upgrade strategy."
)
SURGE_QUOTA_DEFAULT_IMPACT = (
    "Regional Compute Engine quota headroom is smaller than this node pool's surge or blue-green "
    "upgrade requirement; the next node-pool upgrade would stall in GCE_QUOTA_EXCEEDED."
)

# 3.13 `upgrade-system-crd-webhook-block`: on clusters running or targeting GKE
# >= 1.35, verify `capacitybuffers.autoscaling.x-k8s.io` is established and flag
# fail-closed Service-backed admission webhooks intercepting `apiextensions.k8s.io`
# or `autoscaling.x-k8s.io` (`capacitybuffers`) / `*.gke.io` / wildcard `*.x-k8s.io`
# without exempting `kube-system`. The matching predicate lives in
# `fleet-upgrade-verification/scripts/upgrade_readiness.py` and is imported once.
SYSTEM_CRD_WEBHOOK_CHECK = "upgrade-system-crd-webhook-block"
UPGRADE_READINESS_SCRIPTS = Path(__file__).resolve().parents[2] / "fleet-upgrade-verification" / "scripts"
UPGRADE_READINESS_MODULE = "upgrade_readiness"
SYSTEM_CRD_WEBHOOK_KINDS = (
    "validatingwebhookconfigurations",
    "mutatingwebhookconfigurations",
    "services",
    "endpointslices",
    "namespaces",
)
CRD_GET_PREFIX = ("kubectl", "get", "crd")
CRD_GET_OUTPUT_FLAGS = ("-o", "json")
SYSTEM_CRD_SUBSHELL_COMMAND_FORMAT = "( export {var}={kc}; {paged}; {crd} )"
DNS_ENDPOINT_FLAG = "--dns-endpoint"
CRD_NOT_FOUND_MARKERS = ("notfound", "not found", "doesn't have a resource type")
SYSTEM_CRD_WEBHOOK_TIMEOUT_S = 60
SYSTEM_CRD_WEBHOOK_FLEET_BUDGET_S = 480
SYSTEM_CRD_WEBHOOK_MIN_TIMEOUT_S = 20
SYSTEM_CRD_NOT_APPLICABLE_FORMAT = (
    "cluster runs {master}{target_note}, below GKE 1.35 where capacitybuffers.autoscaling.x-k8s.io is introduced"
)
SYSTEM_CRD_NOT_APPLICABLE_TARGET_FORMAT = " (target {target})"
SYSTEM_CRD_UNEVALUATED_VERSION = (
    "currentMasterVersion could not be parsed, so whether GKE 1.35+ system CRD webhook rules apply is unknown"
)
SYSTEM_CRD_UNEVALUATED_BASELINE = (
    "channel baseline was not fetched, so whether this cluster targets GKE 1.35+ is unknown"
)
SYSTEM_CRD_UNEVALUATED_BUDGET = (
    "the collector's system-CRD webhook budget ({budget}s across the fleet) was spent before this cluster could be read"
)
SYSTEM_CRD_UNEVALUATED_CHILD_BUDGET = "the cluster child's budget ({budget}s from its start) was spent before this cluster could be read"
SYSTEM_CRD_UNEVALUATED_CLUSTER_TIMEOUT = (
    "the cluster's system-CRD webhook read exceeded its {timeout}s per-cluster cap"
)
SYSTEM_CRD_UNEVALUATED_CREDS = "could not fetch credentials for {cluster} ({error})"
SYSTEM_CRD_UNEVALUATED_READ = "could not read admission webhooks and backends ({error})"
SYSTEM_CRD_UNEVALUATED_MODULE = "could not import upgrade_readiness ({error})"
SYSTEM_CRD_UNEVALUATED_PHASE_CRASHED = (
    "the collector's 3.13 phase crashed before reaching this cluster ({error})"
)
SYSTEM_CRD_IMPACT_UNREACHABLE = (
    "This fail-closed admission webhook has no reachable backend and intercepts GKE 1.35+ "
    "system CRD writes (apiextensions.k8s.io or capacitybuffers.autoscaling.x-k8s.io), so "
    "matching control-plane writes are refused and Cluster Autoscaler informer initialization "
    "can hang across ComputeClass pools."
)
SYSTEM_CRD_IMPACT_REACHABLE = (
    "This fail-closed admission webhook intercepts GKE 1.35+ system CRD writes "
    "(apiextensions.k8s.io or capacitybuffers.autoscaling.x-k8s.io) without exempting "
    "kube-system; a policy rejection or webhook timeout during a GKE 1.35+ upgrade can "
    "stall Cluster Autoscaler informer initialization."
)
SYSTEM_CRD_IMPACT_REACHABLE_CRD_UNESTABLISHED = (
    "This fail-closed admission webhook intercepts GKE 1.35+ system CRD writes "
    "(apiextensions.k8s.io or capacitybuffers.autoscaling.x-k8s.io) without exempting "
    "kube-system, and capacitybuffers.autoscaling.x-k8s.io is absent or not Established, "
    "which can prevent Cluster Autoscaler from initializing CapacityBuffer informers."
)
SYSTEM_CRD_IMPACT_CRD_UNESTABLISHED = (
    "The GKE 1.35+ system CRD capacitybuffers.autoscaling.x-k8s.io is not Established, "
    "which prevents Cluster Autoscaler from watching CapacityBuffer resources."
)

# Default severity per check, mode-independent. A hit's own "severity" key
# overrides this for the checks whose rule forks on which condition fired
# (master-behind, pool-skew, blocking-exclusion, upgrade-system-crd-webhook-block)
# -- everything else here is one severity always, so the default is the whole rule.
SEVERITY = {
    "master-behind": CRITICAL,  # always overridden per hit
    "pool-skew": CRITICAL,  # always overridden per hit
    "fleet-spread": MINOR,
    "no-channel": MAJOR,
    "no-autoupgrade": MAJOR,
    "no-autorepair": MINOR,
    "no-maintenance-window": MINOR,
    "blocking-exclusion": MINOR,  # overridden to major per hit when it holds back a version finding
    "stale-image-type": MAJOR,
    "no-notifications": MINOR,
    UPGRADE_BLOCKED_CHECK: CRITICAL,
    SURGE_QUOTA_CHECK: MAJOR,
    SYSTEM_CRD_WEBHOOK_CHECK: CRITICAL,  # overridden to major when backend is reachable and CRD is established
}

# `master-behind`'s only severity whose impact is a different claim rather than a
# stronger one: (a) says nothing patches this control plane, (b) and (c) say it is
# behind while still being patched. `IMPACT` is per-check, so the branch that
# earns this one carries it on the hit and `_emit` prefers it.
# `upgrade-blocked`'s two arms make a different claim too: a budget holds
# the node drain until GKE evicts the workload anyway, a skew ceiling has GKE
# refuse the control-plane move.
# `upgrade-system-crd-webhook-block`'s arms distinguish unreachable backend,
# reachable fail-closed interception, and unestablished CRD.
ARM_SPECIFIC_IMPACT_CHECKS = {"master-behind", UPGRADE_BLOCKED_CHECK, SYSTEM_CRD_WEBHOOK_CHECK}
BEHIND_MASTER_IMPACT = "Control plane is behind its release channel's default {default} and carries whatever the intervening builds fixed until it moves; GKE is still patching it."
UNSUPPORTED_MASTER_IMPACT = "Control plane runs a version no channel at this location offers; it is outside the supported window and receives no further patches."

IMPACT = {
    "master-behind": "Control plane is behind its release channel's default and carries whatever the intervening builds fixed until it moves.",
    "pool-skew": "This node pool's version skew against the control plane risks or already blocks the cluster's next control-plane upgrade.",
    "fleet-spread": "API-compatibility testing and rollout playbooks must cover every minor version this fleet spans.",
    "no-channel": "This cluster is on a static version with no release channel; it receives no automatic control-plane security patches.",
    "no-autoupgrade": "This node pool will drift out of the skew window on its own and eventually block the control plane.",
    "no-autorepair": "Unhealthy nodes stay in this pool until an operator notices.",
    "no-maintenance-window": "Automatic upgrades on this cluster can begin at any hour, including business hours.",
    "blocking-exclusion": "A maintenance exclusion is currently suppressing upgrades on this cluster.",
    "stale-image-type": "This node pool's image type is no longer offered at this location and cannot take node-image patches.",
    "no-notifications": "This cluster publishes no GKE upgrade notifications; upgrade-available signals reach no one between audits.",
    UPGRADE_BLOCKED_CHECK: "This cluster is behind, and the upgrade it needs would not go through cleanly: a drain-blocking budget holds each node's drain for up to an hour before GKE evicts the workload anyway, a version-skew ceiling has GKE refuse the control-plane move, or a readiness rule blocks it (a load balancer draining longer than GKE waits per node, a Node whose instance is gone, a cluster held by an operation, a withdrawn target patch).",
    SURGE_QUOTA_CHECK: SURGE_QUOTA_DEFAULT_IMPACT,
    SYSTEM_CRD_WEBHOOK_CHECK: SYSTEM_CRD_IMPACT_UNREACHABLE,
}


def log(msg: str) -> None:
    print(f"[patch_readiness] {msg}", file=sys.stderr, flush=True)


Run = collector_run.Run
TIMEOUT_RC = collector_run.TIMEOUT_RC
Discovery = collector_run.Discovery
KUBECONFIG_VAR = collector_run.KUBECONFIG_VAR
run_and_gate = collector_run.run_and_gate
region_of = collector_run.region_of
region_quotas_argv = collector_run.region_quotas_argv
fetch_region_quotas = collector_run.fetch_region_quotas
index_region_quotas = collector_run.index_region_quotas
parse_mig_sizes = collector_run.parse_mig_sizes
evaluate_pool_surge_quota = collector_run.evaluate_pool_surge_quota
pool_surge_quota_unmeasured = collector_run.pool_surge_quota_unmeasured
surge_quota_unmeasured_note = collector_run.surge_quota_unmeasured_note
format_surge_quota_shortfall = collector_run.format_surge_quota_shortfall
MIG_LIST_ARGV = collector_run.MIG_LIST_ARGV
MIG_LIST_FORMAT = collector_run.MIG_LIST_FORMAT
PROJECT_FLAG = collector_run.PROJECT_FLAG
FORMAT_FLAG = collector_run.FORMAT_FLAG
paged_dump = collector_run.paged_dump
paged_command_text = collector_run.paged_command_text
default_run = functools.partial(collector_run.default_run, timeout=DEFAULT_TIMEOUT_S)


RunFn = Callable[..., Run]


def output_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(argv_str: str, result: Run) -> dict:
    return {
        "command": argv_str,
        "rc": result.rc,
        "duration_s": round(result.duration_s, 2),
        "output_sha256": output_digest(result.stdout),
    }


def _stderr_excerpt(result: Run) -> str:
    return result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"


def discover_fleet(base_project: str | None, *, run: RunFn) -> Discovery:
    """§1.1's project scope: the one `--project` names, else the declared
    scope the SOP passed from the fleet_scope tool (`--scope-projects`), else
    the active project plus every project `gcloud projects list` returns.

    Discovery names projects and lists none of them. It used to list each
    candidate and keep the ones holding a cluster, which listed every project
    serially here and then a second time in the sweep; a project holding no
    clusters contributes no manifest entry either way. Mirrors
    `fleet_drift.discover_fleet`."""
    if base_project:
        override_error = declared_scope.override_error(base_project)
        if override_error:
            return Discovery([], override_error, None)
        return Discovery([base_project], None, SCOPED_RUN_NOTE.format(project=base_project))

    if declared_scope.declared:
        # The declared scope the agent carried from the fleet_scope tool: the
        # sweep as given, nothing listed, the unread rows as the one note. A
        # declared scope with nothing readable is a run that read no project,
        # reported as such rather than widened to the listing.
        if not declared_scope.projects:
            return Discovery([], declared_scope.empty_error(), None)
        log(f"scope: the install's declared scope, {len(declared_scope.projects)} project(s) from the fleet_scope tool")
        return Discovery(list(declared_scope.projects), None, declared_scope.note())

    result = run(["gcloud", "config", "get-value", "project"])
    base = result.stdout.strip() if result.rc == 0 else ""
    projects = [base] if base else []

    _, list_result = run_and_gate(["gcloud", "projects", "list", "--format", "value(projectId)"], run=run)
    if list_result.rc != 0:
        if not projects:
            error = (
                f"project discovery failed: `gcloud config get-value project` rc={result.rc} "
                f"named no project and `gcloud projects list` rc={list_result.rc}: "
                f"{_stderr_excerpt(list_result)}"
            )
            log(f"WARNING: {error}; no project to audit")
            return Discovery([], error)
        partial = (
            f"`gcloud projects list` rc={list_result.rc}: {_stderr_excerpt(list_result)}. "
            f"The scope fell back to the active project {base!r}; how many other projects "
            "the fleet holds is unknown, so this run cannot speak for their clusters."
        )
        log(f"WARNING: {partial}")
        return Discovery(projects, None, partial)

    listed = [p.strip() for p in (list_result.stdout or "").splitlines() if p.strip()]
    for candidate in listed:
        if candidate not in projects:
            projects.append(candidate)
    if base and base not in listed:
        # rc 0 and the active project absent from its own output: the listing
        # is filtered rather than complete, so the scope is short by at least
        # one project nobody can name.
        partial = (
            f"`gcloud projects list` rc=0 did not name the active project {base!r}, so it is "
            f"filtered rather than complete: it returned {len(listed)} project(s) and this run "
            "reads clusters in one it did not return. How many other projects the fleet holds "
            "is unknown, so this run cannot speak for their clusters."
        )
        log(f"WARNING: {partial}")
        return Discovery(projects, None, partial)
    if not projects:
        error = (
            "project discovery named no project: `gcloud config get-value project` is unset "
            "and `gcloud projects list` returned nothing"
        )
        log(f"WARNING: {error}; no project to audit")
        return Discovery([], error)
    return Discovery(projects, None)


def _gate_failed_project(project: str, error: str) -> dict:
    return {
        "name": f"{PROJECT_TARGET_PREFIX}{project}",
        "project": project,
        "location": GLOBAL_LOCATION,
        "outcome": OUTCOME_GATE_FAILED,
        "error": error[:ERROR_EXCERPT_CHARS],
    }


# --------------------------------------------------------------------------- #
# Version arithmetic — §2's rule, verbatim.
# --------------------------------------------------------------------------- #


def parse_version(v: str) -> tuple[int, int, int, int] | None:
    m = VERSION_RE.match(v or "")
    if not m:
        return None
    major, minor, patch, build = m.groups()
    return (int(major), int(minor), int(patch), int(build or 0))


def minor_of(v: str) -> tuple[int, int] | None:
    parsed = parse_version(v)
    return parsed[:2] if parsed else None


def normalize_server_config(raw: dict) -> dict:
    channels = {c.get("channel"): c for c in raw.get("channels") or [] if c.get("channel")}
    return {
        "channels": channels,
        "validMasterVersions": raw.get("validMasterVersions") or [],
        "validImageTypes": {t.upper() for t in raw.get("validImageTypes") or []},
    }


# --------------------------------------------------------------------------- #
# Checks. Each takes the cluster's raw `gcloud container clusters list` item
# (`clusters describe`'s shape is identical) plus, where needed, the cached
# baseline for its location. `object` follows §2: `Cluster/<name>` for a
# cluster-scoped finding, `NodePool/<pool>` for a per-pool one.
# --------------------------------------------------------------------------- #


def _release_channel(cluster: dict) -> str:
    """The cluster's channel, with `UNSPECIFIED` reported as no channel.

    GKE spells "this cluster is on a static version" two ways: the
    `releaseChannel` object absent, and `releaseChannel.channel:
    "UNSPECIFIED"`. `check_no_channel` has always treated them alike; the
    version checks did not, and truthiness let `UNSPECIFIED` into the
    channel branch, where it missed in `baseline["channels"]` and returned
    `None`. That exempted exactly the clusters that most need the check --
    static-version ones, which take no automatic control-plane patches -- and
    it did so silently, with `master-behind` still recorded in the manifest as
    a check that ran and found nothing.
    """
    channel = (cluster.get("releaseChannel") or {}).get("channel") or ""
    return "" if channel == UNSPECIFIED_CHANNEL else channel


def _upgrade_in_progress(cluster: dict) -> bool:
    """§3's universal suppression gate, cluster half: a `RECONCILING` cluster
    is mid-upgrade and its version drift is the upgrade, not a finding."""
    return (cluster.get("status") or "") == STATUS_RECONCILING


def _any_upgrade_in_flight(cluster: dict) -> bool:
    """An upgrade running now: the cluster `RECONCILING` (which suppresses the
    version checks) or a node pool `RECONCILING` (a pool-level upgrade the
    cluster status does not always show). A `PROVISIONING` pool is being
    created, not upgraded, and does not count."""
    pools = cluster.get("nodePools") or []
    return _upgrade_in_progress(cluster) or any((p.get("status") or "") == STATUS_RECONCILING for p in pools if isinstance(p, dict))


def _still_offered(baseline: dict, version: str, channel: str) -> bool:
    """Whether GKE still serves `version` at this location, by any route open
    to this cluster.

    `validVersions` is per channel and it moves the moment a channel promotes
    a new build, so a version's absence from one channel's roster says the
    rollout has passed this cluster by -- not that the version is unsupported.
    Two other rosters in the same `get-server-config` response answer the
    support question directly: `validMasterVersions`, which is the
    channel-independent list of everything the location will still create or
    upgrade a control plane to, and any *other* channel's `validVersions`.
    A hit in either is decisive.

    Measured on 2026-09-06, against the seven `master-behind` criticals that
    day's run published. `1.35.7-gke.1027000` and `1.36.3-gke.1640000` are
    both in `validMasterVersions` at us-east4 and us-east4-c; the second is
    also in REGULAR's and EXTENDED's `validVersions` there, absent only from
    RAPID. Neither is out of support, and GKE proved it in the same window by
    auto-upgrading five of those clusters' control planes unattended.

    Another channel's roster is a route only for a cluster already on a
    channel. A static-version cluster takes versions from
    `validMasterVersions` alone -- reaching a build only a channel lists means
    enrolling in it -- so a version only EXTENDED still carries is, for that
    cluster, offered by nothing.
    """
    if version in (baseline.get("validMasterVersions") or []):
        return True
    if not channel:
        return False
    return any(
        version in (info.get("validVersions") or [])
        for info in (baseline.get("channels") or {}).values()
    )


def master_behind_judged(cluster: dict, baseline: dict | None) -> bool:
    """Whether the baseline carries the roster `check_master_behind` judges against.

    A channel `get-server-config` did not return, or a roster it returned
    empty, is a check that judged nothing, and the manifest must not record it
    as run: a check in `commands` with no candidate reads as clean. So is a
    channel without a parseable `defaultVersion`: branch (a) still runs, but
    (b) and (c) cannot, and a hit on (a) is recorded on its own. And so is a
    cluster off its channel's roster that no other channel lists, when the
    baseline has no `validMasterVersions`: whether anything still offers its
    version is the question every branch rests on, and nothing in the
    baseline answers it. A `currentMasterVersion` that does not parse judges
    nothing against any roster, so it is unjudged whatever the baseline holds.
    """
    if baseline is None or parse_version(cluster.get("currentMasterVersion") or "") is None:
        return False
    channel = _release_channel(cluster)
    if not channel:
        return bool(baseline["validMasterVersions"])
    info = baseline["channels"].get(channel) or {}
    valid = info.get("validVersions") or []
    current = cluster.get("currentMasterVersion") or ""
    if current not in valid and not baseline["validMasterVersions"] and not _still_offered(baseline, current, channel):
        return False
    return bool(valid) and parse_version(info.get("defaultVersion") or "") is not None


def check_master_behind(cluster: dict, baseline: dict | None) -> dict | None:
    if baseline is None:
        return None
    if _upgrade_in_progress(cluster):
        return None
    current = cluster.get("currentMasterVersion") or ""
    current_t = parse_version(current)
    if current_t is None:
        return None
    channel = _release_channel(cluster)
    if channel:
        info = baseline["channels"].get(channel)
        if info is None:
            return None
        valid, default = info.get("validVersions") or [], info.get("defaultVersion")
    else:
        valid, default = baseline["validMasterVersions"], None

    # An empty roster is a baseline that did not carry the field, not a fleet
    # where no version is offered. `current not in valid` is true of every
    # cluster against `[]`, so the branch below would call the whole fleet
    # critical -- "absent from validVersions" on clusters running the version
    # the channel had just promoted. `get-server-config` returning a channel
    # with no `validVersions` is the SOP's own "inspect the raw output before
    # relying on a field" case (§2), and the honest answer to a baseline that
    # says nothing is to say nothing.
    if not valid:
        return None
    # Absent from this channel's roster, and from every other route the
    # location offers: nothing will upgrade this control plane, which is what
    # `critical` claims. Absent from this channel's roster *alone* is the
    # ordinary staggered rollout, and it falls through to the same-minor and
    # behind-default branches below, which grade it honestly. Grading every
    # off-roster version `critical` publishes "receives no further patches"
    # over clusters the same API response shows GKE still patching.
    off_roster = current not in valid
    if off_roster and not _still_offered(baseline, current, channel):
        # "Offered nowhere" is only decidable against `validMasterVersions`.
        # Without it -- the same missing field as the empty roster above --
        # this would grade the staggered rollout `critical` again, and the
        # branches below would claim patches nothing established. Another
        # channel listing the version is positive evidence and still counts.
        # `master_behind_judged` leaves the slug out of `commands` here too.
        if not baseline["validMasterVersions"]:
            return None
        return {"object": f"Cluster/{cluster['name']}", "excerpt": f"currentMasterVersion={current} offered by no channel at this location", "severity": CRITICAL, "impact": UNSUPPORTED_MASTER_IMPACT}
    if not default:
        return None
    default_t = parse_version(default)
    if default_t is None:
        return None
    # Said only where it is true, and it is the difference between a cluster
    # the channel has not reached yet and one it has already moved past. Both
    # still take automatic patches -- `_still_offered` established that -- so
    # neither raises the severity; it is context for the reader deciding
    # whether to wait for the rollout or ask for the upgrade.
    roster = " and no longer on that channel's roster" if off_roster else ""
    if current_t[:2] < default_t[:2]:
        gap = default_t[1] - current_t[1] if current_t[0] == default_t[0] else 0
        behind = "a minor" if gap == 1 else f"{gap} minors" if gap else "a major"
        return {"object": f"Cluster/{cluster['name']}", "excerpt": f"currentMasterVersion={current} is {behind} behind channel default {default}{roster}", "severity": MAJOR, "impact": BEHIND_MASTER_IMPACT.format(default=default)}
    if current_t[:2] == default_t[:2] and current_t < default_t:
        return {"object": f"Cluster/{cluster['name']}", "excerpt": f"currentMasterVersion={current} is behind channel default {default} on the same minor{roster}", "severity": MINOR, "impact": BEHIND_MASTER_IMPACT.format(default=default)}
    return None


def _pool_status_excludes(pool: dict, cluster: dict) -> bool:
    return (pool.get("status") or "") in (STATUS_RECONCILING, STATUS_PROVISIONING) or _upgrade_in_progress(cluster)


def check_pool_skew(cluster: dict) -> list[dict]:
    # Autopilot is not excluded. Its node pools carry a real `version` and can
    # genuinely trail the control plane, and the one Autopilot-specific way
    # that happens innocently -- Google upgrading the control plane first and
    # rolling nodes over the following days -- is already the `minor_gap == 0`
    # rollout allowance below, which does not flag. A *minor*-level gap on
    # Autopilot is not a rollout in progress; it is the skew policy running
    # out, and it is worth a support case even though the operator has no knob.
    master_t = parse_version(cluster.get("currentMasterVersion") or "")
    if master_t is None:
        return []
    hits = []
    for pool in cluster.get("nodePools") or []:
        if _pool_status_excludes(pool, cluster):
            continue
        pool_t = parse_version(pool.get("version") or "")
        if pool_t is None:
            continue
        name = pool.get("name", "")
        if pool_t > master_t:
            hits.append({"object": f"NodePool/{name}", "excerpt": f"pool version {pool.get('version')} ahead of control plane {cluster.get('currentMasterVersion')}", "severity": MAJOR})
            continue
        if pool_t[0] != master_t[0]:
            hits.append({"object": f"NodePool/{name}", "excerpt": f"pool on a different major version ({pool.get('version')} vs {cluster.get('currentMasterVersion')})", "severity": CRITICAL})
            continue
        minor_gap = master_t[1] - pool_t[1]
        if minor_gap > SKEW_CEILING_MINORS:
            hits.append({"object": f"NodePool/{name}", "excerpt": f"pool {minor_gap} minors behind control plane", "severity": CRITICAL})
        elif minor_gap == SKEW_CEILING_MINORS:
            hits.append({"object": f"NodePool/{name}", "excerpt": f"pool {minor_gap} minors behind control plane, at GKE's skew ceiling", "severity": MAJOR})
        elif minor_gap == 1:
            auto = ((pool.get("management") or {}).get("autoUpgrade"))
            # Absent is disabled, as §3.5 reads it: the API omits a false boolean.
            hits.append({"object": f"NodePool/{name}", "excerpt": "pool 1 minor behind control plane", "severity": MINOR if auto else MAJOR})
        elif minor_gap == 0 and pool_t[2:] < master_t[2:]:
            # Same minor, older patch/build. Up to one patch behind -- the same
            # patch on an older build included, which is the smaller lag -- is
            # GKE upgrading the control plane first and draining pools after:
            # transient, and the SOP's own "Do NOT flag" case for it.
            if master_t[2] - pool_t[2] <= MAX_ROLLOUT_PATCH_LAG:
                continue
            hits.append({"object": f"NodePool/{name}", "excerpt": f"pool on an older patch than the control plane ({pool.get('version')} vs {cluster.get('currentMasterVersion')})", "severity": MINOR})
    return hits


def check_fleet_spread(clusters: list[dict]) -> list[dict]:
    """§3.3, over the whole fleet. `clusters` is every cluster the run audited,
    not one project's — the spread is a property of the fleet, and computing it
    per project both misses a fleet whose two minors live in two projects and
    emits one finding per project on a fleet where they do not.

    §3's suppression gate applies here as it does to 3.1 and 3.2, and it has to
    remove the cluster from the computation rather than only from the finding:
    a cluster halfway through its upgrade is the one most likely to be the
    outlier that makes the fleet look two minors wide.
    """
    minors = {}
    for c in clusters:
        if _upgrade_in_progress(c):
            continue
        version = parse_version(c.get("currentMasterVersion") or "")
        if version is not None:
            minors.setdefault(version[:2], []).append((version, c["name"]))
    if len(minors) < 2:
        return []
    oldest, newest = min(minors), max(minors)
    # §2: any difference in the first element is unbounded skew, so a fleet on
    # two majors is the widest spread there is, and a minor count across the
    # boundary would be meaningless.
    if newest[0] != oldest[0]:
        width = "across major versions"
    elif newest[1] - oldest[1] >= FLEET_SPREAD_MIN_MINORS:
        width = f"{newest[1] - oldest[1]} minors wide"
    else:
        return []
    # The oldest version on the oldest minor, so patch and build decide the
    # laggard; the qualified name only breaks a tie between equal versions,
    # which keeps the finding's id on one cluster from run to run.
    laggard = min(minors[oldest])[1]
    return [
        {
            "object": f"Cluster/{laggard}",
            "excerpt": f"fleet spans {oldest[0]}.{oldest[1]}–{newest[0]}.{newest[1]}, {width}",
        }
    ]


def check_no_channel(cluster: dict) -> dict | None:
    if _release_channel(cluster):
        return None
    return {"object": f"Cluster/{cluster['name']}", "excerpt": "releaseChannel.channel is empty"}


def _observed(mapping: dict, key: str, path: str) -> str:
    """`<path>=<value>` when the key is there, `<path> absent` when it is not.

    A disabled setting and a missing one are different observations with
    different fixes -- one is flipped, the other has to be created -- and an
    excerpt reading "false or absent" commits to neither. It also hides the
    move between them: a pool that grows an explicit `autoRepair: false`
    publishes an excerpt byte-identical to the one it had while the field was
    missing, so a run-over-run comparison of excerpts treats a real change as no change
    and the run-over-run diff shows nothing happened. `json.dumps` rather than
    `str` so the value reads as it does in the API response -- `false`, not
    `False`, and `null` for a key present but unset.
    """
    return f"{path}={json.dumps(mapping[key])}" if key in mapping else f"{path} absent"


def check_no_autoupgrade(cluster: dict) -> list[dict]:
    # Runs on Autopilot too: the field is there and reads `true`, so this
    # verifies the platform's guarantee instead of taking it on trust.
    return [
        {
            "object": f"NodePool/{p.get('name', '')}",
            "excerpt": _observed(p.get("management") or {}, "autoUpgrade", "management.autoUpgrade"),
        }
        for p in cluster.get("nodePools") or []
        if not (p.get("management") or {}).get("autoUpgrade")
    ]


def check_no_autorepair(cluster: dict) -> list[dict]:
    # Autopilot included, for the reason `check_no_autoupgrade` gives.
    return [
        {
            "object": f"NodePool/{p.get('name', '')}",
            "excerpt": _observed(p.get("management") or {}, "autoRepair", "management.autoRepair"),
        }
        for p in cluster.get("nodePools") or []
        if not (p.get("management") or {}).get("autoRepair")
    ]


def check_no_maintenance_window(cluster: dict) -> dict | None:
    window = ((cluster.get("maintenancePolicy") or {}).get("window") or {})
    # `in`, not truthiness: an API response can carry an empty-but-present
    # `recurringWindow: {}` while still populating it a moment later, and a
    # falsy-empty-dict-means-absent test would flag a cluster mid-populate.
    if "dailyMaintenanceWindow" in window or "recurringWindow" in window:
        return None
    return {"object": f"Cluster/{cluster['name']}", "excerpt": "no maintenancePolicy.window configured"}


def _utc(timestamp: str | None) -> datetime:
    """An RFC 3339 timestamp as an aware datetime. GKE writes `Z`; one written
    without an offset is read as UTC rather than left naive, because comparing
    a naive datetime with `now` raises `TypeError` and would cost the whole
    project its collection over one exclusion."""
    parsed = datetime.fromisoformat((timestamp or "").replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def blocking_exclusions_readable(cluster: dict) -> bool:
    """Whether every blocking-scope exclusion carries timestamps `_utc` reads.

    `check_blocking_exclusion` skips one it cannot read, and that skip is a
    freeze the check did not judge: in `commands` it would read as clean."""
    window = ((cluster.get("maintenancePolicy") or {}).get("window") or {})
    for exclusion in (window.get("maintenanceExclusions") or {}).values():
        scope = ((exclusion.get("maintenanceExclusionOptions") or {}).get("scope")) or DEFAULT_EXCLUSION_SCOPE
        if scope not in BLOCKING_EXCLUSION_SCOPES:
            continue
        try:
            _utc(exclusion.get("startTime"))
            _utc(exclusion.get("endTime"))
        except ValueError:
            return False
    return True


def check_blocking_exclusion(cluster: dict, *, now: datetime, has_version_finding: bool) -> dict | None:
    # `maintenanceExclusions` is a map keyed by exclusion name
    # (`{name: {startTime, endTime, maintenanceExclusionOptions}}`), not a
    # list -- iterating it as a list would walk the names, not the windows.
    window = ((cluster.get("maintenancePolicy") or {}).get("window") or {})
    exclusions = window.get("maintenanceExclusions") or {}
    best, best_key = None, None
    for name, exclusion in exclusions.items():
        scope = ((exclusion.get("maintenanceExclusionOptions") or {}).get("scope")) or DEFAULT_EXCLUSION_SCOPE
        if scope not in BLOCKING_EXCLUSION_SCOPES:
            continue
        try:
            start = _utc(exclusion.get("startTime"))
            end = _utc(exclusion.get("endTime"))
        except ValueError:
            continue
        if not (start <= now <= end):
            continue
        # `.days` truncates, so a 30-day-23-hour freeze read as 30 and fell
        # through: the SOP's threshold is "longer than 30 days", and comparing
        # the timedelta itself is the only reading of that which does not lose
        # the last day. The SOP measures the time left, from now to the end.
        long_freeze = (end - now) > LONG_FREEZE
        if not (long_freeze or has_version_finding):
            continue
        # Several can qualify at once. The one that ends last is the freeze
        # actually holding the cluster, and choosing it keeps the excerpt
        # stable whatever order the API lists the map in.
        if best is not None and (end, name) <= best_key:
            continue
        best_key = (end, name)
        severity = MAJOR if has_version_finding else MINOR
        best = {"object": f"Cluster/{cluster['name']}", "excerpt": f"exclusion {name} (scope {scope}) until {exclusion.get('endTime')}", "severity": severity}
    return best


def check_stale_image_type(cluster: dict, baseline: dict | None) -> list[dict]:
    # Autopilot included: its pools carry `config.imageType` like any other
    # (`COS_CONTAINERD` on the fleet measured 2026-09-05), so the check reads a
    # real value rather than declining on the belief that there is none.
    if baseline is None:
        return []
    valid = baseline["validImageTypes"]
    # `check_master_behind`'s empty-roster rule, for the same reason: against
    # an empty set every pool reads "no longer offered", which is a baseline
    # that did not carry the field rather than a location offering no image.
    if not valid:
        return []
    hits = []
    for pool in cluster.get("nodePools") or []:
        image_type = ((pool.get("config") or {}).get("imageType") or "").upper()
        if not image_type:
            continue
        if image_type not in valid or image_type in DEPRECATED_IMAGE_TYPES:
            hits.append({"object": f"NodePool/{pool.get('name', '')}", "excerpt": f"config.imageType={image_type}"})
    return hits


def notification_topic(cluster: dict) -> str:
    """The topic this cluster already publishes upgrade notifications to.

    Enabled is not enough: a filter that leaves out upgrade events publishes
    to the topic without publishing upgrade notifications, and
    `check_no_notifications` flags that cluster for it."""
    pubsub = ((cluster.get("notificationConfig") or {}).get("pubsub") or {})
    event_types = (pubsub.get("filter") or {}).get("eventType") or []
    if not pubsub.get("enabled") or (event_types and UPGRADE_AVAILABLE_EVENT not in event_types):
        return ""
    return str(pubsub.get("topic") or "")


def _upgrade_scheduled(cluster: dict) -> bool:
    """§3.10's exemption: GKE has already scheduled an upgrade on a pool."""
    return any(
        ((pool.get("management") or {}).get("upgradeOptions") or {}).get("autoUpgradeStartTime")
        for pool in cluster.get("nodePools") or []
    )


def check_no_notifications(cluster: dict) -> dict | None:
    if _upgrade_scheduled(cluster):
        return None
    pubsub = ((cluster.get("notificationConfig") or {}).get("pubsub") or {})
    if not pubsub.get("enabled"):
        return {
            "object": f"Cluster/{cluster['name']}",
            "excerpt": _observed(pubsub, "enabled", "notificationConfig.pubsub.enabled"),
        }
    event_types = ((pubsub.get("filter") or {}) or {}).get("eventType") or []
    if event_types and UPGRADE_AVAILABLE_EVENT not in event_types:
        return {"object": f"Cluster/{cluster['name']}", "excerpt": f"{FILTER_EXCLUDES_PREFIX} {UPGRADE_AVAILABLE_EVENT}: {event_types}"}
    return None


def check_surge_quota(
    cluster: dict,
    quotas: list[dict] | dict[str, tuple[float, float]] | None,
    *,
    region: str = "",
    mig_sizes: dict[tuple[str, str], int] | None = None,
    notes_out: list[str] | None = None,
) -> list[dict]:
    """§3.12: cross-check each Standard node pool's surge or blue-green quota
    requirement against regional GCE quota headroom.

    Autopilot clusters return nothing (declared inapplicable at the project
    driver). Pools currently `RECONCILING` or `PROVISIONING` are skipped
    because their surge node is already allocated and counted in quota usage.
    The pools whose family's CPU quota the read has no metric for are named
    in one note appended to `notes_out` (`collector_run.surge_quota_unmeasured_note`),
    never passed silently.
    """
    if (cluster.get("autopilot") or {}).get("enabled"):
        return []
    quota_map = quotas if isinstance(quotas, dict) else index_region_quotas(quotas)
    if not quota_map:
        return []
    resolved_region = region or region_of(cluster.get("location") or cluster.get("zone") or "")
    hits = []
    unmeasured_pools: list[dict] = []
    unmeasured_metrics: list[str] = []
    for pool in cluster.get("nodePools") or []:
        if not isinstance(pool, dict):
            continue
        if (pool.get("status") or "") in IN_FLIGHT_POOL_STATUSES:
            continue
        metric = pool_surge_quota_unmeasured(pool, cluster, quota_map, mig_sizes=mig_sizes)
        if metric:
            unmeasured_pools.append(pool)
            unmeasured_metrics.append(metric)
        shortfall = evaluate_pool_surge_quota(
            pool,
            cluster,
            quota_map,
            region=resolved_region,
            mig_sizes=mig_sizes,
        )
        if shortfall is None:
            continue
        summary = format_surge_quota_shortfall(shortfall)
        hits.append(
            {
                "object": f"NodePool/{shortfall['pool']}",
                "excerpt": summary,
                "severity": MAJOR,
                "impact": SURGE_QUOTA_IMPACT_FORMAT.format(
                    pool=shortfall["pool"],
                    summary=summary,
                    strategy=shortfall["strategy"],
                ),
            }
        )
    note = surge_quota_unmeasured_note(cluster, unmeasured_pools, unmeasured_metrics, region=resolved_region)
    if note and notes_out is not None:
        notes_out.append(note)
    return hits


def _emit(slug: str, hit: dict) -> dict:
    candidate = {
        "check": slug,
        "namespace": "",
        "object": hit["object"],
        "severity": hit.get("severity") or SEVERITY[slug],
        "excerpt": hit["excerpt"],
        "impact": hit.get("impact") or IMPACT[slug],
        # `master-behind`'s impact says which arm fired -- unpatched versus
        # behind-but-patched -- so `finish` publishes it over the model's
        # wording (`audit_report.adopt_arm_impact`).
        "impact_authoritative": slug in ARM_SPECIFIC_IMPACT_CHECKS,
        "needs_triage": None,
    }
    if hit.get(CORROBORATION_KEY):
        candidate[CORROBORATION_KEY] = hit[CORROBORATION_KEY]
    return candidate


# The four node-pool checks used to be declared `checks_not_applicable` on
# Autopilot, each with a reason saying the field was not there to read:
# "exposes no user node pool whose version could skew", "there is no node pool
# management setting to inspect", "exposes no user node pool carrying a
# config.imageType". Every one of those is false. `clusters list` returns
# Autopilot node pools like any other -- five per cluster on the fleet measured
# 2026-09-05, each carrying `version`, `config.imageType`, and a `management`
# block with `autoUpgrade` and `autoRepair` both explicitly `true`.
#
# Which makes the disposition wrong, not just its wording. A check is not
# applicable when the cluster's shape means the question cannot arise; here the
# question arises and the API answers it. What Autopilot removes is the *knob*,
# not the *reading* -- and an audit that declines to read a field because it
# trusts the platform's guarantee about that field is asserting the answer
# rather than checking it. If GKE ever returns `autoUpgrade: false` on an
# Autopilot pool, that is a finding worth a support case, and the version of
# this collector that declared the check inapplicable is the one that would
# never see it.
#
# So all four run everywhere. On Autopilot they pass, which costs one dict
# lookup and converts four declined checks per cluster into four verified ones.
# The SOP carries the other half: a hit on an Autopilot cluster is
# `kind: manual`, because detection and remediation are separate axes and only
# the second one Google owns.


def collect_one_cluster(cluster: dict, baseline: dict | None, *, now: datetime) -> tuple[list[str], list[dict]]:
    """The check slugs this cluster has data for, and its candidates. A slug
    missing from the first is a check that judged nothing here -- `master-behind`
    and `stale-image-type` without the baseline they read, `pool-skew` or
    `stale-image-type` over a version or image type that does not parse, and
    `blocking-exclusion` over a freeze it could not grade -- and a coverage gap
    the SOP tells the agent to name in `limitations`, not a gate failure. No cluster shape
    rules any of these ten out -- the comment above explains why Autopilot does
    not -- so none of them is ever written to `checks_not_applicable`; only
    3.11 (`collect_upgrade_blocked`, in the two cases the SOP's 3.11 lists) and
    3.12 (`upgrade-surge-quota-insufficient` on Autopilot clusters, or when
    regional GCE quotas could not be read) are written to `checks_not_applicable`
    and `checks_unevaluated`."""
    slugs = ["no-channel", "no-autoupgrade", "no-autorepair", "no-maintenance-window", "blocking-exclusion", "no-notifications"]
    candidates = []
    # `pool-skew` compares every pool against the control plane, so a master
    # version that does not parse leaves it nothing to judge; `check_pool_skew`
    # returns no hits then, which in `commands` would read as clean. A pool
    # whose own version does not parse is skipped the same way, so it also
    # keeps the slug out: `commands` says the check judged the whole cluster.
    # Its candidates go with it, since a candidate's evidence is the
    # `commands` entry for its check; the SOP's manual fallback covers both.
    pool_skew_judged = parse_version(cluster.get("currentMasterVersion") or "") is not None and all(
        parse_version(pool.get("version") or "") is not None
        for pool in cluster.get("nodePools") or []
        if not _pool_status_excludes(pool, cluster)
    )
    if pool_skew_judged:
        slugs.insert(0, "pool-skew")

    master_behind_hit = check_master_behind(cluster, baseline)
    pool_skew_hits = check_pool_skew(cluster) if pool_skew_judged else []
    # §3.8's escalation is specifically "a critical/major version finding" --
    # a minor one (3.1c's same-minor patch lag, 3.2's patch-only drift)
    # does not, on its own, justify calling out a long freeze as major.
    has_version_finding = (master_behind_hit or {}).get("severity") in VERSION_FINDING_SEVERITIES or any(
        h.get("severity") in VERSION_FINDING_SEVERITIES for h in pool_skew_hits
    )
    # Whether a freeze is reported, and at what severity, rests on those two
    # checks. When either judged nothing and neither found a critical/major,
    # an in-effect blocking exclusion cannot be graded, so `blocking-exclusion`
    # leaves `commands` with its candidate as `pool-skew` does. With no such
    # exclusion there is nothing to grade and the check judged the cluster.
    escalation_judged = has_version_finding or (pool_skew_judged and master_behind_judged(cluster, baseline))
    # A blocking exclusion whose window does not parse is skipped by the
    # check, so it keeps the slug out for the same reason.
    frozen = check_blocking_exclusion(cluster, now=now, has_version_finding=True) is not None
    if not blocking_exclusions_readable(cluster) or (not escalation_judged and frozen):
        slugs.remove("blocking-exclusion")

    single_hits = (
        ("no-channel", check_no_channel(cluster)),
        ("no-maintenance-window", check_no_maintenance_window(cluster)),
        ("blocking-exclusion", check_blocking_exclusion(cluster, now=now, has_version_finding=has_version_finding)),
        ("no-notifications", check_no_notifications(cluster)),
    )
    candidates += [_emit(slug, hit) for slug, hit in single_hits if hit and slug in slugs]
    candidates += [_emit("pool-skew", hit) for hit in pool_skew_hits]
    candidates += [_emit("no-autoupgrade", hit) for hit in check_no_autoupgrade(cluster)]
    candidates += [_emit("no-autorepair", hit) for hit in check_no_autorepair(cluster)]

    if master_behind_hit is not None or master_behind_judged(cluster, baseline):
        slugs.append("master-behind")
        if master_behind_hit is not None:
            candidates.append(_emit("master-behind", master_behind_hit))
    # A pool with no `config.imageType` is skipped by the check, so it keeps
    # the slug out for the reason `pool-skew`'s comment gives.
    image_types_readable = all(
        ((pool.get("config") or {}).get("imageType") or "") for pool in cluster.get("nodePools") or []
    )
    if baseline is not None and baseline["validImageTypes"] and image_types_readable:
        slugs.append("stale-image-type")
        candidates += [_emit("stale-image-type", hit) for hit in check_stale_image_type(cluster, baseline)]

    return slugs, candidates


def crashed_entries(project: str, exc: BaseException) -> list[dict]:
    """The `clusters[]` entries for a worker that raised something unmodelled.

    `future.result()` re-raises, so one unhandled exception on one project
    aborts `collect_fleet` — and the SOP invokes this collector as
    `patch_readiness.py … > manifest_security-patch-orchestrator.json`, so by
    then the shell has already truncated the file. The run loses every project
    to one bad object instead of one. The shape is the one the gate-failed
    branch above already uses, for the same reason it gives: a project missing
    from the manifest reads as a project holding no clusters.
    """
    log(f"{project}: collector raised {type(exc).__name__}: {exc}")
    return [_gate_failed_project(project, f"collector raised {type(exc).__name__}: {exc}")]


def out_of_scope_reason(cluster: dict) -> str | None:
    """Why §1.5 leaves this cluster out of scope, or `None` to audit it.

    The collector has to answer this, not the model. Marking such a cluster
    `collected` makes `cross_check_manifest` demand it in `scope.clusters`
    while §1.5 keeps it out, so on a fleet holding one PROVISIONING or alpha
    cluster every document was rejected whatever the model did with it. `RECONCILING` is
    deliberately not here: §3's gate suppresses that cluster's *version*
    findings and its policy checks still run, which is a different disposition
    from not auditing it at all.
    """
    status = (cluster.get("status") or "").upper()
    if status in _UNAUDITABLE_STATUSES:
        return _UNAUDITABLE_STATUSES[status]
    if cluster.get("enableKubernetesAlpha"):
        return "enableKubernetesAlpha=true; alpha clusters cannot be upgraded and auto-expire by design"
    return None


def target_name(project: str, location: str, name: str) -> str:
    """What the manifest calls a cluster: `<project>/<location>/<name>`.

    A GKE name is unique only inside one project and location, and
    `audit_report._vouching_clusters` keys on the manifest's name, so two
    `seeded-b` clusters in two projects collapse into one entry. Every cluster
    is qualified, not only one that collides today: a name qualified only on
    collision moves when the rest of the fleet changes, and a finding's id
    moves with it. The same rule `fleet_drift.qualify_targets` states. A
    candidate's `object` stays the bare resource; the identity tuple already
    carries the qualified cluster beside it.
    """
    return QUALIFIED_TARGET_SEPARATOR.join([p for p in (project, location) if p] + [name])


def attach_fleet_spread(entries: list[dict]) -> None:
    """Run §3.3 once over the whole fleet and attach its finding, in place.

    Not inside `collect_project`, which sees one project: §3.3 is "across all
    audited clusters … emit exactly **one** finding". Per project, a fleet
    running 1.28 in one project and 1.31 in another reports nothing, and a
    fleet spread across three projects reports it three times, each naming a
    different laggard.
    """
    readable = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    # Ranked by the qualified name, which is unique, so the laggard is one
    # cluster; the candidate's `object` then names the bare resource, as every
    # other candidate's does.
    hits = check_fleet_spread(
        [
            {"name": e["name"], "currentMasterVersion": e.get("_master_version") or "", "status": e.get("_status") or ""}
            for e in readable
        ]
    )
    by_name = {entry["name"]: entry for entry in readable}
    for hit in hits:
        target = by_name.get(hit["object"].split("/", 1)[1])
        if target is not None:
            hit["object"] = f"Cluster/{target['_bare_name']}"
            target.setdefault("candidates", []).append(_emit("fleet-spread", hit))
    for entry in entries:
        entry.pop("_bare_name", None)
        entry.pop("_in_flight", None)
        entry.pop("_channel", None)
        entry.pop("_master_version", None)
        entry.pop("_target_version", None)
        entry.pop("_dns_endpoint", None)
        entry.pop("_status", None)


def attach_incumbent_topic(entries: list[dict]) -> None:
    """Name the topic the rest of the fleet already publishes to, in place.

    §3.10 tells the agent to write one fleet-scoped topic across every
    `no-notifications` finding, so the harness groups them into a single pull
    request. What it cannot tell the agent is which topic that is on a fleet
    where one already exists -- and the agent sees each cluster's own
    `notificationConfig`, which on a Pub/Sub-disabled hit is empty. Left to infer
    it, the agent infers there is none.

    That is not hypothetical. On 2026-09-05 fifteen of sixteen clusters got a
    `manifest` remediation naming `gke-upgrade-notifications`; the sixteenth,
    `kube-agents-host`, is the one cluster the GitOps repo does not declare, so
    §3.10 routes it to `gcloud` -- which needs a topic path. The agent wrote
    `kind: manual` instead, with a note saying no topic for this exists "in this
    repository or the project's declared resources", while the other fifteen
    findings of the same document were declaring exactly that topic. One
    cluster in sixteen came out of the run with no fix and a reason that its own
    report contradicted, and it would have come out that way every week.

    So the collector states the fact it holds and the agent does not: some
    cluster in this fleet already publishes to `<topic>`. Only from a cluster
    that is genuinely enrolled -- an incumbent is evidence, and a topic nobody
    publishes to yet is a guess. Where no cluster is enrolled, nothing is
    appended and §3.10's "give the topic a fleet-scoped name" stands unaltered:
    the first run on a green-field fleet names the topic, and every run after it
    reads the name back off the fleet rather than inventing it again.
    """
    readable = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    topics = sorted({t for e in readable if (t := e.get("_notification_topic"))})
    for entry in entries:
        entry.pop("_notification_topic", None)
    # Two topics is a fleet mid-migration, and picking one would send half the
    # findings at the wrong one. The agent gets no hint and falls back to
    # §3.10's naming rule, which is the honest answer to a fleet that does not
    # agree with itself.
    if len(topics) != 1:
        return
    for entry in readable:
        for candidate in entry.get("candidates") or []:
            if candidate.get("check") != "no-notifications":
                continue
            # A filtered cluster has a topic of its own; its fix is the filter,
            # and naming the fleet's topic would point it somewhere else.
            if candidate.get("excerpt", "").startswith(FILTER_EXCLUDES_PREFIX):
                continue
            candidate["excerpt"] = f"{candidate.get('excerpt', '')}{INCUMBENT_TOPIC_HINT}{topics[0]}"


def _scratch_dir() -> str:
    return os.environ.get(SCRATCH_DIR_ENV) or DEFAULT_SCRATCH_DIR


def _is_behind(entry: dict) -> bool:
    return any(c.get("check") in BEHIND_CHECKS for c in entry.get("candidates") or [])


def _version_checks_judged(entry: dict) -> bool:
    """Whether the two checks that decide "behind" (`BEHIND_CHECKS`) both ran
    on the entry: the one definition of "judged" that every 3.11 disposition
    declaring the check inapplicable gates on, so a clean `master-behind`
    beside a pool nobody could read, or a clean `pool-skew` beside an
    unfetched baseline, never reads as a judgement about the cluster."""
    ran = {c.get("check") for c in entry.get("commands") or []}
    return all(check in ran for check in BEHIND_CHECKS)


def _pdb_name(budget: dict) -> str:
    return str(budget.get("pdb") or f"{budget.get('namespace', '')}/{budget.get('name', '')}")


def _workload_name(workload: object) -> str:
    """`Kind/name` from the reporter's workload record, which is a dict with
    `kind`, `namespace` and `name`; the namespace is already on the budget."""
    if isinstance(workload, dict):
        return f"{workload.get('kind', '')}/{workload.get('name', '')}".strip("/")
    return str(workload)


class Cause(NamedTuple):
    """Why a member is blocked, in the parts the excerpt and the impact are
    built from: the arm's impact format, the pools past the ceiling (empty
    when skew does not block or does not apply), the blocking budgets in name
    order (empty when none apply), every covered workload once, and the
    readiness rules' blocks as `(rule id, text)` in the report's order (empty
    when no rule blocks), in that order."""

    impact_format: str
    pools: list[str]
    budgets: list[dict]
    evicted: list[str]
    rules: list[tuple[str, str]]


def _holds_a_move(row: dict, moves) -> bool:
    """Whether the row's rule holds one of `moves`; a row that declares no `holds` holds both."""
    holds = row.get(RULE_ROW_HOLDS_KEY)
    if not isinstance(holds, list) or not holds:
        return True
    return any(move in holds for move in moves)


def _is_surge_quota_block(row: dict) -> bool:
    """Whether a `rule_blocking` row is `surge-capacity`'s regional quota arm,
    which §3.12 (`upgrade-surge-quota-insufficient`) owns per pool."""
    return (
        isinstance(row, dict)
        and row.get(RULE_ROW_RULE_KEY) == SURGE_CAPACITY_RULE_ID
        and row.get(SURGE_QUOTA_FINDING_KEY) == SURGE_QUOTA_FINDING_KIND
    )


def _has_surge_quota_block(readiness: dict) -> bool:
    rows = readiness.get(READINESS_RULE_BLOCKING_KEY) or []
    return any(_is_surge_quota_block(row) for row in rows)


def _is_surge_quota_unknown(row: dict) -> bool:
    """Whether a `readiness.unknown` row is `surge-capacity`'s regional quota
    arm, which §3.12 records in `checks_unevaluated` on its own."""
    return (
        isinstance(row, dict)
        and row.get(RULE_ROW_RULE_KEY) == SURGE_CAPACITY_RULE_ID
        and row.get(SURGE_QUOTA_FINDING_KEY) == SURGE_QUOTA_FINDING_KIND
    )


def _rule_unknowns(readiness: dict, moves=HOLDS_BOTH) -> list[tuple[str, str]]:
    """`(rule id, reason)` for each `readiness.unknown` row from a rule that can block and holds
    one of `moves`: the rule could not read what it grades, so the member is ungraded on it."""
    rows = readiness.get(READINESS_UNKNOWN_KEY) or []
    return [
        (str(row[RULE_ROW_RULE_KEY]), str(row.get(RULE_ROW_REASON_KEY) or row.get(RULE_ROW_TEXT_KEY) or ""))
        for row in rows
        if isinstance(row, dict)
        and row.get(RULE_ROW_RULE_KEY)
        and row.get(RULE_ROW_CAN_BLOCK_KEY)
        and _holds_a_move(row, moves)
        and not _is_surge_quota_unknown(row)
    ]


def _rule_blocks(readiness: dict, moves=HOLDS_BOTH) -> list[tuple[str, str]]:
    """`(rule id, text)` for each of the reporter's `rule_blocking` rows whose
    rule holds one of `moves`, in the registry's order; a row that is not a
    dict or carries no rule id is not one of them. `surge-capacity`'s regional
    quota arm is deferred to §3.12 (`upgrade-surge-quota-insufficient`)."""
    rows = readiness.get(READINESS_RULE_BLOCKING_KEY) or []
    return [
        (str(row[RULE_ROW_RULE_KEY]), str(row.get(RULE_ROW_TEXT_KEY) or ""))
        for row in rows
        if isinstance(row, dict)
        and row.get(RULE_ROW_RULE_KEY)
        and _holds_a_move(row, moves)
        and not _is_surge_quota_block(row)
    ]


def _readiness_cause(readiness: dict, *, budget_applies: bool = True, skew_applies: bool = True, moves=HOLDS_BOTH) -> Cause | None:
    """Why the reporter graded a member blocked, in the forms 3.11 flags; None
    for a block that rests on a maintenance exclusion alone, which is 3.8's
    subject and neither a held drain nor a refused move, and None when nothing
    that can block the upgrade due is on the row. A skew ceiling outranks a
    budget: GKE refuses the control-plane move before any drain starts, so a
    row carrying both is a refused upgrade, not a held one, and its cause
    names the ceiling first and every budget after it. The caller says which
    causes can block the upgrade that is due: a control-plane move drains no
    node, so a budget cannot hold it (`budget_applies=False`); a pool moving
    toward its control plane is what closes a skew, so the ceiling does not
    refuse it (`skew_applies=False`); a readiness rule's block counts when
    its mechanism holds one of `moves`, the moves the lag makes due (a rule
    that holds a node's removal, like a budget, cannot hold a control-plane
    move), and its text says what stops it, so the row's `rule_blocking`
    entries that hold are a cause, named after the ceiling and before the
    budgets."""
    pdbs = [p for p in (readiness.get("pdbs") or {}).get("blocking") or [] if isinstance(p, dict)] if budget_applies else []
    pools = [str(p) for p in ((readiness.get("skew") or {}).get("blocking") or [])] if skew_applies else []
    rules = _rule_blocks(readiness, moves)
    if not pdbs and not pools and not rules:
        return None
    # Every blocking budget, in name order: the reporter lists them in the
    # API's order, and a cause that named only the first would make which
    # budget the ledger shows depend on how the others sort.
    ordered = sorted(pdbs, key=_pdb_name)
    evicted = list(dict.fromkeys(_workload_name(w) for p in ordered for w in p.get("workloads") or []))
    if ordered and pools:
        impact_format = UPGRADE_BLOCKED_IMPACT_BOTH_FORMAT
    elif pools:
        impact_format = UPGRADE_BLOCKED_IMPACT_SKEW_FORMAT
    elif rules:
        impact_format = UPGRADE_BLOCKED_IMPACT_RULES_FORMAT
    else:
        impact_format = UPGRADE_BLOCKED_IMPACT_PDB_FORMAT
    return Cause(impact_format, pools, ordered, evicted, rules)


def _named(items: list[str], cap: int | None) -> str:
    """`items` joined, naming the first `cap` and counting the rest; None names all."""
    if cap is None or len(items) <= cap:
        return ", ".join(items)
    return ", ".join([*items[:cap], CAUSE_MORE_FORMAT.format(n=len(items) - cap)])


def _budget_clause(budget: dict, named: int | None) -> str:
    workloads = [_workload_name(w) for w in budget.get("workloads") or []]
    return UPGRADE_BLOCKED_PDB_CAUSE_FORMAT.format(
        pdb=_pdb_name(budget),
        field=budget.get("field") or "",
        allowed=budget.get("disruptions_allowed"),
        workloads=_named(workloads, named) or UPGRADE_BLOCKED_PDB_CLAUSE_WORKLOADS_FALLBACK,
    )


def _cause_text(cause: Cause, named: int | None, path: str) -> str:
    """The cause clause: the ceiling first when it blocks, then the readiness
    rules' blocks, then the budgets. `named` caps the pools, rules, budgets
    and per-budget workloads it names and counts the rest, pointing at the
    readiness report at `path`; None names all."""
    parts = []
    if cause.pools:
        parts.append(UPGRADE_BLOCKED_SKEW_CAUSE_FORMAT.format(pools=_named(cause.pools, named)))
    parts.extend(UPGRADE_BLOCKED_RULE_CAUSE_FORMAT.format(rule=rule, text=text) for rule, text in cause.rules[:named])
    if named is not None and len(cause.rules) > named:
        parts.append(CAUSE_MORE_RULES_FORMAT.format(n=len(cause.rules) - named, path=path))
    parts.extend(_budget_clause(b, named) for b in cause.budgets[:named])
    if named is not None and len(cause.budgets) > named:
        parts.append(CAUSE_MORE_BUDGETS_FORMAT.format(n=len(cause.budgets) - named, path=path))
    return CAUSE_SEPARATOR.join(parts)


def _workloads_text(cause: Cause, named: int | None) -> str:
    """What the forced eviction removes, for the tail; `named` as above."""
    return _named(cause.evicted, named) if cause.evicted else UPGRADE_BLOCKED_PDB_WORKLOADS_FALLBACK


def _counted_workloads(cause: Cause) -> str:
    return CAUSE_WORKLOADS_COUNT_FORMAT.format(n=len(cause.evicted)) if cause.evicted else UPGRADE_BLOCKED_PDB_WORKLOADS_FALLBACK


def _counted_cause_text(cause: Cause, path: str) -> str:
    """The cause with counts in place of names: the floor no clip can reach,
    since nothing in it grows with the fleet."""
    parts = []
    if cause.pools:
        parts.append(UPGRADE_BLOCKED_SKEW_CAUSE_FORMAT.format(pools=CAUSE_COUNTED_FORMAT.format(n=len(cause.pools), path=path)))
    if cause.rules:
        parts.append(CAUSE_RULES_COUNT_FORMAT.format(n=len(cause.rules), path=path))
    if cause.budgets:
        parts.append(CAUSE_BUDGETS_COUNT_FORMAT.format(n=len(cause.budgets), path=path, workloads=_counted_workloads(cause)))
    return CAUSE_SEPARATOR.join(parts)


def _bounded_impact(cause: Cause, cluster: str, lag: str, path: str) -> str:
    """The arm's sentence, kept under the ledger's clip: names down the
    ladder, then counts alone, so the tail always renders."""
    for named in IMPACT_NAMED_LADDER:
        text = cause.impact_format.format(cluster=cluster, lag=lag, cause=_cause_text(cause, named, path), workloads=_workloads_text(cause, named))
        if len(text) <= IMPACT_MAX_CHARS:
            return text
    return cause.impact_format.format(cluster=cluster, lag=lag, cause=_counted_cause_text(cause, path), workloads=_counted_workloads(cause))


def _bounded_excerpt(cause: Cause, path: str) -> str:
    """The candidate's evidence, kept under the ledger's evidence clip: every
    name when they fit, else the first eight, five, three or one and a count,
    then counts alone; what it does not name, the report at `path` does."""
    for named in EXCERPT_NAMED_LADDER:
        text = EXCERPT_FORMAT.format(status=READINESS_BLOCKED, cause=_cause_text(cause, named, path))
        if len(text) <= EXCERPT_MAX_CHARS:
            return text
    return EXCERPT_FORMAT.format(status=READINESS_BLOCKED, cause=_counted_cause_text(cause, path))


def _applicable_causes(lag: str) -> tuple[bool, bool]:
    """`(budget_applies, skew_applies)`: which causes can block the upgrade a
    cluster with this lag is due. A pool ahead of its control plane: the
    control plane's move is due, which evicts no pod, so a budget cannot
    hold it and a skew ceiling can. A pool behind a current control plane:
    the pool's move is due, which a budget can hold and the ceiling does
    not refuse (it is what closes the skew, and 3.2 already carries the
    pool). A behind control plane: both apply."""
    return lag != LAG_POOL_AHEAD, lag not in (LAG_POOL_ONLY, LAG_POOL_MAJOR)


def _due_moves(lag: str) -> tuple[str, ...]:
    """The moves the lag makes due, which a readiness rule's block has to hold to
    count: the control plane's alone when a pool is ahead of it, the pool's alone
    when a pool is behind a current control plane, both otherwise."""
    if lag == LAG_POOL_AHEAD:
        return (HOLDS_CLUSTER,)
    if lag in (LAG_POOL_ONLY, LAG_POOL_MAJOR):
        return (HOLDS_NODE_POOL,)
    return HOLDS_BOTH


class Due(NamedTuple):
    """What 3.11 knows about a cluster before the reporter runs, computed once
    per entry by `_due` and read by every arm that disposes of the check: the
    scheduling gate, the join and the hit. One definition, so no arm decides
    "judged", "behind" or "which cause applies" on its own."""

    judged: bool
    behind: bool
    lag: str
    budget_applies: bool
    skew_applies: bool
    moves: tuple


def _due(entry: dict) -> Due:
    """`judged`: the two checks that decide "behind" (`BEHIND_CHECKS`) both ran,
    so a clean one beside an unjudged one never reads as a judgement about the
    cluster. `behind`: judged, and either flagged. `lag`: what the cluster's own
    candidates say it is behind by, which the arms' sentences and
    `_applicable_causes` read; an unjudged cluster has no lag to read, since
    nobody knows what is due, and is unevaluated before the reporter runs."""
    judged = _version_checks_judged(entry)
    behind = judged and _is_behind(entry)
    lag = _lag_phrase(entry) if behind else LAG_BEHIND
    budget_applies, skew_applies = _applicable_causes(lag)
    return Due(judged, behind, lag, budget_applies, skew_applies, _due_moves(lag))


def _lag_phrase(entry: dict) -> str:
    """What the cluster's own version candidates say it is behind by."""
    master = next((c for c in entry.get("candidates") or [] if c.get("check") == MASTER_BEHIND_CHECK), None)
    if master is not None:
        excerpt = str(master.get("excerpt") or "")
        if "offered by no channel" in excerpt:
            return LAG_UNSUPPORTED
        if _MASTER_MAJOR_MARK in excerpt:
            return LAG_MAJOR
        found = _MASTER_MINORS_RE.search(excerpt)
        if found:
            return LAG_MINORS_FORMAT.format(n=1 if found.group(1) == "a" else int(found.group(1)))
        if "same minor" in excerpt:
            return LAG_PATCH
        return LAG_BEHIND
    pools = [str(c.get("excerpt") or "") for c in entry.get("candidates") or [] if c.get("check") == "pool-skew"]
    if pools:
        if any(_POOL_MAJOR_MARK in p for p in pools):
            return LAG_POOL_MAJOR
        if all(_POOL_AHEAD_MARK in p for p in pools):
            return LAG_POOL_AHEAD
        return LAG_POOL_ONLY
    return LAG_BEHIND


def _upgrade_blocked_hit(entry: dict, member: dict, report_path: str, due: Due) -> dict | None:
    readiness = member.get("readiness") or {}
    if readiness.get("status") != READINESS_BLOCKED:
        return None
    cause = _readiness_cause(readiness, budget_applies=due.budget_applies, skew_applies=due.skew_applies, moves=due.moves)
    if cause is None:
        return None
    hit: dict[str, object] = {
        "object": f"Cluster/{entry['_bare_name']}",
        # Both texts are bounded under the ledger's clips; what they count
        # rather than name, the readiness report at `report_path` lists.
        "excerpt": _bounded_excerpt(cause, report_path),
        "severity": CRITICAL,
        "impact": _bounded_impact(cause, entry["_bare_name"], due.lag, report_path),
    }
    # Forward DiagnosisInsights when joining a standalone reporter output that
    # omitted `--skip-diagnosis-insights`; `collect_fleet` passes that flag to
    # per-cluster subprocesses and attaches insights in one cached fleet pass.
    raw_insights = [item for item in (readiness.get("diagnosis_insights") or []) if isinstance(item, dict) and item.get("insight")]
    if raw_insights:
        hit[CORROBORATION_KEY] = raw_insights
    return hit


def _declared_scope_argv(project: str) -> list[str]:
    """The scope flag the reporter needs on an install that declares a scope:
    `--scope-projects` naming the one project being read. The reporter is a
    collector too: on a sandbox whose operator says a scope is declared it
    refuses a bare `--project` (`fleet_scope_args`), so a run that handed on
    no flag would land every behind cluster's 3.11 in `checks_unevaluated`.
    With `--project` the reporter reads the scope for one thing, whether that
    project is inside it (`DeclaredScope.override_error`), and never its
    unread rows, so the one project is the whole scope it needs -- and it is
    inside by construction, since this collector reads no project its own
    scope does not list. The full `collector_args` are not handed on: the
    same argv is the `commands` entry the agent copies into `checks_run`, and
    `finish` refuses any command over `MAX_COMMAND_CHARS` (audit_report.py),
    which a sweep of some fifty to a hundred and fifty project ids would
    cross on every behind cluster at once. Nothing is handed on when no scope
    was handed to this collector: without a declared scope the reporter reads
    the project as before, and on a scoped sandbox that handed no flags this
    collector refused to run before any reporter started."""
    if not declared_scope.declared or declared_scope.args_missing:
        return []
    return [fleet_scope_args.SCOPE_PROJECTS_FLAG, project]


def _read_last_run(state_dir: str, project: str, *, log_errors: bool = True) -> dict[str, str]:
    """When each of the project's clusters last had a reporter run started for
    it, by `<location>/<name>`; empty when there is no file or it cannot be read."""
    path = os.path.join(state_dir, READINESS_LAST_RUN_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        if log_errors:
            log(f"{project}: cannot read {path} ({exc}); running the behind clusters in listing order")
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _state_dir(project: str) -> str:
    """The reporter's state directory for one project under scratch, per
    project because projects are collected concurrently: the audit's rollout
    records, kept apart from the skill's own, and the project's `last-run.json`."""
    return os.path.join(_scratch_dir(), READINESS_STATE_SUBDIR, project)


def _last_turn(project: str) -> str:
    """When the project last had a reporter run started in it: the newest
    stamp in its `last-run.json`, "" when it never had one. The key
    `collect_fleet` orders the 3.11 phase by, least recently served first."""
    stamps = _read_last_run(_state_dir(project), project, log_errors=False)
    return max(stamps.values(), default="")


def _write_last_run(state_dir: str, project: str, stamps: dict[str, str]) -> None:
    """Written beside the record and moved onto it, as the report is: a kill
    or a failed write mid-dump leaves last week's record in place, where an
    empty or torn file would read next week as a project never served and
    send every cluster in it out in listing order."""
    path = os.path.join(state_dir, READINESS_LAST_RUN_FILE)
    pending = path + PENDING_SUFFIX
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(pending, "w", encoding="utf-8") as handle:
            json.dump(stamps, handle, indent=2, sort_keys=True)
        os.replace(pending, path)
    except OSError as exc:
        log(f"{project}: cannot write {path} ({exc}); next week's order will not know this run")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(pending)


def _reporter_argv(project: str, spec: str, report: str, state_dir: str) -> list[str]:
    """The reporter invocation for one behind cluster, writing its report to
    `report`. The scope flag sits between the project and the cluster, as the
    SOP's 3.11 Command bullet spells the invocation the `commands` entry records."""
    return [
        sys.executable, str(READINESS_REPORTER), "--project", project, *_declared_scope_argv(project), "--cluster", spec,
        "--readiness", "--output", report, "--state-dir", state_dir,
    ]


def collect_upgrade_blocked(
    project: str,
    entries: list[dict],
    *,
    run: RunFn,
    deadline: float | None = None,
    now: datetime | None = None,
    stamp: bool = True,
    budget_reason: str | None = None,
) -> list[str]:
    """§3.11 over one project's collected entries, in place.

    Run by `collect_fleet` as the second phase, after every project's ten
    metadata checks are in, so a reporter never holds a worker those reads
    wait for. A cluster that `master-behind` and `pool-skew` both judged and
    neither flagged gets the check as `checks_not_applicable`: current, with no upgrade whose
    completion could be blocked, or mid-upgrade (`RECONCILING`), with nothing
    further due and the running one the next run's to grade; either reason is
    the same answer until the cluster changes, which is what the field is
    for. The reporter then runs once per behind cluster (`--cluster
    <location>/<name>`), and that cluster is joined to its `members[]` row.
    A row graded `blocked` by a budget or by skew is a candidate; a row graded
    `blocked` by an exclusion alone, or `ready`, is a check that ran and found
    nothing. A cluster with no release channel, and so no target version,
    whose only lag is a pool ahead of its control plane is the second
    `checks_not_applicable` route, declared before any reporter runs from the
    cluster's own channel and lag: nothing that applies could be graded, so
    the same answer every week, with the reason, and no reporter run spent or
    lost on it; on any other lag its budget half is graded, and a clean
    `unknown` row there is the check running clean. Any other `unknown` row, a row
    the reporter did not produce, a reporter that wrote no report, or a
    `blocked` whose cause this join does not know, goes into the entry's
    `checks_unevaluated`: the slug stays out of `commands`, and `finish`
    requires a `limitations` line for it. A cluster 3.1 or 3.2 never judged
    is unevaluated before the reporter runs: `_due` is the one reading of
    judged, behind and which causes apply that this gate, the join and the
    hit all take. `now` is the instant a started reporter run is stamped
    with in the project's `last-run.json`: `collect_fleet` passes the run's
    instant plus the project's place in the 3.11 queue, in seconds, so that
    next week's order among the projects served this run follows this run's
    order rather than the listing; a direct caller that passes none gets
    the clock. Returns the `<location>/<name>` of each cluster a reporter
    run was started for. A cluster child passes `stamp=False`: it writes no
    `last-run.json`, and the parent's merge stamps from what it returns
    (`cluster_record`, `merge_records`), and `budget_reason`, the reason a
    spent `deadline` gives, naming its own budget rather than the fleet's.
    """
    collected = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    behind: list[dict] = []
    for entry in collected:
        due = _due(entry)
        if not due.judged:
            # 3.1 or 3.2 never judged the cluster (no baseline, a version that
            # did not parse): nobody knows what upgrade is due, so nothing here
            # is graded or declared, behind or not. A `pool-skew` candidate
            # beside an unfetched baseline would otherwise send the reporter
            # out under a pool-only lag nobody established, and a clean
            # `master-behind` beside a pool nobody could read would declare a
            # cluster current. The SOP's section 3 and 3.11 say unevaluated.
            _unevaluated(entry, UNEVALUATED_VERSION_NOT_JUDGED, ran=False)
        elif not due.behind:
            # Judged, and nothing due. A cluster mid-upgrade has no candidate
            # because §3 suppresses them, not because it is current: say which.
            reason = NOT_APPLICABLE_IN_FLIGHT_REASON if entry.get("_in_flight") else NOT_BEHIND_REASON
            entry.setdefault("checks_not_applicable", []).append({"check": UPGRADE_BLOCKED_CHECK, "reason": reason})
        elif not due.budget_applies and not entry.get("_channel"):
            # A static cluster whose only lag is a pool ahead of its control
            # plane: the control plane's move is due, which drains no node, so
            # no budget can hold it, and the ceiling has no target to be graded
            # against (no channel, so the reporter resolves none). Nothing that
            # applies could be graded, and that is true of this cluster every
            # week, so it is declared here, from the cluster's own channel and
            # lag, before the budget check and before any reporter starts: it
            # costs no reporter run, and a run skipped, failed or stopped
            # cannot turn the declaration into a limitation. The version
            # finding itself stands. SOP 3.11's Not applicable bullet is this.
            entry.setdefault("checks_not_applicable", []).append({"check": UPGRADE_BLOCKED_CHECK, "reason": NOT_APPLICABLE_NO_TARGET_REASON})
        else:
            behind.append(entry)
    started: list[str] = []
    if not behind:
        return started
    scratch = _scratch_dir()
    state_dir = _state_dir(project)
    stamp_text = (now or datetime.now(timezone.utc)).strftime(LAST_RUN_STAMP_FORMAT)
    try:
        os.makedirs(scratch, exist_ok=True)
    except OSError as exc:
        # No scratch directory, no report to read back: the slug stays out of
        # `commands` on every behind cluster, which the SOP has the agent name
        # in `limitations`. A crash here would instead take the project's
        # ten metadata checks and 3.12 down with it (`crashed_entries`).
        log(f"{project}: cannot prepare {scratch} ({exc}); upgrade-blocked unavailable there")
        for entry in behind:
            _unevaluated(entry, UNEVALUATED_SCRATCH_FORMAT.format(path=scratch, error=str(exc)[:UNEVALUATED_REPORT_MESSAGE_CHARS]), ran=False)
        return started
    # One reporter run per behind cluster, with `--cluster` naming it: the
    # reporter reads nothing else in the project, and the recorded command on
    # the entry is the invocation that graded it (and stays short however many
    # clusters are behind and however wide the declared scope is: the scope
    # flag names this project alone, `_declared_scope_argv`). Within a
    # project the runs spend the fleet budget one after another, so a slow
    # read costs the clusters after it time, never a row of their own; they
    # go least recently reported first (a cluster never reported before all
    # of them, the listing order breaking ties), so a spent budget lands on a
    # different tail each week. Across projects `collect_fleet` orders the
    # phase the same way, by each project's newest stamp (`_last_turn`).
    last_run = _read_last_run(state_dir, project)
    behind.sort(key=lambda e: last_run.get(CLUSTER_SPEC_FORMAT.format(location=e["location"], name=e["_bare_name"]), ""))
    stamped = False
    for entry in behind:
        spec = CLUSTER_SPEC_FORMAT.format(location=entry["location"], name=entry["_bare_name"])
        output = os.path.join(scratch, READINESS_OUTPUT_FORMAT.format(project=project, location=entry["location"], cluster=entry["_bare_name"]))
        # The reporter writes here, and the file moves onto `output` only once
        # the row is graded (`_join_readiness`). `output` is the path the
        # recorded command and the count forms name, so a run that times out,
        # fails or dies before writing leaves last week's report there, and
        # nothing stale is read back because this file is the only one read.
        pending = output + PENDING_SUFFIX
        timeout = READINESS_TIMEOUT_S
        if deadline is not None:
            timeout = min(READINESS_TIMEOUT_S, int(deadline - time.monotonic()))
            if timeout < READINESS_MIN_TIMEOUT_S:
                # Skipped before anything is touched: last week's report stays
                # at the path the ledger's open finding and the SOP point at.
                log(f"{project}/{entry['_bare_name']}: readiness budget spent before the reporter could run; upgrade-blocked unevaluated there")
                _unevaluated(entry, budget_reason or UNEVALUATED_BUDGET_SPENT.format(budget=READINESS_FLEET_BUDGET_S), ran=False)
                continue
        try:
            # A per-run file a crashed collector left behind would otherwise
            # be read back as this run's report when the reporter dies before
            # writing -- a traceback, a failed `--output` write, both exit 1.
            # No file is a gap; a stale file is a wrong answer. The report at
            # `output` is not touched: last week's stays until a graded row
            # replaces it.
            if os.path.exists(pending):
                os.unlink(pending)
        except OSError as exc:
            log(f"{project}/{entry['_bare_name']}: cannot clear {pending} ({exc}); upgrade-blocked unavailable there")
            _unevaluated(entry, UNEVALUATED_PENDING_FORMAT.format(path=pending, error=str(exc)[:UNEVALUATED_REPORT_MESSAGE_CHARS]), ran=False)
            continue
        # What runs writes the per-run file and skips DiagnosisInsight inside
        # each per-cluster reporter subprocess because `collect_fleet` runs one
        # cached DiagnosisInsight pass per `(project, location)` across the
        # whole fleet; what the entry records stays the standalone SOP command.
        argv = [*_reporter_argv(project, spec, pending, state_dir), SKIP_DIAGNOSIS_INSIGHTS_FLAG]
        recorded = _reporter_argv(project, spec, output, state_dir)
        result = run(argv, timeout=timeout)
        # Stamped when the reporter was started, graded or not: a run that
        # fails every week still yields its turn. A cluster the budget skipped
        # keeps its stamp and leads next week.
        last_run[spec] = stamp_text
        stamped = True
        started.append(spec)
        try:
            _join_readiness(project, [entry], recorded, result, pending, output, timeout)
        except Exception as exc:  # noqa: BLE001 -- a malformed report must not cost the project its ten metadata checks or 3.12
            log(f"{project}/{entry['_bare_name']}: the readiness report could not be joined ({exc!r}); upgrade-blocked unevaluated there")
            # Whatever the join managed before it raised is withdrawn: the
            # check is unevaluated on this cluster, once.
            entry["candidates"] = [c for c in entry.get("candidates") or [] if c.get("check") != UPGRADE_BLOCKED_CHECK]
            entry["commands"] = [c for c in entry.get("commands") or [] if c.get("check") != UPGRADE_BLOCKED_CHECK]
            entry["checks_unevaluated"] = [u for u in entry.get("checks_unevaluated") or [] if u.get("check") != UPGRADE_BLOCKED_CHECK]
            declared = [d for d in entry.get("checks_not_applicable") or [] if d.get("check") != UPGRADE_BLOCKED_CHECK]
            if declared:
                entry["checks_not_applicable"] = declared
            else:
                entry.pop("checks_not_applicable", None)
            _unevaluated(entry, UNEVALUATED_REPORT_MALFORMED.format(error=type(exc).__name__))
        finally:
            # A graded row moved the per-run file onto `output`; any other
            # outcome discards it, so no later run finds it.
            with contextlib.suppress(OSError):
                os.unlink(pending)
    if stamped and stamp:
        _write_last_run(state_dir, project, last_run)
    return started


def _join_readiness(project: str, behind: list[dict], argv: list[str], result: Run, report: str, output: str, timeout: int) -> None:
    """Join the reporter's rows to the behind clusters, from the per-run file
    at `report`; once a row is graded the file moves onto `output`, the path
    the recorded command (`argv`) and the count forms name. Anything
    unexpected in the report's shape raises out to the caller, which marks
    the clusters unevaluated; the project's other checks are not this
    function's to lose."""
    members: dict[tuple[str, str], dict] = {}
    # Every branch below names what it found; `no_report` is the reason the
    # behind clusters carry when the report has no row for them.
    no_report = UNEVALUATED_EMPTY_REPORT
    if result.rc == TIMEOUT_RC:
        no_report = UNEVALUATED_TIMED_OUT.format(seconds=timeout)
        log(f"{project}: readiness reporter ran past {timeout}s and was stopped; upgrade-blocked unevaluated there")
    elif result.rc in (0, READINESS_EXIT_PARTIAL):
        try:
            with open(report, encoding="utf-8") as handle:
                written = json.load(handle)
            if not isinstance(written, dict):
                raise TypeError(f"report is {type(written).__name__}, not an object")
            # The reporter marks a `--cluster` run with the specs it was
            # narrowed to. A report without the mark, or marked for another
            # cluster, is not the one this invocation wrote (a full run's
            # file, or a reporter that ignored the flag), and its rows are
            # not this cluster's to read.
            expected = [CLUSTER_SPEC_FORMAT.format(location=e["location"], name=e["_bare_name"]) for e in behind]
            if written.get(REPORT_NARROWED_KEY) != expected:
                no_report = UNEVALUATED_REPORT_NOT_NARROWED_FORMAT.format(spec=", ".join(expected), found=written.get(REPORT_NARROWED_KEY))
                log(f"{project}: the readiness report at {report} is not marked as narrowed to {', '.join(expected)}; upgrade-blocked unevaluated there")
            else:
                for member in written.get("members") or []:
                    if isinstance(member, dict):
                        members[(str(member.get("cluster", "")), str(member.get("location", "")))] = member
                # A report with no rows and an errors[] entry is the reporter
                # saying why (its own `clusters list` failed, say); that reason
                # is what the limitation should carry. No rows and no error is
                # the reporter's listing coming back empty where the collector's
                # did not, which `UNEVALUATED_EMPTY_REPORT` already says.
                errors = [e for e in written.get("errors") or [] if isinstance(e, dict) and e.get("message")]
                if not members and errors:
                    no_report = UNEVALUATED_REPORT_ERROR_FORMAT.format(message=str(errors[0]["message"])[:UNEVALUATED_REPORT_MESSAGE_CHARS])
        except (OSError, ValueError) as exc:
            no_report = UNEVALUATED_UNREADABLE_FORMAT.format(
                rc=result.rc, error=str(exc)[:UNEVALUATED_REPORT_MESSAGE_CHARS], stderr=_stderr_excerpt(result)[:UNEVALUATED_REPORT_MESSAGE_CHARS] or "(empty)"
            )
            log(f"{project}: the readiness reporter exited {result.rc} but left no readable report at {report} ({exc}); upgrade-blocked unavailable there")
    else:
        no_report = UNEVALUATED_REPORTER_FAILED_FORMAT.format(rc=result.rc, stderr=_stderr_excerpt(result)[:UNEVALUATED_REPORT_MESSAGE_CHARS])
        log(f"{project}: readiness reporter failed (rc={result.rc}): {_stderr_excerpt(result)}; upgrade-blocked unavailable there")
    kept = False
    for entry in behind:
        member = members.get((entry["_bare_name"], entry["location"]))
        readiness = (member or {}).get("readiness") or {}
        # Each cause counts only on the lag it can block, for a block and for
        # a gap alike. A skew block is definite whatever the PDB read did,
        # when the ceiling can block the upgrade due: the reporter grades
        # `blocked` on skew with `read_error` set beside it, and a blocker it
        # positively identified is a finding, not a gap. A failed budget read
        # is a gap only where a budget could hold the upgrade due: on a
        # pool-only lag the ceiling blocks nothing that is due, so the one
        # cause that could (a budget on the pool drain) was never read and
        # the row is a gap, skew or no skew; on a pool-ahead lag the
        # control-plane move drains no node, so the budget's answer would be
        # discarded and its missing read costs nothing, and the ceiling's
        # grade decides. `_due` is the one reading of the lag and what
        # applies to it that the gate, this join and the hit all take.
        due = _due(entry)
        skew_blocked = due.skew_applies and readiness.get("status") == READINESS_BLOCKED and bool((readiness.get("skew") or {}).get("blocking"))
        # A static cluster's row: no channel, so no target for the ceiling to
        # be graded against. Read from the row's channel and target alone, a
        # fact about the cluster; the arm below decides from it and from
        # `_due`, never from what this week's budget read found, so the
        # disposition is the same every week whatever the budget did. The
        # pool-ahead lag on a static cluster never reaches the reporter: the
        # gate in `collect_upgrade_blocked` declares it first.
        no_target = not (member or {}).get("target_version") and (member or {}).get("channel") in NO_CHANNEL_SPELLINGS
        # What this check reads is the budget read and the skew ceiling, on
        # the lag they apply to. The reporter's summary `status` also folds in
        # a maintenance exclusion it could not decide, which is 3.8's subject
        # and moves this check in neither direction (a block resting on an
        # exclusion alone is the check running clean), so "graded" is read
        # from the row's own fields and never from the status: the budget
        # read answered (`read_error` empty) and, where the ceiling applies,
        # the target was known and every pool's skew was graded
        # (`skew.unknown` empty). An `unknown` resting on an undecided
        # exclusion alone is then the check running clean, in `commands`. A
        # budget block is definite whatever the ceiling grading did, as a
        # skew block is whatever the budget read did: blocked beats unknown.
        ceiling_ungraded = due.skew_applies and (not (member or {}).get("target_version") or bool((readiness.get("skew") or {}).get("unknown")))
        budget_blocked = due.budget_applies and readiness.get("status") == READINESS_BLOCKED and bool((readiness.get("pdbs") or {}).get("blocking"))
        budget_ungraded = due.budget_applies and bool(readiness.get("read_error"))
        # A readiness rule's block (`rule_blocking`: a load balancer draining
        # longer than GKE waits per node, a Node whose instance is gone, a
        # cluster held by an operation, a withdrawn target patch) is as
        # definite as a budget's or the ceiling's on the lag whose move it
        # holds (`holds`): blocked beats unknown here too, so a failed budget
        # read beside it is no gap.
        rule_blocked = readiness.get("status") == READINESS_BLOCKED and bool(_rule_blocks(readiness, due.moves))
        # The symmetric gap: a rule that can block, on a move the lag makes due, could
        # not read (a project list the agent's role cannot make or the proxy cut, a
        # failed describe or server config). The reporter grades the member `unknown`
        # with the rule's reason; like a failed budget read, that is unevaluated, never
        # clean. A block on the row still wins, as it does over a failed budget read.
        rule_unknowns = _rule_unknowns(readiness, due.moves)
        rule_ungraded = bool(rule_unknowns)
        # `blocked` for something that is neither a budget, skew, a readiness
        # rule's block, an exclusion (owned by 3.8), a surge-quota block (owned
        # by 3.12), nor a system-CRD-only webhook block (owned by 3.13): a cause
        # the reporter learned after this join was written. Recording it as
        # run-and-clean would publish an all-clear over an upgrade the reporter
        # says is blocked; it is ungraded until this check knows the cause, on
        # every row, the no-target one included.
        webhooks_blocking = (readiness.get("webhooks") or {}).get("blocking") or []
        system_crd_only_webhook_block = bool(webhooks_blocking) and all(
            isinstance(item, dict)
            and bool(item.get("system_crd_matches"))
            and item.get("upgrade_path") == item.get("system_crd_matches")
            for item in webhooks_blocking
        )
        unrecognised_block = (
            readiness.get("status") == READINESS_BLOCKED
            and _readiness_cause(readiness) is None
            and not (readiness.get("maintenance") or {}).get("blocking_exclusions")
            and not _has_surge_quota_block(readiness)
            and not system_crd_only_webhook_block
        )
        why = None
        if not members:
            why = no_report
        elif member is None:
            why = UNEVALUATED_NO_ROW
        elif no_target and due.budget_applies and not skew_blocked and not readiness.get("read_error") and not rule_ungraded and not unrecognised_block:
            # That row on a lag a budget can hold (a behind control plane,
            # or a pool behind its control plane): the target matters only to
            # the ceiling, so the budget half is all that is graded there, and
            # the budget read answered. The check ran on the half that
            # applies, so it goes to `commands`, whatever the summary status
            # says: a clean read is the check running clean; a block resting
            # on an exclusion alone is 3.8's subject and the check running
            # clean, as on any cluster (the reporter grades a `NO_UPGRADES`
            # exclusion as blocking before it looks for a target); a blocking
            # budget is a candidate below, as on any behind cluster; and a
            # failed read is unevaluated below. The ungraded ceiling is no gap
            # on this row: nothing it could grade applies without a target.
            # The check therefore never flips between declared, run and
            # unevaluated as budgets and exclusions come and go, and last
            # week's finding retires only against a clean read this week.
            pass
        elif unrecognised_block:
            # Before the gap arms: a block of unknown cause is the fact to
            # publish, whatever else on the row went ungraded.
            why = UNEVALUATED_UNRECOGNISED_BLOCK
        elif not skew_blocked and not budget_blocked and not rule_blocked and (budget_ungraded or ceiling_ungraded or rule_ungraded):
            # The reporter's own notes say why a row is `unknown`: the grade's
            # note (no target, so skew and exclusion scope ungraded) and the
            # row's (why there is no target: no channel, or a get-server-config
            # that failed this run). Carry both; the second is what tells a
            # transient read failure from a standing shape.
            notes = [str(n) for n in (readiness.get("note"), member.get("note")) if n]
            note = "; ".join(dict.fromkeys(notes))
            # The read error is the reason only where the budget read was the
            # gap; a pool-ahead row with a failed read and an ungraded ceiling
            # names the ceiling's note, not a read whose answer is discarded.
            rule_reason = UNEVALUATED_RULE_UNKNOWN_FORMAT.format(rules=UNEVALUATED_RULE_UNKNOWN_RULES_SEPARATOR.join(rule for rule, _ in rule_unknowns), reasons=UNEVALUATED_RULE_UNKNOWN_SEPARATOR.join(reason for _, reason in rule_unknowns)) if rule_ungraded else None
            why = str((readiness.get("read_error") if budget_ungraded else None) or rule_reason or UNEVALUATED_STATUS_FORMAT.format(status=readiness.get("status"), note=f": {note}" if note else ""))[:UNEVALUATED_REPORT_MESSAGE_CHARS]
        if why is not None:
            log(f"{project}/{entry['_bare_name']}: readiness not graded ({why}); upgrade-blocked unevaluated there")
            _unevaluated(entry, why)
            continue
        # The row is graded: the report it came from becomes the one at
        # `output`, in place of last week's, which until here was not touched.
        if not kept:
            try:
                os.replace(report, output)
            except OSError as exc:
                why = UNEVALUATED_REPORT_NOT_KEPT_FORMAT.format(path=output, error=str(exc)[:UNEVALUATED_REPORT_MESSAGE_CHARS])
                log(f"{project}/{entry['_bare_name']}: {why}; upgrade-blocked unevaluated there")
                _unevaluated(entry, why)
                continue
            kept = True
        # The row is graded, so the command succeeded for this cluster
        # whatever another member did to the process exit code.
        record = _record(shlex.join(argv), result._replace(rc=0))
        entry["commands"].append({"check": UPGRADE_BLOCKED_CHECK, **record})
        if readiness.get("diagnosis_insights_limitation"):
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, str(readiness["diagnosis_insights_limitation"]))
        hit = _upgrade_blocked_hit(entry, member, output, due)
        if hit is not None:
            entry["candidates"].append(_emit(UPGRADE_BLOCKED_CHECK, hit))


def _has_check_disposition(entry: dict, check: str) -> bool:
    """Whether `check` already reached the entry: in `commands`,
    `checks_not_applicable` or `checks_unevaluated`."""
    return any(
        any(c.get("check") == check for c in entry.get(field) or [])
        for field in ("commands", "checks_not_applicable", "checks_unevaluated")
    )


def _diagnosis_insights_argv(project: str, location: str) -> list[str]:
    return [
        "gcloud",
        "recommender",
        "insights",
        "list",
        "--project",
        project,
        "--location",
        location,
        "--insight-type",
        DIAGNOSIS_INSIGHT_TYPE,
        "--format",
        "json",
    ]


def _extract_cluster_diagnosis_insights(insights: list | None, location: str, cluster_name: str) -> list[dict]:
    return upgrade_readiness.extract_cluster_diagnosis_insights(insights, location, cluster_name)


def _candidate_node_pool_name(candidate: dict) -> str:
    obj = str(candidate.get("object") or "").strip()
    if obj.startswith(DIAGNOSIS_INSIGHT_NODE_POOL_OBJECT_PREFIX):
        return obj[len(DIAGNOSIS_INSIGHT_NODE_POOL_OBJECT_PREFIX) :]
    return ""


def _entry_has_corroboratable_candidate(entry: dict) -> bool:
    return any(
        isinstance(c, dict) and c.get("check") in CORROBORATION_TARGET_CHECKS
        for c in (entry.get("candidates") or [])
    )


def _merge_corroboration(candidate: dict, items: list[dict]) -> None:
    if not items:
        return
    existing = candidate.get(CORROBORATION_KEY)
    merged: list[dict] = []
    seen: set[str] = set()
    initial = existing if isinstance(existing, list) else ([existing] if isinstance(existing, dict) else [])
    for item in [*initial, *items]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("insight") or item.get("recommendation") or item.get("name") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(item)
    if merged:
        candidate[CORROBORATION_KEY] = merged[0] if len(merged) == 1 else merged


def _fetch_project_diagnosis_insights(
    project: str,
    locations: list[str],
    *,
    run: RunFn,
    cache: dict[tuple[str, str], tuple[str, list[dict], str]],
    deadline: float | None = None,
) -> tuple[str, dict[str, list[dict]], str]:
    """Fetch `google.container.DiagnosisInsight` once per `(project, location)`, cached for the run."""
    by_location: dict[str, list[dict]] = {}
    first_error = ""
    any_ok = False
    for location in sorted(set(loc for loc in locations if loc)):
        key = (project, location)
        if key not in cache:
            timeout: int | None = None
            if deadline is not None:
                remaining = int(deadline - time.monotonic())
                if remaining < DIAGNOSIS_INSIGHT_MIN_TIMEOUT_S:
                    if not first_error:
                        first_error = DIAGNOSIS_INSIGHT_BUDGET_PARTIAL_DETAIL
                    break
                timeout = min(DEFAULT_TIMEOUT_S, remaining)
            argv = _diagnosis_insights_argv(project, location)
            parsed, result = run_and_gate(argv, run=run, timeout=timeout)
            if parsed is not None and isinstance(parsed, list):
                cache[key] = (DIAGNOSIS_INSIGHT_STATUS_OK, parsed, "")
            elif result.rc == 0 and not result.stdout.strip():
                cache[key] = (DIAGNOSIS_INSIGHT_STATUS_OK, [], "")
            elif any(marker in result.stderr for marker in API_DISABLED_MARKERS):
                cache[key] = (DIAGNOSIS_INSIGHT_STATUS_DISABLED, [], _stderr_excerpt(result))
            elif DIAGNOSIS_INSIGHT_PERMISSION_DENIED_RE.search(result.stderr):
                cache[key] = (DIAGNOSIS_INSIGHT_STATUS_DENIED, [], _stderr_excerpt(result))
            else:
                detail = _stderr_excerpt(result) if result.rc != 0 else "non-list JSON output"
                cache[key] = (DIAGNOSIS_INSIGHT_STATUS_FAILED, [], detail)
        status, items, detail = cache[key]
        if status == DIAGNOSIS_INSIGHT_STATUS_DISABLED:
            if not any_ok:
                return DIAGNOSIS_INSIGHT_STATUS_DISABLED, {}, detail
            if not first_error:
                first_error = detail
            break
        if status == DIAGNOSIS_INSIGHT_STATUS_DENIED:
            if not any_ok:
                return DIAGNOSIS_INSIGHT_STATUS_DENIED, {}, detail
            if not first_error:
                first_error = detail
            continue
        if status == DIAGNOSIS_INSIGHT_STATUS_FAILED:
            if not first_error:
                first_error = detail
            continue
        any_ok = True
        by_location[location] = items
    if first_error and not any_ok:
        return DIAGNOSIS_INSIGHT_STATUS_FAILED, {}, first_error
    return DIAGNOSIS_INSIGHT_STATUS_OK, by_location, first_error


def _enrich_project_diagnosis_insights(
    project: str,
    project_entries: list[dict],
    *,
    run: RunFn,
    deadline: float | None = None,
) -> None:
    candidate_entries = [e for e in project_entries if _entry_has_corroboratable_candidate(e)]
    if not candidate_entries:
        return
    locations = sorted(
        {str(e.get("location") or "").strip() for e in candidate_entries if str(e.get("location") or "").strip()}
    )
    if not locations:
        return
    if deadline is not None and time.monotonic() >= deadline:
        note = DIAGNOSIS_INSIGHT_BUDGET_NOTE.format(project=project)
        for entry in candidate_entries:
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)
        return
    cache: dict[tuple[str, str], tuple[str, list[dict], str]] = {}
    status, by_location, detail = _fetch_project_diagnosis_insights(
        project, locations, run=run, cache=cache, deadline=deadline
    )
    if status == DIAGNOSIS_INSIGHT_STATUS_DENIED:
        note = DIAGNOSIS_INSIGHT_DENIED_NOTE.format(project=project)
        for entry in candidate_entries:
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)
        return
    if status == DIAGNOSIS_INSIGHT_STATUS_DISABLED:
        note = DIAGNOSIS_INSIGHT_DISABLED_NOTE.format(project=project)
        for entry in candidate_entries:
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)
        return
    if status == DIAGNOSIS_INSIGHT_STATUS_FAILED:
        note = DIAGNOSIS_INSIGHT_FAILED_NOTE.format(project=project, why=detail)
        for entry in candidate_entries:
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)
        return
    if detail:
        note = DIAGNOSIS_INSIGHT_FAILED_NOTE.format(project=project, why=detail)
        for entry in candidate_entries:
            _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)
    for entry in candidate_entries:
        candidates = entry.get("candidates") or []
        location = str(entry.get("location") or "").strip()
        bare_name = str(entry.get("_bare_name") or "").strip()
        if not bare_name:
            bare_name = str(entry.get("name") or "").rsplit(QUALIFIED_TARGET_SEPARATOR, 1)[-1]
        matched = _extract_cluster_diagnosis_insights(by_location.get(location), location, bare_name)
        if not matched:
            continue
        has_pool_candidate = any(isinstance(c, dict) and c.get("check") in CORROBORATION_POOL_CHECKS for c in candidates)
        pool_candidate_names = {
            name
            for c in candidates
            if isinstance(c, dict) and c.get("check") in CORROBORATION_POOL_CHECKS
            for name in (_candidate_node_pool_name(c),)
            if name
        }
        claimed_insights: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            check = candidate.get("check")
            if check == UPGRADE_BLOCKED_CHECK:
                _merge_corroboration(candidate, matched)
                claimed_insights.update(str(item.get("insight") or "") for item in matched)
            elif check == MASTER_BEHIND_CHECK:
                relevant = [
                    item
                    for item in matched
                    if item.get("category") in CORROBORATION_MASTER_CATEGORIES
                    or (
                        item.get("category") == DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL
                        and not (
                            has_pool_candidate
                            and (not item.get("node_pools") or bool(pool_candidate_names & set(item["node_pools"])))
                        )
                    )
                ]
                if relevant:
                    _merge_corroboration(candidate, relevant)
                    claimed_insights.update(str(item.get("insight") or "") for item in relevant)
            elif check in CORROBORATION_POOL_CHECKS:
                pool_name = _candidate_node_pool_name(candidate)
                relevant = [
                    item
                    for item in matched
                    if item.get("category") == DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL
                    and (not item.get("node_pools") or (pool_name and pool_name in item["node_pools"]))
                ]
                if relevant:
                    _merge_corroboration(candidate, relevant)
                    claimed_insights.update(str(item.get("insight") or "") for item in relevant)
        unclaimed = [item for item in matched if str(item.get("insight") or "") not in claimed_insights]
        if unclaimed:
            for candidate in candidates:
                if isinstance(candidate, dict) and candidate.get("check") in CORROBORATION_FALLBACK_CHECKS:
                    _merge_corroboration(candidate, unclaimed)


def enrich_entries_with_diagnosis_insights(
    entries: list[dict],
    *,
    run: RunFn,
    deadline: float | None = None,
    max_workers: int | None = None,
) -> None:
    """Attach active GKE DiagnosisInsights (webhook, deprecated-API, node-pool) as corroboration.

    Read-only, at most one cached `gcloud recommender insights list` call per
    `(project, location)` with corroboratable candidates for the run. Permission
    denials, read failures, unexpected per-project errors, and disabled
    Recommender API caveats are recorded in `notes` on collected entries (never
    `limitations` and never `scope.skipped`). Never emits new finding types.
    """
    by_project: dict[str, list[dict]] = {}
    for entry in entries:
        if entry.get("outcome") != OUTCOME_COLLECTED:
            continue
        project = str(entry.get("project") or "").strip()
        if project:
            by_project.setdefault(project, []).append(entry)
    projects = [
        project
        for project in sorted(by_project)
        if any(_entry_has_corroboratable_candidate(e) for e in by_project[project])
    ]
    if not projects:
        return

    def _record_project_crash(project: str, exc: Exception) -> None:
        why = f"{type(exc).__name__}: {exc}"[:UNEVALUATED_REPORT_MESSAGE_CHARS]
        note = DIAGNOSIS_INSIGHT_FAILED_NOTE.format(project=project, why=why)
        for entry in by_project.get(project, []):
            if _entry_has_corroboratable_candidate(entry):
                _append_entry_text(entry, DIAGNOSIS_INSIGHT_NOTES_KEY, note)

    workers = max(1, min(len(projects), max_workers or broker_admission.sweep_width()))
    if workers == 1:
        for project in projects:
            try:
                _enrich_project_diagnosis_insights(project, by_project[project], run=run, deadline=deadline)
            except Exception as exc:  # noqa: BLE001 -- optional enrichment must not abort the fleet manifest
                _record_project_crash(project, exc)
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_enrich_project_diagnosis_insights, project, by_project[project], run=run, deadline=deadline): project
            for project in projects
        }
        for future in as_completed(futures):
            project = futures[future]
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 -- optional enrichment must not abort the fleet manifest
                _record_project_crash(project, exc)


def _has_disposition(entry: dict) -> bool:
    """Whether 3.11 already reached the entry: the check is in `commands`,
    `checks_not_applicable` or `checks_unevaluated`. What the crash fallback
    reads, so it fills every gap once and overwrites nothing."""
    return _has_check_disposition(entry, UPGRADE_BLOCKED_CHECK)


def _unevaluated(entry: dict, why: str, *, ran: bool = True) -> None:
    """The manifest's own field for a check whose read failed: `finish` then
    requires a `limitations` line on the cluster and refuses the slug in
    `checks_run` or `checks_not_applicable`, which is what the SOP's prose
    asks for and nothing else enforces. `ran` says whether a reporter run was
    started for the cluster: the reason's opening clause names the reporter's
    failure when one was, and says no run was made when none was, so the
    published limitation names the real cause."""
    wrapper = UNEVALUATED_REASON_FORMAT if ran else UNEVALUATED_NOT_RUN_FORMAT
    entry.setdefault("checks_unevaluated", []).append({"check": UPGRADE_BLOCKED_CHECK, "reason": wrapper.format(why=why)})


def _unevaluated_check(entry: dict, check: str, reason: str) -> None:
    entry.setdefault("checks_unevaluated", []).append({"check": check, "reason": reason})


@functools.lru_cache(maxsize=1)
def _upgrade_readiness():
    """The fleet-upgrade-verification skill's readiness module, imported once from the
    sibling skill directory so `upgrade-system-crd-webhook-block` shares one predicate
    with `fleet_upgrade_report.py --readiness`."""
    import importlib  # noqa: PLC0415

    scripts_dir = str(UPGRADE_READINESS_SCRIPTS)
    if scripts_dir not in sys.path:
        sys.path.append(scripts_dir)
    return importlib.import_module(UPGRADE_READINESS_MODULE)


def _dns_endpoint_enabled(cluster: dict) -> bool:
    """Whether the cluster's DNS endpoint accepts external traffic."""
    dns = (cluster.get("controlPlaneEndpointsConfig") or {}).get("dnsEndpointConfig") or {}
    return bool(dns.get("endpoint") and dns.get("allowExternalTraffic") is True)


def _channel_target_version(cluster: dict, baseline: dict | None) -> str:
    """The release channel's `defaultVersion` for this cluster, or `""` when none."""
    if baseline is None:
        return ""
    channel = _release_channel(cluster)
    if not channel:
        return ""
    return str(((baseline.get("channels") or {}).get(channel) or {}).get("defaultVersion") or "")


def _fetch_cluster_kubeconfig(
    project: str,
    cluster: str,
    location: str,
    *,
    dns_endpoint: bool,
    run: RunFn,
    timeout: int,
) -> tuple[Path, Run]:
    """Fetch an isolated per-cluster kubeconfig into `collect.kubeconfig_path`."""
    from collect import kubeconfig_path, prepare_kubeconfig  # noqa: PLC0415

    kc = kubeconfig_path(project, cluster, location)
    argv = [
        "gcloud", "container", "clusters", "get-credentials", cluster,
        "--location", location, "--project", project,
    ]
    if dns_endpoint:
        argv.append(DNS_ENDPOINT_FLAG)
    note = prepare_kubeconfig(kc)
    if note:
        return kc, Run(argv, -1, "", note, 0.0)
    return kc, run(argv, env={**os.environ, KUBECONFIG_VAR: str(kc)}, timeout=timeout)


def _read_capacity_buffer_crd(
    master: tuple[int, int, int, int],
    *,
    run: RunFn,
    env: dict[str, str],
    timeout: int,
    readiness,
    argv: list[str],
) -> tuple[bool | None, bool]:
    """`(crd_established, crd_present)` for `capacitybuffers.autoscaling.x-k8s.io`.

    Returns `(True/False, True)` when the CRD exists, `(False, False)` when absent
    on GKE >= 1.35.2, `(None, False)` when absent pre-1.35.2 or when the CRD read
    itself failed (best-effort so a restricted role never blinds webhook grading).
    """
    result = run(argv, env=env, timeout=timeout)
    if result.rc == 0:
        try:
            crd = json.loads(result.stdout)
        except ValueError:
            return None, False
        if isinstance(crd, dict):
            return readiness.crd_is_established(crd), True
        return None, False
    lowered = result.stderr.lower()
    if any(marker in lowered for marker in CRD_NOT_FOUND_MARKERS):
        return (False if master[:3] >= readiness.GKE_CAPACITY_BUFFER_MIN_PATCH else None), False
    return None, False


def _system_crd_hit_impact(hit: dict, readiness) -> str:
    if hit.get("config_kind") == readiness.CRD_KIND:
        return SYSTEM_CRD_IMPACT_CRD_UNESTABLISHED
    if hit.get("backend_unreachable"):
        return SYSTEM_CRD_IMPACT_UNREACHABLE
    if hit.get("crd_established") is False:
        return SYSTEM_CRD_IMPACT_REACHABLE_CRD_UNESTABLISHED
    return SYSTEM_CRD_IMPACT_REACHABLE


def collect_system_crd_webhooks(
    project: str,
    entries: list[dict],
    *,
    run: RunFn,
    deadline: float | None = None,
    budget_reason: str | None = None,
) -> None:
    """§3.13 (`upgrade-system-crd-webhook-block`) over one project's collected
    entries, in place. `budget_reason` is the reason a spent `deadline` gives
    (a cluster child's names its own budget); the sweep's names the fleet's.

    Applies to every collected cluster running or targeting GKE >= 1.35; clusters
    running below 1.35 with no target >= 1.35 are declared `checks_not_applicable`.
    Reads admission webhooks, Services, EndpointSlices and Namespaces through the
    shared paged reader (`collector_run.paged_dump`), checks whether
    `capacitybuffers.autoscaling.x-k8s.io` is Established, and grades with
    `upgrade_readiness.grade_system_crd_webhooks`.
    """
    collected = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    if not collected:
        return
    try:
        readiness = _upgrade_readiness()
    except ImportError as exc:
        reason = SYSTEM_CRD_UNEVALUATED_MODULE.format(error=str(exc)[:UNEVALUATED_REPORT_MESSAGE_CHARS])
        for entry in collected:
            _unevaluated_check(entry, SYSTEM_CRD_WEBHOOK_CHECK, reason)
        return

    applicable: list[tuple[dict, tuple[int, int, int, int]]] = []
    for entry in collected:
        master_text = str(entry.get("_master_version") or "")
        target_text = str(entry.get("_target_version") or "")
        master = parse_version(master_text)
        target = parse_version(target_text) if target_text else None
        if master is None:
            _unevaluated_check(entry, SYSTEM_CRD_WEBHOOK_CHECK, SYSTEM_CRD_UNEVALUATED_VERSION)
            continue
        if readiness.gke_system_crd_applies(master, target):
            applicable.append((entry, master))
        elif target is None and entry.get("_channel"):
            _unevaluated_check(entry, SYSTEM_CRD_WEBHOOK_CHECK, SYSTEM_CRD_UNEVALUATED_BASELINE)
        else:
            target_note = SYSTEM_CRD_NOT_APPLICABLE_TARGET_FORMAT.format(target=target_text) if target_text else ""
            entry.setdefault("checks_not_applicable", []).append(
                {
                    "check": SYSTEM_CRD_WEBHOOK_CHECK,
                    "reason": SYSTEM_CRD_NOT_APPLICABLE_FORMAT.format(master=master_text, target_note=target_note),
                }
            )

    for entry, master in applicable:
        cluster_started = time.monotonic()
        cluster_deadline = cluster_started + SYSTEM_CRD_WEBHOOK_TIMEOUT_S
        effective_deadline = min(deadline, cluster_deadline) if deadline is not None else cluster_deadline
        timeout = int(effective_deadline - cluster_started)
        if deadline is not None and timeout < SYSTEM_CRD_WEBHOOK_MIN_TIMEOUT_S:
            _unevaluated_check(
                entry,
                SYSTEM_CRD_WEBHOOK_CHECK,
                budget_reason or SYSTEM_CRD_UNEVALUATED_BUDGET.format(budget=SYSTEM_CRD_WEBHOOK_FLEET_BUDGET_S),
            )
            continue
        bare_name = str(entry.get("_bare_name") or "")
        location = str(entry.get("location") or "")
        kc, cred_result = _fetch_cluster_kubeconfig(
            project,
            bare_name,
            location,
            dns_endpoint=bool(entry.get("_dns_endpoint")),
            run=run,
            timeout=timeout,
        )
        if cred_result.rc != 0:
            _unevaluated_check(
                entry,
                SYSTEM_CRD_WEBHOOK_CHECK,
                SYSTEM_CRD_UNEVALUATED_CREDS.format(
                    cluster=bare_name,
                    error=_stderr_excerpt(cred_result)[:UNEVALUATED_REPORT_MESSAGE_CHARS],
                ),
            )
            continue
        env = {**os.environ, KUBECONFIG_VAR: str(kc)}

        def _paged_step(argv: list[str], *, env: dict | None = None) -> Run:
            now_mono = time.monotonic()
            remaining = int(effective_deadline - now_mono)
            if remaining <= 0:
                if deadline is not None and now_mono >= deadline:
                    msg = budget_reason or SYSTEM_CRD_UNEVALUATED_BUDGET.format(budget=SYSTEM_CRD_WEBHOOK_FLEET_BUDGET_S)
                else:
                    msg = SYSTEM_CRD_UNEVALUATED_CLUSTER_TIMEOUT.format(timeout=SYSTEM_CRD_WEBHOOK_TIMEOUT_S)
                return Run(argv, TIMEOUT_RC, "", msg, 0.0)
            return run(argv, env=env, timeout=remaining)

        parsed, dump_result = paged_dump(SYSTEM_CRD_WEBHOOK_KINDS, run=_paged_step, env=env)
        if parsed is None:
            _unevaluated_check(
                entry,
                SYSTEM_CRD_WEBHOOK_CHECK,
                SYSTEM_CRD_UNEVALUATED_READ.format(
                    error=_stderr_excerpt(dump_result)[:UNEVALUATED_REPORT_MESSAGE_CHARS],
                ),
            )
            continue
        crd_argv = [*CRD_GET_PREFIX, readiness.CAPACITY_BUFFER_CRD_NAME, *CRD_GET_OUTPUT_FLAGS]
        crd_checked = False
        crd_established: bool | None = None
        crd_present = False
        crd_timeout = max(0, int(effective_deadline - time.monotonic()))
        if crd_timeout > 0:
            crd_checked = True
            crd_established, crd_present = _read_capacity_buffer_crd(
                master, run=run, env=env, timeout=crd_timeout, readiness=readiness, argv=crd_argv
            )
        items = parsed.get("items") or []
        hits = readiness.grade_system_crd_webhooks(
            *readiness.split_webhook_items(items),
            crd_established=crd_established,
            crd_present=crd_present,
        )
        if crd_checked:
            cmd_text = SYSTEM_CRD_SUBSHELL_COMMAND_FORMAT.format(
                var=KUBECONFIG_VAR,
                kc=shlex.quote(str(kc)),
                paged=paged_command_text(SYSTEM_CRD_WEBHOOK_KINDS),
                crd=shlex.join(crd_argv),
            )
        else:
            cmd_text = paged_command_text(SYSTEM_CRD_WEBHOOK_KINDS, kubeconfig=kc)
        entry["commands"].append({"check": SYSTEM_CRD_WEBHOOK_CHECK, **_record(cmd_text, dump_result)})
        for hit in hits:
            entry["candidates"].append(
                _emit(
                    SYSTEM_CRD_WEBHOOK_CHECK,
                    {
                        "object": hit["object"],
                        "excerpt": hit["excerpt"],
                        "severity": hit["severity"],
                        "impact": _system_crd_hit_impact(hit, readiness),
                    },
                )
            )


def collect_project(project: str, *, run: RunFn, now: datetime, only: tuple[str, str] | None = None) -> list[dict]:
    """The ten metadata checks over one project: `clusters list`, one
    `get-server-config` per location, and the per-cluster reads. 3.11 is not
    here; `collect_fleet` runs it as a second phase once every project's
    metadata is in, so a reporter can never hold a worker a project is
    waiting for. `only`, a `(location, name)`, is a cluster child's
    (`cluster_record`): the listing is narrowed to that one cluster before
    anything else is read, so the location, region and MIG reads are its own."""
    argv = ["gcloud", "container", "clusters", "list", "--project", project, "--format", "json"]
    parsed, result = run_and_gate(argv, run=run)
    if parsed is None:
        if any(marker in result.stderr for marker in API_DISABLED_MARKERS):
            log(f"{project}: Kubernetes Engine API is not enabled; no cluster can exist here")
            return []
        log(f"{project}: clusters list gate failed (rc={result.rc}); no clusters known this run")
        # One `project/<p>` entry rather than nothing at all. The manifest is
        # the only record of what the collector managed to read, and a project
        # that drops out of it entirely is indistinguishable from one that
        # holds no clusters -- so cross_check_manifest has nothing to hold the
        # document to, and the run publishes a fleet-wide verdict over clusters
        # nobody enumerated. Recorded as `gate-failed`, the loss is a target the
        # document has to account for, and §6 turns that into a coverage gap.
        return [_gate_failed_project(project, f"clusters list rc={result.rc}: {_stderr_excerpt(result)}")]
    parsed = declared_scope.drop_excluded(project, parsed)
    if only is not None:
        parsed = [c for c in parsed if isinstance(c, dict) and ((c.get("location") or c.get("zone") or ""), c.get("name")) == only]
    # rc 0 and a warning that some zones did not answer: the clusters that came
    # back are collected, and the project also gets its `gate-failed` row, the
    # only thing that stops the missing ones reading as absent.
    incomplete = [line.strip() for line in result.stderr.splitlines() if ZONE_TIMEOUT_MARKER in line]
    shortfall = []
    if incomplete:
        detail = " ".join(incomplete)
        log(f"{project}: clusters list returned {len(parsed)} cluster(s) but is incomplete: {detail}")
        shortfall = [_gate_failed_project(project, f"clusters list rc=0 but incomplete: {detail}")]
    clusters_record = _record(shlex.join(argv), result)

    by_location: dict[str, list[dict]] = {}
    for c in parsed:
        by_location.setdefault(c.get("location") or c.get("zone") or "", []).append(c)

    baselines: dict[str, tuple[dict, dict] | None] = {}
    for location in by_location:
        sc_argv = ["gcloud", "container", "get-server-config", "--location", location, "--project", project, "--format", "json"]
        sc_parsed, sc_result = run_and_gate(sc_argv, run=run)
        if sc_parsed is None:
            log(f"{project}/{location}: get-server-config gate failed (rc={sc_result.rc}); master-behind/stale-image-type unavailable there")
            baselines[location] = None
        else:
            baselines[location] = (normalize_server_config(sc_parsed), _record(shlex.join(sc_argv), sc_result))

    # §3.12 regional GCE quotas: fetched once per distinct `(project, region)`
    # holding an auditable Standard cluster, using the shared regional quota
    # helper (`collector_run.fetch_region_quotas`). Best-effort live MIG sizes
    # refine surge counts on autoscaled pools without failing the check if MIG
    # listing is unavailable.
    standard_in_scope = [
        c
        for c in parsed
        if not out_of_scope_reason(c) and not bool((c.get("autopilot") or {}).get("enabled"))
    ]
    standard_regions = sorted(
        {
            region_of(c.get("location") or c.get("zone") or "")
            for c in standard_in_scope
            if region_of(c.get("location") or c.get("zone") or "")
        }
    )
    region_quotas: dict[str, tuple[dict[str, tuple[float, float]] | None, dict | None, str | None]] = {}
    for region in standard_regions:
        q_argv = region_quotas_argv(project, region)
        quotas_list, q_result, q_detail = fetch_region_quotas(project, region, run=run)
        if quotas_list is None:
            reason = UNEVALUATED_SURGE_QUOTA_FAILED_FORMAT.format(region=region, rc=q_result.rc, detail=q_detail)
            log(f"{project}/{region}: {reason}; {SURGE_QUOTA_CHECK} unavailable there")
            region_quotas[region] = (None, None, reason)
        else:
            region_quotas[region] = (index_region_quotas(quotas_list), _record(shlex.join(q_argv), q_result), None)

    mig_sizes: dict[tuple[str, str], int] | None = None
    needs_mig_sizes = any(
        isinstance(p, dict) and bool(p.get("instanceGroupUrls"))
        for c in standard_in_scope
        for p in (c.get("nodePools") or [])
    )
    if needs_mig_sizes and any(q_map is not None for q_map, _, _ in region_quotas.values()):
        mig_argv = [*MIG_LIST_ARGV, PROJECT_FLAG, project, FORMAT_FLAG, MIG_LIST_FORMAT]
        mig_parsed, _ = run_and_gate(mig_argv, run=run)
        if isinstance(mig_parsed, list):
            mig_sizes = parse_mig_sizes(mig_parsed)

    entries = []
    for c in parsed:
        location = c.get("location") or c.get("zone") or ""
        skip_reason = out_of_scope_reason(c)
        if skip_reason:
            log(f"{project}/{c.get('name', '?')}: out of scope — {skip_reason}")
            entries.append(
                {
                    "name": target_name(project, location, c.get("name", "?")),
                    "project": project,
                    "location": location,
                    "autopilot": bool((c.get("autopilot") or {}).get("enabled")),
                    "outcome": OUTCOME_OUT_OF_SCOPE,
                    # The key `cross_check_manifest` renders when it has to
                    # explain why a target could not just be documented, and
                    # the same one the two failure outcomes use. A reader of
                    # the manifest needs the reason wherever it came from.
                    "error": skip_reason,
                }
            )
            continue
        baseline_pair = baselines.get(location)
        baseline = baseline_pair[0] if baseline_pair else None
        slugs, candidates = collect_one_cluster(c, baseline, now=now)
        commands = {slug: clusters_record for slug in slugs}
        if baseline_pair is not None:
            # Both baseline checks read `get-server-config`, so that call is
            # their evidence rather than `clusters list`. Only the ones
            # `collect_one_cluster` judged: a roster the baseline lacked
            # leaves its slug out of `slugs`, and must stay out of `commands`.
            for slug in ("master-behind", "stale-image-type"):
                if slug in commands:
                    commands[slug] = baseline_pair[1]
        # Recorded for every cluster, not only the laggard §3.3 attaches the
        # finding to. Every cluster in `parsed` handed its minor to the spread
        # computation, so the check ran against all of them and the same
        # `clusters list` output is its evidence -- but §6 reads `commands` as
        # the roster of checks that ran, so recording it only on a hit makes a
        # tight fleet indistinguishable from one nobody measured, and every
        # clean run reports a coverage gap it does not have.
        # A master version that does not parse never reaches the computation
        # (`check_fleet_spread` skips it), so the check did not run against
        # that cluster. A cluster mid-upgrade is skipped too, by §3's
        # suppression gate: that is the check's judgement on it, so it keeps
        # the slug, as a reconciling pool keeps `pool-skew`'s.
        if parse_version(c.get("currentMasterVersion") or "") is not None:
            commands["fleet-spread"] = clusters_record
        is_autopilot = bool((c.get("autopilot") or {}).get("enabled"))
        not_applicable_checks: list[dict] = []
        unevaluated_checks: list[dict] = []
        surge_quota_notes: list[str] = []
        if is_autopilot:
            not_applicable_checks.append({"check": SURGE_QUOTA_CHECK, "reason": AUTOPILOT_SURGE_QUOTA_NA_REASON})
        else:
            region = region_of(location)
            if not region:
                unevaluated_checks.append({"check": SURGE_QUOTA_CHECK, "reason": UNEVALUATED_SURGE_QUOTA_NO_REGION})
            else:
                q_map, q_record, q_error = region_quotas.get(region, (None, None, UNEVALUATED_SURGE_QUOTA_NO_REGION))
                if q_map is None or q_record is None:
                    unevaluated_checks.append({"check": SURGE_QUOTA_CHECK, "reason": q_error or UNEVALUATED_SURGE_QUOTA_NO_REGION})
                else:
                    commands[SURGE_QUOTA_CHECK] = q_record
                    for hit in check_surge_quota(c, q_map, region=region, mig_sizes=mig_sizes, notes_out=surge_quota_notes):
                        candidates.append(_emit(SURGE_QUOTA_CHECK, hit))
        entry = {
            "name": target_name(project, location, c["name"]),
            "project": project,
            "location": location,
            "autopilot": is_autopilot,
            "outcome": OUTCOME_COLLECTED,
            "commands": [{"check": slug, **record} for slug, record in commands.items()],
            "candidates": candidates,
            # `_bare_name`, `_master_version` and `_status` are consumed and
            # removed by `attach_fleet_spread`, which needs every
            # audited cluster's minor and cannot get it from one project's
            # worker. Underscored so a leak shows up as an unknown manifest key
            # rather than as plausible data.
            "_bare_name": c["name"],
            "_master_version": c.get("currentMasterVersion") or "",
            "_status": c.get("status") or "",
            # Consumed by `collect_upgrade_blocked`: a cluster mid-upgrade is
            # declared with the in-flight reason, not the not-behind one.
            "_in_flight": _any_upgrade_in_flight(c),
            # Consumed by `collect_upgrade_blocked`: a static cluster whose only
            # lag is a pool ahead of its control plane is declared from this and
            # `_due` before any reporter run.
            "_channel": _release_channel(c),
            # Consumed by `collect_system_crd_webhooks`: whether the target
            # crosses GKE 1.35 and whether get-credentials needs --dns-endpoint.
            "_target_version": _channel_target_version(c, baseline),
            "_dns_endpoint": _dns_endpoint_enabled(c),
            # Consumed and removed by `attach_incumbent_topic`, for the same
            # reason `_master_version` is: the fact is fleet-wide and this
            # worker only ever sees one project.
            "_notification_topic": notification_topic(c),
            # GKE's status, kept for the Config Connector read after the sweep
            # (`_status` above is removed before the manifest prints).
            kcc_health.CLUSTER_STATUS_FIELD: c.get("status") or "",
        }
        if not_applicable_checks:
            entry["checks_not_applicable"] = not_applicable_checks
        if unevaluated_checks:
            entry["checks_unevaluated"] = unevaluated_checks
        for note in surge_quota_notes:
            # A note, not `checks_unevaluated`: the check ran on the pool's
            # other quotas, and `regions describe` will never list the
            # family's metric, so a gap would mark every such run partial.
            _append_entry_text(entry, SURGE_QUOTA_NOTES_KEY, note)
        if kcc_health.addon_enabled(c):
            # Read first by the Config Connector read after the sweep.
            entry[kcc_health.ADDON_FIELD] = True
        entries.append(entry)
    return entries + shortfall


def _upgrade_blocked_crashed(project: str, entries: list[dict], exc: BaseException) -> None:
    """3.11 raised for `project`: every collected cluster it had not yet
    disposed of is unevaluated, once. A declaration or a grade the crash left
    behind stands, and no cluster is left without the check in any field."""
    log(f"{project}: upgrade-blocked crashed ({exc!r}); unevaluated on the clusters it had not reached")
    for entry in entries:
        if entry.get("outcome") == OUTCOME_COLLECTED and not _has_disposition(entry):
            _unevaluated(entry, UNEVALUATED_PHASE_CRASHED.format(error=type(exc).__name__), ran=False)


def _system_crd_webhooks_crashed(project: str, entries: list[dict], exc: BaseException) -> None:
    """3.13 raised for `project`: as `_upgrade_blocked_crashed`, for its check."""
    log(f"{project}: {SYSTEM_CRD_WEBHOOK_CHECK} crashed ({exc!r}); unevaluated on the clusters it had not reached")
    for entry in entries:
        if entry.get("outcome") == OUTCOME_COLLECTED and not _has_check_disposition(entry, SYSTEM_CRD_WEBHOOK_CHECK):
            _unevaluated_check(
                entry,
                SYSTEM_CRD_WEBHOOK_CHECK,
                SYSTEM_CRD_UNEVALUATED_PHASE_CRASHED.format(error=type(exc).__name__),
            )


def collect_fleet(project: str | None = None, *, run: RunFn = default_run, max_workers: int | None = None, now: datetime | None = None) -> dict:
    max_workers = max_workers or broker_admission.sweep_width()
    now = now or datetime.now(timezone.utc)
    started_at = time.strftime(TIMESTAMP_FORMAT, time.gmtime())
    started_mono = time.monotonic()
    # The clock for 3.11's budget starts here, before discovery: what the
    # reporters may spend is what is left of the terminal call once the
    # reads the manifest cannot do without have had their turn.
    deadline = started_mono + READINESS_FLEET_BUDGET_S
    webhook_deadline = started_mono + SYSTEM_CRD_WEBHOOK_FLEET_BUDGET_S
    discovery = discover_fleet(project, run=run)
    projects = discovery.projects

    # Three phases, not one per project. The ten metadata checks and 3.12 run
    # for every project first, under no budget, as they did before 3.11 existed;
    # then 3.11 runs over the projects that have a behind cluster, sharing one
    # budget; then 3.13 runs over every project's collected clusters running or
    # targeting GKE >= 1.35, sharing its own budget. Interleaving them put a
    # reporter (up to four minutes) on a worker a later project was queued
    # behind, so on a wide fleet the budget's cost landed on that project's
    # metadata checks rather than on 3.11 or 3.13.
    results: list[list[dict]] = [[] for _ in projects]
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(collect_project, p, run=run, now=now): i for i, p in enumerate(projects)}
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # noqa: BLE001 — see crashed_entries
                results[index] = crashed_entries(projects[index], exc)
        # Phase 2 draws on the one budget `max_workers` projects at a time,
        # in submission order, so the order decides which projects a spent
        # budget skips. Least recently served first (`_last_turn`), a project
        # never served before all of them: a project the budget skipped this
        # week keeps an older stamp than every project that ran, so next week
        # it sorts ahead of them and the skipped tail moves. The stamp each
        # project's turn leaves is the run's instant plus its place in this
        # queue, in seconds, so the projects served in one run keep this
        # run's order next week (a ring over the weeks) rather than falling
        # back to the listing, which would serve the first-listed of them
        # every week. Within a project the clusters rotate the same way
        # (`collect_upgrade_blocked`), each project from its own file.
        order = sorted(range(len(projects)), key=lambda i: _last_turn(projects[i]))
        readiness = {
            pool.submit(collect_upgrade_blocked, projects[i], results[i], run=run, deadline=deadline, now=now + timedelta(seconds=rank)): i
            for rank, i in enumerate(order)
        }
        for future in as_completed(readiness):
            index = readiness[future]
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 -- 3.11 must not cost a project its other ten checks
                _upgrade_blocked_crashed(projects[index], results[index], exc)
        # Phase 3: 3.13 (`upgrade-system-crd-webhook-block`) over every project's
        # collected clusters running or targeting GKE >= 1.35, reusing Phase 2's
        # least-recently-served project order so a tight budget rotates across weeks.
        crd_webhooks = {
            pool.submit(collect_system_crd_webhooks, projects[i], results[i], run=run, deadline=webhook_deadline): i
            for i in order
        }
        for future in as_completed(crd_webhooks):
            index = crd_webhooks[future]
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 -- 3.13 must not cost a project its other twelve checks
                _system_crd_webhooks_crashed(projects[index], results[index], exc)

    entries = [entry for group in results for entry in group]
    enrich_entries_with_diagnosis_insights(entries, run=run, deadline=deadline, max_workers=max_workers)
    attach_fleet_spread(entries)
    attach_incumbent_topic(entries)

    # A `projects list` that failed took the project names with it, so this
    # row stands for every project nobody enumerated -- and for the ones a
    # `--project` run chose not to read. §3.3's spread is then measured across
    # part of the fleet, which is one more reason the run must read as partial.
    if discovery.partial:
        entries.append(
            {
                "name": UNENUMERATED_PROJECTS_TARGET,
                "project": "",
                "location": GLOBAL_LOCATION,
                "outcome": OUTCOME_GATE_FAILED,
                "error": discovery.partial[:ERROR_EXCERPT_CHARS],
            }
        )

    manifest = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": AUDIT_ID,
        "started_at": started_at,
        "finished_at": time.strftime(TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": entries,
    }
    # §1.3: an empty scope is a failure of discovery, not a clean run. The SOP
    # redirects stdout into the manifest without checking the exit status, so
    # this key, not the exit code, is what tells the worker not to publish.
    collected = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    failed = [e for e in entries if e.get("outcome") == OUTCOME_GATE_FAILED and e["name"] != UNENUMERATED_PROJECTS_TARGET]
    out_of_scope = [e for e in entries if e.get("outcome") == OUTCOME_OUT_OF_SCOPE]
    if discovery.error:
        manifest["error"] = discovery.error
    elif failed and not collected:
        # The answering projects may still have listed clusters §1.5 rules
        # out; those entries stay in `clusters`, so the error says so rather
        # than calling the projects empty.
        rest = (
            f"the rest held no auditable cluster ({len(out_of_scope)} out of scope)"
            if out_of_scope
            else "the rest held none"
        )
        manifest["error"] = (
            f"no cluster could be read: {len(failed)} of {len(projects)} project(s) in scope "
            f"failed `clusters list` and {rest}; {failed[0]['name']}: {failed[0]['error']}"
        )[:ERROR_EXCERPT_CHARS]
    return manifest


def candidate_summary(manifest: dict) -> list[str]:
    """The closing stderr lines: how many candidates this run produced, and where.

    `candidates` is nested under each cluster in a manifest too large to scan,
    and nothing else in the run states the number a worker has to account
    for. stderr, because stdout is redirected into the manifest file."""
    clusters = [c for c in manifest.get("clusters") or [] if isinstance(c, dict)]
    collected = [c for c in clusters if c.get("outcome") == OUTCOME_COLLECTED]
    # The unenumerated-projects row stands for projects nobody named, not one
    # project, so it is reported apart rather than counted as one.
    unread = [c for c in clusters if c.get("outcome") == OUTCOME_GATE_FAILED and c.get("name") != UNENUMERATED_PROJECTS_TARGET]
    unenumerated = any(c.get("name") == UNENUMERATED_PROJECTS_TARGET for c in clusters)
    by_check: dict[str, list[str]] = {}
    for c in collected:
        for candidate in c.get("candidates") or []:
            by_check.setdefault(str(candidate.get("check", "")), []).append(str(c.get("name", "")))
    total = sum(len(names) for names in by_check.values())
    head = f"{len(collected)} cluster(s) collected"
    if unread:
        head += f", {len(unread)} project(s) unread"
    if unenumerated:
        head += ", project list incomplete"
    head += f"; {total} candidate(s) to report"
    if not total:
        return [head]
    parts = []
    for check in sorted(by_check):
        names = sorted(by_check[check])
        shown = ", ".join(names[:SUMMARY_MAX_CLUSTER_NAMES])
        if len(names) > SUMMARY_MAX_CLUSTER_NAMES:
            shown += f", and {len(names) - SUMMARY_MAX_CLUSTER_NAMES} more"
        parts.append(f"{check}: {len(names)} ({shown})")
    return [
        head + " -- " + "; ".join(parts),
        "every candidate above is a verified finding to report; a resolved_because for one "
        "contradicts this manifest",
    ]



# --------------------------------------------------------------------------- #
# Profile work: a cluster child's record, the parent's merge and the served
# order (#10293)
# --------------------------------------------------------------------------- #
#
# On the fleet-audit profile no task reads the whole fleet. Each `cluster`
# child runs the sweep's own per-cluster steps for its one cluster, in the
# sweep's order (`cluster_record`): `collect_project` narrowed to it, 3.11's
# one reporter run, 3.13, the DiagnosisInsight enrichment and the Config
# Connector read. It prints one sealed record (`--cluster-record`) on this
# script's own stdout: the entry the sweep would hold for the cluster before
# its two fleet passes, and the private fields those passes read. The parent
# (`--merge-records`) reads nothing from the fleet and prints the sweep's
# manifest, so `audit_report.py precheck` and `finish --manifest-file` read it
# unchanged. It makes the sweep's fleet-wide claims, 3.3's spread and 3.10's
# incumbent topic, only when the scope's cluster set (`--cluster-set`) confirms
# its collected records are every cluster of the run; otherwise 3.3 is
# unevaluated on every row, with the reason, and no hint is added.
# fleet_drift.py's and fleet_stockout.py's splits are the pattern.
#
# The served order is the parent's. A child writes no stamp, and its record
# carries none: only `reporter_started`, whether 3.11 started a reporter run
# for its cluster. The child points the reporter at its own scratch state
# directory, and whatever `last-run.json` it leaves there is ignored. Before
# it delegates, the parent asks `--delegation-order` for its targets oldest
# stamp first, from the `last-run.json` files `start` restored from the
# carry; after the merge it writes each started cluster's stamp back into
# them (`merge_records`), which is what the next carry saves.

CLUSTER_RECORD_KIND = "fleet-patch-cluster-record"
CLUSTER_RECORD_VERSION = 1
# The line a record is printed on starts with this, so a parent finds it in a
# child's result whatever prose surrounds it.
CLUSTER_RECORD_PREFIX = "FLEET_PATCH_RECORD "
# The longest record line a child prints and a parent reads. The gateway cuts
# a child's whole result at 64 KiB, and the record shares that result with the
# child's own prose and the worker's framing, so the line is held to 60 KiB to
# leave room for them (fleet_stockout.RECORD_MAX_CHARS).
RECORD_MAX_CHARS = 60 * 1024
RECORD_TOO_LARGE_ERROR = "record too large"
# `<project>/<location>/<cluster>`, each segment a DNS-1123 label, as
# fleet_drift.RECORD_TARGET holds it.
_RECORD_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
RECORD_TARGET = re.compile(rf"\A(?:[a-z0-9.-]+:)?{_RECORD_LABEL}/{_RECORD_LABEL}/{_RECORD_LABEL}\Z")
# The keys a record holds, besides its digest.
RECORD_KEYS = frozenset({
    "kind", "version", "checks_revision", "target", "project", "error", "entry", "private",
    "reporter_started", "excerpts_dropped", "config_connector_read",
})
# The inputs of the sweep's two fleet passes, as a collected entry's
# underscored fields hold them (`collect_project`). The merge puts them back
# and runs those passes when the scope's cluster set confirms it holds every
# cluster of the run (`merge_records`).
RECORD_PRIVATE_KEYS = ("master_version", "status", "notification_topic", "bare_name")
RECORD_OUTCOMES = frozenset({OUTCOME_COLLECTED, OUTCOME_OUT_OF_SCOPE})
RECORD_COMMAND_KEYS = frozenset({"check", "command", "rc", "duration_s", "output_sha256"})
RECORD_CANDIDATE_KEYS = frozenset({
    "check", "namespace", "object", "severity", "excerpt", "impact", "impact_authoritative", "needs_triage", CORROBORATION_KEY,
})
RECORD_KCC_FIELDS = (kcc_health.UNREADY_FIELD, kcc_health.UNREAD_FIELD, kcc_health.KINDS_READ_FIELD)
RECORD_ENTRY_KEYS = frozenset({
    "name", "project", "location", "autopilot", "outcome", "commands", "candidates", "checks_not_applicable",
    "checks_unevaluated", DIAGNOSIS_INSIGHT_NOTES_KEY, kcc_health.CLUSTER_STATUS_FIELD, kcc_health.ADDON_FIELD, *RECORD_KCC_FIELDS,
})
RECORD_NOT_COLLECTED_ENTRY_KEYS = frozenset({"name", "project", "location", "autopilot", "outcome", "error"})
# One record's private fields reach other clusters' rows when the merge runs
# the fleet passes (3.3's laggard, 3.10's fleet topic), so each is
# held to the shape `collect_project` writes it in, not only to its type, by
# the record_* rules both sides share. The statuses a collected cluster can carry:
# GKE's enum less the ones `out_of_scope_reason` rules out.
RECORD_PRIVATE_STATUSES = frozenset({"", "STATUS_UNSPECIFIED", "RUNNING", "RECONCILING", "DEGRADED"})
# `notification_topic` is `notificationConfig.pubsub.topic` as GKE returns it:
# `projects/<project>/topics/<topic>`, the project as RECORD_TARGET holds one,
# the topic id as Pub/Sub's naming rules allow it (a letter, then 2 to 254 of
# letters, digits and `-_.~+%`).
RECORD_TOPIC = re.compile(rf"\Aprojects/(?:[a-z0-9.-]+:)?{_RECORD_LABEL}/topics/[A-Za-z][A-Za-z0-9\-_.~+%]{{2,254}}\Z")
RECORD_KCC_REASONS = (kcc_health.READ_BY_FLAG, kcc_health.READ_IN_FLIGHT)


# One rule per private field, which the child applies when it writes the
# record (`_private_fields`) and the merge holds the record to
# (`_private_problem`): the child carries a value in its rule's shape, or
# clears it, so a cluster the child collected is never refused for it.
def record_version(version: str) -> str:
    """The master version as a record carries it: as listed when it parses,
    which is exactly when `collect_project` puts `fleet-spread` in `commands`,
    else ""."""
    return version if parse_version(version) is not None else ""


def record_status(status: str) -> str:
    """GKE's status as a record carries it: uppercased, as
    `out_of_scope_reason` reads it, and "" for one outside
    RECORD_PRIVATE_STATUSES. The entry keeps the status as listed
    (`kcc_health.CLUSTER_STATUS_FIELD`); `_private_disagreement` compares it
    through this rule too."""
    status = (status or "").upper()
    return status if status in RECORD_PRIVATE_STATUSES else ""


def record_topic(topic: str) -> str:
    """The notification topic as a record carries it: one RECORD_TOPIC
    reads, else ""."""
    return topic if RECORD_TOPIC.match(topic or "") else ""


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def record_digest(body: dict) -> str:
    """sha256 of a record's canonical JSON, its digest left out."""
    return hashlib.sha256(_canonical({k: v for k, v in body.items() if k != "digest"}).encode()).hexdigest()


def seal_record(body: dict) -> str:
    """The record's line: the prefix, then its canonical JSON with its digest."""
    sealed = dict(body)
    sealed["digest"] = record_digest(body)
    return CLUSTER_RECORD_PREFIX + _canonical(sealed)


def record_lines(text: str) -> list[str]:
    """Each record's JSON in a child's result, found by its prefix."""
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(CLUSTER_RECORD_PREFIX):
            out.append(stripped[len(CLUSTER_RECORD_PREFIX):])
    return out


def _empty_record(project: str, target: str) -> dict:
    return {
        "kind": CLUSTER_RECORD_KIND,
        "version": CLUSTER_RECORD_VERSION,
        "checks_revision": CHECKS_REVISION,
        "target": target,
        "project": project,
        "error": None,
        "entry": None,
        "private": None,
        "reporter_started": False,
        "excerpts_dropped": False,
        "config_connector_read": False,
    }


def _strs(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) for s in value)


def _dicts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(d, dict) for d in value)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# The type of each Config Connector field a record's entry carries.
_RECORD_KCC_VALUES = {
    kcc_health.UNREADY_FIELD: _dicts,
    kcc_health.UNREAD_FIELD: lambda v: isinstance(v, str),
    kcc_health.KINDS_READ_FIELD: _strs,
}


class _NotFinite(ValueError):
    pass


def _refuse_constant(name: str) -> float:
    raise _NotFinite(name)


def parse_record(text: str) -> tuple[dict | None, str, str]:
    """A record line's body, the target it claims, and why it was refused.

    The body is None when the record is refused; the claimed target is "" when
    even that can't be read. Nothing in a refused record is merged."""
    if len(text) > RECORD_MAX_CHARS:
        return None, "", "the record is longer than a child's result can carry"
    try:
        # NaN and Infinity are not JSON, and no collector writes them.
        body = json.loads(text, parse_constant=_refuse_constant)
    except _NotFinite:
        return None, "", "the record holds a number that is not finite"
    except (ValueError, RecursionError):
        return None, "", "the record is not JSON"
    if not isinstance(body, dict):
        return None, "", "the record is not a JSON object"
    target = body.get("target")
    claimed = target if isinstance(target, str) and RECORD_TARGET.match(target) else ""
    if body.get("kind") != CLUSTER_RECORD_KIND or body.get("version") != CLUSTER_RECORD_VERSION:
        return None, claimed, "the record is not a version-1 fleet-patch cluster record"
    if set(body) != RECORD_KEYS | {"digest"}:
        return None, claimed, "the record's keys are not a cluster record's"
    if body.get("digest") != record_digest(body):
        return None, claimed, "the record failed its digest check (changed or cut short on the way)"
    if body["checks_revision"] != CHECKS_REVISION:
        return None, claimed, f"the record was collected by collector revision {str(body['checks_revision'])[:REVISION_DIGEST_CHARS]}, not this one"
    problem = _record_shape_problem(body, claimed)
    if problem:
        return None, claimed, problem
    return body, claimed, ""


def _entry_problem(entry: object, claimed: str, project: str, location: str) -> str:
    """Why a record's entry is not one `collect_project` and the per-cluster
    steps after it would write for `claimed`, or ""."""
    if not isinstance(entry, dict):
        return "the record's entry is not an object"
    if (entry.get("name"), entry.get("project"), entry.get("location")) != (claimed, project, location):
        return "the record's entry is not its target"
    for key in ("autopilot", kcc_health.ADDON_FIELD):
        if key in entry and not isinstance(entry[key], bool):
            return f"the record's entry has a {key} that is not true or false"
    outcome = entry.get("outcome")
    # A list or object isn't hashable, and "in" a set would raise.
    if not (isinstance(outcome, str) and outcome in RECORD_OUTCOMES):
        return "the record's entry has an outcome the collector doesn't give"
    if outcome != OUTCOME_COLLECTED:
        if set(entry) - RECORD_NOT_COLLECTED_ENTRY_KEYS or not isinstance(entry.get("error"), str):
            return "the record's uncollected entry is not the shape the collector gives one"
        return ""
    if set(entry) - RECORD_ENTRY_KEYS:
        return "the record's entry carries fields an entry doesn't"
    candidates, commands = entry.get("candidates"), entry.get("commands")
    if not _dicts(candidates) or not _dicts(commands):
        return "the record's entry has candidates or commands that are not lists of objects"
    for c in candidates:
        if not (isinstance(c.get("check"), str) and c["check"] in IMPACT) or set(c) - RECORD_CANDIDATE_KEYS:
            return "the record's entry has a candidate for no check of this audit"
        if not all(isinstance(c.get(k), str) for k in ("namespace", "object", "severity", "excerpt")):
            return "the record's entry has a candidate whose fields are not text"
        if "impact" in c and not isinstance(c["impact"], str):
            return "the record's entry has a candidate whose fields are not text"
        if c.get("needs_triage") is not None and not isinstance(c["needs_triage"], str):
            return "the record's entry has a candidate whose triage is not text"
        if "impact_authoritative" in c and not isinstance(c["impact_authoritative"], bool):
            return "the record's entry has a candidate whose impact mark is not true or false"
        if CORROBORATION_KEY in c and not isinstance(c[CORROBORATION_KEY], (dict, list)):
            return "the record's entry has a candidate whose corroboration is not the collector's shape"
    for cmd in commands:
        if set(cmd) - RECORD_COMMAND_KEYS or not (isinstance(cmd.get("check"), str) and isinstance(cmd.get("command"), str) and _is_int(cmd.get("rc"))):
            return "the record's entry has a command that is not the collector's shape"
    for key in ("checks_not_applicable", "checks_unevaluated"):
        if key in entry and not (_dicts(entry[key]) and all(isinstance(d.get("check"), str) and isinstance(d.get("reason"), str) for d in entry[key])):
            return f"the record's entry has a {key} that is not a list of checks with reasons"
    for key in (DIAGNOSIS_INSIGHT_NOTES_KEY, kcc_health.CLUSTER_STATUS_FIELD):
        if key in entry and not isinstance(entry[key], str):
            return f"the record's entry has {key} that is not text"
    if not all(_RECORD_KCC_VALUES[k](entry[k]) for k in RECORD_KCC_FIELDS if k in entry):
        return "the record's Config Connector read holds a value of the wrong type"
    return ""


def _private_problem(private: object, collected: bool, name: str) -> str:
    """Why a record's private fields can't go back on its entry, or "". Only
    a collected entry carries them, as only a collected entry is in the
    sweep's fleet passes."""
    if not collected:
        return "" if private is None else "the record's private fields are not the collector's shape"
    if not isinstance(private, dict) or set(private) != set(RECORD_PRIVATE_KEYS):
        return "the record's private fields are not the collector's shape"
    if not all(isinstance(private[key], str) for key in RECORD_PRIVATE_KEYS):
        return "the record's private fields are not text"
    if private["bare_name"] != name:
        return "the record's private fields are not its cluster's"
    if private["master_version"] != record_version(private["master_version"]):
        return "the record's master version is not a GKE version"
    if private["status"] != record_status(private["status"]):
        return "the record's status is not one a collected cluster has"
    if private["notification_topic"] != record_topic(private["notification_topic"]):
        return "the record's notification topic is not a Pub/Sub topic path"
    return ""


def _private_disagreement(private: dict, entry: dict) -> str:
    """Why a collected record's private fields contradict its own entry, or "".
    `collect_project` writes both from one listing, so where the entry holds
    the same fact they agree exactly: the status it keeps for the Config
    Connector read (as `record_status` normalises it), `fleet-spread` in `commands` exactly when the master
    version parses, and no `no-notifications` finding on a cluster that
    publishes upgrade notifications to a topic."""
    disagree = "the record's private fields disagree with its entry"
    if record_status(entry.get(kcc_health.CLUSTER_STATUS_FIELD, "")) != private["status"]:
        return disagree
    if any(c.get("check") == "fleet-spread" for c in entry["commands"]) != bool(private["master_version"]):
        return disagree
    if private["notification_topic"] and any(c.get("check") == "no-notifications" for c in entry["candidates"]):
        return disagree
    return ""


def _record_shape_problem(body: dict, claimed: str) -> str:
    """Why a record whose digest holds can't be merged, or "".

    A digest proves only that the record arrived as some writer sealed it;
    these hold what a record may say about its cluster."""
    if not claimed:
        return "the record names no cluster"
    project, location, name = claimed.split(QUALIFIED_TARGET_SEPARATOR)
    if body["project"] != project:
        return "the record's project is not its target's"
    if body["error"] is not None and not isinstance(body["error"], str):
        return "the record's error is not text"
    for key in ("reporter_started", "excerpts_dropped"):
        if not isinstance(body[key], bool):
            return f"the record's {key} is not true or false"
    entry = body["entry"]
    if entry is None:
        if not body["error"]:
            return "the record holds no cluster and says no reason"
    elif problem := _entry_problem(entry, claimed, project, location):
        return problem
    collected = isinstance(entry, dict) and entry.get("outcome") == OUTCOME_COLLECTED
    if problem := _private_problem(body["private"], collected, name):
        return problem
    if collected and (problem := _private_disagreement(body["private"], entry)):
        return problem
    if body["reporter_started"] and not collected:
        return "the record says a reporter started for a cluster it did not collect"
    read = body["config_connector_read"]
    if not (read is False or (isinstance(read, str) and read in RECORD_KCC_REASONS)):
        return "the record's Config Connector read reason is not one the collector gives"
    return ""


def _gate_failed_cluster(target: str, error: str) -> dict:
    project, location, _ = target.split(QUALIFIED_TARGET_SEPARATOR)
    return {"name": target, "project": project, "location": location, "outcome": OUTCOME_GATE_FAILED, "error": error[:ERROR_EXCERPT_CHARS]}



# The underscored fields the per-cluster steps read and the sweep's
# `attach_fleet_spread` drops; a child drops them once its own steps are done.
_PER_CLUSTER_PRIVATE_FIELDS = ("_in_flight", "_channel", "_target_version", "_dns_endpoint")


def _private_fields(entry: dict) -> dict | None:
    """The inputs of the two fleet passes, taken off a collected entry, or
    None for an entry the passes do not read. The entry is left as the sweep
    prints it once the passes have run: no underscored field."""
    if entry.get("outcome") != OUTCOME_COLLECTED:
        return None
    private = {key: str(entry.pop(f"_{key}", "") or "") for key in RECORD_PRIVATE_KEYS}
    # Each field held to the rule the merge holds it to, cleared or normalised
    # where the merge would refuse it, so the record agrees with its entry: a
    # master version that isn't a GKE version is one `collect_project` leaves
    # `fleet-spread` out of `commands` for, and the record carries none; a
    # status outside the set, or a topic that isn't a topic path, is carried
    # as "" (the status uppercased when it is in the set).
    private["master_version"] = record_version(private["master_version"])
    private["status"] = record_status(private["status"])
    private["notification_topic"] = record_topic(private["notification_topic"])
    for key in _PER_CLUSTER_PRIVATE_FIELDS:
        entry.pop(key, None)
    return private


def cluster_record(
    project: str,
    location: str,
    cluster: str,
    *,
    run: RunFn = default_run,
    now: datetime | None = None,
    config_connector: str | bool = False,
    started: float | None = None,
) -> dict:
    """One cluster's record, for the parent's merge (unsealed: `seal_record`).

    The sweep's own steps for this cluster alone, in the sweep's order:
    `collect_project` narrowed to it, 3.11's one reporter run (`stamp=False`:
    the child writes no `last-run.json`), 3.13, the DiagnosisInsight
    enrichment for its location, and, when `config_connector` is
    `kcc_health.read_reason`'s answer, the Config Connector read `main` makes
    after a sweep. Every step ends inside the child's own budget, measured
    from `started` (`kcc_health.run_deadline`), not the sweep's fleet budgets:
    one cluster has one reporter run, of at most `READINESS_TIMEOUT_S`. A
    cluster the listing does not return, or a project whose listing fails, is
    a record with no entry and the reason."""
    started = time.monotonic() if started is None else started
    now = now or datetime.now(timezone.utc)
    deadline = kcc_health.run_deadline(started)
    target = target_name(project, location, cluster)
    body = _empty_record(project, target)
    body["config_connector_read"] = config_connector
    refused = declared_scope.override_error(project)
    if refused:
        body["error"] = refused[:ERROR_EXCERPT_CHARS]
        return body
    try:
        entries = collect_project(project, run=run, now=now, only=(location, cluster))
    except Exception as exc:  # noqa: BLE001 -- see crashed_entries
        entries = crashed_entries(project, exc)
    mine = [e for e in entries if e.get("name") == target]
    if not mine:
        # The project's own row, when its listing failed or came back short;
        # a zone that did not answer is another cluster's loss when this one
        # came back, and then this branch is not taken.
        lost = next((e for e in entries if e.get("outcome") == OUTCOME_GATE_FAILED), None)
        body["error"] = (lost["error"] if lost else f"`clusters list --project {project}` did not return {location}/{cluster}")[:ERROR_EXCERPT_CHARS]
        return body
    entry = mine[0]
    try:
        body["reporter_started"] = bool(
            collect_upgrade_blocked(
                project, [entry], run=run, deadline=deadline, now=now, stamp=False,
                budget_reason=UNEVALUATED_CHILD_BUDGET_SPENT.format(budget=kcc_health.RUN_DEADLINE_S),
            )
        )
    except Exception as exc:  # noqa: BLE001 -- 3.11 must not cost the cluster its other checks
        _upgrade_blocked_crashed(project, [entry], exc)
    try:
        collect_system_crd_webhooks(
            project, [entry], run=run, deadline=deadline,
            budget_reason=SYSTEM_CRD_UNEVALUATED_CHILD_BUDGET.format(budget=kcc_health.RUN_DEADLINE_S),
        )
    except Exception as exc:  # noqa: BLE001 -- 3.13 must not cost the cluster its other checks
        _system_crd_webhooks_crashed(project, [entry], exc)
    enrich_entries_with_diagnosis_insights([entry], run=run, deadline=deadline, max_workers=1)
    if config_connector:
        kcc_health.annotate_manifest({"clusters": [entry]}, deadline=deadline, mapper=map, kinds=kcc_health.CONTAINER_KINDS)
    body["private"] = _private_fields(entry)
    body["entry"] = entry
    return body


def _fitted_record(body: dict) -> tuple[dict, str]:
    """A record over RECORD_MAX_CHARS cut to fit, and its line. The
    candidates' `excerpt` text goes first, marked `excerpts_dropped`: the
    manifest digest does not read it (manifest_delta.VOLATILE_CANDIDATE_KEYS),
    and the merge restores nothing. Then the cluster's entry, as
    RECORD_TOO_LARGE_ERROR, which the merge reports as the cluster's gap."""
    fits = []
    entry = body["entry"]
    if isinstance(entry, dict) and entry.get("candidates"):
        cut_entry = {**entry, "candidates": [{**c, "excerpt": ""} for c in entry["candidates"]]}
        fits.append({**body, "entry": cut_entry, "excerpts_dropped": True})
    fits.append({**body, "entry": None, "private": None, "reporter_started": False, "excerpts_dropped": False, "error": RECORD_TOO_LARGE_ERROR})
    for candidate in fits:
        line = seal_record(candidate)
        if len(line) <= RECORD_MAX_CHARS:
            return candidate, line
    return fits[-1], seal_record(fits[-1])


def _print_cluster_record(args: argparse.Namespace) -> int:
    """`--cluster-record`: one cluster's record, printed by the process that
    read it, so no file a model writes stands between the read and the line."""
    started = time.monotonic()
    # default_run read here, not bound at definition, so a test's patch holds.
    body = cluster_record(
        args.project, args.location, args.cluster, run=default_run,
        config_connector=kcc_health.read_reason(args.config_connector, AUDIT_ID), started=started,
    )
    line = seal_record(body)
    if len(line) > RECORD_MAX_CHARS:
        log(
            f"WARNING: {body['target']}: the record is {len(line)} characters, over the {RECORD_MAX_CHARS} a "
            f"child's result carries; printing one cut to fit (excerpts first, then the entry)"
        )
        body, line = _fitted_record(body)
    print(line)
    if body["error"]:
        log(f"WARNING: {body['error']}")
        return 1
    return 0



# Without --scope-projects the merge does not know the run's projects: it read
# only the ones its records name, as a sweep run with --project does, and the
# run's own row says so (fleet_stockout.NO_DECLARED_SCOPE_ERROR's rule).
NO_DECLARED_SCOPE_ERROR = (
    "no declared scope (--scope-projects): the merge read only the projects its cluster records name, "
    "so a project with no delegated cluster was not enumerated"
)


def _target_sort_key(target: str) -> tuple[str, ...]:
    return tuple(target.split(QUALIFIED_TARGET_SEPARATOR))


def _merge_scope(project: str | None) -> tuple[str | None, str | None, frozenset[str] | None]:
    """`(error, partial, projects)` for a merge, as `discover_fleet` answers
    them for a sweep, reading nothing: `--project`'s note or refusal, the
    declared scope's unread note or empty error, else NO_DECLARED_SCOPE_ERROR;
    and the projects the run reads, None when its records name them."""
    if project:
        refused = declared_scope.override_error(project)
        if refused:
            return refused, None, frozenset()
        return None, SCOPED_RUN_NOTE.format(project=project), frozenset({project})
    if declared_scope.declared:
        if not declared_scope.projects:
            return declared_scope.empty_error(), None, frozenset()
        return None, declared_scope.note(), frozenset(declared_scope.projects)
    return None, NO_DECLARED_SCOPE_ERROR, None


def _read_results(results: list[tuple[str, str]]) -> tuple[dict[str, dict], dict[str, str], list[str]]:
    """The records that count, by target; why each other target's did not;
    and every target, in the order the parent gave them. A child's result
    counts only when it holds exactly one record, readable and naming the
    cluster the child was delegated."""
    good: dict[str, dict] = {}
    refused: dict[str, str] = {}
    seen: dict[str, None] = {}
    for target, text in results:
        if target in seen:
            refused[target] = "the parent holds two results for this cluster"
            continue
        seen[target] = None
        lines = record_lines(text)
        if not lines:
            refused[target] = "the child's result carried no record"
            continue
        if len(lines) > 1:
            refused[target] = f"the child's result carried {len(lines)} records, not one"
            continue
        try:
            body, claimed, reason = parse_record(lines[0])
        except RecursionError:
            body, claimed, reason = None, "", "the record nests deeper than the merge reads"
        if body is None:
            refused[target] = reason
        elif claimed != target:
            refused[target] = "the child's record names another cluster than the one it was delegated"
        else:
            good[target] = body
    for target in refused:
        good.pop(target, None)
    return good, refused, list(seen)


def _write_back_stamps(good: dict[str, dict], targets: list[str], run_start: datetime) -> None:
    """Stamp each cluster whose good record says 3.11 started a reporter run
    for it: `run_start` plus its place in the delegation order, in seconds,
    as the sweep stamps `now + rank`. The order is recomputed here, by
    `delegation_order` over every target the parent delegated and the same
    scratch, before anything is written, so the stamps do not depend on the
    argv's order. A cluster whose child did not return, was refused, or
    started no reporter keeps its stamp and goes first next run; a project
    with nothing to stamp, or not in this run, is not written. Each project's
    file is written whole and moved into place (`_write_last_run`)."""
    stamps: dict[str, dict[str, str]] = {}
    for rank, target in enumerate(delegation_order(targets)):
        body = good.get(target)
        if body is None or body["reporter_started"] is not True:
            continue
        project, location, name = target.split(QUALIFIED_TARGET_SEPARATOR)
        if project not in stamps:
            stamps[project] = _read_last_run(_state_dir(project), project)
        stamps[project][CLUSTER_SPEC_FORMAT.format(location=location, name=name)] = (run_start + timedelta(seconds=rank)).strftime(LAST_RUN_STAMP_FORMAT)
    for project, project_stamps in stamps.items():
        _write_last_run(_state_dir(project), project, project_stamps)


# The merge's targets are the parent's scope page, which can be stale or
# silently short, so it makes the sweep's fleet-wide claims only when the
# scope's cluster set (`--cluster-set`, cluster_set.py) names no project the
# run doesn't that may hold clusters and confirms the run's good records are every cluster of the
# run's projects (`_fleet_claims_reason`). Otherwise 3.3 is marked
# unevaluated on every collected row with this reason, `{reason}` being
# CLUSTER_SET_REASON_PROJECT_NOT_RUN's or covers_all's (or
# cluster_set.REASON_NO_SET with no set), and `finish` then requires the
# document to name it in `limitations` and refuses it in `checks_run`.
MERGE_FLEET_SPREAD_UNEVALUATED_REASON = (
    "the merge can't confirm it holds every cluster of the fleet, so the fleet's version spread isn't judged: {reason}"
)


def _drop_fleet_pass_output(entry: dict) -> None:
    """Take off a merged row what only the sweep's fleet passes write: a
    `fleet-spread` candidate (`attach_fleet_spread`) and the incumbent-topic
    hint on a `no-notifications` excerpt (`attach_incumbent_topic`). A child
    runs neither pass, so a record carrying either is not the collector's,
    and record validation can't tell: the candidate is for a check of this
    audit, and the hint is text. The merge drops both before it judges, so
    each claim is the merge's own or none."""
    entry["candidates"] = [c for c in entry["candidates"] if c.get("check") != "fleet-spread"]
    for candidate in entry["candidates"]:
        if candidate.get("check") == "no-notifications" and INCUMBENT_TOPIC_HINT in candidate.get("excerpt", ""):
            candidate["excerpt"] = candidate["excerpt"].split(INCUMBENT_TOPIC_HINT, 1)[0]


def _unjudge_fleet_spread(entry: dict, reason: str) -> None:
    """3.3 on a merged row: not run, so out of `commands` (the record carries
    the sweep's `clusters list` evidence for it), no candidate, and in
    `checks_unevaluated` with MERGE_FLEET_SPREAD_UNEVALUATED_REASON for
    `reason`."""
    entry["commands"] = [c for c in entry["commands"] if c.get("check") != "fleet-spread"]
    entry["candidates"] = [c for c in entry["candidates"] if c.get("check") != "fleet-spread"]
    entry.setdefault("checks_unevaluated", []).append(
        {"check": "fleet-spread", "reason": MERGE_FLEET_SPREAD_UNEVALUATED_REASON.format(reason=reason)}
    )


def _exclusions_declared(cs, projects) -> bool:
    """The `excluded_ok` the merge passes the set for `projects`: the sweep
    drops exactly the run's declared exclusions from its listing before it
    reads anything (`declared_scope.drop_excluded`), so a project the set
    lists complete but for its excluded clusters is the whole of what the
    sweep would judge only when each of those is one the run declares. A set
    excluding any other cluster is refused (REASON_EXCLUDED): the sweep would
    judge that cluster, and no child collected it. A set without the
    excludedNamed marker may have lost its excluded pairs to an older worker,
    so none showing proves nothing: it is refused too
    (REASON_EXCLUSIONS_UNKNOWN). One rule for the run's projects and the
    ones it leaves out, so the two can't drift."""
    return cs.excluded_named and all(
        (project, location, name) in declared_scope.excluded_clusters
        for project in projects
        for location, name in cs.status(project, excluded_ok=True).excluded
    )


def _listed_empty(cs, project: str, now: datetime) -> bool:
    """Whether the set lists `project` complete at `now` with no clusters,
    its excluded ones aside when they are all the run's declared exclusions
    (`_exclusions_declared`): the sweep drops those before reading, so it
    has no rows for the project either."""
    st = cs.status(project, now=now, excluded_ok=_exclusions_declared(cs, (project,)))
    return st.complete and not st.clusters


def _fleet_claims_reason(entries: list[dict], run_projects: frozenset[str], cs, now: datetime) -> str:
    """Why the merge can't make the sweep's fleet-wide claims over
    `entries`, or "" when it can, at `now` (the run's start). No set is
    cluster_set.REASON_NO_SET. A set naming a project outside `run_projects`
    is CLUSTER_SET_REASON_PROJECT_NOT_RUN for the smallest such: covers_all
    checks only the projects it is given, and `run_projects` can come from a
    short scope page. Except a project the set lists complete (its status at
    `now`) with no clusters: the delegate page omits such a project, and it
    has nothing for 3.3 or the topic hint to judge, as the sweep's fleet
    passes see no rows for it. So too one whose only clusters are excluded,
    when the set carries the excludedNamed marker and the run declares each
    of them excluded (`_exclusions_declared`, the same rule covers_all gets
    for the run's projects): the sweep drops them unread. An unmarked set or
    an exclusion the run doesn't declare, like an incomplete or notCarried
    project, may hide clusters, so it still refuses. Otherwise covers_all's answer over `run_projects` for
    the (location, name) of each row from a good record, by project: a
    collected row, or an out-of-scope one (PROVISIONING, STOPPING, ERROR),
    which the sweep's 3.3 leaves out too, so it is present, not missing. A
    gate-failed row is no evidence. The passes themselves read collected
    rows alone."""
    if cs is None:
        return CLUSTER_SET_REASON_NO_SET
    not_run = {p for p in cs.projects - run_projects if not _listed_empty(cs, p, now)}
    if not_run:
        return CLUSTER_SET_REASON_PROJECT_NOT_RUN.format(project=min(not_run))
    present: dict[str, list[tuple[str, str]]] = {}
    for entry in entries:
        if entry.get("outcome") in RECORD_OUTCOMES:
            _, location, name = entry["name"].split(QUALIFIED_TARGET_SEPARATOR)
            present.setdefault(entry["project"], []).append((location, name))
    excluded_ok = _exclusions_declared(cs, run_projects)
    ok, why = cs.covers_all(present, projects=run_projects, now=now, excluded_ok=excluded_ok)
    return "" if ok else why


def merge_records(
    results: list[tuple[str, str]],
    *,
    project: str | None = None,
    run_start: datetime | None = None,
    cluster_set: cluster_set.ClusterSet | None = None,
) -> dict:
    """The manifest a parent writes from its children's records.

    `results` pairs each cluster the parent delegated with that child's result
    text. It reads nothing from the fleet. Anything but one good record for a
    cluster (no record, a refused or cut one, a record for another cluster,
    two records, a second result for the same cluster, one over the size a
    result carries, a record that holds no cluster) makes that cluster a
    `gate-failed` row and touches no other cluster's own checks.

    The two fleet passes `collect_fleet` runs after its sweep, 3.3's spread
    and 3.10's incumbent topic, run only when `cluster_set` (the scope's set,
    `cluster_set.load`) names no project outside the run's (`--project`, the
    declared scope, else the projects the records name) and covers every
    project of the run with a good record (collected, or out of scope, which
    3.3 leaves out) from each listed cluster, as of `run_start`
    (`_fleet_claims_reason`): each collected row's private fields go back on
    it and the passes take them off again, so the merge makes the sweep's
    claims. Otherwise, with no set too, 3.3 is unevaluated on every collected
    row with that reason (`_unjudge_fleet_spread`) and no topic hint is
    added. On both paths any output of those passes a child's record
    carries is dropped first (`_drop_fleet_pass_output`). The clusters are ordered by
    project, location and name, so two merges of the same records are the
    same in any order; the scope row is the sweep's (`_merge_scope`).

    It then writes the served order back into this scratch's `last-run.json`
    files, from `run_start` (the parent's own start; the merge's when none
    is given): `_write_back_stamps`. Only a merge writes stamps, so a run
    whose merge never ran leaves every cluster its old one."""
    run_start = run_start or datetime.now(timezone.utc)
    started_at = time.strftime(TIMESTAMP_FORMAT, time.gmtime())
    error, partial, projects = _merge_scope(project)
    if projects is not None:
        # The sweep reads no project outside --project or the declared scope,
        # so a record for one is neither merged nor stamped, and leaves no row.
        outside = [t for t, _ in results if t.split(QUALIFIED_TARGET_SEPARATOR)[0] not in projects]
        if outside and not error:
            log(f"WARNING: not merged, outside this run's projects: {', '.join(sorted(dict.fromkeys(outside)))}")
        results = [(t, text) for t, text in results if t.split(QUALIFIED_TARGET_SEPARATOR)[0] in projects]
    if declared_scope.excluded_clusters:
        # --scope-exclude-clusters: the sweep drops these from its listing
        # before reading anything (`declared_scope.drop_excluded`), so they
        # have no row; the merge leaves out their targets and records alike,
        # and stamps nothing for them.
        excluded = [t for t, _ in results if tuple(t.split(QUALIFIED_TARGET_SEPARATOR)) in declared_scope.excluded_clusters]
        if excluded:
            log(f"not merged, excluded by --scope-exclude-clusters: {', '.join(sorted(dict.fromkeys(excluded)))}")
        results = [(t, text) for t, text in results if tuple(t.split(QUALIFIED_TARGET_SEPARATOR)) not in declared_scope.excluded_clusters]
    good, refused, targets = _read_results(results)
    entries: list[dict] = []
    privates: list[tuple[dict, dict]] = []
    for target in sorted(targets, key=_target_sort_key):
        body = good.get(target)
        if body is None:
            entries.append(_gate_failed_cluster(target, refused[target]))
        elif body["entry"] is None:
            entries.append(_gate_failed_cluster(target, body["error"]))
        else:
            entry = json.loads(json.dumps(body["entry"]))
            if entry.get("outcome") == OUTCOME_COLLECTED:
                privates.append((entry, body["private"]))
            entries.append(entry)
    run_projects = projects if projects is not None else frozenset(t.split(QUALIFIED_TARGET_SEPARATOR)[0] for t in targets)
    why = _fleet_claims_reason(entries, run_projects, cluster_set, run_start)
    if why:
        # No 3.10 hint either: the incumbent topic is a claim about the rest
        # of the fleet, which the merge can't confirm it holds, and no hint is
        # no claim (§3.10's naming rule stands, as on a fleet nobody has
        # enrolled).
        for entry, _ in privates:
            _drop_fleet_pass_output(entry)
            _unjudge_fleet_spread(entry, why)
    else:
        # Every cluster of the run is here: each row gets back the fields
        # its child took off (`_private_fields`), held to the collector's
        # shape by `_private_problem`, and the sweep's two passes read and
        # remove them, so no underscored field reaches the manifest.
        for entry, private in privates:
            _drop_fleet_pass_output(entry)
            for key in RECORD_PRIVATE_KEYS:
                entry[f"_{key}"] = private[key]
        attach_fleet_spread(entries)
        attach_incumbent_topic(entries)
    if partial:
        entries.append(
            {
                "name": UNENUMERATED_PROJECTS_TARGET,
                "project": "",
                "location": GLOBAL_LOCATION,
                "outcome": OUTCOME_GATE_FAILED,
                "error": partial[:ERROR_EXCERPT_CHARS],
            }
        )
    manifest: dict = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": AUDIT_ID,
        "started_at": started_at,
        "finished_at": time.strftime(TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": entries,
    }
    collected = [e for e in entries if e.get("outcome") == OUTCOME_COLLECTED]
    failed = [e for e in entries if e.get("outcome") == OUTCOME_GATE_FAILED and e["name"] != UNENUMERATED_PROJECTS_TARGET]
    if error:
        manifest["error"] = error
    elif failed and not collected:
        manifest["error"] = (
            f"no cluster could be read: {len(failed)} of {len(targets)} delegated cluster(s) had no usable record; "
            f"{failed[0]['name']}: {failed[0]['error']}"
        )[:ERROR_EXCERPT_CHARS]
    # Why the run read Config Connector, as the sweep's one `read_reason`: a
    # child that did not read makes it a run that did not, so the stamp never
    # claims a read some cluster lacks; children that read for different
    # reasons give the first in order.
    reads = [body["config_connector_read"] for body in good.values()]
    manifest[kcc_health.READ_STAMP_FIELD] = False if not reads or not all(reads) else sorted(set(reads))[0]
    if not error:
        _write_back_stamps(good, targets, run_start)
    return manifest



def delegation_order(targets: list[str]) -> list[str]:
    """`targets` (`<project>/<location>/<name>`) least recently served first,
    from each project's `last-run.json` in this run's scratch (`start` restored
    them from the carry). This is a per-cluster order, not the sweep's
    two-level one (projects by `_last_turn`, then clusters within each): the
    key is the cluster's own stamp first, "" when it has none, so a cluster
    never served goes first; its project's newest stamp (`_last_turn`) only
    breaks a tie between equal stamps, the less recently served project
    first; then the names. The parent delegates in this order, and the merge
    recomputes it before it stamps, so the stamps never depend on any argv's
    order."""
    stamps: dict[str, dict[str, str]] = {}
    turns: dict[str, str] = {}

    def key(target: str) -> tuple[str, str, str, str]:
        project, location, name = target.split(QUALIFIED_TARGET_SEPARATOR)
        if project not in stamps:
            stamps[project] = _read_last_run(_state_dir(project), project, log_errors=False)
            turns[project] = max(stamps[project].values(), default="")
        spec = CLUSTER_SPEC_FORMAT.format(location=location, name=name)
        return (stamps[project].get(spec, ""), turns[project], project, spec)

    return sorted(dict.fromkeys(targets), key=key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", help="single project to audit (on an install with a declared scope, one the fleet_scope tool lists, passed with its collector_args); omit to sweep --scope-projects when given, else run §1's project discovery")
    fleet_scope_args.add_scope_arguments(parser)
    kcc_health.add_flag(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cluster-record", action="store_true", help="profile work: read the one cluster --project, --location and --cluster name and print its record for the parent's merge, instead of a manifest")
    mode.add_argument("--merge-records", nargs="+", metavar="PROJECT/LOCATION/CLUSTER=FILE", help="profile work: read nothing from the fleet; merge the children's results, each a cluster the parent delegated and the file holding that child's result, print the manifest, and stamp each cluster whose child started a reporter run in this scratch's last-run.json")
    mode.add_argument("--delegation-order", nargs="+", metavar="PROJECT/LOCATION/CLUSTER", help="profile work: print these clusters least recently served first, one a line, from this scratch's last-run.json files: the order the parent delegates them in")
    parser.add_argument("--location", help="with --cluster-record: the cluster's location")
    parser.add_argument("--cluster", help="with --cluster-record: the cluster's name")
    parser.add_argument("--run-start", help="with --merge-records: the parent's start, YYYY-MM-DDTHH:MM:SSZ in UTC, that the stamps it writes count from; default the merge's own start")
    cluster_set.add_argument(parser)
    args = parser.parse_args(argv)
    if args.cluster_record and not (args.project and args.location and args.cluster):
        parser.error("--cluster-record needs --project, --location and --cluster")
    if (args.location or args.cluster) and not args.cluster_record:
        parser.error("--location and --cluster go with --cluster-record")
    if args.run_start is not None and not args.merge_records:
        parser.error("--run-start goes with --merge-records")
    if args.cluster_set is not None and not args.merge_records:
        parser.error("--cluster-set goes with --merge-records: only the merge makes the fleet-wide claims")
    run_start = None
    if args.run_start is not None:
        try:
            run_start = datetime.strptime(args.run_start, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
        except ValueError:
            parser.error(f"--run-start takes YYYY-MM-DDTHH:MM:SSZ in UTC, not {args.run_start!r}")
    if (args.merge_records or args.delegation_order) and args.config_connector:
        parser.error(f"{kcc_health.FLAG} goes with the sweep or --cluster-record: each child makes its own cluster's read")
    if args.delegation_order and args.project:
        parser.error("--delegation-order reads no project: its targets name their clusters")
    for target in args.delegation_order or ():
        if not RECORD_TARGET.match(target):
            parser.error(f"--delegation-order takes PROJECT/LOCATION/CLUSTER, not {target!r}")
    merge_pairs = []
    for pair in args.merge_records or ():
        target, sep, path = pair.partition("=")
        if not sep or not path or not RECORD_TARGET.match(target):
            parser.error(f"--merge-records takes PROJECT/LOCATION/CLUSTER=FILE, not {pair!r}")
        merge_pairs.append((target, path))
    declared_scope.set(args.scope_projects, args.scope_unread, args.scope_exclude_clusters)
    if args.cluster_record:
        return _print_cluster_record(args)
    if args.delegation_order:
        for target in delegation_order(args.delegation_order):
            print(target)
        return 0
    if args.merge_records:
        results = []
        for target, path in merge_pairs:
            try:
                text = Path(path).read_text(errors="replace")
            except OSError as exc:
                log(f"WARNING: {path}: {exc}")
                text = ""
            results.append((target, text))
        manifest = merge_records(results, project=args.project, run_start=run_start, cluster_set=cluster_set.load(args.cluster_set))
        print(json.dumps(manifest, indent=2))
        if manifest.get("error"):
            log(f"WARNING: {manifest['error']}")
            return 1
        for line in candidate_summary(manifest):
            log(line)
        return 0
    # The Config Connector reads below end inside a budget measured from here.
    started = time.monotonic()
    manifest = collect_fleet(args.project)
    # With `--config-connector` (`kcc_health.FLAG`), which the SOP command
    # passes, or while an audit run of this stream is in flight, so the read
    # does not depend on the model copying the flag; a chat fleet question
    # with no run in flight does not read. The manifest says which
    # (`kcc_health.READ_STAMP_FIELD`).
    reason = kcc_health.read_reason(args.config_connector, AUDIT_ID)
    manifest[kcc_health.READ_STAMP_FIELD] = reason
    if reason:
        # After the sweep, in a new pool of the sweep's size: a credential fetch
        # and one Config Connector read per collected cluster (discovery, then paged
        # list requests per container kind, `kcc_health.CONTAINER_KINDS`,
        # `kcc_health.read_objects`), as `kcc_unready` or
        # `kcc_unread` on its entry. The reads end inside the collector's time
        # budget (`kcc_health.RUN_DEADLINE_S`), so the manifest always prints.
        with ThreadPoolExecutor(max_workers=broker_admission.sweep_width()) as pool:
            kcc_health.annotate_manifest(
                manifest, deadline=kcc_health.run_deadline(started), mapper=pool.map, kinds=kcc_health.CONTAINER_KINDS
            )
    print(json.dumps(manifest, indent=2))
    if manifest.get("error"):
        log(f"WARNING: {manifest['error']}")
        return 1
    for line in candidate_summary(manifest):
        log(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
