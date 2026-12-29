#!/usr/bin/env python3
# cluster_agent_reconcile.py - Reconcile Cluster Agent profiles with the live GKE fleet.
#
# Cluster Agents are Hermes profiles on the data PVC ($HERMES_HOME/profiles/<name>), one per
# managed GKE cluster, each stamped with a `cluster_identity` block in its config.yaml.
#
# Policy: **every cluster in every project in scope gets a Cluster Agent profile**, including
# the management cluster where kube-agents itself runs. The scope is the management project
# alone unless the PlatformAgent declares `spec.scope` (docs/designs/multi-project-scope.md),
# which the operator renders to the file KUBEAGENTS_SCOPE_FILE names: explicit projects,
# folders and organisations (resolved through Cloud Asset Inventory), Shared VPC hosts and
# Metrics Scopes (each resolved to the projects it reaches, which then list their own
# clusters) to add, project IDs or
# globs to drop, and single clusters (by project, location and name) to leave unmanaged. RECONCILE_EXCLUDE, a bare-name list matched across every project, keeps
# working for one release alongside `exclude.clusters`. Per run this deterministic engine:
#   • CREATE — scaffolds a profile for every cluster in scope that doesn't have one yet;
#   • PRUNE  — deletes a profile whose cluster is *definitively* gone (a NotFound/404 from
#     the GKE API: the relayed `clusters.get`, or `gcloud container clusters describe` on
#     the fallback), whose cluster is excluded (a triple in
#     `spec.scope.exclude.clusters`, or a bare name in RECONCILE_EXCLUDE), or whose project the
#     scope has dropped, under the three conditions `reconcile()` states. Any other error path
#     — auth, network, timeout, quota, an unreadable identity — is treated as "unknown" and
#     the profile is left untouched: we never delete on ambiguity.
#
# The management cluster used to be excluded, identified via the GKE metadata server. It is
# not any more, because an event on that cluster now needs an agent scoped to it like every
# other cluster's does: the triage session runs on the Planning Agent, whose one instruction is
# to delegate it to the profile scoped to the cluster that raised the event
# (session_kv_server.trigger_agent_troubleshooter), so a cluster without a profile is a
# cluster whose alerts have nobody to answer them. Two consequences worth knowing:
#   • the event watcher must not then watch that cluster twice, once through --in-cluster and
#     once through the new profile — buildWatchSet in cmd/k8s-event-watcher/main.go drops the
#     duplicate;
#   • the management cluster's Cluster Agent can read the harness's own namespace with the pod's
#     GSA — not the KSA, since create_profile pins a get-credentials kubeconfig — so how far that
#     reaches is the GSA's permission set: no Secrets on the default read-only roles, and Secrets
#     included on any `custom` set that names an admin role. `spec.scope.exclude.clusters` is
#     the opt-out (RECONCILE_EXCLUDE for one more release), and the security reference is the
#     canonical statement.
#
# It runs as a `no_agent` cron job on the `default`/chat profile's roster
# (agents/chat/defaults/cron/jobs.json), not the Platform Agent's: it belongs to no one profile,
# and that store is the one the gateway's own ticker thread ticks directly. Scripts and the
# profiles PVC are shared pod-wide, so it operates on every profile regardless of which profile
# ticks it — see "This roster is not inert" and "Never put an id on both rosters" in
# agents/platform/cron/README.md for the ticking model and why the id lives on one roster. It is
# resilient (always exit 0 on the cron path) and posts a summary to every configured chat
# platform only when it created or pruned. `--require-create-pass` opts out of that for a caller
# that has to know whether the roster is actually reconciled; the bootstrap scan gate is the only
# one.

import argparse
import fcntl
import fnmatch
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

import credential_proxy_client
import sandbox_exec
import chat_notify
from chat_platforms import enabled_chat_platforms
from cluster_agent_profile import (
    HERMES_BIN,
    RESERVED_PROFILES,  # noqa: F401 - re-exported for callers/tests; used indirectly via list_profiles
    create_profile,
    delete_profile,
    delete_profiles,
    profile_name,
    kubeconfig_landed,
    list_profiles,
    profile_home,
    read_cluster_identity,
)

DESCRIBE_TIMEOUT_SECONDS = 30
# The reconcile notice's kill timeout for `hermes send`; a routed send gets
# at least `a2a notify`'s own bound (chat_notify.subprocess_timeout).
NOTIFY_SEND_TIMEOUT_SECONDS = 30
# The management project as the operator renders it from the CR's harness
# (platformagent_manifests.go, GKE_PROJECT_ID on the agent container).
OPERATOR_PROJECT_ENV = "GKE_PROJECT_ID"
EXTRA_EXCLUDE = {c for c in os.environ.get("RECONCILE_EXCLUDE", "").split(",") if c}

# Where the operator renders spec.scope (platformagent_manifests.go, scopeFileEnvKey). The
# operator renders it on every install, an empty declaration when the CR has no scope, so a
# missing or empty file means the render did not reach this pod (see _load_scope).
SCOPE_FILE_ENV = "KUBEAGENTS_SCOPE_FILE"
# The rendered file says whether the CR carries a scope block at all (see _load_scope).
SCOPE_PRESENT_KEY = "present"
# Whether a declaration is in force this run: the block was read, or the render
# could not be read and the last run that could had one. An install that never
# declared a scope carries nothing on an unreadable tick, and a readable render
# with no block clears it. The audits' reader keys on this one bit.
SCOPE_BOUNDARY_KEY = "boundary"
# The explicit projects an exclude entry dropped this run, by id or by the number
# a Metrics Scope named them by. The audits' reader skips them rather than
# carrying them as unresolved: the reconcile is the one place the by-number
# match can be made, so the reader does not re-implement it.
SCOPE_EXCLUDED_KEY = "excludedProjects"
# The resolved membership, rewritten by every run but --dry-run beside the profiles (design §5). The
# previous run's copy is an input: a project in the resolved set last time and absent now
# is marked `retiring`, and only a project the previous copy marked `retiring` is pruned,
# so a profile the scope never produced is never deleted by it.
SNAPSHOT_FILE = "fleet_scope.json"
RESOLVER_EXPLICIT = "explicit"
# Set when a folder or organisation is declared: containers resolve through Cloud Asset
# Inventory, one call per container (design §4).
RESOLVER_ASSET_INVENTORY = "asset-inventory"
CONTAINER_KINDS = ("folders", "organizations")
# The two phase 3 selectors (design §3, §10 step 3). Neither is a Resource Manager container:
# each resolves at runtime to explicit projects, which then list their own clusters and take
# the phase 1 path, and each is reported in the snapshot's `containers` array under its `via`
# name so a lookup that fails freezes its previous members and holds the scope prune the way
# a container's does (design §4, §7).
SELECTOR_KIND_SHARED_VPC = "sharedVpcHosts"
SELECTOR_KIND_METRICS_SCOPE = "metricsScopes"
SELECTOR_KINDS = (SELECTOR_KIND_SHARED_VPC, SELECTOR_KIND_METRICS_SCOPE)
# A selector value is a project ID, the CRD's pattern. The reconcile re-checks it because the
# Shared VPC host is passed to gcloud as a bare positional, and a value that read as a flag
# would be refused by the broker, or worse, honoured.
_PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
# Shared VPC: `compute shared-vpc list-associated-resources <host>` (the Compute API's
# projects.getXpnResources) names each attached service project with its ID and a type.
XPN_RESOURCES_FORMAT = "json(id,type)"
XPN_RESOURCE_TYPE_PROJECT = "PROJECT"
# What the Compute API answers (HTTP 400) for a project that is not a Shared VPC host. It has
# no service projects, which is a fact about the estate and not a failed lookup: zero members,
# `ok`. Reading it as a failure would hold the scope prune for the whole install, every tick,
# over one misdeclared host.
_NOT_XPN_HOST_MARKER = "is not a shared VPC host project"
# Metrics Scope: `beta monitoring metrics-scopes describe locations/global/metricsScopes/<id>`
# (the verb is on the beta track only, which the credential proxy's gcloud ships) lists the
# monitored projects by project *number*, never by ID, so each is named with
# `projects describe <number>`; a project the account cannot read cannot be named either.
METRICS_SCOPE_NAME_PREFIX = "locations/global/metricsScopes/"
METRICS_SCOPE_FORMAT = "json(name,monitoredProjects)"
_MONITORED_PROJECT_NAME = re.compile(r"^locations/global/metricsScopes/[^/]+/projects/(?P<project>[^/]+)$")
PROJECT_ID_FORMAT = "value(projectId)"
# A snapshot row of a member the run named by number keeps the number, so the next run can
# still name the project when the naming call is refused (no outcome is silent, design §4).
NUMBER_KEY = "number"
# The snapshot's number -> ID map: every pair the naming pass has returned while a selector
# still reports the number, so the tie outlives the project's row, which a project an
# `exclude.projects` number names does not have (`_numbers_memo`).
NUMBERS_KEY = "numbers"
ASSET_TYPE_CLUSTER = "container.googleapis.com/Cluster"
# The two fields the resolver reads, projected so a container of thousands of clusters
# stays far below the credential proxy's output cap; full-fidelity JSON is ~1 KB a row.
ASSET_SEARCH_FORMAT = "json(name,location)"
# The credential proxy's stderr note when it cut a stream at its output cap; the
# shim exits 74 with it, so the note is read before the exit code.
_PROXY_TRUNCATED_MARKER = "truncated"
# Regional clusters render as .../locations/<L>/clusters/<C>, zonal ones as
# .../zones/<Z>/clusters/<C>; a parser written to one shape drops the other (design §4).
_ASSET_NAME = re.compile(r"^//container\.googleapis\.com/projects/(?P<project>[^/]+)/(?:locations|zones)/(?P<location>[^/]+)/clusters/(?P<cluster>[^/]+)$")
# Projects whose per-cluster describe or get-credentials answered 403 this run: a container
# member's outcome starts as `ok` because Asset Inventory listed its clusters without a
# per-project call, and these two calls are what revise it to `denied` (design §4).
_denied_this_run: set[str] = set()
# Same, for a member whose GKE API answered disabled on a per-cluster call (also a 403).
_api_disabled_this_run: set[str] = set()
# The listing phase is bounded: the management project lists first and alone, then the
# containers resolve `workers` at a time, then the explicit projects `workers` at a time,
# and a lookup still running when the listing budget is spent reads unreachable; `workers`
# is fixed at LIST_WORKERS and only the budget is sized from the declared cap
# (`_list_budget_seconds`: LIST_BUDGET_SECONDS per default cap's worth of projects). The
# bootstrap gate runs this script under its own ceiling (bootstrap_scan_gate.py: the listing
# and prune budgets for the declared cap and the profiles on the volume, plus its settle
# time; 390s at the default cap with few profiles) and kills it on expiry
# with nothing written. The listing budget caps the phase at LIST_BUDGET_SECONDS whatever
# hangs, with the rest recorded unlisted, and the gate's 390s ceiling leaves the prune and
# settle time after it. Creates still run in the fixed order.
# A project list or describe goes through the broker's Cloud API relay first (#3703; see
# GKE_READS_HELPER below); this pool is the gcloud fallback, and the path every other
# lookup takes. Each gcloud lookup is a process the credential proxy runs. The pool was sized to the
# four requests the proxy admitted under its child memory budget at the old 1Gi default
# (docs/designs/credential-proxy-child-memory-budget.md §2.2): credential_proxy.py's
# children budget, 832 MiB of the 1 GiB limit after BROKER_RESIDENT_RESERVE_BYTES, over
# one request's cost, 176 MiB (REQUEST_CHILD_MEMORY_RESERVE_BYTES plus
# OUTPUT_COPIES_PER_COMMAND of the 8 MiB output cap). At the 2Gi default the proxy's slot
# cap of eight binds, and it is shared: while this pool lists, kanban workers' commands
# have four slots, and none if stall_watch.py's four-wide pool is listing at the same time. Past the admitted count a lookup queues at the proxy, and one
# still waiting at its 60s admission bound is refused busy and reads unlisted for the tick.
LIST_WORKERS = 4
LIST_TIMEOUT_SECONDS = 120
# The broker bounds one gcloud it runs at 300 s (its `--timeout-seconds` default), so the cap
# above holds one admission wait and part of one run. The shim retries a refusal on its own
# (credential_proxy_client, keeping a retry's admission wait, not its run, inside a deadline the
# caller may shorten), and under this cap a retry would carry past it, where TimeoutExpired
# stands in for the broker's reason. `_run` and scope_publisher's `broker_run` tell the shim the
# cap less the run bound, under which no retry fits, so a refused lookup logs the refusal's text
# at once, as cluster_preflight.sh's calls do.
BROKER_GCLOUD_RUN_SECONDS = 300
SHIM_RETRY_DEADLINE_SECONDS = max(0, LIST_TIMEOUT_SECONDS - BROKER_GCLOUD_RUN_SECONDS)
# The same rule for the two short gcloud hops below the lookups: the describe behind
# `_cluster_exists` (DESCRIBE_TIMEOUT_SECONDS, or the prune budget left) and the gcloud config
# fallback in `_project_source`. Neither cap holds a held refusal's 60 s admission wait, but the
# broker's resource watermark gate refuses at once with a 5 to 30 s Retry-After, and the shim's
# 170 s default admits three or four such waits, so without the deadline a 30 s cap fires inside
# the chain on a high draw and TimeoutExpired stands in for the gate's reason. The describe
# derives the deadline from the cap it is given, so a budget past the run bound would still
# admit what fits.
PROJECT_LOOKUP_TIMEOUT_SECONDS = 30
PROJECT_LOOKUP_SHIM_RETRY_DEADLINE_SECONDS = max(0, PROJECT_LOOKUP_TIMEOUT_SECONDS - BROKER_GCLOUD_RUN_SECONDS)
# 12s per listing at four wide: the per-listing share the 150s budget gave at eight.
LIST_BUDGET_SECONDS = 300
LIST_GRACE_SECONDS = 5
# PRUNE's per-profile `describe` runs under the same bounded map as the listing, with a
# budget of its own, instead of a sequential walk at DESCRIBE_TIMEOUT_SECONDS each: at 200
# profiles the walk was minutes of every hourly tick and a stalled project 30 s per
# cluster in it. The budget is the larger of a floor scaled like the listing's and an
# allowance per describe, the cost of one in a sequential walk: the describes run in the
# sandbox and share its CPU, so the workers shorten a run only as far as that CPU allows
# (on a two-CPU sandbox a round of eight took as long as eight describes in a row), and a
# budget sized per describe is one the parallel map can only finish early, never one that
# cuts a fleet short at the same lexically-last profiles every tick. A describe still
# pending at the deadline reads inconclusive (kept) and is logged.
PRUNE_BUDGET_SECONDS = 60
PRUNE_SECONDS_PER_DESCRIBE = 3
# How many unlisted projects the chat notification names before it counts the rest: a
# container can resolve to thousands of projects, a chat message has a size ceiling, and
# a message the platform drops for its size takes the created/pruned summary with it.
NOTIFY_UNLISTED_LIMIT = 8
# The most profiles one run creates; the rest are deferred to the next run and listed under
# `create_deferred`. The bootstrap gate runs this script under a ceiling
# (RECONCILE_TIMEOUT_SECONDS there), and a fleet whose missing profiles cannot all be
# scaffolded inside it would otherwise be killed mid-run on every tick, leaving half-built
# homes and no progress; under `--require-create-pass` a run that deferred exits
# EXIT_CREATES_DEFERRED so the gate asks again next tick. Only a create that succeeded
# counts: a failed one costs the run its time but not a place in the batch, so a cluster
# sorted behind a hundred failing ones is still attempted, as every cluster was before the
# cap, and a deferral always means the run made its cap's worth of progress. The hourly
# producer takes the same cap, so a scope widening onboards that many clusters an hour. Read
# from the agent container's environment (`spec.deployment.env` carries it); anything but a
# positive integer reads as the default.
MAX_CREATES_PER_RUN_ENV = "BOOTSTRAP_MAX_CREATES_PER_TICK"
MAX_CREATES_PER_RUN_DEFAULT = 100
try:
    MAX_CREATES_PER_RUN = int(os.environ.get(MAX_CREATES_PER_RUN_ENV) or MAX_CREATES_PER_RUN_DEFAULT)
except ValueError:
    MAX_CREATES_PER_RUN = MAX_CREATES_PER_RUN_DEFAULT
if MAX_CREATES_PER_RUN < 1:
    MAX_CREATES_PER_RUN = MAX_CREATES_PER_RUN_DEFAULT
