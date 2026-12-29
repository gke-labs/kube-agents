#!/usr/bin/env python3
"""stall_watch.py - raise an alert for controller stalls that appeared since the last tick, and close what cleared.

A controller that stops making progress without erroring is invisible to
everything else on the roster. ``k8s-event-watcher`` opens a triage card
within seconds of a Warning event whose reason is on its list, but a Gateway
waiting on a TLS Secret that certificate automation will never create emits
only a controller-level ``SYNC`` warning the list never names, and the watcher
never fires. The daily Workload Reliability Audit reads workload templates and
excludes Events, so it cannot see a reconcile that stopped either. Until
someone asks a Cluster Agent to run ``gke-stall-detection``, nothing looks
(#1342, slice 2).

This is a ``no_agent`` entry on the Platform Agent's roster. The tick prompts
no model. Each tick:

1. lists the clusters of the management project and of every project a
   Cluster Agent profile's ``cluster_identity`` names, which is how a project
   ``spec.scope`` brought in reaches the watch; ``RUNNING`` and
   ``RECONCILING`` clusters with a scaffolded Cluster Agent profile are swept
   (a reconciling control plane still answers), any other status is recorded
   as unreadable with the status rather than skipped, and a cluster with no
   profile, one the reconciler pruned for ``spec.scope.exclude.clusters`` or
   ``RECONCILE_EXCLUDE`` or has not yet scaffolded, is left unread: the
   exclusion is the operator keeping a model turn off that cluster, and this
   watch follows the same roster. Under ``spec.mode: next`` the scope
   publisher's resolved scope names the fleet instead
   (``fleet_scope_targets.list_scope_clusters``, #5621): the management and
   explicit projects are listed as above, a member project's clusters come
   from the publisher's list, a member it holds no list for is held as a
   failed listing is, and a cluster in scope and not excluded is swept
   whether or not it has a profile;
2. per cluster, points a per-cluster kubeconfig at the cluster and lists the
   namespaces that are not system namespaces and not excluded (see "What an
   install can tune" below). The credentials behind that
   kubeconfig are fetched on the first tick, again after a day, and again
   when a read the kubeconfig could not serve says the file or the cluster
   changed; otherwise the kubeconfig is reused, because a ``get-credentials``
   through the shim is a real gcloud run at the credential proxy every time
   and the proxy serves kubectl from its own managed kubeconfig regardless;
3. per cluster, runs the Cluster Agent's ``stall_report.py`` once, in its
   cluster mode, over every namespace it reads there and a bounded list of
   controller kinds: each kind is read once across the cluster (paged, for
   the kinds the broker pages; one chunked ``kubectl get`` for the rest) and
   split per namespace, so a cluster costs kinds-plus-one reads rather than
   that many per namespace. A kind the cluster-wide read could not read whole
   (the broker cut the reply at its output cap, or the read failed) is read
   per namespace as before, in the namespaces that asked for it; a cluster
   read that fails outright is read per namespace throughout. Clusters are
   read ``SCAN_WORKERS`` at a time, the listing's width, within the broker's
   admission cap;
4. diffs the rows against the ledger the previous tick left, and on a new
   stall episode in a namespace hands it to the Session KV server as a
   ``controller-stall`` inject: the route ``k8s-event-watcher`` and the drift
   detector use. The server posts the alert, records its chat thread and
   starts a Planning Agent turn that files one card to the cluster's Cluster
   Agent, which runs ``gke-stall-detection`` and reports in the triage
   template; the report lands in the alert's thread and is saved, so a reply
   of "apply" reaches the agent that opens the pull request with the report
   attached (docs/designs/stall-watch-inject.md). The watch files no card
   itself: a card it filed would have no session, and so no thread. It finds
   the card by the session that filed it, and from then on a new object in
   the namespace is a comment on that card, or, once the card has finished,
   a line in the alert's thread (a ``controller-stall-update`` inject, #8868)
   for as long as the episode holds, at most ``EPISODE_MAX_AGE_SECONDS``; and
   when every object has cleared the card gets a closing comment and is
   completed. The server folds a stall into its workload's open event
   incident and answers ``folded``: such an episode has no card of its own. At most
   ``MAX_ALERTS_PER_TICK`` alerts are raised per tick; the namespaces past
   that wait for the next one. Chat gets the alert for a new episode, and the
   watch's own lines: a stall cleared, namespaces held for the next tick,
   alerts refused and raised again, the sweep failing and recovering, and the
   sweep budget exhausted and the fleet fitting in one tick again.

Every ``gcloud``, ``kubectl`` and ``stall_report.py`` call runs in the shell
sandbox through ``sandbox_exec.run``: the agent container carries no kubectl
or gcloud, and the sandbox is where the credential-proxy shims live. The
sandbox login that runs them is ``hermes``, whose rule (``deploy/sandbox/
Dockerfile``) is that it never executes a file under the agent-owned
``/opt/data``. So ``stall_report.py`` is not run from the sandbox's copy: its
source is read here, from the agent image's ``/opt/defaults/scripts``, and
handed to ``python3 -I -`` on the command's stdin. ``-I`` matters as much as
the stdin: the sandbox command runs with ``/opt/data`` as its working
directory, and without isolated mode that directory is first on the module
path, so a ``json.py`` the model dropped there would be the code that ran.
What ``hermes`` executes is the image's code at this commit and the standard
library, the per-cluster kubeconfigs stay in ``hermes``'s own home where the
model cannot reach them, and the sandbox image's copy of the script being
older than the agent image's stops mattering. Nothing here mutates a cluster.

That is the Hermes job. On the helpers profile the script runs instead as a
script-run task (see "the helpers profile's script-run task" below): the
parent keeps its ledger in its run record and reads no cluster, and each
cluster is a ``stall-scan`` script child on helpers-cluster. A child has no
sandbox and no kubeconfig: its kubectl goes through the worker's broker shims
(``script_task_exec``), it passes ``stall_report.py --skip-secret-referents``,
and both read their settings from ``KA_SCHEDULE_SETTINGS_FILE``.

Why a bounded kind list. ``stall_report.py`` defaults to every namespaced kind
the API server knows, one ``kubectl get`` each, which is right for one
namespace a user asked about and wrong for a fleet sweep every half hour.
``DEFAULT_KINDS`` names the controllers whose stalls this watch exists for.
``STALL_WATCH_KINDS`` replaces it, and ``all`` restores the script's default.
Pods are left out on purpose: a Pod that cannot start raises the Warning
reasons the event watcher is gated on, and its owner shows here through its
own condition or reference.

Why a group wildcard. Config Connector serves some three hundred namespaced
kinds under groups ending in ``.cnrm.cloud.google.com``, and a managed
resource whose reconcile fails shows it in two places only: its controller
does not crash and logs only on the object; it records at most a Warning
event there, which the event watcher forwards, and it sets the object's own
``Ready`` condition, which ``stall_report.py``'s stale-condition heuristic
reads, event or no event. Config Connector's
``ConfigConnector`` status reports the controller's health, not the managed
resources'. So the default list carries ``*.cnrm.cloud.google.com``, which
stands for every served kind in such a group. Listing all of them in every
namespace would be three hundred reads a namespace, so per cluster the watch
discovers once which of those kinds have objects and in which namespaces
(``discover_kinds``: batches of kinds in one ``kubectl get`` over every
namespace), keeps that in the ledger, redoes it after
``DISCOVERY_REFRESH_SECONDS`` or when it left kinds unknown, and reads in a
namespace only the kinds found there, at most ``WILDCARD_KINDS_CAP``. A kind
discovery could not read, or that appeared since, is held as unread, so its
rows are never judged absent; a kind that gained its first object between
refreshes is read from the next refresh. A namespace with more kinds than
the cap is read in turns: the cap's worth this tick, the next ones the next
tick, round and round, every kind within a few ticks and never one left out
for good; the ledger's ``unreadable`` entry for the namespace says so while
it lasts. The discovery lists every namespace in one request (metadata
only), but only the namespaces the watch reads reach its record: the system
namespaces, ``STALL_WATCH_EXCLUDE_NAMESPACES`` and the exempt annotation
keep theirs out of it. A cluster with no namespace to watch asks for no
kind, so it gets no discovery: its record stays as it was, and is redone
when the cluster has a namespace to watch again and the refresh is due. An
explicit ``STALL_WATCH_KINDS`` replaces the wildcard with the rest of the
default list, and may name it.

What an install can tune. The CR's ``spec.harness.stallWatch`` reaches this
script as three variables the operator pins in the managed .env on every
install, empty when unset, so the agent cannot override them through its own
.env (a run started by hand in the pod can still set its own):
``STALL_WATCH_EXCLUDE_NAMESPACES`` names namespaces never read,
``STALL_WATCH_MIN_AGE_MINUTES`` holds a new alert until one of the
namespace's stalls has lasted that long, and ``STALL_WATCH_KINDS`` is the kind
list above. An empty or unreadable value is the default. Apart from them, the
annotation ``kubeagents.x-k8s.io/stall-watch: exempt`` on a namespace leaves
it unread, and on an object leaves that object's rows out of the alerts. An
open alert that an exclusion or the annotation empties has its card closed
with a note that says so, not one that says the stall cleared. A stall's age is the longer of what ``stall_report.py``
measured on the object and how long ago the watch first saw the object stall; a younger
stall stays in the ledger and is asked again on each tick, and an object that
joins a namespace with an open alert is not held.

Why a ledger. A stall lasts hours or days, and a watch that raised an alert
for it every thirty minutes would be muted within the hour. The ledger holds
one entry per row ``stall_report.py`` emits and one episode per namespace with
an open alert: the alert is raised when a namespace's first row appears and
its card closes when its last row clears, a new object in the namespace is a
comment on the card, and a row that joins an object already on it (a Deployment that adds
ProgressDeadlineExceeded ten minutes after its dangling reference) is folded
in silently. A ``repeating-warnings`` row exists only while its event
recurred inside the script's window, so a warning that comes back every hour
would otherwise flap in and out; such a row clears only after two
consecutive scans without it. A namespace or cluster this tick could not
read keeps its rows rather than clearing them, because absence of evidence
is not recovery, and so does a row whose own kind a scan skipped, or a
repeating-warnings row when the events were not read (the kind list is
filtered per cluster to what it serves, so such a skip is a failure and never
a missing CRD, and every other row in the namespace is judged as usual); one that is gone from the listing clears
them at once, because deleting the namespace is how the motivating case
usually ends. A listing gcloud itself calls incomplete clears no row for a
cluster absent from it, and a sweep stops at a wall-clock budget short of
the schedule, because Hermes kills a script that runs an hour and a ledger
never written is a tick that never happened. A sweep that stops says what it
covered: the ledger's budget entry carries the clusters read of the ones it
could sweep, the namespaces read, the clusters it tried and could not read, and
the cluster the next tick resumes at, every
tick it falls short, and chat hears it once, on the tick the sweep first falls
short, and once more when the fleet fits in one tick again. On a fleet the
budget does not cover, a cluster is read across consecutive ticks, so the
interval the operator has is the ticks a full pass takes, not the schedule;
the budget entry is where to read it, and the ledger's ``cluster_timings``
and ``tick_timing`` entries say what each cluster and the tick cost, so the
cluster that takes the time and the ticks a pass takes are read from the
ledger rather than timed by hand.
"""

from __future__ import annotations

import argparse
import bisect
import copy
import http.client
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Siblings in `$HERMES_HOME/scripts`, this script's own directory and therefore
# already on `sys.path` when the scheduler runs it as a plain subprocess.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import credential_proxy_client  # noqa: E402
import fleet_scope_targets  # noqa: E402
import gitops_workspace  # noqa: E402
import sandbox_exec  # noqa: E402
import script_task_exec
from gke_endpoint import dns_endpoint_args  # noqa: E402

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

PROFILES_DIR = "profiles"
PLATFORM_PROFILE = "platform"
CRON_DIR = "cron"
STATE_FILE_NAME = "stall_watch.json"
STATE_PATH_ENV = "STALL_WATCH_STATE"
STATE_SCHEMA_VERSION = 4
#: The version that keyed a cluster without its project. It swept only the
#: management project, so its keys are read as that project's.
PROJECTLESS_SCHEMA_VERSION = 3
STATE_TMP_SUFFIX = ".tmp"

#: The management project, listed on every tick: the watch's own override
#: first, then the one the operator already sets on the agent container from
#: spec.harness.projectID. The other projects are the Cluster Agent roster's.
PROJECT_ENVS = ("STALL_WATCH_PROJECT", "GCP_PROJECT_ID")
#: The CR's spec.harness.stallWatch, which the operator pins in the managed .env
#: on every install, empty when the CR does not set it. Empty is the default.
EXCLUDE_NAMESPACES_ENV = "STALL_WATCH_EXCLUDE_NAMESPACES"
MIN_AGE_ENV = "STALL_WATCH_MIN_AGE_MINUTES"
KINDS_ENV = "STALL_WATCH_KINDS"
REPORT_SCRIPT_ENV = "STALL_WATCH_REPORT_SCRIPT"
NAMESPACES_SEPARATOR = ","
#: A new alert waits until one of the namespace's stalls is this old; 0 alerts
#: on the first tick that sees it.
DEFAULT_MIN_AGE_MINUTES = 0
SECONDS_PER_MINUTE = 60
#: The value of STALL_WATCH_KINDS that hands stall_report.py its own default.
ALL_KINDS = "all"
#: The opt-out annotation, fixed rather than configurable. On a namespace it
#: leaves the namespace unread, as STALL_WATCH_EXCLUDE_NAMESPACES does; on any
#: object stall_report.py reports, it leaves that object's rows out of the
#: alerts. stall_report.py names the same key and value, since it runs alone in
#: the sandbox and imports nothing from here, and marks such a row with
#: EXEMPT_FIELD.
EXEMPT_ANNOTATION = "kubeagents.x-k8s.io/stall-watch"
EXEMPT_VALUE = "exempt"
EXEMPT_FIELD = "exempt"
#: The suffix every Config Connector API group ends in
#: (`sql.cnrm.cloud.google.com`, `pubsub.cnrm.cloud.google.com`, ...).
KCC_GROUP_SUFFIX = ".cnrm.cloud.google.com"
#: A kind-list item of the form `*.<group suffix>` stands for every namespaced
#: kind the cluster serves whose group ends in the suffix. It is expanded per
#: cluster from the `kubectl api-resources` listing the list is filtered on,
#: and read only in the namespaces discovery found its objects in.
GROUP_WILDCARD_PREFIX = "*."
KCC_KINDS_WILDCARD = GROUP_WILDCARD_PREFIX + KCC_GROUP_SUFFIX[1:]
#: Controllers whose silent stalls this watch exists for. Per cluster, the
#: list is cut to what the cluster serves before it is handed to the script.
DEFAULT_KINDS = (
    "deployments",
    "statefulsets",
    "daemonsets",
    "jobs",
    "gateways.gateway.networking.k8s.io",
    "httproutes.gateway.networking.k8s.io",
    "certificates.cert-manager.io",
    KCC_KINDS_WILDCARD,
)
KINDS_SEPARATOR = ","
# Kinds the watch never asks stall_report.py to read, whatever STALL_WATCH_KINDS
# says: the resources its whole-namespace scan skips (SCAN_EXCLUDED_RESOURCES
# there), as plural, singular and short names, matched on the part before the
# group so `leases` and `leases.coordination.k8s.io` are both refused. Secrets above all: a listing
# carries every body, and the scan reports nothing from them. An explicit
# --kind bypasses the script's own skip list, so the watch refuses them here.
REFUSED_KINDS = frozenset(
    {
        "secrets",
        "secret",
        "configmaps",
        "configmap",
        "cm",
        "events",
        "event",
        "ev",
        "endpoints",
        "endpoint",
        "ep",
        "endpointslices",
        "endpointslice",
        "controllerrevisions",
        "controllerrevision",
        "leases",
        "lease",
    }
)

#: The agent image's copy of stall_report.py, staged by the Dockerfile and not
#: on the volume, so it is the code at this commit and nothing the model wrote.
IMAGE_REPORT_SCRIPT = "/opt/defaults/scripts/stall_report.py"
LOCAL_REPORT_SCRIPT_NAME = "stall_report.py"
PYTHON_EXECUTABLE = "python3"
#: Isolated mode: no cwd or script directory on sys.path, no user site, no
#: PYTHON* variables. Without it the sandbox's working directory, which the
#: model owns, is the first place an `import json` looks.
PYTHON_ISOLATED_FLAG = "-I"
#: `python3 -` reads the program from stdin; the script's own argv follows.
STDIN_SCRIPT_ARG = "-"
#: Per-cluster kubeconfigs, one file per cluster so two clusters never share a
#: current-context. Same directory platform_mcp_server.py uses, for the same
#: reason it gives: hermes-owned, so the model cannot plant an exec stanza. The
#: prefix keeps the watch's files apart from the MCP server's, which it would
#: otherwise rewrite under a kubectl the server is running.
SANDBOX_KUBECONFIG_DIR = "/home/hermes/.kubeconfigs"
LOCAL_KUBECONFIG_DIR = ".kubeconfigs"
KUBECONFIG_FILE_PREFIX = "stall_watch_kubeconfig_"
KUBECONFIG_FILE_SUFFIX = ".yaml"
KUBECONFIG_SLUG_SEPARATOR = "_"
KUBECONFIG_SLUG_KEEP = "-."
KUBECONFIG_SLUG_REPLACEMENT = "-"
#: Statuses under which a GKE control plane still answers. RECONCILING covers
#: every upgrade and repair window; treating it as unreadable would post a
#: "could not read" and a "readable again" per cluster per window.
SWEEPABLE_CLUSTER_STATUSES = frozenset({"RUNNING", "RECONCILING"})
# One line per namespace name, a marker line, the names whose exempt
# annotation is exactly EXEMPT_VALUE, and the marker again: about as small as
# `-o name`. The annotation's value is never printed, so a value with a newline
# in it adds no line. The full JSON listing would carry every label and
# annotation, and on a cluster with thousands of namespaces it can pass the
# credential proxy's output cap. The closing marker shows the listing arrived
# whole; the marker is not a valid namespace name.
NAMESPACE_LIST_MARKER = "---"
NAMESPACE_LIST_MARKERS = 2
NAMESPACES_ARGV = (
    "kubectl",
    "get",
    "namespaces",
    "-o",
    "jsonpath={range .items[*]}{.metadata.name}{\"\\n\"}{end}"
    "{\"" + NAMESPACE_LIST_MARKER + "\\n\"}"
    "{range .items[?(@.metadata.annotations.kubeagents\\.x-k8s\\.io/stall-watch==\"" + EXEMPT_VALUE + "\")]}"
    "{.metadata.name}{\"\\n\"}{end}"
    "{\"" + NAMESPACE_LIST_MARKER + "\\n\"}",
)
#: What the credential proxy client writes to stderr when the broker cut a
#: reply at its output cap. The shim exits 74 with it (an older one exited as
#: kubectl did), so the listing reads the marker before the exit code.
PROXY_TRUNCATED_TEXT = "credential proxy output truncated"
#: The kind list is filtered to what a cluster serves, from one
#: `kubectl api-resources` per cluster that has a namespace to watch, so a
#: warning from the report script
#: about a kind it could not scan is always a failure and never "this cluster
#: has no cert-manager".
API_RESOURCES_ARGV = ("kubectl", "api-resources", "--namespaced=true", "--verbs=list", "-o", "name")
API_RESOURCES_TIMEOUT_SECONDS = 60
#: Discovery of a wildcard's objects on one cluster: `kubectl get` over a
#: batch of served kinds and every namespace, one line per object with its
#: namespace, Kind and apiVersion, which `resource_for` maps back to the
#: api-resources name. A batch is one proxied command, and kubectl lists its
#: kinds one request after another inside it. The broker ends a one-shot
#: kubectl at 60 s (credential_proxy.DEFAULT_KUBECTL_TIMEOUT_SECONDS, noted
#: with the other caps below), and the fleet-audit collector measured each
#: list request through the proxy at more than a second on a cluster with the
#: add-on (kcc_health.py: 230 requests outran its 240 s read). Ten kinds a
#: batch fits that bound with each request allowed up to 6 s; the add-on's
#: 300-odd kinds are then thirty commands, DISCOVERY_WORKERS at a time. The
#: local timeout holds one broker admission wait and one such run.
DISCOVERY_ARGV = ("kubectl", "get")
DISCOVERY_FLAGS = ("--all-namespaces", "--no-headers", "-o", "custom-columns=NAMESPACE:.metadata.namespace,KIND:.kind,API:.apiVersion")
DISCOVERY_BATCH_KINDS = 10
DISCOVERY_TIMEOUT_SECONDS = 120
DISCOVERY_COLUMNS = 3
#: How long a cluster's discovery stands before it is redone, how soon one
#: that left kinds unknown (a batch that failed or was cut) is retried, and
#: how many such redos one tick runs, so a fleet's refreshes spread over the
#: ticks rather than all landing on one. A cluster with no record discovers
#: at once: nothing of the wildcard's is read there until it does.
DISCOVERY_REFRESH_SECONDS = 6 * 60 * 60
DISCOVERY_RETRY_SECONDS = 60 * 60
DISCOVERY_REFRESHES_PER_TICK = 2
#: The most wildcard kinds read in one namespace on one tick, the cap the CR
#: puts on an explicit kind list. A namespace with more is read in turns:
#: this many this tick, the next ones the next tick, wrapping, so every kind
#: is read within ceil(kinds / cap) ticks and none is left out by its name.
#: The kinds not read this tick are held, and the ledger's unreadable entry
#: for the namespace says so.
WILDCARD_KINDS_CAP = 20
#: stall_report.py exits 0 after skipping a kind or the events it could not
#: read and says so on stderr, naming the resource; such a scan clears no
#: row of that kind (or no repeating-warnings row, for the events) and every
#: other row in the namespace is judged as usual.
SKIPPED_KIND_PATTERN = re.compile(r"warning: (\S+) in \S+ not scanned")
EVENTS_NOT_READ_PATTERN = re.compile(r"warning: events in \S+ not read")
EVENTS_MARKER = "events"
REPEATING_WARNINGS_HEURISTIC = "repeating-warnings"
PLURAL_IES = "ies"
PLURAL_ES = "es"
#: gcloud exits 0 on a partial listing and says so on stderr ("The following
#: zones did not respond ... List results may be incomplete."); a cluster
#: absent from such a listing is unknown, not gone.
INCOMPLETE_LISTING_MARKERS = ("did not respond", "may be incomplete")
#: Pseudo-scopes the unreadable ledger uses for the listing and the budget.
LISTING_SCOPE = "cluster listing"
BUDGET_SCOPE = "sweep budget"
#: Wall-clock budget for one sweep. Hermes kills a no_agent script at an hour
#: and the schedule is half of that. A fleet the budget cannot cover is read
#: from where the last tick stopped, so every scope is reached in turn and the
#: remainder is reported, not lost.
TICK_BUDGET_SECONDS = 1500
#: How many no-progress clusters the coverage line names before "and N more".
NO_PROGRESS_NAMED = 3
#: Ledger key for where an exhausted sweep stopped: the cluster and namespace
#: the next tick starts from.
CURSOR_KEY = "cursor"
#: Ledger key for where a script run's child stopped in a cluster it could
#: not finish, by cluster id: {cluster id: the first namespace not read}. The
#: cluster's next child starts there (its `start_namespace` parameter), so a
#: cluster too big for one child is read across runs instead of from its
#: first namespace every time. A cluster read to the end loses its entry. The
#: helpers path only; the Hermes job resumes at the cursor.
CLUSTER_RESUME_KEY = "cluster_resume"
#: A Kubernetes namespace name, a DNS-1123 label: the one check a resume
#: namespace passes, wherever it is read (the ledger, the child's task, the
#: child's parameter). The gateway's parameter grammar alone allows more.
NAMESPACE_LABEL_MAX = 63
NAMESPACE_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
#: Ledger key for when each swept cluster's credentials were last fetched, by
#: cluster id, as the tick's own ISO time. The per-cluster kubeconfig outlives
#: the tick (the sandbox's `.kubeconfigs`, or the agent home's), and what it
#: holds is a context name the broker resolves from its own managed
#: kubeconfig, so a fresh `get-credentials` each tick is a real gcloud run at
#: the broker that buys nothing after the first. A record is reused until it
#: is this old, or until a read the kubeconfig could not serve, after which
#: the tick fetches once more and retries that one call.
CREDENTIALS_KEY = "credentials"
#: Ledger key for each swept cluster's wildcard discovery: {cluster id:
#: {DISCOVERY_AT_KEY: when, DISCOVERY_KINDS_KEY: {resource: [namespaces with
#: objects]}, DISCOVERY_UNKNOWN_KEY: [resources it could not read]}}.
DISCOVERED_KINDS_KEY = "discovered_kinds"
DISCOVERY_AT_KEY = "at"
DISCOVERY_KINDS_KEY = "kinds"
DISCOVERY_UNKNOWN_KEY = "unknown"
#: Per namespace, where the next tick's window of WILDCARD_KINDS_CAP kinds
#: starts in that namespace's sorted kind list; absent or stale means 0.
DISCOVERY_TURN_KEY = "turn"
#: Ledger key for what each cluster cost to read, one record per cluster the
#: sweep reached, kept across ticks on the credentials' terms (a cluster the
#: budget did not reach keeps its last record; one gone from the listing
#: loses it): {cluster id: {TIMING_AT_KEY: the tick that read it,
#: TIMING_SECONDS_KEY: wall-clock seconds from its first call to its last,
#: TIMING_NAMESPACES_KEY: namespaces in the watch's scope (system, excluded
#: and exempt ones left out), TIMING_SCANS_KEY: namespaces scanned,
#: TIMING_CUT_KEY: whether the budget stopped the sweep inside it}}. A tick
#: that resumes a cut cluster at the cursor carries the cut record's seconds
#: and scans forward, so the record it leaves is the whole pass over the
#: cluster, not the tick's slice. Scans short of the namespaces without the
#: cut is a namespace that could not be read, and the unreadable entry says
#: which; the span from the oldest `at` to the newest, over the schedule, is
#: how many ticks a full pass takes; the largest `seconds` is where the
#: budget goes. The scheduler discards a script's stderr on exit 0, so the
#: ledger is the one durable place for these figures (#5259).
CLUSTER_TIMINGS_KEY = "cluster_timings"
TIMING_AT_KEY = "at"
TIMING_SECONDS_KEY = "seconds"
TIMING_NAMESPACES_KEY = "namespaces"
TIMING_SCANS_KEY = "scans"
TIMING_CUT_KEY = "cut"
#: Ledger key for the figures of the last tick whose sweep ran (a failed
#: sweep leaves the previous entry, and `at` says which): {TIMING_AT_KEY,
#: TIMING_SECONDS_KEY: the whole tick, the sweep and the alerts it raised or
#: closed, TIMING_SWEEP_KEY: the sweep alone, TIMING_LISTING_KEY: the cluster
#: listing alone, TIMING_CLUSTERS_KEY: clusters read, TIMING_SCANS_KEY:
#: namespaces scanned}; `sweep_seconds` at the budget on every tick is the
#: signature of a fleet the budget does not cover.
TICK_TIMING_KEY = "tick_timing"
TIMING_SWEEP_KEY = "sweep_seconds"
TIMING_LISTING_KEY = "listing_seconds"
TIMING_CLUSTERS_KEY = "clusters"
TIMING_DECIMALS = 1
CREDENTIALS_REFRESH_SECONDS = 24 * 60 * 60
#: What a failed first read on a reused kubeconfig says when the kubeconfig
#: itself is the problem, so one more fetch repairs it: the shim's refusal of
#: a stub the sandbox lost (`credential_proxy_client.py`, KubeconfigUnreadable,
#: printed as `credential proxy: kubeconfig ...`), or the reasons kubectl
#: gives at a recreated cluster, a refused connection at the old endpoint or
#: a certificate the old CA did not sign. Not kubectl's generic `Unable to
#: connect to the server:` prefix, which it puts on every connection failure
#: (an i/o timeout, no such host, a TLS handshake timeout): that is a dark
#: cluster, which the proxy's `--request-timeout` turns into an exit 1 in
#: about 30 s, and a fetch would not repair it. A timeout, a proxy refusal or
#: an API error says nothing about the kubeconfig either, so for all of these
#: the watch keeps the record and the cluster waits for the next tick. The
#: cost of that choice: a recreated cluster whose old endpoint times out or
#: no longer resolves, rather than refusing, gives no signal and is read again
#: at the daily refresh, not before. Matched on the whole stderr
#: (`refetch_repairs`), since kubectl prints the reason after its discovery
#: error.
REFETCH_SIGNALS = (
    "credential proxy: kubeconfig",
    "connect: connection refused",
    "x509:",
    "tls:",
)
#: Ledger flag for a sweep that stopped at its budget, so chat hears the
#: coverage once, on the tick the sweep first falls short, and once more when
#: the fleet fits in one tick again; the ledger's budget entry carries it
#: every tick.
BUDGET_EXHAUSTED_KEY = "budget_exhausted"
#: Beside the flag: the projects the exhausting sweep listed, each with the
#: clusters it had in play there (`Sweep.view`), so a later sweep that fits
#: is compared project for project. A project in that view but not in the
#: fitting sweep's (its listing failed, or the only profiles naming it had no
#: readable identity) is a part of the fleet the fit says nothing about, so
#: the flag is held; a project that lists with fewer clusters than before has
#: shrunk, and the fit counts. None while the flag is down.
BUDGET_EXHAUSTED_VIEW_KEY = "budget_exhausted_view"
#: Consecutive fitting ticks on which the flag was held for a project out of
#: view, and the number of them after which the missing projects count as a
#: standing fault rather than a transient: the fit stands, recovery posts, and
#: the next exhaustion is heard. Three ticks is 90 minutes on the schedule,
#: past any one listing failure or a profile mid-rewrite, and well short of a
#: revoked grant. The ledger's budget entry says the flag is held and why.
BUDGET_HELD_TICKS_KEY = "budget_held_ticks"
BUDGET_HOLD_TICKS = 3
#: The entry text that follows names the budget and says it was exhausted.
COVERAGE_EXHAUSTED_PREFIX = "⏳ **Controller stall watch:**"
COVERAGE_RECOVERED_LINE = "✅ **Controller stall watch** — the fleet is swept in one tick again."

#: The fleet-wide system-namespace set, spelled as the Workload Reliability
#: Audit's exclusion S1 spells it. `kubeagents-system` is deliberately absent:
#: the harness watches itself.
SYSTEM_NAMESPACES = frozenset(
    {
        "kube-system",
        "kube-public",
        "kube-node-lease",
        "gmp-system",
        "gmp-public",
        "gke-gmp-system",
        "cnrm-system",
        "configconnector-operator-system",
        "krmapihosting-system",
        "istio-system",
        "asm-system",
        "anthos-identity-service",
        "gatekeeper-system",
        "composer-system",
    }
)
SYSTEM_NAMESPACE_PREFIXES = ("gke-", "gke-managed-", "config-management-")

#: A kubectl against an unreachable cluster hangs for 300 s per call (#1799).
#: The hops before a cluster's first scan are cut short of that, and a scan
#: that times out ends that cluster's sweep for the tick, so a cluster that
#: goes dark mid-sweep costs one scan timeout rather than one per namespace.
PROJECT_LOOKUP_TIMEOUT_SECONDS = 30
CLUSTER_LIST_TIMEOUT_SECONDS = 120
# A project's cluster list is read first through the broker's read-only Cloud API
# relay, from one sandbox process (`gke_cluster_reads.py`, the reader
# cluster_agent_reconcile uses), which starts no `gcloud` in the broker. The relay
# answers name, location and status, which is all this listing keeps, and its
# `missingZones` says when a list is partial. Any other answer, a helper that is
# missing (a sandbox image older than this script) or cannot run, or a relay this
# caller may not use, falls back to `gcloud container clusters list` as before; a
# helper that could not run at all turns the relay off for the rest of the process.
# The root-owned copy the shell may run (gke_cluster_reads.SANDBOX_GKE_READS;
# test_stall_watch holds the two equal).
GKE_READS_HELPER = "/opt/vcs/libexec/platform/gke_cluster_reads.py"
# The relay read gets at most this, and at most half of the listing's budget, so a
# helper that stalls leaves gcloud the rest.
RELAY_LIST_TIMEOUT_SECONDS = 30
RELAY_LIST_BUDGET_SHARE = 0.5
# What the helper's own deadline leaves for the sandbox login and the interpreter.
RELAY_STARTUP_SECONDS = 3.0
RELAY_INCOMPLETE_LISTING = "the cluster list did not answer for {zones}"
# The broker's refusals that are about the relay, not one project: a caller role it
# does not serve, a handler with no relay, a host it does not take (a broker older
# than the routes). The relay is off for the rest of the process. The same sets as
# cluster_agent_reconcile's (test_stall_watch holds them equal).
RELAY_OFF_CODES = frozenset({"CALLER_ROLE_FORBIDDEN", "API_RELAY_DISABLED"})
RELAY_OFF_RULES = frozenset({"gcp.api.host", "gcp.api.host-refused"})
# A project the helper may put in a URL path; anything else is listed with gcloud,
# so a malformed name can never be read as some other path (the reconcile's rule).
RELAY_SEGMENT = re.compile(r"[a-z0-9][a-z0-9.:-]*")
#: The broker bounds one gcloud it runs at 300 s (its ``--timeout-seconds``
#: default) and a one-shot kubectl at 60 s. No cap in this file holds more than
#: one broker admission wait and one such run. The shim retries a refusal on
#: its own (credential_proxy_client, keeping a retry's admission wait, not its
#: run, inside a deadline the caller may shorten), and under these caps a retry
#: would carry past the cap, where TimeoutExpired stands in for the broker's
#: reason. Every hop tells the shim the longest cap less the gcloud run bound,
#: under which no retry fits (the kubectl hops' 60 s caps less their 60 s run
#: bound give the same), so a refused hop reads the refusal's text at once, as
#: cluster_preflight.sh's calls do.
BROKER_GCLOUD_RUN_SECONDS = 300
SHIM_RETRY_DEADLINE_SECONDS = max(0, CLUSTER_LIST_TIMEOUT_SECONDS - BROKER_GCLOUD_RUN_SECONDS)
#: Projects are listed the way the reconciler lists them: the management
#: project first and alone, since its ssh opens the connection the rest share,
#: then LIST_WORKERS at a time, each gcloud timeout cut to the budget left. A
#: listing still running at the deadline is unlisted this tick. One at a time,
#: a hundred projects (the scope's cap) each hanging to the gcloud timeout would
#: outlast the whole tick.
#: A listing the relay cannot answer (GKE_READS_HELPER) is a gcloud process the
#: credential proxy runs; the relay's is one sandbox process and no gcloud. The pool was
#: sized to the four requests the proxy admitted at its old 1Gi default
#: (docs/designs/credential-proxy-child-memory-budget.md §2.2), past which a
#: listing queues at the proxy and one still waiting at its 60 s admission
#: bound is refused busy and reads unlisted. At the 2Gi default the proxy's
#: slot cap of eight binds, and it is shared: while this pool lists, kanban
#: workers' commands have four slots, and none if cluster_agent_reconcile.py's
#: four-wide pool is listing at the same time.
LIST_WORKERS = 4
#: Discovery batches run this many at a time, for the same slot arithmetic.
DISCOVERY_WORKERS = LIST_WORKERS
#: Clusters are read this many at a time once the listing is in. The bound
#: is the broker's: it admits CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS
#: commands at once (eight as the operator deploys it), and the shell role
#: this watch runs under is interactive there, admitted while fewer than all
#: but one slot are taken, so seven of the eight; the eighth is the reserve
#: for the other roles. Four of those seven keeps three for the kanban
#: workers' commands and the reconciler, the same share LIST_WORKERS takes
#: while the projects list. A width past seven would have the shim refused
#: busy at admission and the cluster read unread. Every brokered hop this
#: process makes, the discovery pool's batches included, passes through
#: BROKER_SLOTS, so nested pools never add up past this width.
SCAN_WORKERS = 4
BROKER_SLOTS = threading.BoundedSemaphore(SCAN_WORKERS)
#: 12 s per listing at four wide: the per-listing share the 150 s budget gave
#: at eight. The listing runs inside TICK_BUDGET_SECONDS, so it leaves the
#: scans at least 1500 - 300 - LIST_GRACE_SECONDS.
LIST_BUDGET_SECONDS = 300
LIST_GRACE_SECONDS = 5
GET_CREDENTIALS_TIMEOUT_SECONDS = 60
NAMESPACE_LIST_TIMEOUT_SECONDS = 60
NAMESPACE_SCAN_TIMEOUT_SECONDS = 300
#: One cluster's read in stall_report.py's cluster mode: one kubectl per
#: kind across every namespace (pages, for the kinds the broker pages), one
#: for the Warning events, and one per referent kind the dangling-reference
#: heuristic resolves, at most five (a referent kind whose cluster-wide
#: listing failed adds one listing per namespace with a reference, until
#: one is refused too). The broker ends a one-shot kubectl at
#: 60 s, so ten minutes holds ten such calls at the bound, past the default
#: list's eight kinds plus events; a cluster that outruns it is read per
#: namespace under the cursor instead, so a slow cluster is still read, a
#: namespace at a time, across ticks. Every scan's timeout is also cut to the
#: budget left, and a timeout at the budget is the cursor's resume point
#: rather than a failure: with SCAN_WORKERS clusters in flight the check
#: between scans alone would let a tick run SCAN_WORKERS reads past the
#: budget.
CLUSTER_SCAN_TIMEOUT_SECONDS = 600
SCAN_TIMEOUT_FLOOR_SECONDS = 1
#: Every hop through `run_sandbox` runs its remote command under coreutils
#: `timeout` (in the sandbox image's base; the endpoint helper's own hop in
#: `gke_endpoint` is not wrapped) at the hop's own bound plus this grace, TERM then KILL after
#: REMOTE_TIMEOUT_KILL_AFTER_SECONDS. A local timeout ends the ssh and frees
#: the broker slot, but not the `stall_report.py` or `kubectl` it started on
#: the other side; without the wrapper a few timeouts leave more readers in
#: the sandbox than SCAN_WORKERS admits. The grace keeps the local timeout
#: first, so a timed-out hop still reads as one here.
REMOTE_TIMEOUT_COMMAND = "timeout"
REMOTE_TIMEOUT_KILL_FLAG = "-k"
REMOTE_TIMEOUT_KILL_AFTER_SECONDS = 5
REMOTE_TIMEOUT_GRACE_SECONDS = 2
#: stall_report.py exits 2 when it could read no kind at all; anything else
#: non-zero is a crash, and both leave the namespace unread this tick.
REPORT_UNREADABLE_EXIT = 2
#: The cluster report's shape (stall_report.py names the same keys): the
#: per-namespace reports, the kinds no cluster-wide read could read whole,
#: and whether the events were among them. A kind under `fallback` is read
#: per namespace as before, in the namespaces that asked for it; events
#: under fallback send every namespace to the per-namespace read, which reads
#: its own events. A cluster report that cannot be had at all (the script
#: failed, or its output could not be parsed) sends the cluster to the
#: per-namespace read too, so the cluster-wide read never costs coverage.
CLUSTER_NAMESPACES_FLAG = "--namespaces"
CLUSTER_KIND_FLAG = "--kind"
CLUSTER_EXTRA_KINDS_FLAG = "--extra-kinds"
CLUSTER_EXTRA_KINDS_SEPARATOR = "="
CLUSTER_REPORT_NAMESPACES_KEY = "namespaces"
CLUSTER_REPORT_FALLBACK_KEY = "fallback"
CLUSTER_REPORT_EVENTS_FALLBACK_KEY = "events_fallback"
CLUSTER_REPORT_FINDINGS_KEY = "findings"
#: How a credential record changes on a cluster's read (`ClusterPart`): a
#: fetch this tick that stands is recorded as the tick's time, a fetch that
#: failed or whose kubeconfig the read indicted loses the record.
CREDENTIAL_SET = "set"
CREDENTIAL_DROP = "drop"

#: Where the ledger keeps an open alert and its card per `cluster/namespace` scope.
EPISODES_KEY = "episodes"
#: Only a cluster with a scaffolded Cluster Agent profile is swept, and its
#: alert names that profile. A cluster without one, pruned for the scope's
#: exclude.clusters or RECONCILE_EXCLUDE or not yet scaffolded, is neither read nor
#: alerted for: the exclusion is the operator keeping a model turn off that
#: cluster, and an alert would hand its rows to another profile instead.
NO_PROFILE_REASON = "no Cluster Agent profile; not read"
#: A profile whose cluster_identity cannot be read adds no project to the
#: roster. Its cluster is swept when its project is listed anyway, and otherwise
#: keeps its rows.
NO_IDENTITY_REASON = "no readable cluster_identity; adds no project to the sweep"
#: The ledger's key for such a profile.
PROFILE_SCOPE = "profile"
#: Alerts raised per tick. Each starts a Planning Agent turn and a Cluster
#: Agent turn, and the number of namespaces with a new stall is chosen by
#: whoever can create namespaces, so the rest keep their rows and wait, oldest
#: first sighting first: a tenant filling three fresh namespaces every tick
#: cannot keep an older stall from its alert. The default of
#: github_scan_gate's PR_AGENT_MAX_PER_TICK. A stall claims no alert quota on
#: the Session KV server, so this is the only bound.
MAX_ALERTS_PER_TICK = 3
#: Object names a chat line or card comment spells out before counting the rest.
MAX_OBJECTS_IN_LINE = 8
#: The longest name the Session KV server takes (`DRIFT_MAX_FIELD_CHARS` there).
#: It refuses a record with a longer namespace or cluster, and drops a longer
#: object name, so object names are cut to it here: a namespace whose stalled
#: objects all have longer names would otherwise never be alerted.
MAX_NAME_CHARS = 200
#: The HTTP status the server answers a record it refuses with: a fault in that
#: one record, not in the server.
HTTP_BAD_REQUEST = 400
#: Rows one record carries. The card lists sixty of them and counts the rest;
#: this keeps one namespace with thousands of stalled objects from becoming a
#: request of the same size.
MAX_ROWS_IN_RECORD = 500
#: The Session KV server on the pod's loopback, and the kind its inject route
#: dispatches a stall on (`INJECT_KIND_STALL` in session_kv_server.py).
SESSION_KV_URL = "http://127.0.0.1:8699"
SESSION_KV_AUTH_ENV = "SESSION_KV_API_KEY"
SESSION_KV_TIMEOUT_SECONDS = 30
#: The server is on the pod's loopback: a proxy from the environment must not
#: get the request and its bearer token, and urllib does not leave out a
#: loopback host by itself.
_SESSION_KV_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
CONTENT_TYPE_HEADER = "Content-Type"
JSON_CONTENT_TYPE = "application/json"
AUTH_HEADER = "Authorization"
BEARER_PREFIX = "Bearer "
HEALTHZ_PATH = "/healthz"
SESSIONS_PATH = "/sessions"
INJECT_SUFFIX = "/inject"
INJECT_KIND = "controller-stall"
INJECTED_STATUS = "injected"
# The Session KV server's answer for a record whose every object folded into
# its workload's open event incident (#8868): handled, with no alert of its own
# and so no card to wait for (FOLDED_KEY on the episode).
FOLDED_STATUS = "folded"
FOLDED_KEY = "folded"
# The note an open episode sends for an object that joined it (#8868): one line
# in the alert's chat thread (never its card), never a second alert; and the answer
# for one that landed.
UPDATE_KIND = "controller-stall-update"
UPDATED_STATUS = "updated"
# How long one episode holds its namespace (#8868). Within it, an object that
# joins after the alert's card finished is an update in the alert's thread; past
# it, the next object raises a fresh alert that names everything still stalled.
# A day: the watch ticks every thirty minutes and a triage card finishes in
# minutes, so without a bound a stall that never clears would make every later
# stall in its namespace a quiet line forever; a day is past any fix the first
# alert's triage proposed, and one fresh alert a day is the most a stalled
# namespace costs a person's attention.
EPISODE_MAX_AGE_SECONDS = 24 * 60 * 60
#: The Session KV server's field names: what /healthz lists, what POST
#: /sessions answers, the inject envelope's one field, and its answer.
INJECT_KINDS_KEY = "inject_kinds"
SESSION_ID_KEY = "sessionID"
MESSAGE_KEY = "message"
STATUS_KEY = "status"
#: An alert whose session has filed no card a day after it was raised is raised
#: again, and the new alert replaces its episode: the Planning Agent turn it started
#: failed, and a stall can outlast that by days. A day rather than a few ticks,
#: because a shorter retry posts a fresh "digging down" alert every hour or so
#: for as long as the turns keep failing.
UNFILED_ALERT_RETRY_SECONDS = 24 * 60 * 60
#: The episode field naming the alert's session, and the board column the card
#: carries it in.
SESSION_KEY = "session"
SESSION_COLUMN = "session_id"
INJECT_FAILED_PREFIX = "⚠️ **Controller stall watch — alerts not raised:**"
INJECT_RECOVERED_LINE = "✅ **Controller stall watch** — alerts are raised again."
#: The ledger's record of the last refusal, so its chat line is said once.
INJECT_ERROR_KEY = "inject_error"
#: A card's status once it is no longer being worked; a new object then goes in
#: the alert's thread inside the episode's day, and raises a fresh alert past
#: it, rather than commenting on a finished card (#8868).
TERMINAL_CARD_STATUSES = frozenset({"done", "archived", "cancelled", "failed"})
#: The board is whatever Hermes' own kanban_db_path() resolves (HERMES_KANBAN_DB,
#: then kanban/current), falling back to the agent home's kanban.db, the same
#: file kanban_board_health.board_path names.
BOARD_DB_NAME = "kanban.db"
BOARD_BUSY_TIMEOUT_SECONDS = 10
NOTICED_PREFIX = "🧭 stall noticed"
# A stall swept under spec.mode: next on a cluster with no Cluster Agent
# profile to assign its alert to (#5621): no alert is raised, and each such
# namespace is said in chat once while its rows stay ledgered (UNROUTED_KEY
# holds the ones said), until #5622 moves the alert to the cluster profile.
UNROUTED_MARK = "with no Cluster Agent profile to alert"
UNROUTED_KEY = "unrouted"
CLEARED_PREFIX = "✅ stall cleared"
DRY_RUN_PREFIX = "dry run:"
#: A card the board no longer has, or cannot describe for this many ticks
#: running, ends its episode so the namespace is not wedged behind it.
MAX_UNKNOWN_CARD_TICKS = 3
#: A card the Cluster Agent is working on is not completed under it when the
#: stall clears; the watch comments and lets the worker finish, then closes
#: the episode once the card reaches a terminal status.
RUNNING_CARD_STATUS = "running"
#: Why an open alert's namespace has no rows left. The tick that comments on
#: the card stores it in the episode, so a later tick that completes the card
#: gives the same reason whatever that tick's sweep could read.
CLEAR_REASON_KEY = "clear_reason"
CLEAR_REASON_ROSTER = "roster"
CLEAR_REASON_EXCLUDED = "excluded"
CLEAR_REASON_EXEMPT = "exempt"
CLEAR_REASON_CLEARED = "cleared"
#: The evidence an exempt close reason carries: the objects whose annotation
#: emptied the alert. A later tick that read the namespace re-checks them
#: before it repeats the reason.
EXEMPT_OBJECTS_KEY = "exempt_objects"
#: One `kubectl get <Kind/name> -n <namespace>` of an object's exempt
#: annotation, for that re-check. A deleted object prints nothing.
EXEMPT_READ_ARGV = ("kubectl", "get")
NAMESPACE_FLAG = "-n"
EXEMPT_READ_FLAGS = ("--ignore-not-found", "-o", "jsonpath={.metadata.annotations.kubeagents\\.x-k8s\\.io/stall-watch}")
EXEMPT_READ_TIMEOUT_SECONDS = 30
#: Plurals kubectl forms with -es or -ies, so a skipped `ingresses` holds
#: Ingress rows and `networkpolicies` holds NetworkPolicy rows.
PLURAL_ES_SUFFIXES = ("sses", "shes", "ches", "xes", "zes")
#: Consecutive scans a row must be absent from before it clears, per
#: heuristic; one for everything not named here. A repeating-warnings row
#: exists only while its event recurred inside the report's window, and a
#: dangling-reference row vanishes for a scan whose one referent listing
#: failed while the object listing succeeded; both flap on one miss. A
#: generation-lag row is reported only once the last spec write is older than
#: the threshold, so a spec written every few ticks hides it from one scan; a
#: row held over that scan keeps the object's first sighting for the
#: minimum-age gate.
CLEAR_AFTER_MISSED_SCANS = {"repeating-warnings": 2, "dangling-reference": 2, "generation-lag": 2}
DEFAULT_CLEAR_AFTER_MISSED_SCANS = 1
LEDGER_KEY_SEPARATOR = "|"
#: A cluster is `project:name@location`, the triple the scope's
#: exclude.clusters names. A domain-scoped project ID has a colon of its own
#: and cluster names and locations have neither separator, so a key is split
#: from the right.
CLUSTER_ID_SEPARATOR = "@"
PROJECT_SEPARATOR = ":"
SCOPE_SEPARATOR = "/"
#: A repeating-warnings detail carries the event count (`SYNC x743: ...`), which
#: rises every tick; the ledger keys the row on the detail with the count removed.
EVENT_COUNT_IN_DETAIL = re.compile(r"^(\S+) x\d+: ")
SWEEP_FAILED_PREFIX = "⚠️ **Controller stall watch — sweep failed:**"
SWEEP_RECOVERED_LINE = "✅ **Controller stall watch** — the sweep runs again."
STDERR_EXCERPT_CHARS = 200

# --------------------------------------------------------------------------
# sandbox plumbing
# --------------------------------------------------------------------------


def seconds_since(start: float) -> float:
    """Wall-clock seconds since `start`, a `time.perf_counter` reading, for
    the ledger's timings. A clock apart from the budget's `time.monotonic`,
    which the tests drive with fixed readings to place the budget's cut."""
    return round(time.perf_counter() - start, TIMING_DECIMALS)


def timing_record(now: str, start: float, namespaces: int, scans: int, cut: bool = False, carried_seconds: float = 0.0) -> dict:
    """A cluster's CLUSTER_TIMINGS_KEY record. `carried_seconds` is what the
    tick that the budget cut inside this cluster had already spent there, so
    the record a resume completes is the whole pass over the cluster."""
    seconds = round(carried_seconds + seconds_since(start), TIMING_DECIMALS)
    return {TIMING_AT_KEY: now, TIMING_SECONDS_KEY: seconds, TIMING_NAMESPACES_KEY: namespaces, TIMING_SCANS_KEY: scans, TIMING_CUT_KEY: cut}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def run_sandbox(
    argv: list[str], *, timeout: float, kubeconfig: str | None = None, stdin: str | None = None, deadline: float | None = None
) -> subprocess.CompletedProcess:
    """One hop into the shell sandbox. Only KUBECONFIG and the shim's retry
    deadline cross; the rest of this process's environment has no business on
    the other side. In a stall-scan child there is no sandbox: the command runs
    here through script_task_exec, with the hand-off environment and no
    KUBECONFIG. `deadline`, a `time.monotonic` reading, is the budget's
    end: the timeout is cut to it once the slot is held, so a wait for the
    slot is not added on top of a timeout sized before the wait."""
    remote_env = {credential_proxy_client.RETRY_DEADLINE_ENV: str(SHIM_RETRY_DEADLINE_SECONDS)}
    if kubeconfig:
        remote_env["KUBECONFIG"] = kubeconfig
    # One of SCAN_WORKERS brokered commands at a time, whichever pool asks.
    with BROKER_SLOTS:
        if deadline is not None:
            timeout = min(timeout, max(SCAN_TIMEOUT_FLOOR_SECONDS, deadline - time.monotonic()))
        # The remote command runs under `timeout` for the same bound plus a
        # grace: the local side gives up first, so a timeout here still
        # reads as one (the budget cut, the cluster's slice skipped), and
        # the reader in the sandbox ends within the grace rather than
        # running on past the slot it was counted against.
        if _child_mode:
            # A stall-scan child on a profile worker: no sandbox, and no
            # kubeconfig (the broker holds every read to the task's target).
            remote_env.pop("KUBECONFIG", None)
            return script_task_exec.run(argv, timeout=timeout, extra_env=remote_env, stdin=stdin)
        remote = [REMOTE_TIMEOUT_COMMAND, REMOTE_TIMEOUT_KILL_FLAG, str(REMOTE_TIMEOUT_KILL_AFTER_SECONDS), f"{timeout + REMOTE_TIMEOUT_GRACE_SECONDS:g}", *argv]
        return sandbox_exec.run(remote, remote_env=remote_env, timeout=timeout, check=False, stdin=stdin)