VIA_MANAGEMENT = "management"
VIA_EXPLICIT = "explicit"
# Two caps (design §3): the CRD caps each declared list at 100, and the declared
# `spec.scope.maxProjects` caps the resolved set, the management project included, with this
# as its default and the value a declaration without the key (a render from an operator
# that predates it) is read under. Explicit projects fill it in sorted order after the
# management project; one past the cap reads over-cap, keeps its profiles, and gets no CREATE.
RESOLVED_SET_CAP = 100
SCOPE_MAX_PROJECTS_KEY = "maxProjects"
OUTCOME_OK = "ok"
OUTCOME_DENIED = "denied"
OUTCOME_API_DISABLED = "api-disabled"
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_OVER_CAP = "over-cap"
STATE_IN_SCOPE = "in-scope"
STATE_RETIRING = "retiring"
SNAPSHOT_TMP_SUFFIX = ".tmp"
SNAPSHOT_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# How long a project reached only through a container is kept after the asset index stops
# placing it under one, before the ordinary two-run retire applies. Covers the index's lag
# after a move (minutes to hours, measured) without keeping a deleted project's profiles for
# ever; a project deleted answers 403 to describe, never NotFound, so nothing else retires it.
SECONDS_PER_HOUR = 3600
INDEX_LAG_GRACE_SECONDS = 24 * SECONDS_PER_HOUR
ABSENT_SINCE_KEY = "absentSince"
# How much of an unreadable search row the log quotes.
LOG_ROW_PREVIEW_CHARS = 200
# What gcloud says when the account is not granted in a project, and when the GKE API is
# off there. Anything else is unreachable: the run learned nothing and keeps everything.
_DENIED_MARKERS = ("PERMISSION_DENIED", "403", "does not have permission", "Permission denied")
# The create path reads a narrower set: its exception text also carries the shim's own
# "[Errno 13] Permission denied" on a data-volume or sandbox-directory fault, which is
# not an IAM answer, so only gcloud's 403 wording counts there.
_CREATE_DENIED_MARKERS = ("PERMISSION_DENIED", "code=403", "does not have permission")
_API_DISABLED_MARKERS = ("SERVICE_DISABLED", "accessNotConfigured", "API has not been used",
                         "is not enabled", "has not been enabled")
# gcloud's words for a `clusters list` some locations did not answer (#10388): it still exits
# 0 and lists the clusters it reached, and warns on stderr, "The following zones did not
# respond: us-central1-b, us-east1. List results may be incomplete." (regions are named in
# the same list). The fleet-audit collectors read the same marker (fleet_drift.py's
# ZONE_TIMEOUT_MARKER). The relay's answer carries the API's own `missingZones` instead.
ZONE_TIMEOUT_MARKER = "did not respond"
# A GKE location in that warning, and nothing else: a region, `<area>-<direction><n>`
# (us-central1, europe-west1, northamerica-northeast1, me-central2), or one of its zones, the
# region and `-<letter>` (us-central1-b), each with the optional `u-` prefix of a sovereign or
# universe location (api_policy.GKE_LOCATION). A token of any other shape after the marker, a
# path, a word or the first label of a dotted hostname (container-v1.googleapis.com), is not
# read as a location; a sentence-ending period still ends one.
_LOCATION_IN_WARNING = re.compile(r"(?<![\w./-])(?:u-)?[a-z]+-[a-z]+[0-9]+(?:-[a-z])?(?![\w/-]|\.\w)")


class ClusterListing(tuple):
    """One project's `clusters list` answer. It unpacks as (clusters, outcome), the shape every
    caller reads, and says whether the listing is complete beside that (#10388).

    `missing_locations` is None for a listing every location answered, and otherwise the
    locations that did not, sorted: empty when gcloud said some did not respond but named none
    this could read. The clusters of an incomplete listing are real, so it stays `ok`; only a
    cluster absent from it is unknown, not absent.
    """

    def __new__(cls, clusters, outcome, missing_locations=None):
        listing = super().__new__(cls, (clusters, outcome))
        listing.missing_locations = None if missing_locations is None else tuple(sorted(set(missing_locations)))
        return listing

    def __getnewargs__(self):
        return (self[0], self[1], self.missing_locations)


def _missing_locations(stderr: str | None) -> tuple[str, ...] | None:
    """The locations gcloud's stderr says did not answer, or None when it says none failed.

    Any line with the marker makes the listing incomplete; only location-shaped tokens after
    it are named, so a "did not respond" line that names none is incomplete with () (unknown).
    """
    lines = [line for line in (stderr or "").splitlines() if ZONE_TIMEOUT_MARKER in line]
    if not lines:
        return None
    named: set[str] = set()
    for line in lines:
        _, _, after = line.partition(ZONE_TIMEOUT_MARKER)
        named.update(_LOCATION_IN_WARNING.findall(after))
    return tuple(sorted(named))


# The runner the scope lookups' gcloud goes through (`_run`). None is `sandbox_exec.run`, the
# reconcile's own route through the shell sandbox. The scope publisher (scope_publisher.py), a
# Job with no sandbox, sets its broker runner here before its first lookup. Read at call time,
# so a test that patches `sandbox_exec.run` still reaches the lookups.
COMMAND_RUNNER = None



def _list_budget_seconds(cap: int) -> float:
    """The listing budget for a cap: LIST_BUDGET_SECONDS per default cap's worth of
    projects, rounded up, and never less than LIST_BUDGET_SECONDS. The workers are
    LIST_WORKERS at every cap, so the budget alone grows with it. The bootstrap gate's
    ceiling is this plus the prune budget and its settle time (bootstrap_scan_gate.py)."""
    return LIST_BUDGET_SECONDS * max(1, math.ceil(cap / RESOLVED_SET_CAP))


def _prune_budget_seconds(cap: int, profiles: int = 0) -> float:
    """PRUNE's describe budget: the floor scaled the way the listing budget is, or the
    profiles times the allowance per describe, whichever is larger."""
    scaled = PRUNE_BUDGET_SECONDS * (_list_budget_seconds(cap) / LIST_BUDGET_SECONDS)
    return max(scaled, profiles * PRUNE_SECONDS_PER_DESCRIBE)

def log(msg: str) -> None:
    print(f"[CLUSTER-RECONCILE] {msg}", file=sys.stderr)


def _run_env() -> dict[str, str]:
    """HOME -> /tmp so a subprocess can write on the writable scratch disk.

    For `hermes` only. Every gcloud call in this file goes through
    `sandbox_exec.run`, which runs it in the shell sandbox and builds its own
    environment there — this one carries the agent pod's, including
    `API_SERVER_KEY`, and must not travel over the connection. The scope lookups
    go by way of `_run`, which a caller with no sandbox (scope_publisher.py)
    points at its own runner instead.
    """
    return {**os.environ, "HOME": "/tmp"}


def _run(argv: list[str], *, check: bool, timeout: float):
    """One scope lookup's gcloud, through COMMAND_RUNNER when one is set, else `sandbox_exec.run`
    with the shim told its retry deadline (a COMMAND_RUNNER sets that in its own environment)."""
    if COMMAND_RUNNER is not None:
        return COMMAND_RUNNER(argv, check=check, timeout=timeout)
    return sandbox_exec.run(
        argv, check=check, timeout=timeout,
        remote_env={credential_proxy_client.RETRY_DEADLINE_ENV: str(SHIM_RETRY_DEADLINE_SECONDS)},
    )


def _project_source() -> tuple[str | None, bool]:
    """The management project and whether the answer is authoritative.

    RECONCILE_PROJECT, then the operator's GKE_PROJECT_ID, are authoritative.
    Both are pinned in the managed .env, which the agent cannot outrank from the
    PVC .env (RECONCILE_PROJECT empty, which reads as unset; GKE_PROJECT_ID to
    the harness's value), so a line the agent writes cannot re-point the
    management project and have the scope prune retire the real one. No
    metadata server is asked: the gateway pod reaches none once its Workload
    Identity is gone. A GKE_PROJECT_ID that is a project number is resolved to
    its ID through the broker; if that fails the run is unresolved. The gcloud
    config fallback, reached only with no operator project at all, is not
    authoritative: it answers whatever the broker was bootstrapped with, and the
    reconcile must not read that as the management project having changed.
    """
    operator_project = os.environ.get(OPERATOR_PROJECT_ENV, "").strip()
    if operator_project.isdigit():
        # A harness can carry the project NUMBER (no CRD pattern refuses it).
        # The snapshot records the project ID, so the number is resolved to
        # its ID through the broker rather than used as it stands, which would
        # read as the management project having changed and retire its
        # profiles. The metadata server that used to answer here is closed to
        # the gateway, so without this a numeric harness would leave the
        # management project unresolved on every tick. An ID the scope cannot
        # carry, or a failed lookup, is not an answer.
        resolved, outcome = _project_id_of(operator_project)
        if not (resolved and outcome == OUTCOME_OK):
            # Not even the non-authoritative fallback: the broker's gcloud config
            # was bootstrapped from this same variable, so it would answer the same
            # number, and on a tick with no snapshot to disagree with, the number
            # would stand as the management project and key every profile on it.
            # An unresolved management project skips this run; the next tick asks
            # again.
            return None, False
        operator_project = resolved
    # No metadata rung: this change closes the gateway's route to the metadata
    # server, and the CRD requires spec.harness.projectId, so GKE_PROJECT_ID is
    # always rendered (and pinned in the managed .env, which the agent cannot
    # outrank from the PVC .env).
    p = os.environ.get("RECONCILE_PROJECT") or operator_project
    if p:
        return p, True
    try:
        r = sandbox_exec.run(
            ["gcloud", "config", "get-value", "project"], timeout=PROJECT_LOOKUP_TIMEOUT_SECONDS,
            remote_env={credential_proxy_client.RETRY_DEADLINE_ENV: str(PROJECT_LOOKUP_SHIM_RETRY_DEADLINE_SECONDS)},
        )
        return r.stdout.strip() or None, False
    except Exception:  # noqa: BLE001
        return None, False


def _hermes_home() -> Path:
    """The data volume: profiles, the reconcile lock, and the scope snapshot live here."""
    return Path(os.environ.get("HERMES_HOME", "/opt/data"))


def _classify_list_failure(stderr: str) -> str:
    """Name why a `clusters list` failed, in the design's vocabulary (§4).

    `denied` and `api-disabled` are read off gcloud's stderr; everything else is
    `unreachable`. All three keep existing profiles; the difference is what the
    snapshot tells the operator to fix.
    """
    if any(m in stderr for m in _API_DISABLED_MARKERS):
        return OUTCOME_API_DISABLED
    if any(m in stderr for m in _DENIED_MARKERS):
        return OUTCOME_DENIED
    return OUTCOME_UNREACHABLE


def _bounded_map(lookup, keys: list[str], deadline: float, what: str,
                 workers: int = LIST_WORKERS, budget_seconds: float = LIST_BUDGET_SECONDS,
                 consequence: str = "skipping create for it this run") -> dict:
    """Run `lookup(key, timeout=...)` for every key, `workers` at a time, within the deadline.

    Each worker's own timeout is cut to the budget left when it starts, so no thread
    outlives the run by more than LIST_GRACE_SECONDS: the interpreter joins the pool's
    threads at exit, and a worker still blocked on gcloud would hold the exit code past
    the bootstrap gate's ceiling. A lookup still pending at the deadline reads
    `(None, unreachable)`: no CREATE under it, scope prune off, the run goes on to write
    its snapshot.
    """
    if not keys:
        return {}

    def within_budget(key: str):
        return lookup(key, timeout=max(1.0, min(LIST_TIMEOUT_SECONDS, deadline - time.monotonic())))

    pool = ThreadPoolExecutor(max_workers=min(workers, len(keys)))
    futures = {key: pool.submit(within_budget, key) for key in keys}
    done, _ = wait(futures.values(), timeout=max(0.0, deadline + LIST_GRACE_SECONDS - time.monotonic()))
    results: dict = {}
    for key, future in futures.items():
        if future in done:
            results[key] = future.result()
        else:
            log(f"{what} {key} did not finish within the run's {budget_seconds:g}s budget "
                f"({OUTCOME_UNREACHABLE}; {consequence}).")
            results[key] = (None, OUTCOME_UNREACHABLE)
    pool.shutdown(wait=False, cancel_futures=True)
    return results


def _lookup_group(group: str, timeout: float = LIST_TIMEOUT_SECONDS):
    """One runtime lookup by kind: a container through Asset Inventory, a selector through its API."""
    kind = group.split("/")[0]
    if kind in SELECTOR_KINDS:
        return _resolve_selector(group, timeout=timeout)
    return _search_container(group, timeout=timeout)


def _resolve_groups(groups: list[str], deadline: float, workers: int = LIST_WORKERS,
                    budget_seconds: float = LIST_BUDGET_SECONDS) -> dict[str, tuple]:
    """Resolve every container and selector within the run's listing budget, in one pool.

    A pending one freezes (design §4). Containers and selectors share the pool so a slow
    folder search does not push the selectors past the budget or the other way round.
    """
    return _bounded_map(_lookup_group, groups, deadline, "resolving", workers, budget_seconds)


def _list_projects(projects: list[str], deadline: float, workers: int = LIST_WORKERS,
                   budget_seconds: float = LIST_BUDGET_SECONDS) -> dict[str, tuple[list | None, str]]:
    """List every explicit project within the run's listing budget, `workers` at a time.

    The caller lists the management project first and on its own, at the start of the
    budget, before calling this: its listing decides `create_pass_ran`, and when it
    reaches the sandbox its ssh opens the multiplexed connection the pool then shares.
    """
    if not projects:
        return {}
    listed = _relay_lists(projects, deadline) or {}
    rest = [p for p in projects if p not in listed]
    if rest:
        listed.update(_bounded_map(_list_project, rest, deadline, "listing clusters in", workers, budget_seconds))
    return listed


# The GKE reads through the broker's read-only Cloud API relay (#3703), from one sandbox
# process per batch: `gke_cluster_reads.py` does every list and get as a REST call on the
# shell's token (`api_policy` routes gcp.api.container.clusters-list and -get, projected
# to name, location, status and id). A `gcloud` process per read cost ~2.4 s of the
# sandbox's CPU each; a REST call costs a fraction of that.
#
# gcloud stays the fallback, at two grains. For the rest of the run, when the relay
# itself is unusable: the helper is missing (a sandbox image older than this script)
# or broken, the broker refuses the host (a broker older than the routes) or this
# caller's role, or every read in a batch failed in the relay (no answer from the
# broker, a 401, the broker without its credential). For one
# read, when the broker refused that read alone: a body over its cap, a path its
# table does not take, an answer it could not project, or a read the helper's own
# deadline left unstarted. A version skew between the pods costs speed, never
# correctness.
# The root-owned copy `hermes` may run, never one under /opt/defaults or /opt/data
# (gke_cluster_reads.SANDBOX_GKE_READS; test_gke_cluster_reads holds the two equal).
GKE_READS_HELPER = "/opt/vcs/libexec/platform/gke_cluster_reads.py"
GKE_READS_WORKERS = 16
# The share of a pass's remaining budget a relay batch may spend, so a helper that
# stalls leaves gcloud the rest.
RELAY_BUDGET_SHARE = 0.5
# What the helper's own deadline leaves for the ssh login and the interpreter's start.
RELAY_STARTUP_SECONDS = 3.0
# Below this, a batch is not tried: the helper could not finish a call in it.
RELAY_MIN_BATCH_SECONDS = 2.0
# Refusals about the relay, not one read: the host (a broker older than the routes),
# the caller's role, a handler with no relay. The run uses gcloud from here on.
_RELAY_OFF_CODES = frozenset({"CALLER_ROLE_FORBIDDEN", "API_RELAY_DISABLED"})
_RELAY_OFF_RULES = frozenset({"gcp.api.host", "gcp.api.host-refused"})
# Refusals about one read: that read goes to gcloud, and the batch's others stand.
_RELAY_ROW_CODES = frozenset({"SECURITY_POLICY_BLOCKED", "UPSTREAM_UNEXPECTED", "UPSTREAM_RESPONSE_TOO_LARGE",
                              "UPSTREAM_REDIRECTED"})
# Failures that say the relay cannot serve this caller at all: no HTTP answer from the
# broker, a 401, or the broker without its own credential. One on one row is that read's
# "unknown"; on every row of a batch the run falls back to gcloud. The broker's other
# failure codes (UPSTREAM_TIMEOUT and the rest) are about one call to Google, come only
# after the relay has accepted the read, and stay that read's "unknown" however many
# rows carry them -- the management project is a batch of one.
_RELAY_UNREACHABLE_CODES = frozenset({"RELAY_CREDENTIAL_UNAVAILABLE"})
# A project, location or cluster name the helper may put in a URL path. Anything else
# (a slash, a dot segment, a `?` or `#`, which `requests` would read as the end of the
# path) is read with gcloud instead, so a malformed identity can never be looked up as
# some other cluster.
_RELAY_SEGMENT = re.compile(r"[a-z0-9][a-z0-9.:-]*")
_relay_unusable_this_run = False


def _relayable(*segments: str) -> bool:
    return all(isinstance(x, str) and _RELAY_SEGMENT.fullmatch(x) and ".." not in x for x in segments)


class _RelayUnusable(Exception):
    """The relay answered in a way that says nothing about the clusters; use gcloud."""


class _RowToGcloud(Exception):
    """The broker refused this one read; gcloud reads it instead."""


def _relay_budget(deadline: float) -> tuple[float, float] | None:
    """(seconds to wait for the helper, the helper's own budget), or None to skip the relay.

    The helper's budget sits under the wait by the start-up allowance, and the helper
    starts no call it could not finish inside it, so a slow call is one read's
    "unknown" and the batch comes back whole.
    """
    wait = (deadline - time.monotonic()) * RELAY_BUDGET_SHARE
    if wait < RELAY_MIN_BATCH_SECONDS + RELAY_STARTUP_SECONDS:
        return None
    return wait, wait - RELAY_STARTUP_SECONDS