def stderr_excerpt(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text[:STDERR_EXCERPT_CHARS]


def failure_text(exc: BaseException) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {int(exc.timeout)}s"
    if isinstance(exc, RuntimeError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def parse_json(text: str, what: str):
    try:
        return json.loads(text or "null")
    except ValueError as exc:
        raise RuntimeError(f"{what} returned unparsable output: {exc}") from exc


def kubeconfig_slug(part: str) -> str:
    return "".join(ch if ch.isalnum() or ch in KUBECONFIG_SLUG_KEEP else KUBECONFIG_SLUG_REPLACEMENT for ch in part)


def kubeconfig_path(project: str, cluster: str, location: str) -> str:
    if sandbox_exec.sandbox_enabled():
        directory = SANDBOX_KUBECONFIG_DIR
    else:
        directory = os.path.join(gitops_workspace.agent_home(), LOCAL_KUBECONFIG_DIR)
        os.makedirs(directory, exist_ok=True)
    slug = KUBECONFIG_SLUG_SEPARATOR.join(kubeconfig_slug(p) for p in (project, cluster, location))
    return os.path.join(directory, f"{KUBECONFIG_FILE_PREFIX}{slug}{KUBECONFIG_FILE_SUFFIX}")


def report_source() -> str:
    """The text of stall_report.py that travels to the sandbox on stdin."""
    override = os.environ.get(REPORT_SCRIPT_ENV)
    candidates = [override] if override else [IMAGE_REPORT_SCRIPT, str(Path(__file__).resolve().parent / LOCAL_REPORT_SCRIPT_NAME)]
    for candidate in candidates:
        try:
            return Path(candidate).read_text()
        except OSError:
            continue
    raise RuntimeError(f"stall_report.py not found at {', '.join(candidates)}")


#: stall_report.py's flag for a reader whose kubectl refuses every Secret read.
SKIP_SECRET_REFERENTS_FLAG = "--skip-secret-referents"


def child_report_flags() -> list[str]:
    """A stall-scan child reads through the broker, which refuses Secret
    reads: it asks stall_report.py for no Secret names (a listed difference
    from the Hermes job on the install's own cluster; fleet clusters grant no
    Secret access either way)."""
    return [SKIP_SECRET_REFERENTS_FLAG] if _child_mode else []


def report_argv(namespace: str, kinds: str | None = None) -> list[str]:
    cmd = [PYTHON_EXECUTABLE, PYTHON_ISOLATED_FLAG, STDIN_SCRIPT_ARG, "--namespace", namespace, "--json", *child_report_flags()]
    if kinds:
        cmd += [CLUSTER_KIND_FLAG, kinds]
    return cmd


def cluster_report_argv(namespaces: list[str], kinds: str | None, extra_kinds: dict[str, list[str]]) -> list[str]:
    """stall_report.py's cluster mode over `namespaces`: `kinds` for every
    namespace (None is every namespaced kind; an empty list is passed as
    such, so a namespace with only its extras is asked only those), and each
    namespace's extra kinds beside it."""
    cmd = [PYTHON_EXECUTABLE, PYTHON_ISOLATED_FLAG, STDIN_SCRIPT_ARG, CLUSTER_NAMESPACES_FLAG, NAMESPACES_SEPARATOR.join(namespaces), "--json", *child_report_flags()]
    if kinds is not None:
        cmd += [CLUSTER_KIND_FLAG, kinds]
    for namespace in sorted(extra_kinds):
        if extra_kinds[namespace]:
            cmd += [CLUSTER_EXTRA_KINDS_FLAG, f"{namespace}{CLUSTER_EXTRA_KINDS_SEPARATOR}{KINDS_SEPARATOR.join(extra_kinds[namespace])}"]
    return cmd


def env_list(name: str, separator: str) -> list[str]:
    """A list from the environment: items stripped, empty items dropped."""
    return [item.strip() for item in os.environ.get(name, "").split(separator) if item.strip()]


#: The watch's settings when a script task was handed them (the gateway's
#: settings section, record_settings): kinds, excludeNamespaces and
#: minStallAgeMinutes, in place of the STALL_WATCH_* variables the Hermes job
#: reads. None on the Hermes path.
_settings: dict | None = None


def _setting(env_name: str) -> str:
    """One setting as the STALL_WATCH_* variable would spell it: from the
    handed settings when there are some, else the environment."""
    if _settings is None:
        return os.environ.get(env_name, "")
    if env_name == KINDS_ENV:
        return KINDS_SEPARATOR.join(_settings.get("kinds") or [])
    if env_name == EXCLUDE_NAMESPACES_ENV:
        return NAMESPACES_SEPARATOR.join(_settings.get("excludeNamespaces") or [])
    if env_name == MIN_AGE_ENV:
        age = _settings.get("minStallAgeMinutes")
        return "" if age is None else str(age)
    return ""


def _setting_list(env_name: str, separator: str) -> list[str]:
    return [item.strip() for item in _setting(env_name).split(separator) if item.strip()]


def kinds_argument() -> str | None:
    """The --kind value for stall_report.py, or None to let it scan every kind.
    A value with no item in it, or only refused ones, is the default list, not
    every kind."""
    raw = _setting(KINDS_ENV).strip()
    if raw.lower() == ALL_KINDS:
        return None
    configured = _setting_list(KINDS_ENV, KINDS_SEPARATOR)
    refused = [k for k in configured if refused_kind(k)]
    if refused:
        sys.stderr.write(f"stall_watch: {KINDS_ENV} names kinds the watch never reads, ignored: {', '.join(refused)}\n")
    kept = [k for k in configured if k not in refused]
    return KINDS_SEPARATOR.join(kept or DEFAULT_KINDS)


def is_wildcard(kind: str) -> bool:
    return kind.startswith(GROUP_WILDCARD_PREFIX)


def wildcard_kinds() -> list[str]:
    """The group wildcards in the kind list; none when the list is `all`."""
    configured = kinds_argument()
    if configured is None:
        return []
    return [k for k in configured.split(KINDS_SEPARATOR) if is_wildcard(k)]


def matches_wildcard(resource: str, wildcard: str) -> bool:
    """Whether an api-resources name (`sqlinstances.sql.cnrm.cloud.google.com`)
    is in a group the wildcard's suffix ends."""
    return resource.endswith(wildcard[len(GROUP_WILDCARD_PREFIX) - 1 :])


def join_kinds(base: str | None, extra: list[str] | None) -> str | None:
    """The --kind value for one namespace: the cluster's list and the wildcard
    kinds discovery found there. None keeps "every kind" (`all`); an empty
    string is a namespace nothing is asked about."""
    if base is None:
        return None
    # A plain kind the wildcard also found in this namespace is read once.
    return KINDS_SEPARATOR.join(dict.fromkeys([k for k in base.split(KINDS_SEPARATOR) if k] + list(extra or [])))


def excluded_namespaces() -> frozenset[str]:
    """The namespaces STALL_WATCH_EXCLUDE_NAMESPACES names, or on a helpers
    run the handed settings' excludeNamespaces, matched exactly."""
    return frozenset(_setting_list(EXCLUDE_NAMESPACES_ENV, NAMESPACES_SEPARATOR))


def min_age_seconds() -> int:
    """How old a namespace's oldest stall must be before a new alert, from
    STALL_WATCH_MIN_AGE_MINUTES (on a helpers run, the handed settings'
    minStallAgeMinutes). Empty is the default; a value that is not a
    whole number of minutes, or is negative, is the default too, and says so on
    stderr: a typo must not stop the watch."""
    raw = _setting(MIN_AGE_ENV).strip()
    if not raw:
        return DEFAULT_MIN_AGE_MINUTES * SECONDS_PER_MINUTE
    try:
        minutes = int(raw)
    except ValueError:
        minutes = -1
    if minutes < 0:
        sys.stderr.write(f"stall_watch: {MIN_AGE_ENV}={raw!r} is not a whole number of minutes; using {DEFAULT_MIN_AGE_MINUTES}\n")
        minutes = DEFAULT_MIN_AGE_MINUTES
    return minutes * SECONDS_PER_MINUTE


# --------------------------------------------------------------------------
# fleet reads
# --------------------------------------------------------------------------


def project_id() -> str | None:
    for name in PROJECT_ENVS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    if _record_mode:
        # A helper run's project is its management_project parameter alone:
        # gcloud's own config is not a helper's to read (SW-5).
        return None
    r = run_sandbox(["gcloud", "config", "get-value", "project"], timeout=PROJECT_LOOKUP_TIMEOUT_SECONDS)
    return r.stdout.strip() or None


_relay_off = False


def list_clusters_by_relay(project: str, timeout: float) -> tuple[list[dict], str | None] | None:
    """`list_clusters`'s answer read through the relay, or None for gcloud to read it."""
    global _relay_off
    if _relay_off or timeout < RELAY_STARTUP_SECONDS + 1:
        return None
    if not RELAY_SEGMENT.fullmatch(project) or ".." in project:
        return None
    request = {"projects": [project], "workers": 1, "budget_seconds": timeout - RELAY_STARTUP_SECONDS}
    try:
        result = run_sandbox(["python3", GKE_READS_HELPER], timeout=timeout, stdin=json.dumps(request))
    except sandbox_exec.SandboxUnavailable:
        raise
    except subprocess.TimeoutExpired:
        return None
    try:
        if result.returncode != 0:
            raise ValueError(f"exit {result.returncode}")
        row = json.loads(result.stdout or "")["lists"][project]
    except (ValueError, KeyError, TypeError):
        _relay_off = True
        return None
    if not isinstance(row, dict):
        _relay_off = True
        return None
    error = row.get("error") if isinstance(row.get("error"), dict) else {}
    if error.get("code") in RELAY_OFF_CODES or (
        error.get("code") == "SECURITY_POLICY_BLOCKED" and error.get("rule") in RELAY_OFF_RULES
    ):
        _relay_off = True
        return None
    names, statuses = row.get("clusters"), row.get("statuses")
    if row.get("status") == http.client.OK and isinstance(names, list) and statuses is None:
        # A sandbox image whose helper predates the statuses: it will not change
        # within this process.
        _relay_off = True
        return None
    if (
        row.get("status") != http.client.OK
        or not isinstance(names, list)
        or not isinstance(statuses, list)
        or len(names) != len(statuses)
    ):
        return None
    clusters = [
        {"name": pair[0], "location": pair[1], "status": status}
        for pair, status in zip(names, statuses)
        if isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) and x for x in pair)
        and isinstance(status, str)
    ]
    if len(clusters) != len(names):
        return None
    missing = [z for z in row.get("missingZones") or [] if isinstance(z, str)]
    return clusters, (RELAY_INCOMPLETE_LISTING.format(zones=", ".join(missing)) if missing else None)


def list_clusters(project: str, timeout: float = CLUSTER_LIST_TIMEOUT_SECONDS) -> tuple[list[dict], str | None]:
    """Every cluster as {name, location, status}, and why the listing is
    incomplete when gcloud (or the relay's missingZones) said so. Raises on a
    list that could not be read, so the caller can tell an empty project from a
    failed call. The relay is tried first (`list_clusters_by_relay`)."""
    if not _relay_off:
        started = time.monotonic()
        relayed = list_clusters_by_relay(project, min(RELAY_LIST_TIMEOUT_SECONDS, timeout * RELAY_LIST_BUDGET_SHARE))
        if relayed is not None:
            return relayed
        timeout = max(1.0, timeout - (time.monotonic() - started))
    r = run_sandbox(
        ["gcloud", "container", "clusters", "list", f"--project={project}", "--format=json"],
        timeout=timeout,
    )
    if r.returncode != 0:
        raise RuntimeError(f"gcloud container clusters list exited {r.returncode}: {stderr_excerpt(r.stderr)}")
    clusters = parse_json(r.stdout, "gcloud container clusters list") or []
    stderr = (r.stderr or "").lower()
    incomplete = stderr_excerpt(r.stderr) if any(m in stderr for m in INCOMPLETE_LISTING_MARKERS) else None
    return [
        {"name": c["name"], "location": c["location"], "status": c.get("status", "")}
        for c in clusters
        if isinstance(c, dict) and c.get("name") and c.get("location")
    ], incomplete


def fetch_credentials(project: str, cluster: str, location: str) -> str:
    """Point a per-cluster kubeconfig at the cluster and return its path."""
    path = kubeconfig_path(project, cluster, location)
    cmd = [
        "gcloud", "container", "clusters", "get-credentials", cluster,
        f"--location={location}", f"--project={project}",
        *dns_endpoint_args(project, cluster, location),
    ]
    r = run_sandbox(cmd, timeout=GET_CREDENTIALS_TIMEOUT_SECONDS, kubeconfig=path)
    if r.returncode != 0:
        raise RuntimeError(f"get-credentials exited {r.returncode}: {stderr_excerpt(r.stderr)}")
    return path


class ReadFailed(RuntimeError):
    """A kubectl read the sweep makes exited non-zero. The message carries
    the excerpt the ledger shows; `stderr` carries the whole of it, because
    the signals `refetch_repairs` looks for come after kubectl's discovery
    error, past the excerpt's end."""

    def __init__(self, message: str, stderr: str | None) -> None:
        super().__init__(message)
        self.stderr = stderr or ""


def refetch_repairs(exc: BaseException) -> bool:
    """Whether a failed first read on a reused kubeconfig is one more fetch
    repairs (REFETCH_SIGNALS). A timeout or an unrelated refusal is not.
    Matched on the whole stderr, not the ledger's excerpt: kubectl prints its
    discovery error (`memcache.go ... couldn't get current server API group
    list: Get "https://<endpoint>/api?timeout=5s": ...`) before the reason,
    which lands past STDERR_EXCERPT_CHARS on a GKE endpoint."""
    if not isinstance(exc, RuntimeError):
        return False
    text = exc.stderr if isinstance(exc, ReadFailed) else str(exc)
    return any(signal in text for signal in REFETCH_SIGNALS)


def credentials_current(record: str | None, now: str) -> bool:
    """Whether a cluster's credential record is young enough to reuse: fetched
    at `record`, less than CREDENTIALS_REFRESH_SECONDS before `now`. A record
    that does not parse, or one from the future, is not."""
    if not record:
        return False
    try:
        age = datetime.fromisoformat(now) - datetime.fromisoformat(record)
    except (TypeError, ValueError):
        return False
    return timedelta(0) <= age < timedelta(seconds=CREDENTIALS_REFRESH_SECONDS)


def served_kinds(kubeconfig: str) -> set[str] | None:
    """The namespaced, listable resources the cluster serves, as kubectl names
    them (`deployments.apps`) and by bare plural (`deployments`), so a bare
    configured kind matches and a grouped one matches only its own group
    (Istio's `gateways` does not stand in for the Gateway API's); None when
    the listing was empty, in which case the kind list is passed unfiltered."""
    # kubectl prints the full list and still exits non-zero when one aggregated
    # API (metrics-server, say) fails discovery; only an empty listing is a
    # failure, the same reading stall_report.namespaced_resources makes.
    r = run_sandbox(list(API_RESOURCES_ARGV), timeout=API_RESOURCES_TIMEOUT_SECONDS, kubeconfig=kubeconfig)
    served: set[str] = set()
    for line in r.stdout.splitlines():
        name = line.strip()
        if name:
            served.add(name)
            served.add(name.split(".", 1)[0])
    return served or None


def kinds_for(served: set[str] | None) -> tuple[str | None, set[str]]:
    """The --kind value for one cluster, the configured list minus what the
    cluster does not serve (None lets the script scan every kind), and the
    kinds the filter removed. A removed kind is never asked for, so its rows
    are held as unread in every namespace of the cluster rather than judged
    absent: a discovery listing that dropped a served group must not close a
    card under a live stall. Group wildcards are not in the value: they are
    expanded per namespace from what `discover_kinds` found (`wildcard_kinds_for`)."""
    configured = kinds_argument()
    if configured is None:
        return None, set()
    plain = [k for k in configured.split(KINDS_SEPARATOR) if not is_wildcard(k)]
    if served is None:
        return KINDS_SEPARATOR.join(plain), set()
    kept = [k for k in plain if k in served]
    dropped = {k for k in plain if k not in served}
    if not kept:
        return KINDS_SEPARATOR.join(plain), set()
    return KINDS_SEPARATOR.join(kept), dropped


def refused_kind(kind: str) -> bool:
    """Whether the kind list never carries this resource, by the part before
    its group, as `kinds_argument` and the CRD's own rule read it."""
    return kind.lower().split("/", 1)[0].split(".", 1)[0] in REFUSED_KINDS


def wildcard_candidates(served: set[str] | None, wildcards: list[str]) -> list[str]:
    """The served resources the wildcards stand for, by name, less the kinds
    the watch never reads: a wildcard passes the refusal in `kinds_argument`
    and in the CRD, so its expansion is where `leases.coordination.k8s.io`
    under `*.k8s.io` is refused."""
    if served is None:
        return []
    return sorted(r for r in served if any(matches_wildcard(r, w) for w in wildcards) and not refused_kind(r))


def resource_group(resource: str) -> str:
    return resource.split(".", 1)[1] if "." in resource else ""


def lost_kinds(record: dict | None, candidates: list[str]) -> set[str]:
    """The kinds a discovery record names whose whole group is absent from
    the candidates this tick's api-resources listing gave. A listing gap
    until a listing shows the group again: their rows are held, and they
    are not read. A kind missing while its group is still served is not in
    this set: a deleted CRD took its objects with it, and its rows clear."""
    if not isinstance(record, dict):
        return set()
    known = record.get(DISCOVERY_KINDS_KEY) if isinstance(record.get(DISCOVERY_KINDS_KEY), dict) else {}
    served_groups = {resource_group(c) for c in candidates}
    return {r for r in set(known) | set(record.get(DISCOVERY_UNKNOWN_KEY) or []) if resource_group(r) not in served_groups}


def discovery_due(record: dict | None, now: str, refreshed: int, candidates: list[str] = ()) -> bool:
    """Whether a cluster's wildcard discovery runs this tick: at once with no
    record, after DISCOVERY_RETRY_SECONDS when the record left kinds unknown
    that a discovery could read now (their group is among the candidates; a
    lost group's kinds wait for a listing that shows it again, not for a
    retry that cannot list them), and after DISCOVERY_REFRESH_SECONDS
    otherwise, the last two only while fewer than DISCOVERY_REFRESHES_PER_TICK
    ran this tick."""
    if not isinstance(record, dict) or not isinstance(record.get(DISCOVERY_KINDS_KEY), dict):
        return True
    try:
        age = datetime.fromisoformat(now) - datetime.fromisoformat(str(record.get(DISCOVERY_AT_KEY)))
    except (TypeError, ValueError):
        return True
    served_groups = {resource_group(c) for c in candidates}
    retry = any(resource_group(u) in served_groups for u in record.get(DISCOVERY_UNKNOWN_KEY) or [])
    wait = DISCOVERY_RETRY_SECONDS if retry else DISCOVERY_REFRESH_SECONDS
    return not (timedelta(0) <= age < timedelta(seconds=wait)) and refreshed < DISCOVERY_REFRESHES_PER_TICK


def resource_for(kind: str, api_version: str, batch: list[str]) -> str | None:
    """The api-resources name in `batch` for an object's Kind and apiVersion,
    matched by group and plural, or None when the plural rule derives none of
    them: the record then names only resources the listing served, and the
    object is noted on stderr rather than recorded under a name the listing
    never showed."""
    group = api_version.split("/", 1)[0]
    for resource in batch:
        if resource.endswith("." + group) and resource_names_kind(resource, kind):
            return resource
    return None


def discover_kinds(kubeconfig: str, candidates: list[str], now: str, previous: dict | None = None, namespaces: set[str] | None = None) -> dict:
    """Which of `candidates` have objects on the cluster, and in which of
    `namespaces` (the ones the watch reads; every namespace when None), from
    DISCOVERY_BATCH_KINDS kinds per `kubectl get`. The listing is one request
    over every namespace, metadata only, and an object in a namespace the
    watch does not read (a system namespace, an excluded one, an exempt one)
    is dropped before the record is made, so the record names no namespace
    the operator kept the watch out of. A kind
    the `previous` record names whose group is not among the candidates
    (`lost_kinds`) is not listed and is carried into the new record as it
    was, unknown if it was unknown: the api-resources listing lost the
    group, and a listing gap must not clear a card, on a refresh tick any
    more than on another. A known kind is carried as known, so a group gone
    for good costs no hourly retry; `wildcard_kinds_for` holds it from the
    listing each tick. A kind
    that printed an object is read wherever it printed one. Every kind in a
    batch that exited 0 and was not cut is known: empty where it printed
    nothing. Every kind in any other batch is unknown as well, the ones that
    printed included: kubectl lists the rest of a batch past a kind it cannot
    read without saying which failed, and a cut listing stops mid-kind, so
    what did not print may still exist. An unknown kind's rows are held rather
    than cleared (`wildcard_kinds_for`). A batch that timed out or could not
    run leaves every kind in it unknown; the sandbox being gone raises, as
    every other hop does."""
    batches = [candidates[i : i + DISCOVERY_BATCH_KINDS] for i in range(0, len(candidates), DISCOVERY_BATCH_KINDS)]

    def run(batch: list[str]):
        argv = [*DISCOVERY_ARGV, KINDS_SEPARATOR.join(batch), *DISCOVERY_FLAGS]
        try:
            return batch, run_sandbox(argv, timeout=DISCOVERY_TIMEOUT_SECONDS, kubeconfig=kubeconfig)
        except sandbox_exec.SandboxUnavailable:
            raise
        except READ_FAILURES:
            return batch, None

    pool = ThreadPoolExecutor(max_workers=max(1, min(DISCOVERY_WORKERS, len(batches))))
    try:
        results = list(pool.map(run, batches))
    finally:
        pool.shutdown(wait=False)
    kinds: dict[str, list[str]] = {}
    unknown: list[str] = []
    for batch, r in results:
        seen: dict[str, set[str]] = {}
        unmapped: set[str] = set()
        if r is not None:
            for line in r.stdout.splitlines():
                parts = line.split()
                if len(parts) < DISCOVERY_COLUMNS:
                    continue
                namespace, kind, api_version = parts[:DISCOVERY_COLUMNS]
                resource = resource_for(kind, api_version, batch)
                if resource is None:
                    unmapped.add(f"{kind}.{api_version.split('/', 1)[0]}")
                    continue
                if namespaces is not None and namespace not in namespaces:
                    continue
                seen.setdefault(resource, set()).add(namespace)
        if unmapped:
            sys.stderr.write(f"stall_watch: discovery listed objects of {', '.join(sorted(unmapped))} that match no listed resource name; not read\n")
        complete = r is not None and r.returncode == 0 and PROXY_TRUNCATED_TEXT not in (r.stderr or "")
        for resource, found in seen.items():
            kinds[resource] = sorted(found)
        for resource in batch:
            if complete:
                kinds.setdefault(resource, [])
            else:
                unknown.append(resource)
    turns: dict = {}
    if isinstance(previous, dict):
        before = previous.get(DISCOVERY_KINDS_KEY) if isinstance(previous.get(DISCOVERY_KINDS_KEY), dict) else {}
        before_unknown = set(previous.get(DISCOVERY_UNKNOWN_KEY) or [])
        # Where each crowded namespace's window stands carries over: a
        # refresh changes what is known, not which kinds were read last.
        turns = dict(previous.get(DISCOVERY_TURN_KEY) or {}) if isinstance(previous.get(DISCOVERY_TURN_KEY), dict) else {}
        for resource in lost_kinds(previous, candidates):
            # Carried as it was: a kind the previous record could not read
            # stays unknown, so its rows stay held and the hourly retry
            # re-checks it once its group is listed again.
            kinds.setdefault(resource, list(before.get(resource) or []))
            if resource in before_unknown and resource not in unknown:
                unknown.append(resource)
    return {DISCOVERY_AT_KEY: now, DISCOVERY_KINDS_KEY: kinds, DISCOVERY_UNKNOWN_KEY: sorted(unknown), DISCOVERY_TURN_KEY: turns}


def wildcard_kinds_for(record: dict | None, candidates: list[str], wildcards: list[str], label: str) -> tuple[dict[str, list[str]], set[str], dict[str, set[str]], dict[str, int]]:
    """From a cluster's discovery record: the wildcard kinds to read in each
    namespace (at most WILDCARD_KINDS_CAP, by name); the kinds whose rows are
    held as unread wherever they are not read this tick (unknown to the
    record, served since it was made, or in a group the api-resources listing
    no longer shows, which is a listing gap until a discovery says otherwise);
    the kinds held in one namespace because they wait their turn there; and,
    per crowded namespace, where the window starts once this one has been
    read. A namespace with more kinds than WILDCARD_KINDS_CAP is read a
    window at a time, from where DISCOVERY_TURN_KEY on the record says; the
    caller moves that pointer only after the namespace's scan returned
    (`sweep_fleet`), so a tick the budget ends before the namespace, or that
    resumes past it, consumes no window, and every kind is read within a few
    reads of the namespace and none is left out by where its name sorts. A
    kind the record names is read where
    the record saw it even when it is held: held stops a row clearing, not a
    read. A kind the record names that the listing no longer serves while
    its group is served is neither read nor held: a deleted CRD took its
    objects with it, and its rows clear against the scan."""
    known = (record or {}).get(DISCOVERY_KINDS_KEY) if isinstance(record, dict) else None
    if not isinstance(known, dict):
        return {}, set(candidates), {}, {}
    stale = lost_kinds(record, candidates)
    held = (set(candidates) - set(known)) | (set((record or {}).get(DISCOVERY_UNKNOWN_KEY) or []) & set(candidates)) | stale
    by_namespace: dict[str, list[str]] = {}
    for resource, namespaces in sorted(known.items()):
        if resource in stale or resource not in candidates or not any(matches_wildcard(resource, w) for w in wildcards):
            continue
        for namespace in namespaces or []:
            by_namespace.setdefault(str(namespace), []).append(resource)
    cut: dict[str, set[str]] = {}
    turns = record.get(DISCOVERY_TURN_KEY) if isinstance(record.get(DISCOVERY_TURN_KEY), dict) else {}
    next_turns: dict[str, int] = {}
    for namespace, resources in by_namespace.items():
        if len(resources) <= WILDCARD_KINDS_CAP:
            continue
        start = turns.get(namespace, 0)
        start = start % len(resources) if isinstance(start, int) else 0
        window = (resources + resources)[start : start + WILDCARD_KINDS_CAP]
        cut[namespace] = set(resources) - set(window)
        by_namespace[namespace] = window
        next_turns[namespace] = (start + WILDCARD_KINDS_CAP) % len(resources)
        sys.stderr.write(
            f"stall_watch: {label} namespace {namespace} has objects of {len(resources)} kinds under {', '.join(wildcards)}; "
            f"{WILDCARD_KINDS_CAP} are read this tick and the rest wait their turn\n"
        )
    return by_namespace, held, cut, next_turns


def is_system_namespace(name: str) -> bool:
    return name in SYSTEM_NAMESPACES or name.startswith(SYSTEM_NAMESPACE_PREFIXES)


def list_namespaces(kubeconfig: str, excluded: frozenset[str]) -> tuple[list[str], set[str]]:
    """Every non-system namespace the watch reads, Terminating ones included:
    their objects are still listable, and one whose content is gone is how a
    ledger row clears while the namespace waits on a finalizer. And, apart,
    the namespaces left unread because `excluded` names them or they carry
    the exempt annotation, so their open alerts close as excluded rather than
    cleared."""
    r = run_sandbox(list(NAMESPACES_ARGV), timeout=NAMESPACE_LIST_TIMEOUT_SECONDS, kubeconfig=kubeconfig)
    lines = r.stdout.splitlines()
    # A cut listing would read the namespaces past the cut as deleted and
    # close their cards as cleared. The marker before the exit code: the shim
    # exits 74 on a cut reply, and the cut is what the ledger should name.
    if PROXY_TRUNCATED_TEXT in (r.stderr or ""):
        raise ReadFailed(f"kubectl get namespaces returned an incomplete listing: {stderr_excerpt(r.stderr)}", r.stderr)
    if r.returncode != 0:
        raise ReadFailed(f"kubectl get namespaces exited {r.returncode}: {stderr_excerpt(r.stderr)}", r.stderr)
    if lines.count(NAMESPACE_LIST_MARKER) != NAMESPACE_LIST_MARKERS or lines[-1] != NAMESPACE_LIST_MARKER:
        raise ReadFailed(f"kubectl get namespaces returned an incomplete listing: {stderr_excerpt(r.stderr)}", r.stderr)
    cut = lines.index(NAMESPACE_LIST_MARKER)
    exempt = set(lines[cut + 1 : -1])
    watched, left_out = [], set()
    for name in lines[:cut]:
        name = name.strip()
        if not name or is_system_namespace(name):
            continue
        if name in excluded or name in exempt:
            left_out.add(name)
        else:
            watched.append(name)
    return sorted(watched), left_out


def skipped_in(stderr: str) -> set[str]:
    """The resources a scan could not list, and EVENTS_MARKER when it could not
    read the events, from the report script's stderr."""
    skipped = set(SKIPPED_KIND_PATTERN.findall(stderr or ""))
    if EVENTS_NOT_READ_PATTERN.search(stderr or ""):
        skipped.add(EVENTS_MARKER)
    return skipped


def resource_names_kind(resource: str, kind: str) -> bool:
    """Whether a kubectl resource name (`deployments`, `gateways.gateway...`)
    is the plural of an object's Kind (`Deployment`, `Gateway`)."""
    plural = resource.split(".", 1)[0].lower()
    singulars = {plural, plural.rstrip("s")}
    if plural.endswith(PLURAL_IES):
        singulars.add(plural[: -len(PLURAL_IES)] + "y")
    if plural.endswith(PLURAL_ES_SUFFIXES):
        # `addresses` -> `address`; but a CRD may pluralise `cache` as
        # `caches`, so the bare `-s` cut above stays a candidate too.
        singulars.add(plural[: -len(PLURAL_ES)])
    return kind.lower() in singulars


def scan_namespace(kubeconfig: str, namespace: str, source: str, kinds: str | None, timeout: float = NAMESPACE_SCAN_TIMEOUT_SECONDS, deadline: float | None = None) -> tuple[list[dict], set[str]]:
    """The findings stall_report.py reports for one namespace, and the
    resources it could not read. Raises when the namespace could not be read
    at all, so the caller keeps its ledger rows."""
    r = run_sandbox(report_argv(namespace, kinds), timeout=timeout, kubeconfig=kubeconfig, stdin=source, deadline=deadline)
    if r.returncode == REPORT_UNREADABLE_EXIT:
        raise RuntimeError(f"no kind could be read: {stderr_excerpt(r.stderr)}")
    if r.returncode != 0:
        raise RuntimeError(f"stall_report.py exited {r.returncode}: {stderr_excerpt(r.stderr)}")
    report = parse_json(r.stdout, "stall_report.py") or {}
    return report.get(CLUSTER_REPORT_FINDINGS_KEY) or [], skipped_in(r.stderr)