def _relay_reads(request: dict, timeout: float) -> dict | None:
    """One batch through the sandbox helper, or None when it could not run or answer.

    A helper that ran out of time costs this batch only; one that could not run at all
    (missing, broken, unreadable answer) turns the relay off for the run.
    """
    global _relay_unusable_this_run
    try:
        result = sandbox_exec.run(["python3", GKE_READS_HELPER], stdin=json.dumps(request),
                                  check=True, timeout=timeout)
        answer = json.loads(result.stdout or "")
    except subprocess.TimeoutExpired:
        log(f"the GKE relay helper did not answer within {timeout:.0f}s; using gcloud for this batch.")
        return None
    except subprocess.CalledProcessError as e:
        _relay_unusable_this_run = True
        # CalledProcessError stringifies to just the exit status; the reason is on stderr.
        reason = (e.stderr or "").strip()[-LOG_ROW_PREVIEW_CHARS:] or f"exit status {e.returncode}"
        log(f"the GKE relay helper could not run ({reason}); using gcloud this run.")
        return None
    except Exception as e:  # noqa: BLE001 - any failure means "use gcloud", never a verdict
        _relay_unusable_this_run = True
        log(f"the GKE relay helper could not run ({type(e).__name__}: {str(e)[:LOG_ROW_PREVIEW_CHARS]}); "
            f"using gcloud this run.")
        return None
    if not isinstance(answer, dict):
        _relay_unusable_this_run = True
        log("the GKE relay helper answered something other than a JSON object; using gcloud this run.")
        return None
    return answer


def _google_error_text(error: dict | None) -> str:
    """The Google error's status, reasons and message as one string for the classifier."""
    inner = (error or {}).get("error")
    if not isinstance(inner, dict):
        return json.dumps(error or {})[:LOG_ROW_PREVIEW_CHARS]
    reasons = [d.get("reason", "") for d in inner.get("details") or [] if isinstance(d, dict)]
    reasons += [e.get("reason", "") for e in inner.get("errors") or [] if isinstance(e, dict)]
    return " ".join(str(x) for x in (inner.get("status", ""), inner.get("code", ""), *reasons, inner.get("message", "")))


def _check_relay_answer(row) -> dict:
    if not isinstance(row, dict):
        raise _RelayUnusable("a row that is not an object")
    error = row.get("error")
    if not isinstance(error, dict):
        return row
    code = error.get("code")
    if code in _RELAY_OFF_CODES or (code == "SECURITY_POLICY_BLOCKED" and error.get("rule") in _RELAY_OFF_RULES):
        raise _RelayUnusable(f"the broker answered {code} ({error.get('rule', '')})")
    if code in _RELAY_ROW_CODES:
        raise _RowToGcloud(f"{code} ({error.get('rule', '')})")
    if error.get("skipped"):
        raise _RowToGcloud(f"not started: {error['skipped']}")
    return row


def _transport_failure(row) -> bool:
    if not isinstance(row, dict):
        return False
    error = row.get("error")
    error = error if isinstance(error, dict) else {}
    # A read timeout means the broker took the connection and had not finished within a
    # window the helper chose: that read's "unknown", like the broker's own UPSTREAM_TIMEOUT.
    if error.get("skipped") or error.get("exception") == "ReadTimeout":
        return False
    return not row.get("status") or row.get("status") == 401 or error.get("code") in _RELAY_UNREACHABLE_CODES


def _check_relay_batch(rows: list) -> None:
    """Raise _RelayUnusable when every read in a batch failed in the relay, not at Google."""
    if rows and all(_transport_failure(row) for row in rows):
        raise _RelayUnusable(f"all {len(rows)} read(s) failed in the relay, e.g. status {rows[0].get('status') or 0}: "
                             f"{json.dumps(rows[0].get('error') or {})[:LOG_ROW_PREVIEW_CHARS]}")


def _read_list(project: str, row) -> tuple[list | None, str]:
    """A relayed `clusters.list` answer in `_list_project`'s shape; the API's `missingZones`
    says which locations did not answer."""
    row = _check_relay_answer(row)
    if row.get("status") == 200 and isinstance(row.get("clusters"), list):
        return ClusterListing([(project, name, location) for name, location in row["clusters"]], OUTCOME_OK,
                              _relay_missing_zones(row.get("missingZones")))
    if not row.get("status"):
        log(f"listing clusters in {project} got no HTTP answer ({OUTCOME_UNREACHABLE}; skipping create for it "
            f"this run): {json.dumps(row.get('error') or {})[:LOG_ROW_PREVIEW_CHARS]}")
        return None, OUTCOME_UNREACHABLE
    text = _google_error_text(row.get("error"))
    outcome = _classify_list_failure(text)
    log(f"listing clusters in {project} failed ({outcome}; skipping create for it this run): {text}")
    return None, outcome


def _relay_missing_zones(missing) -> tuple[str, ...] | None:
    """The relay's `missingZones` as `missing_locations`: None when it is absent or empty, the
    zones when it is a list of strings, and () for any other value. The relay said something was
    missing but not readably where, so the listing is incomplete with its locations unknown;
    a string is never split into characters, and a list with a non-string never reads complete."""
    if missing is None:
        return None
    if isinstance(missing, list) and all(isinstance(z, str) for z in missing):
        return tuple(missing) or None
    return ()


def _read_get(project: str, location: str, cluster: str, row) -> bool | None:
    """A relayed `clusters.get` answer as `_cluster_exists` answers: True, False or None.

    False only for the API's own NotFound: a 404 whose body is a Google error with status
    NOT_FOUND. A 404 from anywhere else (the broker, a proxy in between) is unknown.
    """
    row = _check_relay_answer(row)
    status = row.get("status")
    if status == 200:
        return True
    inner = (row.get("error") or {}).get("error")
    if status == 404 and isinstance(inner, dict) and inner.get("status") == "NOT_FOUND":
        return False
    text = _google_error_text(row.get("error"))
    classified = _classify_list_failure(text)
    if classified == OUTCOME_DENIED:
        _denied_this_run.add(project)
    elif classified == OUTCOME_API_DISABLED:
        _api_disabled_this_run.add(project)
    log(f"describe {cluster} ({project}/{location}) through the relay answered {status or 'nothing'} "
        f"(treating as unknown): {text}")
    return None


def _relay_batch(kind: str, keys: dict, request: dict, rows_of, read, deadline: float) -> dict | None:
    """`key -> read(row)` for each key the relay answered, or None to use gcloud for all.

    A key missing from the result is one the broker refused alone, or one the helper's
    deadline left unstarted: the caller reads it with gcloud.
    """
    global _relay_unusable_this_run
    if _relay_unusable_this_run:
        return None
    budget = _relay_budget(deadline)
    if budget is None:
        return None
    wait, helper_budget = budget
    answer = _relay_reads({**request, "workers": GKE_READS_WORKERS, "budget_seconds": helper_budget}, wait)
    if answer is None:
        return None
    try:
        rows = rows_of(answer)
        _check_relay_batch([rows[k] for k in keys.values()])
        out = {}
        for key, row_key in keys.items():
            try:
                out[key] = read(key, rows[row_key])
            except _RowToGcloud as e:
                log(f"the relay refused {kind} {key} alone ({e}); reading it with gcloud.")
        return out
    except (KeyError, TypeError, ValueError, _RelayUnusable) as e:
        _relay_unusable_this_run = True
        log(f"the GKE relay is not usable this run ({type(e).__name__}: {e}); {kind} with gcloud.")
        return None


def _relay_lists(projects: list[str], deadline: float) -> dict[str, tuple[list | None, str]] | None:
    """Each project the relay listed; see `_relay_batch` for what a missing key means."""
    projects = [p for p in projects if _relayable(p)]
    if not projects:
        return {}
    return _relay_batch("listing", {p: p for p in projects}, {"projects": projects},
                        lambda answer: answer["lists"], _read_list, deadline)


def _relay_describes(keys: dict[str, dict], deadline: float) -> dict[str, tuple[bool | None, str]] | None:
    """`name -> (exists, "")` for each identity the relay answered; see `_relay_batch`."""
    if not keys:
        return {}
    triples = {name: (i["project"], i["location"], i["cluster"]) for name, i in keys.items()
               if _relayable(i["project"], i["location"], i["cluster"])}
    if not triples:
        return {}
    return _relay_batch("describing", {name: "/".join(t) for name, t in triples.items()},
                        {"clusters": [list(t) for t in triples.values()]}, lambda answer: answer["gets"],
                        lambda name, row: (_read_get(*triples[name], row), ""), deadline)


def _list_project(project: str, timeout: float = LIST_TIMEOUT_SECONDS) -> tuple[list | None, str]:
    """Every cluster in the project as (project, name, location) tuples, and the outcome.

    `check=True` matters: without it a failed `gcloud` (expired auth, no network,
    revoked permission) returns a non-zero exit with empty stdout, which parses to
    an empty list and is indistinguishable from "this project has no clusters".

    (None, outcome) means the list could not be read; ([], "ok") means the project
    genuinely has no clusters. The caller degrades identically either way — PRUNE
    reads this list only as proof that a cluster exists, and deletes only on a
    NotFound from the cluster's own lookup (`_read_get` through the relay,
    `_cluster_exists` on the gcloud fallback), so a bad list can never delete anything — but
    the outcome is what tells the bootstrap gate, and the snapshot,
    which projects the roster it is about to read actually covers.

    A read answers a `ClusterListing`, whose `missing_locations` names the locations
    gcloud's stderr said did not respond on an exit 0 (#10388): the clusters it lists are
    real, and a cluster in a silent location is simply not on it.
    """
    try:
        r = _run(
            ["gcloud", "container", "clusters", "list", "--project", project,
             "--format=value(name,location)"],
            check=True, timeout=timeout,
        )
    except subprocess.CalledProcessError as e:
        # CalledProcessError stringifies to just the exit status; gcloud puts the
        # actual reason on stderr, which is the only part worth reading.
        stderr = (e.stderr or "").strip()
        outcome = _classify_list_failure(stderr)
        log(f"listing clusters in {project} failed ({outcome}; skipping create for it this run): "
            f"{stderr or e}")
        return None, outcome
    except Exception as e:  # noqa: BLE001 - timeout, gcloud missing, OSError
        log(f"listing clusters in {project} failed (unreachable; skipping create for it this run): {e}")
        return None, OUTCOME_UNREACHABLE
    out = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out.append((project, parts[0], parts[1]))
    return ClusterListing(out, OUTCOME_OK, _missing_locations(r.stderr))


def _empty_scope() -> dict:
    return {"projects": [], "folders": [], "organizations": [], SELECTOR_KIND_SHARED_VPC: [],
            SELECTOR_KIND_METRICS_SCOPE: [], "exclude": {"projects": [], "clusters": []},
            SCOPE_MAX_PROJECTS_KEY: RESOLVED_SET_CAP}


def _cap_of(scope: dict) -> int:
    """The resolved-set cap a declaration carries, or the default."""
    cap = scope.get(SCOPE_MAX_PROJECTS_KEY)
    return cap if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0 else RESOLVED_SET_CAP


def _load_scope() -> tuple[dict, bool, bool, bool, bool]:
    """The declaration the operator rendered: (scope, readable, present, containers_known, selectors_known).

    The operator renders the file on every install, so a missing, empty,
    unparseable or non-object file means the render did not reach this pod (a
    rollback to an operator without the field): not readable, and the caller must
    not run the scope prune, because a declaration that cannot be read must not
    become a declaration that deletes. A file that reads but whose `present` is
    not true means the CR carries no scope block: readable, so a run can still be
    clean, but not a declaration, so a project an earlier block declared is
    carried forward rather than retired. A block can go missing without anyone
    dropping a project, through a write that passed an older operator's webhook;
    the operator who wants the projects gone empties `projects` and keeps the
    block. In both cases the caller creates for the management project alone,
    under the last declaration's exclusions. `containers_known` says whether the
    render carries the `folders` and `organizations` keys at all: a render from an
    operator that predates them (a rollback) declares nothing about containers, so a
    project reached through one is carried, not retired. `selectors_known` says the same
    of the `sharedVpcHosts` and `metricsScopes` keys.
    """
    path = os.environ.get(SCOPE_FILE_ENV)
    if not path:
        # An agent image ahead of its operator: no variable, no render. CREATE under the last
        # declaration's exclusions, and no scope prune, because nothing declared anything.
        log(f"{SCOPE_FILE_ENV} is not set; using the management project alone and skipping the scope prune.")
        return _empty_scope(), False, False, False, False
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError("empty file")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
    except Exception as e:  # noqa: BLE001 - unreadable declaration: fall back, loudly, and prune nothing by scope
        log(f"could not read the scope declaration at {path} ({e}); using the management project "
            "alone and skipping the scope prune this run.")
        return _empty_scope(), False, False, False, False
    containers_known = any(kind in parsed for kind in CONTAINER_KINDS)
    selectors_known = any(kind in parsed for kind in SELECTOR_KINDS)
    if parsed.get(SCOPE_PRESENT_KEY) is not True:
        # No block on the CR (or a render that predates the marker): nothing declared.
        return _empty_scope(), True, False, containers_known, selectors_known
    return _normalize_scope(parsed), True, True, containers_known, selectors_known


def _normalize_scope(parsed: dict) -> dict:
    """A declaration in the file's shape, keeping only the entries of the right type."""
    def strings(value) -> list[str]:
        # A field that is not a list (a scalar, a string) is treated as absent rather than
        # iterated: a string would come apart into characters, an int would abort the run.
        return [p for p in value if isinstance(p, str)] if isinstance(value, list) else []

    scope = _empty_scope()
    scope["projects"] = strings(parsed.get("projects"))
    for kind in CONTAINER_KINDS:
        scope[kind] = [c for c in strings(parsed.get(kind)) if c.isdigit()]
    for kind in SELECTOR_KINDS:
        scope[kind] = []
        for value in strings(parsed.get(kind)):
            if _PROJECT_ID.match(value):
                scope[kind].append(value)
            else:
                log(f"{kind} entry {value!r} is not a project ID; ignored (the CRD refuses it at admission).")
    exclude = parsed.get("exclude") if isinstance(parsed.get("exclude"), dict) else {}
    scope["exclude"]["projects"] = strings(exclude.get("projects"))
    clusters = exclude.get("clusters")
    scope["exclude"]["clusters"] = [
        c for c in (clusters if isinstance(clusters, list) else [])
        if isinstance(c, dict) and all(isinstance(c.get(k), str) for k in ("projectId", "location", "clusterName"))
    ]
    # The cap in force: the key the operator renders from spec.scope.maxProjects; a render
    # without it (an operator that predates the field) and a value that is not a positive
    # integer read as the default, never as no cap.
    scope[SCOPE_MAX_PROJECTS_KEY] = _cap_of(parsed)
    if parsed.get(SCOPE_MAX_PROJECTS_KEY) not in (None, scope[SCOPE_MAX_PROJECTS_KEY]):
        log(f"{SCOPE_MAX_PROJECTS_KEY} {parsed.get(SCOPE_MAX_PROJECTS_KEY)!r} is not a positive integer; "
            f"using the default cap of {RESOLVED_SET_CAP}.")
    return scope


def _previous_boundary(previous: dict | None) -> bool:
    """Whether the last run had a declaration in force: its `boundary` key, else
    (a snapshot from a reconcile that shipped before the key) whether its
    declaration named anything. An install that never declared a scope reads
    False on both forms, so an unreadable tick carries nothing for it."""
    if not isinstance(previous, dict):
        return False
    if isinstance(previous.get(SCOPE_BOUNDARY_KEY), bool):
        return previous[SCOPE_BOUNDARY_KEY]
    last = _previous_declaration(previous)
    return bool(last) and any(last.get(kind) for kind in ("projects", "folders", "organizations", "sharedVpcHosts", "metricsScopes"))


def _previous_declaration(previous: dict | None) -> dict | None:
    """The declaration the last run read, from the snapshot's `declared`, or None.

    A run that cannot read the declaration keeps this one's exclusions: a rollback to an
    operator without the field must not re-onboard a cluster the operator excluded, which
    is the one profile the security page tells a `custom`-role install to keep away.
    """
    if not previous or not isinstance(previous.get("declared"), dict):
        return None
    return _normalize_scope(previous["declared"])


def _excluded_by(project: str, patterns: list[str]) -> str | None:
    """The first `exclude.projects` entry that matches: an ID or a shell-style glob for a project ID,
    the entry itself for a project number.

    A glob is written against IDs (design §3) and is never matched against a number, the handle a
    Metrics Scope names a monitored project by: `*[0-9]*` written to keep numbered sandboxes out
    would otherwise drop every monitored project once a run had named it, while the install path,
    which withholds a grant on an exact entry alone, kept its binding. A project ID starts with a
    letter, so an all-digit value is a number, bare-number key or tied number alike.
    """
    if project.isdigit():
        return project if project in patterns else None
    for pattern in patterns:
        if fnmatch.fnmatchcase(project, pattern):
            return pattern
    return None


def _container_ids(scope: dict) -> list[str]:
    """The declared containers as `folders/<id>` and `organizations/<id>`, sorted by ID."""
    return sorted(f"{kind}/{cid}" for kind in CONTAINER_KINDS for cid in set(scope.get(kind) or []))


def _selector_ids(scope: dict) -> list[str]:
    """The declared selectors as `sharedVpcHosts/<host>` and `metricsScopes/<scope>`, sorted by ID."""
    return sorted(f"{kind}/{sid}" for kind in SELECTOR_KINDS for sid in set(scope.get(kind) or []))


def _is_selector(via: str) -> bool:
    return via.split("/")[0] in SELECTOR_KINDS


def _is_container(via: str) -> bool:
    return via.split("/")[0] in CONTAINER_KINDS