def scan_cluster(kubeconfig: str, namespaces: list[str], source: str, kinds: str | None, extra_kinds: dict[str, list[str]], timeout: float, label: str, deadline: float | None = None) -> dict | None:
    """The cluster report stall_report.py's cluster mode gives for
    `namespaces`: each kind read once across the cluster, the findings split
    per namespace. None, with a note on stderr, when the report cannot be
    had (the script failed, or printed something that is not a report), in
    which case the caller reads the cluster per namespace as before; the
    cluster-wide read saves calls and never costs coverage. A timeout and a
    lost sandbox are raised, as from every other hop."""
    r = run_sandbox(cluster_report_argv(namespaces, kinds, extra_kinds), timeout=timeout, kubeconfig=kubeconfig, stdin=source, deadline=deadline)
    if r.returncode != 0:
        sys.stderr.write(f"stall_watch: {label} cluster read exited {r.returncode}; reading per namespace: {stderr_excerpt(r.stderr)}\n")
        return None
    try:
        report = parse_json(r.stdout, "stall_report.py --namespaces")
    except RuntimeError as exc:
        sys.stderr.write(f"stall_watch: {label} cluster read: {exc}; reading per namespace\n")
        return None
    if not isinstance(report, dict) or not isinstance(report.get(CLUSTER_REPORT_NAMESPACES_KEY), dict):
        sys.stderr.write(f"stall_watch: {label} cluster read printed no report; reading per namespace\n")
        return None
    return report


# --------------------------------------------------------------------------
# ledger
# --------------------------------------------------------------------------


def empty_state() -> dict:
    return {
        "version": STATE_SCHEMA_VERSION,
        "stalls": {},
        "unreadable": {},
        EPISODES_KEY: {},
        "sweep_error": None,
        INJECT_ERROR_KEY: None,
        UNROUTED_KEY: None,
        "updated_at": None,
        CURSOR_KEY: None,
        CLUSTER_RESUME_KEY: {},
        CREDENTIALS_KEY: {},
        DISCOVERED_KINDS_KEY: {},
        CLUSTER_TIMINGS_KEY: {},
        TICK_TIMING_KEY: None,
        BUDGET_EXHAUSTED_KEY: False,
        BUDGET_EXHAUSTED_VIEW_KEY: None,
        BUDGET_HELD_TICKS_KEY: 0,
    }


def load_state(path: Path, project: str | None = None) -> dict:
    """The ledger, a projectless one moved under the management project first.
    Without that project a projectless ledger comes back as it is, version
    included: the tick cannot sweep, so it saves the ledger unchanged and the
    next tick moves it. Discarding it would raise a second alert for every
    namespace with an open one."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty_state()
    return parse_state(data, project)


def parse_state(data: object, project: str | None = None) -> dict:
    """`load_state` on a ledger already read: the file's, or a run record's
    state."""
    if not isinstance(data, dict):
        return empty_state()
    if data.get("version") == PROJECTLESS_SCHEMA_VERSION and project:
        data = with_project(data, project)
    if data.get("version") not in (STATE_SCHEMA_VERSION, PROJECTLESS_SCHEMA_VERSION):
        return empty_state()
    state = empty_state()
    state.update({k: data.get(k, v) for k, v in state.items()})
    state[CLUSTER_RESUME_KEY] = valid_resume(state[CLUSTER_RESUME_KEY])
    return state


def namespace_label(value: object) -> bool:
    """Whether a value is a namespace name (a DNS-1123 label)."""
    return isinstance(value, str) and len(value) <= NAMESPACE_LABEL_MAX and NAMESPACE_LABEL.fullmatch(value) is not None


def valid_resume(value: object) -> dict[str, str]:
    """The resume map's entries a run may act on: a cluster id with all three
    parts and a namespace name. Anything else is dropped, so a garbled entry
    costs that cluster a read from its first namespace, never a task the
    gateway refuses on every run."""
    if not isinstance(value, dict):
        return {}
    return {cid: ns for cid, ns in value.items() if isinstance(cid, str) and all(split_cluster_id(cid)) and namespace_label(ns)}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + STATE_TMP_SUFFIX)
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def stable_detail(detail: str) -> str:
    return EVENT_COUNT_IN_DETAIL.sub(r"\1: ", detail)


def cluster_id(project: str, name: str, location: str) -> str:
    return f"{project}{PROJECT_SEPARATOR}{name}{CLUSTER_ID_SEPARATOR}{location}"


def split_cluster_id(cid: str) -> tuple[str, str, str]:
    head, _, location = cid.rpartition(CLUSTER_ID_SEPARATOR)
    project, _, name = head.rpartition(PROJECT_SEPARATOR)
    return project, name, location


def cluster_label(cid: str) -> str:
    project, name, location = split_cluster_id(cid)
    return f"`{project}/{name}` ({location})"


def with_project(data: dict, project: str) -> dict:
    """A projectless ledger with every cluster key moved under `project`. The
    unreadable map is dropped: every tick rewrites it."""
    prefix = f"{project}{PROJECT_SEPARATOR}"
    stalls = {prefix + k: {**e, "cluster": prefix + str(e.get("cluster", ""))} for k, e in (data.get("stalls") or {}).items()}
    cursor = data.get(CURSOR_KEY)
    if isinstance(cursor, dict) and cursor.get("cluster"):
        cursor = {**cursor, "cluster": prefix + cursor["cluster"]}
    return {
        **data,
        "version": STATE_SCHEMA_VERSION,
        "stalls": stalls,
        "unreadable": {},
        EPISODES_KEY: {prefix + k: v for k, v in (data.get(EPISODES_KEY) or {}).items()},
        CURSOR_KEY: cursor,
        CREDENTIALS_KEY: {prefix + k: v for k, v in (data.get(CREDENTIALS_KEY) or {}).items()},
        DISCOVERED_KINDS_KEY: {prefix + k: v for k, v in (data.get(DISCOVERED_KINDS_KEY) or {}).items()},
        CLUSTER_TIMINGS_KEY: {prefix + k: v for k, v in (data.get(CLUSTER_TIMINGS_KEY) or {}).items()},
    }


def ledger_key(cid: str, finding: dict) -> str:
    return LEDGER_KEY_SEPARATOR.join(
        [cid, finding.get("namespace", ""), finding.get("object", ""), finding.get("heuristic", ""), stable_detail(finding.get("detail", ""))]
    )


def scope_key(cid: str, namespace: str | None = None) -> str:
    return cid if namespace is None else f"{cid}{SCOPE_SEPARATOR}{namespace}"


def split_scope(scope: str) -> tuple[str, str | None]:
    cid, sep, namespace = scope.partition(SCOPE_SEPARATOR)
    return cid, (namespace if sep else None)


def clear_after(heuristic: str) -> int:
    return CLEAR_AFTER_MISSED_SCANS.get(heuristic, DEFAULT_CLEAR_AFTER_MISSED_SCANS)


# --------------------------------------------------------------------------
# one tick
# --------------------------------------------------------------------------

GONE = "gone"
ABSENT = "absent"
UNKNOWN = "unknown"


class Sweep:
    """What one pass over the fleet saw."""

    def __init__(self, projects: Iterable[str] = ()) -> None:
        self.projects = set(projects)
        self.rows: dict[str, dict] = {}
        #: `cluster/namespace` scopes whose scan ran this tick, and for the
        #: ones that skipped a kind or the events, what they skipped.
        self.read_scopes: set[str] = set()
        self.partial_scopes: dict[str, set[str]] = {}
        #: Every managed cluster the projects listed, whatever its status, and
        #: the projects whose listing failed or gcloud called incomplete.
        self.listed_clusters: set[str] = set()
        self.unlisted_projects: set[str] = set()
        #: Listed clusters with no Cluster Agent profile: not read, not listed
        #: here, so their rows clear the way a deleted cluster's do.
        self.unmanaged: set[str] = set()
        #: Listed clusters in a status the sweep reads, and the ones it tried
        #: this tick and could not read, for the coverage figures.
        self.sweepable_clusters: set[str] = set()
        self.failed_clusters: set[str] = set()
        #: Clusters whose namespace listing succeeded, and those namespaces.
        self.read_clusters: set[str] = set()
        self.listed_namespaces: dict[str, set[str]] = {}
        #: Namespaces those listings showed and the watch left unread, excluded
        #: by name or by the exempt annotation. Their rows go as a deleted
        #: namespace's do, and their open alerts close as excluded.
        self.excluded_namespaces: dict[str, set[str]] = {}
        #: Objects whose rows carried the exempt annotation, as `object_key`
        #: tuples. Their ledger rows go at once, and an alert they leave
        #: empty closes as exempt.
        self.exempt_objects: set[tuple[str, str, str]] = set()
        self.unreadable: dict[str, str] = {}
        #: Profiles whose cluster_identity could not be read this tick, so the
        #: projects only they name were not listed (`roster_projects`).
        self.unread_profiles: set[str] = set()
        self.budget_exhausted = False
        #: Where the budget stopped the sweep, for the next tick to start from.
        self.cursor: dict | None = None
        #: The helpers path's resume map (CLUSTER_RESUME_KEY), for the
        #: ledger; and this run's cut clusters, for the coverage line: those
        #: that resume part-way, and those cut where they started.
        self.cluster_resume: dict[str, str] = {}
        self.resume_cut: list[str] = []
        self.no_progress: list[str] = []
        #: This run's clusters whose child was sent a start (a resume entry)
        #: and failed: still mid-pass, with no progress made.
        self.failed_resume: list[str] = []
        #: This run's clusters a child read to the end from a resume point,
        #: past namespaces it did not read: not a whole read of the cluster.
        self.resumed: list[str] = []
        #: When each listed cluster's credentials were last fetched, for the
        #: ledger: the records this tick reused or renewed, less the clusters a
        #: fresh fetch did not make readable and the ones no longer listed.
        self.credentials: dict[str, str] = {}
        #: Each listed cluster's wildcard discovery, for the ledger, kept on
        #: the same terms as the credentials.
        self.discovered: dict[str, dict] = {}
        #: What each cluster the sweep reached cost (CLUSTER_TIMINGS_KEY),
        #: kept on the same terms, and the tick's own figures (TICK_TIMING_KEY).
        self.cluster_timings: dict[str, dict] = {}
        self.tick_timing: dict = {}

    @property
    def clusters(self) -> int:
        return len(self.read_clusters)

    @property
    def namespaces(self) -> int:
        return len(self.read_scopes)

    def view(self) -> dict[str, int]:
        """The projects this tick listed, each with the clusters it had in
        play there. A project whose listing failed or was incomplete is
        absent, and so is one named only by profiles whose identity could not
        be read, since nothing listed it. `tick` keeps the exhausting sweep's
        view in the ledger and compares a fitting sweep's against it."""
        counts = {project: 0 for project in self.projects - self.unlisted_projects}
        for cid in self.sweepable_clusters:
            project = split_cluster_id(cid)[0]
            # An incomplete listing's clusters are swept but do not put the
            # project back in view: the view is what the fit can vouch for.
            if project not in self.unlisted_projects:
                counts[project] = counts.get(project, 0) + 1
        return counts

    def holds_unlisted(self, cid: str) -> bool:
        """Whether a cluster this tick did not list is held rather than gone:
        its project's listing failed, or its profile is there but its identity
        did not name the project, so nothing listed the project. The one rule
        for a row (`verdict` keeps it UNKNOWN) and for a credential record
        (`sweep_fleet` keeps it), so a transient of either kind costs neither."""
        project, name, location = split_cluster_id(cid)
        if project in self.unlisted_projects:
            return True
        if fleet_scope_targets.UNRESOLVED_SCOPE_ROW in self.unlisted_projects and project not in self.projects:
            # The resolved scope could not be read, so which projects are its
            # members is unknown this tick: a project it does not name is held.
            return True
        if _record_mode:
            # A script task's roster is the gateway's sweep window: a cut one
            # holds every project above, and a whole one vouches for absence.
            return False
        return project not in self.projects and cluster_agent_for(project, name, location) is not None

    def verdict(self, entry: dict) -> str:
        """What this tick can say about a ledger row: its namespace or cluster
        is GONE from the listing, the namespace was scanned and the row was
        ABSENT, or the scope (or the row's own kind) was not read and the row
        is UNKNOWN."""
        cid, namespace = entry.get("cluster", ""), entry.get("namespace", "")
        if cid not in self.listed_clusters:
            return UNKNOWN if self.holds_unlisted(cid) else GONE
        namespaces = self.listed_namespaces.get(cid)
        if namespaces is not None and namespace not in namespaces:
            return GONE
        scope = scope_key(cid, namespace)
        if scope not in self.read_scopes:
            return UNKNOWN
        skipped = self.partial_scopes.get(scope, set())
        if EVENTS_MARKER in skipped and entry.get("heuristic") == REPEATING_WARNINGS_HEURISTIC:
            return UNKNOWN
        kind = str(entry.get("object", "")).split("/", 1)[0]
        if any(resource_names_kind(r, kind) for r in skipped if r != EVENTS_MARKER):
            return UNKNOWN
        return ABSENT

    def left_roster(self, cid: str) -> bool:
        """Whether the cluster's rows went because it lost its Cluster Agent
        profile, rather than because the cluster or namespace was deleted."""
        return cid in self.unmanaged or split_cluster_id(cid)[0] not in self.projects

    def excluded(self, scope: str) -> bool:
        """Whether the scope's rows went because its namespace was excluded
        from the watch, rather than because it was deleted."""
        cid, namespace = split_scope(scope)
        return namespace in self.excluded_namespaces.get(cid, set())

    def budget_remaining(self, started: float) -> float:
        """Seconds of TICK_BUDGET_SECONDS left, 0 once it is spent; the one
        reading of the clock a worker takes before a scan, so the same reading
        both decides whether to start it and bounds its timeout. The flag is a
        bool the workers share: a reader past the budget sets it, and every
        later reading, on any worker, is 0."""
        if self.budget_exhausted:
            return 0.0
        remaining = (CHILD_BUDGET_SECONDS if _child_mode else TICK_BUDGET_SECONDS) - (time.monotonic() - started)
        if remaining > 0:
            return remaining
        self.budget_exhausted = True
        return 0.0

    def out_of_budget(self, started: float) -> bool:
        return self.budget_remaining(started) <= 0

    def absorb(self, part: "ClusterPart") -> None:
        """Fold what one worker brought back from one cluster into the sweep.
        Called on the main thread, in sweep order, once every worker is done,
        so the sweep's maps are written by one thread and in one order
        whatever order the clusters finished in."""
        self.unreadable.update(part.unreadable)
        self.rows.update(part.rows)
        self.read_scopes |= part.read_scopes
        self.partial_scopes.update(part.partial_scopes)
        self.exempt_objects |= part.exempt_objects
        if part.failed:
            self.failed_clusters.add(part.cid)
        if part.namespaces is not None:
            self.read_clusters.add(part.cid)
            if not part.listing_omitted:
                self.listed_namespaces[part.cid] = set(part.namespaces)
                self.excluded_namespaces[part.cid] = set(part.excluded)

    def settle_budget(self, parts: list["ClusterPart"]) -> None:
        """Set the cursor and the budget entry from the parts in sweep order:
        the first cluster a worker did not start, or that the budget cut
        inside, is where the next tick resumes. Clusters after it that a
        worker had already begun when the budget ran out were read whole and
        are read again next tick, which is the price of reading several at
        once. A flag raised by a reading that every worker then outran is
        lowered: everything was read, so the fleet fit.
        A script run's cut is a child's, not the run's: see
        `_settle_record`."""
        if _record_mode:
            self._settle_record(parts)
            return
        for part in parts:
            if part.started and not part.cut:
                continue
            self.cursor = {"cluster": part.cid, "namespace": part.cut_namespace}
            self.budget_exhausted = True
            self.unreadable[BUDGET_SCOPE] = self.coverage_text()
            return
        self.budget_exhausted = False

    def _settle_record(self, parts: list["ClusterPart"]) -> None:
        """A script run's settle. The cursor goes on the first cluster no
        child started: a child cut by its own budget or the output cap
        stopped only its cluster, so the clusters after it were read. The cut
        cluster's next child starts at the namespace it stopped at
        (cluster_resume), and a cluster read to the end starts at its first
        namespace again. A cut with no namespace keeps the entry, as a failed
        or unstarted cluster does; a cut that read no namespace, whatever it
        names, made no progress. A child that stopped early on a namespace's
        timeout (a cluster-level unreadable entry, not cut and not failed)
        read the cluster part-way, not to the end: its entry stays. The fleet
        still was not read whole while any cluster is unstarted, cut or
        stopped early, or was read to the end from a resume point past its
        first namespace: that run did not read the namespaces before it, so
        the flag stays up until a run reads the cluster from the top."""
        self.resume_cut, self.no_progress, self.resumed, self.failed_resume = [], [], [], []
        self.stopped_early: list[str] = []
        for part in parts:
            if not part.started:
                if self.cursor is None:
                    self.cursor = {"cluster": part.cid, "namespace": None}
            elif part.cut:
                if part.cut_namespace:
                    self.cluster_resume[part.cid] = part.cut_namespace
                if part.cid in self.cluster_resume:
                    self.resume_cut.append(part.cid)
                if part.cut_namespace is None or part.cut_namespace == part.start_namespace or not part.read_scopes:
                    self.no_progress.append(part.cid)
            elif part.failed:
                # A child sent a start (child_task sends one exactly when the
                # cluster has an entry) that failed keeps its entry: the
                # cluster is still mid-pass, and this run moved it no further.
                if part.cid in self.cluster_resume:
                    self.failed_resume.append(part.cid)
            elif scope_key(part.cid) in part.unreadable:
                # Stopped early: a namespace's read timed out with budget left,
                # and the child skipped the rest of the cluster this run. Not
                # read to the end, so the entry stays and the cluster resumes
                # where it was.
                self.stopped_early.append(part.cid)
                if part.cid in self.cluster_resume:
                    self.resume_cut.append(part.cid)
            else:
                self.cluster_resume.pop(part.cid, None)
                if resumed_past_namespaces(part):
                    self.resumed.append(part.cid)
        self.budget_exhausted = (self.cursor is not None or bool(self.resumed) or bool(self.failed_resume)
                                 or bool(self.stopped_early)
                                 or any(p.started and p.cut for p in parts))
        if self.budget_exhausted:
            self.unreadable[BUDGET_SCOPE] = self.coverage_text()

    def coverage_text(self) -> str:
        """What an exhausted sweep covered and where the next tick picks up:
        the clusters read of the ones it could sweep (listed, in a status it
        reads), the namespaces read, the clusters it tried and could not read,
        and where the cursor stands. Called by `settle_budget` once it has set
        the cursor. On a fleet the budget does not cover, a cluster is read
        across consecutive ticks, so this is the operator's interval, not the
        schedule."""
        failed = f"; {len(self.failed_clusters)} could not be read" if self.failed_clusters else ""
        # A helpers run's cut clusters: how many resume part-way, and which
        # were cut where they started, so made no progress (#11242).
        cut = ""
        if self.resume_cut:
            n = len(self.resume_cut)
            cut += f"; {n} cluster resumes part-way" if n == 1 else f"; {n} clusters resume part-way"
        if self.no_progress:
            named = ", ".join(cluster_label(c) for c in self.no_progress[:NO_PROGRESS_NAMED])
            more = len(self.no_progress) - NO_PROGRESS_NAMED
            named += f" and {more} more" if more > 0 else ""
            cut += f"; no progress in {named}, cut where it started (#11242)"
        if self.failed_resume:
            # Named from the resume entry the failed child was sent.
            named = ", ".join(f"{cluster_label(c)} at namespace `{self.cluster_resume[c]}`"
                              for c in self.failed_resume[:NO_PROGRESS_NAMED])
            more = len(self.failed_resume) - NO_PROGRESS_NAMED
            named += f" and {more} more" if more > 0 else ""
            cut += f"; no progress in {named}, its child failed where it resumed"
        if self.resumed:
            # Read to the end from where it resumed: its namespaces before
            # that point were read on an earlier run, not this one.
            n = len(self.resumed)
            cut += (f"; {n} cluster was read from where it resumed, not from its first namespace" if n == 1
                    else f"; {n} clusters were read from where they resumed, not from their first namespace")
        read = f"read {self.clusters} of {len(self.sweepable_clusters)} clusters ({self.namespaces} namespaces){failed}"
        if self.cursor is None:
            # Every cluster was asked, and some were cut part-way.
            return f"{read}; the next tick starts from the top{cut}"
        resume = cluster_label(self.cursor["cluster"])
        if self.cursor.get("namespace"):
            resume += f" at namespace `{self.cursor['namespace']}`"
        # On a helpers run the tick's reach is its delegate rounds (their
        # width, how many the gateway allows and the gate let start), not a
        # time budget, so the line says that.
        used = _record_coverage.get("rounds_used", 1)
        reach = ("one delegate round" if used == 1 else f"{used or 'no'} delegate rounds") if _record_mode else f"sweep budget of {TICK_BUDGET_SECONDS}s"
        return (
            f"{reach} exhausted: {read}; "
            f"the rest were not read this tick; the next tick resumes at {resume}{cut}"
        )



def resumed_past_namespaces(part: "ClusterPart") -> bool:
    """Whether a script child that was given a start namespace left listed
    namespaces before it unread, so its read to the end was not a whole read
    of the cluster. The child walks the sorted listing from its start, so with
    the whole listing that is: some listed namespace sorts before the start
    (one no longer listed resumes at the first listed namespace after it).
    With the listing omitted only the namespaces read are known: one read
    before the start says the child read from the first namespace; else it is
    counted as resumed, so the flag errs up, never down."""
    start = part.start_namespace
    if start is None:
        return False
    if part.namespaces is not None and not part.listing_omitted:
        return any(ns < start for ns in part.namespaces)
    return not any(ns is not None and ns < start for ns in (split_scope(s)[1] for s in part.read_scopes))


#: What one scope may fail with and the sweep carry on. SandboxUnavailable is a
#: RuntimeError, so the handlers re-raise it first: with the sandbox gone
#: nothing else this tick can succeed, and the tick reports one sweep failure.
READ_FAILURES = (RuntimeError, subprocess.TimeoutExpired, OSError)


def rotate_to_cursor(sweepable: list, cursor: dict | None) -> list:
    """Start from the cluster an exhausted sweep stopped at, wrapping around,
    so a fleet the budget cannot cover is still read in full over ticks."""
    if not cursor:
        return sweepable
    for i, (cid, _) in enumerate(sweepable):
        if cid == cursor.get("cluster"):
            return sweepable[i:] + sweepable[:i]
    return sweepable


def profile_identity(home: Path) -> dict[str, str] | None:
    """The profile's cluster_identity, or None when it is absent or cannot be
    read. The file is in the model-writable agent home, so a malformed one
    reads as absent rather than failing every project's sweep."""
    from cluster_agent_profile import read_cluster_identity  # lazy, as in cluster_agent_for

    try:
        return read_cluster_identity(home)
    except Exception:  # noqa: BLE001 - any unreadable file is an absent identity
        return None


def roster_projects(scope: fleet_scope_targets.ScopeClusters | None = None) -> tuple[set[str], dict[str, str]]:
    """The projects the Cluster Agent profiles' identities name, and a ledger
    entry for each profile whose identity names none: the profiles walk
    `fleet_scope_targets.list_scope_clusters` makes outside spec.mode: next."""
    if scope is None:
        scope = fleet_scope_targets.list_scope_clusters(gitops_workspace.agent_home())
    projects = {entry.project for entry in scope.projects}
    unread = {f"{PROFILE_SCOPE} {name}": NO_IDENTITY_REASON for name in scope.unidentified_profiles}
    return projects, unread


def list_projects(projects: list[str], first: str, started: float) -> dict[str, tuple[list[dict], str | None] | Exception]:
    """Every project's listing, or what it failed with; a listing still
    running at the deadline fails with TimeoutExpired. `first` starts the
    budget, so it gets gcloud's whole timeout."""
    deadline = started + LIST_BUDGET_SECONDS

    def listing(project: str, timeout: float) -> tuple[list[dict], str | None] | Exception:
        try:
            return list_clusters(project, timeout=timeout)
        except sandbox_exec.SandboxUnavailable:
            raise
        except READ_FAILURES as exc:
            return exc

    def within_budget(project: str) -> tuple[list[dict], str | None] | Exception:
        return listing(project, max(1.0, min(CLUSTER_LIST_TIMEOUT_SECONDS, deadline - time.monotonic())))

    results = {first: listing(first, CLUSTER_LIST_TIMEOUT_SECONDS)}
    rest = [p for p in projects if p != first]
    if not rest:
        return results
    pool = ThreadPoolExecutor(max_workers=min(LIST_WORKERS, len(rest)))
    futures = {project: pool.submit(within_budget, project) for project in rest}
    done, _ = wait(futures.values(), timeout=max(0.0, deadline + LIST_GRACE_SECONDS - time.monotonic()))
    pool.shutdown(wait=False, cancel_futures=True)
    for project, future in futures.items():
        # result() re-raises a lost sandbox from the worker.
        results[project] = future.result() if future in done else subprocess.TimeoutExpired("gcloud container clusters list", LIST_BUDGET_SECONDS)
    return results


class ClusterPart:
    """What one worker brought back from one cluster. The workers write
    nothing shared: each fills a part, and `Sweep.absorb` folds the parts in
    sweep order on the main thread."""

    def __init__(self, cid: str) -> None:
        self.cid = cid
        #: The worker got to the cluster before the budget ran out.
        self.started = False
        #: The budget stopped the sweep in this cluster: before its read
        #: (resume at the cluster) or before a namespace's per-namespace read
        #: (resume at that namespace).
        self.cut = False
        self.cut_namespace: str | None = None
        #: The namespaces its listing showed, None when the cluster could not
        #: be read, and the ones left unread as excluded or exempt.
        self.namespaces: list[str] | None = None
        #: A child's part too big to carry its whole listing: only the
        #: namespaces it read came back, so no row reads as GONE from it.
        self.listing_omitted = False
        self.excluded: set[str] = set()
        self.failed = False
        self.unreadable: dict[str, str] = {}
        self.rows: dict[str, dict] = {}
        self.read_scopes: set[str] = set()
        self.partial_scopes: dict[str, set[str]] = {}
        self.exempt_objects: set[tuple[str, str, str]] = set()
        #: CREDENTIAL_SET, CREDENTIAL_DROP or None: how the cluster's
        #: credential record changes.
        self.credential: str | None = None
        #: A discovery this tick ran or moved a window in, else None.
        self.discovery: dict | None = None
        #: The cluster's CLUSTER_TIMINGS_KEY record, None when not started.
        self.timing: dict | None = None
        #: The namespace a script child was asked to start from, else None.
        self.start_namespace: str | None = None


class SweepContext:
    """What every worker reads and none writes: the tick's time and clock,
    the ledger's records as the tick began, the script source, the knobs,
    the cursor, the resume map a script run's children start from, and the
    sweep whose budget flag they share. The discovery refresh count is the
    one thing they take turns on."""

    def __init__(self, sweep: Sweep, now: str, started: float, source: str, cursor: dict | None, records: dict, discoveries: dict, timings: dict,
                 resume: dict | None = None) -> None:
        self.sweep = sweep
        self.now = now
        self.started = started
        self.source = source
        self.cursor = cursor
        self.records = records
        self.discoveries = discoveries
        self.timings = timings
        self.resume = dict(resume or {})
        self.excluded = excluded_namespaces()
        self.wildcards = wildcard_kinds()
        self._refreshed = 0
        self._refresh_lock = threading.Lock()

    def claim_refresh(self, record: dict | None, candidates: list[str]) -> bool:
        """Whether this cluster's discovery runs this tick (`discovery_due`),
        counting a refresh of an existing record against
        DISCOVERY_REFRESHES_PER_TICK under a lock, so two workers cannot both
        take the last refresh."""
        with self._refresh_lock:
            if not discovery_due(record, self.now, self._refreshed, candidates):
                return False
            if record is not None:
                self._refreshed += 1
            return True


def read_cluster(ctx: SweepContext, cid: str) -> ClusterPart:
    """One cluster's sweep, on a worker: its credentials and its namespaces,
    then, when it has a namespace to watch, its served kinds, its wildcard
    discovery when due, the cluster-wide read, and the per-namespace read for
    whatever that could not read whole.
    Returns the part; raises only for a lost sandbox, which ends the tick: the
    raising worker lowers the budget flag itself, so every other worker stops
    at its next check rather than when the main thread sees the exception."""
    try:
        return read_cluster_part(ctx, cid)
    except BaseException:
        ctx.sweep.budget_exhausted = True
        raise