def _parse_asset(asset: dict) -> tuple[str, str, str] | None:
    """(project, cluster, location) from one search-all-resources result, or None.

    The project ID is the segment after `projects/` in the asset name: the `project`
    field carries the project number, which nothing downstream keys on. The location is
    the asset's `location` field when present, else the path segment (design §4).
    """
    if not isinstance(asset, dict):
        return None
    m = _ASSET_NAME.match(str(asset.get("name") or ""))
    if not m:
        return None
    location = asset.get("location") if isinstance(asset.get("location"), str) and asset.get("location") else m.group("location")
    return m.group("project"), m.group("cluster"), location


def _search_container(container: str, timeout: float = LIST_TIMEOUT_SECONDS) -> tuple[dict[str, list[tuple[str, str, str]]] | None, str]:
    """Every GKE cluster under a folder or organisation, grouped by project ID, and the outcome.

    One Cloud Asset Inventory call per container, through the broker (design §4). (None,
    outcome) means the container could not be read; its previous members are then carried
    forward under that outcome by the caller, and the scope prune stays off for the run.
    """
    cmd = ["gcloud", "asset", "search-all-resources", f"--scope={container}",
           f"--asset-types={ASSET_TYPE_CLUSTER}", f"--format={ASSET_SEARCH_FORMAT}"]
    try:
        result = _run(cmd, check=True, timeout=timeout)
        try:
            assets = json.loads(result.stdout or "[]")
        except ValueError as e:
            if _PROXY_TRUNCATED_MARKER in (result.stderr or ""):
                raise ValueError("the credential proxy cut the search output at its cap; the container "
                                 "holds more clusters than one search can return through it") from e
            raise
        if not isinstance(assets, list):
            raise ValueError("asset search did not return a list")
    except subprocess.CalledProcessError as e:
        if _PROXY_TRUNCATED_MARKER in (e.stderr or ""):
            # The shim's exit 74 on a cut reply: the cap, not a failed call.
            log(f"resolving {container} errored ({OUTCOME_UNREACHABLE}; its previous members are carried "
                f"forward): the credential proxy cut the search output at its cap; the container "
                f"holds more clusters than one search can return through it")
            return None, OUTCOME_UNREACHABLE
        outcome = _classify_list_failure(e.stderr or "")
        log(f"resolving {container} through Cloud Asset Inventory failed ({outcome}; its previous "
            f"members are carried forward, no CREATE under them): {(e.stderr or '').strip()}")
        return None, outcome
    except subprocess.TimeoutExpired:
        log(f"resolving {container} timed out ({OUTCOME_UNREACHABLE}); its previous members are carried forward.")
        return None, OUTCOME_UNREACHABLE
    except Exception as e:  # noqa: BLE001 - a failed lookup is never a resolved-empty container
        log(f"resolving {container} errored ({OUTCOME_UNREACHABLE}; its previous members are carried forward): {e}")
        return None, OUTCOME_UNREACHABLE
    members: dict[str, list[tuple[str, str, str]]] = {}
    for asset in assets:
        triple = _parse_asset(asset)
        if triple is None:
            # The search is filtered to one asset type, so a row this parser cannot read is
            # not a foreign asset to skip but a shape this run does not know (a name format
            # change, a projection that dropped `name`). Reading it as "no clusters" would
            # retire every member a day later while the container reported healthy; a
            # failed lookup freezes instead (design §4).
            log(f"resolving {container}: a search row has a shape this run cannot read "
                f"({str(asset)[:LOG_ROW_PREVIEW_CHARS]!r}); {OUTCOME_UNREACHABLE}, its previous members are carried forward.")
            return None, OUTCOME_UNREACHABLE
        members.setdefault(triple[0], []).append(triple)
    return members, OUTCOME_OK


def _resolve_selector(selector: str, timeout: float = LIST_TIMEOUT_SECONDS) -> tuple[list[str] | None, str]:
    """The projects a Shared VPC host or Metrics Scope reaches, as gcloud names them, and the outcome.

    One call per selector, through the broker (design §10 step 3). A Shared VPC host's
    service projects come back by ID; a Metrics Scope's monitored projects come back by
    project number, which `_selector_members` names afterwards. (None, outcome) means the
    selector could not be read: its previous members are then carried forward under that
    outcome by the caller, and the scope prune stays off for the run, exactly as for a
    container whose search failed.
    """
    kind, _, value = selector.partition("/")
    if kind == SELECTOR_KIND_SHARED_VPC:
        cmd = ["gcloud", "compute", "shared-vpc", "list-associated-resources", value,
               f"--format={XPN_RESOURCES_FORMAT}"]
    else:
        cmd = ["gcloud", "beta", "monitoring", "metrics-scopes", "describe",
               f"{METRICS_SCOPE_NAME_PREFIX}{value}", f"--format={METRICS_SCOPE_FORMAT}"]
    try:
        result = _run(cmd, check=True, timeout=timeout)
        parsed = json.loads(result.stdout or "null")
        members = (_xpn_members(parsed) if kind == SELECTOR_KIND_SHARED_VPC
                   else _monitored_members(parsed))
    except subprocess.CalledProcessError as e:
        stderr = e.stderr or ""
        if kind == SELECTOR_KIND_SHARED_VPC and _NOT_XPN_HOST_MARKER in stderr:
            log(f"{selector}: {value} is not a Shared VPC host project, so it has no service projects; "
                "resolved to no members. Name the project in spec.scope.projects if its own clusters are wanted.")
            return [], OUTCOME_OK
        outcome = _classify_list_failure(stderr)
        log(f"resolving {selector} failed ({outcome}; its previous members are carried forward, "
            f"no CREATE under them): {stderr.strip()}")
        return None, outcome
    except subprocess.TimeoutExpired:
        log(f"resolving {selector} timed out ({OUTCOME_UNREACHABLE}); its previous members are carried forward.")
        return None, OUTCOME_UNREACHABLE
    except Exception as e:  # noqa: BLE001 - a failed lookup is never a resolved-empty selector
        log(f"resolving {selector} errored ({OUTCOME_UNREACHABLE}; its previous members are carried forward): {e}")
        return None, OUTCOME_UNREACHABLE
    return sorted(set(members)), OUTCOME_OK


def _xpn_members(parsed) -> list[str]:
    """Service project IDs from `list-associated-resources` output; raises on a shape this run cannot read."""
    if not isinstance(parsed, list):
        raise ValueError("list-associated-resources did not return a list")
    members = []
    for row in parsed:
        # The API's other resource type is unspecified and names no project; a row with no
        # readable id or type is a shape this run does not know, and reading it as "no
        # project" would retire a member two runs later while the selector read `ok`.
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("type"), str):
            raise ValueError(f"a row has a shape this run cannot read: {str(row)[:LOG_ROW_PREVIEW_CHARS]!r}")
        if row["type"] == XPN_RESOURCE_TYPE_PROJECT:
            members.append(row["id"])
    return members


def _monitored_members(parsed) -> list[str]:
    """Monitored project numbers (or IDs) from a `metrics-scopes describe`; raises on an unknown shape."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("monitoredProjects", []), list):
        raise ValueError("metrics-scopes describe did not return a metrics scope")
    members = []
    for row in parsed.get("monitoredProjects", []):
        match = _MONITORED_PROJECT_NAME.match(row.get("name", "")) if isinstance(row, dict) else None
        if match is None:
            raise ValueError(f"a monitored project has a shape this run cannot read: {str(row)[:LOG_ROW_PREVIEW_CHARS]!r}")
        members.append(match.group("project"))
    return members


def _project_id_of(number: str, timeout: float = LIST_TIMEOUT_SECONDS) -> tuple[str | None, str]:
    """The project ID behind a project number, through the broker, and the outcome.

    `projects describe` needs `resourcemanager.projects.get`, which every read role the scope
    binds carries, so under the default set a monitored project the account cannot name is one
    it holds no role in: the same `denied` its listing would have read. An answer the scope
    model cannot carry (a legacy domain-scoped `example.com:name` ID, with a `:` no exclusion,
    profile name or declared value can carry) is returned as it came, with `denied`: the caller
    reads it as a known identity the set cannot hold, a stable fact reported by number and
    dropped by naming the number in `exclude.projects`, never `unreachable`, which would hold
    the scope prune for the whole install on every tick. (None, outcome) is an identity the run
    does not know at all.
    """
    cmd = ["gcloud", "projects", "describe", number, f"--format={PROJECT_ID_FORMAT}"]
    try:
        result = _run(cmd, check=True, timeout=timeout)
        project = (result.stdout or "").strip()
        if not project:
            raise ValueError("projects describe returned no project ID")
        if not _PROJECT_ID.match(project):
            log(f"naming project {number} returned {project!r}, a project ID the scope cannot carry "
                f"(a legacy domain-scoped ID); reported by number as {OUTCOME_DENIED}, so the prune is not held. "
                "Name the number in spec.scope.exclude.projects to drop it from the set.")
            return project, OUTCOME_DENIED
        return project, OUTCOME_OK
    except subprocess.CalledProcessError as e:
        outcome = _classify_list_failure(e.stderr or "")
        log(f"naming project {number} failed ({outcome}): {(e.stderr or '').strip()}")
        return None, outcome
    except subprocess.TimeoutExpired:
        log(f"naming project {number} timed out ({OUTCOME_UNREACHABLE}).")
        return None, OUTCOME_UNREACHABLE
    except Exception as e:  # noqa: BLE001 - an unnamed member is reported by number, never dropped
        log(f"naming project {number} errored ({OUTCOME_UNREACHABLE}): {e}")
        return None, OUTCOME_UNREACHABLE


def _previous_numbers(previous: dict | None) -> dict[str, str]:
    """project number -> ID, from every pair a past run named.

    The snapshot's `numbers` memo keeps the pairs the naming pass returned while a selector
    still reports the number, a project the declaration excluded and so has no row included;
    a row that carries a number is a pair too. A row written under the bare number (never
    named) is not a mapping and is left out, so the log says "reported by number" for it
    rather than naming an ID that is the number.
    """
    memo = (previous or {}).get(NUMBERS_KEY)
    known = ({n: p for n, p in memo.items() if isinstance(n, str) and isinstance(p, str) and n != p}
             if isinstance(memo, dict) else {})
    known.update({p[NUMBER_KEY]: p["id"] for p in (previous or {}).get("projects", [])
                  if isinstance(p, dict) and isinstance(p.get(NUMBER_KEY), str) and isinstance(p.get("id"), str)
                  and p["id"] != p[NUMBER_KEY]})
    return known


def _selector_members(raw: dict[str, tuple[list[str] | None, str]], previous: dict | None,
                      deadline: float, patterns: list[str] | None = None, workers: int = LIST_WORKERS,
                      budget_seconds: float = LIST_BUDGET_SECONDS) -> dict[str, tuple[dict[str, dict] | None, str]]:
    """Name each selector's members: selector -> (members, outcome).

    `members` maps a project ID to {"outcome", "number"}: outcome None for a project still to
    be listed, or the outcome of the naming call for a monitored project whose number could
    not be named this run. Such a member is reported under the ID the last snapshot recorded
    for its number, and under the bare number when no run has named it yet (no outcome is
    silent, design §4); either way it is not listed and nothing is created under it, unless a
    declared container places it, which lists it as it lifts a frozen member. A member reported
    by number whose identity no run knows is `unnamed`: the caller holds the scope prune for the
    run, because that number could be any project, including one the same edit dropped from
    `projects`, and a project pruned on that guess is the deletion this script never makes. A
    number named to an ID the scope cannot carry is a known identity and holds nothing. None
    members means the selector's own lookup failed. A number an `exclude.projects` entry
    (`patterns`) names is named like any other, because the ID is what lets
    `_resolve_projects` drop the project on the routes that reach it by ID (an explicit
    entry, a folder), and the grant those routes carry is what makes the call succeed. When
    the call fails, the member is keyed under the ID a past run named it by, which the
    snapshot's `numbers` memo keeps after the project has left the set, so those routes
    still drop it; under the bare number when no run has named it, with no unnamed mark and
    no hold on the prune either way: the number is the declaration speaking. A refusal is
    the install path having withheld the grant on the entry, and no route lists a project
    without one; any other failure on a number no run has named is logged, because the entry
    reaches no route that names the project by ID until a run names it.
    """
    patterns = patterns or []
    numbers = sorted({m for members, _ in raw.values() if members for m in members if m.isdigit()})
    named = _bounded_map(_project_id_of, numbers, deadline, "naming project", workers, budget_seconds) if numbers else {}
    known = _previous_numbers(previous)
    out: dict[str, tuple[dict[str, dict] | None, str]] = {}
    for selector, (members, outcome) in raw.items():
        if members is None:
            out[selector] = (None, outcome)
            continue
        resolved: dict[str, dict] = {}
        for member in members:
            if not member.isdigit():
                resolved.setdefault(member, {"outcome": None, NUMBER_KEY: None})
                continue
            project, naming = named.get(member, (None, OUTCOME_UNREACHABLE))
            if project and naming == OUTCOME_OK:
                resolved.setdefault(project, {"outcome": None, NUMBER_KEY: member})
            elif _excluded_by(member, patterns):
                if member not in known and naming != OUTCOME_DENIED:
                    log(f"{selector}: project {member} is named in exclude.projects and could not be named this run "
                        f"({naming}); no run has named it, so the entry drops the member by number and reaches no "
                        "route that names the project by ID until a run names it.")
                resolved.setdefault(known.get(member, member), {"outcome": None, NUMBER_KEY: member})
            elif project:
                # Named, to an ID the set cannot carry: a known identity, reported by number.
                resolved.setdefault(member, {"outcome": naming, NUMBER_KEY: member})
            elif member in known:
                log(f"{selector}: project {member} ({known[member]}) could not be named this run ({naming}); "
                    "reported under the ID the last snapshot recorded, not listed.")
                resolved.setdefault(known[member], {"outcome": naming, NUMBER_KEY: member})
            else:
                log(f"{selector}: project {member} could not be named ({naming}) and no run has named it; "
                    "reported by number, not listed, and the scope prune is held this run: the number could "
                    "be a project this declaration just dropped. Grant resourcemanager.projects.get there, "
                    "or name the number in spec.scope.exclude.projects.")
                resolved.setdefault(member, {"outcome": naming, NUMBER_KEY: member, "unnamed": True})
        out[selector] = (resolved, outcome)
    return out


def _previous_outcome(previous: dict | None, project: str) -> str | None:
    """The outcome the last snapshot recorded for the project, if any."""
    for p in (previous or {}).get("projects", []):
        if isinstance(p, dict) and p.get("id") == project:
            return p.get("outcome") if isinstance(p.get("outcome"), str) else None
    return None


def _previous_container_members(previous: dict | None, container: str) -> list[str]:
    """Project IDs the last snapshot reached through this container, for the freeze rule."""
    if not previous:
        return []
    return sorted({
        p["id"] for p in previous.get("projects", [])
        if isinstance(p, dict) and p.get("id") and container in (p.get("via") or [])
    })


def _numbers_named(selections: dict[str, tuple[dict | None, str]] | None) -> dict[str, str]:
    """project ID -> the number a Metrics Scope named it by this run (`_selector_members`)."""
    return {project: info[NUMBER_KEY]
            for members, _ in (selections or {}).values() if members
            for project, info in members.items() if info.get(NUMBER_KEY) and project != info[NUMBER_KEY]}


def _resolve_projects(management: str | None, scope: dict,
                      searches: dict[str, tuple[dict | None, str]] | None = None,
                      previous: dict | None = None,
                      selections: dict[str, tuple[dict | None, str]] | None = None,
                      cap: int | None = None) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Turn the declaration into the ordered resolved set (design §3).

    Returns (entries, ignored_excludes, containers, dropped_excludes), the last the
    explicit projects an exclude entry dropped, by id or by number. Each entry is {id, via, outcome},
    where outcome is None for a project still to be listed, `ok` for a container member
    whose clusters Asset Inventory already named (kept under `clusters`), a container's or
    selector's own outcome for a member carried forward under the freeze rule, the naming
    call's outcome for a monitored project that could not be named, and `over-cap` for a
    project past the cap (`cap`, the declaration's maxProjects; the module default when
    not given). The order is fixed so the cap binds the same way every
    run: the management project, then explicit projects sorted by ID, then the selectors'
    projects sorted by ID, then containers sorted by ID (design §3). A glob that matches the
    management project is recorded and not applied. `searches` holds each container's Asset
    Inventory result; `selections` each selector's named members (`_selector_members`). The
    `containers` list carries one row per container and per selector, in that order, under
    the id that is also the row's `via` name.
    """
    patterns = scope["exclude"]["projects"]
    cap = cap if cap is not None else RESOLVED_SET_CAP
    entries: list[dict] = []

    def excluded(project: str, number: str | None) -> bool:
        # A selector's member matches an entry by the ID it is keyed under or by the number
        # a Metrics Scope named it by. The number is the only handle an operator has before
        # the project is named, and the one the install path withholds the grant on, so it
        # has to keep matching once a past run has named the project and this run's naming
        # call is refused because that grant is gone: the member is keyed under the ID the
        # snapshot remembers then, and on the ID alone it would read denied on every tick.
        return bool(_excluded_by(project, patterns) or (number and _excluded_by(number, patterns)))

    # The number a Metrics Scope named a project by, from this run's naming pass or from the
    # row or memo the last snapshot kept, so a number entry matches the project on every
    # route it is reached through -- explicit, container or selector -- as an ID entry does
    # (design §3: an excluded project is dropped whichever route reached it). A number no run
    # has tied to an ID matches only its bare-number row, which is all there is to match.
    numbers_named = _numbers_named(selections)

    def number_of(project: str) -> str | None:
        return numbers_named.get(project) or _previous_number(previous, project)

    def listed_count() -> int:
        # What the cap counts: the projects this run lists, and the ones a frozen container
        # last listed. A member carried over-cap is in the set but not listed, so it does
        # not close the cap on the containers after its own (design §3: a container that
        # does not fit is skipped and the next one is still tried); a frozen member that was
        # over-cap last run was not listed then either (`uncounted`), so one failed search
        # of a large folder does not shut its small siblings out for the run.
        return sum(1 for e in entries if e["outcome"] != OUTCOME_OVER_CAP and not e.get("uncounted"))

    ignored: list[dict] = []
    dropped: list[str] = []
    seen: set[str] = set()
    if management:
        # By ID, or by the number a Metrics Scope named it by: an entry an operator wrote to
        # drop a monitored project matches the management project the same way when the
        # scope monitors it, and is recorded as ignored the same way.
        by_id = _excluded_by(management, patterns)
        number = number_of(management)
        pattern = by_id or (number and _excluded_by(number, patterns))
        if pattern:
            log(f"exclude.projects entry {pattern!r} matches the management project {management}"
                f"{'' if by_id else f' by its number {number}'}; ignored, the management project is always in scope.")
            ignored.append({"project": management, "pattern": pattern})
        entries.append({"id": management, "via": [VIA_MANAGEMENT], "outcome": None})
        seen.add(management)
    def add_via(project: str, source: str) -> None:
        for entry in entries:
            if entry["id"] == project and source not in entry["via"]:
                entry["via"] = sorted(entry["via"] + [source])

    for project in sorted(set(scope["projects"])):
        if project in seen:
            # Declared explicitly as well as being the management project: both vias.
            add_via(project, VIA_EXPLICIT)
            continue
        seen.add(project)
        if excluded(project, number_of(project)):
            dropped.append(project)
            continue
        outcome = OUTCOME_OVER_CAP if listed_count() >= cap else None
        if outcome:
            log(f"{project} is past the resolved-set cap of {cap}; over-cap, no CREATE.")
        entries.append({"id": project, "via": [VIA_EXPLICIT], "outcome": outcome})

    def frozen_entry(project: str) -> dict | None:
        for entry in entries:
            if entry["id"] == project and entry.get("frozen"):
                return entry
        return None

    def mark_indexed(project: str) -> None:
        # A successful lookup placed the project under this container; whatever else the
        # entry is (explicit, management, carried frozen by an earlier container), the index
        # saw it this run, which is what the snapshot's index-lag stamp asks.
        for entry in entries:
            if entry["id"] == project:
                entry["indexed"] = True

    containers: list[dict] = []
    # Selectors resolve to explicit projects (design §3): their members are merged, sorted by
    # ID, and filled after the explicit projects, each listing its own clusters and reading
    # over-cap on its own past the cap, the way an explicit project does. A selector's own
    # row in `containers` records the lookup; a failed lookup carries its previous members
    # frozen, after the live ones, so a project one selector froze and another named live is
    # listed. A monitored project that could not be named (`outcome` set), and that no other
    # selector named live, is in the set,
    # reported, and not listed, unless a declared container places it below: nothing is
    # created under a project the run cannot read.
    selected: dict[str, dict] = {}
    frozen_selected: list[tuple[str, str, str]] = []
    for selector in _selector_ids(scope):
        members, outcome = (selections or {}).get(selector, (None, OUTCOME_UNREACHABLE))
        if members is None:
            carried = _previous_container_members(previous, selector)
            frozen_selected.extend((selector, project, outcome) for project in carried)
            containers.append({"id": selector, "outcome": outcome, "projects": len(carried)})
            continue
        for project, info in members.items():
            merged = selected.setdefault(project, {"via": [], "outcome": None, NUMBER_KEY: None, "live": False, "unnamed": False})
            merged["via"].append(selector)
            merged["unnamed"] = merged["unnamed"] or bool(info.get("unnamed"))
            # A selector that named the project live (outcome None: still to be listed) wins
            # over one whose naming call failed for it: that failure says the number could
            # not be named this run, not that the project cannot be listed, and the live
            # selector shows it can.
            if info.get("outcome") is None:
                merged["live"], merged["outcome"] = True, None
            elif not merged["live"]:
                merged["outcome"] = merged["outcome"] or info["outcome"]
            merged[NUMBER_KEY] = merged[NUMBER_KEY] or info.get(NUMBER_KEY)
        containers.append({"id": selector, "outcome": OUTCOME_OK, "projects": len(members)})
    def keep_number(project: str, number: str | None) -> None:
        # Every row a Metrics Scope named by number carries the number, whichever route
        # listed the project: it is what lets a later run whose naming call is refused still
        # report the project under its ID rather than retire it.
        if not number:
            return
        for entry in entries:
            if entry["id"] == project and not entry.get(NUMBER_KEY):
                entry[NUMBER_KEY] = number

    for project in sorted(selected):
        info = selected[project]
        if project in seen:
            # Declared explicitly, or the management project, as well as reached through a
            # selector: both vias, the listing it already has, and the number.
            for via in info["via"]:
                add_via(project, via)
            keep_number(project, info[NUMBER_KEY])
            continue
        seen.add(project)
        if excluded(project, info[NUMBER_KEY] or number_of(project)):
            continue
        outcome = info["outcome"]
        if outcome is None and listed_count() >= cap:
            outcome = OUTCOME_OVER_CAP
            log(f"{project} (via {', '.join(sorted(info['via']))}) is past the resolved-set cap of {cap}; over-cap, no CREATE.")
        # A member whose naming call failed is carried under that outcome the way a frozen
        # member is, and marked so: a container that places it live below lifts it into the
        # listing, as it lifts a frozen one, rather than losing the folder's clusters to a
        # naming call that was cut or refused.
        entries.append({"id": project, "via": sorted(info["via"]), "outcome": outcome,
                        **({"frozen": True} if info["outcome"] else {}),
                        **({"unnamed": True} if info["unnamed"] and not info["live"] else {}),
                        **({NUMBER_KEY: info[NUMBER_KEY]} if info[NUMBER_KEY] else {})})
    for selector, project, outcome in sorted(frozen_selected):
        if project in seen:
            add_via(project, selector)
            keep_number(project, _previous_number(previous, project))
            continue
        if excluded(project, _previous_number(previous, project)):
            continue
        seen.add(project)
        # Frozen (design §4): carried under the selector's outcome, so a failed lookup never
        # reads as "no projects"; not placed by anything this run (`indexed` False keeps an
        # index-lag stamp the row may carry from a container); the number it was named by
        # last time rides along so a later run can still name it.
        number = _previous_number(previous, project)
        entries.append({"id": project, "via": [selector], "outcome": outcome, "frozen": True, "indexed": False,
                        "uncounted": _previous_outcome(previous, project) == OUTCOME_OVER_CAP,
                        **({NUMBER_KEY: number} if number else {})})
    for container in _container_ids(scope):
        members, outcome = (searches or {}).get(container, (None, OUTCOME_UNREACHABLE))
        if members is not None:
            fresh = [p for p in sorted(members) if p not in seen and not excluded(p, number_of(p))]
            # A member an earlier container carried over-cap is in the set but not listed;
            # this container would list it (the live listing wins below), so it counts here
            # like a fresh one, or a second, overlapping container would lift a whole
            # over-cap folder past the cap without a check.
            lifted = [p for p in members if p in seen and (frozen_entry(p) or {}).get("outcome") == OUTCOME_OVER_CAP
                      or (frozen_entry(p) or {}).get("uncounted")]
            if listed_count() + len(fresh) + len(lifted) > cap:
                # The lookup succeeded and the run holds the full member list, but listing
                # them would cross the cap: the members the run just resolved are carried
                # reading over-cap and get no CREATE, and because the run knows they are
                # under the container, over-cap does not hold back the prune (design §3/§4 as revised).
                log(f"{container} resolved {len(members)} project(s), which would cross the resolved-set "
                    f"cap of {cap}; over-cap, its members are carried without CREATE.")
                outcome, carried, members = OUTCOME_OVER_CAP, sorted(members), None
            else:
                carried = []
        else:
            # Frozen (design §4): the members the last snapshot reached through this
            # container are carried forward under the container's outcome, so a failed
            # lookup never reads as "no projects", and nothing is created under them.
            carried = _previous_container_members(previous, container)
        if members is None:
            for project in carried:
                if project in seen:
                    add_via(project, container)
                    if outcome == OUTCOME_OVER_CAP:
                        mark_indexed(project)
                    continue
                if excluded(project, number_of(project)):
                    continue
                seen.add(project)
                # `indexed`: an over-cap member was placed by the index this run (the lookup
                # succeeded); a frozen one was not. The snapshot's index-lag stamp reads it.
                entries.append({"id": project, "via": [container], "outcome": outcome, "frozen": True,
                                "indexed": outcome == OUTCOME_OVER_CAP,
                                "uncounted": outcome != OUTCOME_OVER_CAP
                                and _previous_outcome(previous, project) == OUTCOME_OVER_CAP})
            containers.append({"id": container, "outcome": outcome, "projects": len(carried)})
            continue
        for project in sorted(members):
            if project in seen:
                add_via(project, container)
                mark_indexed(project)
                # Listed by this container but carried frozen by an earlier one: the live
                # listing wins, whichever container sorted first (an over-cap one was counted
                # against the cap above before this container read ok).
                frozen = frozen_entry(project)
                if frozen:
                    frozen.pop("frozen")
                    frozen.pop("uncounted", None)
                    frozen["outcome"] = OUTCOME_OK
                    frozen["clusters"] = sorted(members[project])
                continue
            if excluded(project, number_of(project)):
                continue
            seen.add(project)
            entries.append({"id": project, "via": [container], "outcome": OUTCOME_OK, "clusters": sorted(members[project])})
        containers.append({"id": container, "outcome": OUTCOME_OK, "projects": len(members)})
    for entry in entries:
        entry.pop("frozen", None)
        entry.pop("uncounted", None)
    return entries, ignored, containers, sorted(dropped)


def _snapshot_path() -> Path:
    return _hermes_home() / SNAPSHOT_FILE


def _load_previous_snapshot() -> dict | None:
    path = _snapshot_path()
    try:
        if not path.exists():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("projects"), list):
            raise ValueError("not a snapshot object with a projects list")
        return parsed
    except Exception as e:  # noqa: BLE001 - a corrupt snapshot means "no previous run", which prunes nothing
        log(f"could not read the previous scope snapshot at {path} ({e}); treating this as the first run.")
        return None


def _write_snapshot(snapshot: dict) -> None:
    """Atomic, key-sorted write so an unchanged fleet leaves an unchanged file apart from resolvedAt."""
    path = _snapshot_path()
    try:
        tmp = path.with_suffix(SNAPSHOT_TMP_SUFFIX)
        tmp.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 - the snapshot is a report; failing to write it never fails the run
        log(f"could not write the scope snapshot at {path}: {e}")


def _previous_number(previous: dict | None, project: str) -> str | None:
    """The project number the last snapshot recorded for the project: on its row, or in the memo."""
    for p in (previous or {}).get("projects", []):
        if isinstance(p, dict) and p.get("id") == project and isinstance(p.get(NUMBER_KEY), str):
            return p[NUMBER_KEY]
    memo = (previous or {}).get(NUMBERS_KEY)
    if isinstance(memo, dict):
        for number, pid in memo.items():
            if pid == project and isinstance(number, str) and number != project:
                return number
    return None


def _numbers_memo(previous: dict | None, selector_reports: dict[str, tuple[list[str] | None, str]],
                  numbers_named: dict[str, str], selectors_consulted: bool, patterns: list[str]) -> dict[str, str]:
    """The number -> ID pairs the snapshot keeps for the next run.

    Every pair this run's naming pass returned, and every pair the last snapshot knew (memo
    or row) whose number a selector still reports or an `exclude.projects` entry names; all
    of them when a selector's lookup failed or when the run consulted no selector at all
    (`selectors_consulted` False: the declaration could not be read, the CR carries no scope
    block, or the render predates the selector keys), since what would be reported is then
    unknown and such a tick carries the last declaration and every row forward rather than
    retiring anything, so it must not forget the pairs the rows do not hold either. The
    entry keeps the pair because the entry is what still needs it: a row keeps its number
    until the project's last profile is pruned, so an entry whose only tie was the row of a
    project the scope no longer reports would drop the project, prune it, and then, the row
    gone with the profiles, find nothing tying the number and admit it again, re-creating
    the profiles it had just deleted. A pair leaves the memo only on a tick that read the
    selectors and found its number neither reported nor named by an entry. The memo is
    what lets a run whose naming call is cut or refused still tie the number to the ID: a
    project an `exclude.projects` number names has no row to keep the pair on, and without
    it such a run would find nothing tying the number to the project and admit it again on
    a route that names it by ID, creating profiles the next run retires. A number and an ID
    are immutable and unique per project, so a pair never goes stale; a number no selector
    reports any more is dropped, which bounds the memo by the estate the selectors reach.
    """
    reported = {m for members, _ in selector_reports.values() if members for m in members if m.isdigit()}
    keep_all = not selectors_consulted or any(members is None for members, _ in selector_reports.values())
    memo = {n: p for n, p in _previous_numbers(previous).items() if keep_all or n in reported or n in patterns}
    memo.update({n: p for p, n in numbers_named.items()})
    return dict(sorted(memo.items()))


def _previous_via(previous: dict | None, project: str) -> list[str]:
    """The `via` the last snapshot recorded for a project, or [] when it had none."""
    for p in (previous or {}).get("projects", []):
        if isinstance(p, dict) and p.get("id") == project:
            return [v for v in (p.get("via") or []) if isinstance(v, str)]
    return []


def _previous_container_ids(previous: dict | None) -> set[str]:
    """The containers the last run knew as declared, by id, or an empty set.

    Read from the snapshot's `declared` first: a tick that could not read the declaration
    resolves no container and writes `containers: []`, but carries `declared` forward on
    purpose, and the next readable tick must not read every folder as newly declared (which
    would hold a dropped explicit project for a day under the index's reason). The
    `containers` array is added for a snapshot written before `declared` existed.
    """
    declaration = _previous_declaration(previous)
    known = set(_container_ids(declaration)) if declaration else set()
    # The array also carries the selectors' rows, which are not containers and have no index lag.
    known.update(c["id"] for c in (previous or {}).get("containers", [])
                 if isinstance(c, dict) and isinstance(c.get("id"), str) and _is_container(c["id"]))
    return known


def _previous_absent_since(previous: dict | None, project: str) -> str | None:
    """When the last snapshot first found a container member absent from the index, if it did."""
    for p in (previous or {}).get("projects", []):
        if isinstance(p, dict) and p.get("id") == project and isinstance(p.get(ABSENT_SINCE_KEY), str):
            return p[ABSENT_SINCE_KEY]
    return None


def _previous_management(previous: dict | None) -> str | None:
    """The management project the last run resolved, from its `via`, or None."""
    if not previous:
        return None
    for p in previous.get("projects", []):
        if isinstance(p, dict) and VIA_MANAGEMENT in (p.get("via") or []) and p.get("id"):
            return p["id"]
    return None


def remaining_profiles(project: str, identities: dict, pruned: list[str]) -> int:
    """Profiles of a project still on the volume after this run's deletes.

    A pruned name still counts while its home is on disk: `delete_profiles` swallows
    its own errors and skips a name whose lock is held, and a project whose delete
    failed or was skipped must stay `retiring` so the next run tries again instead
    of reading the survivor as never in scope.
    """
    pruned_set = set(pruned)
    return sum(
        1 for n, i in identities.items()
        if i and i["project"] == project and (n not in pruned_set or profile_home(n).exists())
    )


def _previous_attribution(previous: dict | None) -> dict[str, str]:
    """Profile name -> project ID as the last run read them (the snapshot's `profiles`).

    The one use is a profile whose identity cannot be read this run: it keeps only the
    project it was last attributed to retiring, never every retiring project, and the
    write carries its attribution forward so a second unreadable run reads the same.
    """
    if not previous or not isinstance(previous.get("profiles"), dict):
        return {}
    return {n: p for n, p in previous["profiles"].items() if isinstance(n, str) and isinstance(p, str)}


def _previously_retiring(previous: dict | None) -> set[str]:
    """Project IDs the last run marked retiring: the ones this run may prune."""
    if not previous:
        return set()
    return {
        p.get("id") for p in previous.get("projects", [])
        if isinstance(p, dict) and p.get("state") == STATE_RETIRING and p.get("id")
    }


def _previously_resolved(previous: dict | None) -> set[str]:
    """Project IDs the last run listed as in scope or retiring (design §7, third condition)."""
    if not previous:
        return set()
    return {
        p.get("id") for p in previous.get("projects", [])
        if isinstance(p, dict) and p.get("state") in (STATE_IN_SCOPE, STATE_RETIRING) and p.get("id")
    }