def read_cluster_part(ctx: SweepContext, cid: str) -> ClusterPart:
    part = ClusterPart(cid)
    sweep = ctx.sweep
    if sweep.out_of_budget(ctx.started):
        return part
    part.started = True
    now = ctx.now
    project, name, location = split_cluster_id(cid)
    cluster_clock = time.perf_counter()
    scans = 0  # namespaces scanned on this cluster, for its timing record
    carried_seconds = 0.0  # what the tick the budget cut here had already spent
    fetched = False  # a fetch was attempted this tick: at most one per cluster
    wrote = False  # that fetch returned, so gcloud wrote the kubeconfig
    readable = False  # the namespace read on it returned
    try:
        if _child_mode:
            # A stall-scan child reads through the broker, which fetches and
            # holds the target's kubeconfig itself: nothing to fetch here.
            kubeconfig = None
            namespaces, left_out = list_namespaces(kubeconfig, ctx.excluded)
        else:
            if credentials_current(ctx.records.get(cid), now):
                kubeconfig = kubeconfig_path(project, name, location)
            else:
                fetched = True
                kubeconfig = fetch_credentials(project, name, location)
                wrote = True
            try:
                namespaces, left_out = list_namespaces(kubeconfig, ctx.excluded)
            except READ_FAILURES as exc:
                # A reused kubeconfig the shim or the cluster refused -- the
                # sandbox restarted and the file is gone, or the cluster was
                # recreated: fetch once more and retry this one call. A fetch
                # this tick is not repeated for the same failure, and a failure
                # that says nothing about the kubeconfig (a timeout, a proxy
                # refusal, an API error) gets no fetch: it would not repair it,
                # and on a saturated tick it would be one more gcloud per
                # cluster at the proxy that just said it was busy.
                if fetched or isinstance(exc, sandbox_exec.SandboxUnavailable) or not refetch_repairs(exc):
                    raise
                # Set before the fetch: a repair fetch that fails has not made
                # the cluster readable either, so the record it was meant to
                # replace goes, and the next tick fetches first rather than
                # failing the same read on the same stub again.
                fetched = True
                kubeconfig = fetch_credentials(project, name, location)
                wrote = True
                namespaces, left_out = list_namespaces(kubeconfig, ctx.excluded)
        # The namespace read is what proves the kubeconfig: a fetch whose
        # kubeconfig just listed namespaces is recorded here, before the
        # discovery call, whose failure says nothing about the kubeconfig.
        readable = True
        if fetched:
            part.credential = CREDENTIAL_SET
        kinds, dropped = None, set()
        # The wildcard's kinds, per namespace, from this cluster's
        # discovery record, redone when due. A discovery that fails holds
        # the kinds it could not read; it never makes the cluster unreadable.
        extra_kinds, held, cut, next_turns = {}, set(), {}, {}
        record = ctx.discoveries.get(cid)
        # A cluster with no namespace to watch asks for no kind, so the
        # served-kinds call and the wildcard discovery are skipped. It is
        # still read: its listing stands, with 0 namespaces. Its discovery
        # record stays as it was until it has a namespace to watch again.
        if namespaces:
            served = served_kinds(kubeconfig)
            kinds, dropped = kinds_for(served)
            candidates = wildcard_candidates(served, ctx.wildcards)
            if candidates and not sweep.out_of_budget(ctx.started) and ctx.claim_refresh(record, candidates):
                record = discover_kinds(kubeconfig, candidates, now, record, set(namespaces))
                part.discovery = record
            if ctx.wildcards and (candidates or record is not None):
                extra_kinds, held, cut, next_turns = wildcard_kinds_for(record, candidates, ctx.wildcards, cluster_label(cid))
    except sandbox_exec.SandboxUnavailable:
        raise
    except READ_FAILURES as exc:
        part.unreadable[scope_key(cid)] = failure_text(exc)
        part.failed = True
        # A fetch that failed, or whose kubeconfig the read indicted (a
        # REFETCH_SIGNALS failure), is no record to reuse. Every other
        # record stays, and a fetch gcloud completed whose read then failed
        # for a reason no fetch repairs is recorded as if it had read: the
        # kubeconfig is written, and a dark cluster on its fetch tick would
        # otherwise pay the describe and the fetch on every tick it stays
        # dark. The trade is a kubeconfig gcloud wrote but that is wrong
        # without saying so, held for a day rather than re-described every
        # tick. The next tick reads on it again, and one bad tick does not
        # put the fleet back on the fetch-everything path.
        if fetched and not readable:
            part.credential = CREDENTIAL_SET if wrote and not refetch_repairs(exc) else CREDENTIAL_DROP
        part.timing = timing_record(now, cluster_clock, 0, 0)
        return part
    part.namespaces = list(namespaces)
    part.excluded = set(left_out)
    if ctx.cursor and ctx.cursor.get("cluster") == cid:
        # The tick the budget cut here: the timing record carries on from the
        # cut, so what this tick adds completes the pass over the cluster
        # and the record says what the whole pass cost rather than this
        # tick's slice of it. The reads resume at the cursor's namespace; the
        # namespaces before it were read then and are unknown now, not gone.
        previous = ctx.timings.get(cid)
        if previous and previous.get(TIMING_CUT_KEY):
            carried_seconds = previous.get(TIMING_SECONDS_KEY) or 0.0
            scans = previous.get(TIMING_SCANS_KEY) or 0
        if ctx.cursor.get("namespace") in namespaces:
            namespaces = namespaces[namespaces.index(ctx.cursor["namespace"]):]
        elif _child_mode and isinstance(ctx.cursor.get("namespace"), str):
            # A stall-scan child whose start namespace is gone resumes at the
            # first listed one after it (the listing is sorted), so the
            # namespaces before it, read on an earlier run, are not read
            # again; past every listed one, it reads none. The Hermes tick's
            # cursor reads from the first namespace, as before.
            namespaces = namespaces[bisect.bisect_left(namespaces, ctx.cursor["namespace"]):]
    # The cluster-wide read, over the namespaces that ask for a kind: one
    # with nothing to ask (an explicit list of wildcards alone, none of whose
    # kinds have objects there) is read without a call, as before.
    report: dict | None = None
    wanted = [ns for ns in namespaces if join_kinds(kinds, extra_kinds.get(ns)) != ""]
    deadline = ctx.started + TICK_BUDGET_SECONDS
    remaining = sweep.budget_remaining(ctx.started)
    if remaining <= 0:
        part.cut = True
        namespaces = []
    elif wanted:
        try:
            report = scan_cluster(kubeconfig, wanted, ctx.source, kinds, extra_kinds, min(CLUSTER_SCAN_TIMEOUT_SECONDS, remaining), cluster_label(cid), deadline)
        except sandbox_exec.SandboxUnavailable:
            raise
        except subprocess.TimeoutExpired as exc:
            if sweep.out_of_budget(ctx.started):
                # The budget, not the cluster: resume here next tick.
                part.cut = True
                namespaces = []
            else:
                sys.stderr.write(f"stall_watch: {cluster_label(cid)} cluster read {failure_text(exc)}; reading per namespace\n")
    for namespace in namespaces:
        namespace_kinds = join_kinds(kinds, extra_kinds.get(namespace))
        findings: list[dict] = []
        unread: set[str] = set()
        # What the per-namespace read is still asked for: nothing when the
        # namespace asks for no kind (an explicit list of wildcards alone,
        # none with objects here); the kinds the cluster-wide read could not
        # read whole, of the ones this namespace asks for, when the report
        # covers the namespace; everything, when it does not.
        # `needed` is the --kind value of the namespace's own read: "" when
        # there is nothing left to read here, None for every kind (the
        # `all` list), as join_kinds spells them.
        covered = False  # the report has this namespace: its rows stand whatever the leftover read does
        pending: list[str] = []
        if namespace_kinds == "":
            needed = ""
        elif report is not None and not report.get(CLUSTER_REPORT_EVENTS_FALLBACK_KEY) and namespace in report[CLUSTER_REPORT_NAMESPACES_KEY]:
            covered = True
            findings = list((report[CLUSTER_REPORT_NAMESPACES_KEY][namespace] or {}).get(CLUSTER_REPORT_FINDINGS_KEY) or [])
            asked = None if namespace_kinds is None else set(namespace_kinds.split(KINDS_SEPARATOR))
            pending = [k for k in report.get(CLUSTER_REPORT_FALLBACK_KEY) or [] if asked is None or k in asked]
            needed = KINDS_SEPARATOR.join(pending)
        else:
            needed = namespace_kinds
        if needed != "":
            remaining = sweep.budget_remaining(ctx.started)
            if remaining <= 0:
                part.cut = True
                part.cut_namespace = namespace
                break
            try:
                more, unread = scan_namespace(kubeconfig, namespace, ctx.source, needed, min(NAMESPACE_SCAN_TIMEOUT_SECONDS, remaining), deadline)
            except sandbox_exec.SandboxUnavailable:
                raise
            except subprocess.TimeoutExpired as exc:
                if sweep.out_of_budget(ctx.started):
                    part.cut = True
                    part.cut_namespace = namespace
                    break
                part.unreadable[scope_key(cid)] = (
                    f"namespace {namespace} {failure_text(exc)}; the cluster's remaining namespaces were skipped this tick"
                )
                break
            except READ_FAILURES as exc:
                if not covered:
                    part.unreadable[scope_key(cid, namespace)] = failure_text(exc)
                    continue
                # The leftover kinds failed here too (a kind no identity can
                # list fails at both scopes, and a read of those kinds alone
                # exits 2). The report's rows for the other kinds stand, the
                # namespace was read, and the leftover kinds are held, as a
                # kind the old single read skipped was.
                more, unread = [], set(pending)
            findings += more
        scans += 1
        part.read_scopes.add(scope_key(cid, namespace))
        if namespace in next_turns and isinstance(record, dict):
            # The namespace was read: its window moves on for the next
            # tick that reads it, and only then. On a copy: the ledger's
            # record is the main thread's to write.
            turns = dict(record.get(DISCOVERY_TURN_KEY) or {}) if isinstance(record.get(DISCOVERY_TURN_KEY), dict) else {}
            turns[namespace] = next_turns[namespace]
            record = {**record, DISCOVERY_TURN_KEY: turns}
            part.discovery = record
        # A kind the cluster does not serve holds its rows without making
        # the namespace unreadable: most clusters lack some optional CRD.
        # So does a wildcard kind discovery could not read or the cap cut.
        not_asked = unread | dropped | (held - set(extra_kinds.get(namespace, []))) | cut.get(namespace, set())
        if not_asked:
            part.partial_scopes[scope_key(cid, namespace)] = not_asked
        if unread:
            part.unreadable[scope_key(cid, namespace)] = f"partial: {', '.join(sorted(unread))} not read"
        elif cut.get(namespace):
            part.unreadable[scope_key(cid, namespace)] = (
                f"partial: {len(cut[namespace])} wildcard kinds wait their turn behind the {WILDCARD_KINDS_CAP} read this tick: "
                f"{', '.join(sorted(cut[namespace]))}"
            )
        for f in findings:
            # An object with the exempt annotation: its rows are not the
            # watch's to alert on, and its ledger rows go this tick.
            if f.get(EXEMPT_FIELD):
                part.exempt_objects.add((cid, f.get("namespace", namespace), f.get("object", "")))
                continue
            part.rows[ledger_key(cid, f)] = {
                "cluster": cid,
                "namespace": f.get("namespace", namespace),
                "object": f.get("object", ""),
                "heuristic": f.get("heuristic", ""),
                "detail": f.get("detail", ""),
                "stalled_for": f.get("stalled_for", ""),
                # The object's own age, which the minimum-age gate reads.
                "stalled_seconds": f.get("stalled_seconds", 0),
            }
    # Recorded whether the loop ran out or the budget cut it; the cut is
    # its own field, because a cluster with a namespace it could not read
    # also scans fewer than it listed.
    part.timing = timing_record(now, cluster_clock, len(part.namespaces), scans, part.cut, carried_seconds)
    return part


def sweep_fleet(
    management_project: str,
    cursor: dict | None = None,
    credentials: dict[str, str] | None = None,
    now: str | None = None,
    discovered: dict[str, dict] | None = None,
    cluster_timings: dict[str, dict] | None = None,
    cluster_resume: dict[str, str] | None = None,
) -> Sweep:
    """Sweep the management project and every project on the roster. One
    project's listing failing holds that project's rows; every listing failing
    fails the sweep. `credentials` is the ledger's record of when each
    cluster's kubeconfig was last fetched (see CREDENTIALS_KEY), `discovered`
    its record of each cluster's wildcard discovery (DISCOVERED_KINDS_KEY),
    `cluster_timings` its record of what each cluster cost to read
    (CLUSTER_TIMINGS_KEY), `cluster_resume` a script run's resume map
    (CLUSTER_RESUME_KEY), and `now` the tick's time, which a fetch, a
    discovery or a read this tick is recorded as."""
    # A script task on the helpers profile lists nothing itself: its clusters
    # are the gateway's scope-checked sweep part (record_listing).
    listed = record_listing(management_project) if _record_mode else None
    if listed is not None:
        sweep, listed_sweepable = listed
        return _read_and_settle(sweep, listed_sweepable, management_project, cursor, credentials, now, discovered, cluster_timings, listing_seconds=0.0,
                                cluster_resume=cluster_resume)
    scope = fleet_scope_targets.list_scope_clusters(gitops_workspace.agent_home(), management_project=management_project)
    # Under spec.mode: next the resolved scope answers (#5621): the management
    # and explicit projects are listed live, a member project's clusters come
    # from the scope publisher's list, and a member nothing listed is held as
    # a failed listing is. Outside it, the profiles' projects are listed live.
    entries = scope.by_project() if scope.next_mode else {}
    if scope.next_mode:
        sweep = Sweep({management_project} | set(entries))
        live = {management_project} | {p for p, e in entries.items() if e.status == fleet_scope_targets.STATUS_LIST_LIVE}
    else:
        projects, unread_profiles = roster_projects(scope)
        sweep = Sweep({management_project} | projects)
        sweep.unread_profiles = set(unread_profiles)
        sweep.unreadable.update(unread_profiles)
        live = sweep.projects
    started = time.monotonic()
    clock = time.perf_counter()
    failures: dict[str, Exception] = {}
    listings = list_projects(sorted(live), management_project, started)
    listing_seconds = seconds_since(clock)
    # Every listed cluster is registered before any is read: a cluster the
    # budget never reaches is unread, not gone.
    sweepable = []
    resolved_listed = False
    for project in sorted(sweep.projects):
        resolved = False
        if project in listings:
            listing = listings[project]
        elif entries[project].status == fleet_scope_targets.STATUS_UNREAD:
            sweep.unlisted_projects.add(project)
            sweep.unreadable[f"{LISTING_SCOPE} {project}"] = entries[project].reason or ""
            continue
        else:
            # The publisher's probe listed names and locations, not statuses:
            # each is swept, and one that is not serving fails its read.
            listing = ([{"name": name, "location": location, "status": ""} for _, location, name in entries[project].clusters or ()], None)
            resolved = resolved_listed = True
        if isinstance(listing, Exception):
            failures[project] = listing
            sweep.unlisted_projects.add(project)
            sweep.unreadable[f"{LISTING_SCOPE} {project}"] = failure_text(listing)
            continue
        clusters, incomplete = listing
        if scope.next_mode:
            # The reader leaves an excluded cluster out of a member's listing; it
            # has left the roster all the same, so an alert open on it closes as
            # the roster's, not as a stall that cleared.
            for excluded_project, location, name in scope.excluded_clusters:
                if excluded_project == project:
                    sweep.unmanaged.add(cluster_id(project, name, location))
        if incomplete:
            sweep.unlisted_projects.add(project)
            sweep.unreadable[f"{LISTING_SCOPE} {project}"] = f"incomplete: {incomplete}"
        for cluster in clusters:
            cid = cluster_id(project, cluster["name"], cluster["location"])
            if scope.next_mode:
                # The cluster agent is one `cluster` AgentProfile with a target
                # now (#3658): a cluster in the resolved scope and not excluded
                # is swept, profile or none. An excluded one is not a gap.
                if not scope.admits(project, cluster["location"], cluster["name"]):
                    sweep.unmanaged.add(cid)
                    continue
            elif cluster_agent_for(project, cluster["name"], cluster["location"]) is None:
                sweep.unmanaged.add(cid)
                sweep.unreadable[scope_key(cid)] = NO_PROFILE_REASON
                continue
            sweep.listed_clusters.add(cid)
            if resolved or cluster["status"] in SWEEPABLE_CLUSTER_STATUSES:
                sweepable.append((cid, cluster))
                sweep.sweepable_clusters.add(cid)
            else:
                sweep.unreadable[scope_key(cid)] = f"status={cluster['status'] or 'unknown'}"
    if len(failures) == len(live) and not resolved_listed:
        raise failures[management_project]
    return _read_and_settle(sweep, sweepable, management_project, cursor, credentials, now, discovered, cluster_timings,
                            listing_seconds=listing_seconds, started=started, clock=clock, cluster_resume=cluster_resume)


def _read_and_settle(sweep: Sweep, sweepable: list, management_project: str, cursor: dict | None,
                     credentials: dict[str, str] | None, now: str | None, discovered: dict[str, dict] | None,
                     cluster_timings: dict[str, dict] | None, *, listing_seconds: float,
                     started: float | None = None, clock: float | None = None, cluster_resume: dict[str, str] | None = None) -> Sweep:
    """Read the listed clusters and fold their parts into the sweep: the half
    of sweep_fleet after the listing, shared by the live listing and a script
    task's gateway-listed one."""
    records = dict(credentials or {})
    discoveries = dict(discovered or {})
    timings = dict(cluster_timings or {})
    now = now or now_iso()
    started = time.monotonic() if started is None else started
    clock = time.perf_counter() if clock is None else clock
    source = report_source()
    # Clusters are read SCAN_WORKERS at a time, in cursor order. Each worker
    # fills a ClusterPart and shares nothing but the budget flag; the parts
    # are folded here, in sweep order, once every worker is done, so the
    # ledger reads the same whatever order the clusters finished in. A lost
    # sandbox on any worker ends the tick: the pending clusters are dropped
    # and the tick reports one sweep failure, as before.
    order = [cid for cid, _ in rotate_to_cursor(sweepable, cursor)]
    ctx = SweepContext(sweep, now, started, source, cursor, records, discoveries, timings, resume=cluster_resume)
    sweep.cluster_resume = dict(cluster_resume or {})
    parts: list[ClusterPart] = []
    if order and _record_mode:
        parts = delegate_parts(ctx, order)
    elif order:
        pool = ThreadPoolExecutor(max_workers=min(SCAN_WORKERS, len(order)))
        futures = [pool.submit(read_cluster, ctx, cid) for cid in order]
        try:
            parts = [future.result() for future in futures]
        except BaseException:
            # A worker raised (a lost sandbox): the budget flag stops every
            # other worker at its next check, the pending clusters are
            # dropped, and the running ones are waited for, so no worker is
            # still reading when the tick records the failure.
            sweep.budget_exhausted = True
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
    for part in parts:
        sweep.absorb(part)
        if part.credential == CREDENTIAL_SET:
            records[part.cid] = now
        elif part.credential == CREDENTIAL_DROP:
            records.pop(part.cid, None)
        if part.discovery is not None:
            discoveries[part.cid] = part.discovery
        if part.timing is not None:
            timings[part.cid] = part.timing
    sweep.settle_budget(parts)
    # Clusters the budget never reached keep their records, and so does every
    # unlisted cluster whose rows `verdict` holds (`holds_unlisted`): a listing
    # that fails once, or an identity file unreadable for one tick, must not
    # cost a project its fetches. Clusters gone from the listing lose theirs,
    # as their rows go.
    sweep.credentials = {
        cid: at
        for cid, at in records.items()
        if cid in sweep.listed_clusters or sweep.holds_unlisted(cid)
    }
    sweep.discovered = {
        cid: record
        for cid, record in discoveries.items()
        if cid in sweep.listed_clusters or sweep.holds_unlisted(cid)
    }
    sweep.cluster_timings = {
        cid: record
        for cid, record in timings.items()
        if cid in sweep.listed_clusters or sweep.holds_unlisted(cid)
    }
    # A resume entry goes only with a cluster the sweep vouches gone, as its
    # rows do: a cut sweep window holds every cluster outside it.
    sweep.cluster_resume = {
        cid: namespace
        for cid, namespace in sweep.cluster_resume.items()
        if cid in sweep.listed_clusters or sweep.holds_unlisted(cid)
    }
    # `tick` fills TIMING_SECONDS_KEY once the alerts are raised and closed; a
    # ledger saved before then (an alert's persist, then a tick that died)
    # shows None there, which says the tick did not reach its end.
    sweep.tick_timing = {
        TIMING_AT_KEY: now,
        TIMING_SECONDS_KEY: None,
        TIMING_SWEEP_KEY: seconds_since(clock),
        TIMING_LISTING_KEY: listing_seconds,
        TIMING_CLUSTERS_KEY: sweep.clusters,
        TIMING_SCANS_KEY: sweep.namespaces,
    }
    return sweep


def object_key(row: dict) -> tuple[str, str, str]:
    return (row.get("cluster", ""), row.get("namespace", ""), row.get("object", ""))


def diff_and_update(state: dict, sweep: Sweep, now: str) -> tuple[dict, dict]:
    """Fold the sweep into the ledger. Returns the objects that started stalling
    this tick and the objects whose last row cleared, each grouped by
    `cluster/namespace` scope."""
    previous = state["stalls"]
    current = dict(previous)
    # The earliest sighting per object. A row's key carries its detail, so a
    # generation-lag row gets a new key on every spec write; its new row keeps
    # the object's first sighting, or a spec written more often than the
    # minimum stall age would hold the stall forever.
    first_seen_by_object: dict[tuple[str, str, str], str] = {}
    for entry in previous.values():
        seen = str(entry.get("first_seen") or "")
        if seen and (object_key(entry) not in first_seen_by_object or seen < first_seen_by_object[object_key(entry)]):
            first_seen_by_object[object_key(entry)] = seen
    for key, row in sweep.rows.items():
        entry = previous.get(key)
        if entry is None:
            entry = {**row, "first_seen": first_seen_by_object.get(object_key(row), now)}
        current[key] = {**entry, **row, "last_seen": now, "missed": 0}
    for key, entry in previous.items():
        if key in sweep.rows:
            continue
        if object_key(entry) in sweep.exempt_objects:
            del current[key]
            continue
        verdict = sweep.verdict(entry)
        if verdict == UNKNOWN:
            continue
        missed = int(entry.get("missed") or 0) + 1
        if verdict == GONE or missed >= clear_after(entry.get("heuristic", "")):
            del current[key]
        else:
            current[key] = {**entry, "missed": missed}
    state["stalls"] = current
    state["unreadable"] = dict(sweep.unreadable)
    state["updated_at"] = now
    known_before = {object_key(e) for e in previous.values()}
    known_after = {object_key(e) for e in current.values()}
    new_by_scope: dict[str, list[dict]] = {}
    for row in sweep.rows.values():
        if object_key(row) not in known_before:
            new_by_scope.setdefault(scope_key(row["cluster"], row["namespace"]), []).append(row)
    cleared_by_scope: dict[str, list[dict]] = {}
    for entry in previous.values():
        if object_key(entry) not in known_after:
            cleared_by_scope.setdefault(scope_key(entry["cluster"], entry["namespace"]), []).append(entry)
    return new_by_scope, cleared_by_scope


# --------------------------------------------------------------------------
# the alert hand-off
# --------------------------------------------------------------------------