def _cluster_exists(project: str, cluster: str, location: str, timeout: float = DESCRIBE_TIMEOUT_SECONDS) -> bool | None:
    """Return True if the GKE cluster exists, False if it definitively does not, None if unknown.

    Mirrors platform_mcp_server.verify_gke_cluster's classification: a NotFound/404 is the *only*
    signal that authorizes deletion. Any other failure (auth, network, timeout, quota) returns
    None so the caller leaves the profile in place.
    """
    cmd = [
        "gcloud", "container", "clusters", "describe", cluster,
        f"--location={location}", f"--project={project}", "--format=json(status, id)",
    ]
    try:
        # The shim is told the cap less the broker's gcloud run bound (the constants comment at
        # SHIM_RETRY_DEADLINE_SECONDS), under which no retry fits, so a refusal, held or the
        # watermark gate's, is logged below with the broker's reason rather than as a timeout.
        sandbox_exec.run(
            cmd, check=True, timeout=timeout,
            remote_env={credential_proxy_client.RETRY_DEADLINE_ENV: str(max(0, timeout - BROKER_GCLOUD_RUN_SECONDS))},
        )
        return True
    except subprocess.CalledProcessError as e:
        stderr = e.stderr or ""
        if "NotFound" in stderr or "not found" in stderr.lower() or "404" in stderr:
            return False
        classified = _classify_list_failure(stderr)
        if classified == OUTCOME_DENIED:
            _denied_this_run.add(project)
        elif classified == OUTCOME_API_DISABLED:
            _api_disabled_this_run.add(project)
        log(f"describe {cluster} ({project}/{location}) failed (treating as unknown): {stderr.strip()}")
        return None
    except subprocess.TimeoutExpired:
        log(f"describe {cluster} ({project}/{location}) timed out (treating as unknown).")
        return None
    except Exception as e:  # noqa: BLE001 - any unexpected failure is 'unknown', never 'absent'
        log(f"describe {cluster} ({project}/{location}) errored (treating as unknown): {e}")
        return None


# Distinct from 1 so a caller can tell "the roster is not reconciled" from a crash.
EXIT_CREATE_PASS_SKIPPED = 3
# Another reconcile holds the lock. Also distinct from 1: the caller has learned
# nothing about the roster and should retry rather than count this as a failure.
EXIT_ALREADY_RUNNING = 4
# The run created its cap's worth (MAX_CREATES_PER_RUN) and deferred the rest. Nothing
# failed, so the caller retries next tick without counting it as a failure, as for 4.
EXIT_CREATES_DEFERRED = 5

RECONCILE_LOCK = ".cluster_agent_reconcile.lock"


@contextmanager
def _exclusive_run():
    """Hold the reconcile lock, or yield False if another run already has it.

    Two schedules drive this script — the hourly `cluster-agent-reconcile` job and
    the bootstrap scan gate, which runs it every minute until the roster is usable —
    and the gateway's cron lock is per job id, so nothing upstream keeps the two
    apart. Overlapping runs would call `create_profile` and `delete_profile` against
    the same profile home: interleaved read-modify-writes of `config.yaml` and
    `.env`, or an rmtree under a scaffold in progress. The lock lives here rather
    than in either caller because it has to cover both. create_profile and the
    deletes also hold a per-profile lock of their own, which is what keeps a
    `create` run outside the reconcile (by hand in the agent pod, or bench seeding)
    apart from this run's PRUNE of the same name (#4389). PRUNE's batch
    (delete_profiles) takes those locks without blocking and skips a held one (#4574).
    """
    path = _hermes_home() / RECONCILE_LOCK
    try:
        handle = open(path, "w")  # noqa: SIM115 - closed by this contextmanager
    except Exception as e:  # noqa: BLE001 - an unlockable path must not block the roster
        log(f"could not open {path} ({e}); running without the lock.")
        yield True
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True

# Written by create_profile after the identity stamp, so their absence means the
# scaffold was interrupted between the two. The kubeconfig is checked separately:
# it is not on this pod's filesystem.
SCAFFOLD_ARTIFACTS = ("USER.md",)

# What create_profile fetches in step 3, relative to the profile home. Named here
# because this pod cannot stat it -- the path is resolved on whichever side
# kubectl runs, which kubeconfig_landed decides.
KUBECONFIG_ARTIFACT = "kubeconfig.yaml"


def _scaffold_gaps(home: Path) -> list[str]:
    """Artifacts create_profile writes after the identity stamp that this home lacks.

    ``create_profile`` stamps ``cluster_identity`` into ``config.yaml`` (step 2b)
    before it fetches the kubeconfig (step 3) and writes ``USER.md`` (step 4). A
    process killed in that window -- the bootstrap gate runs this script under a
    ceiling (RECONCILE_TIMEOUT_SECONDS at the floor, more with a declared cap and
    profiles on the volume), and Python SIGKILLs on expiry -- leaves a home that reads as fully
    managed: CREATE finds its identity tuple and skips the cluster, PRUNE keeps it
    because the cluster still exists, and the half-scaffolded profile survives with
    no credentials for the life of the volume. Treating it as absent re-runs the
    scaffold, which is idempotent.

    The kubeconfig is asked for over the sandbox rather than stat'ed here. With a
    sandbox, ``gcloud container clusters get-credentials`` runs in the shell pod
    and writes to the shell pod's volume, so this pod never sees the file:
    stat'ing it locally reports every profile incomplete on every tick, which
    re-scaffolds the whole fleet hourly and re-fetches a credential for each.
    ``kubeconfig_landed`` asks the side that has it -- the same way create_profile
    confirmed the fetch -- and answers "not landed" when the sandbox cannot be
    reached, which is the case a recreated sandbox volume actually needs.
    """
    gaps = [f for f in SCAFFOLD_ARTIFACTS if not (home / f).exists()]
    if not kubeconfig_landed(home / KUBECONFIG_ARTIFACT):
        gaps.insert(0, KUBECONFIG_ARTIFACT)
    return gaps


def reconcile(dry_run: bool = False) -> dict:
    """Reconcile Cluster Agent profiles with the clusters in scope (create + prune).

    Returns a structured report dict with the profile names/clusters in each outcome bucket.
    Isolated per-item: one bad profile/cluster never aborts the sweep.
    """
    report: dict[str, list] = {
        "created": [],           # profile scaffolded for a cluster that lacked one
        "pruned": [],            # profile removed (cluster gone, excluded, or its project left the scope)
        "kept": [],              # cluster still exists and should be managed
        "skipped_no_identity": [],  # config.yaml lacked a usable cluster_identity
        "skipped_error": [],     # liveness check was inconclusive (auth/network/etc.)
        "incomplete": [],        # identity stamped but the scaffold never finished
        "create_failed": [],     # cluster that should have a profile and could not get one
        "create_deferred": [],   # cluster left for the next run by MAX_CREATES_PER_RUN
        "unmanaged": [],  # kept and listed: project never produced by the scope, retiring, or carried forward
        "retiring": [],          # project the scope dropped whose profiles are being removed
    }
    # Per-project outcome (design §4), keyed by project ID. Not a bucket of names: the
    # same outcomes go into the snapshot, which the bootstrap gate reads to name the
    # projects a roster is missing.
    report["projects"] = {}
    # Not a bucket: whether the CREATE direction ran for at least one project this run.
    # Every failure below is caught and logged so a cron producer can always exit 0,
    # which leaves a caller no way to tell "this scope has no clusters to add" from
    # "every list call failed". `--require-create-pass` turns this into an exit code
    # for the one caller that needs the difference.
    report["create_pass_ran"] = False

    profiles = list_profiles()
    # The homes that predate this run, by name: a create-path rollback below removes only a
    # home this run made, never one that was already here (an incomplete re-run, a profile
    # whose identity cannot be read), which PRUNE deliberately keeps.
    preexisting_homes = set(profiles)
    identities = {name: read_cluster_identity(profile_home(name)) for name in profiles}
    existing_keys = set()
    for name, identity in identities.items():
        if not identity:
            continue
        missing = _scaffold_gaps(profile_home(name))
        if missing:
            log(f"{name}: incomplete scaffold ({', '.join(missing)} missing) — recreating.")
            report["incomplete"].append(name)
            continue
        existing_keys.add((identity["project"], identity["cluster"], identity["location"]))

    # --- RESOLVE: the management project plus whatever spec.scope declares (design §3).
    management, management_authoritative = _project_source()
    _denied_this_run.clear()
    _api_disabled_this_run.clear()
    global _relay_unusable_this_run
    _relay_unusable_this_run = False
    scope, scope_readable, scope_present, containers_known, selectors_known = _load_scope()
    previous = _load_previous_snapshot()
    # An unreadable or absent declaration keeps the exclusions of the last one read. The
    # projects do not carry: nothing is listed or created outside the management project
    # on such a tick, but a cluster the operator excluded stays excluded, so a rollback
    # cannot re-onboard it. The snapshot keeps naming that last declaration, so a second
    # such tick reads the same exclusions, and a project it named stays carried in scope
    # rather than retiring: removing the whole block retires nothing.
    declared = scope
    # A previous snapshot from before the keys is read by its lists: a declaration
    # with any project, folder, organisation or selector named was a boundary.
    previous_boundary = _previous_boundary(previous)
    scope_boundary = scope_present or (not scope_readable and previous_boundary)
    if not scope_present:
        last = _previous_declaration(previous)
        if last:
            scope["exclude"] = last["exclude"]
            declared = last
            carried = len(last["exclude"]["projects"]) + len(last["exclude"]["clusters"])
            state = "not readable" if not scope_readable else "absent from the PlatformAgent"
            if carried or last["projects"]:
                log(f"scope declaration {state} this run; keeping the {carried} exclusion(s) of the last one "
                    f"read and carrying its {len(last['projects'])} project(s) without retiring them.")
    excluded_triples = {
        (c["projectId"], c["clusterName"], c["location"]) for c in scope["exclude"]["clusters"]
    }
    previously_resolved = _previously_resolved(previous)
    # A fallback answer that disagrees with the previous run is not a changed management
    # project, it is a metadata timeout answered by the broker's gcloud config: treated as
    # unresolved, so the previous identity is carried forward below and nothing is judged
    # or retired on its account. Only RECONCILE_PROJECT or the metadata server can move it.
    fallback_disagrees = _previous_management(previous)
    if (management and not management_authoritative and fallback_disagrees
            and management != fallback_disagrees):
        log(f"management project {management} came from the gcloud config fallback and differs "
            f"from the previous run's {fallback_disagrees}; treated as unresolved this run.")
        management = None
    # A tick that cannot resolve the management project puts the previous one in the
    # management slot instead, unreachable: the fill order and the cap are then the same as
    # on any other tick, the snapshot keeps naming it so the next tick can tell a management
    # project that merely changed from one the scope dropped, and nothing is created under
    # a project this tick could not confirm is still the pod's own.
    carried_management = _previous_management(previous) if not management else None
    # One budget for the whole listing phase (_list_budget_seconds for the cap): the management project
    # lists first, at the start of it, so its listing, the one that decides whether the
    # roster is reconciled, is never cut short by a slow container; then the containers and
    # selectors together, one call each, and the naming of the monitored projects a Metrics
    # Scope returned by number; then the explicit and selector projects. Container members
    # arrive with their clusters, so no per-project listing follows for them (design §4).
    # The cap the declaration carries sizes the run's listing budget (the workers are
    # LIST_WORKERS at every cap).
    cap = _cap_of(scope)
    workers = LIST_WORKERS
    list_budget = _list_budget_seconds(cap)
    report["maxProjects"] = cap
    listing_deadline = time.monotonic() + list_budget
    listings: dict[str, tuple[list | None, str]] = {}
    if management:
        relayed = _relay_lists([management], listing_deadline) or {}
        listings[management] = relayed[management] if management in relayed else _list_project(management)
    groups = _resolve_groups(_container_ids(scope) + _selector_ids(scope), listing_deadline, workers, list_budget)
    searches = {g: r for g, r in groups.items() if _is_container(g)}
    selector_reports = {g: r for g, r in groups.items() if _is_selector(g)}
    selections = _selector_members(selector_reports, previous, listing_deadline, scope["exclude"]["projects"], workers, list_budget)
    numbers_named = _numbers_named(selections)

    def known_number(project: str) -> str | None:
        # The number the project was named by: this run's naming pass first, then the row or
        # memo the last snapshot kept, so the retire hold and every row written below see the
        # same tie `_resolve_projects` matched an exclude entry on. A row without the number
        # under a folder, the number tied for the first time this run, would otherwise be held
        # a day as an index lag rather than retired as the declaration asks.
        return numbers_named.get(project) or _previous_number(previous, project)

    entries, ignored_excludes, containers, dropped_excludes = _resolve_projects(management or carried_management, scope, searches, previous, selections, cap)
    if not scope_present and isinstance(previous, dict):
        # A carried tick resolves no explicit project, so it drops none; the
        # last readable tick's list stands with the declaration it carried.
        dropped_excludes = [p for p in (previous.get(SCOPE_EXCLUDED_KEY) or []) if isinstance(p, str)]
    report["containers"] = [dict(c) for c in containers]
    if carried_management:
        for entry in entries:
            # Declared explicitly too: the declaration vouches for it, so it lists as any
            # explicit project does. Only the bare management slot is left unlisted.
            if entry["id"] == carried_management and entry["via"] == [VIA_MANAGEMENT]:
                entry["outcome"] = OUTCOME_UNREACHABLE
    resolved_ids = {e["id"] for e in entries}
    if not management:
        log("could not resolve the management project — its clusters are not reconciled this run.")
    elif os.environ.get("RECONCILE_PROJECT"):
        log("RECONCILE_PROJECT overrides the management project; the operator pins it empty in the "
            "managed .env, so this install is running without that pin. Name the project in "
            "spec.scope.projects instead; the variable retires with RECONCILE_EXCLUDE.")

    # --- CREATE: ensure every cluster in every listable project (except exclusions) has a
    #     profile. Requires only a resolvable project now that the management cluster is
    #     managed like any other — the metadata-server self-identification this used to
    #     gate on existed solely to recognise the cluster being skipped.
    cluster_counts: dict[str, int | None] = {}
    to_list = [e["id"] for e in entries if e["outcome"] is None and e["id"] not in listings]
    listings.update(_list_projects(to_list, listing_deadline, workers, list_budget))
    # What each project's own `clusters list` named this run, taken before the container
    # members are filled in below. PRUNE reads it as proof of existence and skips those
    # describes (#3703). It is never proof of absence: a list can be partial, so a cluster
    # missing from it is still described, and only a NotFound from that describe deletes.
    # Asset Inventory rows are left out on purpose: the index lags, and a member project's
    # describe is the one call that sees an IAM deny on it (the `denied` revision below).
    seen_by_list: set[tuple[str, str, str]] = {
        triple
        for listed, outcome in listings.values()
        if listed is not None and outcome == OUTCOME_OK
        for triple in listed
    }
    for entry in entries:
        # A container member: Asset Inventory named its clusters already.
        if "clusters" in entry and entry["id"] not in listings:
            listings[entry["id"]] = (entry["clusters"], OUTCOME_OK)
    for entry in entries:
        project = entry["id"]
        if project not in listings:
            # Not listed this run: over-cap is decided, a frozen container's member carries
            # its container's outcome, and unreachable is the carried-forward management
            # project; nothing is created under any of them this tick.
            cluster_counts[project] = None
            continue
        listed, outcome = listings[project]
        entry["outcome"] = outcome
        if listed is None:
            cluster_counts[project] = None
            continue
        cluster_counts[project] = len(listed)
        # An incomplete listing (#10388) still creates for the clusters that came back; a
        # cluster in a location that did not answer gets its profile on a later run that lists it.
        missing = getattr(listings[project], "missing_locations", None)
        if missing is not None:
            log(f"listing clusters in {project} is incomplete: "
                f"{', '.join(missing) or 'some locations'} did not respond; creating for the "
                f"{len(listed)} cluster(s) it returned, none for clusters there this run.")
        # The roster is reconciled only once the management project itself has listed:
        # a run that could not name it, or could not read it, hands the gate a roster
        # missing the one cluster every install has, which is what exit 3 exists to
        # prevent. Explicit projects listing on their own do not count.
        if project == management:
            report["create_pass_ran"] = True
        # A container member arrives from the asset index without any per-project
        # permission check, so a project the account holds no GKE role in would otherwise
        # be scaffolded (registered with Hermes, stamped, pushed to the sandbox) and fail
        # only at get-credentials, every run. One describe per cluster before its create
        # answers cheaply: a NotFound skips the cluster the index still names, a 403 skips
        # the project's remaining creates and reads it `denied` (design §4). A project
        # listed by its own `clusters list` (management, explicit, or reached through a
        # selector) has had that check, and `clusters` is set on exactly the index-listed rows.
        member_only = "clusters" in entry
        for (proj, cluster, location) in sorted(listed):
            if (proj, cluster, location) in existing_keys:
                continue
            if (proj, cluster, location) in excluded_triples:
                continue
            if cluster in EXTRA_EXCLUDE:
                log(f"{cluster} ({proj}/{location}) is skipped by RECONCILE_EXCLUDE, a bare name; "
                    "move it to spec.scope.exclude.clusters, the variable retires next release.")
                continue
            # The per-run cap, before the describe a container member costs: a cluster
            # past it is left for the next run, which finds it still without a profile.
            # Failed creates do not count (see MAX_CREATES_PER_RUN).
            if len(report["created"]) >= MAX_CREATES_PER_RUN:
                if not report["create_deferred"]:
                    log(f"create cap reached ({MAX_CREATES_PER_RUN} per run, {MAX_CREATES_PER_RUN_ENV}); "
                        "every further cluster without a profile is deferred to the next run.")
                report["create_deferred"].append(f"{cluster}/{location}")
                continue
            if member_only:
                # Per cluster: the index lags real state by minutes, so a member's cluster the
                # index still names may be gone, and the first cluster answering says nothing
                # about the second. A 403 seen earlier in the project, or on this describe,
                # skips the create. On a dry run too: the preview has to name the creates and
                # outcomes the real run will produce, and PRUNE describes on a dry run already.
                revised = proj in _denied_this_run or proj in _api_disabled_this_run
                exists = None if revised else _cluster_exists(proj, cluster, location)
                if exists is False:
                    log(f"{cluster} ({proj}/{location}) is in the asset index but describe says it is gone "
                        "(deleted, or the index is behind); no profile made for it this run.")
                    continue
                if proj in _denied_this_run:
                    log(f"{cluster} ({proj}/{location}) has no profile and the project answered 403; "
                        f"no CREATE under it this run ({OUTCOME_DENIED}).")
                    continue
                if proj in _api_disabled_this_run:
                    log(f"{cluster} ({proj}/{location}) has no profile and the project's GKE API is disabled; "
                        f"no CREATE under it this run ({OUTCOME_API_DISABLED}).")
                    continue
            if dry_run:
                log(f"{cluster} ({proj}/{location}) has no profile — WOULD create (dry-run).")
                report["created"].append(f"{cluster}/{location}")
                continue
            try:
                name = create_profile(proj, cluster, location)
                log(f"created profile {name} for {cluster} ({proj}/{location}).")
                report["created"].append(name)
            except (SystemExit, Exception) as e:  # noqa: BLE001 - one failure never aborts the sweep
                # A container-only member's get-credentials 403 revises the project (design §4);
                # an explicit or management project's own listing already decided its outcome,
                # and a local "Permission denied" is not an IAM answer, so neither counts here.
                # The API-disabled answer is itself a 403, so it is classified first, as
                # `_classify_list_failure` does, and reads `api-disabled` rather than `denied`.
                revision = None
                if member_only and any(m in str(e) for m in _API_DISABLED_MARKERS):
                    revision, bucket = OUTCOME_API_DISABLED, _api_disabled_this_run
                elif member_only and any(m in str(e) for m in _CREATE_DENIED_MARKERS):
                    revision, bucket = OUTCOME_DENIED, _denied_this_run
                if revision:
                    bucket.add(proj)
                    # The failure came from get-credentials, after the profile was registered
                    # and its layout pushed: roll that back, or the next run finds a home it
                    # reads as incomplete and scaffolds it again, every hour, for as long as
                    # the grant is missing. Only a home this run made: one that was here
                    # before (an incomplete re-run, an unreadable identity) is PRUNE's to
                    # keep, whatever it holds, and stays.
                    half = profile_name(proj, cluster, location)
                    if half in preexisting_homes:
                        log(f"{half} predates this run and is left in place after its get-credentials failed ({revision}).")
                    else:
                        try:
                            delete_profile(half)
                            log(f"rolled back the half-built profile {half}: the project answered {revision} on get-credentials.")
                        except (SystemExit, Exception) as rollback_error:  # noqa: BLE001 - best effort; the sweep goes on
                            log(f"could not roll back the half-built profile {half}: {rollback_error}")
                log(f"create for {cluster} ({proj}/{location}) failed (left unmanaged): {e}")
                report["create_failed"].append(f"{cluster}/{location}")
    for entry in entries:
        report["projects"][entry["id"]] = entry["outcome"]

    # A project the scope has dropped is pruned only under three conditions (design §7):
    # no selector produced it this run, every listed project resolved without an error
    # that could hide a project (no explicit project unreachable, every container `ok` or
    # `over-cap`), and the previous snapshot had it in scope. The
    # third protects every profile the scope never produced, above all the ones
    # onboarded by hand before a scope existed. On top of that the prune takes two clean
    # runs: the first clean run a project is absent marks it retiring, the next clean run
    # that still finds it absent deletes; an unclean run in between carries it forward
    # without marking or counting. That second run is what stands between a
    # declaration edit and its profiles: one reverted before it costs nothing. (A vanished
    # declaration is the unreadable-file case below, not this rule's.)
    #
    # Three more things switch the scope prune off for the run, because each makes
    # "absent from the resolved set" a lookup failure rather than the declaration
    # speaking: the management project could not be resolved (its previous identity is
    # carried forward above, and nothing under it may be judged this tick), it resolved but
    # could not list its own clusters, and the declaration file could not be read (an empty
    # fallback scope is not a declared one).
    # A fourth: the management project's identity changed since the last run (RECONCILE_PROJECT
    # removed or re-pointed, or the metadata server naming another project; a fallback answer
    # that disagrees was already discarded above).
    # The old one then reads as dropped on a run that cannot vouch for the change, so it is
    # retired rather than pruned, and the next clean run decides.
    previous_management = _previous_management(previous)
    management_changed = bool(previous_management and management and previous_management != management)
    # The new identity counts only once it has listed its own clusters: a RECONCILE_PROJECT
    # typo answers `denied` every tick, and two such ticks must not read as the old project
    # confirmed gone. Until then the old project is carried forward, not retired.
    management_listed = report["create_pass_ran"]
    if management_changed and management_listed:
        log(f"management project changed from {previous_management} to {management}; "
            "the scope prune is skipped this run and the old project's profiles are kept, retiring: "
            "the next clean run prunes them unless the old project is named in spec.scope.projects.")
    elif management_changed:
        log(f"management project changed from {previous_management} to {management}, which did not "
            "list its clusters; the old project is carried forward and nothing is judged this run.")
    # A Metrics Scope member the run could not name and no run has named is an identity the
    # run does not know: the bare number could be the project this very declaration dropped
    # from `projects` (the one-edit migration), and a project retired on that guess is the
    # deletion this script never makes. It holds the scope prune the way a frozen container
    # does, until the account can name it or the operator excludes the number.
    unnamed = sorted(e["id"] for e in entries if e.get("unnamed"))
    lookups_clean = (management is not None and management_listed and scope_readable
                     and not management_changed and not unnamed
                     and all(e["outcome"] != OUTCOME_UNREACHABLE for e in entries)
                     and all(c["outcome"] in (OUTCOME_OK, OUTCOME_OVER_CAP) for c in containers))
    if not lookups_clean and not management_changed:
        why = ("the management project did not list its own clusters" if management and not management_listed
               else f"a Metrics Scope member could not be named and no run has named it ({', '.join(unnamed)})" if unnamed
               else "a lookup or the declaration could not be trusted")
        log(f"scope prune skipped this run: {why}.")
    declared_containers = set(_container_ids(scope))
    # A container this run declares that the previous snapshot did not: the one-edit
    # migration from `projects` to a folder, whose members the index may not place yet.
    previous_known_containers = _previous_container_ids(previous)
    newly_declared_containers = bool(declared_containers - previous_known_containers)
    exclude_patterns = scope["exclude"]["projects"]

    now = datetime.now(timezone.utc)
    absent_since: dict[str, str] = {}
    # Why a project absent from the set is held rather than judged, when the reason is not
    # the index's: reached through a selector the running render does not know.
    held_reason: dict[str, str] = {}

    def index_dropped(project: str) -> bool:
        """A project reached only through containers that the index no longer places under one.

        The asset index lags a move by minutes to hours, and a project moved between two
        declared folders vanishes from both meanwhile; the declaration did not change, so the
        scope rule must not retire it yet. It is kept for INDEX_LAG_GRACE_SECONDS from the
        first run that found it absent (`absentSince` on its row), then the ordinary two-run
        retire applies, which is what retires a project that was deleted or moved under a
        parent the CR does not declare. It retires sooner when the declaration speaks: the
        container removed from the CR, or an `exclude.projects` entry naming it. A render
        that predates containers (a rollback to the previous release) declares nothing about
        them, and keeps their members without a clock.

        A project that was explicit alone last run, or whose previous containers have all
        left the CR, is the declaration's to decide, with one exception: dropped from
        `projects`, or from a folder the same edit removes, in the edit that declares the
        folder it moved into, the index may not place it under that folder yet, and its
        previous `via` names no declared container to keep it by. A container the previous
        snapshot did not carry is what marks that edit, and the same day's clock applies; a
        stamp already on the row keeps counting on the runs after, when the container is no
        longer new. A container removed by this edit with nothing new declared is the
        declaration speaking, stamp or no stamp: the row retires.
        """
        # A project already retiring was dropped by the declaration; the index rule is for
        # members the declaration still reaches, and an unclean run carries a retiring
        # project as retiring (below), never back into scope.
        if project in previously_retiring:
            return False
        via = _previous_via(previous, project)
        container_vias = [v for v in via if _is_container(v)]
        if VIA_MANAGEMENT in via:
            return False
        # By ID, or by the number this run or the row tied to it: the declaration speaking,
        # either way.
        number = known_number(project)
        if _excluded_by(project, exclude_patterns) or (number and _excluded_by(number, exclude_patterns)):
            return False
        if not container_vias:
            # A selector has no index and no lag: a member it no longer names is the
            # declaration or the estate speaking, and retires under the ordinary rule. The
            # one hold is a render that predates the selectors (a rollback), which declares
            # nothing about them and keeps their members without a clock, as for containers.
            if any(_is_selector(v) for v in via) and not selectors_known:
                held_reason[project] = ("reached through a selector the running render does not know; kept" if scope_readable
                                        else "not judged this run: the declaration could not be read; carried forward")
                return True
            if not (containers_known and (newly_declared_containers or _previous_absent_since(previous, project))):
                return False
        elif not containers_known:
            return True
        elif not any(v in declared_containers for v in container_vias):
            if newly_declared_containers:
                pass  # the one-edit move: held from this run, whatever the row carried
            elif any(v in previous_known_containers for v in container_vias):
                return False  # removed by this edit, nothing declared in its place: retires
            elif not _previous_absent_since(previous, project):
                return False
            # else: a hold that began on an earlier run, still counting
        since = _previous_absent_since(previous, project) or now.strftime(SNAPSHOT_TIME_FORMAT)
        try:
            first_absent = datetime.strptime(since, SNAPSHOT_TIME_FORMAT).replace(tzinfo=timezone.utc)
        except ValueError:
            # A stamp this run cannot read restarts the clock rather than keeping for ever.
            first_absent, since = now, now.strftime(SNAPSHOT_TIME_FORMAT)
        absent_since[project] = since
        return (now - first_absent).total_seconds() < INDEX_LAG_GRACE_SECONDS

    retiring: dict[str, list[str]] = {}
    deferred_retiring: set[str] = set()
    carried_in_scope: set[str] = set()
    previously_retiring = _previously_retiring(previous)
    unmanaged: list[dict] = []

    # --- PRUNE: remove profiles whose cluster is gone, whose cluster is excluded, or whose
    #     project the scope has dropped.
    log(f"Reconciling {len(profiles)} managed profile(s){' (dry-run)' if dry_run else ''}.")
    previous_attribution = _previous_attribution(previous)
    unattributed_counts: dict[str, int] = {}
    # Every profile that will reach the liveness check, and that its project's own list did
    # not name this run (below), is described now, `workers` at a
    # time under PRUNE's budget, and the loop below reads the answers in profile order, so
    # the log and the report are as they were when the walk was sequential. A policy prune
    # (an excluded cluster) and a scope prune (a retiring project on a clean run) need no
    # describe and get none, as the sequential walk gave them none: the latter's project
    # has usually lost its read roles, so the describe would be a 403 logged as unknown
    # beside the "left the scope" line for the same profile. A describe still pending at
    # the deadline reads inconclusive, which keeps the profile. Each describe's timeout is
    # the budget left, as a listing's is, so no worker outlives the deadline by more than
    # the grace the bounded map allows; it is not DESCRIBE_TIMEOUT_SECONDS, because under
    # the pool a describe also waits for the sandbox CPU its pool-mates hold, and at eight
    # workers a 30 s cut read a third of a live fleet as unknown.
    to_describe = [
        name for name in profiles
        if identities[name] is not None
        and (identities[name]["project"], identities[name]["cluster"], identities[name]["location"]) not in excluded_triples
        and identities[name]["cluster"] not in EXTRA_EXCLUDE
        and not (identities[name]["project"] not in resolved_ids
                 and lookups_clean and identities[name]["project"] in previously_retiring)
    ]
    # A cluster its own project's list named this run exists: no describe (#3703). That turns
    # N describes a tick into roughly the clusters that went away since the last one.
    listed_alive = [
        name for name in to_describe
        if (identities[name]["project"], identities[name]["cluster"], identities[name]["location"]) in seen_by_list
    ]
    alive = set(listed_alive)
    to_describe = [name for name in to_describe if name not in alive]
    if listed_alive:
        log(f"{len(listed_alive)} profile(s) are on their project's cluster list this run; "
            f"describing the other {len(to_describe)}.")
    prune_budget = _prune_budget_seconds(cap, len(to_describe))
    prune_deadline = time.monotonic() + prune_budget
    described = _relay_describes({name: identities[name] for name in to_describe}, prune_deadline) or {}
    rest = [name for name in to_describe if name not in described]
    if rest:
        described.update(_bounded_map(
            lambda name, timeout: (_cluster_exists(**identities[name], timeout=timeout), ""),
            rest, prune_deadline, "describing the cluster of", workers, prune_budget,
            consequence="inconclusive; the profile is kept",
        ))
    described.update({name: (True, "") for name in listed_alive})
    # Pruned names, deleted together once the loop has judged every profile: their
    # sandbox homes go in one mirror call rather than one each (#4574).
    prune_queue: list[str] = []
    for name in profiles:
        identity = identities[name]
        if identity is None:
            log(f"{name}: no readable cluster_identity — skipping (never delete unverifiable profiles).")
            report["skipped_no_identity"].append(name)
            if name in previous_attribution:
                pid = previous_attribution[name]
                unattributed_counts[pid] = unattributed_counts.get(pid, 0) + 1
            continue
        triple = (identity["project"], identity["cluster"], identity["location"])

        # Policy prune: an excluded cluster must not carry a profile, so adding a name to
        # RECONCILE_EXCLUDE, or a triple to exclude.clusters, removes the profile it already
        # has rather than merely stopping a new one being made.
        why = None
        if triple in excluded_triples:
            why = "spec.scope.exclude.clusters"
        elif identity["cluster"] in EXTRA_EXCLUDE:
            why = "RECONCILE_EXCLUDE"
            log(f"{name}: excluded by RECONCILE_EXCLUDE, a bare name across every project; "
                "move it to spec.scope.exclude.clusters, the variable retires next release.")
        if why:
            if dry_run:
                log(f"{name}: {identity['cluster']} is in {why} — WOULD prune (dry-run).")
            else:
                log(f"{name}: {identity['cluster']} is in {why} — pruning.")
                prune_queue.append(name)
            report["pruned"].append(name)
            continue

        # Scope prune: the project left the scope (three conditions above, two runs).
        project = identity["project"]
        if project not in resolved_ids:
            if lookups_clean and project in previously_retiring:
                retiring.setdefault(project, []).append(name)
                if dry_run:
                    log(f"{name}: project {project} left the scope — WOULD prune (dry-run).")
                else:
                    log(f"{name}: project {project} left the scope — pruning.")
                    prune_queue.append(name)
                report["pruned"].append(name)
                continue
            if management_changed and management_listed and project == previous_management:
                # Retiring like any dropped project, so the ordinary rule takes over next run
                # rather than the old project vanishing from the snapshot as never in scope.
                deferred_retiring.add(project)
                reason = "was the management project until this run; retiring, pruned on the next clean run"
            elif project in previously_resolved and index_dropped(project):
                # Reached only through a container that is still declared, and absent from the
                # asset index this run: the index dropped it, not the declaration. Kept, listed,
                # and back in scope the run the index places it again.
                carried_in_scope.add(project)
                reason = (held_reason[project] if project in held_reason
                          else f"not under any declared container in the asset index this run (a move, or the "
                          f"index behind); kept until {INDEX_LAG_GRACE_SECONDS // SECONDS_PER_HOUR}h after {absent_since.get(project, '')}"
                          if containers_known
                          else "reached through a container the running render does not know; kept" if scope_readable
                          else "not judged this run: the declaration could not be read; carried forward")
            elif lookups_clean and scope_present and project in previously_resolved:
                # First clean run the declaration omits it: retiring now, pruned next run.
                deferred_retiring.add(project)
                reason = "left the scope this run; retiring, pruned on the next clean run"
            elif project in previously_retiring:
                # Already retiring: stays so. An unclean or unreadable tick neither prunes
                # nor restarts the two-run count.
                deferred_retiring.add(project)
                reason = "retiring; waiting for a clean run"
            elif project in previously_resolved:
                # Absent on a run that could not trust its lookups, could not read the
                # declaration, or found no scope block on the CR: not judged, carried forward
                # in scope so the first clean run under a present block is the one that marks
                # it retiring (design §7). Nothing is forgotten, nothing counted.
                carried_in_scope.add(project)
                reason = ("no scope block declared this run; carried forward" if lookups_clean and not scope_present
                          else "not judged this run: a lookup or the declaration could not be trusted; carried forward")
            else:
                reason = "never in scope"
            # Listed as unmanaged below, once its own cluster is known to exist or the lookup
            # was inconclusive: a profile whose cluster is gone is pruned, and a pruned profile
            # is not on the volume for the snapshot to list.
            unmanaged_reason = reason
        else:
            unmanaged_reason = None

        exists = described.get(name, (None, ""))[0]
        if exists is not False and unmanaged_reason:
            unmanaged.append({"profile": name, "project": project, "reason": unmanaged_reason})
            report["unmanaged"].append(name)
        if exists is True:
            report["kept"].append(name)
            continue
        if exists is None:
            report["skipped_error"].append(name)
            continue

        # exists is False -> definitive NotFound -> orphan.
        if dry_run:
            log(f"{name}: cluster {identity['cluster']} ({identity['project']}/{identity['location']}) "
                f"is gone — WOULD prune (dry-run).")
        else:
            log(f"{name}: cluster {identity['cluster']} ({identity['project']}/{identity['location']}) "
                f"is gone — pruning.")
            prune_queue.append(name)
        report["pruned"].append(name)

    # Before anything below reads which homes are left. A name the batch skipped
    # (its lock held) or could not delete stays in "pruned"; remaining_profiles
    # counts it while its home is on disk, so its project stays retiring.
    if prune_queue:
        outcomes = delete_profiles(prune_queue)
        undone = {name: outcome for name, outcome in outcomes.items() if outcome != "deleted"}
        log(f"pruned {len(prune_queue) - len(undone)} of {len(prune_queue)} profile(s) here and in the sandbox"
            + (f"; not fully: {', '.join(f'{n} ({o})' for n, o in sorted(undone.items()))}" if undone else ""))

    # A project absent from the resolved set whose only profiles were unreadable this run
    # was judged by nothing above; it is judged here by attribution, the same way a
    # readable one would have been, so a drop that coincides with an unreadable identity
    # still starts (or carries) the two-run count rather than falling out of the snapshot.
    for pid in set(unattributed_counts) & previously_resolved - resolved_ids - previously_retiring:
        if pid in deferred_retiring or pid in carried_in_scope:
            continue
        old_management = management_changed and management_listed and pid == previous_management
        (deferred_retiring if ((lookups_clean and scope_present and not index_dropped(pid)) or old_management)
         else carried_in_scope).add(pid)

    # A retiring project stays in the snapshot, eligible for the prune, until every one of
    # its profiles is gone; otherwise a delete that failed on the one tick the third
    # condition held would leave the profile unmanaged for good (design §7).
    # Retiring until every profile is gone, and not a tick longer: a project whose last
    # profile went this run leaves the snapshot with it. A profile whose identity could not
    # be read this run counts for the project the last snapshot attributed it to, and for
    # no other, so it keeps its own project retiring and pins nothing else.
    pruned_now = report["pruned"] if not dry_run else []

    def remaining(pid: str) -> int:
        return remaining_profiles(pid, identities, pruned_now) + unattributed_counts.get(pid, 0)

    still_retiring = {
        pid for pid in (set(retiring) | deferred_retiring | (previously_retiring - resolved_ids))
        if remaining(pid)
    }
    report["retiring"] = sorted(still_retiring)

    # A container member whose describe or get-credentials answered 403 reads `denied`:
    # an IAM deny on a member project blocks the inherited grant without hiding the
    # cluster from the asset index, and these calls are the only ones that see it.
    for entry in entries:
        if entry["outcome"] != OUTCOME_OK or "clusters" not in entry:
            continue
        for bucket, revised_to, why in ((_api_disabled_this_run, OUTCOME_API_DISABLED, "answered API disabled"),
                                        (_denied_this_run, OUTCOME_DENIED, "answered 403")):
            if entry["id"] in bucket:
                entry["outcome"] = revised_to
                report["projects"][entry["id"]] = revised_to
                log(f"{entry['id']} (via {', '.join(entry['via'])}) {why} on a per-cluster call; "
                    f"its outcome is {revised_to} this run.")
                break

    # Fill order decided the cap above; the written order is sorted by ID so an
    # unchanged fleet writes an unchanged file (design §3, "Resolution is deterministic").
    snapshot_projects = sorted([
        # Only a member a frozen container carried, and nothing else placed this run, keeps its
        # index-lag stamp (`indexed` is False on exactly those rows); a project the index
        # placed, or that lists on its own as explicit or management, clears it.
        {"id": e["id"], "via": e["via"], "outcome": e["outcome"], "state": STATE_IN_SCOPE,
         "clusters": cluster_counts.get(e["id"]),
         **({ABSENT_SINCE_KEY: _previous_absent_since(previous, e["id"])}
            if e.get("indexed") is False and _previous_absent_since(previous, e["id"]) else {}),
         # The number a Metrics Scope named the project by, this run or any earlier one, kept
         # on every later row for the project whatever route built it (explicit, management, a
         # container, a frozen carry), so a later run that cannot name the number (the grant
         # revoked) still reports the project under its ID rather than retiring it. A number
         # and an ID are immutable and unique per project, so a recorded pair never goes stale.
         **({NUMBER_KEY: e.get(NUMBER_KEY) or known_number(e["id"])}
            if (e.get(NUMBER_KEY) or known_number(e["id"])) else {})}
        for e in entries
    ] + [
        # Carried with the via it had, so a container frozen on a later run still finds the
        # members an unjudged run carried, and the gate still sees what produced them; and
        # with the index-lag stamp it had, so a frozen or unjudged run in between does not
        # restart the day.
        # Without the `management` marker: that marker is the management slot's alone, and a
        # carried old management project must not answer _previous_management next run.
        {"id": pid, "via": [v for v in _previous_via(previous, pid) if v != VIA_MANAGEMENT], "outcome": OUTCOME_UNREACHABLE,
         "state": STATE_IN_SCOPE, "clusters": remaining(pid),
         **({ABSENT_SINCE_KEY: absent_since.get(pid) or _previous_absent_since(previous, pid)}
            if (pid in absent_since or _previous_absent_since(previous, pid)) else {}),
         **({NUMBER_KEY: known_number(pid)} if known_number(pid) else {})}
        for pid in sorted(carried_in_scope - resolved_ids)
    ] + [
        # With the number it was named by, so a run that relinks it while the naming call is
        # refused reports it under its ID, `denied` and in scope, rather than pruning it as a
        # retiring project the run did not see.
        {"id": pid, "via": [], "outcome": OUTCOME_OK, "state": STATE_RETIRING,
         "clusters": remaining(pid),
         **({NUMBER_KEY: known_number(pid)} if known_number(pid) else {})}
        for pid in sorted(still_retiring - carried_in_scope)
    ], key=lambda p: p["id"])
    if not dry_run:
        _write_snapshot({
            "resolvedAt": datetime.now(timezone.utc).strftime(SNAPSHOT_TIME_FORMAT),
            "declared": declared,
            # `boundary` is the reconcile's answer to whether a declaration is in
            # force, and what the audits' fleet_scope tool keys on. `present` is
            # whether the CR carried a spec.scope block this run: a present block
            # with empty lists is the host-only boundary (the operator's own
            # definition of an empty present block), which a reader cannot tell
            # from an absent one by `declared` alone, and a carried tick (present
            # false, boundary true) is one whose containers were not resolved.
            SCOPE_PRESENT_KEY: scope_present,
            SCOPE_BOUNDARY_KEY: scope_boundary,
            SCOPE_MAX_PROJECTS_KEY: cap,
            "resolver": RESOLVER_ASSET_INVENTORY if _container_ids(scope) else RESOLVER_EXPLICIT,
            "containers": sorted(containers, key=lambda c: c["id"]),
            # Every profile by project: as read this run, or as last read for one whose
            # identity could not be read this run and whose home is still on the volume, so
            # the attribution survives any number of unreadable runs. A pruned name is dropped
            # once its home is gone, and kept while a failed delete leaves it on the volume.
            "profiles": dict(sorted((
                {n: previous_attribution[n] for n in profiles
                 if identities.get(n) is None and n in previous_attribution and profile_home(n).exists()}
                | {n: i["project"] for n, i in identities.items()
                   if i and (n not in set(report["pruned"]) or profile_home(n).exists())}
            ).items())),
            "projects": snapshot_projects,
            "unmanaged": sorted(unmanaged, key=lambda u: u["profile"]),
            "ignoredExcludes": ignored_excludes,
            SCOPE_EXCLUDED_KEY: dropped_excludes,
            NUMBERS_KEY: _numbers_memo(previous, selector_reports, numbers_named,
                                       scope_readable and scope_present and selectors_known, exclude_patterns),
        })

    return report