def session_kv(path: str, body: dict | None = None, method: str = "") -> dict:
    """One call to the Session KV server on the pod's loopback, authenticated
    the way findings_nudge.py authenticates; SESSION_KV_API_KEY survives into a
    no_agent child."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {CONTENT_TYPE_HEADER: JSON_CONTENT_TYPE} if data is not None else {}
    token = (os.environ.get(SESSION_KV_AUTH_ENV) or "").strip()
    if token:
        headers[AUTH_HEADER] = f"{BEARER_PREFIX}{token}"
    request = urllib.request.Request(
        f"{SESSION_KV_URL}{path}", data=data, headers=headers, method=method or ("POST" if data is not None else "GET")
    )
    # Callers handle HTTPError, OSError and ValueError, so every other way the
    # answer can fail to arrive whole is a ValueError here.
    try:
        with _SESSION_KV_OPENER.open(request, timeout=SESSION_KV_TIMEOUT_SECONDS) as response:
            answer = json.loads(response.read().decode("utf-8") or "{}")
    except http.client.HTTPException as exc:  # a body cut short, a status line that is not HTTP
        if isinstance(exc, OSError):
            raise  # RemoteDisconnected: the server went away, which is unreachable
        raise ValueError(f"the Session KV server's answer was malformed: {exc!r}") from exc
    if not isinstance(answer, dict):
        raise ValueError(f"the Session KV server answered {type(answer).__name__}, not a JSON object")
    return answer


def stall_payload(project: str, cluster: str, location: str, namespace: str, assignee: str, rows: list[dict], first_seen: str) -> dict:
    """The record a new episode hands the Session KV server. A row's detail
    stays out: condition reasons, spec paths, referent names and event messages
    are text a tenant writes, and the Cluster Agent reads them again when it
    runs the skill."""
    objects = [
        {"object": r["object"][:MAX_NAME_CHARS], "heuristic": r["heuristic"], "stalled_for": r.get("stalled_for") or ""}
        for r in sorted(rows, key=lambda r: (r["object"], r["heuristic"]))
    ]
    return {
        "kind": INJECT_KIND,
        "cluster": cluster,
        "project": project,
        "location": location,
        "namespace": namespace,
        "assignee": assignee,
        "first_seen": first_seen,
        "objects": objects[:MAX_ROWS_IN_RECORD],
    }


class AlertRefused(Exception):
    """The Session KV server did not take the alert; the message says why."""


class RecordRefused(AlertRefused):
    """The server refused this one record (HTTP 400). Other namespaces' alerts
    are still worth sending this tick."""


# One reader per route: each returns the field the watch uses, typed, or raises
# the ValueError its caller reports as an answer that could not be read. No
# caller reads an answer's fields itself.


def healthz_kinds() -> list[str]:
    kinds = session_kv(HEALTHZ_PATH).get(INJECT_KINDS_KEY)
    if kinds is None:
        return []
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
        raise ValueError(f"the Session KV server's {INJECT_KINDS_KEY} is not a list of names: {kinds!r}")
    return kinds


def new_session() -> str:
    session_id = session_kv(SESSIONS_PATH, method="POST").get(SESSION_ID_KEY)
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError(f"the Session KV server returned no session id: {session_id!r}")
    return session_id


def inject_status(session_id: str, payload: dict) -> str:
    status = session_kv(
        f"{SESSIONS_PATH}/{urllib.parse.quote(session_id, safe='')}{INJECT_SUFFIX}",
        {MESSAGE_KEY: json.dumps(payload)},
    ).get(STATUS_KEY)
    if not isinstance(status, str):
        raise ValueError(f"the Session KV server's inject answer has no status: {status!r}")
    return status


def open_session() -> str:
    """A session for one alert. A server that does not advertise the kind is
    refused before any session is opened: its dispatch would take the record
    for a Kubernetes event and post a Pod alert naming nothing."""
    try:
        if INJECT_KIND not in healthz_kinds():
            raise AlertRefused(f"the Session KV server does not advertise the {INJECT_KIND} inject kind")
        return new_session()
    except urllib.error.HTTPError as exc:
        raise AlertRefused(f"the Session KV server answered with an error: {exc}") from exc
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise AlertRefused(f"the Session KV server's answer could not be read: {exc}") from exc
    except OSError as exc:  # URLError is an OSError
        raise AlertRefused(f"the Session KV server could not be reached: {exc}") from exc


def inject(session_id: str, payload: dict) -> str:
    """Hand the record to the session and return the answer, INJECTED_STATUS or
    FOLDED_STATUS (#8868); raises AlertRefused unless it was taken."""
    try:
        status = inject_status(session_id, payload)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTP_BAD_REQUEST:
            raise RecordRefused(f"the Session KV server refused the record: {exc}") from exc
        raise AlertRefused(f"the inject failed: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise AlertRefused(f"the inject failed: {exc}") from exc
    if status not in (INJECTED_STATUS, FOLDED_STATUS):
        # No session id in the text: the ledger compares it with the last
        # refusal to say each refusal once, and every attempt has a new session.
        raise AlertRefused(f"the Session KV server answered {status!r} to the inject")
    return status


def episode_update_payload(project: str, cluster: str, location: str, namespace: str, objects: list[str]) -> dict:
    """The note an open episode sends for objects that joined it (#8868)."""
    return {
        "kind": UPDATE_KIND,
        "cluster": cluster,
        "project": project,
        "location": location,
        "namespace": namespace,
        "objects": [{"object": name[:MAX_NAME_CHARS]} for name in sorted(objects)[:MAX_ROWS_IN_RECORD]],
    }


def send_episode_update(episode: dict, project: str, cluster: str, location: str, namespace: str, objects: list[str]) -> bool:
    """Say objects that joined an open episode in its alert's thread (#8868);
    whether the server took the note. A note it did not take leaves them
    pending for the next tick."""
    session = episode.get(SESSION_KEY)
    if not session or not objects:
        return False
    try:
        if UPDATE_KIND not in healthz_kinds():
            # A server without the kind would take the note down its event
            # path and post a Pod alert naming nothing.
            sys.stderr.write(f"stall_watch: the Session KV server does not advertise {UPDATE_KIND}; the update for {namespace} waits\n")
            return False
        status = inject_status(str(session), episode_update_payload(project, cluster, location, namespace, objects))
    except (urllib.error.HTTPError, OSError, ValueError) as exc:
        sys.stderr.write(f"stall_watch: the update for {namespace} was not taken: {exc}\n")
        return False
    return status == UPDATED_STATUS


def episode_within_age(episode: dict, now: str) -> bool:
    """Whether an episode is younger than EPISODE_MAX_AGE_SECONDS (#8868); an
    unreadable opening time is past it, so a fresh alert is never held back."""
    try:
        age = (datetime.fromisoformat(now) - datetime.fromisoformat(str(episode.get("opened_at")))).total_seconds()
    except (ValueError, TypeError):
        return False
    return age < EPISODE_MAX_AGE_SECONDS


def kanban(command: str) -> str:
    """One board command through the same in-process API github_scan_gate.py
    uses, so a cron child needs no `hermes` on PATH and no session."""
    from hermes_cli.kanban import run_slash  # lazy: the board API is the gateway venv's, not a test's

    return str(run_slash(command))


def card_status(task_id: str) -> str | None:
    """The card's status, or None when the board could not say; a caller
    treats None as unknown, never as open or closed."""
    try:
        out = kanban(f"show --json {shlex.quote(task_id)}")
        start, end = out.find("{"), out.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in the board response")
        status = (json.loads(out[start : end + 1]).get("task") or {}).get("status")
        return str(status) if status else None
    except Exception as exc:  # noqa: BLE001 - reported, and the caller retries next tick
        sys.stderr.write(f"stall_watch: could not read card {task_id}: {exc}\n")
        return None


def board_path() -> Path:
    """The board the Planning Agent files on: Hermes' own resolution when the
    API is importable, else the agent home's kanban.db."""
    return gitops_workspace.board_path()


def card_exists(task_id: str, db_path: Path | None = None) -> bool | None:
    """Whether the board has the card at all, read straight from its tasks
    table; None when the board could not be opened."""
    try:
        conn = sqlite3.connect(f"file:{db_path or board_path()}?mode=ro", uri=True, timeout=BOARD_BUSY_TIMEOUT_SECONDS)
        try:
            return conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        sys.stderr.write(f"stall_watch: could not open the board to look for {task_id}: {exc}\n")
        return None


class BoardUnreadable(Exception):
    """The board could not be read, which says nothing about whether a card is there."""


def board_records_sessions(db_path: Path | None = None) -> bool | None:
    """Whether the board's tasks table has the `session_id` column the watch
    finds an alert's card by; None when the board could not be opened or has no
    tasks table yet, which the first card filed creates. Without
    the column every alert's card would be unfindable, so its episode would
    never close and the namespace would never be alerted for again."""
    try:
        conn = sqlite3.connect(f"file:{db_path or board_path()}?mode=ro", uri=True, timeout=BOARD_BUSY_TIMEOUT_SECONDS)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        sys.stderr.write(f"stall_watch: could not open the board to check its schema: {exc}\n")
        return None
    return SESSION_COLUMN in columns if columns else None


def card_for_session(session_id: str, assignee: str = "", db_path: Path | None = None) -> str | None:
    """The card the alert's session filed, or None while there is none; raises
    BoardUnreadable when the board cannot say. Hermes stamps the filing session on `tasks.session_id`;
    the Planning Agent's kanban_create runs in the session the Session KV
    server opened for the alert, so that is the link. A card assigned to the
    Cluster Agent the record named is preferred over any other the turn filed.
    A board with no file or no tasks table yet has no card, the reading
    board_records_sessions gives it too, so the day-later retry and the
    clearing step still apply."""
    path = db_path or board_path()
    if not Path(path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=BOARD_BUSY_TIMEOUT_SECONDS)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone() is None:
                return None
            row = conn.execute(
                "SELECT id FROM tasks WHERE session_id = ? ORDER BY assignee = ? DESC, created_at, id LIMIT 1",
                (session_id, assignee),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        sys.stderr.write(f"stall_watch: could not look up the card for session {session_id}: {exc}\n")
        raise BoardUnreadable(str(exc)) from exc
    return str(row[0]) if row else None


def cluster_agent_for(project: str, cluster: str, location: str) -> str | None:
    """The cluster's Cluster Agent profile when the reconciler has scaffolded
    one, else None. Named the way cluster_agent_profile.py names profiles.
    On a helper run every cluster in scope routes to the one `cluster`
    AgentProfile, with the cluster as its target: there are no per-cluster
    profile directories to find."""
    if _record_mode:
        return RUN_RECORD_TRIAGE_PROFILE
    from cluster_agent_profile import profile_name  # lazy: pulls the scaffold module's imports

    name = profile_name(project, cluster, location)
    home = Path(gitops_workspace.agent_home()) / PROFILES_DIR / name
    if not home.is_dir():
        return None
    identity = profile_identity(home)
    if identity and (identity["project"], identity["cluster"], identity["location"]) != (project, cluster, location):
        # profile_name collapses separators, so `acme-prod`/`web` and
        # `acme`/`prod-web` share a name; the identity says whose it is.
        return None
    return name


def scope_label_text(scope: str) -> str:
    cid, namespace = split_scope(scope)
    return f"{cluster_label(cid)} / `{namespace}`"


def object_names(rows: list[dict]) -> list[str]:
    return sorted({r["object"] for r in rows})


def names_text(names: list[str]) -> str:
    """The first MAX_OBJECTS_IN_LINE names and a count of the rest, so a
    namespace with hundreds of stalled objects is one bounded line."""
    shown = names[:MAX_OBJECTS_IN_LINE]
    rest = len(names) - len(shown)
    return ", ".join(shown) + (f" and {rest} more" if rest else "")


def comment_card(task_id: str, text: str) -> bool:
    try:
        kanban(f"comment {shlex.quote(task_id)} {shlex.quote(text)}")
        return True
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"stall_watch: could not comment on {task_id}: {exc}\n")
        return False


def complete_card(task_id: str, result: str) -> bool:
    try:
        kanban(f"complete --result {shlex.quote(result)} {shlex.quote(task_id)}")
        return True
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"stall_watch: could not complete {task_id}: {exc}\n")
        return False


def scope_rows(state: dict, scope: str) -> list[dict]:
    return [e for e in state["stalls"].values() if scope_key(e["cluster"], e["namespace"]) == scope]


def row_age_seconds(entry: dict, now: str) -> float:
    """How long a ledgered row's stall has lasted: the longer of the age
    stall_report.py measured on the object and the time since the watch first
    saw the object stall (`diff_and_update` carries that over to the object's
    new rows). A field that does not parse counts as no age."""
    try:
        reported = float(entry.get("stalled_seconds") or 0)
    except (TypeError, ValueError):
        reported = 0.0
    try:
        seen = (datetime.fromisoformat(now) - datetime.fromisoformat(str(entry.get("first_seen")))).total_seconds()
    except (TypeError, ValueError):  # TypeError: a hand-edited time with no timezone
        seen = 0.0
    return max(reported, seen)


def would_raise(state: dict, sweep: Sweep, scope: str, now: str, min_age: float) -> bool:
    """Whether a scope is a candidate for an alert this tick: read this tick,
    with a row not on its way out that has lasted `min_age` seconds. A scope
    whose rows are all younger is held, not dropped: its rows stay in the
    ledger and it is asked again on the next tick."""
    if scope not in sweep.read_scopes:
        return False
    live = [e for e in scope_rows(state, scope) if not e.get("missed")]
    if min_age <= 0:
        return bool(live)
    return any(row_age_seconds(e, now) >= min_age for e in live)


def scope_first_seen(state: dict, scope: str) -> str:
    """When the scope's oldest ledgered row was first seen: the queue order."""
    return min((str(e.get("first_seen") or "") for e in scope_rows(state, scope)), default="")


def end_episode(state: dict, scope: str) -> dict:
    return state[EPISODES_KEY].pop(scope)


def episode_card(episode: dict) -> str | None:
    """The episode's card: the one it records, or the one its alert's session
    filed, adopted the first time the board shows it. An episode the watch
    opened before the inject path carries `card` and no `session`. Raises
    BoardUnreadable, which a caller treats as a reason to wait a tick."""
    if episode.get("card"):
        return episode["card"]
    card = card_for_session(episode[SESSION_KEY], episode.get("assignee") or "") if episode.get(SESSION_KEY) else None
    if card:
        episode["card"] = card
    return card


def episode_gone(state: dict, scope: str, task_id: str) -> bool:
    """Called when the board could not describe the card. A card the board's
    tasks table no longer has ends its episode at once; otherwise the unknown
    is counted, whatever the tasks table says, and the episode ends after
    MAX_UNKNOWN_CARD_TICKS such ticks running. The counter resets only when a
    status is read."""
    episode = state[EPISODES_KEY][scope]
    if card_exists(task_id) is False:
        sys.stderr.write(f"stall_watch: card {task_id} for {scope} is gone from the board; its episode ends\n")
        end_episode(state, scope)
        return True
    episode["unknown"] = int(episode.get("unknown") or 0) + 1
    if episode["unknown"] >= MAX_UNKNOWN_CARD_TICKS:
        sys.stderr.write(f"stall_watch: the board could not describe card {task_id} for {scope} on {episode['unknown']} ticks running; its episode ends\n")
        end_episode(state, scope)
        return True
    return False


def comment_pending(episode: dict, namespace: str, card: str) -> None:
    """Tell the open card about objects that joined since it was filed; what
    the board refused stays pending and is tried again next tick."""
    pending = sorted(set(episode.get("pending", [])))
    if not pending:
        return
    if comment_card(card, f"The watch now also sees these objects stalled in `{namespace}`: {names_text(pending)}"):
        episode["objects"] = sorted(set(episode.get("objects", [])) | set(pending))
        episode["pending"] = []


def card_wait_over(episode: dict, now: str) -> bool:
    """Whether a card-less episode has waited as long as its card is given to
    appear."""
    if not episode.get(SESSION_KEY):
        return True  # nothing can file a card for it
    try:
        waited = (datetime.fromisoformat(now) - datetime.fromisoformat(str(episode.get("opened_at")))).total_seconds()
    except (ValueError, TypeError):  # TypeError: a hand-edited time with no timezone
        return True
    return waited >= UNFILED_ALERT_RETRY_SECONDS


def adopt_cards(state: dict, now: str) -> set[str]:
    """Look up the card each open alert's session filed, and return the scopes
    whose session has filed none UNFILED_ALERT_RETRY_SECONDS after the alert.
    Their episodes stay until a new alert replaces them or the clearing step
    ends them, so a skipped re-alert still leaves the clear to be said."""
    episodes = state.setdefault(EPISODES_KEY, {})
    expired: set[str] = set()
    for scope in sorted(episodes):
        episode = episodes[scope]
        if episode.get("card") or not episode.get(SESSION_KEY) or episode.get(FOLDED_KEY):
            # A folded episode (#8868) filed no card and waits for none.
            continue
        try:
            if episode_card(episode):
                continue
        except BoardUnreadable:
            continue
        if card_wait_over(episode, now):
            expired.add(scope)
    return expired


def restore_episode(episodes: dict, scope: str, previous: dict | None) -> None:
    if previous is None:
        episodes.pop(scope, None)
    else:
        episodes[scope] = previous


def episode_lines(state: dict, sweep: Sweep, new_by_scope: dict, cleared_by_scope: dict, now: str, *, dry_run: bool = False, persist, seed_before: datetime | None = None) -> list[str]:
    """Raise alerts for the tick's new episodes, and comment on and close the
    cards earlier alerts produced; return the chat lines. A new episode gets no
    line of its own, because the alert is its notice; a closed card gets one,
    and so do namespaces held for a later tick and a server that refused an
    alert. A dry run touches no board and raises nothing, and says what it
    would have done.

    `persist` saves the ledger. An episode is saved before its inject is sent,
    so a tick whose ledger cannot be written raises nothing rather than raising
    the same alerts again on every tick that follows."""
    episodes = state.setdefault(EPISODES_KEY, {})
    lines: list[str] = []
    expired = set() if dry_run else adopt_cards(state, now)
    min_age = min_age_seconds()
    if seed_before is not None and not dry_run:
        _record_seeded[RUN_RECORD_SEEDED_KEY] = seed_cutover_episodes(state, sweep, now, seed_before, min_age)
    # Every scope read this tick that has rows and no episode, or an episode
    # whose alert expired with no card, is a candidate, whether its objects
    # appeared now or it has waited: past the cap, after a refused alert, or
    # with no profile. Oldest first sighting first.
    candidates = dict(new_by_scope)
    for entry in state["stalls"].values():
        scope = scope_key(entry["cluster"], entry["namespace"])
        if scope not in candidates and (scope not in episodes or scope in expired) and would_raise(state, sweep, scope, now, min_age):
            candidates[scope] = []
    # Objects held for a card go through the same card check as new ones: a
    # card finished before they reach it means a line in the alert's thread
    # inside the episode's day, a fresh alert past it (#8868). A cleared scope
    # is left to the clearing step.
    # A folded episode past its day goes to the server again (#8868); a dry run
    # says so too, so it reports what the tick would do.
    for scope, episode in episodes.items():
        if episode.get(FOLDED_KEY) and scope not in candidates and scope_rows(state, scope) and not episode_within_age(episode, now):
            candidates[scope] = []
    for scope, episode in episodes.items():
        if not dry_run and episode.get("pending") and scope not in candidates and scope_rows(state, scope):
            candidates[scope] = []
    raised = held = folds = 0
    unrouted: list[str] = []
    opened: set[str] = set()
    refusal: str | None = None
    for scope in sorted(candidates, key=lambda sc: (scope_first_seen(state, sc), sc)):
        new_rows = candidates[scope]
        cid, namespace = split_scope(scope)
        project, name, location = split_cluster_id(cid)
        # An expired episode is replaced only by an alert that is sent; an
        # episode this iteration ends below is not put back on a refusal.
        previous = episodes.get(scope) if scope in expired else None
        episode = None if scope in expired else episodes.get(scope)
        # An alert carries every object the scope holds, not only the ones that
        # appeared this tick.
        seen = {(r["object"], r["heuristic"], r["detail"]) for r in new_rows}
        rows = new_rows + [e for e in scope_rows(state, scope) if (e["object"], e["heuristic"], e["detail"]) not in seen]
        if dry_run:
            if episode and episode.get(FOLDED_KEY) and not episode_within_age(episode, now):
                what, shown = "would send the whole namespace of a folded episode past its day to the server for", rows
            elif episode and episode.get(FOLDED_KEY):
                if not new_rows:
                    continue
                what, shown = "would send the objects that joined a folded episode to the server for", new_rows
            elif episode:
                what, shown = f"would comment on card `{episode.get('card') or 'not yet filed'}`, or say in the alert's thread once it finished, for", new_rows
            elif not would_raise(state, sweep, scope, now, min_age):
                continue
            elif cluster_agent_for(project, name, location) is None:
                # The same check a real alert makes, in the same place: no
                # profile, no alert, and no promise of one at the cap.
                unrouted.append(scope)
                continue
            elif raised >= MAX_ALERTS_PER_TICK:
                held += 1
                continue
            else:
                what, shown = "would raise an alert for", rows
                raised += 1
            lines.append(f"{DRY_RUN_PREFIX} {what} {scope_label_text(scope)}: {names_text(object_names(shown))}")
            continue
        folded_resend = False
        if episode and episode.get(FOLDED_KEY):
            # Folded into the workload's event incident (#8868): nothing of its
            # own was said. A new object goes to the server like a new episode,
            # which folds what an open incident covers and alerts the rest. It
            # waits as pending until an attempt is sent, so one held at the
            # cap or refused is tried again. Past EPISODE_MAX_AGE_SECONDS the
            # whole scope goes again, as a fresh episode's would.
            episode["pending"] = sorted(set(episode.get("pending", [])) | set(object_names(new_rows)))
            within = episode_within_age(episode, now)
            if within and not episode["pending"]:
                continue
            folded_resend = within
            previous, episode = episode, None
        if episode:
            try:
                card = episode_card(episode)
            except BoardUnreadable:
                card = None
            if card is None:
                # The board is unreadable, or the Planning Agent has not filed
                # the alert's card yet. Either way the namespace already has its
                # alert; the objects wait for a card to comment on.
                episode["pending"] = sorted(set(episode.get("pending", [])) | set(object_names(new_rows)))
                continue
            status = card_status(card)
            if status is None and not episode_gone(state, scope, card):
                # The rows stay ledgered; the comment waits for a board that answers.
                episode["pending"] = sorted(set(episode.get("pending", [])) | set(object_names(new_rows)))
                continue
            if status is not None and status not in TERMINAL_CARD_STATUSES:
                episode["unknown"] = 0
                episode["pending"] = sorted(set(episode.get("pending", [])) | set(object_names(new_rows)))
                comment_pending(episode, namespace, card)
                continue
            if status is not None:
                # The alert's card finished (a triage card finishes once its
                # report is in, in minutes), but the namespace's stall has not
                # cleared: within EPISODE_MAX_AGE_SECONDS the joining objects are
                # a line in the alert's thread, not a second alert (#8868).
                episode["pending"] = sorted(set(episode.get("pending", [])) | set(object_names(new_rows)))
                if episode_within_age(episode, now):
                    # Said when an alert would be: on a tick that read the
                    # namespace, for objects past the minimum age.
                    if not would_raise(state, sweep, scope, now, min_age):
                        continue
                    joined = sorted(set(episode["pending"]) - set(episode.get("objects", [])))
                    if not joined or send_episode_update(episode, project, name, location, namespace, joined):
                        episode["objects"] = sorted(set(episode.get("objects", [])) | set(episode["pending"]))
                        episode["pending"] = []
                    continue
                # Past it, the finished card's episode is replaced only by an
                # alert that is sent, naming everything still stalled. Until then
                # the new objects wait as pending, which keeps the scope a
                # candidate, and a clear still finds it.
                previous = episode
        if not would_raise(state, sweep, scope, now, min_age):
            continue
        # The profile is checked before the cap and a refusal, so a stall no
        # alert can follow for is never counted among those held for one.
        assignee = cluster_agent_for(project, name, location)
        if assignee is None:
            # Outside next mode the profile went between the sweep and the
            # alert, and the next sweep leaves the cluster out. Under next mode
            # the cluster is swept whether or not it has a profile, so the
            # stall is said in chat rather than lost (below).
            sys.stderr.write(f"stall_watch: {cid} has no Cluster Agent profile; no alert for {scope}\n")
            unrouted.append(scope)
            continue
        if refusal is not None:
            # The server refused this tick's first alert; the rest wait for the
            # next tick rather than each spending a timeout on the same answer.
            continue
        if raised >= MAX_ALERTS_PER_TICK:
            held += 1
            continue
        if folded_resend:
            # Only the objects that joined: the rest folded already, and
            # sending them again would say them in their incident's thread twice.
            joined = set(previous.get("pending", []))
            rows = [row for row in rows if row["object"] in joined]
        payload = stall_payload(project, name, location, namespace, assignee, rows, scope_first_seen(state, scope) or now)
        try:
            if board_records_sessions() is False:
                raise AlertRefused("the kanban board records no tasks.session_id, so the card an alert produces could not be found")
            session = open_session()
            # `card` is present as None because the card-filing watch read it
            # unguarded: a rollback then ends the episode instead of crashing.
            episodes[scope] = {SESSION_KEY: session, "card": None, "assignee": assignee, "opened_at": now, "objects": object_names(rows)}
            # An OSError stops the tick; the scheduler reports the failure.
            persist()
            folded = inject(session, payload) == FOLDED_STATUS
            if folded:
                # Every object folded into its workload's open event incident,
                # and was said in that incident's thread: no alert, no card,
                # and nothing spent of the tick's alert allowance. A folded
                # episode that folded again keeps its age and its objects.
                episodes[scope][FOLDED_KEY] = True
                if folded_resend:
                    episodes[scope]["opened_at"] = previous.get("opened_at") or now
                    episodes[scope]["objects"] = sorted(set(previous.get("objects", [])) | set(episodes[scope].get("objects", [])))
        except RecordRefused as exc:
            # This record's fault, not the server's: the next namespace in line
            # still gets its alert.
            restore_episode(episodes, scope, previous)
            sys.stderr.write(f"stall_watch: no alert for {scope}: {exc}\n")
            continue
        except AlertRefused as exc:
            restore_episode(episodes, scope, previous)
            refusal = str(exc)
            sys.stderr.write(f"stall_watch: no alert for {scope}: {refusal}\n")
            continue
        if folded:
            folds += 1
        else:
            raised += 1
        opened.add(scope)
    # A namespace already said stays said while its rows stay ledgered: a tick
    # that did not read it, held it at the cap, or saw only some of the set
    # clear is not news. It is forgotten once its rows go or this tick's alert
    # opens an episode for it, so a stall that comes back is said again; an
    # older episode it still holds (an expired alert, a finished card) does
    # not make it news again.
    ledgered = {scope_key(e["cluster"], e["namespace"]) for e in state["stalls"].values()}
    said = {scope for scope in state.get(UNROUTED_KEY) or [] if scope in ledgered and scope not in opened}
    fresh = sorted(set(unrouted) - said)
    if fresh:
        shown = names_text([scope_label_text(scope) for scope in fresh])
        text = f"{NOTICED_PREFIX} in {len(fresh)} namespace{'s' if len(fresh) > 1 else ''} {UNROUTED_MARK} ({shown}); no alert was raised, and each is said once while it stays stalled"
        lines.append(f"{DRY_RUN_PREFIX} {text}" if dry_run else text)
    state[UNROUTED_KEY] = sorted(said | set(unrouted)) or None
    if held:
        text = f"{NOTICED_PREFIX} in {held} more namespace{'s' if held > 1 else ''}; alerts follow on later ticks, {MAX_ALERTS_PER_TICK} a tick"
        lines.append(f"{DRY_RUN_PREFIX} {text}" if dry_run else text)
    if refusal is not None:
        if state.get(INJECT_ERROR_KEY) != refusal:
            lines.append(f"{INJECT_FAILED_PREFIX} {refusal}")
        state[INJECT_ERROR_KEY] = refusal
    elif (raised or folds) and not dry_run:
        # Only a sent alert shows the server is taking them again; a tick whose
        # one attempt was a refused record proves nothing either way.
        if state.get(INJECT_ERROR_KEY):
            lines.append(INJECT_RECOVERED_LINE)
        state[INJECT_ERROR_KEY] = None
    open_scopes = {scope_key(e["cluster"], e["namespace"]) for e in state["stalls"].values()}
    for scope in open_scopes & set(episodes):
        # The scope has rows again: an exclusion or exemption that emptied it
        # was reverted, or the stall came back. Its next close is judged afresh.
        episodes[scope].pop(CLEAR_REASON_KEY, None)
        episodes[scope].pop(EXEMPT_OBJECTS_KEY, None)
        episodes[scope].pop("cleared_at", None)
    for scope in sorted(set(episodes) - open_scopes):
        episode = episodes[scope]
        leaving = cleared_by_scope.get(scope, [])
        reason = episode.get(CLEAR_REASON_KEY)
        if reason and clear_reason_lapsed(sweep, scope, episode):
            # What stored the reason no longer holds: judge the close afresh,
            # but not on a read that skipped a kind the alert's objects are,
            # or the events, which can still hold the stall. The next tick
            # asks again.
            if skipped_could_hold(sweep, scope, episode.get("objects") or []):
                continue
            reason = None
        if not reason:
            reason = clear_reason(sweep, scope, leaving)
            if not dry_run:
                # Stored on the tick that saw the rows go: a later tick no
                # longer holds them, so a close retried after a board error
                # would read as a plain clearing.
                episode[CLEAR_REASON_KEY] = reason
                if reason == CLEAR_REASON_EXEMPT:
                    episode[EXEMPT_OBJECTS_KEY] = object_names(leaving)
                else:
                    episode.pop(EXEMPT_OBJECTS_KEY, None)
        cleared = names_text(object_names(leaving) or episode.get("objects", []))
        if reason == CLEAR_REASON_ROSTER:
            cleared = "the cluster left the Cluster Agent roster"
            note = f"The cluster left the Cluster Agent roster; the watch no longer reads it, as of {now}."
        elif reason == CLEAR_REASON_EXCLUDED:
            cleared = "the namespace was excluded from the watch"
            note = f"The namespace `{namespace_of(scope)}` was excluded from the watch; the watch no longer reads it, as of {now}."
        elif reason == CLEAR_REASON_EXEMPT:
            note = f"The watch no longer alerts on {cleared} in `{namespace_of(scope)}`: marked `{EXEMPT_ANNOTATION}: {EXEMPT_VALUE}`, as of {now}."
            cleared = f"{cleared} exempted from the watch"
        else:
            note = f"The watch no longer sees a stall in `{namespace_of(scope)}`: {cleared} cleared at {now}."
        if dry_run:
            lines.append(f"{DRY_RUN_PREFIX} would close card `{episode.get('card') or 'not yet filed'}` for {scope_label_text(scope)}")
            continue
        try:
            card = episode_card(episode)
        except BoardUnreadable:
            # Whether a card is open is unknown; ask again next tick.
            continue
        if card is None:
            # No card came of the alert, so there is nothing to close. A card
            # filed later still runs the scan and reports the recovery itself.
            # A folded episode said nothing of its own (#8868), so its clear
            # isn't news either: the incident it folded into closes its own.
            said_folded = episode.get(FOLDED_KEY)
            end_episode(state, scope)
            if not said_folded:
                lines.append(f"{CLEARED_PREFIX} in {scope_label_text(scope)}: {cleared}")
            continue
        status = card_status(card)
        if status is None:
            episode_gone(state, scope, card)
            continue
        episode["unknown"] = 0
        if status not in TERMINAL_CARD_STATUSES:
            if not episode.get("cleared_at"):
                if not comment_card(card, note):
                    continue
                episode["cleared_at"] = now
            if status == RUNNING_CARD_STATUS:
                # The worker is on it; it completes its own card. Closed next tick.
                continue
            if not complete_card(card, f"{note} Closed by the stall watch."):
                continue
        end_episode(state, scope)
        lines.append(f"{CLEARED_PREFIX} in {scope_label_text(scope)}: {cleared}; card `{card}` closed")
    return lines


def clear_reason(sweep: Sweep, scope: str, leaving: list[dict]) -> str:
    """Why this tick's sweep left an open alert's namespace with no rows:
    `leaving` is the rows that went this tick."""
    if sweep.left_roster(split_scope(scope)[0]):
        return CLEAR_REASON_ROSTER
    if sweep.excluded(scope):
        return CLEAR_REASON_EXCLUDED
    if leaving and all(object_key(e) in sweep.exempt_objects for e in leaving):
        return CLEAR_REASON_EXEMPT
    return CLEAR_REASON_CLEARED


def clear_reason_lapsed(sweep: Sweep, scope: str, episode: dict) -> bool:
    """Whether the close reason an earlier tick stored for an open alert no
    longer holds. Each reason is checked against its own evidence, and only
    when this tick saw that evidence; otherwise the stored reason stands."""
    reason = episode.get(CLEAR_REASON_KEY)
    cid, namespace = split_scope(scope)
    if reason == CLEAR_REASON_ROSTER:
        return not sweep.left_roster(cid) and (scope in sweep.read_scopes or sweep.excluded(scope))
    if reason == CLEAR_REASON_EXCLUDED:
        return scope in sweep.read_scopes
    if reason == CLEAR_REASON_EXEMPT and scope in sweep.read_scopes:
        kubeconfig = kubeconfig_path(*split_cluster_id(cid))
        return not all(
            (cid, namespace, obj) in sweep.exempt_objects or object_exempt(kubeconfig, namespace or "", obj)
            for obj in episode.get(EXEMPT_OBJECTS_KEY) or []
        )
    return False


def skipped_could_hold(sweep: Sweep, scope: str, objects: list[str]) -> bool:
    """Whether this tick's scan of the scope skipped the events, or a kind one
    of `objects` (`Kind/name`) is. A kind the cluster does not serve is
    skipped on every tick and holds none of them."""
    skipped = sweep.partial_scopes.get(scope, set())
    if EVENTS_MARKER in skipped:
        return True
    kinds = {str(obj).split("/", 1)[0] for obj in objects}
    return any(resource_names_kind(r, kind) for r in skipped for kind in kinds)


def object_exempt(kubeconfig: str, namespace: str, obj: str) -> bool:
    """Whether an object still carries the exempt annotation. A deleted object
    does not. A read that fails says nothing, so it keeps the reason. The
    object is named `Kind/name`, as stall_report.py names it, so where two API
    groups serve the same kind kubectl may read the other one and the close
    says "cleared" rather than "exempt"."""
    if _record_mode:
        # A script parent reads no cluster (its credential has no target):
        # the child's part is the evidence, and an object it did not report
        # exempt this tick is not held exempt.
        return False
    argv = [*EXEMPT_READ_ARGV, obj, NAMESPACE_FLAG, namespace, *EXEMPT_READ_FLAGS]
    try:
        r = run_sandbox(argv, timeout=EXEMPT_READ_TIMEOUT_SECONDS, kubeconfig=kubeconfig)
    except READ_FAILURES:
        return True
    return r.returncode != 0 or r.stdout == EXEMPT_VALUE


def namespace_of(scope: str) -> str:
    return split_scope(scope)[1] or ""


class FileLedger:
    """The Hermes job's ledger: a file on the agent's data volume."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self, project: str | None) -> dict:
        return load_state(self.path, project)

    def save(self, state: dict) -> None:
        save_state(self.path, state)


class RecordLedger:
    """A helper run's ledger: the state its run record loaded, held in memory.
    A save keeps the state for the one save the run makes at its end
    (helper_state allows one per run), so an alert's persist is a copy, not a
    write."""

    def __init__(self, loaded: object) -> None:
        self.loaded = loaded
        self.saved: dict | None = None

    def load(self, project: str | None) -> dict:
        return parse_state(self.loaded, project) if self.loaded else empty_state()

    def save(self, state: dict) -> None:
        self.saved = json.loads(json.dumps(state))


def tick(ledger: FileLedger | RecordLedger | Path, *, dry_run: bool, persist: bool | None = None, seed_before: datetime | None = None) -> list[str]:
    """One sweep, its alerts and its clears; the chat lines. A dry run raises
    nothing and closes nothing. ``persist`` (default: not a dry run) saves the
    ledger at the end: a canary saves it to its own stream though it raises
    nothing, so its rows age and its cursor moves as the live run's would."""
    if isinstance(ledger, Path):
        ledger = FileLedger(ledger)
    if persist is None:
        persist = not dry_run
    now = now_iso()
    clock = time.perf_counter()
    lines: list[str] = []
    try:
        project = project_id()
    except Exception as exc:  # noqa: BLE001 - reported below as the sweep failure
        project, lookup_error = None, exc
    else:
        lookup_error = None if project else RuntimeError(f"no GCP project: set {PROJECT_ENVS[0]} or configure gcloud in the sandbox")
    state = ledger.load(project)
    try:
        if lookup_error:
            raise lookup_error
        sweep = sweep_fleet(project, state.get(CURSOR_KEY), state.get(CREDENTIALS_KEY), now, state.get(DISCOVERED_KINDS_KEY), state.get(CLUSTER_TIMINGS_KEY),
                            state.get(CLUSTER_RESUME_KEY))
    except Exception as exc:  # noqa: BLE001 - on the Hermes path a failed sweep is reported once, not raised every tick
        if _record_mode:
            # A helper run records every sweep failure, its own delegate
            # failures included, as a failed run at its stage: said once and
            # silent while it stands, with the loaded record kept. Stored here
            # as sweep_error, it would save as a good run, and spend the
            # stream's first good run on a sweep of nothing.
            raise
        text = failure_text(exc)
        if state.get("sweep_error") != text:
            lines.append(f"{SWEEP_FAILED_PREFIX} {text}")
        state["sweep_error"] = text
        state["updated_at"] = now
    else:
        if state.get("sweep_error"):
            lines.append(SWEEP_RECOVERED_LINE)
        state["sweep_error"] = None
        state[CURSOR_KEY] = sweep.cursor
        state[CLUSTER_RESUME_KEY] = sweep.cluster_resume
        state[CREDENTIALS_KEY] = sweep.credentials
        state[DISCOVERED_KINDS_KEY] = sweep.discovered
        state[CLUSTER_TIMINGS_KEY] = sweep.cluster_timings
        state[TICK_TIMING_KEY] = sweep.tick_timing
        view = sweep.view()
        if sweep.budget_exhausted:
            if not state.get(BUDGET_EXHAUSTED_KEY):
                lines.append(f"{COVERAGE_EXHAUSTED_PREFIX} {sweep.unreadable[BUDGET_SCOPE]}")
            state[BUDGET_EXHAUSTED_KEY] = True
            state[BUDGET_EXHAUSTED_VIEW_KEY] = view
            state[BUDGET_HELD_TICKS_KEY] = 0
        elif state.get(BUDGET_EXHAUSTED_KEY):
            # The fleet fit in one tick. Compared project for project with the
            # sweep that exhausted: a project that sweep listed and this one
            # did not (its listing failed, or its only profiles lost their
            # identity) is a part of the fleet this fit says nothing about, so
            # the flag is held and the ledger's budget entry says so; a project
            # that lists with fewer clusters has shrunk, and counts. A hold
            # that outlasts BUDGET_HOLD_TICKS is a standing fault, not a
            # transient, and the fit stands: the exhausting sweep that follows
            # a real regrowth is then heard, instead of silent under a flag
            # nobody lowered.
            missing = sorted(set(state.get(BUDGET_EXHAUSTED_VIEW_KEY) or {}) - set(view))
            held = state.get(BUDGET_HELD_TICKS_KEY, 0) + 1 if missing else 0
            if missing and held < BUDGET_HOLD_TICKS:
                state[BUDGET_HELD_TICKS_KEY] = held
                sweep.unreadable[BUDGET_SCOPE] = (
                    f"sweep fit in one tick with {len(sweep.sweepable_clusters)} clusters, but projects the "
                    f"last exhausted sweep listed were not listed this tick: {', '.join(missing)}; "
                    f"the budget flag is held, tick {held} of {BUDGET_HOLD_TICKS}"
                )
            else:
                lines.append(COVERAGE_RECOVERED_LINE)
                state[BUDGET_EXHAUSTED_KEY] = False
                state[BUDGET_EXHAUSTED_VIEW_KEY] = None
                state[BUDGET_HELD_TICKS_KEY] = 0
        new_by_scope, cleared_by_scope = diff_and_update(state, sweep, now)
        lines += episode_lines(state, sweep, new_by_scope, cleared_by_scope, now, dry_run=dry_run, persist=lambda: ledger.save(state), seed_before=seed_before)
        # The whole tick, alerts included: what the scheduler's run time shows.
        state[TICK_TIMING_KEY][TIMING_SECONDS_KEY] = seconds_since(clock)
    if persist:
        ledger.save(state)
    return lines


# --------------------------------------------------------------------------
# the helpers profile's script-run task (#5622)
# --------------------------------------------------------------------------
#
# Scheduled on the helpers profile, the watch is a script-run task: no Hermes
# home, no data volume, no sandbox, and an environment cleared to PATH, HOME,
# the credential proxy's variables and the task's KA_PARAM_* values. Its
# ledger is the state of its run record on the schedule's own stream
# (helper_state, over the broker's report store), its chat lines are its
# stdout, and a quiet tick prints exactly RUN_RECORD_SILENT. It reads no
# cluster itself: each cluster's read is a script child on the helpers-cluster
# profile, asked of the gateway through the worker's delegate client, and the
# parent keeps the ledger, the cursor, the alert cap and every chat line.

RUN_RECORD_STREAM = "stall-watch"
RUN_RECORD_SILENT = "[SILENT]"
TASK_TOKEN_FILE_ENV = "CREDENTIAL_PROXY_TASK_TOKEN_FILE"
HERMES_HOME_ENV = "HERMES_HOME"
#: The helpers card's parameters this script reads (SW-5): one token each.
MANAGEMENT_PROJECT_PARAM_ENV = "KA_PARAM_MANAGEMENT_PROJECT"
MIN_AGE_PARAM_ENV = "KA_PARAM_MIN_AGE_MINUTES"
#: Every cluster routes to the one `cluster` AgentProfile, with the cluster
#: as its target (SW-2).
RUN_RECORD_TRIAGE_PROFILE = "cluster"
#: A cluster's read: the stall-scan script on the helpers-cluster profile,
#: one child per cluster, its target in the three target parameters.
CHILD_PROFILE = "helpers-cluster"
CHILD_SCRIPT = "stall-scan"
CHILD_TARGET_PARAMS = ("project", "location", "cluster")
#: The optional parameter naming the namespace a child starts from
#: (helpers-cluster's start_namespace), and the child's variable for it.
CHILD_START_PARAM = "start_namespace"
CHILD_START_ENV = "KA_PARAM_START_NAMESPACE"
#: One round's width when the gateway advertises none, a conservative fallback
#: (the gateway gives a script parent scriptDelegationWidth, 16, in
#: a2a/gateway/config.go, and advertises it), and the most any round carries
#: (DelegateBatchMax in a2a/lib/payload.go).
DEFAULT_ROUND_WIDTH = 10
DELEGATE_BATCH_MAX = 16
#: The run record summary's key for how many clusters this tick read of
#: those it could sweep: a round reads at most round_width of them.
RUN_RECORD_COVERAGE_KEY = "coverage"
#: The child's state the delegate client reports for a child that finished.
CHILD_COMPLETED = "completed"
#: The child ends that read nothing (a2a/lib/scriptdelegate.go): a round the
#: gateway refused (its rounds used up, or busy) answers every entry
#: refused, and a round the worker's deadline reserve cut answers the
#: entries with no end unreported. Their clusters are unstarted, not failed:
#: the cursor resumes at the first of them.
CHILD_UNSTARTED = frozenset({"refused", "unreported"})
#: The child's printed part: its schema version and its keys.
CHILD_PART_VERSION = 1
CHILD_PART_VERSION_KEY = "v"
#: The most a child prints: the worker keeps 64 KiB of a script's output
#: (scriptStdoutCap, ChildResultTextCap), less room for the line's end and
#: the result's framing. A part past it is made smaller (fit_child_part).
CHILD_PART_MAX_BYTES = 60 * 1024
#: The part's listing: every namespace once, as read, unread or excluded.
LISTING_FULL = "full"
#: Only the namespaces read: the whole listing did not fit.
LISTING_OMITTED = "omitted"
#: The state record's cap: helper_state writes the state as its own
#: state-<task> record, refused over 1 MiB (report_status.STATE_MAX_BYTES)
#: before anything is written. The record wraps the state in its own fields
#: (run_id, v, a failure whose detail is at most 2 KiB, last_good_run), so the
#: state stops short of the cap by a margin those fit in. The summary goes in
#: a separate body with its own cap and never holds the state.
RUN_RECORD_BODY_MAX_BYTES = 1024 * 1024
RUN_RECORD_FIELDS_MARGIN_BYTES = 16 * 1024
RUN_RECORD_STATE_MAX_BYTES = RUN_RECORD_BODY_MAX_BYTES - RUN_RECORD_FIELDS_MARGIN_BYTES
RUN_RECORD_FAILURE_DETAIL_MAX = 2048
#: A failed run's stage in the run record: plain tokens, as helper_state requires.
RUN_RECORD_STAGE_TICK = "tick"
RUN_RECORD_STAGE_DELEGATE = "delegate-unavailable"
RUN_RECORD_STAGE_NO_CLUSTER_READ = "no-cluster-read"
RUN_RECORD_LINES_KEY = "lines"
RUN_RECORD_TRIMMED_KEY = "trimmed_discoveries"
#: The clusters whose resume entry trim_state dropped (their next child reads
#: from the first namespace), beside the dropped discoveries.
RUN_RECORD_TRIMMED_RESUME_KEY = "trimmed_resume"
RUN_RECORD_FAILED_LINE = "Stall watch: the tick failed ({error_class}); it runs again on the next tick."
RUN_RECORD_UNSAVED_LINE = "⚠️ Stall watch: the run record was not saved ({error_class}); the next tick starts from the last saved record."
RUN_RECORD_RECOVERED_LINE = "Stall watch: the tick runs again after a failure."
EXPORT_STATE_FLAG = "--export-state"
#: The state seed's record shape (helper_state's run record).
SEED_RUN_ID = "seed"
SEED_RECORD_VERSION = 1

_record_mode = False
#: A stall-scan child: one cluster's read on the helpers-cluster profile.
_child_mode = False
#: A child's budget: under helpers-cluster's 600 s script deadline, with room
#: to print its part. Clusters it can't finish say so in the part (cut).
CHILD_BUDGET_SECONDS = 480
#: This tick's coverage in record mode: {"read": asked, "sweepable": all}.
_record_coverage: dict[str, int] = {}
#: Rounds to step past the saved cursor: the loaded run's count of standing
#: no-cluster-read failures. A failed run keeps the loaded state, cursor and
#: all, so without this every run would ask the same clusters again and the
#: ones behind them would never be read.
_record_skip_rounds = 0
#: The cutover seed (iv'): the live row's first runs, while the Hermes job's
#: alerts are fresh, mark as already raised every open stall the Hermes job
#: would have alerted on, so the flip does not alert them a second time. The
#: operator renders the time the Hermes job yielded to this row as
#: `cutover_at`; the Hermes job ticked at most one interval before it, so a
#: stall that reached the minimum age by cutover - interval was alerted. A
#: stall younger than that, a missing or unparseable cutover, or a first run
#: later than one interval plus slack after it alerts as usual: a duplicate is
#: the safe failure, a missed stall is not.
CUTOVER_PARAM_ENV = "KA_PARAM_CUTOVER_AT"
#: Before the yield the Hermes job still alerts, and the operator renders
#: `hermes_owner=true` instead: the live row stays quiet, sweeping nothing and
#: saving nothing, so its first run after the yield is a first run. Only that
#: exact value is quiet; absent, any other value, or both parameters set
#: alerts everything, so an operator bug that drops a parameter never
#: silences the watch.
HERMES_OWNER_PARAM_ENV = "KA_PARAM_HERMES_OWNER"
HERMES_OWNER_QUIET = "true"
#: The Hermes job's interval (agents/platform/cron/jobs.json: stall-watch,
#: "*/30 * * * *").
HERMES_INTERVAL_SECONDS = 30 * 60
#: Over one interval: the agent applies the yield list a kubelet sync after
#: the operator renders it, and a scheduled run may start late.
CUTOVER_SLACK_SECONDS = 10 * 60
#: The run record summary's key for how many namespaces the seed marked.
RUN_RECORD_SEEDED_KEY = "seeded"
_record_seeded: dict[str, int] = {}


class DelegateUnavailable(RuntimeError):
    """The run cannot ask for read children at all: no delegate socket (an
    older worker), a gateway that does not advertise script children on the
    read profile, or a refused round. The tick's failure, said once through
    the run record, never once per cluster."""


def _delegate_targets_part(targets: object) -> dict:
    """The targets file's delegateTargets part (a2a/lib/scriptdelegate.go's
    ScriptDelegateTargets), or {} when it carries none."""
    part = targets.get("delegateTargets") if isinstance(targets, dict) else None
    return part if isinstance(part, dict) else {}


def script_children_advertised(targets: object) -> bool:
    """Whether the delegate client's targets advertise script children and
    list the read profile with the read script. The client refuses a script
    entry otherwise; asking first keeps that refusal one failure, not one
    per cluster."""
    part = _delegate_targets_part(targets)
    if part.get("scriptChildren") is not True:
        return False
    for entry in part.get("targets") or []:
        if isinstance(entry, dict) and entry.get("name") == CHILD_PROFILE and CHILD_SCRIPT in (entry.get("scripts") or []):
            return True
    return False


def run_record_mode() -> bool:
    """A script-run task on the helpers profile: the worker hands the script
    its task credential's file, and no Hermes home exists there."""
    return bool(os.environ.get(TASK_TOKEN_FILE_ENV)) and not os.environ.get(HERMES_HOME_ENV)


def child_task(cid: str, start: str | None = None) -> dict:
    """One cluster's read as a delegate entry: a script child, no text, its
    target in parameters (fanout-plan §6a; the gateway checks the script
    against the child profile's own spec.scripts and the target against the
    run's scope), and the namespace it starts from when `start` is a
    namespace name."""
    project, name, location = split_cluster_id(cid)
    parameters = dict(zip(CHILD_TARGET_PARAMS, (project, location, name)))
    if namespace_label(start):
        parameters[CHILD_START_PARAM] = start
    return {
        "addressee": CHILD_PROFILE,
        "script": CHILD_SCRIPT,
        "parameters": parameters,
    }


#: The targets file's parts a script parent reads its clusters from: the
#: gateway's scope-checked sweep window, and the page beside it, which names
#: the projects in scope that no listing covers (a2a/lib/payload_sweep.go,
#: a2a/lib/payload.go ScopeClusters).
SWEEP_PART = "scopeClustersSweep"
PAGE_PART = "scopeClusters"
NOT_LISTED_REASON = "in scope, but no cluster listing names it"


#: The schedule settings file the worker writes for a script parent and its
#: script children alike (#10787), from the gateway's scheduleSettings part,
#: which carries the built-in row's settings (the operator fills them from the
#: PlatformAgent's spec.harness.stallWatch): {"v": 1, "settings": {"stallWatch":
#: {...}}}, an unset field left out.
SETTINGS_FILE_ENV = "KA_SCHEDULE_SETTINGS_FILE"
SETTINGS_VERSION = 1
SETTINGS_KEY = "stallWatch"
#: The operator always renders the section on the row ({} when the install
#: set nothing), so a run without it is version skew: a failure said once as
#: one, standing silent after, never a sweep that excludes nothing. The line
#: quotes no settings value.
RUN_RECORD_STAGE_SETTINGS = "settings-unavailable"
RUN_RECORD_SETTINGS_LINE = (
    "⚠️ Stall watch: the tick failed: this install's stall-watch settings did not reach the run, "
    "so it did not sweep. It runs again on the next tick."
)


class NoClusterRead(RuntimeError):
    """A round in which every cluster asked came back failed: a read every
    child is refused (its memory cap, a policy) fails each cluster the same
    way. The tick's failure, said once through the run record, never a quiet
    tick that read nothing."""


class SettingsUnavailable(RuntimeError):
    """The run was handed no stall-watch settings: skipped, never swept with
    nothing excluded."""


def record_settings(document: object) -> dict:
    """The watch's settings from the schedule settings file's content. A
    stallWatch object that is present and empty is an install that set
    nothing (the defaults); an absent one, another version, or a field not
    in its CRD-validated shape is SettingsUnavailable."""
    if not isinstance(document, dict) or document.get("v") != SETTINGS_VERSION:
        raise SettingsUnavailable("the schedule settings file is not version 1")
    section = document.get("settings")
    settings = section.get(SETTINGS_KEY) if isinstance(section, dict) else None
    if not isinstance(settings, dict):
        raise SettingsUnavailable(f"no settings.{SETTINGS_KEY} in the schedule settings file")
    out: dict = {}
    kinds = settings.get("kinds")
    if isinstance(kinds, list) and all(isinstance(k, str) for k in kinds):
        # `all` arrives as the one-item list, as the CR holds it.
        out["kinds"] = kinds
    elif kinds is not None:
        raise SettingsUnavailable("kinds is not a list of names")
    excluded = settings.get("excludeNamespaces")
    if isinstance(excluded, list) and all(isinstance(n, str) for n in excluded):
        out["excludeNamespaces"] = excluded
    elif excluded is not None:
        raise SettingsUnavailable("excludeNamespaces is not a list of names")
    age = settings.get("minStallAgeMinutes")
    if isinstance(age, int) and not isinstance(age, bool) and age >= 0:
        out["minStallAgeMinutes"] = age
    elif age is not None:
        raise SettingsUnavailable("minStallAgeMinutes is not a whole number of minutes")
    return out


def record_listing(management_project: str) -> tuple[Sweep, list]:
    """A script task's clusters, from the gateway: every cluster in this
    run's sweep window, each swept (the publisher listed names and
    locations, not statuses, so one not serving fails its read). The
    gateway applied the scope's exclusions before cutting the window. When
    the window is cut (truncated, clusters not listed today, or a count that
    is only a lower bound), no cluster is vouched gone: every project is held
    as unlisted, so a row on a cluster outside the window stays UNKNOWN.
    No sweep part (an older gateway, or a card without delegates) is the
    tick's one failure, never a sweep of nothing."""
    try:
        import delegate_client  # in the worker image only

        targets = delegate_client.targets()
    except Exception as exc:  # no socket or no targets file: the tick's failure
        raise DelegateUnavailable(f"{type(exc).__name__}: {exc}") from exc
    part = targets.get(SWEEP_PART) if isinstance(targets, dict) else None
    if not isinstance(part, dict) or not isinstance(part.get("clusters"), list):
        raise DelegateUnavailable(f"the gateway sends no {SWEEP_PART} part, so this run has no clusters to sweep")
    page = targets.get(PAGE_PART)
    page = page if isinstance(page, dict) else {}
    clusters: list[tuple[str, str, str]] = []
    for c in part["clusters"]:
        if isinstance(c, dict) and all(isinstance(c.get(k), str) and c.get(k) for k in ("project", "location", "cluster")):
            clusters.append((c["project"], c["location"], c["cluster"]))
    unlisted = sorted(p for p in page.get("unlistedProjects") or [] if isinstance(p, str) and p)
    sweep = Sweep({management_project} | {p for p, _, _ in clusters} | set(unlisted))
    for project in unlisted:
        sweep.unlisted_projects.add(project)
        sweep.unreadable[f"{LISTING_SCOPE} {project}"] = NOT_LISTED_REASON
    not_listed = part.get("notListed") if isinstance(part.get("notListed"), int) else 0
    # The page names at most a few unlisted projects; one it counts but does
    # not name is still unlisted, so the window is held as cut, never read as
    # those projects' clusters being gone.
    unnamed = page.get("unlistedCount")
    unnamed = isinstance(unnamed, int) and not isinstance(unnamed, bool) and unnamed > len(unlisted)
    cut = part.get("truncated") is True or part.get("unknown") is True or not_listed > 0 or unnamed
    if cut:
        sweep.unlisted_projects.update(sweep.projects)
        sweep.unlisted_projects.add(fleet_scope_targets.UNRESOLVED_SCOPE_ROW)
    _record_coverage.update({"not_listed": not_listed, "window_cut": cut})
    sweepable = []
    for project, location, name in sorted(set(clusters)):
        cid = cluster_id(project, name, location)
        sweep.listed_clusters.add(cid)
        sweep.sweepable_clusters.add(cid)
        sweepable.append((cid, {"name": name, "location": location, "status": ""}))
    return sweep, sweepable


#: The most rounds a run asks for, whatever the gateway advertises: its sweep
#: window (at most 1024 clusters) over the widest round (16).
ROUNDS_MAX_LIMIT = 64
#: The script entry's timeoutSeconds on the helpers profile, which the
#: worker's deadline reserve counts from: the round gate plans within it. The
#: live row's spec.scripts entry sets this value (the Hermes job's own sweep
#: budget), under the 30-minute interval so a run ends before the next slot.
RECORD_SCRIPT_TIMEOUT_SECONDS = TICK_BUDGET_SECONDS
#: When this process started, on time.monotonic(): the worker's deadline
#: counts from the script's spawn, so the round gate does too.
_PROCESS_STARTED = time.monotonic()


def rounds_max(targets: object) -> int:
    """How many delegate rounds this run may ask for: the gateway's
    advertised roundsMax, which it sets only when the sweep window needs more
    than one round. Absent or not a count from 1 to ROUNDS_MAX_LIMIT is one
    round, as before the gateway advertised any."""
    rounds = _delegate_targets_part(targets).get("roundsMax")
    if isinstance(rounds, int) and not isinstance(rounds, bool) and 1 <= rounds <= ROUNDS_MAX_LIMIT:
        return rounds
    return 1


def round_width(targets: object) -> int:
    """How many children one round may ask for: the gateway's advertised
    widthMax, else the fallback. A run asks up to rounds_max rounds of it, so
    a tick reads at most width x rounds clusters; the cursor carries the rest
    to the next."""
    width = _delegate_targets_part(targets).get("widthMax")
    if isinstance(width, int) and not isinstance(width, bool) and 0 < width <= DELEGATE_BATCH_MAX:
        return width
    return DEFAULT_ROUND_WIDTH


def _str_set(value: object) -> set[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("not a list of strings")
    return set(value)


def _in_cluster(cid: str, scope: str) -> bool:
    return split_scope(scope)[0] == cid


def part_from_child(cid: str, text: object) -> ClusterPart:
    """A child's printed part, read as data: every field type-checked and
    every scope held to the child's own cluster, so one child can neither
    clear nor raise another cluster's rows. Raises ValueError for text that
    is not a part."""
    data = json.loads(text) if isinstance(text, str) else None
    if not isinstance(data, dict) or data.get(CHILD_PART_VERSION_KEY) != CHILD_PART_VERSION:
        raise ValueError("not a stall-scan part")
    part = ClusterPart(cid)
    part.started = data.get("started") is True
    part.cut = data.get("cut") is True
    cut_namespace = data.get("cut_namespace")
    # Only a namespace name: it becomes the cluster's resume entry and the
    # next child's start_namespace parameter.
    part.cut_namespace = cut_namespace if namespace_label(cut_namespace) else None
    read = _str_set(data.get("read", []))
    listing = data.get("listing")
    if listing == LISTING_FULL:
        part.excluded = _str_set(data.get("excluded"))
        part.namespaces = sorted(read | _str_set(data.get("unread")))
    elif listing == LISTING_OMITTED:
        part.listing_omitted = True
        part.namespaces = sorted(read)
    elif listing is not None:
        raise ValueError("an unknown listing")
    part.failed = data.get("failed") is True
    unreadable, partial = ({} if data.get(k) is None else data[k] for k in ("unreadable", "partial_scopes"))
    if not all(isinstance(m, dict) for m in (unreadable, partial)):
        raise ValueError("a map field is not a map")
    rows = [] if data.get("rows") is None else data["rows"]
    if not isinstance(rows, list):
        raise ValueError("rows is not a list")
    part.unreadable = {k: v for k, v in unreadable.items() if isinstance(v, str) and _in_cluster(cid, k)}
    for row in rows:
        if not isinstance(row, dict) or row.get("cluster") != cid:
            continue
        kept = {
            "cluster": cid,
            "namespace": str(row.get("namespace", "")),
            "object": str(row.get("object", "")),
            "heuristic": str(row.get("heuristic", "")),
            "detail": str(row.get("detail", "")),
            "stalled_for": str(row.get("stalled_for", "")),
            "stalled_seconds": row.get("stalled_seconds") if isinstance(row.get("stalled_seconds"), (int, float)) else 0,
        }
        # The key is rebuilt from the kept fields, never the child's: a key
        # of its own could name another cluster's row and overwrite it.
        part.rows[ledger_key(cid, kept)] = kept
    part.read_scopes = {scope_key(cid, namespace) for namespace in read}
    part.partial_scopes = {k: _str_set(v) for k, v in partial.items() if _in_cluster(cid, k)}
    exempt = data.get("exempt_objects", [])
    if not isinstance(exempt, list):
        raise ValueError("exempt_objects is not a list")
    part.exempt_objects = {(cid, str(e[1]), str(e[2])) for e in exempt if isinstance(e, list) and len(e) == 3 and e[0] == cid}
    discovery = data.get("discovery")
    part.discovery = discovery if isinstance(discovery, dict) else None
    timing = data.get("timing")
    part.timing = timing if isinstance(timing, dict) else None
    return part


def part_to_child_text(part: ClusterPart) -> str:
    """What a stall-scan child prints: its part, compact, for
    `part_from_child`. The credential record has no place on this path."""
    # Each namespace is named once, by its bare name: the parent prefixes
    # its own cluster, so a scope is never another cluster's.
    read = sorted({namespace for scope in part.read_scopes if (namespace := split_scope(scope)[1]) is not None})
    listing = None
    unread = excluded = None
    if part.namespaces is not None:
        listing = LISTING_OMITTED if part.listing_omitted else LISTING_FULL
        if not part.listing_omitted:
            excluded = sorted(part.excluded)
            unread = sorted(set(part.namespaces) - part.excluded - set(read))
    return json.dumps({
        CHILD_PART_VERSION_KEY: CHILD_PART_VERSION,
        "started": part.started,
        "cut": part.cut,
        "cut_namespace": part.cut_namespace,
        "listing": listing,
        "read": read,
        "unread": unread,
        "excluded": excluded,
        "failed": part.failed,
        "unreadable": part.unreadable,
        # The parent keys each row from its fields, so the child's key would
        # only take room.
        "rows": [part.rows[k] for k in sorted(part.rows)],
        "partial_scopes": {k: sorted(v) for k, v in part.partial_scopes.items()},
        "exempt_objects": sorted([list(e) for e in part.exempt_objects]),
        "discovery": part.discovery,
        "timing": part.timing,
    }, separators=(",", ":"), sort_keys=True)


def fit_child_part(part: ClusterPart, limit: int = CHILD_PART_MAX_BYTES) -> str:
    """The part's text, at most `limit` bytes. Too big whole, it drops the
    namespaces it did not read from the listing, so no row reads as GONE
    from it. Still too big, it cuts the namespaces it read from the end,
    with their rows, so their rows are held. Past that, the cluster fails.
    Every step holds rows; none clears one."""
    def fits(candidate: ClusterPart) -> str | None:
        # json.dumps escapes every non-ASCII character, so characters are bytes.
        text = part_to_child_text(candidate)
        return text if len(text) <= limit else None

    if (text := fits(part)) is not None:
        return text
    if part.namespaces is not None:
        part.listing_omitted = True
        if (text := fits(part)) is not None:
            return text
        read = sorted(part.read_scopes)

        def cut_at(keep: int) -> str | None:
            kept = set(read[:keep])
            trial = copy.copy(part)
            trial.read_scopes = kept
            trial.rows = {k: v for k, v in part.rows.items() if scope_key(v.get("cluster", ""), v.get("namespace")) in kept}
            trial.partial_scopes = {k: v for k, v in part.partial_scopes.items() if k in kept}
            trial.cut, trial.cut_namespace = True, split_scope(read[keep])[1]
            return fits(trial)

        # The most namespaces, from the start, that fit; the part says it was
        # cut at the first one it dropped. At least one is kept: a part that
        # keeps none read nothing, so the cluster fails below rather than
        # counting as read.
        low, high, best = 1, len(read) - 1, None
        while low <= high:
            mid = (low + high) // 2
            if (text := cut_at(mid)) is not None:
                low, best = mid + 1, text
            else:
                high = mid - 1
        if best is not None:
            return best
    return part_to_child_text(failed_part(part.cid, "its part was over the child output cap"))


def pair_results(batch: list[str], results: object) -> dict[str, dict]:
    """A round's results by cluster. Results pair with the tasks by entry,
    the task's 1-based place in its round; the target is the child profile's
    name, the same for every one."""
    by_cluster: dict[str, dict] = {}
    for result in results if isinstance(results, list) else []:
        entry = result.get("entry") if isinstance(result, dict) else None
        if isinstance(entry, int) and not isinstance(entry, bool) and 1 <= entry <= len(batch):
            by_cluster.setdefault(batch[entry - 1], result)
    return by_cluster


def failed_part(cid: str, reason: str) -> ClusterPart:
    """A cluster whose child brought back no part: read and failed, so its
    rows are held, not cleared."""
    part = ClusterPart(cid)
    part.started = True
    part.failed = True
    part.unreadable[scope_key(cid)] = reason
    return part


def delegate_parts(ctx: SweepContext, order: list[str]) -> list[ClusterPart]:
    """Every cluster's part from a script child, in delegate rounds of up to
    round_width clusters in cursor order: as many as the gateway's roundsMax
    allows and the round gate says still fit before the script's deadline.
    The first round always starts. A child that failed, was cut, or printed
    something that is not a part fails its cluster; a cluster no round
    reached is left unstarted, so the cursor resumes at the first of them."""
    _record_coverage.update({"read": 0, "sweepable": len(order), "rounds_used": 0, "rounds_max": 1})
    if ctx.sweep.out_of_budget(ctx.started):
        return [ClusterPart(cid) for cid in order]
    try:
        import delegate_client  # noqa: PLC0415 - in the worker image only; the Hermes path never imports it

        targets = delegate_client.targets()
        if not script_children_advertised(targets):
            raise DelegateUnavailable(f"the gateway does not advertise {CHILD_SCRIPT} children on {CHILD_PROFILE}")
        width = round_width(targets)
        rounds = rounds_max(targets)
        # After all-failed runs the saved cursor has not moved: step one
        # round past it for each, so the next clusters get their read. One
        # round, not every round the run asked: a step never passes a cluster
        # no run has asked.
        step = (_record_skip_rounds * width) % len(order)
        order = order[step:] + order[:step]
        first = order[:width]
        begun = time.monotonic()
        delegate_client.delegate([child_task(cid, ctx.resume.get(cid)) for cid in first])
        results = delegate_client.wait()
    except DelegateUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - no socket, an older worker, a refused round: the tick's failure, not a cluster's
        raise DelegateUnavailable(f"{type(exc).__name__}: {exc}") from exc
    # A first round the gateway refused, or the reserve cut before any child
    # ended, starts no cluster: the tick's failure, below.
    by_cluster = pair_results(first, results)
    asked = list(first)
    rounds_used = 1
    if rounds > 1:
        # The gate counts elapsed time from the script's spawn, as the
        # worker's deadline does; the first round, started unconditionally,
        # is its first timing.
        gate = delegate_client.RoundGate(RECORD_SCRIPT_TIMEOUT_SECONDS, started=_PROCESS_STARTED)
        gate.round_done(time.monotonic() - begun)
        while rounds_used < rounds and len(asked) < len(order) and gate.may_start() and not round_cut(asked, by_cluster):
            batch = order[len(asked) : len(asked) + width]
            begun = time.monotonic()
            try:
                delegate_client.delegate([child_task(cid, ctx.resume.get(cid)) for cid in batch])
                results = delegate_client.wait()
            except Exception as exc:  # noqa: BLE001 - the worker refused a later round: the rounds before it stand
                sys.stderr.write(f"stall_watch: round {rounds_used + 1} was not taken: {redacted_detail(f'{type(exc).__name__}: {exc}')}\n")
                break
            gate.round_done(time.monotonic() - begun)
            paired = pair_results(batch, results)
            if all(paired.get(cid, {}).get("state") == "refused" for cid in batch):
                # The gateway refused it (rounds used up, or busy): its
                # clusters were never asked, and the cursor resumes at them.
                sys.stderr.write(f"stall_watch: round {rounds_used + 1} was refused by the gateway\n")
                break
            by_cluster.update(paired)
            asked += batch
            rounds_used += 1
    _record_coverage.update({"read": len(asked), "rounds_used": rounds_used, "rounds_max": rounds})
    parts: list[ClusterPart] = []
    for cid in asked:
        result = by_cluster.get(cid)
        if result is None:
            parts.append(failed_part(cid, "its read child brought back no result"))
            continue
        state = result.get("state")
        if state in CHILD_UNSTARTED:
            parts.append(ClusterPart(cid))
            continue
        if state != CHILD_COMPLETED:
            parts.append(failed_part(cid, f"its read child ended {state if isinstance(state, str) else 'unknown'}"))
            continue
        try:
            parts.append(part_from_child(cid, result.get("text")))
        except (ValueError, TypeError):
            parts.append(failed_part(cid, "its read child printed no readable part"))
    # What each child was asked to start from, for the coverage line's
    # no-progress check.
    for part in parts:
        start = ctx.resume.get(part.cid)
        part.start_namespace = start if namespace_label(start) else None
    # The clusters no round reached are left unstarted, so the cursor
    # resumes at the first of them on the next tick.
    parts.extend(ClusterPart(cid) for cid in order[len(asked):])
    # A child keeps no discovery record between ticks, so each one that
    # reads a wildcard kind discovers again: counted, so the cost is a number.
    _record_coverage["discovery_reads"] = sum(1 for p in parts if p.discovery is not None)
    # Asked and failed: counted, so a run that read little says so. A run
    # whose every cluster asked, in every round, failed read nothing, which is
    # the tick's failure.
    started = [p for p in parts[: len(asked)] if p.started]
    failed = sum(1 for p in started if p.failed)
    _record_coverage["failed"] = failed
    if not started:
        # The gateway refused the first round, or the worker's reserve cut it
        # before any child ended.
        raise DelegateUnavailable("no read child of the first round started and ended")
    if failed == len(started):
        reasons = sorted({reason for p in started for reason in p.unreadable.values()})
        raise NoClusterRead(f"every one of the {len(started)} clusters asked failed its read: {'; '.join(reasons)[:RUN_RECORD_FAILURE_DETAIL_MAX]}")
    return parts


def round_cut(asked: list[str], by_cluster: dict[str, dict]) -> bool:
    """Whether the last round ended with a child unreported: the worker's
    deadline reserve fired, so no later round would be taken."""
    return any(by_cluster.get(cid, {}).get("state") == "unreported" for cid in asked)


def trim_state(state: dict) -> tuple[dict, list[str]]:
    """The state a run record can hold: no kubeconfig records (none exist on
    this path) and, past the broker's cap, the oldest wildcard discoveries
    dropped first, then the resume map. Rows are never dropped: a dropped row reads as cleared.
    Returns the state and the clusters whose discovery was dropped."""
    state = dict(state)
    state[CREDENTIALS_KEY] = {}
    discovered = dict(state.get(DISCOVERED_KINDS_KEY) or {})
    dropped: list[str] = []

    def size() -> int:
        return len(json.dumps({**state, DISCOVERED_KINDS_KEY: discovered}, separators=(",", ":"), sort_keys=True).encode())

    def at(cid: str) -> str:
        record = discovered[cid]
        return str(record.get(DISCOVERY_AT_KEY) or "") if isinstance(record, dict) else ""

    while discovered and size() > RUN_RECORD_STATE_MAX_BYTES:
        oldest = min(discovered, key=lambda cid: (at(cid), cid))
        discovered.pop(oldest)
        dropped.append(oldest)
    if state.get(CLUSTER_RESUME_KEY) and size() > RUN_RECORD_STATE_MAX_BYTES:
        # Next the resume map: a cut cluster read from its first namespace
        # again costs a re-read, and clears no row.
        state[CLUSTER_RESUME_KEY] = {}
    state[DISCOVERED_KINDS_KEY] = discovered
    return state, dropped


def emit(lines: list[str]) -> None:
    """A script-run task's output: the chat lines, or RUN_RECORD_SILENT when
    there are none, on stdout (the task's text result)."""
    print("\n".join(lines) if lines else RUN_RECORD_SILENT)


#: The helpers-cluster profile's target parameters (KA_PARAM_<NAME>).
CHILD_TARGET_ENVS = ("KA_PARAM_PROJECT", "KA_PARAM_LOCATION", "KA_PARAM_CLUSTER")


def child_target_from_env() -> str | None:
    """The cluster a stall-scan child reads, from its three target
    parameters; None when any is missing (not a child)."""
    values = [os.environ.get(name, "").strip() for name in CHILD_TARGET_ENVS]
    if not all(values):
        return None
    project, location, name = values
    return cluster_id(project, name, location)


def child_start(cid: str) -> dict | None:
    """The cursor a child resumes at: its start_namespace parameter, when
    that is a namespace name, as the Hermes path's cursor on this cluster
    (read_cluster_part reads from it to the end; one no longer listed reads
    from the first listed namespace after it). Any other value is ignored,
    said on stderr, and the child reads from the first namespace."""
    start = os.environ.get(CHILD_START_ENV, "")
    if not start:
        return None
    if not namespace_label(start):
        sys.stderr.write(f"stall_watch: {CHILD_START_ENV} is not a namespace name; reading from the first namespace\n")
        return None
    return {"cluster": cid, "namespace": start}


def run_as_child(cid: str) -> int:
    """A stall-scan child: read one cluster, with the run's schedule
    settings, and print its part for the parent (part_from_child). Every
    outcome is a part: settings that did not arrive, or a read that failed,
    fail the cluster with the reason; nothing is printed but the part."""
    global _child_mode, _settings
    part = ClusterPart(cid)
    try:
        _settings = handed_settings()
        _child_mode = True
        ctx = SweepContext(Sweep({split_cluster_id(cid)[0]}), now_iso(), time.monotonic(), report_source(), child_start(cid), {}, {}, {})
        part = read_cluster(ctx, cid)
    except SettingsUnavailable as exc:
        part = failed_part(cid, f"skipped: {exc}")
    except Exception as exc:  # noqa: BLE001 - the parent reads a failed part, never a traceback
        part = failed_part(cid, redacted_detail(f"{type(exc).__name__}: {exc}"))
    finally:
        _child_mode = False
        _settings = None
    print(fit_child_part(part))
    return 0


def handed_settings() -> dict:
    """This run's settings from the schedule settings file, with the row's
    min_age_minutes parameter standing in for a minimum age the file leaves
    out. SettingsUnavailable when the file is not named, can't be read, or
    has no stallWatch settings."""
    path = os.environ.get(SETTINGS_FILE_ENV, "").strip()
    if not path:
        raise SettingsUnavailable(f"{SETTINGS_FILE_ENV} is not set")
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsUnavailable(f"the schedule settings file can't be read: {type(exc).__name__}") from exc
    settings = record_settings(document)
    if "minStallAgeMinutes" not in settings and os.environ.get(MIN_AGE_PARAM_ENV, "").strip().isdigit():
        settings["minStallAgeMinutes"] = int(os.environ[MIN_AGE_PARAM_ENV].strip())
    return settings


def redacted_detail(text: str) -> str:
    """A failure's detail as the run record may hold it (helper_state stores
    detail as given). It is tool output (kubectl's or gcloud's stderr inside
    an exception), so the tool-output forms are redacted, wrapped tokens
    first, then the log forms; then it is cut, and a shape the cut left partial at the end is
    masked too."""
    import credential_shapes  # only on a failure

    text, _ = credential_shapes.redact_wrapped_tokens(text)
    text, _ = credential_shapes.redact_tool_output_counted(text)
    # The log-form pass too, so every shape `redact` masks (a header's value
    # among them) is still masked here.
    text, _ = credential_shapes.redact_counted(text)
    if len(text) > RUN_RECORD_FAILURE_DETAIL_MAX:
        text, _ = credential_shapes.redact_cut_tail(text[:RUN_RECORD_FAILURE_DETAIL_MAX])
    return text


def failure_stage(exc: BaseException) -> str:
    if isinstance(exc, SettingsUnavailable):
        return RUN_RECORD_STAGE_SETTINGS
    if isinstance(exc, DelegateUnavailable):
        return RUN_RECORD_STAGE_DELEGATE
    if isinstance(exc, NoClusterRead):
        return RUN_RECORD_STAGE_NO_CLUSTER_READ
    return RUN_RECORD_STAGE_TICK


def failure_line(failure: dict) -> str:
    """What a failed run says: a skip for missing settings, else the tick's failure."""
    if failure.get("stage") == RUN_RECORD_STAGE_SETTINGS:
        return RUN_RECORD_SETTINGS_LINE
    return RUN_RECORD_FAILED_LINE.format(error_class=failure["error_class"])


def no_read_rounds(record: dict) -> int:
    """How many runs in a row the loaded record's failure read no cluster: 0
    unless its stage is no-cluster-read."""
    failure = record.get("failure") if isinstance(record, dict) else None
    if not isinstance(failure, dict) or failure.get("stage") != RUN_RECORD_STAGE_NO_CLUSTER_READ:
        return 0
    runs = failure.get("runs")
    return runs if isinstance(runs, int) and not isinstance(runs, bool) and runs > 0 else 1


def never_ran_good(loaded) -> bool:
    """Whether the stream has had no good run: no record, or only failed
    runs' records (a failure and no last good run). A seed is a starting
    state, not an empty one."""
    if loaded is None:
        return True
    run, record = loaded
    if run == SEED_RUN_ID or not isinstance(record, dict):
        return False
    return isinstance(record.get("failure"), dict) and record.get("last_good_run") is None


def hermes_owns_the_job() -> bool:
    """Whether the operator says the Hermes job still alerts: exactly
    `hermes_owner=true` and no cutover. Anything else is not quiet."""
    return os.environ.get(HERMES_OWNER_PARAM_ENV) == HERMES_OWNER_QUIET and not os.environ.get(CUTOVER_PARAM_ENV, "").strip()


def cutover_seed_before(loaded, now: str) -> datetime | None:
    """The time before which a stall reaching the minimum age was alerted by
    the Hermes job, or None when this run seeds nothing: a stream that has
    had a good run, or a cutover that is missing, does not parse, is ahead of
    now, or is more than one interval plus slack behind it."""
    if not never_ran_good(loaded) or os.environ.get(HERMES_OWNER_PARAM_ENV) is not None:
        # Both parameters set is no state the operator renders: alert.
        return None
    raw = os.environ.get(CUTOVER_PARAM_ENV, "").strip()
    try:
        cutover = datetime.fromisoformat(raw) if raw else None
        elapsed = (datetime.fromisoformat(now) - cutover).total_seconds() if cutover else None
    except (ValueError, TypeError):  # TypeError: a time with no timezone
        return None
    if elapsed is None or elapsed < 0 or elapsed > HERMES_INTERVAL_SECONDS + CUTOVER_SLACK_SECONDS:
        return None
    return cutover - timedelta(seconds=HERMES_INTERVAL_SECONDS)


def seed_cutover_episodes(state: dict, sweep: Sweep, now: str, before: datetime, min_age: float) -> int:
    """Mark as already raised each namespace read this tick, with no episode,
    holding a row that reached the minimum age by ``before``; return how
    many. The episode is export_state's: no session and no card, so no alert
    and no card wait, and its clear still posts. Its objects are the rows that
    began by ``before``; a later row joins it as a new object would."""
    episodes = state.setdefault(EPISODES_KEY, {})
    stamp = datetime.fromisoformat(now)
    began: dict[str, list[tuple[datetime, str]]] = {}
    for entry in state["stalls"].values():
        scope = scope_key(entry["cluster"], entry["namespace"])
        if scope in episodes or scope not in sweep.read_scopes or entry.get("missed"):
            continue
        began.setdefault(scope, []).append((stamp - timedelta(seconds=row_age_seconds(entry, now)), entry["object"]))
    seeded = 0
    for scope, rows in sorted(began.items()):
        earliest = min(start for start, _ in rows)
        if earliest + timedelta(seconds=min_age) > before:
            continue
        episodes[scope] = {
            SESSION_KEY: None,
            "card": None,
            "assignee": None,
            "opened_at": (earliest + timedelta(seconds=min_age)).replace(microsecond=0).isoformat(),
            "objects": sorted({obj for start, obj in rows if start <= before}),
        }
        seeded += 1
    return seeded


def run_as_script(dry_run: bool) -> int:
    """A scheduled run on the run record, in helper_state's order: load,
    classify, print, save. A canary row's dry_run parameter puts the run on
    the canary's own stream (helper_state.stream_name) and raises nothing,
    but saves its ledger there. The --dry-run flag (a hand run) saves
    nothing. A tick that raised is announced once: a standing failure says
    nothing, and the first good run after one says it recovered."""
    global _record_mode, _settings, _record_skip_rounds
    import helper_state  # noqa: PLC0415 - in the worker image only

    stream = helper_state.stream_name(RUN_RECORD_STREAM)
    canary = stream != RUN_RECORD_STREAM
    if not canary and hermes_owns_the_job():
        # The Hermes job alerts until it yields: nothing to say, read or save.
        emit([])
        return 0
    try:
        loaded = helper_state.load(stream)
    except Exception as exc:  # noqa: BLE001 - a stream not this task's, a record not record-shaped, the store down
        # Nothing can be saved without a load: said on every run until it reads.
        sys.stderr.write(f"stall_watch: the run record did not load: {redacted_detail(f'{type(exc).__name__}: {exc}')}\n")
        emit([RUN_RECORD_FAILED_LINE.format(error_class=type(exc).__name__)])
        return 1
    record = loaded[1] if loaded is not None else {}
    ledger = RecordLedger(record.get("state"))
    _record_skip_rounds = no_read_rounds(record)
    pinned = {
        PROJECT_ENVS[0]: os.environ.get(MANAGEMENT_PROJECT_PARAM_ENV, ""),
        MIN_AGE_ENV: os.environ.get(MIN_AGE_PARAM_ENV, ""),
    }
    before = {name: os.environ.get(name) for name in (*pinned, PROJECT_ENVS[1])}
    failure = None
    lines: list[str] = []
    try:
        os.environ.update(pinned)
        os.environ.pop(PROJECT_ENVS[1], None)
        _record_coverage.clear()
        _record_seeded.clear()
        _record_mode = True
        try:
            _settings = handed_settings()
            # A dry tick, a canary's included, seeds nothing (episode_lines).
            lines = tick(ledger, dry_run=dry_run or canary, persist=not dry_run, seed_before=cutover_seed_before(loaded, now_iso()))
        except Exception as exc:  # noqa: BLE001 - one line and a failure record, never a traceback
            failure = {"stage": failure_stage(exc), "detail": redacted_detail(f"{type(exc).__name__}: {exc}"), "error_class": type(exc).__name__}
            if isinstance(exc, NoClusterRead):
                # One fingerprint whatever the clusters' reasons, so the
                # failure stands and its run count steps the next round on.
                failure["signature"] = RUN_RECORD_STAGE_NO_CLUSTER_READ
    finally:
        _record_mode = False
        _settings = None
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    if dry_run:
        if failure is not None:
            # No record keeps a dry run's failure, so its detail goes here.
            sys.stderr.write(f"stall_watch: {failure['detail']}\n")
        emit(lines if failure is None else [failure_line(failure)])
        return 0
    try:
        transition = helper_state.classify(loaded, failure)
    except Exception as exc:  # noqa: BLE001 - a record classify refuses: one line, nothing saved
        sys.stderr.write(f"stall_watch: the run could not be classified: {redacted_detail(f'{type(exc).__name__}: {exc}')}\n")
        print(RUN_RECORD_UNSAVED_LINE.format(error_class=type(exc).__name__))
        return 1
    if failure is not None:
        emit([failure_line(failure)] if transition.new_failure else [])
        return save_once(lambda: helper_state.save_failed(stream, loaded, transition.failure), helper_state)
    if transition.recovered:
        lines = [RUN_RECORD_RECOVERED_LINE, *lines]
    # Printed before the save: a save that fails repeats an announcement rather than losing it.
    emit(lines)
    saved = ledger.saved or empty_state()
    state, dropped = trim_state(saved)
    summary = {RUN_RECORD_LINES_KEY: lines}
    if dropped:
        summary[RUN_RECORD_TRIMMED_KEY] = dropped
    if dropped_resume := sorted(set(saved.get(CLUSTER_RESUME_KEY) or {}) - set(state.get(CLUSTER_RESUME_KEY) or {})):
        summary[RUN_RECORD_TRIMMED_RESUME_KEY] = dropped_resume
    if _record_coverage:
        summary[RUN_RECORD_COVERAGE_KEY] = dict(_record_coverage)
    if _record_seeded.get(RUN_RECORD_SEEDED_KEY):
        summary[RUN_RECORD_SEEDED_KEY] = _record_seeded[RUN_RECORD_SEEDED_KEY]
    return save_once(lambda: helper_state.save_ok(stream, state, summary), helper_state)


def save_once(save, helper_state) -> int:
    """Save the run's record. A retried run whose task already saved one gets
    RunAlreadySaved: that record stands, and the retry is done."""
    already = getattr(helper_state, "RunAlreadySaved", None)
    try:
        save()
    except Exception as exc:  # noqa: BLE001 - said in one line, never a traceback
        if already is not None and isinstance(exc, already):
            return 0
        sys.stderr.write(f"stall_watch: the run record was not saved: {redacted_detail(f'{type(exc).__name__}: {exc}')}\n")
        print(RUN_RECORD_UNSAVED_LINE.format(error_class=type(exc).__name__))
        return 1
    return 0


def export_state(path: Path) -> int:
    """Print this pod's ledger as the run record's state seed, once, before
    the helper's first run; change nothing. An open episode's session and
    card mean nothing on the new path, so each becomes "alert already
    raised, no triage task": no re-alert, and its clear still posts. A
    ledger that is not one is refused, never exported as an empty one."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = None
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"stall_watch: refusing to export {path}: {exc}\n")
        return 1
    if data is not None and (not isinstance(data, dict) or data.get("version") not in (STATE_SCHEMA_VERSION, PROJECTLESS_SCHEMA_VERSION)):
        sys.stderr.write(f"stall_watch: refusing to export {path}: not a stall-watch ledger this version reads\n")
        return 1
    state = parse_state(data, project_id_from_env()) if data is not None else empty_state()
    for episode in (state.get(EPISODES_KEY) or {}).values():
        if isinstance(episode, dict):
            episode[SESSION_KEY] = None
            episode["card"] = None
            episode.pop("pending", None)
    state, _ = trim_state(state)
    # The seed is record-shaped, as helper_state reads a run record.
    seed = {"run_id": SEED_RUN_ID, "v": SEED_RECORD_VERSION, "state": state, "failure": None}
    print(json.dumps(seed, separators=(",", ":"), sort_keys=True))
    return 0


def project_id_from_env() -> str | None:
    """The management project from the environment alone, no gcloud."""
    for name in PROJECT_ENVS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="sweep and print; write no state and raise no alert")
    parser.add_argument("--state", type=Path, help=f"ledger path (default: <home>/{PROFILES_DIR}/{PLATFORM_PROFILE}/{CRON_DIR}/{STATE_FILE_NAME}, or ${STATE_PATH_ENV})")
    parser.add_argument(EXPORT_STATE_FLAG, action="store_true", help="print the ledger as the helper run record's state seed, once, before its first run; change nothing")
    args = parser.parse_args(argv)
    if run_record_mode() and not args.export_state:
        child = child_target_from_env()
        if child is not None:
            return run_as_child(child)
        return run_as_script(dry_run=args.dry_run)
    agent_home = Path(gitops_workspace.agent_home())
    state_path = args.state or Path(os.environ.get(STATE_PATH_ENV) or agent_home / PROFILES_DIR / PLATFORM_PROFILE / CRON_DIR / STATE_FILE_NAME)
    if args.export_state:
        return export_state(state_path)
    lines = tick(state_path, dry_run=args.dry_run)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