def _format_notification(report: dict) -> str:
    created = report.get("created", [])
    pruned = report.get("pruned", [])
    lines = ["🔧 *Cluster Agent reconcile*"]
    if created:
        lines.append(f"  ➕ created {len(created)} profile(s): "
                     + ", ".join(f"`{n}`" for n in created))
    if pruned:
        lines.append(f"  🧹 pruned {len(pruned)} profile(s):")
        for name in pruned:
            lines.append(f"     • `{name}` (cluster gone, excluded, or its project left the scope)")
    failed = report.get("create_failed", [])
    if failed:
        lines.append(
            f"  ❌ {len(failed)} cluster(s) could not be given a profile "
            f"(retried next run): {', '.join(f'`{n}`' for n in failed)}."
        )
    deferred = report.get("create_deferred", [])
    if deferred:
        named = ", ".join(f"`{n}`" for n in deferred[:NOTIFY_UNLISTED_LIMIT])
        rest = len(deferred) - NOTIFY_UNLISTED_LIMIT
        lines.append(
            f"  ⏭ {len(deferred)} cluster(s) deferred to the next run by the cap of "
            f"{MAX_CREATES_PER_RUN} creates per run: {named}"
            + (f", and {rest} more." if rest > 0 else ".")
        )
    if report.get("skipped_error"):
        lines.append(
            f"  ⚠️ {len(report['skipped_error'])} profile(s) could not be verified this run "
            f"(left untouched): {', '.join(f'`{n}`' for n in report['skipped_error'])}."
        )
    # Containers and selectors first, one line each: one that failed or read over-cap stands
    # for every member it carried, which is what keeps the next line short. The two are
    # said apart: a failed lookup points at IAM or the API, an over-cap one (the
    # lookup succeeded, the members would cross the cap) at the declaration.
    containers = sorted((report.get("containers") or []), key=lambda c: c["id"])
    failed_containers = [c for c in containers if c.get("outcome") not in (OUTCOME_OK, OUTCOME_OVER_CAP)]
    over_cap_containers = [c for c in containers if c.get("outcome") == OUTCOME_OVER_CAP]
    if failed_containers:
        lines.append(
            f"  ⚠️ {len(failed_containers)} scope selector(s) (folder, organisation, Shared VPC host or Metrics Scope) could not be resolved (members carried, profiles kept): "
            + ", ".join(f"`{c['id']}` ({c['outcome']}, {c.get('projects', 0)} project(s))" for c in failed_containers) + "."
        )
    if over_cap_containers:
        lines.append(
            f"  ⚠️ {len(over_cap_containers)} folder(s)/organisation(s) resolved past the listing cap of {report.get('maxProjects', RESOLVED_SET_CAP)} "
            "(members carried over-cap, profiles kept, nothing created): "
            + ", ".join(f"`{c['id']}` ({c.get('projects', 0)} project(s))" for c in over_cap_containers)
            + ". Narrow it with exclude.projects, declare the sub-folders that hold the clusters, or raise spec.scope.maxProjects."
        )
    unlisted = sorted((p, o) for p, o in (report.get("projects") or {}).items() if o != OUTCOME_OK)
    if unlisted:
        named = ", ".join(f"`{p}` ({o})" for p, o in unlisted[:NOTIFY_UNLISTED_LIMIT])
        rest = len(unlisted) - NOTIFY_UNLISTED_LIMIT
        lines.append(
            f"  ⚠️ {len(unlisted)} project(s) in scope could not be listed (profiles kept): {named}"
            + (f", and {rest} more (see fleet_scope.json)." if rest > 0 else ".")
        )
    return "\n".join(lines)


def _notify(message: str) -> None:
    """Post a summary to each configured chat platform's home channel (best-effort).

    Stays in the agent pod. `hermes` is not cluster tooling: it needs the
    profiles on the data PVC and the gateway on loopback, neither of which the
    sandbox has, and the sandbox image does not carry the binary.

    The target used to be the literal `google_chat`, which meant a Slack-only
    install never heard that a Cluster Agent profile had been created or pruned:
    the send failed on the missing Google Chat home channel and the `except`
    below turned it into one line of stderr on a run that still exits 0. #989.

    Each platform is sent to independently — a Google Chat outage must not cost
    Slack the summary, and the reverse.
    """
    for platform in enabled_chat_platforms():
        try:
            subprocess.run(
                chat_notify.command(platform, message, json_output=False, hermes_bin=HERMES_BIN),
                capture_output=True, text=True, check=True, env=_run_env(),
                timeout=chat_notify.subprocess_timeout(platform, NOTIFY_SEND_TIMEOUT_SECONDS),
                stdin=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as e:
            if chat_notify.outcome_unknown(e.returncode):
                log(f"Reconcile notification to {platform} got no answer in time; it may have posted")
                continue
            if chat_notify.kept(e.returncode):
                log(f"Reconcile notification to {platform} kept by the gateway for the home-channel digest")
                continue
            log(f"Failed to post reconcile notification to {platform}: {e}")
        except Exception as e:  # noqa: BLE001 - notification is best-effort; never fail the run
            log(f"Failed to post reconcile notification to {platform}: {e}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile Cluster Agent profiles with the GKE clusters in scope "
                    "(create for every cluster not excluded; prune orphans and dropped projects)."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be created/pruned without changing anything or notifying.",
    )
    parser.add_argument(
        "--require-create-pass", action="store_true",
        help="Exit non-zero if the CREATE direction could not run (no management project, or "
             "its cluster list failed), if it ran and every create failed, if the run raised, "
             "if another run holds the lock (4), or if the per-run create cap deferred some "
             "clusters to the next run (5). Off by default: "
             "the cron producer must always exit 0.",
    )
    args = parser.parse_args()

    with _exclusive_run() as acquired:
        if not acquired:
            log("another reconcile is already running; leaving the roster to it.")
            # The cron producer still exits 0 — an overlap is expected, not an error.
            # Only the caller that asked to be told about the roster hears about it,
            # and what it hears is "ask again", not "reconcile failed".
            if args.require_create_pass:
                raise SystemExit(EXIT_ALREADY_RUNNING)
            return

        try:
            report = reconcile(dry_run=args.dry_run)
        except Exception as e:  # noqa: BLE001 - resilient: a cron producer must always exit 0
            log(f"Reconcile aborted unexpectedly: {e}")
            if args.require_create_pass:
                raise SystemExit(EXIT_CREATE_PASS_SKIPPED)
            return

    log(
        "Done: created={} failed={} deferred={} pruned={} kept={} no_identity={} unknown={}.".format(
            len(report.get("created", [])), len(report.get("create_failed", [])),
            len(report.get("create_deferred", [])), len(report.get("pruned", [])),
            len(report.get("kept", [])), len(report.get("skipped_no_identity", [])),
            len(report.get("skipped_error", [])),
        )
    )

    # PRUNE walks every profile including the half-built ones: their cluster exists, so
    # they land in `kept` alongside the healthy homes. Counting them as "already in
    # place" would let a run whose only create failed report a reconciled roster from
    # the second tick onward, the tick where the failure's own wreckage is on disk.
    incomplete = set(report.get("incomplete", []))
    kept_scaffolded = [n for n in report.get("kept", []) if n not in incomplete]

    unreconciled = None
    if not report.get("create_pass_ran"):
        unreconciled = "CREATE direction did not run"
    elif report.get("create_failed") and not (report.get("created") or kept_scaffolded):
        # Every create failed and nothing was already in place, so the roster is empty
        # apart from the half-built homes those failures left behind — `create_profile`
        # stamps the identity before it fetches credentials. The caller that gates a
        # one-shot fan-out on this exit code must not file against that; a retry either
        # succeeds or repairs the home on the next run.
        #
        # A partial failure is deliberately not reported here. One unscaffoldable cluster
        # among several costs the sweep one `gaps` row — the audit SOP's preflight branch
        # catches the missing kubeconfig — and holding the whole report back for it buys
        # nothing when the cause is permanent (no IAM, a private control plane).
        unreconciled = "every CREATE failed: " + ", ".join(report["create_failed"])

    if args.dry_run:
        print(json.dumps(report, indent=2))
    else:
        # Notify only when there's something actionable to report (avoid idle hourly
        # noise). A failed create rides along on a run that already has something to say
        # rather than triggering its own message: it repeats every run until the cause is
        # fixed, and the gate re-runs this script every minute during onboarding.
        if report.get("created") or report.get("pruned"):
            _notify(_format_notification(report))

    if args.require_create_pass and unreconciled:
        log(f"{unreconciled}; the roster is not reconciled.")
        raise SystemExit(EXIT_CREATE_PASS_SKIPPED)
    # A deferral means the run created its cap's worth, so this is progress, never a
    # failure: the gate retries without spending an attempt, and the next run's listing
    # finds the deferred clusters still without a profile.
    if args.require_create_pass and report.get("create_deferred"):
        log(f"{len(report['create_deferred'])} cluster(s) deferred to the next run by the cap of "
            f"{MAX_CREATES_PER_RUN}; the roster is not reconciled yet.")
        raise SystemExit(EXIT_CREATES_DEFERRED)


if __name__ == "__main__":
    main()
