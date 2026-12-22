#!/usr/bin/env python3
"""collect.py — Procedural collector for the fleet-audit checks that are code
wearing prose.

The manifest it prints is the contract in
docs/designs/fleet-audit-collector-manifest.md, which `audit_report.py finish
--manifest-file` cross-checks the published document against.

**Scope: three streams' check tables in full.** `obtainability-audit`'s
thirty-six-check roster (§3.1–§3.36 of `governance/obtainability_audit_sop.md`),
`compliance-audit`'s twenty-two-check roster (§2.1–§2.22 of
`governance/compliance_audit_sop.md`), and `ai-security-audit`'s six-check
roster (§3.1–§3.6 of `governance/ai_security_audit_sop.md`). Every check the
three SOPs define is mechanical — none needed a `needs_triage` judgment call
to *find*, including ai-security's §3.4, whose severity forks on whether the
same container also trips §3.2, a fact both checks compute from the same dump —
so nothing was left on the SOP side to skip. Seven checks' *fixes* do need a
reader -- `netpol-missing`'s remedy is a default-deny NetworkPolicy, for one --
so their candidates carry a marker that keeps the automatic sweep from
opening them (`TRIAGE_BY_SLUG`). Other streams have their own
collectors (`fleet_drift.py`, `patch_readiness.py`) or none. The three streams
collect in different shapes: obtainability answers most checks from one
workload dump plus supplemental CRD and node-pool reads for §3.24/§3.26/§3.30/§3.31/§3.35,
Cloud Monitoring boot-disk/log-throughput and Cloud Logging kubelet rotation
reads for §3.31 on Standard clusters, a pod
read for §3.28 that is issued only when a workload is short of available pods
or mid-rollout, targeted namespaced pod and `pods.metrics.k8s.io` reads for
§3.32/§3.33 when observability collectors are present, a Cloud Logging read
of the API server request log for §3.36 where a cluster writes it, with one
bounded pod read per caller address it names, and the reads its
declaration fields need; compliance issues
several distinct `kubectl` and `gcloud` reads per cluster, seven of them
best-effort cluster reads (five because their CRDs are not installed everywhere, two because
an identity may not list webhook configurations or EndpointSlices), one deduplicated
best-effort `gcloud projects describe` per unique project §2.21's Workload Identity annotations name,
and a fallback `gcloud container node-pools describe` for §2.22 when a Config Connector
`ContainerNodePool` targets a cluster outside the swept fleet; ai-security reads
a workload dump and a Service dump, the second backing exactly one check
(`inference-endpoint-public`) that joins it against the first.
`collect_cluster` is a thin dispatcher over a per-stream *context builder* for
exactly this reason — the engine below is what every stream shares, not what
the first one happened to need.

What this file does for the checks it covers:

  1. Discovers the install's scope: the projects the agent passes from the platform_control
     `fleet_scope` tool (`--scope-projects`); without them, on an install that declares no
     scope, every project the caller can see (`gcloud projects list`) or the one `--project`
     names, and on a sandbox whose operator says a scope is declared, nothing: the run
     refuses and names the tool. Then enumerates each project's clusters
     (`gcloud container clusters list`), naming every cluster
     `<project>/<location>/<name>` because a bare name is unique only inside
     one project and location. With `--cluster <location>/<name>` (and
     `--project`), only that cluster is read: the project's others are
     recorded as not read here, and a cluster the listing doesn't return is
     refused with nothing read (#5623: one fan-out child per cluster).
  2. Fetches per-cluster credentials into an isolated kubeconfig — the same
     path convention every SOP already uses (`AGENTS.md`, "Cluster
     Credentials") — then runs the stream's context builder: one workload dump
     plus supplemental CRD, node-pool, pod and Cloud Logging reads for
     obtainability (each where its check calls for it), several
     distinct `kubectl`/`gcloud` reads for compliance, two dumps for
     ai-security, each behind its own fail-closed
     `jq -e`-equivalent gate so a truncated or empty result cannot read as a
     clean cluster.
  3. Runs every covered check's filter against the collected context, in
     parallel across clusters (a thread pool; each cluster's kubeconfig is a
     private file, so no cluster's read can bleed into another's).
  4. Emits the run manifest: for every enumerated cluster, an outcome,
     the literal collection commands (so `checks_run` stays falsifiable),
     and every candidate finding.

The agent's job on a covered check shrinks to: run this script, read the
manifest, and — because every check converted so far is fully mechanical —
copy each candidate into `findings.json`
with the recommendation prose the validator requires. Nothing here writes to
a cluster; every subprocess this module runs is `gcloud`/`kubectl` read
verbs, in the same register `command_policy.py` already allows an agent's
own shell to run.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import datetime
import errno
import functools
import hashlib
import importlib
import ipaddress
import json
import math
import os
import posixpath
import re
import shlex
import stat
import subprocess  # noqa: F401 -- the tests patch subprocess.run through this module's name
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator, NamedTuple

MANIFEST_VERSION = 1

# A digest of this file, published in the manifest so a reader can tell which
# collector source produced a run. It is carried, not read: nothing downstream
# compares it today.
# Long enough that two collector sources will not collide, short enough to
# read in a log line. It has to agree across every collector: the comparison
# is between one run's revision and the last one's, so a file that truncated
# differently would report a moved collector on the run that changed it.
REVISION_DIGEST_CHARS = 12
CHECKS_REVISION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[
    :REVISION_DIGEST_CHARS
]

# The per-cluster kubeconfig directory, `KUBECONFIG_DIR`, is set below once
# `credential_proxy_client` is importable.
# The shared kubeconfig directory is this uid's and closed to every other
# uid: 0755, so only its owner (and root, which no mode binds) creates
# entries in it. The file names are public and fixed, so a directory other
# uids could write would let any login on the pod plant an entry at a
# cluster's name before the tick writes it. A hand run over `kubectl exec`
# lands as root while the tick runs as uid 1000: root writes into the tick's
# directory as it is, and a directory another uid made first (a root hand
# run's) is moved aside in the parent, which is this uid's, and remade
# (`prepare_kubeconfig`); a wider mode an earlier run or an operator left is
# brought back to this one.
KUBECONFIG_DIR_MODE = 0o755
KUBECONFIG_DIR_MODE_MASK = 0o7777
# The directory $KUBE_AGENTS_KUBECONFIG_DIR names is not shared: a profile
# worker's scratch mount, this uid's alone and emptied after every task
# (#7462). It is made and kept at 0700
# (`credential_proxy_client.KUBECONFIG_OVERRIDE_DIR_MODE`); the shared
# `$HERMES_HOME/.kubeconfigs` keeps the 0755 above.
# A chmod the filesystem refuses (mode bits it does not carry, a read-only
# mount) on a directory this uid owns alone -- the owner able to write and
# search it, no other uid able to write in it (0700, say) -- keeps the
# directory at its mode, said on stderr: it is closed to other uids as the
# rule asks. Any other mode the chmod cannot reach is the note.
KUBECONFIG_DIR_OWNER_WRITE_SEARCH = 0o300
KUBECONFIG_DIR_OTHERS_WRITE = 0o022
KUBECONFIG_MODE_KEPT_FORMAT = "{directory} stays at mode {mode}, which could not be changed to {wanted} ({error}): this uid's own and closed to other uids, so usable"
KUBECONFIG_UNUSABLE_FORMAT = "{name}.unusable-{stamp}"
KUBECONFIG_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
# What may stand at a kubeconfig's name before gcloud writes it: this uid's
# own regular file, writable, which gcloud overwrites. A link is removed
# (never written through); anything else that is not a regular file -- a
# directory planted at the name -- is moved aside under the directory's own
# aside name and said on stderr; another uid's file (root's after a hand run,
# the tick's from root's side) or one this uid cannot write is removed, and
# gcloud writes a fresh file. Each refusal is the note.
KUBECONFIG_FILE_NOT_READ_FORMAT = "{path} could not be read ({error})"
KUBECONFIG_NOT_A_FILE_MOVED_FORMAT = "{path}: not a regular file, moved aside to {aside}; gcloud writes a fresh file"
KUBECONFIG_NOT_A_FILE_FORMAT = "{path} is not a regular file, which a kubeconfig must be, and could not be moved aside ({error})"
KUBECONFIG_NOT_REPLACED_FORMAT = "{path} is not this uid's writable file and could not be replaced ({error})"
# A rename that finds the directory already moved: another thread of this
# run, or another collector's tick in the same second, won the move-aside
# between this thread's stat and its rename (the source gone, or the aside
# of this second already holding it). Not a refusal: the thread reads what
# stands there now and goes on.
KUBECONFIG_MOVED_BY_ANOTHER_ERRNOS = (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST)
# A symlink at the shared directory's name, which the agent's own account can
# plant, is never followed: the rule refuses it with a note, its chmod goes
# through a descriptor opened without following, and `fetch_credentials`
# runs no gcloud through a directory the rule refused, so a root run neither
# chmods nor writes into whatever the link points at. A link planted at the
# kubeconfig file's name is removed before gcloud writes it: `exists()` would
# follow it and root's `os.access` would keep it.
KUBECONFIG_IS_SYMLINK_FORMAT = "{directory} is a symbolic link, which the shared directory may not be; it was not followed"
KUBECONFIG_LINK_NOT_REMOVED_FORMAT = "{path} is a symbolic link, which a kubeconfig may not be, and could not be removed ({error})"
# The rc a refused directory stands for in the credentials result: gcloud
# was not run, and the note is the result's error.
KUBECONFIG_REFUSED_RC = 1
ROOT_UID = 0
DEFAULT_TIMEOUT_S = 60
# How many clusters a sweep reads at once: broker_admission.sweep_width(),
# resolved in collect_fleet. Every check is a kubectl or gcloud the credential
# broker runs, and the broker admits its slot cap or what its child memory
# budget fits at the container's effective limit, whichever is smaller: 8 at
# the operator's default 2Gi limit, and on GKE Autopilot without bursting, where
# the limit is the 2Gi default request; fewer where an override sets a smaller
# memory request. A wider pool only queues the rest at the broker,
# where a check still waiting at its 60 s admission bound is refused busy, or
# hits DEFAULT_TIMEOUT_S here first and reads its cluster as unreachable. So the
# width is read from the broker (GET /v1/exec/admission): its interactive cap
# (admitted - 1) less the session cap's headroom for chat, never below four,
# from six admitted up (the headroom is whole from seven), and at most four or the
# interactive cap below that; four when the broker can't say
# (broker_admission.width_for). The procedural collectors beside this
# file resolve the same width. stall_watch.py's and cluster_agent_reconcile.py's
# background listing pools stay at four: they share the broker with kanban
# workers, and their own comments say why.

# A judgement this collector hands the sweep (`audit_report.py`'s
# `NO_SWEEP_TRIAGE`, which carries the same string). A `netpol-missing` fix
# writes a default-deny NetworkPolicy, and a namespace that has been serving
# traffic with no policy at all can lose callers nobody listed the moment it
# lands. The finding is still mechanical; whether to cut that traffic off is
# not, so the sweep withholds it and `/remediate <id>` opens it by name.
NETPOL_MISSING_SLUG = "netpol-missing"
NETPOL_DEFAULT_DENY_TRIAGE = "default-deny"
# The other checks whose fix a reader has to judge, for the same reason: the
# finding is mechanical and the remedy can break what the check never read.
# `default-sa-automount`'s fix turns the token off for every pod on the
# namespace's default ServiceAccount, and the check cannot see which of them
# call the API server. `service-selects-nothing`'s fix rewrites the selector
# or deletes the Service, a choice the SOP calls a judgement. And
# `spread-not-achieved`'s fix is a `DoNotSchedule` spread, which leaves a
# replica Pending when the pool shrinks. None is on `MAJOR_SWEEP_CHECKS`, so a
# `major` one waits regardless; the marker is what holds a `critical` one (a
# §3.16 Service behind a load balancer) and what names the reason in the ledger.
SA_TOKEN_TRIAGE = "namespace-token"
SERVICE_SELECTOR_TRIAGE = "service-selector"
HARD_SPREAD_TRIAGE = "hard-spread"
# §2.19: the fix narrows one team's ServiceEntry, and which team keeps the
# host is the owners' call, not one the check can read off the objects.
SERVICEENTRY_OWNER_TRIAGE = "serviceentry-owner"
SERVICEENTRY_HOST_COLLISION_SLUG = "serviceentry-host-collision"
# §3.28: the fix follows from why the pull fails (a registry permission, an
# image path, a credential), which this check does not establish and the
# alert's triage does.
IMAGE_PULL_FAILING_SLUG = "image-pull-failing"
IMAGE_PULL_TRIAGE = "image-pull"
# §3.31: changing node-pool boot disk type/size or kubelet log-rotation config
# recreates nodes and requires an operator-planned rollout.
BOOT_DISK_LOG_THROUGHPUT_SLUG = "boot-disk-log-throughput"
BOOT_DISK_SIZING_TRIAGE = "boot-disk-sizing"
TRIAGE_BY_SLUG = {
    NETPOL_MISSING_SLUG: NETPOL_DEFAULT_DENY_TRIAGE,
    "default-sa-automount": SA_TOKEN_TRIAGE,
    "service-selects-nothing": SERVICE_SELECTOR_TRIAGE,
    "spread-not-achieved": HARD_SPREAD_TRIAGE,
    SERVICEENTRY_HOST_COLLISION_SLUG: SERVICEENTRY_OWNER_TRIAGE,
    IMAGE_PULL_FAILING_SLUG: IMAGE_PULL_TRIAGE,
    BOOT_DISK_LOG_THROUGHPUT_SLUG: BOOT_DISK_SIZING_TRIAGE,
}

# §3.31 (`boot-disk-log-throughput`): GCE boot-disk performance ceilings,
# Cloud Monitoring throughput/ephemeral-storage reads, Cloud Logging kubelet
# rotation-stall reads, kubeletConfig log-rotation budget, and GKE 1.34
# pd-standard page-cache regression advisory note.
DISK_TYPE_PD_STANDARD = "pd-standard"
DISK_TYPE_PD_BALANCED = "pd-balanced"
DISK_TYPE_PD_SSD = "pd-ssd"
DISK_TYPE_PD_EXTREME = "pd-extreme"
DISK_TYPE_HYPERDISK_BALANCED = "hyperdisk-balanced"
DISK_TYPE_HYPERDISK_BALANCED_HA = "hyperdisk-balanced-high-availability"
DISK_TYPE_HYPERDISK_THROUGHPUT = "hyperdisk-throughput"
DISK_TYPE_HYPERDISK_EXTREME = "hyperdisk-extreme"
DEFAULT_BOOT_DISK_TYPE = DISK_TYPE_PD_BALANCED
DEFAULT_BOOT_DISK_SIZE_GB = 100
# GCE Persistent Disk and Hyperdisk documented performance ceilings.
PD_STANDARD_WRITE_MB_PER_GB = 0.12
PD_STANDARD_MAX_WRITE_MB_S = 400.0
PD_STANDARD_READ_IOPS_PER_GB = 0.75
PD_STANDARD_MAX_READ_IOPS = 7500.0
PD_STANDARD_WRITE_IOPS_PER_GB = 1.5
PD_STANDARD_MAX_WRITE_IOPS = 15000.0
PD_BALANCED_BASE_MB_S = 140.0
PD_BALANCED_MB_PER_GB = 0.28
PD_BALANCED_MAX_MB_S = 1200.0
PD_BALANCED_BASE_IOPS = 3000.0
PD_BALANCED_IOPS_PER_GB = 6.0
PD_BALANCED_MAX_IOPS = 80000.0
PD_SSD_MB_PER_GB = 0.48
PD_SSD_MAX_MB_S = 1200.0
PD_SSD_IOPS_PER_GB = 30.0
PD_SSD_MAX_IOPS = 100000.0
HYPERDISK_BALANCED_BASE_MB_S = 140.0
HYPERDISK_BALANCED_BASE_IOPS = 3000.0
HYPERDISK_THROUGHPUT_BASE_MB_S = 10.0
EXTREME_DISK_BASE_MB_S = 250.0
EXTREME_DISK_BASE_IOPS = 3000.0
BOOT_DISK_THROUGHPUT_WARN_RATIO = 0.50
BOOT_DISK_EPHEMERAL_WARN_RATIO = 0.85
BYTES_PER_MB = 1_000_000.0
BYTES_PER_MIB = 1024.0 * 1024.0
BYTES_PER_GIB = 1024.0 * 1024.0 * 1024.0
PERCENT_SCALE = 100.0
DEFAULT_CONTAINER_LOG_MAX_SIZE_BYTES = 10 * 1024 * 1024
DEFAULT_CONTAINER_LOG_MAX_SIZE_LABEL = "10Mi"
DEFAULT_CONTAINER_LOG_MAX_FILES = 5
GKE_LOG_CACHE_REGRESSION_MAJOR = 1
GKE_LOG_CACHE_REGRESSION_MINOR = 34
# Contextual advisory note on GKE 1.34 pd-standard pools: kept as a note on
# findings triggered by throughput, ephemeral-storage, DiskPressure, or
# rotation-stall signals rather than a standalone minor finding, because no
# single fixed 1.34 patch build is pinned across all GKE channels.
GKE_LOG_CACHE_FIXED_VERSION: tuple[int, int, int, int] | None = None
GKE_VERSION_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-gke\.(?P<build>\d+))?"
)
LOG_SIZE_QUANTITY_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[KMGTPE]i?|[kmgtpe]i?|B|b)?\s*$"
)
LOG_SIZE_UNIT_BYTES: dict[str, float] = {
    "": 1.0,
    "b": 1.0,
    "k": 1000.0,
    "m": 1000.0 ** 2,
    "g": 1000.0 ** 3,
    "t": 1000.0 ** 4,
    "p": 1000.0 ** 5,
    "e": 1000.0 ** 6,
    "ki": 1024.0,
    "mi": 1024.0 ** 2,
    "gi": 1024.0 ** 3,
    "ti": 1024.0 ** 4,
    "pi": 1024.0 ** 5,
    "ei": 1024.0 ** 6,
}
MONITORING_SCOPE = "https://www.googleapis.com/auth/monitoring.read"
MONITORING_TIMESERIES_URL = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
MONITORING_TIMEOUT_S = 30
MONITORING_PAGES_MAX = 20
MONITORING_PAGE_SIZE = 500
MONITORING_HTTP_OK = 200
MONITORING_CURL_PREFIX = "curl -sSG"
MONITORING_URL_SAFE_PAIR_RE = re.compile(r"^[A-Za-z0-9_.-]+=[A-Za-z0-9_.:-]+$")
DISK_WRITE_BYTES_METRIC = "compute.googleapis.com/instance/disk/write_bytes_count"
LOGGING_BYTE_COUNT_METRIC = "logging.googleapis.com/byte_count"
NODE_EPHEMERAL_USED_METRIC = "kubernetes.io/node/ephemeral_storage/used_bytes"
BOOT_DISK_MONITORING_WINDOW_HOURS = 6
BOOT_DISK_SECONDARY_ALIGNMENT_PERIOD = f"{BOOT_DISK_MONITORING_WINDOW_HOURS * 3600}s"
BOOT_DISK_EPHEMERAL_WINDOW_HOURS = 1
BOOT_DISK_ALIGNMENT_PERIOD = "60s"
BOOT_DISK_EPHEMERAL_ALIGNMENT_PERIOD = "300s"
BOOT_DISK_RATE_ALIGNER = "ALIGN_RATE"
BOOT_DISK_MAX_ALIGNER = "ALIGN_MAX"
BOOT_DISK_REDUCE_SUM = "REDUCE_SUM"
# The three cluster labels too: while the install excludes a cluster, the
# broker passes a series only when its labels name the task's cluster.
BOOT_DISK_LOG_GROUP_BY: tuple[str, ...] = (
    "resource.label.node_name",
    "resource.label.project_id", "resource.label.location", "resource.label.cluster_name",
)
BOOT_DISK_CACHE_KWARG = "boot_disk_cache"
GKE_NODE_NAME_PREFIX_TEMPLATE = "gke-{cluster}-{pool}-"
GKE_NODE_TAIL_MAX_HYPHENS = 1
BOOT_DEVICE_DEFAULT_NAME = "persistent-disk-0"
EPHEMERAL_DEVICE_TYPE = "ephemeral"
KUBELET_LOG_FRESHNESS_HOURS = 24
KUBELET_LOG_FRESHNESS_ARG = "24h"
KUBELET_LOG_LIMIT = 50
# `gcloud logging read --freshness` and the relay's freshness_filter add their
# time bound only to a filter that does not hold FILTER_TIME_WORD, and a
# cluster, pool or node name in the filter can hold it. Such a filter gets the
# bound written into it, so the read keeps its window either way.
FILTER_TIME_WORD = "timestamp"
FILTER_TIME_BOUND = 'timestamp>="{start}" AND ({filter})'
FILTER_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
BOOT_DISK_COMMAND_JOIN = "; "
# Below `audit_report.MAX_COMMAND_CHARS` (2000), which `finish` enforces on
# every `checks_run[].command`. The logging read's project anchor and its three
# cluster group-by fields (#10271) take the longest-name chain past 1900.
BOOT_DISK_MAX_COMMAND_CHARS = 1960
KUBELET_LOG_TIMEOUT_S = 30
KUBELET_ROTATE_FAIL_PHRASE = "Failed to rotate log for container"
KUBELET_NO_SPACE_PHRASE = "no space left on device"
KUBELET_LOG_FILTER_TEMPLATE = (
    'resource.type="k8s_node" '
    'AND resource.labels.cluster_name="{cluster}" '
    'AND resource.labels.location="{location}" '
    f'AND ("{KUBELET_ROTATE_FAIL_PHRASE}" OR "{KUBELET_NO_SPACE_PHRASE}")'
)
NODE_DISK_PRESSURE_CONDITION = "DiskPressure"
NODE_POOL_OBJECT_PREFIX = "NodePool/"
MAX_EXCERPT_NODES = 3
OBTAINABILITY_AUDIT_ID = "obtainability-audit"
MONITORING_SESSION_KWARG = "monitoring_session"
AUTOPILOT_BOOT_DISK_NOT_APPLICABLE_REASON = (
    "Autopilot clusters manage node boot disks and kubelet log rotation "
    "automatically and do not expose user-managed node pools."
)
_IMPACT_BOOT_DISK_STALL = (
    "Kubelet log rotation is stalling or a node in this pool is already under "
    "DiskPressure: container logs can grow past their rotation cap, push the "
    "root filesystem past the 85% watermark, and trigger pod evictions."
)
_IMPACT_BOOT_DISK_THROUGHPUT = (
    "Measured per-node boot-disk or logging write throughput exceeds half of "
    "this pool's sustained boot-disk ceiling, leaving insufficient I/O headroom "
    "for kubelet log rotation and risking DiskPressure pod evictions under load."
)

# §3.26 (`ingress-gateway-healthcheck-mismatch`): in-cluster cross-check of
# HTTPRoute / Ingress backendRefs, Service numeric targetPorts, and
# BackendConfig / HealthCheckPolicy probe ports against backing workloads.
INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG = "ingress-gateway-healthcheck-mismatch"
KUBECTL_CHUNK_SIZE_ARG = "--chunk-size=500"
INGRESS_KIND = "Ingress"
HTTPROUTE_KIND = "HTTPRoute"
BACKEND_CONFIG_KIND = "BackendConfig"
HEALTH_CHECK_POLICY_KIND = "HealthCheckPolicy"
SERVICE_KIND = "Service"
CORE_API_GROUP = ""
HTTPROUTE_CRD_RESOURCE = "httproutes.gateway.networking.k8s.io"
BACKEND_CONFIG_CRD_RESOURCE = "backendconfigs.cloud.google.com"
HEALTH_CHECK_POLICY_CRD_RESOURCE = "healthcheckpolicies.networking.gke.io"
INGRESS_GATEWAY_CRD_RESOURCES: tuple[str, ...] = (
    HTTPROUTE_CRD_RESOURCE,
    BACKEND_CONFIG_CRD_RESOURCE,
    HEALTH_CHECK_POLICY_CRD_RESOURCE,
)
INGRESS_GATEWAY_CRD_META: dict[str, tuple[str, str]] = {
    HTTPROUTE_CRD_RESOURCE: (HTTPROUTE_KIND, "http_routes"),
    BACKEND_CONFIG_CRD_RESOURCE: (BACKEND_CONFIG_KIND, "backend_configs"),
    HEALTH_CHECK_POLICY_CRD_RESOURCE: (HEALTH_CHECK_POLICY_KIND, "health_check_policies"),
}
BACKEND_CONFIG_ANNOTATIONS: tuple[str, ...] = (
    "cloud.google.com/backend-config",
    "beta.cloud.google.com/backend-config",
)
HEALTH_CHECK_SUBCONFIG_KEYS: tuple[str, ...] = (
    "httpHealthCheck",
    "httpsHealthCheck",
    "http2HealthCheck",
    "tcpHealthCheck",
    "sslHealthCheck",
    "grpcHealthCheck",
)
PORT_SPEC_USE_SERVING = "USE_SERVING_PORT"
PORT_SPEC_USE_NAMED = "USE_NAMED_PORT"
REQUEST_MIRROR_FILTER_TYPE = "RequestMirror"
DEFAULT_PORT_PROTOCOL = "TCP"
PROBE_FIELDS: tuple[str, ...] = ("readinessProbe", "livenessProbe", "startupProbe")
READINESS_PROBE_FIELD = "readinessProbe"
PROBE_PORT_HANDLERS: tuple[str, ...] = ("httpGet", "tcpSocket", "grpc")
RESTART_POLICY_ALWAYS = "Always"
WILDCARD_PORT_KEY = "*"
# Container port names that expose observability, health, or admin endpoints
# rather than application traffic. A container declaring only these ports does
# not state a serving-port contract for Service targetPort comparison.
AUXILIARY_PORT_NAMES: frozenset[str] = frozenset(
    {
        "metrics",
        "http-metrics",
        "https-metrics",
        "prometheus",
        "prom",
        "telemetry",
        "health",
        "healthz",
        "ready",
        "readyz",
        "live",
        "livez",
        "probe",
        "probes",
        "status",
        "admin",
        "debug",
        "pprof",
        "stats",
    }
)
ADDON_MANAGER_MODE_LABEL = "addonmanager.kubernetes.io/mode"
OPT_OUT_EXEMPT_VALUE = "exempt"
_IMPACT_INGRESS_GATEWAY_HEALTHCHECK_MISMATCH = (
    "Traffic routed through an Ingress or Gateway HTTPRoute, or probed by a "
    "load-balancer health check, targets a port that the Service or its backing "
    "pods do not expose, so requests or health checks fail while the pods report Ready."
)

# §3.27 (`network-daemonset-missing-ccc-toleration`): a DaemonSet that sets up
# networking on each node, read against the taints of the cluster's nodes.
NETWORK_DAEMONSET_MISSING_TOLERATION_SLUG = "network-daemonset-missing-ccc-toleration"
# The context key saying the cluster is Autopilot, where S1 binds this check.
CONTEXT_AUTOPILOT = "autopilot"
# The one system namespace 3.27 reads on a Standard cluster: where GKE's
# documented ip-masq-agent manifest is applied by the cluster's owner. The
# others (`gke-managed-*`, `gmp-system`, ...) hold objects that are not the
# owner's to edit, with or without the add-on label.
OWNER_APPLIED_SYSTEM_NAMESPACE = "kube-system"
DAEMONSET_KIND = "DaemonSet"
NODE_POOL_LABEL = "cloud.google.com/gke-nodepool"
HOST_PATH_VOLUME = "hostPath"
HOST_PATH_SEPARATOR = "/"
# Where a network plug-in keeps its configuration and its binaries on a node
# (kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/network-plugins/).
# A mount of either directory, or of a path under it, marks a node-networking
# agent.
CNI_HOST_DIRECTORIES = ("/etc/cni/net.d", "/opt/cni/bin")
# Where GKE's node image keeps those binaries. Matched whole only: other node
# software lives in its subdirectories. With the two above it is the
# `CNI_HOST_PATHS` of fleet-upgrade-verification's `upgrade_shape_tables.py`,
# copied because this script ships and runs standalone.
GKE_CNI_BINARY_DIRECTORY = "/home/kubernetes/bin"
# The two taints GKE puts on a node to keep software built for another platform
# off it: `node.kubernetes.io/os=windows:NoSchedule` on Windows Server nodes
# ("helps ensure that the GKE scheduler does not attempt to run Linux
# containers on Windows Server nodes",
# docs.cloud.google.com/kubernetes-engine/docs/how-to/deploying-windows-app) and
# `kubernetes.io/arch=arm64:NoSchedule` on Arm nodes ("prevents x86-compatible
# workloads from being inadvertently scheduled to your Arm nodes",
# docs.cloud.google.com/kubernetes-engine/docs/how-to/prepare-arm-workloads-for-deployment).
# A DaemonSet that does not tolerate one is read as not built for that
# platform, and the node as none of its nodes: a toleration there would start
# an image the node cannot run.
PLATFORM_SEPARATION_TAINT_KEYS = frozenset({"node.kubernetes.io/os", "kubernetes.io/arch"})
# Two more taints that describe a node's state, not a node pool
# (kubernetes.io/docs/reference/labels-annotations-taints/): a node a person
# marked out of service, and one the cloud provider reports shut down.
NODE_STATE_TAINT_KEYS = frozenset(
    {"node.kubernetes.io/out-of-service", "node.cloudprovider.kubernetes.io/shutdown"}
)
# Taints a node carries only until its own start-up is done, so not a node
# pool's standing taint: the one Cilium puts on a node until its agent is ready
# ("Cilium runs on the node, initializes it and, once ready, removes the
# aforementioned taint", docs.cilium.io/en/stable/installation/taints/), and
# the cluster autoscaler's start-up prefixes ("meant to be used when there is
# an operation that has to complete before any pods can run on the node"; the
# `ignore-taint` prefix is "deprecated and treated as startup taints",
# cluster-autoscaler/FAQ.md).
NODE_STARTUP_TAINT_KEYS = frozenset({"node.cilium.io/agent-not-ready"})
NODE_STARTUP_TAINT_KEY_PREFIXES = (
    "startup-taint.cluster-autoscaler.kubernetes.io/",
    "ignore-taint.cluster-autoscaler.kubernetes.io/",
)
# The taint effects that keep a pod off a node. `PreferNoSchedule` does not.
TAINT_EFFECTS_KEEPING_PODS_OFF = frozenset({"NOSCHEDULE", "NOEXECUTE"})
# The one node field a node affinity term may match on.
NODE_NAME_FIELD = "metadata.name"
# The node selector operators.
NODE_SELECTOR_OP_IN = "In"
NODE_SELECTOR_OP_NOT_IN = "NotIn"
NODE_SELECTOR_OP_EXISTS = "Exists"
NODE_SELECTOR_OP_DOES_NOT_EXIST = "DoesNotExist"
NODE_SELECTOR_OP_GT = "Gt"
NODE_SELECTOR_OP_LT = "Lt"
DAEMONSET_STATUS_DESIRED = "desiredNumberScheduled"
DAEMONSET_STATUS_READY = "numberReady"
# The excerpt's sentences, in the order they are written. The counts come
# before the taints because the report cuts a long excerpt at its end, and the
# counts must survive a long list of taints.
NETWORK_DAEMONSET_EXCERPT_LEAD = "{kind} (checked here because of: {marks}) cannot be placed on "
NETWORK_DAEMONSET_EXCERPT_NODES = "{uncovered} of the cluster's {total} nodes"
NETWORK_DAEMONSET_EXCERPT_READY = (
    " It reports {ready} of {desired} pods ready, which counts only the nodes it can be placed on."
)
NETWORK_DAEMONSET_EXCERPT_TAINTS = " It has no toleration for {taints}."
NETWORK_DAEMONSET_TAINT_WHERE = "{taint} ({where}, {count})"
NETWORK_DAEMONSET_POOL_NOUN = "node pool"
NETWORK_DAEMONSET_MORE_POOLS = " and {more} more"
NETWORK_DAEMONSET_NODE_COUNT = "{total} node{plural}"
NETWORK_DAEMONSET_SENTENCE_END = "."
PLURAL_SUFFIX = "s"
CONTEXT_NODES = "nodes"
CONTEXT_RAW_WORKLOADS = "raw_workloads"
# The most host mounts the excerpt names as the reason a DaemonSet was checked.
NETWORK_DAEMONSET_MAX_MOUNTS_NAMED = 4
NETWORK_DAEMONSET_MORE_MOUNTS = "{more} more plug-in mount{plural}"
NETWORK_DAEMONSET_MARK_HOST_NETWORK = "hostNetwork: true with {capabilities}"
# The Linux capabilities that let a container change the node's packet rules
# and interfaces. Host networking alone is how many log, metrics and security
# agents reach the node's ports, so it marks a node-networking agent only
# together with one of these: GKE's documented ip-masq-agent manifest adds
# both ("add: [\"NET_ADMIN\", \"NET_RAW\"]",
# docs.cloud.google.com/kubernetes-engine/docs/how-to/ip-masquerade-agent).
# `privileged: true` is not read as one: it is how security agents run too.
NETWORK_CAPABILITIES = ("NET_ADMIN", "NET_RAW")
NETWORK_DAEMONSET_CAPABILITY_JOIN = ", "
NETWORK_DAEMONSET_MARK_CNI_MOUNT = "mounts {path} from the node"
# How the excerpt names the nodes that carry no node pool label.
NETWORK_DAEMONSET_UNLABELLED_NODES = "nodes with no node pool label"
# The most node pools the excerpt names for one taint before it counts the
# rest: node auto-provisioning can create dozens. Every taint is written,
# because the fix is one toleration per taint; the report's own limit on an
# excerpt's length is the only thing that cuts them.
NETWORK_DAEMONSET_MAX_POOLS_NAMED = 10
NETWORK_DAEMONSET_LIST_JOIN = "; "
NETWORK_DAEMONSET_POOL_JOIN = ", "
NETWORK_DAEMONSET_WHERE_JOIN = " and "
IMPACT_NETWORK_DAEMONSET_MISSING_TOLERATION = (
    "This DaemonSet cannot be placed on the nodes of one or more node pools, so "
    "those nodes come up without whatever it sets up on a node. Nothing reports "
    "it: Kubernetes leaves those nodes out of the number of pods the DaemonSet "
    "expects (DESIRED), so its ready count can be complete while they have none."
)

# The manifest contract's outcomes, and the target names a sweep of more than
# one project needs (§2 of `docs/designs/fleet-audit-collector-manifest.md`).
# A cluster is `<project>/<location>/<name>`; a project whose `clusters list`
# failed is `project/<id>`.
OUTCOME_COLLECTED = "collected"
OUTCOME_GATE_FAILED = "gate-failed"
OUTCOME_UNREACHABLE = "unreachable"
PROJECT_TARGET_PREFIX = "project/"
QUALIFIED_TARGET_SEPARATOR = "/"
# The target standing for the projects a failed `gcloud projects list` never
# named. Uppercase because a GCP project id cannot be, so no real project can
# collide with it.
UNENUMERATED_PROJECTS_TARGET = PROJECT_TARGET_PREFIX + "UNENUMERATED_PROJECTS"
# Where the image and the shell sandbox ship the platform scripts the collectors
# share (deploy/docker/Dockerfile and deploy/sandbox/Dockerfile copy them to
# /opt/defaults/scripts), then the checkout's own `scripts/` for a run from the
# repository, which a copy run from three or fewer directories below `/` does
# not have. One list: `_import_platform_script` walks the same one lazily for
# the broker path.
PLATFORM_SCRIPT_DIRS = ("/opt/defaults/scripts", "/opt/data/scripts")
PLATFORM_SCRIPT_DIR_DEPTH = 3

# §3.25 `hpa-aggressive-scaledown`: autoscaling/v2 `behavior.scaleDown`
# defaults and thresholds. Kubernetes defaults `stabilizationWindowSeconds` to
# 300, `selectPolicy` to `Max`, and `policies` to 100% per 15 seconds; only an
# explicit stabilization window below 60 seconds exposes the workload to immediate
# post-burst contraction. A `Percent` policy at or above 50 removes at least
# half the running replicas in one period.
HPA_AGGRESSIVE_SCALEDOWN_SLUG = "hpa-aggressive-scaledown"
CHECK_KIND_CLUSTER = "cluster"
CHECK_KIND_WORKLOAD = "workload"
SEVERITY_CRITICAL = "critical"
SEVERITY_MAJOR = "major"
SEVERITY_MINOR = "minor"
# S2, the label GKE stamps on the add-ons it manages; shared by HPA, Service
# and compliance checks whose objects do not pass through `normalize_workloads`.
_ADDON_MANAGER_MODE_LABEL = "addonmanager.kubernetes.io/mode"
DEFAULT_HPA_SCALEDOWN_STABILIZATION_SECONDS = 300
HPA_AGGRESSIVE_SCALEDOWN_MAX_STABILIZATION_SECONDS = 60
DEFAULT_HPA_SCALEDOWN_SELECT_POLICY = "Max"
HPA_SELECT_POLICY_DISABLED = "Disabled"
HPA_SELECT_POLICY_MIN = "Min"
HPA_POLICY_TYPE_PERCENT = "Percent"
DEFAULT_HPA_SCALEDOWN_PERCENT_VALUE = 100
DEFAULT_HPA_SCALEDOWN_PERIOD_SECONDS = 15
HPA_AGGRESSIVE_SCALEDOWN_PERCENT_FLOOR = 50
HPA_HIT_COMMA_JOIN = ", "
IMPACT_HPA_AGGRESSIVE_SCALEDOWN = (
    "When traffic subsides after a burst, the autoscaler removes a large share "
    "of running pods in a single period with little or no stabilization window "
    "while the containers receive SIGTERM immediately with no preStop wait, "
    "dropping connections in flight and flapping capacity on brief load dips."
)

# §3.30 (`missing-ephemeral-storage-limit`): workloads whose containers omit
# `resources.limits["ephemeral-storage"]` (with no namespace LimitRange
# default), leaving container logs, writable layers, and disk-backed emptyDir
# volumes uncapped until the node hits DiskPressure and evicts pods.
MISSING_EPHEMERAL_STORAGE_LIMIT_SLUG = "missing-ephemeral-storage-limit"
EPHEMERAL_STORAGE_RESOURCE = "ephemeral-storage"
LIMITRANGE_DEFAULT_LIMIT_FIELD = "default"
LIMITRANGE_DEFAULT_REQUEST_FIELD = "defaultRequest"
RESOURCES_REQUESTS_FIELD = "requests"
RESOURCES_LIMITS_FIELD = "limits"
NODE_CONDITION_DISK_PRESSURE = "DiskPressure"
NODE_CONDITION_TRUE = "True"
DISK_PRESSURE_TAINT_KEY = "node.kubernetes.io/disk-pressure"
TAINT_EFFECT_NO_SCHEDULE = "NoSchedule"
TAINT_OPERATOR_EQUAL = "Equal"
TAINT_OPERATOR_EXISTS = "Exists"
GVISOR_RUNTIME_CLASS = "gvisor"
GVISOR_SANDBOX_TAINT_KEY = "sandbox.gke.io/runtime"
ARCH_LABEL_KEYS = ("kubernetes.io/arch", "beta.kubernetes.io/arch")
ARCH_PRIMARY_LABEL_KEY = "kubernetes.io/arch"
ARCH_ARM64_VALUE = "arm64"
NODE_AFFINITY_VALUE_OPS = (NODE_SELECTOR_OP_IN, TAINT_OPERATOR_EQUAL)
DEFAULT_COMPUTE_CLASS_NAME = "default"
DEFAULT_COMPUTE_CLASS_ANNOTATION = "computeclass.cloud.google.com/is-default-class"
DEFAULT_COMPUTE_CLASS_ANNOTATION_TRUE = "true"
CONTEXT_DISK_PRESSURE_NODES = "disk_pressure_nodes"
EMPTY_DIR_VOLUME_KEY = "emptyDir"
EMPTY_DIR_MEDIUM_KEY = "medium"
EMPTY_DIR_SIZE_LIMIT_KEY = "sizeLimit"
EPHEMERAL_DISK_PRESSURE_MAX_NODES_NAMED = 5
EPHEMERAL_EXCERPT_PART_JOIN = "; "
EPHEMERAL_NAME_JOIN = ", "
EPHEMERAL_MISSING_BOTH_EXCERPT = "containers missing ephemeral-storage request and limit: {names}"
EPHEMERAL_MISSING_LIMIT_ONLY_EXCERPT = "containers missing ephemeral-storage limit (request declared): {names}"
EPHEMERAL_MISSING_LIMIT_ONLY_TAIL = "missing limit only (request declared): {names}"
EPHEMERAL_LIMITRANGE_DEFAULT_REQUEST_EXCERPT = "namespace LimitRange sets defaultRequest for ephemeral-storage"
EPHEMERAL_EMPTYDIR_EXCERPT = "unbounded disk-backed emptyDir volume(s): {names}"
EPHEMERAL_DISK_PRESSURE_EXCERPT = "eligible node(s) under DiskPressure: {names}"
EPHEMERAL_DISK_PRESSURE_MORE_NODES = " (+{more} more)"
_IMPACT_EPHEMERAL_STORAGE_UNBOUNDED = (
    "Nothing caps container ephemeral storage here, so container logs, writable "
    "layer writes, or disk-backed emptyDir volumes can grow until the node hits "
    "DiskPressure and the kubelet evicts pods on that node — this workload's or "
    "a neighbour's."
)
_IMPACT_EPHEMERAL_STORAGE_DISK_PRESSURE = (
    "Nothing caps container ephemeral storage here and one or more eligible nodes "
    "already report DiskPressure, so unbounded container logs, writable layer "
    "writes, or disk-backed emptyDir volumes can trigger or worsen cascading pod "
    "evictions across workloads on those nodes."
)
EPHEMERAL_STORAGE_AUTOPILOT_NA_REASON = (
    "Autopilot admission injects a default ephemeral-storage request and limit onto "
    "every container, so workloads cannot run with unbounded ephemeral storage on Autopilot clusters."
)

# §2.18 and §2.20 admission-webhook constants, plus §2.20's PEM / X.509 DER
# `Validity` (`notAfter`) constants (RFC 5280 §4.1, §4.1.2.5) and 30-day window.
WEBHOOK_BACKEND_UNREACHABLE_SLUG = "webhook-backend-unreachable"
WEBHOOK_CA_BUNDLE_EXPIRED_SLUG = "webhook-ca-bundle-expired"
WEBHOOK_CA_EXPIRY_WARNING_DAYS = 30
WEBHOOK_SEVERITY_CA_IGNORE_EXPIRING = "minor"
PEM_CERT_BEGIN_MARKER = "-----BEGIN CERTIFICATE-----"
PEM_CERT_END_MARKER = "-----END CERTIFICATE-----"
DER_TAG_INTEGER = 0x02
DER_TAG_UTC_TIME = 0x17
DER_TAG_GENERALIZED_TIME = 0x18
DER_TAG_SEQUENCE = 0x30
DER_TAG_EXPLICIT_VERSION = 0xA0
DER_HIGH_TAG_NUMBER_MASK = 0x1F
DER_LONG_LENGTH_FLAG = 0x80
DER_LONG_LENGTH_MASK = 0x7F
DER_MAX_LENGTH_OCTETS = 4
BIG_ENDIAN = "big"
ASCII_ENCODING = "ascii"
LATIN1_ENCODING = "latin-1"
# RFC 5280 §4.1.2.5.1: two-digit UTCTime years >= 50 map to 1900..1999,
# years < 50 map to 2000..2049.
ASN1_UTC_PIVOT_YEAR = 50
ASN1_UTC_CENTURY_1900 = 1900
ASN1_UTC_CENTURY_2000 = 2000
ASN1_UTC_Z = "Z"
ASN1_MINUS_SIGN = "-"
ASN1_OFFSET_HOURS_END = 3
MINUTES_PER_HOUR = 60
HOURS_PER_DAY = 24
SECONDS_PER_DAY = 86400
MICROSECOND_DIGITS = 6
ASN1_UTC_TIME_RE = re.compile(
    r"^(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?(Z|[+-]\d{4})\Z"
)
ASN1_GENERALIZED_TIME_RE = re.compile(
    r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(?:(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{4})\Z"
)
WEBHOOK_CA_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_IMPACT_WEBHOOK_CA_FAIL_EXPIRED = (
    "This admission webhook fails closed and every certificate in its CA bundle has expired, "
    "so the API server cannot verify the webhook's TLS certificate and refuses every request "
    "its rules match until the bundle is rotated."
)
_IMPACT_WEBHOOK_CA_FAIL_EXPIRING = (
    "This admission webhook fails closed and every certificate in its CA bundle expires "
    "within 30 days; once notAfter passes, the API server will fail TLS verification to the "
    "webhook and refuse every request its rules match until the bundle is rotated."
)
_IMPACT_WEBHOOK_CA_IGNORE_EXPIRED = (
    "Every certificate in this admission webhook's CA bundle has expired and its "
    "failurePolicy is Ignore, so the API server fails TLS verification on every call and "
    "skips the webhook in silence without enforcing or mutating matching requests."
)
_IMPACT_WEBHOOK_CA_IGNORE_EXPIRING = (
    "Every certificate in this admission webhook's CA bundle expires within 30 days and its "
    "failurePolicy is Ignore; once notAfter passes, the API server will fail TLS verification "
    "on every call and skip the webhook in silence."
)

COMPLIANCE_AUDIT_ID = "compliance-audit"
# §2.21 `wi-gsa-iam-binding-unverifiable` (arm A): on a cluster with Workload
# Identity enabled, a ServiceAccount whose `iam.gke.io/gcp-service-account`
# annotation names a Google service account in a project this install cannot
# read (`gcloud projects describe <project>` is explicitly refused).
# Informational (`minor`), never "missing" or "broken": the IAM binding may be
# in place in a project outside this install's read scope, and central-IAM
# installs may declare intentional accounts under §3a. Arm B (a readable
# account whose IAM policy lacks `roles/iam.workloadIdentityUser`) reserves
# `wi-gsa-iam-binding-missing` and waits on the
# `iam service-accounts get-iam-policy` allowlist entry (`#5027`).
WI_GSA_BINDING_UNVERIFIABLE_SLUG = "wi-gsa-iam-binding-unverifiable"
WI_GSA_ANNOTATION = "iam.gke.io/gcp-service-account"
WI_IAM_ROLE = "roles/iam.workloadIdentityUser"
WI_GSA_BINDING_SEVERITY = "minor"
WI_PROJECT_DESCRIBE_FORMAT_FLAG = "--format"
WI_PROJECT_DESCRIBE_FORMAT = "value(projectNumber)"
WI_SERVICEACCOUNT_KIND = "ServiceAccount"
WI_COMMAND_JOIN = "; "
# GCP project IDs are 6-30 characters; 128 admits intentionally overlong invalid
# project IDs (such as the 41-character certification fixture) while bounding
# malformed annotations so a single label cannot blow `MAX_COMMAND_CHARS`.
WI_MAX_PROJECT_ID_CHARS = 128
# Below `audit_report.MAX_COMMAND_CHARS` (2000), which `finish` enforces on
# every `checks_run` command copied from `commands[]`.
WI_MAX_COMMAND_CHARS = 1900
WI_CACHE_KWARG = "wi_project_cache"
WI_PROJECT_RUNS_KEY = "wi_gsa_project_runs"
WI_SA_COMMAND_KEY = "wi_sa_command"
WI_PROJECT_READABLE = "readable"
WI_PROJECT_REFUSED = "refused"
WI_PROJECT_UNREAD = "unread"
WI_GSA_IAM_DOMAIN_RE = re.compile(
    r"^[^@\s]+@([a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?)\.iam\.gserviceaccount\.com$",
    re.IGNORECASE,
)
WI_GSA_COMPUTE_DEFAULT_RE = re.compile(
    r"^([0-9]{1,30})-compute@developer\.gserviceaccount\.com$",
    re.IGNORECASE,
)
WI_GSA_APPSPOT_DEFAULT_RE = re.compile(
    r"^([a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?)@appspot\.gserviceaccount\.com$",
    re.IGNORECASE,
)
WI_GOOGLE_MANAGED_PROJECT_PREFIX = "gcp-sa-"
WI_GOOGLE_MANAGED_PROJECTS = frozenset({"container-engine-robot"})
# Failures that mean `gcloud projects describe` never established whether the
# install's IAM identity may read the target project: credential-broker
# throttling or transport errors, caller quota-project or OAuth-scope errors,
# auth refresh failures, gRPC/HTTP 429 or 5xx, or gcloud crashes (same classes
# as `scripts/verify_ci_pool_project.py` and `scripts/installer/installer_common.sh`).
WI_PROJECT_UNREAD_PATTERNS = (
    re.compile(r"\bcredential proxy\b|CREDENTIAL_PROXY_", re.IGNORECASE),
    re.compile(
        r"USER_PROJECT_DENIED|quota project|serviceusage\.services\.use"
        r"|ACCESS_TOKEN_SCOPE_INSUFFICIENT|insufficient authentication scopes",
        re.IGNORECASE,
    ),
    re.compile(
        r"invalid_grant|problem refreshing your current auth|reauthentication (?:required|failed)"
        r"|\bUNAUTHENTICATED\b|invalid authentication credentials",
        re.IGNORECASE,
    ),
    re.compile(
        r"RESOURCE_EXHAUSTED|DEADLINE_EXCEEDED|\bUNAVAILABLE\b|\bINTERNAL\b"
        r"|\bABORTED\b|\bUNKNOWN\b|\bCANCELLED\b|database is locked"
    ),
    re.compile(
        r"(?:HTTPError|HTTP Error|HTTP|code|status)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()"
        r"(?:401|408|429|500|502|503|504)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bgcloud crashed\b|Temporary failure in name resolution|Name or service not known"
        r"|Connection reset by peer|Unable to find the server at|dial tcp|TLS handshake timeout"
        r"|unexpected EOF|server closed idle connection|timed out",
        re.IGNORECASE,
    ),
)
# Explicit target-project refusals from Cloud Resource Manager (`gcloud projects
# describe`): caller lacks `resourcemanager.projects.get` (or project does not
# exist — gcloud prints both together), 404/NOT_FOUND, or 400 Bad Request /
# INVALID_ARGUMENT on an invalid project ID.
WI_PROJECT_REFUSAL_PATTERNS = (
    re.compile(
        r"permission[ _]denied|does not have permission|not authorized to access project"
        r"|denied on resource|403 forbidden"
        r"|(?:httperror|http Error|http|code|status)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()403\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bnot[ _]found\b|may not exist"
        r"|(?:httperror|http Error|http|code|status)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()404\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\binvalid[ _]argument\b|\bbad request\b|invalid project(?:\s+id)?|project id must|invalid value"
        r"|(?:httperror|http Error|http|code|status)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()400\b",
        re.IGNORECASE,
    ),
)
_IMPACT_WI_GSA_BINDING_MISSING = (
    "This ServiceAccount's iam.gke.io/gcp-service-account annotation names a Google "
    "service account in a project this install cannot read, so this audit cannot "
    "vouch that the account's IAM policy grants roles/iam.workloadIdentityUser to "
    "this namespace and ServiceAccount; the binding may exist in a project outside "
    "this install's read scope."
)

# §3.29 `apiserver-configmap-lease-write-storm`: a container or restartable
# initContainer (native sidecar) passing a negative client QPS (`--kube-api-qps`
# or `--qps` strictly below zero). In client-go (`rest.Config.QPS`), a zero QPS
# uses `DefaultQPS: 5` while a negative value disables client-side rate limiting.
APISERVER_CONFIGMAP_LEASE_WRITE_STORM_SLUG = "apiserver-configmap-lease-write-storm"
CLIENT_QPS_FLAGS: tuple[str, ...] = ("--kube-api-qps", "--qps")
CLIENT_QPS_FLAG_EQ_PREFIXES: tuple[str, ...] = ("--kube-api-qps=", "--qps=")
CLIENT_QPS_CONTAINER_DEFAULT_NAME = "container"
CLIENT_QPS_LIST_JOINER = ", "
CLIENT_QPS_CONTAINER_JOINER = "; "
CLIENT_QPS_EXCERPT_TEMPLATE = (
    "{containers} sets a negative client QPS (flag heuristic; in client-go a "
    "negative QPS disables client-side Kubernetes API rate limiting)"
)
_IMPACT_APISERVER_CONFIGMAP_LEASE_WRITE_STORM = (
    "Client-side Kubernetes API rate limiting is disabled on this container "
    "(a negative QPS in client-go turns the client limiter off), so a reconciliation "
    "or Lease/ConfigMap write loop can send unthrottled requests to kube-apiserver "
    "and contend with peer controllers sharing its API Priority and Fairness "
    "priority level (such as workload-low), causing elevated request latency or "
    "HTTP 429 Too Many Requests responses."
)

# §3.32 (`observability-agent-oom-or-crashloop`) and §3.33
# (`fluentbit-cpu-throttling-backpressure`): live health and CPU-limit
# saturation of in-cluster observability collectors (FluentBit, Managed
# Prometheus, kube-state-metrics, gke-metrics-agent, DCGM exporter) across an
# explicit S1 allowlist of system namespaces plus user-deployed collectors.
OBSERVABILITY_AGENT_OOM_SLUG = "observability-agent-oom-or-crashloop"
FLUENTBIT_CPU_THROTTLING_SLUG = "fluentbit-cpu-throttling-backpressure"
POD_METRICS_KIND = "pods.metrics.k8s.io"
OBSERVABILITY_PODS_MAX_PAGES = 10
DAEMONSET_STATUS_CURRENT = "currentNumberScheduled"
OBSERVABILITY_LABEL_SELECTOR_KEY = "labelSelector"
OBSERVABILITY_SELECTOR_ASSIGN = "="
OBSERVABILITY_SELECTOR_JOIN = ","
OBSERVABILITY_SELECTOR_SAFE_RE = re.compile(r"^[A-Za-z0-9_.,=:/+-]+$")
OBSERVABILITY_OOM_REASON = "OOMKilled"
OBSERVABILITY_CRASHLOOP_REASON = "CrashLoopBackOff"
OBSERVABILITY_OOM_EXIT_CODE = 137
OBSERVABILITY_HIGH_RESTART_THRESHOLD = 5
OBSERVABILITY_TERMINAL_POD_PHASES = frozenset({"Succeeded", "Failed"})
OBSERVABILITY_RUNNING_POD_PHASE = "Running"
OBSERVABILITY_PENDING_POD_PHASE = "Pending"
OBSERVABILITY_POD_SCHEDULED_CONDITION = "PodScheduled"
OBSERVABILITY_CONDITION_FALSE = "False"
OBSERVABILITY_UNSCHEDULABLE_REASON = "Unschedulable"
OBSERVABILITY_CPU_THROTTLE_RATIO = Decimal("0.80")
OBSERVABILITY_CPU_THROTTLE_MAJOR_RATIO = Decimal("0.90")
OBSERVABILITY_CPU_THROTTLE_MAJOR_POD_COUNT = 2
OBSERVABILITY_MILLICORES_PER_CORE = Decimal("1000")
OBSERVABILITY_PERCENT_SCALE = Decimal("100")
OBSERVABILITY_ZERO_DECIMAL = Decimal("0")
OBSERVABILITY_ONE_DECIMAL = Decimal("1")
OBSERVABILITY_CPU_QUANTITY_RE = re.compile(
    r"^((?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)(n|u|m|)$"
)
OBSERVABILITY_CPU_UNIT_SCALE: dict[str, Decimal] = {
    "n": Decimal("1e-9"),
    "u": Decimal("1e-6"),
    "m": Decimal("1e-3"),
    "": Decimal("1"),
}
OBSERVABILITY_PREFIX_SEPARATORS = ("-", "_", ".")
OBSERVABILITY_NAME_LABELS = ("app.kubernetes.io/name", "k8s-app", "app")
OBSERVABILITY_DCGM_PREFIXES = (
    "dcgm-exporter",
    "nvidia-dcgm-exporter",
    "gke-dcgm-exporter",
)
# Namespaces and operator markers whose observability workloads are managed by
# GKE (even when created by an in-cluster operator such as `gmp-operator`
# rather than `addonmanager.kubernetes.io/mode`).
OBSERVABILITY_GKE_MANAGED_NAMESPACES: frozenset[str] = frozenset(
    {
        "gke-gmp-system",
        "gke-managed-metrics-server",
        "gke-managed-cim",
        "gke-system",
    }
)
OBSERVABILITY_GKE_MANAGED_BY_VALUES: frozenset[str] = frozenset({"gmp-operator"})
OBSERVABILITY_PODS_ITEM_NOUN = "pods"
OBSERVABILITY_METRICS_ITEM_NOUN = "PodMetrics entries"
OBSERVABILITY_QUERY_TOO_MANY = "exceed the {limit} {items} this check reads per collector query"
OBSERVABILITY_QUERY_NOT_A_LIST = "came back as something other than a list of {items}"
# Explicit allowlisted exception to S1 (and S2 for GKE-managed collectors) for
# named system observability collectors only. Matching is anchored on workload
# name / standard app labels so unrelated system workloads carrying metrics
# sidecars (such as `anetd` or `kube-dns`) are never matched.
OBSERVABILITY_SYSTEM_COLLECTOR_PREFIXES: dict[str, tuple[str, ...]] = {
    "kube-system": (
        "fluentbit-gke",
        "fluent-bit",
        "fluentbit",
        "gke-metrics-agent",
        "kube-state-metrics",
        "dcgm-exporter",
        "nvidia-dcgm-exporter",
        "gke-dcgm-exporter",
        "event-exporter-gke",
        "metrics-server",
    ),
    "gmp-system": (
        "collector",
        "kube-state-metrics",
        "rule-evaluator",
        "gmp-operator",
        "alertmanager",
        "dcgm-exporter",
        "nvidia-dcgm-exporter",
        "gke-dcgm-exporter",
    ),
    "gke-gmp-system": (
        "collector",
        "kube-state-metrics",
        "rule-evaluator",
        "gmp-operator",
        "alertmanager",
        "dcgm-exporter",
        "nvidia-dcgm-exporter",
        "gke-dcgm-exporter",
    ),
    "gke-managed-metrics-server": (
        "metrics-server",
        "gke-metrics-agent",
        "kube-state-metrics",
        "collector",
    ),
    "gke-managed-cim": (
        "kube-state-metrics",
        "collector",
        "gke-metrics-agent",
        "dcgm-exporter",
        "nvidia-dcgm-exporter",
        "gke-dcgm-exporter",
    ),
    "gke-system": (
        "dcgm-exporter",
        "nvidia-dcgm-exporter",
        "gke-dcgm-exporter",
        "collector",
        "fluentbit-gke",
        "gke-metrics-agent",
    ),
}
# User-namespace observability collector prefixes (outside S1-S5). Bare
# `collector` is deliberately omitted here so application workloads such as
# `order-collector` are never misclassified as telemetry collectors.
OBSERVABILITY_USER_COLLECTOR_PREFIXES: tuple[str, ...] = (
    "fluentbit-gke",
    "fluent-bit",
    "fluentbit",
    "fluentd",
    "kube-state-metrics",
    "dcgm-exporter",
    "nvidia-dcgm-exporter",
    "gke-dcgm-exporter",
    "gke-metrics-agent",
    "gmp-collector",
    "prometheus-collector",
    "otel-collector",
    "opentelemetry-collector",
    "metrics-collector",
    "log-collector",
)
OBSERVABILITY_WORKLOADS_KEY = "observability_workloads"
OBSERVABILITY_PODS_KEY = "observability_pods"
OBSERVABILITY_POD_METRICS_KEY = "observability_pod_metrics"
SEVERITY_MINOR = "minor"
OBSERVABILITY_GKE_MANAGED_NOTE = "GKE-managed addon"
OBSERVABILITY_USER_MANAGED_NOTE = "user-managed"
OBSERVABILITY_AUTOPILOT_NOTE = "Autopilot"
OBSERVABILITY_STANDARD_NOTE = "Standard"
OBSERVABILITY_COMMAND_CHAIN_PREFIX = "( export KUBECONFIG={kubeconfig}; {reads} )"
OBSERVABILITY_COMMAND_SINGLE = "KUBECONFIG={kubeconfig} {read}"
OBSERVABILITY_COMMAND_JOIN = "; "
OBSERVABILITY_LIST_JOIN = ", "
OBSERVABILITY_POD_READ_UNEVALUATED = (
    "{prefix} the pods for observability collectors in namespace `{namespace}` {what}, "
    "so collector health could not be established. This check cleared nothing on this cluster."
)
OBSERVABILITY_METRICS_READ_UNEVALUATED = (
    "{prefix} `pods.metrics.k8s.io` for observability collectors in namespace `{namespace}` {what}, "
    "so collector CPU throttling against CPU limits could not be established. "
    "This check cleared nothing on this cluster."
)
OBSERVABILITY_READ_LOG = "{slug}: {what} in namespace {namespace} did not answer (rc={rc}): {stderr}"
_IMPACT_OBSERVABILITY_OOM_CRASHLOOP = (
    "An in-cluster observability collector is OOM-killed, crash-looping, or unable to schedule, "
    "so logs, Prometheus/HPA metrics, or GPU telemetry from affected nodes or objects are silently "
    "dropped before an incident occurs."
)
_IMPACT_FLUENTBIT_CPU_THROTTLING = (
    "An in-cluster observability collector is running at or near its CPU limit, so CFS throttling "
    "queues and drops log entries or metrics behind pods that still report Running with zero restarts."
)

# §3.34 `hostpath-mount-propagation`: a container whose mount of a `hostPath`
# volume carries mount propagation, the shape that can keep mounts on its node.
# `Bidirectional` (allowed only in a privileged container) sends the mounts the
# container makes back to the node, where they stay unless the container
# unmounts them ("any volume mounts created by containers in Pods must be
# destroyed (unmounted) by the containers on termination", Kubernetes Volumes,
# "Mount propagation"); flagged on any path. `HostToContainer` only receives
# the node's mounts, so it matters where the path holds other pods' volumes:
# while the container holds a file or a working directory inside one, the
# kubelet's unmount fails, the deleted pod stays Terminating and its disk stays
# attached (a live test on GKE Standard 1.35.8, one node, recorded in the case
# node-mount-table-leak-exhaustion; an idle container of the shape left
# nothing); flagged when the path is `/var/lib/kubelet/pods`, a directory under
# it, or a parent of it other than `/` (`/var`, `/var/lib`, `/var/lib/kubelet`
# receive the same pod-volume mounts; Velero's node agent mounts the pods
# directory itself). `/` is not flagged: prometheus node-exporter's chart mounts
# it with `HostToContainer` by default to read file system usage, and a finding
# on every cluster that runs it would be noise; the cost is a root mount that
# does hold a file in a pod volume. Both arms are `minor`: the template shows the
# shape, not the behaviour, and the excerpt says so. A CSI node plugin needs
# `Bidirectional` by design (Kubernetes CSI documentation, "Driver Volume
# Mounts"), so a pod that runs the CSI node-driver-registrar is skipped: its
# finding would name a correct driver with nothing for the owner to change.
# `None` (the default) is not flagged: it receives no later mount, it is not
# what the live test held, and a mount of these paths is already a critical
# compliance §2.3 `hostpath-mount` finding.
HOSTPATH_MOUNT_PROPAGATION_SLUG = "hostpath-mount-propagation"
MOUNT_PROPAGATION_KEY = "mountPropagation"
MOUNT_PROPAGATION_BIDIRECTIONAL = "Bidirectional"
MOUNT_PROPAGATION_HOST_TO_CONTAINER = "HostToContainer"
KUBELET_PODS_DIR = "/var/lib/kubelet/pods"
REPEATED_SEPARATORS = re.compile(r"/{2,}")
CSI_NODE_DRIVER_REGISTRAR_IMAGE = "csi-node-driver-registrar"
MOUNT_PROPAGATION_CONTAINER_DEFAULT_NAME = "container"
MOUNT_PROPAGATION_HIT_TEMPLATE = "{container}: {path} {mode}"
MOUNT_PROPAGATION_HIT_JOIN = "; "
MOUNT_PROPAGATION_EXCERPT_TEMPLATE = (
    "{hits} (the shape that can keep mounts on its node, read from the pod "
    "template; not a measured leak)"
)
_IMPACT_HOSTPATH_MOUNT_PROPAGATION_BIDIRECTIONAL = (
    "A mount this container makes under the host path propagates to the node "
    "and stays there unless the container unmounts it; mounts left at each "
    "restart accumulate in the node's mount table, and a full table makes new "
    "volume mounts on that node fail with FailedMount."
)
_IMPACT_HOSTPATH_MOUNT_PROPAGATION_HOST_TO_CONTAINER = (
    "This container receives the volume mounts of the other pods on its node. "
    "While it holds a file or working directory inside one of them, the "
    "kubelet cannot unmount that volume: the deleted pod stays Terminating and "
    "its persistent disk stays attached to the node until the container lets go."
)
# GKE documents that Workload Identity Federation does not apply to pods on the
# host network: their metadata requests go to the Compute Engine metadata server,
# not gke-metadata-server, which attributes identity by pod IP. Published only
# when the cluster has a workload pool; without one every pod already holds the
# node's identity and `workload-identity-off` says so.
_IMPACT_HOST_NETWORK_WORKLOAD_IDENTITY = (
    "On this Workload Identity cluster it also steps outside the per-pod "
    "identity boundary: a host-networked pod's metadata requests reach the "
    "Compute Engine metadata server rather than gke-metadata-server, so it "
    "receives the node service account's credentials, as far as that account's "
    "roles and the node's access scopes allow, not its own ServiceAccount's "
    "Workload Identity binding."
)

# §3.35 `pid-exhaustion`: a container whose own command starts other processes
# (a shell script that puts a job in the background with `&`, or a process
# supervisor) on a node pool whose kubelet configuration sets no pod PID limit
# (`config.kubeletConfig.podPidsLimit` unset, GKE's default). Every process
# takes one of the node's process IDs; with no pod limit, a container that
# leaks child processes is held back only by its node. Live tests recorded in
# the case node-pid-pressure-fork-exhaustion took a node with no pod PID limit
# to PIDPressure with leaking pods, with evictions of unrelated pods, and a pod
# PID limit on the pool held each leak inside its pod. `minor`: the template
# shows a container that can start processes, not a leak, and the excerpt says
# so. An image's own entrypoint is read only for the supervisor images the
# predicate below lists: a container that forks from any other entrypoint the
# template does not override is not named. Autopilot is not applicable, as for
# §3.31: the cluster owner manages no node pool there.
PID_EXHAUSTION_SLUG = "pid-exhaustion"
PID_POOLS_KEY = "pid_node_pools"
POD_PIDS_LIMIT_FIELD = "podPidsLimit"
KUBELET_CONFIG_FIELD = "kubeletConfig"
MACHINE_TYPE_FIELD = "machineType"
MACHINE_TYPE_UNKNOWN = "machine type not listed"
# The forking shapes come from the readiness rule for the upgrade catalogue's entry 15
# (fleet-upgrade-verification `readiness_rules/group_oom_kill.py`, `multi_process_shape`): a
# supervisor program, a shell `-c` script with a background job read with the shell's grammar,
# or an image whose entrypoint is a supervisor. One predicate for both checks, so the fleet's
# readiness rule and this check name the same containers. A script it cannot read is not named.
GROUP_OOM_KILL_MODULE = "readiness_rules.group_oom_kill"
PID_SHAPE_IMPORT_FAILED_REASON = (
    "{prefix} the forking-container predicate (`{module}`) could not be imported ({error}). "
    "This check cleared nothing on this cluster."
)
# Node labels GKE sets from fields of the pool listing, so a selector on them is decided by the
# listing: `kubernetes.io/os` and the OS distribution (`cos`, `ubuntu`) from `config.imageType`,
# `kubernetes.io/arch` from the machine family, the instance type and machine family from
# `config.machineType`, Spot and preemptible from `config.spot` and `config.preemptible`, the
# accelerator from `config.accelerators`, the GKE metadata server from
# `config.workloadMetadataConfig.mode`, and the zone from the pool's `locations`. A selector key neither these nor any pool's
# `config.labels` decide (a compute class, a label set by a DaemonSet) leaves the workload's
# pools unknown, and the check names nothing for that workload.
OS_LABEL_KEYS = ("kubernetes.io/os", "beta.kubernetes.io/os")
INSTANCE_TYPE_LABEL_KEYS = ("node.kubernetes.io/instance-type", "beta.kubernetes.io/instance-type")
ZONE_LABEL_KEYS = ("topology.kubernetes.io/zone", "failure-domain.beta.kubernetes.io/zone")
MACHINE_FAMILY_LABEL = "cloud.google.com/machine-family"
SPOT_LABEL = "cloud.google.com/gke-spot"
PREEMPTIBLE_LABEL = "cloud.google.com/gke-preemptible"
ACCELERATOR_LABEL = "cloud.google.com/gke-accelerator"
IMAGE_TYPE_FIELD = "imageType"
POOL_LOCATIONS_FIELD = "locations"
WINDOWS_IMAGE_PREFIX = "WINDOWS"
OS_WINDOWS = "windows"
OS_LINUX = "linux"
ARCH_AMD64_VALUE = "amd64"
# Arm machine families (Ampere Altra, Axion, NVIDIA Grace); any other family is amd64.
ARM_MACHINE_FAMILIES = frozenset({"t2a", "c4a", "n4a", "a4x"})
# Compute Engine names N1 custom and shared-core types with no family prefix
# (`custom-4-8192`, `f1-micro`, `g1-small`), as `fleet_stockout._pool_family` reads them.
PID_N1_TYPE_PREFIXES = frozenset({"custom", "f1", "g1"})
PID_N1_FAMILY = "n1"
# A GKE Sandbox pool: `config.sandboxConfig.type` GVISOR gives its nodes the label the gvisor
# RuntimeClass selects on (`sandbox.gke.io/runtime: gvisor`).
SANDBOX_CONFIG_FIELD = "sandboxConfig"
SANDBOX_TYPE_FIELD = "type"
SANDBOX_TYPE_GVISOR = "GVISOR"
OS_DISTRIBUTION_LABEL = "cloud.google.com/gke-os-distribution"
# `config.imageType` prefix -> the OS distribution label GKE sets.
OS_DISTRIBUTION_BY_IMAGE_PREFIX = (("COS", "cos"), ("UBUNTU", "ubuntu"))
METADATA_SERVER_LABEL = "iam.gke.io/gke-metadata-server-enabled"
WORKLOAD_METADATA_FIELD = "workloadMetadataConfig"
WORKLOAD_METADATA_MODE_FIELD = "mode"
WORKLOAD_METADATA_GKE_MODE = "GKE_METADATA"
SPOT_FIELD = "spot"
PREEMPTIBLE_FIELD = "preemptible"
ACCELERATORS_FIELD = "accelerators"
ACCELERATOR_TYPE_FIELD = "acceleratorType"
NODE_AFFINITY_FIELD = "nodeAffinity"
REQUIRED_NODE_AFFINITY_FIELD = "requiredDuringSchedulingIgnoredDuringExecution"
NODE_SELECTOR_TERMS_FIELD = "nodeSelectorTerms"
MATCH_EXPRESSIONS_FIELD = "matchExpressions"
MATCH_FIELDS_FIELD = "matchFields"
# Required-affinity parts `_pool_satisfies_scheduling_selectors` does not read: a `matchFields`
# term and a `Gt`/`Lt` expression. Each stands for a key no listing decides, so the workload's
# pools are unknown and the check names nothing.
UNREAD_AFFINITY_OPERATORS = frozenset({"Gt", "Lt"})
UNREAD_AFFINITY_KEY_TEMPLATE = "{part}:{key}"
# The keys `_pool_listed_label_sets` decides for every pool, present or absent.
LISTING_DECIDED_LABEL_KEYS = frozenset(
    {NODE_POOL_LABEL, MACHINE_FAMILY_LABEL, SPOT_LABEL, PREEMPTIBLE_LABEL, ACCELERATOR_LABEL,
     OS_DISTRIBUTION_LABEL, METADATA_SERVER_LABEL, GVISOR_SANDBOX_TAINT_KEY,
     *OS_LABEL_KEYS, *ARCH_LABEL_KEYS, *INSTANCE_TYPE_LABEL_KEYS, *ZONE_LABEL_KEYS}
)
MACHINE_FAMILY_SEPARATOR = "-"
LABEL_TRUE = "true"
PID_POOL_TEMPLATE = "{name} ({machine})"
PID_POOL_JOIN = ", "
PID_HIT_JOIN = "; "
PID_COMMAND_JOIN = "; "
PID_CONTAINER_HIT_TEMPLATE = "{container}: {how}"
PID_EXHAUSTION_EXCERPT_TEMPLATE = (
    "{hits}, on node pool {pools} with no pod PID limit: a process leak here "
    "could exhaust the node's process IDs (read from the pod template and the "
    "pool's kubelet configuration; not a measured leak)"
)
PID_EXHAUSTION_AUTOPILOT_NA_REASON = (
    "Autopilot clusters do not expose user-managed node pools, so there is no "
    "pool pod PID limit for the cluster owner to set."
)
PID_EXHAUSTION_POOLS_UNREAD_REASON = "{prefix} {error}. This check cleared nothing on this cluster."
_IMPACT_PID_EXHAUSTION = (
    "Each process in this container takes one of its node's process IDs, and "
    "the pool sets no pod PID limit to stop one pod from taking them all. A "
    "leak of child processes could use up the node's process IDs: the kubelet "
    "then marks the node PIDPressure, evicts pods (other workloads' included) "
    "and refuses new ones until the leak stops."
)
# §3.36 `heavy-list-caller`: a program that lists a whole resource type across
# the whole cluster again and again, the pattern GKE's scalability guidance
# names ("Use list and watch pattern instead of periodic listing"). The check
# reads the caller from the API server's own request log, a cluster logging
# component (`APISERVER`) that GKE leaves off by default. Of the kept records
# tested, it alone names a caller: the Admin Activity audit log carries no
# list, and the request metrics carry no caller. Data Access audit logs, off
# by default too, were not tested.
# Where the component is off, the check is not applicable instead of reporting
# a clean cluster, and links Cloud Logging's pricing page with no advice to turn
# it on: the owner weighs it (#5413).
HEAVY_LIST_CALLER_SLUG = "heavy-list-caller"
APISERVER_LOGGING_KEY = "apiserver_logging"
POD_CIDR_KEY = "pod_cidr"
CLUSTER_POD_CIDR_FIELD = "clusterIpv4Cidr"
# A node pool given a pod range of its own names it in the listing, beside the
# pool (read on five GKE clusters, Standard and Autopilot, 2026-12-10); its
# pods are outside `clusterIpv4Cidr`.
NODE_POOL_NETWORK_CONFIG_FIELD = "networkConfig"
NODE_POOL_POD_CIDR_FIELD = "podIpv4CidrBlock"
# A node's own address is shared by every `hostNetwork` pod and node component
# on it, so no program behind it can be named.
NODE_INTERNAL_ADDRESS_TYPE = "InternalIP"
LOGGING_CONFIG_FIELD = "loggingConfig"
LOGGING_COMPONENT_CONFIG_FIELD = "componentConfig"
LOGGING_ENABLE_COMPONENTS_FIELD = "enableComponents"
LOGGING_SERVICE_FIELD = "loggingService"
LOGGING_SERVICE_NONE = "none"
APISERVER_LOGGING_COMPONENT = "APISERVER"
LOGGING_COMPONENTS_NONE_TEXT = "none"
LOGGING_COMPONENTS_JOIN = ", "
# Off is the GKE default, so the check is not applicable there rather than not
# evaluated: an unevaluated slug makes every run on a default cluster partial
# (no fix is announced resolved, the ledger never closes, and the unchanged-
# fleet precheck never applies). The reason is published under Not applicable,
# where it still says nothing was cleared. It names the setting, with no
# command line and no verb of a cluster write: the text is copied into reports
# and findings files, where a quoted cluster-update command reads as one to
# run and a bare `update` beside a named read can complete one.
APISERVER_LOGGING_OFF_REASON = (
    "API server request logs are off on this cluster (its logging components: "
    "{components}; `APISERVER` is not among them), and this check reads the "
    "caller behind repeated cluster-wide lists from those logs alone, so it "
    "does not apply here and cleared nothing. The setting is the `API_SERVER` "
    "value of the `--logging` flag of a cluster; Cloud Logging bills it by "
    "volume (cloud.google.com/stackdriver/pricing)."
)
APISERVER_LOGGING_UNKNOWN_REASON = (
    "{prefix} the cluster listing carried no `loggingConfig`, so "
    "whether API server request logs are on was not established. This check "
    "cleared nothing on this cluster."
)
# The request read (step two, where the component is on). GKE writes one line
# per request to the `container.googleapis.com/apiserver` log as the API
# server's httplog, `"HTTP" verb="LIST" URI="/api/v1/pods?limit=500" ...
# userAgent="..." srcIP="10.124.0.17:37052" ... resp=200` in
# `jsonPayload.message` (read on GKE Standard 1.36.4, 2026-12-08). A line holds
# no user name and no response size, so a caller is its source address and
# user agent, and a finding is a count. The filter names no `watch`: the API
# server logs a watch as `verb="WATCH"` (its `metrics.NormalizedVerb`,
# Kubernetes 1.35; in ten minutes of that cluster's log every line with a
# `watch` key was one, and no `LIST` line held the key), and
# `cluster_wide_list_resource` reads the key of any line that does hold it.
HEAVY_LIST_LOG_FILTER_TEMPLATE = (
    'resource.type="k8s_control_plane_component" AND resource.labels.cluster_name="{cluster}" '
    'AND resource.labels.location="{location}" AND resource.labels.component_name="apiserver" '
    'AND jsonPayload.message:"verb=\\"LIST\\"" '
    'AND NOT jsonPayload.message:"/namespaces/"'
)
HEAVY_LIST_WINDOW_MINUTES = 10
HEAVY_LIST_FRESHNESS_ARG = f"{HEAVY_LIST_WINDOW_MINUTES}m"
HEAVY_LIST_LOG_LIMIT = 5000
HEAVY_LIST_LOG_TIMEOUT_S = 120
# A caller is named when it lists one whole type cluster-wide at least this
# often in the window: on average more than once every ten seconds. The
# 2026-11-23 tests on #5413 found harm from ten such listers with no pause and
# little from one every five seconds; the count names the pattern GKE's
# guidance names, not a measured slowdown, and the finding says so.
HEAVY_LIST_MIN_COUNT = 60
# A request the server worked on counts: an answer (2xx) or a server-side
# failure (5xx, such as a timeout on a huge unpaged list, which loaded objects
# first). A refused or missing one (4xx: 401, 403, 404, 429) loaded nothing,
# and an unauthenticated caller must not name itself into a finding.
HTTPLOG_RESP_KEY = "resp"
HTTPLOG_RESP_COUNTED_PREFIXES = ("2", "5")
HEAVY_LIST_SOURCE_POD = "pod"
HEAVY_LIST_SOURCE_OUTSIDE = "outside"
HEAVY_LIST_SOURCE_PROVIDER = "provider"
POD_KIND = "Pod"
POD_PHASE_RUNNING = "Running"
HTTPLOG_PAIR_RE = re.compile(r'([A-Za-z][\w-]*)=(?:"((?:[^"\\]|\\.)*)"|(\S+))')
LOG_ENTRY_PAYLOAD_KEY = "jsonPayload"
LOG_ENTRY_MESSAGE_KEY = "message"
HTTPLOG_VERB_KEY = "verb"
HTTPLOG_URI_KEY = "URI"
HTTPLOG_SOURCE_KEY = "srcIP"
HTTPLOG_AGENT_KEY = "userAgent"
HTTPLOG_VERB_LIST = "LIST"
# A list of a whole type across the cluster: no namespace in the path, and no
# selector, continuation or true watch in the query (a continuation is a later
# page of a list already counted; a first page counts as the list whatever its
# `limit`, bar the count read below). A key whose value is empty, or holds only
# white space and commas, narrows nothing. The API server reads an empty value
# as absent (apimachinery's `labels.Parse` and `fields.ParseSelector`,
# apiserver's `storage.ValidateListOptions`), a label selector of only white
# space as none (its lexer skips space, tab, CR and LF) and a field selector of
# only commas as none (each part is empty), all Kubernetes 1.35; it refuses
# every other value of only white space and commas, and a refused request is
# not counted. A `resourceVersion` or `resourceVersionMatch` chooses how fresh
# the answer is and narrows nothing (in ten minutes of a GKE Standard 1.36.4
# cluster's log on 2026-12-08 the second key was on watches only, which the
# verb already leaves out).
CLUSTER_WIDE_LIST_PATH_RE = re.compile(r"^/(?:api/v1|apis/([^/]+)/[^/]+)/([a-z0-9][a-z0-9.-]*)$")
# A type is named as kubectl names it: its plural alone in the core group and
# `<plural>.<group>` in any other, so types of one plural in two groups are
# counted apart (`services` and Knative's `services.serving.knative.dev`).
RESOURCE_GROUP_SEPARATOR = "."
# The metrics API is not counted. The API server relays its requests to the
# metrics server and loads no object for them, and the API has no watch to
# move to. On a GKE Standard 1.36.4 cluster on 2026-12-10 it was the only one
# of 132 APIService objects that a Service serves (`v1beta1.metrics.k8s.io`,
# by `kube-system/metrics-server`), and its resources carried the verbs get
# and list.
UNCOUNTED_LIST_GROUPS = frozenset({"metrics.k8s.io"})
NARROWING_QUERY_KEYS = frozenset({"labelSelector", "fieldSelector", "continue"})
BLANK_SELECTOR_CHARS = ", \t\r\n"
# A `watch` narrows only when the API server reads it as true. It reads `0`
# and any case of `false` as a plain list, taking a repeated key's first value
# (apimachinery's `Convert_Slice_string_To_bool`, Kubernetes 1.35), and the
# Kubernetes Python client's own example passes `watch=False` with a plain list.
WATCH_QUERY_KEY = "watch"
WATCH_FALSE_VALUES = frozenset({"0", "false"})
# A list that asks for one object is a count read, not a list of the type: the
# reply holds one object and the count of the rest (kube-agents' own event
# watcher reads a fleet's size this way). Not at resource version 0, where the
# API server answers a type it caches from that cache and applies no limit
# (`computeListLimit` in apiserver's cacher, Kubernetes 1.33 and 1.35). By
# default it keeps no cache for events (`DefaultWatchCacheSizes`, Kubernetes
# 1.35), so a one-object list of events is a count read at resource version 0
# too. Both were read on a GKE Standard 1.36.4 cluster on 2026-12-10: a
# one-object list of namespaces at resource version 0 returned every
# namespace, and one of events, in either API group, returned one event and
# the count of the rest. The limit is read as Go's `strconv.ParseInt` reads
# it: a `+` and leading zeros are allowed. A client that walks a type one
# object a page is not counted either: none of its requests loads more than
# one object.
LIMIT_QUERY_KEY = "limit"
COUNT_READ_LIMIT = 1
COUNT_READ_LIMIT_RE = re.compile(rf"\+?0*{COUNT_READ_LIMIT}")
RESOURCE_VERSION_QUERY_KEY = "resourceVersion"
RESOURCE_VERSION_FROM_CACHE = "0"
# The types the API server keeps no cache for by default, as the list path's
# (group, plural); the core group has no group in its path.
UNCACHED_LIST_TYPES = frozenset({(None, "events"), ("events.k8s.io", "events")})
# The query is read as the API server reads it (`req.URL.Query()`, which is
# Go 1.25's `url.ParseQuery`): keys and values percent-decoded with `+` as a
# space, a pair that holds a `;` or a bad escape dropped, and a repeated key's
# first value.
URI_QUERY_START = "?"
QUERY_PAIR_SEPARATOR = "&"
QUERY_VALUE_SEPARATOR = "="
QUERY_REFUSED_SEPARATOR = ";"
QUERY_BAD_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
LOOPBACK_SOURCE_PREFIXES = ("127.", "[::1]", "::1")
# The pod at a caller's address: one page of a raw pod list with a field
# selector, so the reply holds only the pods that have or had that address
# (`make cluster-reads-check` refuses a whole-cluster `kubectl get pods -A`).
FIELD_SELECTOR_QUERY_KEY = "fieldSelector"
HEAVY_LIST_POD_IP_SELECTOR = "status.podIP={ip}"
HEAVY_LIST_POD_JOIN_MAX_PAGES = 1
POD_TEMPLATE_HASH_LABEL = "pod-template-hash"
REPLICASET_KIND = "ReplicaSet"
DEPLOYMENT_KIND = "Deployment"
# S5's owner: a built-in Job's pod, a CronJob's run included, is not named. A
# `Job` of another API group is a CRD wearing the name (as S3 reads it).
HEAVY_LIST_S5_OWNER_KIND = "Job"
BATCH_API_GROUP_PREFIX = "batch/"
CONTEXT_UNEVALUATED_KEY = "unevaluated"
CONTEXT_NOT_APPLICABLE_KEY = "not_applicable"
# The address only: a user agent carries a client version, and an object that
# moves renames the finding. The agent is in the excerpt.
HEAVY_LIST_OUTSIDE_OBJECT = "caller at {ip}"
HEAVY_LIST_EXCERPT_TEMPLATE = (
    "listed {resource} cluster-wide {count} times in {window} minutes from {ip} "
    "(user agent {agent}); periodic listing, read from the API server request log, "
    "not a measured slowdown"
)
HEAVY_LIST_EXCERPT_JOIN = "; "
# A caller's parts (one per address, user agent and type) come most-listed
# first and fill this budget; the rest are counted, not listed, so the report's
# excerpt clip (`audit_report.MAX_EXCERPT_CHARS`, 2000) never cuts off the
# count of the rest or the truncation note. A user agent is the client's own
# text, so it is cut to a length that leaves room for several parts.
HEAVY_LIST_EXCERPT_BUDGET_CHARS = 1700
HEAVY_LIST_AGENT_MAX_CHARS = 120
HEAVY_LIST_MORE_PARTS = "and {count} more listings at the threshold"
# The workload fields a hit carries for `emit` (a cluster check has no workload).
RECONCILER_HIT_KEY = "reconciler"
RELEASE_HIT_KEY = "release"
# A cut-off read is newest first: a caller counted at the threshold in it has
# at least that many in the window, so it is filed, with the note; a read that
# named nobody decides nothing.
HEAVY_LIST_TRUNCATED_NOTE = (
    ". The read reached its limit of {limit} lines, so the counts are a lower bound."
)
HEAVY_LIST_TRUNCATED_CLEAN_REASON = (
    "{prefix} the API server request log read reached its limit of {limit} lines "
    "and named no caller, so the lines read cover only part of the window and a "
    "caller may have been counted short. This check cleared nothing on this cluster."
)
HEAVY_LIST_READ_FAILED_REASON = (
    "{prefix} the API server request log read failed ({error}), so the callers "
    "were not counted. This check cleared nothing on this cluster."
)
HEAVY_LIST_RELAY_TIMEOUT_ERROR = "Cloud Logging relay timed out ({error})"
HEAVY_LIST_READ_EXIT_ERROR = "`gcloud logging read` exited {rc} ({stderr})"
HEAVY_LIST_READ_NOT_JSON_ERROR = "`gcloud logging read` returned non-JSON output"
HEAVY_LIST_READ_NOT_A_LIST_ERROR = "`gcloud logging read` returned output that is not a JSON list"
NO_STDERR_TEXT = "no stderr"
# Without the pod range a pod's address reads as one of GKE's own and is never
# named, so the check would report a clean cluster it did not read.
HEAVY_LIST_NO_POD_RANGE_REASON = (
    "{prefix} the cluster listing carried no readable pod address range "
    "(`clusterIpv4Cidr`), so a pod's requests could not be told from GKE's own. "
    "This check cleared nothing on this cluster."
)
# A caller at the threshold whose pod was not read cannot be named: filing it
# by its address would skip the standard exclusions and rename the finding on
# the next run that reads the pod.
HEAVY_LIST_POD_READ_FAILED_REASON = (
    "{prefix} the pod read for caller address {address} failed or did not fit "
    "one page ({error}), so the program behind that caller was not established. "
    "This check cleared nothing on this cluster."
)
_IMPACT_HEAVY_LIST_CALLER = (
    "Each cluster-wide list makes the API server load, serialize and send every "
    "object of the type at once; repeated without a pause, such lists queue "
    "behind each other and slow or refuse other clients' requests. GKE's "
    "guidance is to list once and then watch."
)


def _platform_script_dirs() -> tuple[str, ...]:
    checkout = Path(__file__).resolve().parents
    beside = (
        (str(checkout[PLATFORM_SCRIPT_DIR_DEPTH] / "scripts"),)
        if len(checkout) > PLATFORM_SCRIPT_DIR_DEPTH
        else ()
    )
    return (*PLATFORM_SCRIPT_DIRS, *beside)


# The install's declared scope, handed in by the agent from the platform_control
# `fleet_scope` tool (the collectors run in the shell sandbox and cannot read
# the reconcile's snapshot themselves): the flags, their parsing and the note
# live in fleet_scope_args, shared with every collector. `--scope-projects` is
# the sweep, complete coverage; `--scope-unread` names each declared project
# the install could not read, recorded as a coverage gap;
# `--scope-exclude-clusters` names the clusters spec.scope.exclude.clusters
# leaves out, dropped from the listing unread (#3081). Without them the
# collector enumerates every project the identity can list, which is right on
# a checkout and on an install that declares no scope; on a sandbox whose
# operator says a scope is declared (KUBEAGENTS_SCOPE_DECLARED, forwarded into
# the session) a run without them refuses instead, and so does a --project
# the scope does not list.
for _shared_dir in _platform_script_dirs():
    if _shared_dir not in sys.path:
        sys.path.append(_shared_dir)
import fleet_scope_args  # noqa: E402
import collector_run  # noqa: E402
import broker_admission  # noqa: E402
import credential_proxy_client  # noqa: E402
# The per-cluster kubeconfig directory: `credential_proxy_client.kubeconfig_dir`,
# the one resolver ($KUBE_AGENTS_KUBECONFIG_DIR when set, else
# `$HERMES_HOME/.kubeconfigs`), read once at import.
KUBECONFIG_DIR = credential_proxy_client.kubeconfig_dir()
# A GKE fleet membership's read grant, observed on Standard clusters: one
# registered with `gcloud container fleet memberships register` (read before
# and after, 2026-12-07) and the eval pool's seeded-a, registered by Terraform
# with managed Config Sync (read by a second person, 2026-12-04). Registering
# creates `ClusterRoleBinding/membership-reader`, which grants a ClusterRole of
# that name, one rule, `get` on `memberships.hub.gke.io`, to the
# `system:serviceaccounts` group. No Autopilot cluster, no other fleet feature
# and no GKE version was read. Treating that one read as no grant is a policy
# choice, not a claim that nothing is granted, so a finding made under it says
# so (_IMPACT_UNBOUND_SA_AUTOMOUNT_FLEET_READ). The skip goes by what the role
# grants, not by its name alone: only a ClusterRole of this name whose every
# rule is read-only on `memberships.hub.gke.io` counts, so a role of the same
# name with any other grant still counts as a grant.
_FLEET_MEMBERSHIP_READER_ROLE = "membership-reader"
_FLEET_MEMBERSHIP_API_GROUP = "hub.gke.io"
_FLEET_MEMBERSHIP_RESOURCE = "memberships"
_READ_ONLY_VERBS = frozenset({"get", "list", "watch"})
# How many bindings, and how many hidden workloads, a §2.14 set-aside note
# names before it gives a count for the rest, so the line stays readable.
_SET_ASIDE_NAMES_SHOWN = 5
# The manifest key beside `notes` naming each check and scope a check set
# aside (`audit_report.SET_ASIDE_KEY`): `finish` wakes one scheduled run when
# the list changes, and resolves nothing by it.
_SET_ASIDE_KEY = "set_aside"
# §2.14's slug as a set-aside key, and the separator before a namespace when
# the set-aside covers one namespace only.
_UNBOUND_SA_SLUG = "unbound-sa-automount"
_SET_ASIDE_SCOPE_SEPARATOR = ":"
# The same finding on a cluster where a group binding grants every
# ServiceAccount a read of its own fleet membership and the check treated that
# read as no grant (`_is_fleet_membership_reader`). It says what it set aside.
_IMPACT_UNBOUND_SA_AUTOMOUNT_FLEET_READ = (
    "This workload mounts a live API-server credential into every container, "
    "and no RoleBinding or ClusterRoleBinding grants the ServiceAccount it "
    "belongs to anything other than the read of its cluster's fleet "
    "membership (a read of `memberships.hub.gke.io`) that every ServiceAccount "
    "here has by group. An attacker reaching the filesystem -- through a "
    "path-traversal read, an SSRF the container proxies, a leaked log of the "
    "token, or code execution -- gets an authenticated identity on the API "
    "server for free, and authenticated is the boundary most of a cluster's "
    "defences are written against. No grant in this cluster stands behind the "
    "token other than that read, so turning the mount off costs the workload "
    "nothing but that read."
)
# The Config Connector read that the collectors share: this file's `gcp` read
# gives the compliance stream's entries their `kcc_unready` keys through it.
# It sits beside this file, which a caller can load by path with this
# directory not on `sys.path` (a test of another skill does), so the
# directory is added first.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
import kcc_health  # noqa: E402

# The scope this collector was handed, set by main from the scope flags.
declared_scope = fleet_scope_args.DeclaredScope()

# `--cluster <location>/<name>`: one cluster of `--project`, the rest dropped
# from the listing before any of them is read (#5623: a fan-out child runs the
# collector for the one cluster its confined credential reaches). None, the
# default, reads every cluster as before.
ONLY_CLUSTER_RE = re.compile(r"^(?P<location>[a-z][a-z0-9-]{0,62})/(?P<name>[a-z](?:[-a-z0-9]{0,38}[a-z0-9])?)\Z")
# The GCP names a KCC ContainerNodePool resolves to (`_resolve_kcc_node_pool_target`)
# before they reach `gcloud container node-pools describe`: they come from objects
# in the cluster, so each is held to the shape GCP gives it, which also means none
# can begin with '-'. A project ID (letters, digits and hyphens, a letter first),
# optionally domain-scoped; a region or zone; a GKE cluster or node-pool name.
KCC_TARGET_PROJECT_RE = re.compile(r"^(?:[a-z0-9][a-z0-9.-]{0,61}[a-z0-9]:)?[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
KCC_TARGET_LOCATION_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+\Z")
KCC_TARGET_NAME_RE = re.compile(r"^[a-z](?:[-a-z0-9]{0,38}[a-z0-9])?\Z")
only_cluster: tuple[str, str] | None = None


def cluster_arg(value: str) -> tuple[str, str]:
    """argparse's check of --cluster: `<location>/<name>` as GKE spells them."""
    m = ONLY_CLUSTER_RE.match(value)
    if not m:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not <location>/<cluster> (for example us-central1/prod-a)"
        )
    return m.group("location"), m.group("name")

# What that same target stands for when the operator narrowed the scope on
# purpose. `--project` skips discovery, so a scoped run reads one project and
# names no other; without a row saying so, `finish` resolves every ledger
# finding on a cluster in any other project. `fleet_drift.SCOPED_RUN_NOTE`
# states the same rule.
SCOPED_RUN_NOTE = (
    "scope narrowed to project {project!r} by `--project`: discovery was skipped, so no other "
    "project in this fleet was named or read, and this run cannot speak for their clusters."
)
# gcloud's own words for a project whose Kubernetes Engine API is off. Such a
# project cannot hold a GKE cluster, so it reads as empty rather than as a lost
# project -- otherwise every non-GKE project a credential can see is a
# permanent coverage gap. Permission denied is deliberately absent: a project
# this credential may not list may well hold clusters. Same markers as
# `fleet_drift.API_DISABLED_MARKERS`.
API_DISABLED_MARKERS = ("SERVICE_DISABLED", "accessNotConfigured", "has not been used in project")
# The project an API refusal names, which gcloud gives by number ("has not been
# used in project 123456789", "consumer: projects/123456789"). The refusal is
# the consumer project's, and with a quota project set (`billing/quota_project`)
# that is not the project being listed. `refusal_owner` below is the one rule
# for whether a refusal is the listed project's own; `fleet_waste.py`,
# `fleet_stockout.py` and `upgrade_retrospective.py` read it from here.
REFUSED_PROJECT_NUMBER_RE = re.compile(r"\bprojects?[ /](\d+)\b")
# The project *id* a refusal names, when it names one rather than a number,
# in gcloud's phrasings: `project <id> before`, `Project <id> is not found`,
# `projects/<id>`, then punctuation, a quote or the end. A project id is 6-30
# lowercase letters, digits and hyphens, starting with a letter and not ending
# in a hyphen. Used only to say which project a refusal was about.
REFUSED_PROJECT_ID_RE = re.compile(
    r"\b(?i:projects?)[ /]['\"\[]?([a-z][a-z0-9-]{4,28}[a-z0-9])"
    r"(?=\s+(?:before|is|was|has|does)\b|['\"\],.;:)]|\s*$)"
)
REFUSED_PROJECT_ID_STOPWORDS = frozenset({"before", "either", "itself", "number", "should", "settings"})
PROJECT_DESCRIBE_ARGV = ["gcloud", "projects", "describe"]
# gcloud's words for a `clusters list` some zones answered and others did not.
# It still exits 0 with a JSON array, so the silent zones' clusters would read
# as clusters that do not exist. See `fleet_drift.ZONE_TIMEOUT_MARKER`.
ZONE_TIMEOUT_MARKER = "did not respond"
# kubectl's words for a resource type the API server does not serve. Only this
# answer reads as "absent"; a Forbidden, a 5xx or a refused connection also
# exits non-zero and says nothing about whether the type exists.
RESOURCE_TYPE_ABSENT_MARKER = "doesn't have a resource type"
# How a collector read that failed says so in its reason; see `unevaluated`.
UNDETERMINED_PREFIX = "Undetermined:"
ERROR_EXCERPT_CHARS = 300
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# `workload_declarations` walks a GitOps clone. A file is applied to a known
# cluster only when it sits at `clusters/<name>/...`, which is three path
# components at minimum -- the root, the cluster, and the file itself.
GITOPS_CLUSTER_TREE_ROOT = "clusters"
GITOPS_CLUSTER_TREE_DEPTH = 2
GIT_DIR_NAME = ".git"

# In content mode `audit_report.py start` makes no clone: `--workspace` is an
# empty scratch directory and the repository lives in the credential broker.
# `broker_mirror` copies one revision of the repository out of the broker's
# `snapshot` into a private directory, so the three indexes below read the same
# tree a clone would give them. The lease marker above the workspace names the
# repository; the broker endpoint is the one every other content-mode call uses.
CREDENTIAL_PROXY_URL_ENV = "CREDENTIAL_PROXY_URL"
# How a leased workspace directory names its repository: `owner__name`.
REPO_DIR_SEPARATOR = "__"
# What `broker_repo` returns for a content-mode workspace it cannot resolve to a
# repository: distinct from None, which means "not content mode, walk it".
UNRESOLVED_REPO = ""
MIRROR_DIR_PREFIX = "collect-gitops-mirror-"
# The snapshot goes into this subdirectory of the private directory, because it
# stages its files beside the directory it is given: there, the staging is
# removed with the rest.
MIRROR_TREE_NAME = "tree"
# The only names the indexes open. `KUSTOMIZATION_FILE_NAMES` adds the one
# extension-less spelling Kustomize also accepts.
MIRROR_SUFFIXES = (".yaml", ".yml")
# Bounds on one repository. MIRROR_MAX_BYTES caps the unpacked snapshot, so a
# repository nobody sized cannot fill the sandbox's disk; MIRROR_MAX_FILES caps
# the YAML files the indexes read, counted once the tree is on disk. Hitting
# either abandons the mirror rather than indexing part of the tree:
# `broker_mirror` says why a partial region is worse than none.
MIRROR_MAX_FILES = 5000
MIRROR_MAX_BYTES = 64 << 20
# The codes a snapshot is refused with for its size, and the broker's knob for
# each, named in the WARNING so whoever reads it knows which limit to raise.
# SNAPSHOT_TOO_LARGE is also the client's answer to a tree over MIRROR_MAX_BYTES.
BROKER_MAX_SNAPSHOT_BYTES_ENV = "CREDENTIAL_PROXY_MAX_SNAPSHOT_BYTES"
BROKER_MAX_CLONE_BYTES_ENV = "CREDENTIAL_PROXY_MAX_CLONE_BYTES"
SNAPSHOT_TOO_LARGE_CODE = "SNAPSHOT_TOO_LARGE"
CLONE_TOO_LARGE_CODE = "CLONE_TOO_LARGE"
# How the snapshot names a directory laid out as a bare repository, which it
# leaves out whole with every file in it. Copied from
# `vcs_client.BARE_LAYOUT_SKIPPED`, which this module imports only on the
# content-mode path.
BARE_LAYOUT_SKIPPED_PREFIX = "a directory laid out as a bare repository"
# The reason recorded for a file link whose target the mirror dropped.
DANGLING_LINK_REASON = "a link to a file the mirror dropped"
# Left in a mirror an entry that could hold a release was left out of.
# `release_declarations` reads Argo CD Applications from anywhere in the tree,
# for any destination, so such a file can hide a release for every cluster;
# the marker makes that index, and `namespace_directories` which leans on it,
# answer nothing rather than part. Under `.git/`, which git will not track, so
# no repository can carry one into a clone and switch the indexes off there;
# not YAML, and the indexes skip `.git/`, so none opens it.
MIRROR_RELEASES_WITHHELD_MARKER = ".git/collect-releases-withheld"
# Beside it: the clusters whose `clusters/<name>/` tree a left-out entry took out
# of the mirror, one per line. `namespace_directories` answers nothing for
# them, because the sibling arm that would have won there reads that tree.
MIRROR_CLUSTERS_WITHHELD_MARKER = ".git/collect-clusters-withheld"

# `release_declarations` indexes the objects that render a workload a GitOps
# repo holds no manifest for -- an Argo CD `Application`, from either a chart
# or a Kustomize overlay, and a Flux `HelmRelease` -- plus the two it needs to
# resolve them: Argo CD's cluster registration Secret (which is how
# `spec.destination.server` becomes a cluster name) and Flux's `HelmRepository`
# (which is how a `HelmRelease`'s chart reference becomes a URL `helm show
# values` can read).
ARGOCD_APPLICATION_KIND = "Application"
ARGOCD_CLUSTER_SECRET_LABEL = "argocd.argoproj.io/secret-type"
ARGOCD_CLUSTER_SECRET_VALUE = "cluster"
ARGOCD_IN_CLUSTER_SERVER = "https://kubernetes.default.svc"
FLUX_HELM_RELEASE_KIND = "HelmRelease"
FLUX_HELM_REPOSITORY_KIND = "HelmRepository"
# The two shapes a key in that index takes. An Argo CD chart Application is
# found by the Application name its tracking id carries; a Helm release proper
# -- `helm install`, or Flux driving it -- by release namespace and name.
RELEASE_KEY_APPLICATION = "application"
RELEASE_KEY_RELEASE = "release"
# A third key on that same index, answering a different question: not "where
# is this object declared" but "where would a *new* object for this namespace
# go". Only a local Kustomize root can answer it, because only a local root is
# a directory in this repository that renders into the namespace.
RELEASE_KEY_NAMESPACE = "namespace"
# `(cluster, RELEASE_KEY_NAMESPACE, namespace)` is three wide, as the
# Application key is; only the release key is four. The tag discriminates on
# its own, and the width is checked with it so that reading `key[2]` stays
# safe if a later key shape is added at a different width.
NAMESPACE_KEY_WIDTH = 3
# The two ways that question resolves, carried on the record so the SOP can
# tell them apart: a directory already holding objects applied to the
# namespace, or the Kustomize root an Application renders into it. A sibling
# needs no wiring; an overlay's `resources:` list has to name the new file, and
# a remediation carries one file, so the SOPs make that fix `kind: manual`.
NAMESPACE_DIRECTORY_SIBLING = "sibling"
NAMESPACE_DIRECTORY_OVERLAY = "overlay"
NAMESPACE_DIRECTORY_CLUSTER = "cluster"
# The namespace slot the `cluster` arm's entry occupies. Empty is free for it:
# both other arms key off a namespace an object declares, and neither index
# records an object without one. A cluster-scoped object -- a
# ClusterRoleBinding, a StorageClass -- carries the empty namespace itself and
# so reaches this entry on the first lookup rather than the fallback, which is
# right, since the directory is where a new one of those belongs too.
NAMESPACE_KEY_ANY = ""
# What would make the `cluster` arm wrong, and the one thing that suppresses
# it. An Argo CD AppProject can whitelist the namespaces its Applications may
# write to, and an object outside that list is refused at sync rather than
# applied. This collector cannot tell which project owns a plain-directory
# Application -- it parses only chart and overlay sources -- so it cannot check
# the right project and instead checks all of them: one restrictive
# `destinations` entry anywhere in the clone withdraws the arm fleet-wide.
ARGOCD_APPPROJECT_KIND = "AppProject"
ARGOCD_DESTINATIONS_FIELD = "destinations"
ARGOCD_DESTINATION_WILDCARD = "*"
# Where a values override goes, per reconciler. Argo CD accepts both a YAML
# string (`values`) and a structured block (`valuesObject`); this names the one
# already in the file, and `valuesObject` when neither is, because a structured
# block is what a programmatic edit can extend without reindenting a string.
ARGOCD_VALUES_OBJECT_FIELD = "valuesObject"
ARGOCD_VALUES_STRING_FIELD = "values"
FLUX_VALUES_FIELD = "values"
ARGOCD_KUSTOMIZE_PATCHES_FIELD = "patches"
# Which of those two overrides a declaration takes, since they are written
# differently: a values mapping the chart reads by key, or a list of patches
# Kustomize applies to a matched object. Carried on the entry so the SOP can
# branch on it rather than inferring one from the shape of `values_field`.
RENDERER_HELM = "helm"
RENDERER_KUSTOMIZE = "kustomize"
# What marks a directory as a Kustomize root. `kustomization.yaml` is what
# `kustomize create` writes; the other two are the legacy spellings `kustomize
# build` still accepts, and a repo that uses one is exactly as unresolvable
# without this as one that uses the first.
KUSTOMIZATION_FILE_NAMES = ("kustomization.yaml", "kustomization.yml", "Kustomization")
# Spelled the same way `audit_report.KCC_API_GROUP_SUFFIX` spells it, and
# copied rather than imported for the reason `SYSTEM_NAMESPACES` is below.
KCC_API_GROUP_SUFFIX = "cnrm.cloud.google.com"
# `check_kcc_object_wedged`. `Ready` is the one condition every Config
# Connector kind carries; `audit_report.KCC_READY_CONDITION` spells it the
# same way, copied for the reason above.
KCC_READY_CONDITION = "Ready"
# The `Ready=False` reason KCC sets on an object that is fine in itself and is
# only waiting on another object. It is what separates a cause from a symptom,
# and the whole reason this check does not emit one finding per unready object:
# on 2026-09-05 a single `PubSubTopic` failing on a missing IAM role put
# fifteen `ContainerCluster`s into this state behind it.
#
# Only this one. `DependencyNotFound` is a different reason with a different
# meaning -- the referent does not exist at all, so no other object's repair
# will ever clear it -- and it is deliberately not listed here, which leaves it
# a cause. A live probe on 2026-09-06 confirmed KCC writes the two distinctly:
# a `ComputeFirewall` pointed at an absent `networkRef` got
# `DependencyNotFound`, and the same firewall pointed at a network that existed
# but had failed to create got `DependencyNotReady`.
KCC_DEPENDENCY_NOT_READY_REASON = "DependencyNotReady"
# How much of a controller message survives into the excerpt. KCC pastes the
# whole upstream API error in, which for a 403 runs to several hundred
# characters of URL and quota-project boilerplate after the part that matters.
MAX_KCC_WEDGE_MESSAGE_CHARS = 240
# How many blocked objects an excerpt names before it stops and counts. Naming
# all fifteen is not more informative than naming three and saying fifteen.
MAX_KCC_BLOCKED_NAMED = 3
# §2.22 `kcc-kubelet-cfs-quota-drift`: declared-versus-effective check for
# Config Connector `ContainerNodePool` objects whose spec does not disable
# `cpuCfsQuota` (omits `cpuCfsQuota` under `spec.nodeConfig.kubeletConfig`,
# omits `kubeletConfig`, or sets `true`) while the target GKE node pool's
# effective `config.kubeletConfig.cpuCfsQuota` is `false`.
KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG = "kcc-kubelet-cfs-quota-drift"
KCC_KUBELET_CFS_QUOTA_SEVERITY = "major"
KCC_CONTAINER_NODE_POOL_KIND = "ContainerNodePool"
KCC_CONTAINER_CLUSTER_KIND = "ContainerCluster"
KCC_DEPENDENCY_NOT_FOUND_REASON = "DependencyNotFound"
KCC_NODE_POOL_RAW_PATH = (
    f"/apis/{kcc_health.CONTAINER_GROUP}/v1beta1/containernodepools?limit={kcc_health.KIND_PAGE_LIMIT}"
)
KCC_NODE_POOL_REPRODUCER_ARGV = ("kubectl", "get", "--raw", KCC_NODE_POOL_RAW_PATH)
KCC_CFS_QUOTA_FIELD = "cpuCfsQuota"
KCC_PROJECT_ANNOTATION = kcc_health.KCC_PROJECT_ANNOTATION
KCC_CLUSTER_REF_EXTERNAL_RE = re.compile(
    r"^(?:(?:https://)?(?:container\.googleapis\.com|www\.googleapis\.com/container)/(?:v1(?:beta1)?/)?)?"
    r"projects/(?P<project>[^/]+)/(?:locations|zones)/(?P<location>[^/]+)/clusters/(?P<cluster>[^/]+)$"
)
KCC_GKE_NOT_FOUND_MARKERS = ("NOT_FOUND", "Not found", "was not found", "does not exist")
KCC_CFS_QUOTA_COMMAND_JOIN = "; "
KCC_CFS_QUOTA_MAX_COMMAND_CHARS = 1800
FLEET_NODE_POOLS_KWARG = "fleet_node_pools"
_IMPACT_KCC_KUBELET_CFS_QUOTA_DRIFT = (
    "The live GKE node pool runs with kubeletConfig.cpuCfsQuota=false while its "
    "Config Connector ContainerNodePool spec does not declare it false, so CPU "
    "limits on pods scheduled to this pool are not enforced by the kubelet and "
    "workloads can exceed CPU limits or trigger JVM thread-pool OOMKills."
)
# `check_configsync_reconciler_stalled`. The two Config Sync sync kinds, fully
# qualified so the read cannot land on another group's `rootsyncs`. Read one
# at a time: a comma-joined `kubectl get` fails wholesale when either kind is
# unserved, and a cluster can serve RootSync without RepoSync.
CONFIGSYNC_SYNC_KINDS = ("rootsyncs.configsync.gke.io", "reposyncs.configsync.gke.io")
# The reconciler-manager's verdict that it cannot create or run the reconciler.
CONFIGSYNC_STALLED_CONDITION = "Stalled"
# The reconciler's verdict on the current commit; `errorSourceRefs` on it name
# the stage summaries (`status.source.errors` and its siblings) that failed.
CONFIGSYNC_SYNCING_CONDITION = "Syncing"
# KNV2016 is Config Sync's transient error code: an error it retries by itself
# (a render still in progress is the common one). A `Syncing` condition whose
# only referenced errors carry it is a retry in flight, not a stall.
CONFIGSYNC_TRANSIENT_ERROR_CODES = frozenset({"2016"})
# How much of a reconciler message survives into the excerpt; the same budget
# as a Config Connector message, for the same reason.
MAX_CONFIGSYNC_MESSAGE_CHARS = MAX_KCC_WEDGE_MESSAGE_CHARS
# The reconciler-manager's condition while it waits for the reconciler, and
# the reason it carries while the thing it waits for is the reconciler's
# Deployment.
CONFIGSYNC_RECONCILING_CONDITION = "Reconciling"
CONFIGSYNC_DEPLOYMENT_REASON = "Deployment"
# How long `Reconciling` has to have held that reason before the Deployment is
# read as down: the ten minutes after which Config Sync itself reports
# `Stalled` for a Deployment that made no progress. A daily audit loses
# nothing by waiting for the vendor's own verdict, and a shorter wait would
# file a slow healthy start (new images on a new node, a scale-up) as a
# critical finding. Past the ten minutes with no `Stalled`, Config Sync is
# still waiting on a Deployment it does not call failed. A healthy start held
# the condition for 12 and 14 seconds (two samples, Config Sync v1.25.2).
CONFIGSYNC_DEPLOYMENT_WAIT_SECONDS = 600
# Config Sync runs every reconciler, root and namespace alike, in this
# namespace, and labels each reconciler pod with the sync object it serves
# (read on a live v1.25.2). Its source defines the three label names from
# v1.14.0 (pkg/metadata/labels.go); v1.13.0 has no `sync-kind`. On a version
# whose pods lack the labels no pod is kept, and the memory rule sees nothing
# and says nothing. The container named below is the one that applies the
# repository; the pod's other containers fetch, render and export metrics.
CONFIGSYNC_RECONCILER_NAMESPACE = "config-management-system"
CONFIGSYNC_RECONCILER_CONTAINER = "reconciler"
CONFIGSYNC_SYNC_KIND_LABEL = "configsync.gke.io/sync-kind"
CONFIGSYNC_SYNC_NAME_LABEL = "configsync.gke.io/sync-name"
CONFIGSYNC_SYNC_NAMESPACE_LABEL = "configsync.gke.io/sync-namespace"
# A reconciler container the kernel killed for memory. One kill a week ago is
# history: the rule asks for a second restart and a kill inside this window,
# which is three times the five minutes a crash loop's back-off tops out at.
# The restart count is the container's lifetime count, so one fresh kill after
# an older restart is read the same way; a reconciler that runs for longer
# than the window between two kills is missed while it runs.
CONFIGSYNC_OOM_REASON = "OOMKilled"
CONFIGSYNC_OOM_MIN_RESTARTS = 2
CONFIGSYNC_OOM_RECENT_SECONDS = 900
# `check_serviceentry_host_collision` (§2.19). The Istio kind, fully qualified
# so no reader takes it for another group's `serviceentries`.
SERVICEENTRY_KIND = "serviceentries.networking.istio.io"
# The read pages the kind through `collector_run.paged_list`, `PAGE_SIZE`
# entries a page, on Istio's `v1` (served from 1.22) and, only when the API
# server answers that with a 404, on `v1beta1` (served before it). A 404 on
# both is Istio not installed. One `kubectl get -A -o jsonpath` read was
# correct to 50,000 entries but decoded every full object before projecting,
# so kubectl alone peaked at 917 MiB in the shell sandbox's default 2 GiB;
# the same mesh read in pages of 500 peaked at 139 MiB.
SERVICEENTRY_RESOURCES = (
    "serviceentries.v1.networking.istio.io",
    "serviceentries.v1beta1.networking.istio.io",
)
# What `kubectl get --raw` prints on a 404, which is the API server's answer
# for a group or version it does not serve.
SERVICEENTRY_ABSENT_MARKER = "the server could not find the requested resource"
# The reason a read that paged cleanly is still Undetermined: an item, or its
# `spec`, is not a JSON object, which the check could not read.
SERVICEENTRY_NOT_AN_OBJECT_TEXT = "a ServiceEntry item or its spec is not an object"
# Istio's `exportTo` values (`pkg/config/visibility`): namespace-local, every
# namespace, and no namespace. Any other entry is a namespace name. An absent
# or empty list exports to every namespace, the ServiceEntry reference's
# default when the mesh does not narrow `defaultServiceExportTo`.
EXPORT_TO_PRIVATE = "."
EXPORT_TO_PUBLIC = "*"
EXPORT_TO_NONE = "~"
# Severity forks on whether the colliding declarations disagree: a namespace
# that gets either of two different answers is routed by chance, while
# identical copies route the same either way and only wait to diverge.
SERVICEENTRY_SEVERITY_CONFLICTING = "major"
SERVICEENTRY_SEVERITY_IDENTICAL = "minor"
# How many declaring entries and affected namespaces an excerpt names before
# it counts the rest, so a host declared in hundreds of namespaces stays one
# readable line.
MAX_SERVICEENTRY_NAMED = 5
# The longest one field's value may run in an excerpt before it is cut with an
# ellipsis: an entry with dozens of endpoints would otherwise fill the excerpt.
MAX_SERVICEENTRY_VALUE_CHARS = 120
# Two declarers, or two of them seen from one namespace, are a collision.
SERVICEENTRY_COLLISION_MINIMUM = 2

# The fleet-wide system-namespace set (S1), spelled identically in every SOP
# that names it. Kept here rather than imported from audit_report.py: this
# script ships and runs standalone (see the module docstring), and a
# constant four SOPs already agree on is safer copied once than imported
# across a module boundary that changes what "the collector" depends on.
# Config Sync's resource-group-system is the one entry the SOPs do not list
# yet: a cluster running Config Sync gets it beside config-management-system.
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
        # Config Sync's ResourceGroup controller, installed beside
        # config-management-system (which the prefix below covers).
        "resource-group-system",
    }
)


def _is_system_namespace(ns: str) -> bool:
    return (
        ns in SYSTEM_NAMESPACES
        or ns.startswith("gke-")
        or ns.startswith("config-management-")
    )


def log(msg: str) -> None:
    print(f"[collect] {msg}", file=sys.stderr, flush=True)


Run = collector_run.Run
# What `default_run` reports when *it* gave up, following the shell convention
# for a command killed by `timeout(1)`. It is this collector's own marker and
# never something a `kubectl` or `gcloud` actually returned, so any branch that
# reads an exit code as a statement about the cluster has to exclude it first.
# On 2026-09-06 `kcc-object-wedged` did not: it took `rc != 0` on `kubectl get
# gcp -A` to mean the API server does not serve the category, and published
# "Config Connector is not installed on this cluster" about the one cluster in
# the fleet that runs Config Connector, on the strength of its own timeout.
TIMEOUT_RC = collector_run.TIMEOUT_RC
PAGE_SIZE = collector_run.PAGE_SIZE
PAGE_CEILING_FORMAT = collector_run.PAGE_CEILING_FORMAT
Discovery = collector_run.Discovery
default_run = functools.partial(collector_run.default_run, timeout=DEFAULT_TIMEOUT_S)
paged_dump = collector_run.paged_dump
paged_command_text = collector_run.paged_command_text
list_argv = collector_run.list_argv
failed_page_text = collector_run.failed_page_text
listing_fields = collector_run.listing_fields
listed_node_pools = collector_run.listed_node_pools
LISTED_NODE_POOLS_KEY = collector_run.LISTED_NODE_POOLS_KEY


RunFn = Callable[..., Run]


# GKE sets `RECONCILING` while work proceeds on a cluster whose
# API server stays up, it is transient and ordinary, and excluding it dropped
# clusters from audits for the duration of any routine config change. Each
# collector is a standalone script with no shared import, so the set is
# duplicated rather than imported (`fleet_drift.VOTING_STATUSES` is the same
# two states).
AUDITABLE_STATUSES = frozenset({"RUNNING", "RECONCILING"})


def not_running_entry(c: dict, project: str) -> dict:
    """A manifest target for a cluster whose state rules out auditing it.

    This collector filters `clusters list` down to `AUDITABLE_STATUSES`,
    which is right — a PROVISIONING cluster has no API server to read and a
    STOPPING one is on its way out. Dropping the rest on the floor is what is wrong. The
    manifest is the run's only account of the fleet it saw, so a cluster that
    never reaches it is indistinguishable from a cluster that does not exist,
    and the document is free to publish a fleet-wide all-clear over a fleet
    quietly missing it. DEGRADED is the case that makes this bite: the state
    likeliest to be worth a finding is the one the filter throws away silently.

    Recorded as a non-`collected` target, it becomes something the document has
    to place in `scope.skipped` with a reason, and `coverage_gaps` renders it as
    "not audited". `fleet_drift.py` reaches the same conclusion through
    `cluster_eligibility`; it enumerates every cluster and carries the reason as
    a limitation instead, because its checks compare clusters against each other
    rather than reading inside them.
    """
    location = c.get("location") or c.get("zone") or ""
    return {
        "name": target_name(project, location, c.get("name", "")),
        "project": project,
        "location": location,
        "autopilot": bool((c.get("autopilot") or {}).get("enabled")),
        "outcome": OUTCOME_UNREACHABLE,
        "error": f"cluster status is {c.get('status') or 'unknown'}, which is neither RUNNING nor RECONCILING; no check was evaluated against it",
        # GKE's status, so `finish` does not count this cluster as one that
        # may run Config Connector (`audit_report.kcc_health`).
        kcc_health.CLUSTER_STATUS_FIELD: c.get("status") or "",
    }


def only_cluster_unread_entry(c: dict, project: str) -> dict:
    """A manifest target for a cluster of --project that --cluster left unread.

    Not `collected`, so `finish` treats it as a coverage gap, as for any
    cluster this run couldn't read: a run that read one cluster says nothing
    about the others, and a finding on one must not read as resolved.
    """
    return {
        **not_running_entry(c, project),
        "error": f"--cluster names another cluster of {project}; this run read only that one, and no check was evaluated here",
    }


def target_name(project: str, location: str, name: str) -> str:
    """What the manifest calls a cluster: `<project>/<location>/<name>`.

    A GKE name is unique only inside one project and location, and
    `audit_report._vouching_clusters` keys on the manifest's name, so two
    `seeded-a` clusters in two projects would collapse into one entry. Every
    cluster is qualified, not only one that collides today: a name qualified
    only on collision moves when the rest of the fleet changes, and a
    finding's id moves with it. `patch_readiness.target_name` states the same
    rule. A candidate's `object` stays the bare resource.
    """
    return QUALIFIED_TARGET_SEPARATOR.join([p for p in (project, location) if p] + [name])


def discover_fleet(base_project: str | None, *, run: RunFn = default_run) -> Discovery:
    """The project scope. `--project` scopes the run to one project; else the
    declared scope the SOP passed from the fleet_scope tool (`--scope-projects`)
    is the sweep as given, with a declared project the install could not read
    (`--scope-unread`) as the one note; without either it is the active project
    plus every project `gcloud projects list` returns -- the scope
    `fleet_drift.discover_fleet` and `patch_readiness.discover_fleet` use, so
    every collector audits the same fleet. Discovery names projects and lists
    none of them."""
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

    list_result = run(["gcloud", "projects", "list", "--format", "value(projectId)"])
    if list_result.rc != 0:
        stderr = list_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        if not projects:
            error = (
                f"project discovery failed: `gcloud config get-value project` rc={result.rc} "
                f"named no project and `gcloud projects list` rc={list_result.rc}: {stderr}"
            )
            log(f"WARNING: {error}; no project to audit")
            return Discovery([], error)
        partial = (
            f"`gcloud projects list` rc={list_result.rc}: {stderr}. The scope fell back to "
            f"the active project {base!r}; how many other projects the fleet holds is unknown."
        )
        log(f"WARNING: {partial}")
        return Discovery(projects, None, partial)

    listed = [p.strip() for p in (list_result.stdout or "").splitlines() if p.strip()]
    for candidate in listed:
        if candidate not in projects:
            projects.append(candidate)
    if base and base not in listed:
        # rc 0 and the active project absent from its own output: the listing
        # is filtered rather than complete, so the scope is provably short.
        partial = (
            f"`gcloud projects list` rc=0 did not name the active project {base!r}, "
            f"so it is filtered rather than complete: it returned {len(listed)} "
            "project(s) and this run reads clusters in one it did not return. How "
            "many other projects the fleet holds is unknown."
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


def refusal_names_project(project: str, stderr: str, *, run: RunFn) -> bool:
    """Whether an API-disabled refusal is `project`'s own. Only then is it the
    answer "no cluster can exist here": a refusal from a quota project with the
    API off names that project instead, and read as this one's it marked every
    project cluster-free, so `finish` closed an audit that read no cluster. A
    refusal naming no project, or one this project's number cannot be read
    for, is a failed read."""
    return refusal_owner(project, stderr, run=run)[0]


def refusal_owner(project: str, stderr: str, *, run: RunFn) -> tuple[bool, str]:
    """`refusal_names_project`'s answer, with why when it is no: which project
    the refusal named, or that this project's number could not be read. The
    two call for different fixes -- a quota-project setting, or the describe
    permission -- and collapsing them sent the operator after the wrong one."""
    numbers = set(REFUSED_PROJECT_NUMBER_RE.findall(stderr))
    if not numbers:
        # The keyword case-insensitively, as `REFUSED_PROJECT_ID_RE` reads it:
        # `Project acme` names acme as surely as `project acme` does.
        if re.search(rf"\b(?i:projects?)[ /]['\"\[]?{re.escape(project)}(?![\w-])", stderr):
            return True, ""
        others = sorted(set(REFUSED_PROJECT_ID_RE.findall(stderr)) - REFUSED_PROJECT_ID_STOPWORDS - {project})
        if others:
            return False, f"the refusal names another project ({', '.join(map(repr, others))}), so it cannot be tied to {project!r}"
        return False, f"the refusal names no project, so it cannot be tied to {project!r}"
    described = run([*PROJECT_DESCRIBE_ARGV, project, "--format", "value(projectNumber)"])
    if described.rc != 0:
        return False, (
            f"`gcloud projects describe {project}` failed (rc={described.rc}), so the refusal's project "
            f"number could not be compared with this project's: "
            f"{described.stderr.strip()[:ERROR_EXCERPT_CHARS] or 'no stderr'}"
        )
    if numbers == {described.stdout.strip()}:
        return True, ""
    return False, (
        f"the Kubernetes Engine API is off in a project other than {project!r}, such as a quota project"
    )


def enumerate_clusters(project: str, *, run: RunFn = default_run) -> tuple[list[dict], list[dict], str | None]:
    """Every auditable cluster in `project`, as `{name, target, location,
    project, autopilot}`, plus a manifest target for each cluster that is not,
    plus the error that makes the project a `gate-failed` target.

    `name` is the bare GKE name, which `get-credentials` and the GitOps tree's
    `clusters/<name>/` both take; `target` is what the manifest calls it.

    A failed listing returns `([], [], error)`: the project contributed
    nothing, and says so. A project whose Kubernetes Engine API is off returns
    `([], [], None)`, because it cannot hold a cluster. A listing some zones
    did not answer returns the clusters it has *and* an error, so the ones in
    the silent zones do not read as clusters that do not exist.
    """
    listing_argv = ["gcloud", "container", "clusters", "list", "--project", project, "--format", "json"]
    result = run(listing_argv)
    if result.rc != 0:
        if any(marker in result.stderr for marker in API_DISABLED_MARKERS):
            log(f"{project}: Kubernetes Engine API is not enabled; no cluster can exist here")
            return [], [], None
        return [], [], f"clusters list rc={result.rc}: {result.stderr.strip()[:ERROR_EXCERPT_CHARS] or 'no stderr'}"
    try:
        clusters = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        return [], [], f"clusters list returned non-JSON: {exc}"[:ERROR_EXCERPT_CHARS]
    if not isinstance(clusters, list):
        return [], [], "clusters list returned JSON that is not a list"
    clusters = declared_scope.drop_excluded(project, clusters)
    others: list[dict] = []
    if only_cluster is not None:
        location, name = only_cluster

        def named(c) -> bool:
            return isinstance(c, dict) and c.get("name") == name and (c.get("location") or c.get("zone") or "") == location

        others = [c for c in clusters if isinstance(c, dict) and not named(c)]
        clusters = [c for c in clusters if named(c)]
        if not clusters:
            # Refused, not widened: a cluster the listing doesn't return (or the
            # scope excludes) reads nothing at all.
            return [], [], f"--cluster {location}/{name} is not a cluster `clusters list` returns in {project}; nothing was read"
    running = []
    for c in clusters:
        if c.get("status") not in AUDITABLE_STATUSES:
            continue
        location = c.get("location") or c.get("zone") or ""
        running.append(
            {
                "name": c["name"],
                "target": target_name(project, location, c["name"]),
                "location": location,
                "project": project,
                "autopilot": bool((c.get("autopilot") or {}).get("enabled")),
                # §3.36 reads whether the API server request log is on from
                # the listing, with no command of its own.
                APISERVER_LOGGING_KEY: apiserver_logging_components(c),
                POD_CIDR_KEY: c.get(CLUSTER_POD_CIDR_FIELD) or "",
                # The node pools this listing already returned, for the two
                # streams that read them (`collector_run.listed_node_pools`).
                **listing_fields(c, listing_argv),
            }
        )
    not_running = [not_running_entry(c, project) for c in clusters if c.get("status") not in AUDITABLE_STATUSES]
    # The project's other clusters, which --cluster left unread: recorded, not
    # dropped, so `finish` places them as not audited by this run and never
    # resolves a finding on one as fixed (each is another task's to read).
    not_running += [only_cluster_unread_entry(c, project) for c in others]
    incomplete = [line.strip() for line in result.stderr.splitlines() if ZONE_TIMEOUT_MARKER in line]
    if incomplete:
        detail = " ".join(incomplete)[:ERROR_EXCERPT_CHARS]
        log(f"{project}: clusters list returned {len(clusters)} cluster(s) but is incomplete: {detail}")
        return running, not_running, f"clusters list rc=0 but incomplete: {detail}"
    return running, not_running, None


def kubeconfig_path(project: str, cluster: str, location: str) -> Path:
    return KUBECONFIG_DIR / f"kubeconfig_{project}_{cluster}_{location}.yaml"


def prepare_kubeconfig(kc: Path) -> str | None:
    """The shared kubeconfig directory usable by this run before
    `get-credentials` writes `kc` into it, and whatever stands at `kc` that
    is not this uid's own writable file out of the way (a link removed, a
    directory moved aside, another uid's file removed); None when it is, else
    why not (the caller logs it, and gcloud's own refusal follows). The one
    rule for the fleet-audit collectors (`fleet_stockout.py`,
    `fleet_waste.py` and `upgrade_retrospective.py` import it);
    `fleet_upgrade_report.py` carries the same rule for its default
    directory."""
    note = usable_kubeconfig_dir(kc.parent)
    if note:
        return note
    try:
        current = kc.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return KUBECONFIG_FILE_NOT_READ_FORMAT.format(path=kc, error=exc)
    if stat.S_ISLNK(current.st_mode):
        # Never written through: removed, and gcloud writes a fresh file.
        try:
            kc.unlink()
        except OSError as exc:
            return KUBECONFIG_LINK_NOT_REMOVED_FORMAT.format(path=kc, error=exc)
    elif not stat.S_ISREG(current.st_mode):
        # A directory, or any other object, planted at the name: gcloud's
        # rename over it would fail on every tick. Moved aside, never entered.
        aside = kc.with_name(KUBECONFIG_UNUSABLE_FORMAT.format(name=kc.name, stamp=time.strftime(KUBECONFIG_STAMP_FORMAT, time.gmtime())))
        try:
            kc.rename(aside)
        except OSError as exc:
            return KUBECONFIG_NOT_A_FILE_FORMAT.format(path=kc, error=exc)
        log(KUBECONFIG_NOT_A_FILE_MOVED_FORMAT.format(path=kc, aside=aside.name))
    elif current.st_uid != os.geteuid() or not os.access(kc, os.W_OK):
        # Another uid's file, or one this uid cannot write: replaced by a
        # fresh file rather than written through.
        try:
            kc.unlink()
        except OSError as exc:
            return KUBECONFIG_NOT_REPLACED_FORMAT.format(path=kc, error=exc)
    return None


def kubeconfig_dir_mode(directory: Path) -> int:
    """The mode `usable_kubeconfig_dir` holds `directory` at: 0700 for the
    directory $KUBE_AGENTS_KUBECONFIG_DIR names, else `KUBECONFIG_DIR_MODE`."""
    override = credential_proxy_client.kubeconfig_dir_override()
    if override is not None and Path(directory) == override:
        return credential_proxy_client.KUBECONFIG_OVERRIDE_DIR_MODE
    return KUBECONFIG_DIR_MODE


def usable_kubeconfig_dir(directory: Path) -> str | None:
    """`directory` at `KUBECONFIG_DIR_MODE`, owned by this uid or root: made
    fresh and chmodded (its missing ancestors keep the caller's umask);
    brought to the mode when this uid owns it at another, or kept at that
    mode, said on stderr, when the chmod fails and the directory is this
    uid's alone; moved aside and remade when it is another uid's, since this
    uid could not write into it. A note when none of that is possible,
    naming the owner. The directory $KUBE_AGENTS_KUBECONFIG_DIR names is held
    at `kubeconfig_dir_mode`'s 0700 instead."""
    wanted = kubeconfig_dir_mode(directory)
    euid = os.geteuid()
    if os.path.islink(directory):
        return KUBECONFIG_IS_SYMLINK_FORMAT.format(directory=directory)
    try:
        current = directory.stat()
    except FileNotFoundError:
        current = None
    except OSError as exc:
        # A parent this uid cannot search, or a file where the directory
        # should be: the note, as for every other refusal here.
        return f"{directory} could not be read ({exc})"
    if current is not None and current.st_uid != euid and euid != ROOT_UID:
        aside = directory.with_name(KUBECONFIG_UNUSABLE_FORMAT.format(name=directory.name, stamp=time.strftime(KUBECONFIG_STAMP_FORMAT, time.gmtime())))
        try:
            directory.rename(aside)
        except OSError as exc:
            if exc.errno not in KUBECONFIG_MOVED_BY_ANOTHER_ERRNOS:
                return f"{directory} is owned by uid {current.st_uid} and this run is uid {euid}; it could not be moved aside ({exc})"
            # Another thread or run moved it first: read what stands there
            # now (the winner's fresh directory, or nothing yet) and go on.
            try:
                current = directory.stat()
            except FileNotFoundError:
                current = None
            except OSError as read_exc:
                return f"{directory} could not be read ({read_exc})"
        else:
            log(f"{directory}: owned by uid {current.st_uid}, moved aside to {aside.name}; this run makes its own")
            current = None
    if current is None:
        # Made at the caller's umask and chmodded below: the umask is
        # process-wide, and a toggle here would race the other threads.
        try:
            directory.mkdir(parents=True, exist_ok=True)
            current = directory.stat()
        except OSError as exc:
            # A parent this uid cannot create in: the note, as the reporter's
            # copy of this rule and every other refusal here.
            return f"{directory} could not be made ({exc})"
    if (current.st_mode & KUBECONFIG_DIR_MODE_MASK) != wanted:
        # Through a descriptor opened without following, so a symlink swapped
        # in between the stat and here is refused rather than chased.
        try:
            opened = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            return f"{directory} could not be opened as a directory ({exc})"
        try:
            os.fchmod(opened, wanted)
        except OSError as exc:
            # Judged on the directory the descriptor holds, not the earlier stat.
            actual = os.fstat(opened)
            mode = actual.st_mode & KUBECONFIG_DIR_MODE_MASK
            private = actual.st_uid == euid and (mode & KUBECONFIG_DIR_OWNER_WRITE_SEARCH) == KUBECONFIG_DIR_OWNER_WRITE_SEARCH and not mode & KUBECONFIG_DIR_OTHERS_WRITE
            if not private:
                return f"{directory} is at mode {oct(mode)}, not {oct(wanted)}, and could not be changed ({exc})"
            # This uid's alone: closed to other uids as the rule asks, so
            # kept; refusing would read no cluster on every tick over such a
            # filesystem.
            log(KUBECONFIG_MODE_KEPT_FORMAT.format(directory=directory, mode=oct(mode), wanted=oct(wanted), error=exc))
        finally:
            os.close(opened)
    return None


def fetch_credentials(
    project: str, cluster: str, location: str, *, run: RunFn = default_run
) -> tuple[Path, Run]:
    """Isolated per-cluster kubeconfig — the collector's own copy of the
    convention every SOP already follows, so a parallel read of one cluster
    cannot answer with another's contents (a per-command `KUBECONFIG`,
    never `export`, which is exactly the shared state that would let
    two threads race each other's context).
    """
    kc = kubeconfig_path(project, cluster, location)
    argv = [
        "gcloud", "container", "clusters", "get-credentials", cluster,
        "--location", location, "--project", project,
    ]
    note = prepare_kubeconfig(kc)
    if note:
        # The directory is not this run's to write through: gcloud is not
        # run (a link the agent account planted would put a root-owned
        # kubeconfig wherever it points), and the refusal is the result,
        # as the retrospective's and the reporter's copies return it.
        log(f"{project}/{location}/{cluster}: {note}")
        return kc, Run(argv, KUBECONFIG_REFUSED_RC, "", note, 0.0)
    return kc, run(argv, env={**os.environ, "KUBECONFIG": str(kc)})


DUMP_COMMAND_KINDS = (
    "deployments,statefulsets,daemonsets,poddisruptionbudgets,horizontalpodautoscalers,services,limitranges"
    # `cronjobs,jobs` serve 3.12 alone. They are safe to add to the shared dump
    # because `normalize_workloads` filters on `WORKLOAD_KINDS`, so neither kind
    # reaches the workload set the other checks read -- and this dump has
    # exactly one caller, `_collect_obtainability`, so no other stream pays for
    # them either.
    ",cronjobs,jobs"
    # `endpointslices` serves 3.16 alone, and is here rather than as a second
    # read because it is the cheapest kind in this list: the controller writes
    # one small object per Service, so the dump grows by roughly what
    # `services` already costs. Pods would answer the same question and are
    # deliberately not dumped -- they are the largest kind in any cluster, and
    # 3.16 needs the endpoint count rather than the pods behind it.
    ",endpointslices"
    # `persistentvolumeclaims` serves 3.21 alone, and is the cheapest kind
    # here after `endpointslices`: a claim is a few hundred bytes of spec --
    # access modes, a storage class, a size -- and a cluster holds one per
    # volume rather than one per pod. It carries nothing from inside the
    # volume and no credential of any kind; a claim is a request for storage,
    # not the storage.
    ",persistentvolumeclaims"
    # `namespaces,nodes` serve 3.24 (untargeted-compute-class-workload) and 3.30
    # (missing-ephemeral-storage-limit); `nodes` and `daemonsets` also serve 3.27
    # (network-daemonset-missing-ccc-toleration), and `nodes` 3.31
    # (boot-disk-log-throughput) and 3.36 (heavy-list-caller, their addresses).
    ",namespaces,nodes"
    # `ingresses` serves 3.26 (ingress-gateway-healthcheck-mismatch).
    ",ingresses"
)

# How long a CronJob must have been firing without a success before 3.12 calls
# it chronically failing, measured as `lastScheduleTime - lastSuccessfulTime`.
#
# Both ends come out of the dump, so this check needs no clock -- which is why
# it is a gap between two recorded times rather than an age against `now`.
# A check whose verdict depends on when it ran cannot be reproduced from its
# own manifest, so a check reads the clock only where no second recorded time
# exists: 3.28 (how long a pull has failed, measured to its own read of the
# pods) and the compliance stream's certificate expiry.
#
# Deliberately not scaled to the schedule's period. The instinct is that a
# weekly CronJob should get a week of grace and an hourly one an hour, but that
# has it backwards: the rarer the schedule, the *more* a single failure costs,
# because the next attempt is a week away rather than sixty seconds. A flat
# floor gives an hourly job twenty-four consecutive failures before it is worth
# saying anything, and reports a weekly job the day after its one failure --
# which is the right answer in both directions. It also avoids parsing cron
# expressions, which this collector has no reason to learn.
STALE_SUCCESS_GAP_HOURS = 24
SECONDS_PER_HOUR = 3600
# Minutes, not hours, for the overlap check's excerpt: the schedules it can
# fire on are the ones whose period a run can outlast, and printing "0.1h"
# where a reader wants "6m" hides the comparison the finding is making.
SECONDS_PER_MINUTE = 60


def run_and_gate(
    argv: list[str],
    kubeconfig: Path,
    *,
    run: RunFn = default_run,
    timeout: int = DEFAULT_TIMEOUT_S,
) -> tuple[dict | None, Run]:
    """One collection command, behind a fail-closed gate.

    The gate is the ai-security SOP's pattern (its §2 manual fallback):
    a `kubectl`/`gcloud` that failed leaves empty or truncated output, and
    reading that as "nothing here" is indistinguishable from a genuinely
    empty result unless something checks the output is well-formed *before*
    any check trusts it. Returns `(parsed_json_or_None, command_run)` —
    `None` means the gate failed; the caller records that as
    `outcome: "gate-failed"` for the whole cluster, never as a shorter
    candidate list from the checks that happened to run first.

    A `kubectl get <kinds> ... -o json` list response gates on `.items`
    being a list; a `gcloud ... --format=json(...)` object response has no
    such envelope, so it gates on parsing as an object at all. Both share
    the same failure mode this function exists to catch: truncated or empty
    output, which the credential proxy's output cap makes a real possibility,
    not a theoretical one (the shim now exits 74 on a cut reply; an older one
    exited 0, and the gate holds either way). That cap is 8 MiB per stream
    as the operator deploys it, 4 MiB if `CREDENTIAL_PROXY_MAX_OUTPUT_BYTES`
    is unset; the multi-kind dumps that reached it are paged now
    (`paged_and_gate`), and the one-shot reads left here are small.
    """
    env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
    result = run(argv, env=env, timeout=timeout)
    if result.rc != 0 or not result.stdout.strip():
        return None, result
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, result
    if "get" in argv and isinstance(parsed, dict) and not isinstance(parsed.get("items"), list):
        return None, result
    if not isinstance(parsed, (dict, list)):
        return None, result
    return parsed, result


def paged_and_gate(kinds: str, kubeconfig: Path, *, run: RunFn = default_run, timeout: int = DEFAULT_TIMEOUT_S) -> tuple[dict | None, Run]:
    """`run_and_gate` for a multi-kind dump: the kinds (a kubectl kind list,
    `"deploy,sts,ds,cronjob,pod"`) read one at a time in pages through
    `collector_run.paged_dump`, so a cluster of a few hundred nodes no longer
    meets the credential proxy's output cap in one reply. The gate is the
    same one: `None` on any page that failed, was cut, or is not a list, never
    a shorter list from the pages that answered."""
    env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
    return paged_dump(kinds.split(","), run=run, env=env, timeout=timeout)


class GateFailure(Exception):
    """Raised by a stream's context builder when a required collection
    command fails its gate. `collect_cluster` turns this into
    `outcome: "gate-failed"` for the whole cluster — a stream that collects
    from several commands fails closed on any one of them, the same way a
    single-dump stream does; a partially-gated cluster is not a smaller
    success, it is the false-all-clear shape at a different scale."""


def dump_state(
    kubeconfig: Path, cluster: str, *, project: str = "", location: str = "", run: RunFn = default_run
) -> tuple[dict | None, Run, bool]:
    """`obtainability-audit`'s dump, behind the paged gate: `DUMP_COMMAND_KINDS`
    read one kind at a time (`paged_and_gate`), returned parsed. It used to be
    written to a `wra_state_<project>_<cluster>_<location>.json` scratch file
    and read straight back; nothing read the file after that, and a dump that
    exists only as the parsed dict costs no disk and leaves nothing behind.
    `cluster`, `project` and `location` are kept for the callers that name
    the read by them.
    """
    del cluster, project, location
    parsed, result = paged_and_gate(DUMP_COMMAND_KINDS, kubeconfig, run=run)
    return parsed, result, parsed is not None


def output_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# obtainability-audit: §3.1 `no-requests`, §3.2 `no-memory-limit`.
#
# Both are pure functions over the parsed dump — no subprocess, no cluster
# access — which is what "detection is code that happens to be written in
# prose" means concretely: everything below is a direct
# transcription of the SOP's "Flag when" / "Do NOT flag" prose, and it is
# exercised by golden-dump tests the prose alone could never have.
# --------------------------------------------------------------------------- #

WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
#: The group every kind in `WORKLOAD_KINDS` lives in. Named because a
#: `scaleTargetRef` is matched on it as well as on kind and name.
_WORKLOAD_API_VERSION = "apps/v1"
#: Kubernetes' own default when an HPA omits `minReplicas`. Named because an
#: absent floor and a floor of one are the same workload: `hpa-floors-at-one`
#: has to say which of the two it found, and `blocking-pdb` has to compare
#: against the same number either way.
DEFAULT_HPA_MIN_REPLICAS = 1
OPT_OUT_KEY = "kubeagents.x-k8s.io/reliability-audit"

# The owners S3 is entitled to defer to. Kind and API group both have to
# match: `Job` in `batch` is the built-in whose children S5 drops, while a
# `Job` some operator defines in its own group is a CRD wearing the name.
BUILTIN_OWNER_GROUPS = frozenset({"", "apps", "batch"})
BUILTIN_OWNER_KINDS = frozenset(WORKLOAD_KINDS) | {
    "ReplicaSet",
    "ReplicationController",
    "Job",
    "CronJob",
}


def _defers_to_owner(meta: dict) -> bool:
    """True when S3's promise — audit the owning controller instead — is one
    this audit can keep.

    S3 skips an owned workload on the grounds that its replica count, PDB, and
    probes belong to its controller rather than to a human. That holds for a
    built-in controller: the audit reads Deployments, StatefulSets, and
    DaemonSets directly, a ReplicaSet's own owner is one of those, and S5 puts
    Jobs and CronJobs out of scope outright. It does not hold for a CRD the
    audit never dumps. There the deferral has nowhere to defer to — the
    workload is dropped and the owner is never looked at either — so a real gap
    goes unreported forever instead of being reported against a better object.

    Across the sixteen clusters of this fleet, S3 as an unconditional
    `ownerReferences` test suppressed exactly one workload:
    `kubeagents-system/platform-agent-gateway`, owned by a `PlatformAgent`.
    That is the harness's own gateway, in the one namespace S1 deliberately
    keeps in scope so that the harness audits itself. The rule was costing
    nothing but its single counterexample, and the counterexample was the
    object the surrounding prose most wanted covered.
    """
    for ref in meta.get("ownerReferences") or []:
        api_version = str(ref.get("apiVersion", ""))
        # `apps/v1` → `apps`; `v1` and an absent apiVersion → the core group.
        group = api_version.rsplit("/", 1)[0] if "/" in api_version else ""
        if str(ref.get("kind", "")) in BUILTIN_OWNER_KINDS and group in BUILTIN_OWNER_GROUPS:
            return True
    return False


# The markers a reconciling controller stamps on an object it owns, and the
# phrase each one licenses. All three are set by the writer at apply time and
# read here off the same dump every check already runs on, so this costs no
# extra call.
#
# Helm 3 writes both halves of its pair on every object in a release, and the
# release namespace is not the object's -- cert-manager's Deployments live in
# `cert-manager` under a release of the same name, while the kube-agents chart
# installs into `kubeagents-system`. Argo CD's tracking id is
# `<application>:<group>/<Kind>:<namespace>/<name>`, so the Application name is
# the leading segment. `app.kubernetes.io/managed-by` is the fallback, and only
# the fallback: Helm sets it to the literal `Helm`, which names no release and
# is strictly worse than the annotation pair beside it.
_HELM_RELEASE_ANNOTATION = "meta.helm.sh/release-name"
_HELM_NAMESPACE_ANNOTATION = "meta.helm.sh/release-namespace"
_ARGOCD_TRACKING_ANNOTATION = "argocd.argoproj.io/tracking-id"
_MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
_HELM_MANAGED_BY = "helm"


def reconciler_of(meta: dict) -> str | None:
    """What continuously reasserts this object's spec, named, or None.

    The fact a `manual` remediation needs and never carried. A manual
    remediation is prose telling a reader to make a change by hand, and on an
    object some controller reconciles, the hand-made change is undone -- by the
    next `helm upgrade`, by Argo CD's next sync, by an operator within seconds.
    The ledger said none of that. On 2026-09-06, 23 of the fleet's 67
    workload-scoped findings were `manual` on a reconciled object: twelve under
    Argo CD, ten under Helm, and one -- `probes-liveness` on
    `Deployment/platform-agent-gateway` -- under the harness's own operator.
    Compliance's `podsecurity-gaps` finding on `Deployment/litellm` was the
    clearest of them, telling the reader the workload was "applied out-of-band"
    and to patch the Deployment directly, when it is a Helm release the
    kube-agents chart declares.

    Same defect 749f8304 fixed one layer down, where a `gcloud` remediation
    proposed a change Config Connector would revert. This is its Kubernetes
    half.

    Returns a noun phrase, not a slug, because the only consumer is a sentence.
    None means no marker was found -- an object applied with `kubectl apply -f`
    and reconciled by nobody, where a hand-applied change is exactly as durable
    as the finding implies.
    """
    annotations = meta.get("annotations") or {}
    release = str(annotations.get(_HELM_RELEASE_ANNOTATION) or "").strip()
    if release:
        namespace = str(annotations.get(_HELM_NAMESPACE_ANNOTATION) or "").strip()
        where = f" in {namespace}" if namespace else ""
        return f"the Helm release `{release}`{where}"
    tracking = str(annotations.get(_ARGOCD_TRACKING_ANNOTATION) or "").strip()
    if tracking:
        return f"the Argo CD Application `{tracking.split(':', 1)[0]}`"
    managed_by = str((meta.get("labels") or {}).get(_MANAGED_BY_LABEL) or "").strip()
    if managed_by and managed_by.lower() != _HELM_MANAGED_BY:
        return f"`{managed_by}`"
    return None


def release_of(meta: dict) -> dict | None:
    """The chart release holding this object, as data, or None.

    `reconciler_of` above answers the same question in prose, for a sentence in
    the finding. This answers it in the form `release_declaration_for` can look
    up: `{"namespace", "name", "application"}`, any of which may be `""`.

    The two markers are disjoint in practice and both are read. Helm's client
    writes `meta.helm.sh/release-{name,namespace}` when it installs, so those
    are what a `helm install` or a Flux-driven release leaves behind. Argo CD
    renders a chart with `helm template` and applies the output, which carries
    no such annotation -- the ownership marker is `argocd.argoproj.io/tracking-id`,
    whose leading segment is the Application name. A workload can carry both if
    Argo CD is driving Helm through a plugin, and then both keys are worth
    trying, so this returns whatever it finds rather than choosing.

    None means no marker at all: an object applied with `kubectl apply -f`,
    whose own manifest `workload_declarations` already resolves.
    """
    annotations = meta.get("annotations") or {}
    name = str(annotations.get(_HELM_RELEASE_ANNOTATION) or "").strip()
    namespace = str(annotations.get(_HELM_NAMESPACE_ANNOTATION) or "").strip()
    tracking = str(annotations.get(_ARGOCD_TRACKING_ANNOTATION) or "").strip()
    application = tracking.split(":", 1)[0].strip() if tracking else ""
    if not name and not application:
        return None
    return {"namespace": namespace, "name": name, "application": application}



def _opted_out(labels: dict, annotations: dict) -> bool:
    """S4: the object carries the reliability-audit opt-out as a label or annotation."""
    return labels.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE or annotations.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE

def normalize_workloads(dump: dict) -> list[dict]:
    """Every workload template surviving S1–S5, as `{kind, ns, name, spec}`.

    Templates, not live pods (`spec.template.spec`) — admission-time
    defaulting never reaches here, matching the SOP's own reason for reading
    templates over Pods.
    """
    out = []
    for item in dump.get("items", []) or []:
        if item.get("kind") not in WORKLOAD_KINDS:
            continue
        meta = item.get("metadata") or {}
        ns = meta.get("namespace", "")
        if _is_system_namespace(ns):  # S1
            continue
        labels = meta.get("labels") or {}
        annotations = meta.get("annotations") or {}
        if "addonmanager.kubernetes.io/mode" in labels:  # S2
            continue
        if _defers_to_owner(meta):  # S3
            continue
        if _opted_out(labels, annotations):  # S4
            continue
        spec = item.get("spec") or {}
        if spec.get("replicas") == 0:  # S5 (Job/CronJob ownership is covered by S3 above)
            continue
        template_meta = (spec.get("template") or {}).get("metadata") or {}
        template_spec = (spec.get("template") or {}).get("spec") or {}
        out.append(
            {
                "kind": item["kind"],
                "ns": ns,
                "name": meta.get("name", ""),
                "spec": spec,
                "template": template_spec,
                "pod_labels": template_meta.get("labels") or {},
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return out


def selector_matches(selector: dict, labels: dict) -> bool:
    """Kubernetes `LabelSelector` semantics: `matchLabels` (exact) and every
    `matchExpressions` term are ANDed together. An absent or empty selector
    matches every pod in the namespace — the exact footgun 3.3's remediation
    guards against emitting, not a bug to guard against here; callers that
    read a *live* selector into this function are the ones responsible for
    that check.
    """
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for expr in selector.get("matchExpressions") or []:
        if not isinstance(expr, dict):
            continue
        key, op, values = expr.get("key"), expr.get("operator"), expr.get("values") or []
        if op == "In" and labels.get(key) not in values:
            return False
        if op == "NotIn" and labels.get(key) in values:
            return False
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
    return True


def _by_namespace(dump: dict, kind: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for item in dump.get("items", []) or []:
        if item.get("kind") != kind:
            continue
        ns = (item.get("metadata") or {}).get("namespace", "")
        out.setdefault(ns, []).append(item)
    return out


def limitranges_by_namespace(dump: dict) -> dict[str, list[dict]]:
    return _by_namespace(dump, "LimitRange")


# The controllers a disruption budget can count, through their scale subresource.
SCALABLE_WORKLOAD_KINDS = ("Deployment", "StatefulSet")


def pod_templates_by_namespace(dump: dict) -> dict[str, list[dict]]:
    """Every pod template the dump holds, by namespace: `{kind, name, labels}`.

    Unfiltered, unlike `normalize_workloads`: the question it answers is which
    pods a selector would reach, and a system or opted-out workload's pods are
    reached all the same. A CronJob's template is its Job template's, and a Job
    a CronJob owns is left to that CronJob. Bare pods are not in this dump.
    """
    out: dict[str, list[dict]] = {}
    for item in dump.get("items", []) or []:
        kind = item.get("kind")
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        if kind == "CronJob":
            spec = (spec.get("jobTemplate") or {}).get("spec") or {}
        elif kind == "Job":
            if any(ref.get("kind") == "CronJob" for ref in meta.get("ownerReferences") or []):
                continue
        elif kind not in WORKLOAD_KINDS:
            continue
        labels = ((spec.get("template") or {}).get("metadata") or {}).get("labels") or {}
        out.setdefault(meta.get("namespace", ""), []).append(
            {"kind": kind, "name": meta.get("name", ""), "labels": labels}
        )
    return out


def pdbs_by_namespace(dump: dict) -> dict[str, list[dict]]:
    return _by_namespace(dump, "PodDisruptionBudget")


def services_by_namespace(dump: dict) -> dict[str, list[dict]]:
    return _by_namespace(dump, "Service")


def hpas_by_namespace(dump: dict) -> dict[str, list[dict]]:
    """Every HPA, owned ones included; see `_hpa_is_owned` for who skips them."""
    return _by_namespace(dump, "HorizontalPodAutoscaler")


def _hpa_is_owned(hpa: dict) -> bool:
    """An HPA carrying `ownerReferences`, KEDA's `ScaledObject` included.

    Skipped only by the checks that grade the HPA's own `min`/`max` or
    `behavior` (3.6, 3.22, 3.25): on an owned HPA those are a copy the operator
    writes from a CRD this audit cannot read, so grading them grades a
    projection. The checks
    that ask whether a workload is autoscaled at all (3.4, 3.5, 3.11) keep
    it -- a KEDA-scaled Deployment is autoscaled, and its floor is the one
    KEDA wrote. This is not `_defers_to_owner`: a workload owned by a CRD
    still answers for its own PDB and probe gaps.
    """
    return bool((hpa.get("metadata") or {}).get("ownerReferences"))


def workload_keys(dump: dict) -> set[tuple[str, str, str]]:
    """Every workload in the dump as `(ns, kind, name)`, suppressed or not.

    "Is this object this audit's business" and "does this object exist" are
    different questions, and `workloads` only answers the first. A check that
    reports a reference as broken is answering the second, so it has to read
    the dump rather than the audited set — otherwise opting a Deployment out of
    the audit is enough to make something else report it as missing.
    """
    return {
        ((item.get("metadata") or {}).get("namespace", ""), item["kind"], (item.get("metadata") or {}).get("name", ""))
        for item in dump.get("items", []) or []
        if item.get("kind") in WORKLOAD_KINDS
    }


def _is_excluded_object(item: dict, *, system_namespaces: bool = True) -> bool:
    """Standard S1 (system namespace), S2 (addon-managed), and S4 (opt-out) exclusions.

    `system_namespaces=False` leaves S1 out, for 3.27, the one check that reads
    an object its owner applies to `kube-system`.
    """
    meta = item.get("metadata") or {}
    if system_namespaces and _is_system_namespace(meta.get("namespace", "")):  # S1
        return True
    labels = meta.get("labels") or {}
    annotations = meta.get("annotations") or {}
    if ADDON_MANAGER_MODE_LABEL in labels:  # S2
        return True
    if labels.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE or annotations.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE:  # S4
        return True
    return False


def cronjobs_with_jobs(dump: dict) -> list[dict]:
    """Every non-system CronJob paired with the Jobs it still retains.

    Joined here rather than in the check because the join is the awkward part:
    a Job names its CronJob in `ownerReferences`, so the dump has to be walked
    once per CronJob to find them, and doing that inside the check would make
    it quadratic on a fleet where one namespace holds hundreds of Jobs.

    S1, S2 and S4 are applied here. S3 is not, because it would drop every
    CronJob in the fleet -- a CronJob is owned by nothing. Neither is S5, which
    exists to keep Jobs and CronJobs out of the *workload* checks and is
    exactly the exclusion 3.12 is written to reach past; the SOP says so under
    S5 rather than leaving a reader to infer it from this function.

    S4 matters more here than anywhere else in this file. Every other check in
    this audit reports a shape the operator can change, so an unwanted finding
    can be answered by fixing it. This one reports that a schedule is failing,
    and an operator who knows why and is not going to act -- a CronJob kept
    deliberately broken, one whose fix is waiting on something else -- has no
    way to make it stop except the opt-out label.
    """
    out = []
    for item in dump.get("items", []) or []:
        if item.get("kind") != "CronJob" or _is_excluded_object(item):
            continue
        meta = item.get("metadata") or {}
        ns = meta.get("namespace", "")
        name = meta.get("name", "")
        owned = [
            job
            for job in dump.get("items", []) or []
            if job.get("kind") == "Job"
            and (job.get("metadata") or {}).get("namespace", "") == ns
            and any(
                ref.get("kind") == "CronJob" and ref.get("name") == name
                for ref in ((job.get("metadata") or {}).get("ownerReferences") or [])
            )
        ]
        owned.sort(key=lambda job: (job.get("metadata") or {}).get("creationTimestamp", ""))
        out.append({"cronjob": item, "ns": ns, "name": name, "jobs": owned})
    return out


# Each EndpointSlice names the Service it belongs to in this label; it is how
# the controller groups slices, and it is the whole join.
ENDPOINTSLICE_SERVICE_LABEL = "kubernetes.io/service-name"

# A Service of one of these types has an address published outside the
# cluster, so one that resolves to nothing is a black hole something external
# is already pointed at rather than a broken in-cluster reference.
EXTERNAL_SERVICE_TYPES = frozenset({"LoadBalancer", "NodePort"})

# `ExternalName` is a DNS alias with no selector and no endpoints, so it is not
# a Service that can select nothing. Headless Services (`clusterIP: None`) are
# not excluded: they select pods and resolve to their addresses like any other,
# and a headless Service selecting nothing breaks its clients the same way.
EXTERNALNAME_SERVICE_TYPE = "ExternalName"

# `spec.type` defaults to this and is therefore usually unstated, so an excerpt
# that just echoed the field would read `type=None` on most Services.
DEFAULT_SERVICE_TYPE = "ClusterIP"

# The one `spec.type` that asks the cloud provider for a public address and a
# forwarding rule, which is the whole premise of `check_lb_world_open`.
SERVICE_TYPE_LOAD_BALANCER = "LoadBalancer"


def services_with_endpoints(dump: dict) -> list[dict]:
    """Every non-system, pod-selecting Service paired with what its
    EndpointSlices actually resolve to.

    EndpointSlice rather than the v1 Endpoints API, which is deprecated from
    Kubernetes 1.33 — a check written against a deprecated kind acquires an
    expiry date on the day it ships. Each slice names its Service in a label,
    so the join is a lookup rather than a walk of `subsets`.

    Joined here for the reason `cronjobs_with_jobs` is: done inside the check,
    the dump would be walked once per Service, which is quadratic in a
    namespace holding hundreds of them.

    Terminating endpoints are not counted. A pod being drained during a rollout
    is still listed in the slice, with `conditions.terminating` set, and
    counting it would make this check read a routine rollout as healthy at the
    exact moment it is not — and, worse, would let a Service that genuinely
    resolves to nothing look fine for as long as one old pod takes to go away.

    `resolved_ports` and `named_targets` serve §3.17 and answer a second
    question off the same join: which of this Service's ports the controller
    could actually resolve. A `targetPort` given as a name is resolved against
    the pod's declared `containerPort`s, and when no container declares that
    name the endpoint-slice controller drops the port from the slice entirely
    rather than writing it with a null number — so a service-port name missing
    from `resolved_ports` is the controller saying it could not resolve it. A
    numeric `targetPort` always resolves and is therefore not collected.

    S1, S2 and S4 are applied, as for CronJobs. S3 is not: an operator-owned
    Service black-holes traffic exactly like a hand-written one, and
    `reconciler` is what tells the reader the fix belongs in the operator's
    chart rather than in the cluster's tree. S5 has no meaning for a Service,
    which has no replicas — the workload behind it does, and that is
    `zeroed_by` below rather than an exclusion here.
    """
    slices_by_service: dict[tuple[str, str], list[dict]] = {}
    for item in dump.get("items", []) or []:
        if item.get("kind") != "EndpointSlice":
            continue
        meta = item.get("metadata") or {}
        owner = (meta.get("labels") or {}).get(ENDPOINTSLICE_SERVICE_LABEL)
        if not owner:
            continue
        slices_by_service.setdefault((meta.get("namespace", ""), owner), []).append(item)

    out = []
    for item in dump.get("items", []) or []:
        if item.get("kind") != "Service" or _is_excluded_object(item):
            continue
        meta = item.get("metadata") or {}
        ns = meta.get("namespace", "")
        spec = item.get("spec") or {}
        selector = spec.get("selector") or {}
        # No selector at all means the endpoints are managed by hand -- the
        # sanctioned way to point a Service at an address outside the cluster.
        # There is nothing to select, so nothing to select wrongly.
        if not selector or spec.get("type") == EXTERNALNAME_SERVICE_TYPE:
            continue
        name = meta.get("name", "")
        live = 0
        resolved: set[str] = set()
        endpoint_nodes: list[str] = []
        for slice_ in slices_by_service.get((ns, name), []):
            for endpoint in slice_.get("endpoints") or []:
                conditions = endpoint.get("conditions") or {}
                if conditions.get("terminating"):
                    continue
                live += 1
                # §3.19's evidence: where the scheduler actually put the pod.
                # `ready` is tri-state and absent means ready, so only an
                # explicit False is excluded. An endpoint with no `nodeName`
                # is not a pod on a node -- it is skipped rather than counted
                # as an unknown node, which would read as spread.
                if conditions.get("ready") is not False and endpoint.get("nodeName"):
                    endpoint_nodes.append(endpoint["nodeName"])
            for port in slice_.get("ports") or []:
                if port.get("port") is not None:
                    resolved.add(port.get("name") or "")
        named_targets = [
            (p.get("name") or "", p["targetPort"])
            for p in spec.get("ports") or []
            if isinstance(p.get("targetPort"), str)
        ]
        # Only walked where a named target went unresolved, which is rare —
        # otherwise every Service in the dump would pay for a second pass over
        # every workload in it.
        backend, declared = None, []
        if live and any(port not in resolved for port, _ in named_targets):
            backend, declared = _container_ports_behind(dump, ns, selector)
        out.append(
            {
                "service": item,
                "ns": ns,
                "name": name,
                "selector": selector,
                "endpoints": live,
                "zeroed_by": _selector_matches_a_zeroed_workload(dump, ns, selector),
                "resolved_ports": resolved,
                "named_targets": named_targets,
                "backend": backend,
                "declared_ports": declared,
                "endpoint_nodes": endpoint_nodes,
            }
        )
    return out


def nodes_named_by_endpoints(dump: dict) -> set[str]:
    """Every node any EndpointSlice in the cluster names.

    Nodes are not a kind this audit collects, so this is the only evidence in
    the dump that the cluster has more than one of them. §3.19 needs exactly
    that much and no more: a cluster whose slices never name a second node
    cannot be faulted for putting a workload's replicas together.

    System namespaces are deliberately included. The question is about the
    cluster, not about the audited workloads, and `kube-system`'s slices are
    usually the widest sample of nodes available here.
    """
    nodes: set[str] = set()
    for item in dump.get("items", []) or []:
        if item.get("kind") != "EndpointSlice":
            continue
        for endpoint in item.get("endpoints") or []:
            if endpoint.get("nodeName"):
                nodes.add(endpoint["nodeName"])
    return nodes


def zones_named_by_endpoints(dump: dict) -> set[str]:
    """Every failure-injection zone any EndpointSlice in the cluster names.

    Read for the same reason as the node set and from the same field family:
    `endpoints[].zone` is the node's `topology.kubernetes.io/zone` label,
    copied onto the slice by the endpoint controller. It answers the one
    question §3.19's remediation turns on that the node set cannot -- whether
    zone-keyed spreading can do anything here at all. On a zonal cluster every
    node shares one zone, so raising a zone-keyed constraint to
    `DoNotSchedule` leaves the skew at nought and changes no placement: the
    pull request merges, the finding survives, and the reviewer's trust is
    spent on a no-op. Same sampling rule as the node set -- system namespaces
    included, because the question is about the cluster.
    """
    zones: set[str] = set()
    for item in dump.get("items", []) or []:
        if item.get("kind") != "EndpointSlice":
            continue
        for endpoint in item.get("endpoints") or []:
            if endpoint.get("zone"):
                zones.add(endpoint["zone"])
    return zones


def _selector_matches_a_zeroed_workload(dump: dict, ns: str, selector: dict) -> str | None:
    """`Kind/name` of a workload this selector matches that is scaled to zero.

    A Service with no endpoints because its only backend is deliberately at
    `replicas: 0` is not broken, and this is the only way to tell that apart
    from a selector that matches nothing at all. It reads the dump rather than
    the audited workload set on purpose: S5 drops zeroed workloads from that
    set, so asking it would return nothing and every scaled-down Service in
    the fleet would be reported as a black hole.
    """
    for item in dump.get("items", []) or []:
        if item.get("kind") not in WORKLOAD_KINDS:
            continue
        meta = item.get("metadata") or {}
        if meta.get("namespace", "") != ns:
            continue
        spec = item.get("spec") or {}
        if spec.get("replicas") != 0:
            continue
        pod_labels = ((spec.get("template") or {}).get("metadata") or {}).get("labels") or {}
        if selector_matches({"matchLabels": selector}, pod_labels):
            return f"{item['kind']}/{meta.get('name', '')}"
    return None


def _container_ports_behind(dump: dict, ns: str, selector: dict) -> tuple[str | None, list[str]]:
    """The first workload this selector matches, and every container port it names.

    What the remediation needs: a Service asking for a `targetPort` no
    container declares is fixed by naming one that is declared, and this is
    where the candidate names come from. Unnamed ports are rendered as their
    number, because `targetPort: 8080` is as valid an answer as `targetPort:
    http` and a reader given only the named ones would think there were none.

    Reads the dump rather than the audited workload set for the reason
    `_selector_matches_a_zeroed_workload` does — the exclusions are about what
    is worth auditing, not about what is behind a Service.
    """
    for item in dump.get("items", []) or []:
        if item.get("kind") not in WORKLOAD_KINDS:
            continue
        meta = item.get("metadata") or {}
        if meta.get("namespace", "") != ns:
            continue
        template = (item.get("spec") or {}).get("template") or {}
        pod_labels = (template.get("metadata") or {}).get("labels") or {}
        if not selector_matches({"matchLabels": selector}, pod_labels):
            continue
        declared = []
        pod_spec = template.get("spec") or {}
        # Native sidecars serve ports like any other container, so a named
        # `targetPort` one of them declares is declared -- the same reading
        # `_effective_containers` gives the audited workloads.
        sidecars = [ic for ic in pod_spec.get("initContainers") or [] if ic.get("restartPolicy") == "Always"]
        for container in (pod_spec.get("containers") or []) + sidecars:
            for port in container.get("ports") or []:
                declared.append(port.get("name") or str(port.get("containerPort", "")))
        return f"{item['kind']}/{meta.get('name', '')}", declared
    return None, []


def claims_by_key(dump: dict) -> dict[tuple[str, str], dict]:
    """Every PersistentVolumeClaim in the dump, keyed `(namespace, name)`.

    Keyed rather than grouped by namespace, which is how every other kind here
    is indexed, because §3.21's read is always one exact claim: a pod names it
    in `volumes[].persistentVolumeClaim.claimName` and that name is
    namespace-local, so grouping would only make each read walk a list to find
    the single entry it already knows the name of.
    """
    return {
        (
            (item.get("metadata") or {}).get("namespace", ""),
            (item.get("metadata") or {}).get("name", ""),
        ): item
        for item in dump.get("items", []) or []
        if item.get("kind") == "PersistentVolumeClaim"
    }


def build_context(dump: dict, workloads: list[dict]) -> dict:
    nodes = [i for i in (dump.get("items") or []) if i.get("kind") == "Node"]
    return {
        "claims": claims_by_key(dump),
        "limitranges": limitranges_by_namespace(dump),
        "pdbs": pdbs_by_namespace(dump),
        "pod_templates": pod_templates_by_namespace(dump),
        "hpas": hpas_by_namespace(dump),
        "services": services_by_namespace(dump),
        "cronjobs": cronjobs_with_jobs(dump),
        "service_endpoints": services_with_endpoints(dump),
        "endpoint_nodes_seen": nodes_named_by_endpoints(dump),
        "endpoint_zones_seen": zones_named_by_endpoints(dump),
        "workloads": workloads,
        "workload_keys": workload_keys(dump),
        "compute_classes": [i for i in (dump.get("items") or []) if i.get("kind") == "ComputeClass"],
        "namespaces": [i for i in (dump.get("items") or []) if i.get("kind") == "Namespace"],
        "nodes": nodes,
        CONTEXT_DISK_PRESSURE_NODES: [n for n in nodes if isinstance(n, dict) and _node_has_disk_pressure(n)],
        "ingresses": [i for i in (dump.get("items") or []) if i.get("kind") == INGRESS_KIND],
        "http_routes": [i for i in (dump.get("items") or []) if i.get("kind") == HTTPROUTE_KIND],
        "backend_configs": [i for i in (dump.get("items") or []) if i.get("kind") == BACKEND_CONFIG_KIND],
        "health_check_policies": [i for i in (dump.get("items") or []) if i.get("kind") == HEALTH_CHECK_POLICY_KIND],
        "raw_workloads": [i for i in (dump.get("items") or []) if i.get("kind") in WORKLOAD_KINDS],
    }


def _selecting_services(workload: dict, context: dict) -> list[dict]:
    matched = []
    for svc in context["services"].get(workload["ns"], []):
        spec = svc.get("spec") or {}
        selector = spec.get("selector")
        if spec.get("type") == EXTERNALNAME_SERVICE_TYPE or not selector:
            continue
        if selector_matches({"matchLabels": selector}, workload["pod_labels"]):
            matched.append(svc)
    return matched


def _has_default(limitranges: dict, ns: str, field: str, resource: str) -> bool:
    """`field` is `"default"` (a limit) or `"defaultRequest"` (a request)."""
    for lr in limitranges.get(ns, []):
        for limit in (lr.get("spec") or {}).get("limits") or []:
            if resource in (limit.get(field) or {}):
                return True
    return False


def _effective_containers(workload: dict) -> list[dict]:
    """Regular containers plus native sidecars — `initContainers` with
    `restartPolicy: Always` count toward the pod's effective request, per
    §3.1. Plain init containers never do."""
    containers = list(workload["template"].get("containers") or [])
    for ic in workload["template"].get("initContainers") or []:
        if ic.get("restartPolicy") == "Always":
            containers.append(ic)
    return containers


_REQUEST_RESOURCES = ("cpu", "memory")

# §3.1's Impact, for the two arms where the sentence in `OBTAINABILITY_CHECKS`
# is false. That sentence ends "its pods are the first evicted under node
# pressure", which is a claim about QoS class, and only a BestEffort pod is
# first. §3.1 flags a container missing `cpu` *or* `memory`, so what it catches
# need not be BestEffort at all, and an owner told their pod goes first goes
# looking for a pressure event that reached it before it reached anything else.
#
# Note that the ubiquitous cpu-request-only workloads -- `kube-proxy`,
# `antrea-controller` -- are *not* what these arms are for, however often they
# get cited as the motivating case. They live in `kube-system`, S1 drops the
# namespace before `check_no_requests` ever runs, and no finding for either can
# exist. The arms serve user-namespace workloads in the same shape. All 7
# findings on this fleet are BestEffort, so neither arm has a live instance
# here; both were graded against the API server's own `status.qosClass`
# instead, over all 79 workloads on the host cluster.
#
# The sentence is two independent halves: what the missing requests cost, and
# what the pod's QoS class means. They vary separately -- a pod whose every
# missing request is limit-backed can still be Burstable because a *different*
# container declared a request and no ceiling -- so composing them is the only
# way each stays true. Deriving the class from the first half is what made the
# original single sentence wrong.
_QOS_BEST_EFFORT = "BestEffort"
_QOS_BURSTABLE = "Burstable"
_QOS_GUARANTEED = "Guaranteed"

# Scoped to a container, not to the pod. `unbacked_missing` is a union across
# containers, so a pod-level "sized without cpu or memory" is false as soon as
# a sibling declares one of them: two containers each limiting a different
# resource put both into the union while the pod is sized with both.
_IMPACT_UNRESERVED = (
    "{resources} goes unreserved on at least one container here, so the "
    "scheduler and cluster autoscaler size this cluster below the pod's real "
    "demand and that share of the cost cannot be attributed."
)
_IMPACT_CEILING_RESERVED = (
    "Every missing request is backed by a limit on the same container, so "
    "Kubernetes copies that limit into the request: the scheduler reserves this "
    "workload at its ceiling rather than at its steady-state size. The cost is "
    "bin-packing headroom held against a peak that may never arrive, and a "
    "reservation nobody wrote down and can review."
)
# Neither of these says "evicted first" or "evicted last by class", because the
# kubelet does not rank by class -- it sorts on whether usage exceeds requests,
# then Pod Priority, then usage relative to requests. Replacing one false
# eviction claim with another is the mistake this Impact already made once.
# §3.1's third arm. Named rather than left to `CheckSpec.impact` so the hit can
# set it like the other two: an arm that falls through to the table default is
# an arm `adopt_arm_impact` never sees, and the model is then free to publish a
# Burstable sentence over a BestEffort pod -- the exact substitution the two
# constants above exist to prevent. `OBTAINABILITY_CHECKS` points its table
# entry at this same string, so the fallback and the arm cannot drift apart.
_IMPACT_BEST_EFFORT = (
    "The scheduler and cluster autoscaler size this cluster as if this "
    "workload costs nothing; its pods are the first evicted under node "
    "pressure and its cost cannot be attributed."
)
_IMPACT_BY_QOS = {
    _QOS_GUARANTEED: (
        " Every container carries both limits with a request that matches, so "
        "the pod is Guaranteed: its usage cannot exceed its requests, which is "
        "the kubelet's first sort key under node pressure. It is in the last "
        "group evicted, not the first."
    ),
    _QOS_BURSTABLE: (
        " The pod is Burstable, not BestEffort. Eviction does not follow the "
        "class, though: the kubelet sorts on whether usage exceeds requests and "
        "then on Pod Priority, so a memory request left at zero puts a pod in "
        "the same first group as a BestEffort one, while an unreserved cpu "
        "request does not affect eviction at all."
    ),
}

# A quantity Kubernetes does not count: `0`, `0m`, `0Mi`, `0.0`. Anything that
# will not parse counts as non-zero -- a quantity this cannot read is far more
# likely to be a real reservation than a zero spelled strangely.
_QUANTITY_NUMBER = re.compile(r"^\s*([+-]?[0-9.]+)")


def _is_zero_quantity(quantity) -> bool:
    match = _QUANTITY_NUMBER.match(str(quantity))
    if not match:
        return False
    try:
        return float(match.group(1)) == 0.0
    except ValueError:
        return False


def _declared(resources: dict, field: str, resource: str) -> bool:
    """Whether `field` carries a countable quantity for `resource`.

    Kubernetes' QoS computation reads cpu and memory alone and skips any
    quantity that is not greater than zero, so `nvidia.com/gpu: 1`,
    `ephemeral-storage: 1Gi` and `cpu: 0` all leave a container silent.
    """
    quantity = (resources.get(field) or {}).get(resource)
    return quantity is not None and not _is_zero_quantity(quantity)


def _qos_containers(workload: dict) -> list[dict]:
    """Every container Kubernetes' QoS computation reads.

    Deliberately not `_effective_containers`. QoS iterates `spec.containers`
    and *all* of `spec.initContainers` with no `restartPolicy` filter, so a
    plain init container's requests decide the class even though they never
    count toward the pod's effective request — the two questions need two
    container sets, and reusing one for both is how the class came out wrong.
    Ephemeral containers are absent from both; upstream excludes them because
    they cannot declare resources.
    """
    template = workload["template"]
    return list(template.get("containers") or []) + list(template.get("initContainers") or [])


def _qos_class(containers: list[dict], limitranges: dict, namespace: str) -> str:
    """Kubernetes' QoS algorithm, read off the workload spec.

    Guaranteed needs every container to carry a `cpu` *and* a `memory` limit
    above zero with a request equal to it; an absent request is copied from the
    limit, so a container declaring limits alone qualifies. A pod where no
    container declares cpu or memory at all is BestEffort. Everything else is
    Burstable.

    Wrong in one direction on purpose. Two spellings of one quantity (`100m`
    and `0.1`) compare unequal, and a LimitRange `defaultRequest` can inject a
    request below the limit; both send the pod to Burstable. Burstable is the
    branch that claims the least, so an unmodelled shape landing there
    understates rather than misstates.
    """
    declares_compute = False
    guaranteed = True
    for container in containers:
        resources = container.get("resources") or {}
        for resource in _REQUEST_RESOURCES:
            has_request = _declared(resources, "requests", resource)
            has_limit = _declared(resources, "limits", resource)
            declares_compute = declares_compute or has_request or has_limit
            if not has_limit:
                guaranteed = False
            elif has_request:
                if resources["requests"][resource] != resources["limits"][resource]:
                    guaranteed = False
            elif _has_default(limitranges, namespace, "defaultRequest", resource):
                guaranteed = False
    if not declares_compute:
        return _QOS_BEST_EFFORT
    return _QOS_GUARANTEED if guaranteed else _QOS_BURSTABLE


def check_no_requests(workload: dict, context: dict) -> dict | None:
    limitranges = context["limitranges"]
    containers = _effective_containers(workload)
    missing_by_container = {}
    # Whether a limit already covers every request the check is about to report
    # missing. A property of the pod, not of one container, and half of the
    # Impact; the QoS class below is the other half.
    unbacked_missing: set[str] = set()
    for container in containers:
        resources = container.get("resources") or {}
        requests, limits = resources.get("requests") or {}, resources.get("limits") or {}
        missing = [
            resource
            for resource in _REQUEST_RESOURCES
            if resource not in requests
            and not _has_default(limitranges, workload["ns"], "defaultRequest", resource)
        ]
        # A limit with no request is not an unreserved resource: Kubernetes
        # copies the limit into the request before the scheduler sees the pod.
        # It stays a finding -- §3.1 wants the request declared, not inferred
        # from a ceiling -- but it is the opposite failure from an unreserved
        # one, so it must not draw the unreserved sentence.
        unbacked_missing |= {resource for resource in missing if resource not in limits}
        if missing:
            missing_by_container[container.get("name", "")] = missing
    if not missing_by_container:
        return None
    hit = {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": "; ".join(f"{c}: missing {','.join(m)}" for c, m in missing_by_container.items()),
    }
    qos = _qos_class(_qos_containers(workload), limitranges, workload["ns"])
    if qos == _QOS_BEST_EFFORT:
        # Same string the table carries, set here so this arm is flagged
        # authoritative like the other two rather than falling through.
        hit["impact"] = _IMPACT_BEST_EFFORT
        return hit
    if unbacked_missing:
        head = _IMPACT_UNRESERVED.format(resources=" or ".join(sorted(unbacked_missing)))
    else:
        head = _IMPACT_CEILING_RESERVED
    hit["impact"] = head + _IMPACT_BY_QOS[qos]
    return hit


# §3.2 has two arms and they point in opposite directions, because the kubelet
# ranks a memory-pressure eviction on whether usage exceeds the memory *request*
# -- never on the QoS class. An uncapped container that also declares no request
# exceeds zero on its first byte and sits in the first bucket from the start; an
# uncapped container with a request is in the last bucket until the leak passes
# that request. Only the second one shields itself at the neighbours' expense,
# and it is the first that every live finding is.
#
# kubernetes.io contradicts itself here -- `pod-qos.md` still says Burstable pods
# "are evicted only after all BestEffort Pods are evicted", which upstream issue
# #129759 has open against the code -- so both arms name the sort keys rather
# than asserting an order a reader can find an official page against.
_IMPACT_NO_LIMIT_UNREQUESTED = (
    "Nothing caps memory here and no memory request is declared either, so a "
    "leak makes this workload the node's first casualty rather than its "
    "neighbours'. The kubelet ranks memory-pressure eviction by whether usage "
    "exceeds the memory request, then by Pod Priority, then by how far usage "
    "sits above that request — never by QoS class — so a request of zero puts "
    "this pod in the first group from its first byte, and at equal priority the "
    "leak ranks it ahead of the BestEffort pods beside it. The kernel's OOM "
    "killer is a separate mechanism that can fire before the kubelet reacts, "
    "and it scores these containers at the top of its range too."
)
_IMPACT_NO_LIMIT_REQUESTED = (
    "Nothing caps memory here, so a leak grows until the node is under "
    "pressure, and up to the declared request the kubelet does evict "
    "co-located workloads first. Past that request this pod joins the group "
    "evicted first, ranked by how far its usage exceeds it. The kernel's OOM "
    "killer scores a container down in proportion to its memory request, so "
    "the larger the request the more of the node a leak here can take before "
    "the kernel picks it over a neighbour."
)


def check_no_memory_limit(workload: dict, context: dict) -> dict | None:
    limitranges = context["limitranges"]
    missing, unrequested, requested = [], [], []
    for container in workload["template"].get("containers") or []:
        resources = container.get("resources") or {}
        if "memory" in (resources.get("limits") or {}):
            continue
        name = container.get("name", "")
        missing.append(name)
        # Key presence decides whether the limit is missing, matching §3.1's
        # reading of the manifest; the request is read with `_declared`
        # instead, because the arm turns on the quantity the eviction ranking
        # subtracts and `requests.memory: 0` is a request of zero. A LimitRange
        # `defaultRequest` counts: it is injected before the scheduler sees the
        # pod, so the ranking reads it even though the manifest is silent.
        if _declared(resources, "requests", "memory") or _has_default(
            limitranges, workload["ns"], "defaultRequest", "memory"
        ):
            requested.append(name)
        else:
            unrequested.append(name)
    if not missing or _has_default(limitranges, workload["ns"], "default", "memory"):
        return None
    if unrequested and requested:
        impact = (
            f"{', '.join(unrequested)}: {_IMPACT_NO_LIMIT_UNREQUESTED} "
            f"{', '.join(requested)}: {_IMPACT_NO_LIMIT_REQUESTED}"
        )
    else:
        impact = _IMPACT_NO_LIMIT_UNREQUESTED if unrequested else _IMPACT_NO_LIMIT_REQUESTED
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": f"containers missing a memory limit: {', '.join(missing)}",
        "impact": impact,
    }


def check_no_pdb(workload: dict, context: dict) -> dict | None:
    if workload["kind"] == "DaemonSet":
        return None
    replicas = workload["spec"].get("replicas", 1) or 1
    if replicas < 2:
        return None
    for pdb in context["pdbs"].get(workload["ns"], []):
        # A null selector selects nothing in policy/v1; only `{}` selects all.
        selector = (pdb.get("spec") or {}).get("selector")
        if selector is not None and selector_matches(selector, workload["pod_labels"]):
            return None
    hit = {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": f"replicas={replicas}, no PodDisruptionBudget matches this workload's pod labels",
        # The names a new budget must not take in this namespace.
        "namespace_pdbs": sorted(
            str((pdb.get("metadata") or {}).get("name") or "") for pdb in context["pdbs"].get(workload["ns"], [])
        ),
    }
    # The fix's selector is this one verbatim (SOP §3.3), so `finish` can write
    # the PodDisruptionBudget when the worker did not -- but only where it
    # reaches no other controller's pods: a `maxUnavailable` budget over pods
    # with no scale subresource behind them permits no evictions at all.
    selector = workload["spec"].get("selector")
    if isinstance(selector, dict):
        shared = sorted(
            f"{template['kind']}/{template['name']}"
            for template in context.get("pod_templates", {}).get(workload["ns"], [])
            if (template["kind"], template["name"]) != (workload["kind"], workload["name"])
            and selector_matches(selector, template["labels"])
        )
        unscalable = [name for name in shared if name.partition("/")[0] not in SCALABLE_WORKLOAD_KINDS]
        if unscalable:
            # Said on the candidate, so `finish` does not then ask the worker
            # for a budget SOP §3.4 says must not exist.
            hit["pod_selector_withheld"] = (
                f"the workload's selector also reaches {', '.join(unscalable)}'s pods, which no "
                "scale subresource counts, so a budget over them permits no evictions"
            )
        elif not shared:
            # Shared only with another scalable workload, the budget is valid
            # but spans both: the worker decides, so nothing is attached.
            hit["pod_selector"] = selector
    return hit


def _hpa_targeting(workload: dict, context: dict) -> dict | None:
    """The HorizontalPodAutoscaler that owns this workload's replica count.

    Four checks need this and each used to spell it out: `no-hpa` to stay quiet
    where one exists, `single-replica` to stay quiet for the same reason,
    `hpa-floors-at-one` to fire, and `blocking-pdb` to learn how far down the
    replica count it is comparing against can actually go. The match is on
    `scaleTargetRef`, which carries `apiVersion` as well as `kind` and `name` --
    a custom resource can be named `Deployment` in another group, and it is not
    this one.
    """
    for hpa in context["hpas"].get(workload["ns"], []):
        target = (hpa.get("spec") or {}).get("scaleTargetRef") or {}
        if (
            target.get("apiVersion") == _WORKLOAD_API_VERSION
            and target.get("kind") == workload["kind"]
            and target.get("name") == workload["name"]
        ):
            return hpa
    return None


#: Suffix marking a Kubernetes `IntOrString` as a percentage, and the scale it
#: is a percentage of. Named because `blocking-pdb` both tests for the suffix
#: and divides by the scale, and the two have to agree about which spelling of
#: `minAvailable` it is resolving.
PDB_PERCENT_SUFFIX = "%"
PDB_PERCENT_SCALE = 100


def _percent_value(quantity) -> int | None:
    """The number in a `"75%"`-shaped `IntOrString`, or None for anything else.

    Kubernetes restricts the percentage form to whole numbers, so a value that
    does not parse as one is not a percentage the apiserver would have accepted
    and is left to the integer arm.
    """
    if not isinstance(quantity, str) or not quantity.endswith(PDB_PERCENT_SUFFIX):
        return None
    try:
        return int(quantity[: -len(PDB_PERCENT_SUFFIX)])
    except ValueError:
        return None


def check_blocking_pdb(context: dict) -> list[dict]:
    """Cluster-scoped: iterates PDBs, not workloads, because the finding is
    about the PDB's own shape. A PDB matching no workload (orphaned) or a
    workload scaled to zero is deliberately left unreported here — the SOP
    rates the first `minor` at most and the second not at all, and this
    conversion covers the `critical` drain-blocking case, not every PDB
    config-rot shape. Multi-match (more than one workload sharing a PDB's
    selector) is measured against every matched workload's pods together,
    as the disruption controller counts them, and reported against the first.

    Where an HPA owns the matched workload's replica count, the comparison is
    against the autoscaler's floor rather than `spec.replicas`. That field is a
    snapshot of what the autoscaler wanted when the audit read it, so comparing
    against it answers "is the drain blocked at this instant" when the question
    is "can this pair of manifests block a drain at all" — and the instant an
    audit reads is the middle of the working day, while the drain that has to
    succeed is the 03:00 node upgrade, at the floor. `hpa-floors-at-one` makes
    the same correction to `single-replica`; both are the same mistake about
    the same field.

    A percentage `minAvailable` is resolved rather than compared literally.
    Kubernetes computes `desiredHealthy = ceil(pct * expectedCount)`, so
    `minAvailable: "75%"` over three replicas is a desiredHealthy of three and
    zero permitted evictions -- the identical hard block that `minAvailable: 3`
    produces, written in the spelling people reach for precisely because it
    looks proportional and therefore safe. Every percentage over a floor of one
    resolves the same way, since `ceil` of any non-zero fraction of one is one.
    `"100%"` used to be special-cased here and is now just the case where the
    arithmetic is obvious.
    """
    hits = []
    for ns, pdbs in context["pdbs"].items():
        # S1, stated here rather than relied on. `normalize_workloads` already
        # drops system-namespace workloads, and a PDB only matches a workload in
        # its own namespace, so nothing in `kube-system` or `gke-managed-*`
        # reaches the report either way. What this line adds is the reason --
        # a blocking PDB there really does wedge every drain and is still not
        # the operator's to edit, so a `critical` naming it is a finding nobody
        # can close -- and an exit before the selector scan, which the
        # GKE-written PDBs that dominate the population would otherwise walk
        # every workload for.
        if _is_system_namespace(ns):
            continue
        for pdb in pdbs:
            spec = pdb.get("spec") or {}
            meta = pdb.get("metadata") or {}
            name = meta.get("name", "")
            # S2 against the PDB's own labels, which nothing else here checks:
            # `normalize_workloads` reads the labels on the workload, and an
            # addon's PDB over an ordinary workload carries the marker on the
            # PDB alone.
            if "addonmanager.kubernetes.io/mode" in (meta.get("labels") or {}):
                continue
            max_unavailable, min_available = spec.get("maxUnavailable"), spec.get("minAvailable")
            selector = spec.get("selector")
            if selector is None:
                continue  # selects no pods in policy/v1, so it blocks nothing
            # Every workload the selector reaches, not the first: the
            # disruption controller counts every pod the PDB selects, so two
            # Deployments of two under one `minAvailable: 2` leave two
            # evictions, not none.
            # DaemonSets left out, as `check_no_pdb` leaves them: `kubectl
            # drain --ignore-daemonsets` and the node-pool upgrade path delete
            # their pods rather than evict them, so no budget over only those wedges a
            # drain -- and with no `replicas`, one pod read as the whole floor.
            # That leaves them out of the report, not out of the decision; see
            # `unscalable` below for a budget that selects both.
            selected = [
                wl for wl in context["workloads"] if wl["ns"] == ns and selector_matches(selector, wl["pod_labels"])
            ]
            matches = [wl for wl in selected if wl["kind"] != "DaemonSet"]
            # A DaemonSet beside a scalable workload is out of the report but
            # not out of the arithmetic: the disruption controller counts its
            # pods toward the floor, and they are slack. Its pod count is one
            # per eligible node, which nothing read here records, so the floor
            # is unknown and the integer `minAvailable` arm is undecided. The
            # other two spellings are decided the other way: `maxUnavailable`
            # and a percentage `minAvailable` need every selected pod's
            # controller to expose a scale subresource to compute the expected
            # count, a DaemonSet has none, and the controller then permits no
            # evictions at all.
            daemonset_selected = len(matches) != len(selected)
            unscalable = daemonset_selected and (max_unavailable is not None or _percent_value(min_available) is not None)
            matched = matches[0] if matches else None
            replicas = sum(wl["spec"].get("replicas", 1) or 1 for wl in matches) if matches else None
            hpa = _hpa_targeting(matched, context) if len(matches) == 1 else None
            # The lowest replica count nothing has to happen for the workloads
            # to reach. Without an autoscaler that is the declared count; with
            # one it is the floor, and the declared count is a reading rather
            # than a decision.
            floor = 0
            for wl in matches:
                wl_hpa = _hpa_targeting(wl, context)
                if wl_hpa is None:
                    floor += wl["spec"].get("replicas", 1) or 1
                else:
                    declared_floor = (wl_hpa.get("spec") or {}).get("minReplicas")
                    floor += DEFAULT_HPA_MIN_REPLICAS if declared_floor is None else declared_floor
            floor = floor if matches else None
            percent = _percent_value(min_available)
            # What the disruption controller will require to be up, for the
            # percentage spelling only -- the integer spelling is already the
            # number, and `maxUnavailable` is a different computation the two
            # unconditional arms below cover between them.
            desired_healthy = (
                math.ceil(percent * floor / PDB_PERCENT_SCALE)
                if percent is not None and floor
                else None
            )
            blocking = max_unavailable in (0, "0%") or unscalable
            if matched is not None and not daemonset_selected:
                if isinstance(min_available, int) and min_available >= floor:
                    blocking = True
                if desired_healthy is not None and desired_healthy >= floor:
                    blocking = True
            if not blocking or matched is None or replicas == 0:
                continue
            scale = f"replicas={replicas}"
            if len(matches) > 1:
                scale = (
                    "with " + ", ".join(wl["kind"] + "/" + wl["name"] for wl in matches[1:]) + "; "
                    f"{floor} pods selected at the floor"
                )
            elif hpa is not None:
                scale = (
                    f"replicas={replicas} now, but scaled by "
                    f"HorizontalPodAutoscaler/{(hpa.get('metadata') or {}).get('name', '')} "
                    f"with minReplicas {floor}, which is the count the eviction API "
                    f"has to satisfy this budget at"
                )
            arithmetic = ""
            if unscalable:
                arithmetic = (
                    f"; also selects DaemonSet {', '.join(wl['name'] for wl in selected if wl['kind'] == 'DaemonSet')}, "
                    f"which has no scale subresource, so the disruption controller cannot count "
                    f"the expected pods for this spelling and permits no evictions"
                )
            elif desired_healthy is not None:
                arithmetic = (
                    f"; minAvailable {min_available} of {floor} resolves to "
                    f"desiredHealthy {desired_healthy}, leaving "
                    f"{max(floor - desired_healthy, 0)} evictions permitted at the floor"
                )
            hits.append(
                {
                    "namespace": ns,
                    "object": f"PodDisruptionBudget/{name}",
                    "excerpt": f"maxUnavailable={max_unavailable!r} minAvailable={min_available!r} "
                    f"against {matched['kind']}/{matched['name']} ({scale}){arithmetic}",
                    # The PDB's own reconciler, not the matched workload's. The
                    # finding is about the PDB's shape and the fix edits the PDB,
                    # so a note naming what holds the Deployment would send the
                    # reader to the wrong chart.
                    "reconciler": reconciler_of(meta),
                    "release": release_of(meta),
                }
            )
    return hits


#: Fewest budgets over one workload that the eviction subresource refuses. One
#: is the norm; two is the outage. Named because the check tests for it and the
#: excerpt reports the count, and the two have to mean the same thing.
PDB_OVERLAP_MINIMUM = 2

_IMPACT_PDB_OVERLAPPING = (
    "The eviction API refuses every pod covered by more than one "
    "PodDisruptionBudget, so node-pool upgrades, node auto-repair and "
    "autoscaler scale-down all stall on this workload until one budget is "
    "removed -- and the budget the disruption controller is keeping current "
    "goes on reporting disruptions allowed while it happens."
)


def check_pdb_overlapping(context: dict) -> list[dict]:
    """Cluster-scoped: a workload whose pods more than one PDB selects.

    A second budget over the same pods is not additive protection, which is
    what it looks like and why nobody removes it. `Eviction` on a pod matched
    by two PDBs returns 500 -- `This pod has more than one PodDisruptionBudget,
    which the eviction subresource does not support` -- so `kubectl drain`,
    node-pool upgrades, auto-repair and scale-down all stop there. It is the
    same outage `blocking-pdb` reports and it hides better: the disruption
    controller picks one of the covering budgets per pod, arbitrarily, and only
    that one is woken by the pod's events, so it goes on reporting a healthy
    `status.disruptionsAllowed` while every eviction fails. The others freeze at
    whatever they last computed. Neither number answers the question, which is
    why the check counts budgets rather than reading either one's status.

    Anchored on workloads rather than on budgets, which decides two things.
    `normalize_workloads` has already applied S1-S5, so the system namespaces
    where GKE's own budgets overlap each other cost nothing and report nothing.
    And the object named is the workload, not either budget: which of the two
    should go is a judgement -- a chart's PDB beside a hand-written one, or one
    broad budget catching a workload it was never meant to cover -- and naming
    a budget would also make the finding id depend on which one sorted first,
    so a run where that order changed would read as one finding resolving and
    another appearing. 3.23 tells the model how to choose and §4 already
    permits a remediation to edit a manifest other than the object it names.

    S2 does *not* exclude a budget from the count. An addon-managed PDB
    overlapping a user's is the most likely way a real fleet reaches this
    state, and the eviction API does not care who wrote either one; suppressing
    the addon's half would hide the finding whose fix -- narrow the user's
    budget -- is the most clearly correct one there is. What S2 does is
    suppress the finding where *every* covering budget is addon-managed, since
    that is a drain block nobody can close, the reason 3.6 records.
    """
    hits = []
    for workload in context["workloads"]:
        covering = []
        for pdb in context["pdbs"].get(workload["ns"], []):
            # `policy/v1` splits the two spellings `selector_matches` collapses:
            # an *empty* selector matches every pod in the namespace, an absent
            # or null one matches none. Reading a missing selector as a match
            # would make every workload in a namespace holding one budget look
            # doubly covered.
            selector = (pdb.get("spec") or {}).get("selector")
            if selector is None or not selector_matches(selector, workload["pod_labels"]):
                continue
            covering.append(pdb)
        if len(covering) < PDB_OVERLAP_MINIMUM:
            continue
        addon = [
            (p.get("metadata") or {}).get("name", "")
            for p in covering
            if "addonmanager.kubernetes.io/mode" in ((p.get("metadata") or {}).get("labels") or {})
        ]
        if len(addon) == len(covering):
            continue
        names = sorted((p.get("metadata") or {}).get("name", "") for p in covering)
        note = f"; {', '.join(sorted(addon))} is addon-managed and not the operator's to edit" if addon else ""
        hits.append(
            {
                "namespace": workload["ns"],
                "object": f"{workload['kind']}/{workload['name']}",
                "excerpt": f"pods labelled {workload['pod_labels']} are selected by "
                f"{len(covering)} PodDisruptionBudgets: {', '.join(names)}{note}",
                "reconciler": workload.get("reconciler"),
                "release": workload.get("release"),
            }
        )
    return hits


def check_no_hpa(workload: dict, context: dict) -> dict | None:
    if workload["kind"] != "Deployment":
        return None
    replicas = workload["spec"].get("replicas", 1) or 1
    if replicas < 3:
        return None
    if _hpa_targeting(workload, context):
        return None
    return {
        "object": f"Deployment/{workload['name']}",
        "excerpt": f"replicas={replicas}, no HorizontalPodAutoscaler targets this Deployment",
    }


def _hpa_able_to_scale(hpa: dict) -> bool:
    """Whether the HPA controller reports it resolved its target.

    `AbleToScale=True` means the controller read the target's scale
    subresource, so a target missing from the dump is the dump's gap, not the
    cluster's. An absent condition -- an HPA too new to have one -- does not
    count as True.
    """
    return any(
        cond.get("type") == "AbleToScale" and cond.get("status") == "True"
        for cond in (hpa.get("status") or {}).get("conditions") or []
    )


def check_hpa_cannot_scale(context: dict) -> list[dict]:
    """Cluster-scoped: two independent flag conditions on the HPA itself,
    (a) `major` — pinned (`minReplicas == maxReplicas`) and (b) `minor` —
    dangling (target absent from the dump). Severity rides on the hit, not
    the check table default, because the two sub-cases disagree.

    Walks a `*_by_namespace` map with no workload to anchor it, so S1 and S2
    have to be applied here rather than inherited. `check_no_hpa` reads
    `context["hpas"]` under a workload's own namespace and gets them for free;
    `check_blocking_pdb` inherits S1 the same way, through the matched workload,
    and applies S2 to the budget's own labels because an addon can mark the PDB
    and not the Deployment. This one inherited neither, and GKE makes that
    expensive: `kube-state-metrics` lives in
    `gke-managed-cim` and `opentelemetry-collector` in `gke-managed-otel`, S1
    keeps their StatefulSet and Deployment out of `workloads`, and their HPAs
    then read as pointing at objects that do not exist. That was 17 `minor`
    findings across a 16-cluster fleet — one per cluster — about resources
    Google owns and the operator cannot edit.

    Dangling resolves against `workload_keys` rather than `workloads` for the
    other half of the same mistake: the target of a *user* HPA can leave the
    audited set by being exempted (S4) or scaled to zero (S5) while plainly
    still existing, and "scaleTargetRef … not found" is a claim about the
    cluster, not about this audit's roster.
    """
    known = context["workload_keys"]
    hits = []
    for ns, hpas in context["hpas"].items():
        if _is_system_namespace(ns):  # S1
            continue
        for hpa in hpas:
            meta = hpa.get("metadata") or {}
            if "addonmanager.kubernetes.io/mode" in (meta.get("labels") or {}):  # S2
                continue
            if _hpa_is_owned(hpa):
                continue
            name = meta.get("name", "")
            reconciler = reconciler_of(meta)
            spec = hpa.get("spec") or {}
            min_r, max_r = spec.get("minReplicas"), spec.get("maxReplicas")
            target = spec.get("scaleTargetRef") or {}
            if min_r is not None and min_r == max_r:
                hits.append(
                    {
                        "namespace": ns,
                        "object": f"HorizontalPodAutoscaler/{name}",
                        "excerpt": f"minReplicas == maxReplicas == {min_r}; autoscaling is cosmetic",
                        "severity": "major",
                        "reconciler": reconciler,
                        "release": release_of(meta),
                    }
                )
                continue
            target_key = (ns, target.get("kind"), target.get("name"))
            if (
                target.get("kind") in ("Deployment", "StatefulSet")
                and target.get("apiVersion") == _WORKLOAD_API_VERSION
                and target_key not in known
                and not _hpa_able_to_scale(hpa)
            ):
                hits.append(
                    {
                        "namespace": ns,
                        "object": f"HorizontalPodAutoscaler/{name}",
                        "excerpt": f"scaleTargetRef {target.get('kind')}/{target.get('name')} not found",
                        "severity": "minor",
                        "reconciler": reconciler,
                        "release": release_of(meta),
                    }
                )
    return hits


#: The floor `hpa-floors-at-one` asks for. Two is the smallest number at which
#: a rollout, a drain, or a preemption leaves something serving, and asking for
#: more would be a capacity opinion this check has no basis for.
HPA_FLOOR_TARGET_REPLICAS = 2


def check_hpa_floors_at_one(context: dict) -> list[dict]:
    """A Service-backed workload whose autoscaler is allowed to reach one pod.

    §3.11 asks whether a Deployment declares one replica. That is the right
    question for a workload whose replica count is a written-down number, and
    the wrong one for a workload whose replica count an HPA rewrites all day:
    `spec.replicas` in the dump is whatever the autoscaler happened to want at
    the moment the audit read it. An audit that fires at 06:50 UTC sees three
    replicas and says nothing; the rollout at 03:00 sees one and drops every
    request. The floor is the durable fact and the instantaneous count is not,
    so this check reads `minReplicas` and ignores `spec.replicas` entirely.

    The floor being one is also the case where the usual objection to §3.11's
    finding does not apply. There the answer is `manual` because going HA
    "touches leader election, session handling, and storage" -- true of a
    workload nobody has ever run two copies of. An HPA with `maxReplicas` above
    one is the owner's own written statement that a controller may run several
    copies concurrently with no human in the loop, so those three questions
    were settled before this check looked. Raising the *floor* asks strictly
    less of the workload than the ceiling it already carries, which is what
    makes this a one-line manifest change rather than guidance.

    The finding names the HPA and not the workload, so §4's declaration rule
    resolves the file the fix actually edits. Editing `spec.replicas` on the
    Deployment instead is the trap: the autoscaler writes that field, and a
    pull request setting it to two merges, reconciles, and is undone on the
    next HPA sync.
    """
    workloads = {(w["ns"], w["kind"], w["name"]): w for w in context["workloads"]}
    hits = []
    for ns, hpas in context["hpas"].items():
        if _is_system_namespace(ns):  # S1
            continue
        for hpa in hpas:
            meta = hpa.get("metadata") or {}
            if "addonmanager.kubernetes.io/mode" in (meta.get("labels") or {}):  # S2
                continue
            if _hpa_is_owned(hpa):
                continue
            spec = hpa.get("spec") or {}
            floor = spec.get("minReplicas")
            floor = DEFAULT_HPA_MIN_REPLICAS if floor is None else floor
            if floor != DEFAULT_HPA_MIN_REPLICAS:
                continue
            # `hpa-cannot-scale` owns a ceiling of one, at `major`, and calls
            # it cosmetic autoscaling. Raising the floor to two there would
            # ask for a floor above the ceiling, which the API rejects.
            if (spec.get("maxReplicas") or 0) < HPA_FLOOR_TARGET_REPLICAS:
                continue
            target = spec.get("scaleTargetRef") or {}
            workload = workloads.get((ns, target.get("kind"), target.get("name")))
            # Absent from the audited set means exempted (S4), scaled to zero
            # (S5), or genuinely gone -- and the last of those is
            # `hpa-cannot-scale`'s dangling arm, not this finding.
            if workload is None or target.get("apiVersion") != _WORKLOAD_API_VERSION:
                continue
            # §3.11's reason, and it bites harder here: `Recreate` says two
            # copies must never run at once, which an HPA above one already
            # contradicts. Reporting a floor on top of that would be the third
            # opinion about a workload whose owner needs to settle the first two.
            if (workload["spec"].get("strategy") or {}).get("type") == "Recreate":
                continue
            services = _selecting_services(workload, context)
            if not services:
                continue
            declared = "" if spec.get("minReplicas") is not None else " (unset, so the API default)"
            hits.append(
                {
                    "namespace": ns,
                    "object": f"HorizontalPodAutoscaler/{meta.get('name', '')}",
                    "excerpt": (
                        f"minReplicas {floor}{declared}, maxReplicas {spec.get('maxReplicas')}, "
                        f"scaling {workload['kind']}/{workload['name']}; at the floor that "
                        f"workload is a single pod, whatever spec.replicas reads now "
                        f"({workload['spec'].get('replicas', DEFAULT_HPA_MIN_REPLICAS)})\n"
                        f"{_exposure_line(services)}"
                    ),
                    "reconciler": reconciler_of(meta),
                    "release": release_of(meta),
                }
            )
    return hits


def _scaledown_policy_is_aggressive(policy: object) -> bool:
    """Whether one `HPAScalingPolicy` removes at least half the replicas in a period."""
    if not isinstance(policy, dict):
        return False
    if policy.get("type") != HPA_POLICY_TYPE_PERCENT:
        return False
    value = policy.get("value")
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return value >= HPA_AGGRESSIVE_SCALEDOWN_PERCENT_FLOOR


def check_hpa_aggressive_scaledown(context: dict) -> list[dict]:
    """§3.25 -- an HPA whose `behavior.scaleDown` sets `stabilizationWindowSeconds`
    below 60 with an aggressive `Percent` scale-down policy on a workload whose
    containers declare no `lifecycle.preStop` hook.

    Kubernetes defaults `behavior.scaleDown.stabilizationWindowSeconds` to 300
    seconds and `policies` to 100% per 15 seconds under `selectPolicy: Max`.
    With the 300-second window intact, that default policy waits out post-burst
    dips; overriding `stabilizationWindowSeconds` below 60 exposes the 100%
    step immediately when metrics fall, and a target container with no
    `preStop` hook receives `SIGTERM` before callers stop sending work to it.
    """
    workloads = {(w["ns"], w["kind"], w["name"]): w for w in context["workloads"]}
    hits = []
    for ns, hpas in context["hpas"].items():
        if _is_system_namespace(ns):  # S1
            continue
        for hpa in hpas:
            meta = hpa.get("metadata") or {}
            if _ADDON_MANAGER_MODE_LABEL in (meta.get("labels") or {}):  # S2
                continue
            if _hpa_is_owned(hpa):
                continue
            spec = hpa.get("spec") or {}
            floor = spec.get("minReplicas")
            if not isinstance(floor, int) or isinstance(floor, bool):
                floor = DEFAULT_HPA_MIN_REPLICAS
            max_replicas = spec.get("maxReplicas")
            if not isinstance(max_replicas, int) or isinstance(max_replicas, bool) or max_replicas <= floor:
                continue
            behavior = spec.get("behavior")
            if not isinstance(behavior, dict):
                continue
            scale_down = behavior.get("scaleDown")
            if not isinstance(scale_down, dict):
                continue
            select_policy = scale_down.get("selectPolicy") or DEFAULT_HPA_SCALEDOWN_SELECT_POLICY
            if select_policy == HPA_SELECT_POLICY_DISABLED:
                continue
            stabilization = scale_down.get("stabilizationWindowSeconds")
            if stabilization is None:
                stabilization = DEFAULT_HPA_SCALEDOWN_STABILIZATION_SECONDS
            if (
                not isinstance(stabilization, int)
                or isinstance(stabilization, bool)
                or stabilization >= HPA_AGGRESSIVE_SCALEDOWN_MAX_STABILIZATION_SECONDS
            ):
                continue
            raw_policies = scale_down.get("policies")
            if raw_policies is None or raw_policies == []:
                policies = [
                    {
                        "type": HPA_POLICY_TYPE_PERCENT,
                        "value": DEFAULT_HPA_SCALEDOWN_PERCENT_VALUE,
                        "periodSeconds": DEFAULT_HPA_SCALEDOWN_PERIOD_SECONDS,
                    }
                ]
                policies_defaulted = True
            elif isinstance(raw_policies, list):
                policies = [p for p in raw_policies if isinstance(p, dict)]
                if not policies:
                    continue
                policies_defaulted = False
            else:
                continue
            aggressive = [p for p in policies if _scaledown_policy_is_aggressive(p)]
            if select_policy == HPA_SELECT_POLICY_MIN:
                if len(aggressive) != len(policies):
                    continue
            elif not aggressive:
                continue
            target = spec.get("scaleTargetRef") or {}
            if (
                target.get("apiVersion") != _WORKLOAD_API_VERSION
                or target.get("kind") not in SCALABLE_WORKLOAD_KINDS
            ):
                continue
            workload = workloads.get((ns, target.get("kind"), target.get("name")))
            if workload is None:
                continue
            services = _selecting_services(workload, context)
            candidate_containers = (
                _containers_behind_a_service(workload, _routing_services(services))
                if services and _exposure_scope(services) == _SCOPE_SERVING
                else _effective_containers(workload)
            )
            missing = [
                c.get("name", "")
                for c in candidate_containers
                if c.get("name") not in _SELF_HEALTH_SIDECARS
                and not (c.get("lifecycle") or {}).get("preStop")
            ]
            if not missing:
                continue
            grace = workload["template"].get("terminationGracePeriodSeconds")
            if grace is None:
                grace = DEFAULT_GRACE_PERIOD_S
            policy_summary = HPA_HIT_COMMA_JOIN.join(
                f"{p.get('value')}% per {p.get('periodSeconds')}s" for p in aggressive
            )
            if policies_defaulted:
                policy_summary += " (API default)"
            hits.append(
                {
                    "namespace": ns,
                    "object": f"HorizontalPodAutoscaler/{meta.get('name', '')}",
                    "excerpt": (
                        f"behavior.scaleDown: stabilizationWindowSeconds={stabilization}, "
                        f"selectPolicy={select_policy}, policies={policy_summary}; "
                        f"scaling {workload['kind']}/{workload['name']} "
                        f"(minReplicas={floor}, maxReplicas={max_replicas})\n"
                        f"target containers with no preStop hook: "
                        f"{HPA_HIT_COMMA_JOIN.join(missing)} (terminationGracePeriodSeconds={grace})"
                    ),
                    "reconciler": reconciler_of(meta),
                    "release": release_of(meta),
                }
            )
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


_HOSTNAME_KEY = "kubernetes.io/hostname"
_ZONE_KEY = "topology.kubernetes.io/zone"


def check_rigid_scheduling(workload: dict, context: dict) -> dict | None:
    node_selector = workload["template"].get("nodeSelector") or {}
    hits = []
    if _HOSTNAME_KEY in node_selector:
        hits.append(("critical", f"nodeSelector pins {_HOSTNAME_KEY}={node_selector[_HOSTNAME_KEY]}"))
    zone = node_selector.get(_ZONE_KEY)
    zonal_storage = workload["kind"] == "StatefulSet" and bool(workload["spec"].get("volumeClaimTemplates"))
    if zone and not zonal_storage:
        hits.append(("major", f"nodeSelector pins {_ZONE_KEY}={zone}"))
    required = (
        (workload["template"].get("affinity") or {}).get("nodeAffinity") or {}
    ).get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    for term in required.get("nodeSelectorTerms") or []:
        for expr in term.get("matchExpressions") or []:
            values = expr.get("values") or []
            if expr.get("operator") != NODE_SELECTOR_OP_IN:
                continue  # `NotIn` a node or zone excludes one; it pins nothing
            if expr.get("key") == _HOSTNAME_KEY and len(values) == 1:
                hits.append(("critical", f"nodeAffinity pins {_HOSTNAME_KEY}={values[0]}"))
            elif expr.get("key") == _ZONE_KEY and len(values) == 1 and not zonal_storage:
                hits.append(("major", f"nodeAffinity pins {_ZONE_KEY}={values[0]}"))
    if not hits:
        return None
    hits.sort(key=lambda h: 0 if h[0] == "critical" else 1)  # report the worse of the two, if both fire
    severity, excerpt = hits[0]
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": excerpt, "severity": severity}


def check_no_spread(workload: dict, context: dict) -> dict | None:
    if workload["kind"] == "DaemonSet":
        return None
    replicas = workload["spec"].get("replicas", 1) or 1
    if replicas < 2:
        return None
    if workload["template"].get("topologySpreadConstraints"):
        return None
    anti_affinity = ((workload["template"].get("affinity") or {}).get("podAntiAffinity")) or {}

    def keyed_on_topology(terms, preferred):
        for entry in terms:
            term = entry.get("podAffinityTerm", entry) if preferred else entry
            if term.get("topologyKey") in (_HOSTNAME_KEY, _ZONE_KEY):
                return True
        return False

    required = anti_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or []
    preferred = anti_affinity.get("preferredDuringSchedulingIgnoredDuringExecution") or []
    if keyed_on_topology(required, False) or keyed_on_topology(preferred, True):
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": f"replicas={replicas}, no topologySpreadConstraints or podAntiAffinity",
    }


# `whenUnsatisfiable`'s two values. The field is optional and the API server
# defaults it to `DoNotSchedule`, so an absent key is binding and only the
# literal string below is not -- reading a missing key as advisory would flag
# every correctly-written constraint on the fleet.
_SPREAD_ADVISORY = "ScheduleAnyway"
_SPREAD_BINDING = "DoNotSchedule"

# Below two endpoints there is no co-location to observe: one replica cannot
# be spread, and the finding is about replicas that are together rather than
# about a workload that has only one.
_MIN_ENDPOINTS_TO_COLOCATE = 2

_IMPACT_SPREAD_NOT_ACHIEVED = (
    "Every ready replica of this workload is on one node right now, and the "
    "manifest contains nothing that would have stopped that: the spreading it "
    "declares is a preference the scheduler is free to ignore, and it did. "
    "Losing that one node -- a pool upgrade draining it, a preemption, a "
    "hardware fault -- takes the whole workload out at once, and the replica "
    "count in the manifest reads as though it could not."
)


def _endpoint_nodes_for(workload: dict, context: dict) -> tuple[set[str], int]:
    """Nodes hosting this workload's ready endpoints, and how many were counted.

    Read off EndpointSlices rather than Pods because Pods are not in this
    audit's dump — they are the largest kind in any cluster and the dump is
    written to disk. The slice carries `nodeName` on each endpoint, which is
    the scheduler's own answer to where the pod landed.

    Only Services this workload alone backs are consulted. A Service fronting
    two workloads mixes their endpoints, and "all endpoints on one node" would
    then be a claim about the pair rather than about the object the finding
    names — so a Service another audited workload also matches is skipped, and
    a workload behind only such Services produces no evidence and no finding.
    """
    key = f"{workload['kind']}/{workload['name']}"
    # One Service's slices, not the union of several. A workload behind both a
    # headless and a ClusterIP Service appears in both, and adding them would
    # report twice as many endpoints as it has replicas. The widest single view
    # is the honest one.
    widest: list[str] = []
    for entry in context["service_endpoints"]:
        if entry["ns"] != workload["ns"]:
            continue
        selector = {"matchLabels": entry["selector"]}
        if not selector_matches(selector, workload["pod_labels"]):
            continue
        shared = any(
            f"{other['kind']}/{other['name']}" != key
            and other["ns"] == workload["ns"]
            and selector_matches(selector, other["pod_labels"])
            for other in context["workloads"]
        )
        if shared:
            continue
        found = entry.get("endpoint_nodes") or []
        if len(found) > len(widest):
            widest = found
    return set(widest), len(widest)


def check_spread_not_achieved(workload: dict, context: dict) -> dict | None:
    """§3.19 — advisory spreading that demonstrably did not spread.

    §3.8 asks whether a workload declares spreading at all and stops there, so a
    `topologySpreadConstraints` block satisfies it whatever the block says —
    and `whenUnsatisfiable: ScheduleAnyway` is scored rather than enforced.

    The obvious check on that hole, "flag every workload whose spreading is
    advisory", is one this audit must not ship: §3.8's own remediation
    prescribes `ScheduleAnyway`, and deliberately so, because `DoNotSchedule`
    on `kubernetes.io/hostname` can leave a pod Pending forever. A check
    written that way would re-flag every workload §3.8 had just fixed, which is
    a tool arguing with itself in a customer's ledger.

    So this fires on the observation instead: the spreading is advisory **and**
    every ready endpoint is on one node. That is not a prediction about what
    the scheduler might do, it is what it did, and it cannot be raised against
    a workload whose advisory constraint is in fact holding the replicas apart.

    Suppressed where the cluster's own EndpointSlices never name a second node,
    which is the only evidence in this dump that more than one node exists —
    co-location is forced there and the manifest is not the defect. That test
    is deliberately weak: it establishes that a second node exists, not that
    this workload could have been placed on it. The finding claims only what it
    can see, that the replicas are together and nothing asked otherwise.
    """
    if workload["kind"] == "DaemonSet":
        return None
    replicas = workload["spec"].get("replicas", 1) or 1
    if replicas < _MIN_ENDPOINTS_TO_COLOCATE:
        return None
    constraints = workload["template"].get("topologySpreadConstraints") or []
    anti_affinity = ((workload["template"].get("affinity") or {}).get("podAntiAffinity")) or {}
    required = anti_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or []
    preferred = anti_affinity.get("preferredDuringSchedulingIgnoredDuringExecution") or []

    def keyed_on_topology(terms, is_preferred):
        for entry in terms:
            term = entry.get("podAffinityTerm", entry) if is_preferred else entry
            if term.get("topologyKey") in (_HOSTNAME_KEY, _ZONE_KEY):
                return True
        return False

    # A binding rule of either kind ends it. `required` podAntiAffinity is
    # enforced by definition; a constraint is enforced unless it opts out.
    if keyed_on_topology(required, False):
        return None
    if any(c.get("whenUnsatisfiable", _SPREAD_BINDING) != _SPREAD_ADVISORY for c in constraints):
        return None

    advisory = [f"topologySpreadConstraint on {c.get('topologyKey', '')} is {_SPREAD_ADVISORY}" for c in constraints]
    if keyed_on_topology(preferred, True):
        advisory.append("podAntiAffinity is preferredDuringScheduling")
    # Nothing declared at all is §3.8's finding, not this one, and reporting
    # both would put two verdicts on one object in one ledger.
    if not advisory:
        return None

    # A cluster whose slices only ever name one node has one node, and a
    # workload cannot be faulted for landing on it.
    if len(context.get("endpoint_nodes_seen") or set()) < _MIN_ENDPOINTS_TO_COLOCATE:
        return None

    nodes, counted = _endpoint_nodes_for(workload, context)
    if counted < _MIN_ENDPOINTS_TO_COLOCATE or len(nodes) != 1:
        return None
    # The shape of the topology, appended because the remediation turns on it
    # and the model cannot read it from anywhere else in this document. Three
    # edits close this finding and they are not interchangeable: raising a
    # zone-keyed constraint on a single-zone cluster is a no-op, and a
    # hostname-keyed `DoNotSchedule` pends a replica where the cluster has
    # fewer nodes than the workload has replicas. Both branches are decidable
    # from these two counts, so the SOP decides them rather than the model
    # guessing -- which is what produced a `manual` on 2026-09-07, correctly
    # hesitant and still a pull request nobody got.
    cluster_nodes = len(context.get("endpoint_nodes_seen") or set())
    cluster_zones = len(context.get("endpoint_zones_seen") or set())
    topology = f"this cluster's EndpointSlices name {cluster_nodes} nodes"
    if cluster_zones:
        topology += f" across {cluster_zones} zone{'' if cluster_zones == 1 else 's'}"
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": (
            f"replicas={replicas}, all {counted} ready endpoints on node {sorted(nodes)[0]}; "
            f"every spreading rule is advisory: {'; '.join(advisory)}; {topology}"
        ),
    }


_SELF_HEALTH_SIDECARS = {"istio-proxy", "cloud-sql-proxy", "gke-metadata-server"}


def _containers_behind_a_service(workload: dict, services: list[dict]) -> list[dict]:
    """The containers a Service actually routes traffic to.

    A container with no readiness probe counts as ready the moment it starts,
    so a probe-less log shipper cannot hold traffic off a pod. Only the
    container serving the Service's `targetPort` can, which makes it the only
    one whose missing probe is the risk this check names.

    Resolving that container means reading the native sidecars too --
    `initContainers` with `restartPolicy: Always` serve ports like any other
    container. The gateway's own Service targets 8643, which belongs to the
    `envoy-credential-proxy` sidecar and nothing under `containers`; a check
    that reads only `containers` reported the one container holding the
    Service port as having no probe when it has one.

    Declaring `ports` is optional -- kubelet routes to a port a container never
    named -- so when nothing in the pod declares a matching one there is no
    routing to infer, and every container stays in the path as before.
    """
    targets = set()
    for svc in services:
        for port in (svc.get("spec") or {}).get("ports") or []:
            targets.add(port.get("targetPort", port.get("port")))
    targets.discard(None)
    containers = _effective_containers(workload)
    behind = [
        c
        for c in containers
        if any(p.get("containerPort") in targets or p.get("name") in targets for p in c.get("ports") or [])
    ]
    return behind or containers


#: Port names the ecosystem reserves for a Prometheus scrape endpoint. The name
#: is the discriminator and the number is not: `ServiceMonitor` and
#: `PodMonitor` both select on `port` by name, so this is the convention a
#: chart author is already following, while 9402 and 8080 mean nothing on their
#: own.
_METRICS_PORT_NAMES = frozenset({"metrics", "http-metrics", "https-metrics", "telemetry"})

#: The three things "Service-backed" can mean, as the trailing `(scope)` of an
#: exposure line. §3.9 and §3.11 of the SOP key their impact claims off these
#: strings verbatim, so they are named rather than spelled inline.
_SCOPE_SERVING = "serving traffic"
_SCOPE_METRICS_ONLY = "metrics scrape only"
_SCOPE_NO_PORTS = "no ports declared"


def _metrics_only_ports(services: list[dict]) -> bool:
    """Every port every selecting Service exposes is a metrics scrape port.

    A workload whose only Service is a scrape endpoint is "Service-backed" in
    the sense 3.9 flags on, and in no other sense: nothing routes a user
    request to it. Prometheus retries a failed scrape, so a probe-less pod
    joining that Service early costs a gap in a graph, not a dropped request.

    Named ports only, and conservatively: an unnamed port is not treated as
    metrics, so a single-port Service that omits the name keeps the finding
    exactly as it read before. That is the safe direction -- the line this
    feeds suppresses an impact claim, and suppressing it wrongly is the
    expensive error.
    """
    ports = [port for svc in services for port in (svc.get("spec") or {}).get("ports") or []]
    return bool(ports) and all(port.get("name") in _METRICS_PORT_NAMES for port in ports)


def _routing_services(services: list[dict]) -> list[dict]:
    """The selecting Services that carry requests, for picking the containers behind them.

    A serving Service and a metrics Service commonly share one selector, and the
    union of their target ports names the exporter sidecar as though it were in
    the request path -- so a probe-less or hook-less exporter was published as
    dropping production traffic. Each metrics-only Service is set aside here;
    when every Service is one, they are all kept, because then the scrape port
    is the only routing there is and the exposure line already says so.
    """
    serving = [svc for svc in services if not _metrics_only_ports([svc])]
    return serving or services


def _exposure_scope(services: list[dict]) -> str:
    """Which of the three things "Service-backed" means for this workload.

    `_metrics_only_ports` answers one question and cannot answer this one: it
    is false both for a Service carrying user requests and for a Service that
    declares no ports at all, and those are not the same claim. A port-less
    Service routes nothing through its own ClusterIP; if it is headless its DNS
    records still hand out pod IPs, so a client that already knows a port can
    reach the pods anyway. Neither of the other two scopes is true of it, so it
    gets its own rather than being rounded to whichever is nearer -- rounding
    it to `serving traffic` is what made a Service with no ports publish "every
    rollout sends production traffic to pods that are not yet serving".
    """
    ports = [port for svc in services for port in (svc.get("spec") or {}).get("ports") or []]
    if not ports:
        return _SCOPE_NO_PORTS
    return _SCOPE_METRICS_ONLY if _metrics_only_ports(services) else _SCOPE_SERVING


def _exposure_line(services: list[dict]) -> str:
    """`selecting services: name[port,port] (scope)` — what "Service-backed" means here.

    Both checks that gate on a selecting Service publish an Impact line about
    production traffic, and neither can tell whether there is any. On
    2026-09-01 the live fleet had `cert-manager` and `cert-manager-cainjector`
    each selected by one Service whose only port is `http-metrics/9402`, and
    `argocd-notifications-controller` by one whose only port is `metrics/9001`;
    nothing distinguishes them from `argocd-redis` (`tcp-redis/6379`) or
    `kube-agents-controller-manager` (an unnamed 443 to a webhook) except the
    ports, so name the ports and say which case it is.
    """
    exposure = "; ".join(
        "{}[{}]".format(
            (svc.get("metadata") or {}).get("name", "?"),
            ",".join(str(port.get("name") or port.get("port")) for port in (svc.get("spec") or {}).get("ports") or []) or "no ports",
        )
        for svc in services
    )
    return f"selecting services: {exposure} ({_exposure_scope(services)})"


def check_probes_readiness(workload: dict, context: dict) -> dict | None:
    services = _selecting_services(workload, context)
    if not services:
        return None
    behind = [
        c
        for c in _containers_behind_a_service(workload, _routing_services(services))
        if c.get("name") not in _SELF_HEALTH_SIDECARS and not c.get("readinessProbe")
    ]
    if not behind:
        return None
    # All the containers or none of them. A patch that gives readiness probes
    # to two of three leaves this finding open on the third, and a finding its
    # own remediation does not close is one the audit republishes every day.
    copyable = [_readiness_from_liveness(container) for container in behind]
    derivable = (
        ""
        if any(line is None for line in copyable)
        else "\nreadiness derivable from the liveness probe: " + "; ".join(copyable)
    )
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": (
            "Service-backed, containers missing a readiness probe: "
            f"{', '.join(c.get('name', '') for c in behind)}\n"
            f"{_exposure_line(services)}{derivable}"
        ),
    }


def check_probes_liveness(workload: dict, context: dict) -> dict | None:
    missing = [
        c.get("name", "")
        for c in workload["template"].get("containers") or []
        if c.get("name") not in _SELF_HEALTH_SIDECARS and not c.get("livenessProbe")
    ]
    if not missing:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": f"containers missing a liveness probe: {', '.join(missing)}",
    }


# The four probe handlers a container can declare. Order is irrelevant --
# `v1.Probe` is a union and admission rejects a second one -- but the tuple has
# to be exhaustive, because a handler this does not know about reads as "no
# handler" and silently exempts the container from §3.18.
_PROBE_HANDLERS = ("httpGet", "tcpSocket", "exec", "grpc")

# `v1.Probe` defaults, from the Kubernetes API reference. Only the three that
# decide *when* a probe gives up are here; `timeoutSeconds` and
# `successThreshold` do not move the deadline §3.18 compares.
_PROBE_DEFAULT_PERIOD_SECONDS = 10
_PROBE_DEFAULT_FAILURE_THRESHOLD = 3
_PROBE_DEFAULT_INITIAL_DELAY_SECONDS = 0

_IMPACT_LIVENESS_PREEMPTS = (
    "Both probes test the same endpoint, and the one that kills the container "
    "gives up first. Whatever the readiness probe was meant to protect against "
    "-- a slow dependency, a cold cache, a downstream outage -- restarts every "
    "replica at once instead of quietly taking them out of the Service, and "
    "the restarts keep the dependency from recovering. The readiness probe "
    "cannot fire first, so it never gets to do its job."
)


def _probe_handler(probe: dict | None) -> tuple[str, str] | None:
    """`(kind, canonical body)` of a probe's handler, or None if it has none.

    Canonicalised with sorted keys so two probes that differ only in field
    order compare equal -- the apiserver does not reorder, but a manifest
    written by two hands can, and the check is about what the probe *tests*.
    """
    for kind in _PROBE_HANDLERS:
        if isinstance(probe, dict) and probe.get(kind) is not None:
            return kind, json.dumps(probe[kind], sort_keys=True)
    return None


def _probe_deadline_seconds(probe: dict) -> int:
    """Seconds from container start until this probe's failure takes effect.

    `initialDelaySeconds + failureThreshold x periodSeconds`. Approximate by
    construction -- the kubelet's first check lands somewhere inside the first
    period, and a probe that times out costs `timeoutSeconds` on top -- but
    both probes are approximated the same way, and §3.18 only ever compares
    the two against each other.
    """
    return probe.get("initialDelaySeconds", _PROBE_DEFAULT_INITIAL_DELAY_SECONDS) + (
        probe.get("failureThreshold", _PROBE_DEFAULT_FAILURE_THRESHOLD)
        * probe.get("periodSeconds", _PROBE_DEFAULT_PERIOD_SECONDS)
    )


#: Timings for a readiness probe copied from a liveness probe. The handler
#: comes from the container; only the deadline is chosen here, and it has to
#: land strictly inside the liveness one -- a readiness probe that gives up at
#: the same moment is §3.18, planted by the fix that closed §3.9.
_READINESS_FROM_LIVENESS_INITIAL_DELAY_SECONDS = 0
_READINESS_FROM_LIVENESS_PERIOD_SECONDS = 5
#: Half of the liveness budget, so the pod leaves the Service well before the
#: kubelet restarts it rather than a second before.
_READINESS_FROM_LIVENESS_BUDGET_DIVISOR = 2
#: The period to fall back to where a liveness deadline is too tight to halve
#: in 5-second steps.
_READINESS_FROM_LIVENESS_TIGHT_PERIOD_SECONDS = 1


def _readiness_from_liveness(container: dict) -> str | None:
    """A readiness probe this container's own liveness probe already licenses.

    §3.9's remediation is `manual` because a probe's path, port and timings are
    application knowledge. That holds for a container declaring no probe at
    all, and not for one declaring a liveness probe: the kubelet is already
    calling that handler and the application is already answering it, or the
    container would be restarting. Copying it into a readiness probe asks
    nothing new of the workload, and turns the largest sub-case of a `manual`
    finding into one a pull request can close.

    Only the deadline is invented, and deliberately tighter than the liveness
    deadline it comes from, so the pod leaves the Service before the kubelet
    restarts it. Equal deadlines are the §3.18 antipattern -- a fix that
    produced them would close this finding by opening that one on the same
    container.

    Returns the sentence the excerpt carries, or None where there is no
    liveness handler to copy, or its deadline leaves no room beneath it.
    """
    liveness = container.get("livenessProbe")
    handler = _probe_handler(liveness)
    if handler is None:
        return None
    live_at = _probe_deadline_seconds(liveness)
    period = _READINESS_FROM_LIVENESS_PERIOD_SECONDS
    threshold = max(1, live_at // (period * _READINESS_FROM_LIVENESS_BUDGET_DIVISOR))
    if period * threshold >= live_at:
        period, threshold = _READINESS_FROM_LIVENESS_TIGHT_PERIOD_SECONDS, 1
        if period >= live_at:
            return None
    ready_at = _READINESS_FROM_LIVENESS_INITIAL_DELAY_SECONDS + period * threshold
    return (
        f"{container.get('name', '')}: copy the liveness handler {handler[0]} {handler[1]}, "
        f"with initialDelaySeconds {_READINESS_FROM_LIVENESS_INITIAL_DELAY_SECONDS}, "
        f"periodSeconds {period}, failureThreshold {threshold} -- readiness then fails "
        f"at ~{ready_at}s, inside liveness's ~{live_at}s"
    )


def check_liveness_preempts_readiness(workload: dict, context: dict) -> dict | None:
    """§3.18 -- a liveness probe that fires no later than its readiness twin.

    The pair only matters when both probes test *the same thing*: then the
    cluster has two responses to one signal, one of which (stop routing) is
    recoverable and one of which (restart) is not. Kubernetes runs them
    independently, so which response happens is decided by whichever deadline
    comes first -- and when liveness's is the shorter or equal one, the
    readiness probe is decoration. It can never remove the pod from a Service
    before the container is killed out from under it.

    That is the whole rule, and it is deliberately narrower than the
    antipattern it belongs to. A shared endpoint with real headroom on the
    liveness side is the *documented* way to use one health handler for both,
    so a fleet's worth of `livenessProbe`/`readinessProbe` pairs pointing at
    one `/healthz` are not findings; on this fleet the rule cut nine matching
    pairs to four. What is left is provable from the manifest without knowing
    anything about what the endpoint does, which is what makes it safe to open
    a pull request against.

    Deliberately not flagged: a liveness probe stricter than a readiness probe
    on a *different* handler. It fails the same way, but the two probes may
    genuinely test different things -- a local liveness endpoint and a
    dependency-aware readiness one is the correct shape -- and the collector
    cannot tell that from a shape that is wrong.
    """
    bad = []
    for container in workload["template"].get("containers") or []:
        if container.get("name") in _SELF_HEALTH_SIDECARS:
            continue
        liveness, readiness = container.get("livenessProbe"), container.get("readinessProbe")
        handler = _probe_handler(liveness)
        if handler is None or handler != _probe_handler(readiness):
            continue
        live_at, ready_at = _probe_deadline_seconds(liveness), _probe_deadline_seconds(readiness)
        if live_at > ready_at:
            continue
        # Name both deadlines and the handler they share. The remediation is a
        # choice between widening liveness, repointing it, and deleting it,
        # and a reader cannot make that choice without seeing how much room
        # there is between the two numbers -- here, none.
        bad.append(
            f"{container.get('name', '')}: {handler[0]} {handler[1]} is both probes; "
            f"liveness fails at ~{live_at}s, readiness at ~{ready_at}s"
        )
    if not bad:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": "; ".join(bad),
    }


def check_single_replica(workload: dict, context: dict) -> dict | None:
    if workload["kind"] != "Deployment":
        return None
    if (workload["spec"].get("replicas", 1) or 1) != 1:
        return None
    if (workload["spec"].get("strategy") or {}).get("type") == "Recreate":
        return None
    # An HPA wrote this `1` and will write the next number too, so both halves
    # of this finding are wrong on such a workload: the count is a snapshot
    # rather than a declaration, and the remediation this check carries --
    # guidance about leader election, storage, and session handling -- answers
    # a question the owner settled when they let a controller add replicas
    # unattended. `hpa-floors-at-one` reports it off the floor instead, and
    # points the fix at the field the autoscaler does not overwrite.
    if _hpa_targeting(workload, context):
        return None
    services = _selecting_services(workload, context)
    if not services:
        return None
    # Same claim, same qualifier as `check_probes_readiness`. Giving one check
    # the exposure line and not the other left the 2026-09-01 run publishing
    # `cert-manager` and `cert-manager-cainjector` as "single replica,
    # Service-backed" -- a rollout-drops-user-traffic claim -- one section
    # below the readiness finding on those same two Deployments that had just
    # said the only Service in front of them is a scrape endpoint.
    excerpt = f"single replica, Service-backed\n{_exposure_line(services)}"
    # The one fact that bars the manifest arm, and it has to ride in the
    # excerpt: `emit` builds the published candidate from a fixed key set, so a
    # `manifest_blocked` flag on the hit would be dropped silently, while
    # `adopt_collector_evidence` forces this string onto the finding verbatim.
    # A second replica cannot schedule off the first one's node here -- it sits
    # in `ContainerCreating` with a `Multi-Attach error` until something gives,
    # which is 3.21's finding and 3.21's fix. The finding itself still stands:
    # a drain is a full outage whatever the volume does.
    claims = _exclusive_claims(workload, context)
    if claims:
        excerpt += "\nmounts an exclusively-attachable claim: " + "; ".join(claims)
    return {
        "object": f"Deployment/{workload['name']}",
        "excerpt": excerpt,
    }


# Kubernetes' own default when a pod spec omits `terminationGracePeriodSeconds`.
# Named because the excerpt has to print a number either way, and printing the
# absent case as `0` or `None` would describe a pod that is killed instantly.
DEFAULT_GRACE_PERIOD_S = 30


def check_rollout_drops_traffic(workload: dict, context: dict) -> dict | None:
    """A Service-backed workload whose containers have no `preStop` hook.

    Endpoint removal and `SIGTERM` are two independent, concurrent reactions to
    a pod being deleted: the kubelet starts terminating the container while the
    endpoints controller is still propagating the removal out to every node's
    kube-proxy and to every Ingress or mesh sidecar holding a connection. The
    container almost always wins that race, so requests keep arriving at a
    process that has already begun shutting down and are answered with a
    connection reset. A `preStop` hook is the only thing in the pod lifecycle
    that delays `SIGTERM`, which is why the fix is a hook that sleeps rather
    than anything in the application.

    That makes this the one rollout defect nobody sees in a rolling update: the
    Deployment goes green, the new pods pass their probes, and the only trace
    is a burst of 502s in whatever sits in front. It costs errors on every
    deploy, every node drain, every autoscaler scale-down, and every
    preemption -- which on Spot capacity is continuous.

    Narrowed three ways, because unnarrowed this fires on essentially every
    workload in a fleet and a check that flags everything has told you nothing.
    `_SCOPE_SERVING` drops the workloads whose only Service is a metrics scrape
    endpoint -- Prometheus retries, so a reset there costs a gap in a graph
    rather than a user's request -- and the same qualifier is what
    `check_probes_readiness` and `check_single_replica` already use to avoid
    the same false claim. More than one replica, because a single-replica
    workload has a hard outage on every rollout whatever its hooks do, and
    `check_single_replica` is the finding that says so; adding a `preStop`
    sleep there delays the outage rather than removing it. And only the
    containers actually behind the Service's `targetPort`, for the reason
    `_containers_behind_a_service` gives: a log shipper with no hook is not in
    the request path and cannot reset anything.

    DaemonSets are in scope with no replica test. One pod per node is not the
    single-replica case -- the other nodes keep serving -- so a rolling update
    of a Service-backed DaemonSet drops exactly the traffic this describes.
    """
    if workload["kind"] == "Deployment" or workload["kind"] == "StatefulSet":
        if (workload["spec"].get("replicas", 1) or 1) <= 1:
            return None
    services = _selecting_services(workload, context)
    if not services or _exposure_scope(services) != _SCOPE_SERVING:
        return None
    missing = [
        c.get("name", "")
        for c in _containers_behind_a_service(workload, _routing_services(services))
        if c.get("name") not in _SELF_HEALTH_SIDECARS and not (c.get("lifecycle") or {}).get("preStop")
    ]
    if not missing:
        return None
    grace = workload["template"].get("terminationGracePeriodSeconds")
    if grace is None:
        grace = DEFAULT_GRACE_PERIOD_S
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": (
            f"Service-backed, containers with no preStop hook: {', '.join(missing)}\n"
            f"terminationGracePeriodSeconds={grace}\n"
            f"{_exposure_line(services)}"
        ),
    }


# A bare integer `sleep` in a shell `preStop`. Only whole seconds are read:
# `sleep 0.5` and `sleep 1m` are both accepted by GNU coreutils and only one of
# them by busybox, so a duration parsed out of either would be a guess about
# which shell the image ships. An unparsed hook produces no finding, which is
# the direction that costs a report rather than inventing one.
#
# The trailing lookahead is what rejects them, and `\b` will not do it: in
# `sleep 0.5` there is a word boundary between the `0` and the `.`, so `\b`
# reads a fractional wait as a whole `0` -- which then reaches any grace period
# and reports a hook that sleeps for half a second as truncated.
_PRESTOP_SLEEP_RE = re.compile(r"\bsleep\s+(\d+)(?![\w.])")

_IMPACT_PRESTOP_TRUNCATED = (
    "This container declares a preStop hook that cannot finish inside the grace "
    "period. On a delete the kubelet waits for the hook until the grace period "
    "runs out (about a second when it is 0), then sends SIGTERM and SIGKILL "
    "about two seconds later, so the process gets about "
    "two seconds to drain. Requests, streams or long polls it is still serving at "
    "that point are cut off on every rollout, node drain and preemption -- and "
    "3.13 is silent on this workload because a preStop hook does exist."
)


def _prestop_wait_seconds(container: dict) -> tuple[int | None, str]:
    """The seconds a container's `preStop` hook waits, and how it spells it.

    Two spellings are readable. `sleep.seconds` is the native handler the
    kubelet runs itself, and its duration is the field. An `exec` is a shell
    command, so the duration has to be read out of the text; the largest
    integer `sleep` in it is taken, because a hook that sleeps that long
    cannot finish in less time whatever else the command does.

    `httpGet` and `tcpSocket` handlers return `None`. Their duration is a
    property of whatever answers the request, which is not in this dump.
    """
    hook = (container.get("lifecycle") or {}).get("preStop") or {}
    native = hook.get("sleep") or {}
    if isinstance(native.get("seconds"), int):
        return native["seconds"], "lifecycle.preStop.sleep.seconds"
    command = " ".join((hook.get("exec") or {}).get("command") or [])
    found = [int(m) for m in _PRESTOP_SLEEP_RE.findall(command)]
    if found:
        return max(found), f"lifecycle.preStop.exec.command ({command})"
    return None, ""


def check_prestop_outlives_grace(workload: dict, context: dict) -> dict | None:
    """3.20 -- a `preStop` hook the grace period cuts short.

    3.13 stops firing the moment a `preStop` exists, whatever it says: its own
    "do NOT flag" list ends with "any container that already declares a
    `preStop`, whatever it runs -- this check does not grade the hook's
    contents". That is the right scope for 3.13 and it leaves one shape
    unreported, the shape where the hook's wait uses up the grace period.

    `terminationGracePeriodSeconds` is the ceiling the whole termination runs
    inside, hook included. When the hook's wait reaches that ceiling the
    kubelet stops waiting for the hook and stops the container inside its
    two-second minimum shutdown window (`minimumGracePeriodInSeconds` in
    kuberuntime): SIGTERM, then SIGKILL about two seconds later. At a grace
    period of 0 the hook still runs for about a second when the pod is deleted
    (the kubelet's pod worker raises a zero grace period to 1). A container the
    kubelet restarts in place (a failed probe, a changed spec) takes no such
    floor: `killContainer` runs the hook only when the grace period is above 0,
    and a failed probe uses its own `terminationGracePeriodSeconds` when it sets
    one. The Impact speaks of deletes: rollouts, drains and scheduler
    preemption. A Spot VM reclaim is a node shutdown instead, whose own period
    can be shorter than the grace period. The hook holds SIGTERM back for the
    grace period, so 3.13's endpoint race is covered
    wherever the grace period outlasts propagation; what is lost is the
    process's own drain after SIGTERM, cut to about two seconds -- and 3.13 is
    quiet, so the ledger says nothing about it unless this check does.

    This is 3.13's own remediation getting written wrong, which is why it is
    worth a check rather than a sentence. That remediation already says to
    raise the grace period "above that wait if it is not already"; a check is
    what notices when someone did not, whether that someone was a previous run
    of this audit or the hundred blog posts that print `sleep 30` next to a
    grace period nobody mentioned.

    Only the two readable spellings of a wait are considered, and only whole
    seconds -- see `_prestop_wait_seconds`. Reaching the ceiling is the
    predicate, not merely approaching it: at `wait >= grace` the manifest says
    the process gets only the kubelet's two-second floor after SIGTERM. A wait
    a second or two short leaves about the same window, but saying so needs a
    number for how much room an application needs, which this audit cannot
    know; the line is a decision (#7905), not a change in the kubelet.

    `>=` rather than `>` is also what keeps the native handler in scope at all.
    The apiserver validates `lifecycle.preStop.sleep.seconds` against the grace
    period and refuses anything larger -- measured on GKE 1.35, `seconds: 31`
    under a 30s ceiling is rejected outright and `seconds: 30` is accepted --
    so `wait == grace` is the only truncated native shape that can exist on a
    cluster. Tightening this to `>` would silently retire the native arm
    rather than narrow it. Nothing validates the shell spelling, which is why
    the waits that run far past the ceiling are all `exec` hooks.
    """
    grace = workload["template"].get("terminationGracePeriodSeconds")
    if grace is None:
        grace = DEFAULT_GRACE_PERIOD_S
    truncated = []
    for container in _effective_containers(workload):
        wait, spelling = _prestop_wait_seconds(container)
        if wait is None or wait < grace:
            continue
        truncated.append(f"{container.get('name', '')} waits {wait}s via {spelling}")
    if not truncated:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": (
            f"terminationGracePeriodSeconds={grace}, and the hook reaches it:\n" + "\n".join(truncated)
        ),
    }


# The access modes under which a volume can be held by one node at a time --
# or, for `ReadWriteOncePod`, by one pod. `ReadWriteMany` and `ReadOnlyMany`
# are the two that let a second pod attach, so a claim carrying either is out
# of §3.21's scope however the workload rolls. GKE's default StorageClass
# (`pd.csi.storage.gke.io`) provisions `ReadWriteOnce`, which is why this is
# the common case rather than an exotic one.
_EXCLUSIVE_ACCESS_MODES = frozenset({"ReadWriteOnce", "ReadWriteOncePod"})

# Kubernetes' own `maxSurge` when a RollingUpdate strategy omits it. Named
# because the default *is* the finding: a Deployment that never mentions a
# strategy still surges, and 25% of one replica rounds up to one extra pod.
DEFAULT_MAX_SURGE = "25%"

_IMPACT_RWO_ROLLOUT_DEADLOCK = (
    "Whether this workload can be updated is decided by the scheduler rather "
    "than by anything in its manifest. The default strategy starts a "
    "replacement pod before the old one is gone, and both claim the same "
    "ReadWriteOnce volume -- which is attachable by one node at a time, not by "
    "one pod. Placed beside the original the replacement starts normally and "
    "the rollout completes. Placed on any other node it sits in "
    "ContainerCreating with a Multi-Attach error until the progress deadline "
    "expires, and that is the outcome whenever the volume's node cannot take a "
    "second copy: it is full, it is cordoned for an upgrade, or an affinity "
    "rule sends the pod elsewhere. A workload given a volume of its own is "
    "usually sized so that a second copy does not fit beside it. **When it "
    "does deadlock, the failure is silent.** maxUnavailable will not let the "
    "old pod leave until the replacement is ready and the replacement never "
    "will be, so nothing goes down and no alert fires: the Deployment keeps "
    "serving the image it was already running, and every later change, "
    "security patch included, is accepted by the API server and reaches no "
    "container."
)

_IMPACT_RWO_REPLICAS_PINNED = (
    "This workload reaches the replica count it declares only for as long as "
    "every one of its pods happens to be on the same node. They all claim one "
    "ReadWriteOnce volume, which is attachable by one node at a time, and the "
    "scheduler spreads the pods of a ReplicaSet by default -- so any pod "
    "placed away from the volume stays in ContainerCreating with a "
    "Multi-Attach error. The redundancy the manifest asks for is the thing "
    "this costs: pods that did co-locate share the fate of that one node, and "
    "pods that did not never start. Either way the Deployment's replica field, "
    "and every dashboard reading it, reports capacity that is not there."
)


def _max_surge_count(strategy: dict, replicas: int) -> int:
    """`maxSurge` resolved against a replica count.

    The mirror of `_max_unavailable_count`, rounding the other way. Kubernetes
    rounds a `maxSurge` percentage **up**, so that a proportion can never
    resolve to nought and stall a rollout that `maxUnavailable: 0` has already
    forbidden to remove a pod first. That direction is the whole reason §3.21
    fires on ordinary single-replica Deployments: 25% of one replica is one
    extra pod, not none.

    Returns an `int` where `_max_unavailable_count` returns `None`, because
    unset means something different for the two fields. `maxUnavailable`
    absent is a genuinely unknown state this collector will not invent a
    number for; `maxSurge` absent is `"25%"` written by omission, and reading
    it as nought would clear every Deployment that does not mention a strategy
    -- which is nearly all of them, and all of the ones this check is for.
    """
    raw = strategy.get("maxSurge")
    if raw is None:
        raw = DEFAULT_MAX_SURGE
    text = str(raw).strip()
    if not text.endswith("%"):
        try:
            return int(text)
        except ValueError:
            text = DEFAULT_MAX_SURGE
    try:
        percent = float(text[:-1])
    except ValueError:
        percent = float(DEFAULT_MAX_SURGE[:-1])
    return math.ceil(replicas * percent / 100)


def _exclusive_claims(workload: dict, context: dict) -> list[str]:
    """The workload's PVC-backed volumes that only one node can hold.

    Reads `volumes[].persistentVolumeClaim.claimName` and nothing else, which
    excludes generic ephemeral volumes for free: those declare a
    `volumeClaimTemplate` inline and the controller creates one claim per pod,
    so two pods never contend for the same object and there is no finding.

    A claim the dump does not contain is skipped rather than assumed. It means
    the object was created after the dump or lives outside it, and guessing
    `ReadWriteOnce` because that is the common default would send a pull
    request to change a rollout strategy over a volume that may well be
    `ReadWriteMany`.
    """
    described = []
    for volume in workload["template"].get("volumes") or []:
        name = ((volume.get("persistentVolumeClaim") or {}).get("claimName") or "").strip()
        if not name:
            continue
        claim = context.get("claims", {}).get((workload["ns"], name))
        if claim is None:
            continue
        spec = claim.get("spec") or {}
        # `status.accessModes` is what the bound volume actually supports and
        # `spec.accessModes` is only what was asked for, so the status wins
        # where it exists. An unbound claim has no status yet, and there the
        # request is the best evidence available.
        modes = (claim.get("status") or {}).get("accessModes") or spec.get("accessModes") or []
        # Every mode must be exclusive, not merely one of them. A claim listing
        # `ReadWriteMany` alongside `ReadWriteOnce` can be attached to a second
        # node, so nothing here deadlocks and there is no finding to make.
        if not modes or any(mode not in _EXCLUSIVE_ACCESS_MODES for mode in modes):
            continue
        storage_class = spec.get("storageClassName") or "(cluster default)"
        described.append(f"{name} [{', '.join(modes)}, storageClass {storage_class}]")
    return described


def check_rwo_claim_contended(workload: dict, context: dict) -> dict | None:
    """3.21 -- two pods sent to one volume only one node can hold.

    A `ReadWriteOnce` claim is attached by one **node** at a time -- not by one
    pod, which is what `ReadWriteOncePod` means and why the two modes both
    exist. Put two pods that can coexist behind one claim and the outcome is
    the scheduler's to decide: co-located they both mount it and nothing is
    wrong, separated the second sits in ContainerCreating with a
    `Multi-Attach error for volume` until something gives.

    That conditionality is the reason this is worth reporting rather than a
    reason not to. Nothing in the manifest decides which way it goes, so the
    workload's ability to be updated depends on free capacity on one
    particular node -- and the moments that capacity disappears are exactly
    the moments the rollout matters: the node filled up, or it was cordoned
    for an upgrade. A workload given a volume of its own is also usually sized
    so a second copy does not fit beside it in the first place. Measured on a
    GKE Autopilot cluster, a single-replica Deployment small enough to double
    up on its node rolled cleanly twice in a row; the finding on it is latent,
    and the fix is what keeps it latent.

    Two shapes reach the contended state and this check reports both, because
    they are the same cause and take different fixes.

    The first is a rollout. `RollingUpdate` -- the default, and the strategy of
    a Deployment that never mentions one -- creates the replacement before
    removing the original, so the two overlap by design. **When it does
    deadlock, the failure is silence.** No pod goes down, because the old one
    is not permitted to leave until the new one is ready and the new one never
    will be; the Deployment reports `Available` throughout, the rollout
    eventually records `ProgressDeadlineExceeded`, and the workload carries on
    serving the image it was already running. Every subsequent change is
    accepted by the API server and lands nowhere, which is how a workload with
    a fully reconciled GitOps repository behind it can sit on a year-old image.

    The second is a replica count. Above one replica the pods coexist by
    definition rather than during a rollout, and the scheduler spreads a
    ReplicaSet's pods across nodes by default -- so what does not co-locate
    stays pending, and what does co-locate has given up the redundancy the
    replica count was asking for.

    That first shape is very common and it is the one worth a check, because
    every other reading of the object says the workload is fine. It needs no
    unusual manifest: a Deployment, a claim, and the default strategy are
    enough, which describes most of the single-instance datastores and
    dashboards that get run as Deployments rather than StatefulSets.

    3.14 comes at `spec.strategy` from the opposite side and names this
    situation without being able to detect it -- its remediation says to
    "check first whether `Recreate` was chosen on purpose", because a workload
    holding a `ReadWriteOnce` volume needs it. This is the check that knows.
    The two cannot both fire on one object: 3.14 excludes single-replica
    Deployments, and this one recommends `Recreate` only there.

    Returns `None` on `Recreate`, which is the fix already applied, and on
    StatefulSets, whose `volumeClaimTemplates` give each replica a claim of
    its own and whose update strategy replaces one member at a time rather
    than surging.
    """
    if workload["kind"] != "Deployment":
        return None
    strategy = workload["spec"].get("strategy") or {}
    if strategy.get("type") == "Recreate":
        return None
    replicas = workload["spec"].get("replicas", 1)
    if replicas is None:
        replicas = 1
    # Scaled to nought there is no pod, so there is no contention and no
    # rollout to deadlock. S5 already drops these before `normalize_workloads`
    # returns, so this is belt and braces rather than the working exclusion --
    # it is here so the two arms below never have to reason about nought, and
    # so a caller that assembles workloads some other way gets the same answer.
    if replicas < 1:
        return None
    surge = _max_surge_count((strategy.get("rollingUpdate") or {}), replicas)
    if replicas == 1 and surge < 1:
        return None
    claims = _exclusive_claims(workload, context)
    if not claims:
        return None
    joined = "; ".join(claims)
    if replicas > 1:
        return {
            "object": f"Deployment/{workload['name']}",
            "excerpt": (
                f"replicas={replicas}, all of them mounting one exclusively-attachable claim: {joined}"
            ),
            "impact": _IMPACT_RWO_REPLICAS_PINNED,
        }
    return {
        "object": f"Deployment/{workload['name']}",
        "excerpt": (
            f"replicas=1, strategy RollingUpdate with maxSurge resolving to {surge}, "
            f"mounting an exclusively-attachable claim: {joined}"
        ),
        "impact": _IMPACT_RWO_ROLLOUT_DEADLOCK,
    }


def _max_unavailable_count(strategy: dict, replicas: int) -> int | None:
    """`maxUnavailable` resolved against a replica count, or `None` if unset.

    The field is an `IntOrString`: `2` means two pods, `"25%"` means a
    proportion, and Kubernetes rounds a percentage *down* for `maxUnavailable`
    so that rounding can never take out more pods than asked. Reproducing that
    rounding direction matters here -- rounding up would make `"50%"` of 3
    resolve to 2, and this check would then call a perfectly ordinary rollout a
    total outage.
    """
    raw = strategy.get("maxUnavailable")
    if raw is None:
        return None
    text = str(raw).strip()
    if text.endswith("%"):
        try:
            return int(replicas * float(text[:-1]) / 100)
        except ValueError:
            return None
    try:
        return int(text)
    except ValueError:
        return None


def check_strategy_causes_downtime(workload: dict, context: dict) -> dict | None:
    """A Deployment whose own update strategy takes every replica down at once.

    Two spellings of the same outage. `strategy.type: Recreate` tells the
    Deployment controller to delete every existing pod and only then create the
    replacements, so a workload with three replicas serves nothing from the
    first deletion until the first new pod passes its readiness probe -- an
    image pull plus a cold start, tens of seconds at best and minutes for
    anything that warms a cache on boot. `RollingUpdate` with `maxUnavailable`
    at or above the replica count is the same thing written the long way: the
    controller is permitted to take all of them down in one step, and it does.

    This is worth its own check because it is invisible in every other reading
    of the object. The Deployment reports `Available` between rollouts, the
    replica count is whatever the author intended, the probes are correct, and
    there is no event to find afterwards -- the outage lasts only as long as
    the rollout and leaves nothing behind but errors in a client's logs. It
    surfaces only when someone reads `spec.strategy`, and until now nothing in
    this collector did except to suppress: `check_single_replica` returns
    `None` on `Recreate` (a single replica has an outage on any strategy, so
    naming the strategy there would be the wrong finding), and returns `None`
    again whenever `replicas != 1`. A `Recreate` Deployment with three replicas
    fell through both arms and was reported by nothing.

    Not a finding on a single replica, for that same reason, and not one on
    `maxUnavailable` merely being large: `maxUnavailable: 2` of 3 is a
    deliberate speed-over-capacity choice that still leaves a pod serving.
    Only reaching the replica count is unambiguous, because at that point the
    strategy permits zero surviving pods.
    """
    if workload["kind"] != "Deployment":
        return None
    replicas = workload["spec"].get("replicas", 1) or 1
    if replicas <= 1:
        return None
    strategy = workload["spec"].get("strategy") or {}
    kind = strategy.get("type") or "RollingUpdate"
    if kind == "Recreate":
        detail = f"strategy.type=Recreate, replicas={replicas}"
    else:
        unavailable = _max_unavailable_count(strategy.get("rollingUpdate") or {}, replicas)
        if unavailable is None or unavailable < replicas:
            return None
        raw = (strategy.get("rollingUpdate") or {}).get("maxUnavailable")
        detail = (
            f"strategy.rollingUpdate.maxUnavailable={raw} resolves to {unavailable} "
            f"of {replicas} replicas"
        )
    services = _selecting_services(workload, context)
    exposure = f"\n{_exposure_line(services)}" if services else ""
    return {
        "object": f"Deployment/{workload['name']}",
        "excerpt": f"{detail}{exposure}",
        # A rollout that drops every replica of something serving user traffic
        # is an outage; the same strategy on a workload nothing routes to is a
        # latent one, waiting for the first Service to be pointed at it.
        "severity": "major" if services and _exposure_scope(services) == _SCOPE_SERVING else "minor",
    }


def _rfc3339(stamp: str) -> float | None:
    """Kubernetes timestamp -> epoch seconds, or `None` if it will not parse.

    `None` rather than an exception because every caller here is deciding
    whether to *report* something: a timestamp the API served in a shape this
    does not expect is a reason to stay quiet about that object, not a reason
    to fail the cluster's whole collection and lose every other check.
    """
    if not stamp:
        return None
    try:
        return datetime.datetime.strptime(stamp, TIMESTAMP_FORMAT).replace(
            tzinfo=datetime.timezone.utc
        ).timestamp()
    except (ValueError, TypeError):
        return None


def _job_finished(job: dict) -> bool:
    """Succeeded and no longer active, or carrying a terminal `Failed` condition.

    `failed` alone is not finished: between retries a Job reads `failed=1`,
    `active=0` and no terminal condition, and the controller is about to
    start another pod. §3.12 says such a Job has not finished.
    """
    status = job.get("status") or {}
    if status.get("active"):
        return False
    if status.get("succeeded"):
        return True
    return any(
        c.get("type") == "Failed" and c.get("status") == "True" for c in status.get("conditions") or []
    )


def _failure_summary(finished: list[dict]) -> str:
    """The `Failed` condition's reason on the most recent Job, as a clause.

    Empty string when there is nothing to add, so the caller can concatenate it
    unconditionally.

    Without this the finding says a schedule has stopped succeeding and stops
    there, which sends the reader to `kubectl describe` to learn the one thing
    that decides what to do about it. `BackoffLimitExceeded` means the
    container is exiting non-zero and the fix is in the image or its
    arguments; `DeadlineExceeded` means it is running out of
    `activeDeadlineSeconds`, and the fix is usually the deadline or the
    schedule's period rather than the code. Those are different remediations
    and the Job already carries which one applies.

    Only the newest Job, not all of them: the retained set is at most
    `failedJobsHistoryLimit` deep and consecutive failures of one schedule
    almost always share a reason, so listing three of them pads the excerpt
    without adding a fact. `finished` arrives sorted by `creationTimestamp`
    because `cronjobs_with_jobs` sorts it.
    """
    if not finished:
        return ""
    conditions = (finished[-1].get("status") or {}).get("conditions") or []
    for condition in conditions:
        if condition.get("type") == "Failed" and str(condition.get("status")) == "True":
            reason = str(condition.get("reason") or "").strip()
            return f" (most recent: {reason})" if reason else ""
    return ""


def check_schedule_never_succeeds(context: dict) -> list[dict]:
    """Cluster-scoped: iterates CronJobs, which are not in `workloads` at all.

    The other checks read pod templates and ask whether the workload is
    configured to survive something. This one asks whether a schedule is still
    producing anything, which is not a question a template can answer -- so it
    reads `status` on the CronJob and on the Jobs it retains, and reports the
    CronJob rather than any individual Job. A Job is one attempt; the finding
    is about the run of them.

    Both times come off the dump and neither is compared against `now`, for
    the reason `STALE_SUCCESS_GAP_HOURS` gives.
    """
    hits = []
    for entry in context["cronjobs"]:
        cronjob = entry["cronjob"]
        spec, status = cronjob.get("spec") or {}, cronjob.get("status") or {}
        if spec.get("suspend"):
            continue
        last_schedule = _rfc3339(status.get("lastScheduleTime", ""))
        if last_schedule is None:
            # Never fired. A CronJob that has not come due yet has nothing to
            # have failed at, and one whose schedule has passed without firing
            # is a scheduler problem this check would misattribute.
            continue
        finished = [job for job in entry["jobs"] if _job_finished(job)]
        if not finished or any((job.get("status") or {}).get("succeeded") for job in finished):
            # An active Job counts as neither, deliberately: an hourly schedule
            # almost always has one in flight, and letting it veto the check
            # would make the check unreachable on the schedules it most needs
            # to cover.
            continue
        last_success = status.get("lastSuccessfulTime", "")
        # Never succeeded at all -> measure from when the CronJob was created,
        # which is the earliest moment it could have. Without this arm the
        # worst case in the check's remit, a schedule that has never once
        # worked, is the one case it stays silent about.
        baseline_field = "lastSuccessfulTime" if last_success else "creationTimestamp"
        baseline = _rfc3339(last_success or (cronjob.get("metadata") or {}).get("creationTimestamp", ""))
        if baseline is None:
            continue
        gap_hours = (last_schedule - baseline) / SECONDS_PER_HOUR
        if gap_hours < STALE_SUCCESS_GAP_HOURS:
            continue
        hits.append(
            {
                "namespace": entry["ns"],
                "object": f"CronJob/{entry['name']}",
                "excerpt": (
                    f"schedule={spec.get('schedule', '')!r} suspend=false; "
                    f"last fired {status.get('lastScheduleTime', '')}, "
                    f"{baseline_field}={last_success or (cronjob.get('metadata') or {}).get('creationTimestamp', '')} "
                    f"({gap_hours:.0f}h without a successful run); "
                    f"{len(finished)} retained Job(s), all failed"
                    f"{_failure_summary(finished)}"
                ),
                "reconciler": reconciler_of(cronjob.get("metadata") or {}),
                "release": release_of(cronjob.get("metadata") or {}),
            }
        )
    return hits


# The CronJob controller's own default when `spec.concurrencyPolicy` is unset.
# It is the permissive one, which is why the absent case and the explicit case
# are the same finding.
DEFAULT_CONCURRENCY_POLICY = "Allow"

# How many retained Job creation times it takes to call a cadence observed.
# Two timestamps make one gap, and one gap is a coincidence -- a single retry
# would read as the schedule's period. Three give two gaps to take the wider
# of, which is what `_observed_period_s` does.
MIN_JOBS_FOR_PERIOD = 3


def _observed_period_s(jobs: list[dict]) -> float | None:
    """How often this schedule actually fires, read off the Jobs it retained.

    The alternative is parsing `spec.schedule`, and the comment on
    `STALE_SUCCESS_GAP_HOURS` already gives the reason not to: this collector
    has no business learning cron syntax, and a verdict that depends on a
    hand-rolled cron parser is a verdict that fails in whichever direction the
    parser is wrong. Consecutive `creationTimestamp`s are the same fact,
    already in the dump, in a form that needs no clock and no grammar.

    The *widest* gap rather than the narrowest. Retained Jobs are a sample with
    holes in it -- `successfulJobsHistoryLimit` evicts, and a run that was
    skipped or suspended leaves a gap of several periods -- so the narrowest
    gap is the closest thing to the true period and the widest is an
    overestimate of it. Overestimating is the safe direction here: the caller
    reports overlap when a run lasts *longer* than a period, so a period that
    is too long makes the check quieter, never louder.
    """
    stamps = sorted(
        stamp
        for stamp in (_rfc3339((job.get("metadata") or {}).get("creationTimestamp", "")) for job in jobs)
        if stamp is not None
    )
    if len(stamps) < MIN_JOBS_FOR_PERIOD:
        return None
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:]) if later > earlier]
    return max(gaps) if gaps else None


def _longest_run_s(jobs: list[dict]) -> tuple[float | None, str]:
    """The longest completed run among the retained Jobs, and which one it was.

    Only Jobs that both started and finished. A Job still running has no
    `completionTime`, and treating "started a long time ago and has not
    finished" as a duration would report the one case this check must not
    guess at: a Job that is wedged rather than slow.
    """
    longest, name = None, ""
    for job in jobs:
        status = job.get("status") or {}
        start = _rfc3339(status.get("startTime", ""))
        end = _rfc3339(status.get("completionTime", ""))
        if start is None or end is None or end < start:
            continue
        if longest is None or (end - start) > longest:
            longest, name = end - start, (job.get("metadata") or {}).get("name", "")
    return longest, name


def check_cronjob_runs_overlap(context: dict) -> list[dict]:
    """Cluster-scoped: a CronJob that takes longer to run than it waits to rerun.

    `concurrencyPolicy: Allow` -- the default, so almost always unstated -- lets
    the controller start the next run whether or not the last one finished. That
    is harmless until a run outlasts its own period, and then it is a pile-up:
    every period adds a worker without removing one, so a schedule that fires
    every five minutes and takes six accumulates runs until something in the
    cluster runs out. The failure is not the CronJob's. It lands on whatever
    the job talks to -- connection-pool exhaustion on a database, duplicate rows
    from two copies of the same import, a node's memory going to N copies of a
    batch process -- which is why the CronJob itself looks healthy the whole
    time and every retained Job reports `succeeded`.

    Measured, not predicted. The check does not read `spec.schedule` and does
    not guess at how long a run should take: it compares the longest run the
    cluster actually recorded against the widest gap between the runs it
    actually started, both off timestamps already in the dump. So a hit says
    this schedule has already overlapped, not that its policy would allow it
    to -- which is the difference between a finding and a lint rule, given that
    the permissive policy is the default and therefore describes most CronJobs
    in any fleet.

    `Forbid` and `Replace` are both excluded because both bound the pile-up:
    `Forbid` skips the new run, `Replace` kills the old one. Which of the two
    to move to is a real decision -- skipping a run loses that period's work,
    killing one loses the work in flight -- so this reports the collision and
    leaves the choice to whoever knows what the job does.
    """
    hits = []
    for entry in context["cronjobs"]:
        cronjob = entry["cronjob"]
        spec = cronjob.get("spec") or {}
        if spec.get("suspend"):
            continue
        policy = spec.get("concurrencyPolicy") or DEFAULT_CONCURRENCY_POLICY
        if policy != DEFAULT_CONCURRENCY_POLICY:
            continue
        period = _observed_period_s(entry["jobs"])
        if period is None:
            continue
        longest, slowest = _longest_run_s(entry["jobs"])
        if longest is None or longest < period:
            continue
        stated = "concurrencyPolicy=Allow" if spec.get("concurrencyPolicy") else "concurrencyPolicy unset (defaults to Allow)"
        hits.append(
            {
                "namespace": entry["ns"],
                "object": f"CronJob/{entry['name']}",
                "excerpt": (
                    f"schedule={spec.get('schedule', '')!r} {stated}; "
                    f"slowest retained run {slowest} took {longest / SECONDS_PER_MINUTE:.1f}m "
                    f"against an observed period of {period / SECONDS_PER_MINUTE:.1f}m "
                    f"across {len(entry['jobs'])} retained Job(s), "
                    "so a run is still going when the next one starts"
                ),
                "reconciler": reconciler_of(cronjob.get("metadata") or {}),
                "release": release_of(cronjob.get("metadata") or {}),
            }
        )
    return hits


def check_service_selects_nothing(context: dict) -> list[dict]:
    """Cluster-scoped: a Service whose selector matches no running pod.

    A Service is a label query, and nothing validates that the query matches
    anything. Rename a Deployment's pod labels, move a workload to another
    namespace, typo a value in a values file -- the Service still admits, still
    gets a ClusterIP, still resolves in DNS, and every request to it fails with
    a connection refused that names the Service rather than the workload that
    is no longer behind it. There is no event, no condition, and no status
    field that says so; the object looks identical to a healthy one.

    Read off EndpointSlices, which is the controller's own answer to "what does
    this selector currently match" -- so a hit is what the cluster resolved,
    not what this script thinks the selector should match. Terminating
    endpoints do not count, per `services_with_endpoints`.

    A Service pointing at a workload deliberately parked at `replicas: 0` has
    no endpoints and is not broken, so it is excluded by name rather than by
    guess: `zeroed_by` carries the workload that explains it.

    Severity splits on whether the address is published outside the cluster. A
    LoadBalancer or NodePort with no backends is a black hole with a public
    address on it, and whatever is pointed at that address -- DNS, a CDN
    origin, a partner's allowlist -- is already failing. A ClusterIP with no
    backends breaks its in-cluster callers, which is bad but bounded by who
    knows the name.
    """
    hits = []
    for entry in context["service_endpoints"]:
        if entry["endpoints"] or entry["zeroed_by"]:
            continue
        service = entry["service"]
        spec = service.get("spec") or {}
        svc_type = spec.get("type") or DEFAULT_SERVICE_TYPE
        selector = ",".join(f"{k}={v}" for k, v in sorted(entry["selector"].items()))
        ports = ",".join(
            str(p.get("port", "")) for p in spec.get("ports") or []
        )
        hits.append(
            {
                "namespace": entry["ns"],
                "object": f"Service/{entry['name']}",
                "severity": "critical" if svc_type in EXTERNAL_SERVICE_TYPES else "major",
                "excerpt": (
                    f"type={svc_type} port(s)={ports or 'none'} selector={selector!r}; "
                    "the EndpointSlices for this Service list no non-terminating "
                    "address, so every request to it is refused"
                ),
                "reconciler": reconciler_of(service.get("metadata") or {}),
                "release": release_of(service.get("metadata") or {}),
            }
        )
    return hits


def check_service_port_unresolved(context: dict) -> list[dict]:
    """Cluster-scoped: a Service whose `targetPort` names a port no container declares.

    The near miss of §3.16, and the one that survives review more easily. The
    selector is right, the pods are up, and the EndpointSlices list them (as
    does `kubectl describe svc` from kubectl 1.31 on a one-port Service; on a
    multi-port Service whose other port resolves it leaves `Endpoints:` empty
    under the unresolved port). But a `targetPort` given as a name is resolved
    against the pod's `containerPort` names, and when no container declares
    that name the controller drops the port from the slice rather than
    guessing, and the Service refuses on that port. `kubectl get endpoints`
    reads the v1 Endpoints object, whose controller skips the port the same
    way, so on a one-port Service it shows no address at all and points the
    reader at the selector rather than at the port name.

    It is a rename that does it: a container port renamed `web` to `http`, a
    chart whose Service and Deployment templates take the name from two
    different values, a port declaration deleted as tidying. The Service is
    usually not the file that changed.

    Numeric `targetPort`s cannot fail this way — `containerPort` is
    informational and traffic goes to the number regardless — so only named
    ones are collected, and a Service with no ports at all has nothing to
    resolve.

    Endpoints are required, which is what keeps this from double-reporting
    §3.16: a Service with no backends is that finding, not this one.

    Under-reports one case on purpose. The controller groups pods by the ports
    they resolve, so a Deployment mid-rename with old and new pods both up
    produces two slices, one carrying the port and one not; the union reads as
    resolved and this stays quiet. Half the callers are failing, but a check
    that fires during every rolling update of every renamed port would be
    turned off within a week.
    """
    hits = []
    for entry in context["service_endpoints"]:
        if not entry["endpoints"]:
            continue
        broken = [
            (port, target)
            for port, target in entry["named_targets"]
            if port not in entry["resolved_ports"]
        ]
        if not broken:
            continue
        service = entry["service"]
        svc_type = (service.get("spec") or {}).get("type") or DEFAULT_SERVICE_TYPE
        asked = "; ".join(
            f"port {port or '(unnamed)'} wants targetPort {target!r}" for port, target in broken
        )
        declared = ", ".join(entry["declared_ports"]) or "no ports at all"
        backend = entry["backend"] or "the workload behind it"
        hits.append(
            {
                "namespace": entry["ns"],
                "object": f"Service/{entry['name']}",
                "severity": "critical" if svc_type in EXTERNAL_SERVICE_TYPES else "major",
                "excerpt": (
                    f"type={svc_type} {asked}; the EndpointSlices carry "
                    f"{entry['endpoints']} non-terminating address(es) and no entry for that "
                    f"port, because {backend} declares {declared}"
                ),
                "reconciler": reconciler_of(service.get("metadata") or {}),
                "release": release_of(service.get("metadata") or {}),
            }
        )
    return hits


def _is_int_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_probe_port(probe: object, named_ports: dict[str, int]) -> int | None:
    if not isinstance(probe, dict):
        return None
    for handler_key in PROBE_PORT_HANDLERS:
        handler = probe.get(handler_key)
        if not isinstance(handler, dict):
            continue
        raw = handler.get("port")
        if _is_int_port(raw):
            return raw
        if isinstance(raw, str):
            if raw.isdigit():
                return int(raw)
            return named_ports.get(raw)
    return None


def _backing_port_inventory(raw_workloads: list[dict], ns: str, selector: dict) -> dict:
    """Ports and probes declared across active workloads matching `selector` in `ns`.

    Arms `has_app_port_contract` only when every non-self-health-sidecar
    application container across the matching workloads declares at least one
    non-auxiliary `containerPort`. A `readinessProbe` alone, or a container
    declaring only observability/health/admin ports (such as `metrics: 9090`),
    does not arm the port comparison because Kubernetes does not require a
    serving port to be declared in `container.ports`.
    """
    backends: list[str] = []
    declared_ports: set[tuple[str, int]] = set()
    declared_labels: list[str] = []
    readiness_labels: list[str] = []
    all_probe_ports: set[int] = set()
    app_containers_seen = 0
    all_app_containers_declare_serving_port = True

    for item in raw_workloads:
        meta = item.get("metadata") or {}
        if meta.get("namespace", "") != ns:
            continue
        spec = item.get("spec") or {}
        if spec.get("replicas") == 0:
            continue
        template = spec.get("template") or {}
        pod_labels = (template.get("metadata") or {}).get("labels") or {}
        if not selector_matches({"matchLabels": selector}, pod_labels):
            continue
        backends.append(f"{item['kind']}/{meta.get('name', '')}")
        pod_spec = template.get("spec") or {}
        app_containers = [c for c in (pod_spec.get("containers") or []) if isinstance(c, dict)]
        sidecars = [
            ic
            for ic in pod_spec.get("initContainers") or []
            if isinstance(ic, dict) and ic.get("restartPolicy") == RESTART_POLICY_ALWAYS
        ]
        for is_regular, container in [(True, c) for c in app_containers] + [(False, sc) for sc in sidecars]:
            is_self_health_sidecar = (container.get("name") or "") in _SELF_HEALTH_SIDECARS
            named_ports: dict[str, int] = {}
            declares_serving_port = False
            for port_entry in container.get("ports") or []:
                if not isinstance(port_entry, dict):
                    continue
                cport = port_entry.get("containerPort")
                if not _is_int_port(cport):
                    continue
                proto = str(port_entry.get("protocol") or DEFAULT_PORT_PROTOCOL).upper()
                pname = str(port_entry.get("name") or "")
                if pname:
                    named_ports[pname] = cport
                declared_ports.add((proto, cport))
                if not is_self_health_sidecar:
                    if pname.lower() not in AUXILIARY_PORT_NAMES:
                        declares_serving_port = True
                    label = f"{pname}:{cport}/{proto}" if pname else f"{cport}/{proto}"
                    if label not in declared_labels:
                        declared_labels.append(label)
            if is_regular and not is_self_health_sidecar:
                app_containers_seen += 1
                if not declares_serving_port:
                    all_app_containers_declare_serving_port = False
            for field in PROBE_FIELDS:
                pport = _resolve_probe_port(container.get(field), named_ports)
                if pport is None:
                    continue
                all_probe_ports.add(pport)
                if field == READINESS_PROBE_FIELD and not is_self_health_sidecar:
                    rlabel = f"readiness:{pport}"
                    if rlabel not in readiness_labels:
                        readiness_labels.append(rlabel)

    parts = list(declared_labels)
    for rlabel in readiness_labels:
        if rlabel not in parts:
            parts.append(rlabel)
    backends_str = ", ".join(backends) or "backing workload"
    ports_str = ", ".join(parts) or "no ports"
    return {
        "backends": backends,
        "declared_ports": declared_ports,
        "all_probe_ports": all_probe_ports,
        "has_app_port_contract": app_containers_seen > 0 and all_app_containers_declare_serving_port,
        "summary": f"{backends_str} declares {ports_str}",
    }


def _service_backend_configs(
    service: dict,
    bc_by_key: dict[tuple[str, str], dict],
    ns: str,
) -> tuple[list[tuple[str, set[str], int | None, bool]], set[str]]:
    """BackendConfig bindings on `service`: `(source, port_keys, hc_port, has_hc)` and explicit port keys."""
    annotations = (service.get("metadata") or {}).get("annotations") or {}
    raw = ""
    for ann_key in BACKEND_CONFIG_ANNOTATIONS:
        val = annotations.get(ann_key)
        if isinstance(val, str) and val.strip():
            raw = val.strip()
            break
    if not raw:
        return [], set()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return [], set()
    if not isinstance(parsed, dict):
        return [], set()

    keys_by_bc: dict[str, set[str]] = {}
    explicit_keys: set[str] = set()
    default_bc = parsed.get("default")
    if isinstance(default_bc, str) and default_bc.strip():
        keys_by_bc.setdefault(default_bc.strip(), set()).add(WILDCARD_PORT_KEY)
    ports_map = parsed.get("ports")
    if isinstance(ports_map, dict):
        for pkey, bc_name in ports_map.items():
            if isinstance(bc_name, str) and bc_name.strip():
                key_str = str(pkey).strip()
                if key_str:
                    explicit_keys.add(key_str)
                    keys_by_bc.setdefault(bc_name.strip(), set()).add(key_str)

    bindings: list[tuple[str, set[str], int | None, bool]] = []
    for bc_name, pkeys in keys_by_bc.items():
        bc_obj = bc_by_key.get((ns, bc_name))
        if bc_obj is None:
            continue
        hc_raw = (bc_obj.get("spec") or {}).get("healthCheck")
        has_hc = isinstance(hc_raw, dict) and bool(hc_raw)
        raw_port = hc_raw.get("port") if isinstance(hc_raw, dict) else None
        hc_port = raw_port if _is_int_port(raw_port) else None
        bindings.append((f"{BACKEND_CONFIG_KIND}/{bc_name}", pkeys, hc_port, has_hc))
    return bindings, explicit_keys


def check_ingress_gateway_healthcheck_mismatch(context: dict) -> list[dict]:
    """Cluster-scoped: route, numeric `targetPort`, or LB health-check port mismatch (§3.26).

    §3.17 catches a named `targetPort` that no container declares because the
    EndpointSlice controller omits unresolved named ports. A numeric `targetPort`
    always copies straight into the EndpointSlice whether or not any container
    listens on it, and an unattached `HTTPRoute` or `Ingress` (or a GKE
    `BackendConfig` / `HealthCheckPolicy`) can point at a port the Service or
    its backing pods never expose while every pod stays `Ready`.
    """
    routes_by_service: dict[tuple[str, str], list[tuple[str, int | None, str | None]]] = {}

    def _add_route(svc_ns: str, svc_name: str, source: str, port_num: int | None, port_name: str | None) -> None:
        if not svc_name:
            return
        bucket = routes_by_service.setdefault((svc_ns, svc_name), [])
        item = (source, port_num, port_name)
        if item not in bucket:
            bucket.append(item)

    for route in context.get("http_routes") or []:
        if not isinstance(route, dict) or _is_excluded_object(route):
            continue
        meta = route.get("metadata") or {}
        route_ns = meta.get("namespace", "")
        route_name = meta.get("name", "")
        for rule in (route.get("spec") or {}).get("rules") or []:
            if not isinstance(rule, dict):
                continue
            refs = list(rule.get("backendRefs") or [])
            rule_filters = list(rule.get("filters") or [])
            for bref in rule.get("backendRefs") or []:
                if isinstance(bref, dict):
                    rule_filters.extend(bref.get("filters") or [])
            for flt in rule_filters:
                if isinstance(flt, dict) and flt.get("type") == REQUEST_MIRROR_FILTER_TYPE:
                    mirror_ref = (flt.get("requestMirror") or {}).get("backendRef")
                    if isinstance(mirror_ref, dict):
                        refs.append(mirror_ref)
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                group = str(ref.get("group") or CORE_API_GROUP)
                kind = str(ref.get("kind") or SERVICE_KIND)
                if group != CORE_API_GROUP or kind != SERVICE_KIND:
                    continue
                svc_ns = str(ref.get("namespace") or route_ns)
                svc_name = str(ref.get("name") or "")
                port_val = ref.get("port") if _is_int_port(ref.get("port")) else None
                source = (
                    f"{HTTPROUTE_KIND}/{route_name}"
                    if svc_ns == route_ns
                    else f"{HTTPROUTE_KIND}/{route_ns}/{route_name}"
                )
                _add_route(svc_ns, svc_name, source, port_val, None)

    for ing in context.get("ingresses") or []:
        if not isinstance(ing, dict) or _is_excluded_object(ing):
            continue
        meta = ing.get("metadata") or {}
        ing_ns = meta.get("namespace", "")
        ing_name = meta.get("name", "")
        spec = ing.get("spec") or {}
        svc_backends: list[dict] = []
        default_svc = ((spec.get("defaultBackend") or {}).get("service")) if isinstance(spec.get("defaultBackend"), dict) else None
        if isinstance(default_svc, dict):
            svc_backends.append(default_svc)
        for rule in spec.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            http_block = rule.get("http")
            if not isinstance(http_block, dict):
                continue
            for path_entry in http_block.get("paths") or []:
                if not isinstance(path_entry, dict):
                    continue
                backend = path_entry.get("backend")
                svc_ref = backend.get("service") if isinstance(backend, dict) else None
                if isinstance(svc_ref, dict):
                    svc_backends.append(svc_ref)
        for svc_ref in svc_backends:
            svc_name = str(svc_ref.get("name") or "")
            port_obj = svc_ref.get("port") if isinstance(svc_ref.get("port"), dict) else {}
            port_num = port_obj.get("number") if _is_int_port(port_obj.get("number")) else None
            port_name = str(port_obj.get("name") or "") or None
            _add_route(ing_ns, svc_name, f"{INGRESS_KIND}/{ing_name}", port_num, port_name)

    bc_by_key: dict[tuple[str, str], dict] = {}
    for bc in context.get("backend_configs") or []:
        if not isinstance(bc, dict) or _is_excluded_object(bc):
            continue
        meta = bc.get("metadata") or {}
        bc_by_key[(meta.get("namespace", ""), meta.get("name", ""))] = bc

    hcp_by_service: dict[tuple[str, str], list[tuple[str, int | None, str | None, bool]]] = {}
    for hcp in context.get("health_check_policies") or []:
        if not isinstance(hcp, dict) or _is_excluded_object(hcp):
            continue
        meta = hcp.get("metadata") or {}
        hcp_ns = meta.get("namespace", "")
        hcp_name = meta.get("name", "")
        spec = hcp.get("spec") or {}
        target_ref = spec.get("targetRef") if isinstance(spec.get("targetRef"), dict) else {}
        group = str(target_ref.get("group") or CORE_API_GROUP)
        kind = str(target_ref.get("kind") or "")
        svc_name = str(target_ref.get("name") or "")
        if group != CORE_API_GROUP or kind != SERVICE_KIND or not svc_name:
            continue
        cfg = ((spec.get("default") or {}).get("config")) if isinstance(spec.get("default"), dict) else {}
        cfg = cfg if isinstance(cfg, dict) else {}
        added = False
        for sub_key in HEALTH_CHECK_SUBCONFIG_KEYS:
            sub = cfg.get(sub_key)
            if not isinstance(sub, dict):
                continue
            port_spec = str(sub.get("portSpecification") or "")
            raw_port = sub.get("port")
            raw_pname = str(sub.get("portName") or "") or None
            hc_port = (
                raw_port
                if _is_int_port(raw_port) and port_spec not in (PORT_SPEC_USE_SERVING, PORT_SPEC_USE_NAMED)
                else None
            )
            hc_pname = (
                raw_pname
                if port_spec != PORT_SPEC_USE_SERVING and (port_spec == PORT_SPEC_USE_NAMED or (raw_pname and hc_port is None))
                else None
            )
            uses_serving_port = port_spec == PORT_SPEC_USE_SERVING or (hc_port is None and hc_pname is None)
            hcp_by_service.setdefault((hcp_ns, svc_name), []).append(
                (f"{HEALTH_CHECK_POLICY_KIND}/{hcp_name}", hc_port, hc_pname, uses_serving_port)
            )
            added = True
        if not added:
            hcp_by_service.setdefault((hcp_ns, svc_name), []).append(
                (f"{HEALTH_CHECK_POLICY_KIND}/{hcp_name}", None, None, False)
            )

    raw_workloads = context.get("raw_workloads") or []
    hits: list[dict] = []
    for entry in context["service_endpoints"]:
        if not entry["endpoints"]:
            continue
        ns = entry["ns"]
        svc_name = entry["name"]
        service = entry["service"]
        route_refs = routes_by_service.get((ns, svc_name), [])
        bc_refs, explicit_bc_keys = _service_backend_configs(service, bc_by_key, ns)
        hcp_refs = hcp_by_service.get((ns, svc_name), [])
        if not route_refs and not bc_refs and not hcp_refs:
            continue

        svc_ports = [p for p in ((service.get("spec") or {}).get("ports") or []) if isinstance(p, dict)]
        svc_ports_desc = (
            ", ".join(
                f"{p.get('name')}:{p.get('port')}" if p.get("name") else str(p.get("port", ""))
                for p in svc_ports
            )
            or "no ports"
        )

        reasons: list[str] = []
        port_sources: dict[int, list[str]] = {}

        def _mark_covered(idx: int, src: str) -> None:
            srcs = port_sources.setdefault(idx, [])
            if src not in srcs:
                srcs.append(src)

        for source, req_port, req_port_name in route_refs:
            if req_port is not None:
                matched = [idx for idx, p in enumerate(svc_ports) if p.get("port") == req_port]
                if not matched:
                    reasons.append(
                        f"{source} routes to port {req_port}, which Service/{svc_name} does not expose "
                        f"(declares {svc_ports_desc})"
                    )
                else:
                    for idx in matched:
                        _mark_covered(idx, source)
            elif req_port_name:
                matched = [idx for idx, p in enumerate(svc_ports) if (p.get("name") or "") == req_port_name]
                if not matched:
                    reasons.append(
                        f"{source} routes to port {req_port_name!r}, which Service/{svc_name} does not expose "
                        f"(declares {svc_ports_desc})"
                    )
                else:
                    for idx in matched:
                        _mark_covered(idx, source)
            else:
                reasons.append(
                    f"{source} omits target Service port for Service/{svc_name} "
                    f"(declares {svc_ports_desc})"
                )

        routed_port_indices = set(port_sources.keys())
        hc_checks: list[tuple[str, int]] = []
        for bc_source, port_keys, hc_port, has_hc in bc_refs:
            bc_applies = False
            for key in sorted(port_keys):
                if key == WILDCARD_PORT_KEY:
                    unoverridden = [
                        idx
                        for idx, p in enumerate(svc_ports)
                        if str(p.get("name") or "") not in explicit_bc_keys
                        and str(p.get("port") or "") not in explicit_bc_keys
                    ]
                    active = [idx for idx in unoverridden if not routed_port_indices or idx in routed_port_indices]
                    if active:
                        bc_applies = True
                        if has_hc and hc_port is None and not routed_port_indices and len(svc_ports) == 1:
                            _mark_covered(active[0], bc_source)
                else:
                    matched = [
                        idx
                        for idx, p in enumerate(svc_ports)
                        if str(p.get("port") or "") == key or str(p.get("name") or "") == key
                    ]
                    if not matched:
                        reasons.append(
                            f"{bc_source} is bound to Service port {key!r}, which Service/{svc_name} does not expose "
                            f"(declares {svc_ports_desc})"
                        )
                    else:
                        active = [idx for idx in matched if not routed_port_indices or idx in routed_port_indices]
                        if active:
                            bc_applies = True
                            if has_hc and hc_port is None:
                                for idx in active:
                                    _mark_covered(idx, bc_source)
            if hc_port is not None and bc_applies:
                hc_checks.append((bc_source, hc_port))

        for hcp_source, hc_port, hc_pname, uses_serving_port in hcp_refs:
            if hc_pname:
                matched = [idx for idx, p in enumerate(svc_ports) if (p.get("name") or "") == hc_pname]
                if not matched:
                    reasons.append(
                        f"{hcp_source} names portName {hc_pname!r}, which Service/{svc_name} does not expose "
                        f"(declares {svc_ports_desc})"
                    )
                else:
                    for idx in matched:
                        _mark_covered(idx, hcp_source)
            elif uses_serving_port and not routed_port_indices and len(svc_ports) == 1:
                _mark_covered(0, hcp_source)
            if hc_port is not None:
                hc_checks.append((hcp_source, hc_port))

        if port_sources or hc_checks:
            inv = _backing_port_inventory(raw_workloads, ns, entry["selector"])
            if inv["backends"] and inv["has_app_port_contract"]:
                for idx in sorted(port_sources):
                    sp = svc_ports[idx]
                    raw_target = sp.get("targetPort") if sp.get("targetPort") is not None else sp.get("port")
                    if not _is_int_port(raw_target):
                        continue
                    proto = str(sp.get("protocol") or DEFAULT_PORT_PROTOCOL).upper()
                    known = {p for pr, p in inv["declared_ports"] if pr == proto}
                    if proto == DEFAULT_PORT_PROTOCOL:
                        known |= inv["all_probe_ports"]
                    if raw_target not in known:
                        sources_str = ", ".join(port_sources[idx])
                        sp_name = str(sp.get("name") or "")
                        sp_label = (
                            f"port {sp.get('port')} ({sp_name}, targetPort {raw_target}/{proto})"
                            if sp_name
                            else f"port {sp.get('port')} (targetPort {raw_target}/{proto})"
                        )
                        reasons.append(
                            f"{sources_str} routes to Service/{svc_name} {sp_label}, which no backing "
                            f"container declares or probes; {inv['summary']}"
                        )

                known_pod_ports = (
                    {p for _, p in inv["declared_ports"]}
                    | inv["all_probe_ports"]
                    | {p.get("nodePort") for p in svc_ports if _is_int_port(p.get("nodePort"))}
                )
                for hc_source, hc_port in hc_checks:
                    if hc_port not in known_pod_ports:
                        reasons.append(
                            f"{hc_source} probes port {hc_port} on Service/{svc_name}, which no backing "
                            f"container declares or probes; {inv['summary']}"
                        )

        if reasons:
            hits.append(
                {
                    "namespace": ns,
                    "object": f"{SERVICE_KIND}/{svc_name}",
                    "severity": "major",
                    "excerpt": "; ".join(reasons),
                    "reconciler": reconciler_of(service.get("metadata") or {}),
                    "release": release_of(service.get("metadata") or {}),
                }
            )
    return hits


COMPUTE_CLASS_LABEL = "cloud.google.com/compute-class"
DEFAULT_COMPUTE_CLASS_LABEL = "cloud.google.com/default-compute-class"
DEFAULT_COMPUTE_CLASS_NON_DAEMONSET_LABEL = "cloud.google.com/default-compute-class-non-daemonset"
_IMPACT_UNTARGETED_COMPUTE_CLASS = (
    "Cluster Autoscaler pre-filtering skips ComputeClass-labeled node pools during "
    "scale-up for workloads lacking cloud.google.com/compute-class, leaving pods "
    "Pending once existing nodes are full."
)


_CONTROLLER_NODE_TAINT_KEYS = {
    "node.kubernetes.io/unschedulable",
    "node.kubernetes.io/not-ready",
    "node.kubernetes.io/unreachable",
    "node.kubernetes.io/memory-pressure",
    "node.kubernetes.io/disk-pressure",
    "node.kubernetes.io/pid-pressure",
    "node.kubernetes.io/network-unavailable",
    "ToBeDeletedByClusterAutoscaler",
    "cloud.google.com/impending-node-termination",
    "node.cloudprovider.kubernetes.io/uninitialized",
}

_AUDITABLE_NODE_POOL_STATUSES = frozenset({"RUNNING", "RUNNING_WITH_ERROR", "RECONCILING"})


def _normalize_taint_effect(effect: str | None) -> str:
    return (effect or "").upper().replace("_", "")


def _pool_has_workload_taints(pool: dict) -> bool:
    config = pool.get("config") or {}
    for t in (config.get("taints") or []):
        effect = _normalize_taint_effect(t.get("effect"))
        if effect in ("NOSCHEDULE", "NOEXECUTE"):
            key = t.get("key", "")
            if key not in _CONTROLLER_NODE_TAINT_KEYS:
                return True
    return False


def _has_compute_class_affinity(node_affinity: dict) -> bool:
    required = node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    for term in required.get("nodeSelectorTerms") or []:
        for expr in term.get("matchExpressions") or []:
            if expr.get("key") == COMPUTE_CLASS_LABEL and expr.get("operator") in ("In", "Exists"):
                return True
    return False


def _namespace_labels(context: dict, ns: str) -> dict:
    for item in context.get("namespaces") or []:
        meta = item.get("metadata") or {}
        if meta.get("name") == ns:
            return meta.get("labels") or {}
    return {}


def _namespace_has_default_compute_class(context: dict, ns_name: str) -> bool:
    labels = _namespace_labels(context, ns_name)
    return bool(
        labels.get(DEFAULT_COMPUTE_CLASS_LABEL)
        or labels.get(DEFAULT_COMPUTE_CLASS_NON_DAEMONSET_LABEL)
    )


def _is_untainted_gp_compute_class(
    cc: dict,
    node_pools: list[dict] | None = None,
) -> bool:
    name = cc.get("metadata", {}).get("name", "")
    if name in ("autopilot", "autopilot-spot", "default") or name.startswith("autopilot-"):
        return False
    annotations = cc.get("metadata", {}).get("annotations") or {}
    if annotations.get("computeclass.cloud.google.com/is-default-class") == "true":
        return False

    spec = cc.get("spec") or {}
    taints = (spec.get("nodePoolConfig") or {}).get("taints") or []
    if any(
        _normalize_taint_effect(t.get("effect")) in ("NOSCHEDULE", "NOEXECUTE")
        and t.get("key") not in _CONTROLLER_NODE_TAINT_KEYS
        for t in taints
    ):
        return False

    for prio in spec.get("priorities") or []:
        if prio.get("gpu") or prio.get("tpu"):
            return False
        for dim in prio.get("dimension") or []:
            if "nvidia.com/gpu" in str(dim) or "tpu" in str(dim):
                return False

    if node_pools:
        manual_pools = set()
        for prio in spec.get("priorities") or []:
            manual_pools.update(prio.get("nodepools") or [])
        if manual_pools:
            target_pools = [p for p in node_pools if p.get("name") in manual_pools]
            if target_pools and all(_pool_has_workload_taints(p) for p in target_pools):
                return False

        cc_pools = [
            p for p in node_pools
            if ((p.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL) == name
        ]
        if cc_pools and all(_pool_has_workload_taints(p) for p in cc_pools):
            return False

    return True


def _tolerates_taint(tolerations: list[dict], taint: dict) -> bool:
    for tol in tolerations:
        op = tol.get("operator", "Equal")
        key = tol.get("key")
        taint_effect = _normalize_taint_effect(taint.get("effect"))
        tol_effect = _normalize_taint_effect(tol.get("effect"))
        if op == "Exists" and not key:
            if not tol_effect or tol_effect == taint_effect:
                return True
            continue
        if key == taint.get("key"):
            if tol_effect and tol_effect != taint_effect:
                continue
            if op == "Exists":
                return True
            if op == "Equal" and tol.get("value", "") == taint.get("value", ""):
                return True
    return False


def _tolerates_pool(tolerations: list[dict], pool: dict) -> bool:
    config = pool.get("config") or {}
    taints = [
        t for t in (config.get("taints") or [])
        if _normalize_taint_effect(t.get("effect")) in ("NOSCHEDULE", "NOEXECUTE")
        and t.get("key") not in _CONTROLLER_NODE_TAINT_KEYS
    ]
    if not taints:
        return True
    return all(_tolerates_taint(tolerations, t) for t in taints)


_ACCELERATOR_RESOURCE_KEYS = frozenset({
    "nvidia.com/gpu",
    "google.com/tpu",
})


def _workload_has_scheduling_constraints(template: dict) -> bool:
    if template.get("nodeSelector"):
        return True
    affinity = template.get("affinity") or {}
    node_affinity = affinity.get("nodeAffinity") or {}
    if (
        node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
        or node_affinity.get("preferredDuringSchedulingIgnoredDuringExecution")
    ):
        return True
    if template.get("tolerations"):
        return True
    if template.get("runtimeClassName"):
        return True
    containers = list(template.get("containers") or []) + list(template.get("initContainers") or [])
    for c in containers:
        res = c.get("resources") or {}
        for k in _ACCELERATOR_RESOURCE_KEYS:
            if _declared(res, "requests", k) or _declared(res, "limits", k):
                return True
    return False


def _pool_satisfies_scheduling_selectors(template: dict, pool: dict) -> bool:
    pool_name = pool.get("name") or ""
    pool_labels = dict((pool.get("config") or {}).get("labels") or {})
    if pool_name:
        pool_labels["cloud.google.com/gke-nodepool"] = pool_name

    for taint in (pool.get("config") or {}).get("taints") or []:
        t_key = taint.get("key", "")
        t_val = taint.get("value", "")
        if t_key in ("kubernetes.io/arch", "beta.kubernetes.io/arch") and t_val:
            pool_labels["kubernetes.io/arch"] = t_val
            pool_labels["beta.kubernetes.io/arch"] = t_val

    node_sel = template.get("nodeSelector") or {}
    for k, v in node_sel.items():
        if k not in pool_labels or pool_labels[k] != v:
            return False

    affinity = template.get("affinity") or {}
    node_affinity = affinity.get("nodeAffinity") or {}
    required = node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    terms = required.get("nodeSelectorTerms") or []
    if terms:
        terms_matched = False
        for term in terms:
            exprs = term.get("matchExpressions") or []
            if not exprs:
                terms_matched = True
                break
            exprs_ok = True
            for expr in exprs:
                key = expr.get("key")
                op = expr.get("operator")
                values = expr.get("values") or []
                if op in ("In", "Equal"):
                    if key not in pool_labels or pool_labels[key] not in values:
                        exprs_ok = False
                        break
                elif op == "Exists":
                    if key not in pool_labels:
                        exprs_ok = False
                        break
                elif op in ("NotIn", "NotEqual"):
                    if key in pool_labels and pool_labels[key] in values:
                        exprs_ok = False
                        break
                elif op == "DoesNotExist":
                    if key in pool_labels:
                        exprs_ok = False
                        break
            if exprs_ok:
                terms_matched = True
                break
        if not terms_matched:
            return False

    return True


def _gke_effective_tolerations(template: dict) -> list[dict]:
    """Pod template tolerations plus GKE admission-injected tolerations for
    ComputeClass selection (nodeSelector or required nodeAffinity), gVisor,
    accelerators, and ARM64."""
    pod_tolerations = [t for t in template.get("tolerations") or [] if isinstance(t, dict)]

    def _append_unique(tol: dict) -> None:
        if tol not in pod_tolerations:
            pod_tolerations.append(tol)

    node_sel = template.get("nodeSelector") or {}
    cc_value = node_sel.get(COMPUTE_CLASS_LABEL)
    if cc_value:
        _append_unique(
            {
                "key": COMPUTE_CLASS_LABEL,
                "operator": TAINT_OPERATOR_EQUAL,
                "value": str(cc_value),
                "effect": TAINT_EFFECT_NO_SCHEDULE,
            }
        )
    if template.get("runtimeClassName") == GVISOR_RUNTIME_CLASS:
        _append_unique({"key": GVISOR_SANDBOX_TAINT_KEY, "operator": TAINT_OPERATOR_EXISTS})
    for container in _qos_containers({"template": template}):
        if not isinstance(container, dict):
            continue
        resources = container.get("resources") or {}
        for res_name in _ACCELERATOR_RESOURCE_KEYS:
            if _declared(resources, RESOURCES_REQUESTS_FIELD, res_name) or _declared(
                resources, RESOURCES_LIMITS_FIELD, res_name
            ):
                _append_unique({"key": res_name, "operator": TAINT_OPERATOR_EXISTS})
    is_arm64 = any(node_sel.get(arch_key) == ARCH_ARM64_VALUE for arch_key in ARCH_LABEL_KEYS)
    affinity = template.get("affinity") or {}
    node_affinity = affinity.get("nodeAffinity") or {}
    required = node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    for term in required.get("nodeSelectorTerms") or []:
        if not isinstance(term, dict):
            continue
        for expr in term.get("matchExpressions") or []:
            if not isinstance(expr, dict):
                continue
            key = expr.get("key")
            operator = expr.get("operator")
            values = expr.get("values") or []
            if key == COMPUTE_CLASS_LABEL and operator in NODE_AFFINITY_VALUE_OPS:
                for value in values:
                    if value:
                        _append_unique(
                            {
                                "key": COMPUTE_CLASS_LABEL,
                                "operator": TAINT_OPERATOR_EQUAL,
                                "value": str(value),
                                "effect": TAINT_EFFECT_NO_SCHEDULE,
                            }
                        )
            elif key in ARCH_LABEL_KEYS and operator in NODE_AFFINITY_VALUE_OPS and ARCH_ARM64_VALUE in values:
                is_arm64 = True
    if is_arm64:
        _append_unique({"key": ARCH_PRIMARY_LABEL_KEY, "operator": TAINT_OPERATOR_EQUAL, "value": ARCH_ARM64_VALUE})
    return pod_tolerations


def check_untargeted_compute_class_workload(workload: dict, context: dict) -> dict | None:
    """A workload on a ComputeClass cluster omitting cloud.google.com/compute-class.

    On GKE 1.35.6+, Cluster Autoscaler pre-filters node pools bound to a
    ComputeClass and skips them during primary scale-up simulations unless the
    pending pod explicitly requests that ComputeClass.
    """
    if workload.get("kind") not in SCALABLE_WORKLOAD_KINDS:
        return None

    template = workload.get("template") or {}
    node_selector = dict(template.get("nodeSelector") or {})
    if COMPUTE_CLASS_LABEL in node_selector:
        return None

    affinity = template.get("affinity") or {}
    node_affinity = affinity.get("nodeAffinity") or {}
    if _has_compute_class_affinity(node_affinity):
        return None

    if _namespace_has_default_compute_class(context, workload.get("ns", "")):
        return None

    compute_classes = context.get("compute_classes") or []
    if not compute_classes:
        return None

    # Check if there is a cluster-wide default ComputeClass
    for cc in compute_classes:
        if cc.get("metadata", {}).get("name") == "default":
            return None
        annotations = cc.get("metadata", {}).get("annotations") or {}
        if annotations.get("computeclass.cloud.google.com/is-default-class") == "true":
            return None

    node_pools = context.get("node_pools") or []
    if not node_pools:
        return None

    nodes = context.get("nodes") or []
    live_nodes_by_pool: dict[str, int] = {}
    for n in nodes:
        pool_name = (n.get("metadata", {}).get("labels") or {}).get("cloud.google.com/gke-nodepool") or ""
        if pool_name:
            live_nodes_by_pool[pool_name] = live_nodes_by_pool.get(pool_name, 0) + 1

    def _pool_is_active_capacity(p: dict) -> bool:
        status = p.get("status")
        if status not in _AUDITABLE_NODE_POOL_STATUSES:
            return False
        autoscaling = p.get("autoscaling")
        if autoscaling and autoscaling.get("enabled"):
            return True
        return live_nodes_by_pool.get(p.get("name", ""), 0) > 0

    untainted_pools = [
        p for p in node_pools
        if _pool_is_active_capacity(p) and not _pool_has_workload_taints(p)
    ]
    if not untainted_pools:
        return None

    # If any untainted active pool does not carry a ComputeClass, general capacity is available
    if any(not ((p.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL) for p in untainted_pools):
        return None

    # Workload pod spec must not tolerate the taints on any remaining non-ComputeClass pool with active capacity
    non_cc_pools = [
        p for p in node_pools
        if _pool_is_active_capacity(p)
        and not ((p.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL)
    ]
    pod_tolerations = _gke_effective_tolerations(template)
    if non_cc_pools and any(
        _tolerates_pool(pod_tolerations, p) and _pool_satisfies_scheduling_selectors(template, p)
        for p in non_cc_pools
    ):
        return None

    # Determine single_compute_class:
    # Workloads with scheduling constraints route to manual remediation
    untainted_gp_ccs = [cc for cc in compute_classes if _is_untainted_gp_compute_class(cc, node_pools=node_pools)]
    untainted_gp_names = [cc.get("metadata", {}).get("name") for cc in untainted_gp_ccs if cc.get("metadata", {}).get("name")]

    has_constraints = _workload_has_scheduling_constraints(template)
    if not has_constraints and len(untainted_gp_names) == 1:
        candidate_cc = untainted_gp_names[0]
        cc_pool_labels = {
            ((p.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL)
            for p in untainted_pools
        }
        if candidate_cc in cc_pool_labels:
            single_cc = candidate_cc
        else:
            single_cc = ""
    else:
        single_cc = ""

    if single_cc:
        reason_str = f" (target class: {single_cc})"
    elif has_constraints:
        reason_str = " (manual remediation: workload has scheduling constraints)"
    else:
        reason_str = " (multiple/unmatched untainted ComputeClasses)"

    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": (
            f"workload omits {COMPUTE_CLASS_LABEL} on ComputeClass-backed cluster"
            + reason_str
        ),
        "single_compute_class": single_cc,
    }


def _node_networking_marks(template: dict) -> list[str]:
    """What makes this pod template a node-networking agent, as the excerpt
    states it; empty when nothing does: the host network together with a
    network capability, or a host mount of a network plug-in directory."""
    marks = []
    if template.get("hostNetwork") is True:
        added = set()
        for container in (template.get("containers") or []) + (template.get("initContainers") or []):
            if not isinstance(container, dict):
                continue
            capabilities = (container.get("securityContext") or {}).get("capabilities") or {}
            added.update(str(c) for c in capabilities.get("add") or [])
        held = [c for c in NETWORK_CAPABILITIES if c in added]
        if held:
            marks.append(
                NETWORK_DAEMONSET_MARK_HOST_NETWORK.format(capabilities=NETWORK_DAEMONSET_CAPABILITY_JOIN.join(held))
            )
    mounts = []
    for volume in template.get("volumes") or []:
        if not isinstance(volume, dict) or not isinstance(volume.get(HOST_PATH_VOLUME), dict):
            continue
        path = str(volume[HOST_PATH_VOLUME].get("path") or "")
        normalized = path.rstrip(HOST_PATH_SEPARATOR)
        under_cni_directory = any(
            normalized == directory or normalized.startswith(directory + HOST_PATH_SEPARATOR)
            for directory in CNI_HOST_DIRECTORIES
        )
        if under_cni_directory or normalized == GKE_CNI_BINARY_DIRECTORY:
            mark = NETWORK_DAEMONSET_MARK_CNI_MOUNT.format(path=path)
            if mark not in mounts:
                mounts.append(mark)
    more = len(mounts) - NETWORK_DAEMONSET_MAX_MOUNTS_NAMED
    marks.extend(mounts[:NETWORK_DAEMONSET_MAX_MOUNTS_NAMED])
    if more > 0:
        marks.append(NETWORK_DAEMONSET_MORE_MOUNTS.format(more=more, plural=_plural(more)))
    return marks


def _plural(count: int) -> str:
    return PLURAL_SUFFIX if count != 1 else ""


def _is_node_state_taint(key) -> bool:
    """A taint that describes a node's state or start-up, not a node pool: the
    ones the DaemonSet controller tolerates by itself, the node lifecycle's,
    and the start-up taints a node sheds once it is ready."""
    return (
        key in _CONTROLLER_NODE_TAINT_KEYS
        or key in NODE_STATE_TAINT_KEYS
        or key in NODE_STARTUP_TAINT_KEYS
        or str(key or "").startswith(NODE_STARTUP_TAINT_KEY_PREFIXES)
    )


def _node_selector_requirement_holds(requirement: dict, values_by_key: dict) -> bool:
    """One `matchExpressions` or `matchFields` entry against a node's labels or
    fields, with the operators the scheduler knows. Anything else matches
    nothing, as an entry the API server would have refused."""
    if not isinstance(requirement, dict):
        return False
    key, operator = requirement.get("key"), requirement.get("operator")
    wanted = [str(v) for v in requirement.get("values") or []]
    present = key in values_by_key
    actual = str(values_by_key.get(key, ""))
    if operator == NODE_SELECTOR_OP_IN:
        return present and actual in wanted
    if operator == NODE_SELECTOR_OP_NOT_IN:
        return not present or actual not in wanted
    if operator == NODE_SELECTOR_OP_EXISTS:
        return present
    if operator == NODE_SELECTOR_OP_DOES_NOT_EXIST:
        return not present
    if operator in (NODE_SELECTOR_OP_GT, NODE_SELECTOR_OP_LT):
        try:
            have, bound = int(actual), int(wanted[0])
        except (ValueError, IndexError):
            return False
        return present and (have > bound if operator == NODE_SELECTOR_OP_GT else have < bound)
    return False


def _node_admits_daemon_pod(template: dict, node: dict) -> bool:
    """Whether the template's `nodeSelector` and required node affinity admit
    this node, which is the DaemonSet controller's test before it reads taints.

    Written against the Node rather than reusing 3.24's
    `_pool_satisfies_scheduling_selectors`, which reads a pool's configured
    labels, takes an empty affinity term as matching every node and skips an
    operator it does not know: each would report a node the DaemonSet's own
    affinity excludes. `upgrade_retrospective._node_satisfies` is a third
    reader of the same fields and also lets an empty term match every node.
    """
    meta = node.get("metadata") or {}
    labels = meta.get("labels") or {}
    for key, value in (template.get("nodeSelector") or {}).items():
        if key not in labels or labels[key] != value:
            return False
    required = (
        ((template.get("affinity") or {}).get("nodeAffinity") or {}).get("requiredDuringSchedulingIgnoredDuringExecution")
        or {}
    )
    terms = required.get("nodeSelectorTerms") or []
    if not terms:
        return True
    fields = {NODE_NAME_FIELD: meta.get("name", "")}
    for term in terms:
        if not isinstance(term, dict):
            continue
        expressions = term.get("matchExpressions") or []
        field_matches = term.get("matchFields") or []
        # A term with neither matches no node.
        if not expressions and not field_matches:
            continue
        if all(_node_selector_requirement_holds(e, labels) for e in expressions) and all(
            _node_selector_requirement_holds(f, fields) for f in field_matches
        ):
            return True
    return False


def _taint_text(taint: dict) -> str:
    key = taint.get("key", "")
    value = taint.get("value")
    return f"{key}={value}:{taint.get('effect', '')}" if value else f"{key}:{taint.get('effect', '')}"


def _uncovered_taint_text(taint: str, nodes_by_pool: dict[str, int]) -> str:
    """One untolerated taint with where it is, for the excerpt: its node pools
    by name, the first `NETWORK_DAEMONSET_MAX_POOLS_NAMED` of them, and how
    many nodes carry it. The key `""` holds the nodes with no node pool label."""
    pools = sorted(name for name in nodes_by_pool if name)
    where = []
    if pools:
        named = pools[:NETWORK_DAEMONSET_MAX_POOLS_NAMED]
        more = len(pools) - len(named)
        where.append(
            f"{NETWORK_DAEMONSET_POOL_NOUN}{_plural(len(pools))} {NETWORK_DAEMONSET_POOL_JOIN.join(named)}"
            + (NETWORK_DAEMONSET_MORE_POOLS.format(more=more) if more else "")
        )
    if nodes_by_pool.get(""):
        where.append(NETWORK_DAEMONSET_UNLABELLED_NODES)
    total = sum(nodes_by_pool.values())
    return NETWORK_DAEMONSET_TAINT_WHERE.format(
        taint=taint,
        where=NETWORK_DAEMONSET_WHERE_JOIN.join(where),
        count=NETWORK_DAEMONSET_NODE_COUNT.format(total=total, plural=_plural(total)),
    )


def check_network_daemonset_missing_toleration(context: dict) -> list[dict]:
    """§3.27 -- a node-networking DaemonSet with no toleration for a taint on a
    node pool that has nodes.

    The DaemonSet controller places a pod on every node the template's node
    selector and affinity admit and whose taints it tolerates, and counts only
    those nodes in `status.desiredNumberScheduled`. A pool tainted after the
    agent was written -- a ComputeClass pool, a dedicated pool -- therefore
    runs without it while the DaemonSet reports every pod ready.

    Read from the Node objects rather than from `gcloud container node-pools
    list`: a node's own taints and labels are what the controller reads, the
    dump already holds them, and a pool with no node has nothing to cover.
    S1 does not bind `kube-system` on a Standard cluster: GKE's documented
    ip-masq-agent manifest is for Standard and is applied there by the
    cluster's owner. The other system namespaces stay excluded, as objects
    that are not the owner's to edit. On Autopilot S1 binds whole, because there "GKE
    always deploys an `ip-masq-agent` DaemonSet" itself
    (docs.cloud.google.com/kubernetes-engine/docs/concepts/ip-masquerade-agent)
    and the system namespaces hold GKE's objects only. A host-network DaemonSet
    an allowlist admitted to a user namespace is still read. S2 and S4 bind
    everywhere, and so does the annotation GKE puts on the components it
    manages.
    """
    nodes = [n for n in context.get(CONTEXT_NODES) or [] if isinstance(n, dict)]
    autopilot = bool(context.get(CONTEXT_AUTOPILOT))
    hits = []
    for item in context.get(CONTEXT_RAW_WORKLOADS) or []:
        if item.get("kind") != DAEMONSET_KIND or _is_excluded_object(item, system_namespaces=False):  # S2, S4
            continue
        meta = item.get("metadata") or {}
        namespace = meta.get("namespace", "")
        if _is_system_namespace(namespace) and (autopilot or namespace != OWNER_APPLIED_SYSTEM_NAMESPACE):  # S1
            continue
        if (meta.get("annotations") or {}).get(_GKE_COMPONENT_ANNOTATION):
            continue
        template = ((item.get("spec") or {}).get("template") or {}).get("spec") or {}
        marks = _node_networking_marks(template)
        if not marks:
            continue
        tolerations = [t for t in template.get("tolerations") or [] if isinstance(t, dict)]
        # taint text -> node pool name -> nodes carrying it untolerated
        uncovered: dict[str, dict[str, int]] = {}
        uncovered_nodes = 0
        for node in nodes:
            if not _node_admits_daemon_pod(template, node):
                continue
            pool_name = ((node.get("metadata") or {}).get("labels") or {}).get(NODE_POOL_LABEL) or ""
            untolerated = [
                t for t in (node.get("spec") or {}).get("taints") or []
                if isinstance(t, dict)
                and _normalize_taint_effect(t.get("effect")) in TAINT_EFFECTS_KEEPING_PODS_OFF
                and not _is_node_state_taint(t.get("key"))
                and not _tolerates_taint(tolerations, t)
            ]
            if not untolerated or any(t.get("key") in PLATFORM_SEPARATION_TAINT_KEYS for t in untolerated):
                continue
            uncovered_nodes += 1
            for text in {_taint_text(t) for t in untolerated}:
                by_pool = uncovered.setdefault(text, {})
                by_pool[pool_name] = by_pool.get(pool_name, 0) + 1
        if not uncovered:
            continue
        excerpt = (
            NETWORK_DAEMONSET_EXCERPT_LEAD.format(kind=DAEMONSET_KIND, marks=NETWORK_DAEMONSET_LIST_JOIN.join(marks))
            + NETWORK_DAEMONSET_EXCERPT_NODES.format(uncovered=uncovered_nodes, total=len(nodes))
            + NETWORK_DAEMONSET_SENTENCE_END
        )
        status = item.get("status") or {}
        desired, ready = status.get(DAEMONSET_STATUS_DESIRED), status.get(DAEMONSET_STATUS_READY)
        if all(isinstance(v, int) and not isinstance(v, bool) for v in (desired, ready)):
            excerpt += NETWORK_DAEMONSET_EXCERPT_READY.format(ready=ready, desired=desired)
        excerpt += NETWORK_DAEMONSET_EXCERPT_TAINTS.format(
            taints=NETWORK_DAEMONSET_LIST_JOIN.join(
                _uncovered_taint_text(text, uncovered[text]) for text in sorted(uncovered)
            )
        )
        hits.append(
            {
                "namespace": meta.get("namespace", ""),
                "object": f"{DAEMONSET_KIND}/{meta.get('name', '')}",
                "excerpt": excerpt,
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return hits


# --------------------------------------------------------------------------- #
# obtainability-audit §3.28 `image-pull-failing`: a workload with a pod that
# has failed to pull an image for ten minutes or more.
#
# The event watcher alerts on a failing pull once for the same pods and then
# stays quiet while the kubelet keeps retrying, so nothing says the pull is
# still failing a day later. This check is that standing record. It states
# what the pod's status states and leaves the diagnosis to the alert's
# triage: the finding carries no cause of its own beyond the kubelet's stated
# reason, from a closed set.
#
# This stream's dump holds no pods (`DUMP_COMMAND_KINDS` says why), and a fleet
# whose workloads are all available and rolled out reads none: the dump's own
# workload status decides whether the one pod read below is issued at all.
# --------------------------------------------------------------------------- #

PODS_KIND = "pods"
# Pods that have a node and have not started. Phase Pending includes "the time
# spent downloading container images" (Kubernetes, Pod Lifecycle), so a pod
# whose image was never pulled is in it. A pod with no node has no kubelet to
# pull for it: `spec.nodeName!=` keeps a stock-out's unschedulable pods out of
# the read.
PULL_WAITING_PODS_QUERY = {"fieldSelector": "status.phase=Pending,spec.nodeName!="}
# The most pages of `collector_run.PAGE_SIZE` this read takes: two thousand
# pods that have a node and have not started. Past it the check is not
# evaluated on the cluster, which says more than a partial read would.
PULL_WAITING_PODS_MAX_PAGES = 4
_PULL_FAILURE_REASONS = ("ErrImagePull", "ImagePullBackOff")
# How long a pull must have been failing before the workload is named. A pod
# that fails for a minute in a rollout is not a finding. Ten minutes is
# Kubernetes' own line for a stalled rollout (`progressDeadlineSeconds`
# defaults to 600), it outlasts the time a new IAM grant takes to work
# ("typically 2 minutes, potentially 7 minutes or longer"), and by then the
# kubelet's back-off (ten seconds, doubling, to its 300-second limit) has
# failed six attempts.
IMAGE_PULL_FAILING_MIN_SECONDS = 600
# The pod conditions after whose turn to True a pull can begin: the sandbox is
# up, and the init containers are done.
_PULL_PRECEDING_CONDITIONS = ("PodReadyToStartContainers", "Initialized")
_CONDITION_TRUE = "True"
_DAEMONSET_KIND = "DaemonSet"
# What the kubelet's message is read for. A reason is stated only in the three
# forms a live pull showed, each of which names what it is about; any other
# wording states no reason here, because the same words are said of other
# faults ("not found" of a platform with no manifest, a timeout of a slow
# copy, a refusal of a mirror or of a token service on another host such as
# `auth.docker.io`). The message is the waiting container's own, so the
# reference it resolved is this container's image as the runtime spells it.
#
# Refused: a 401 or 403 status for a request to the image's registry host.
_REGISTRY_STATUS_RE = re.compile(
    r"unexpected status from [A-Z]+ request to https://(?P<host>[^/\s]+)/\S*: (?P<status>401 Unauthorized|403 Forbidden)"
)
# Not found: the reference the runtime resolved, quoted and then repeated
# before these words (`failed to resolve reference "<ref>": <ref>: not found`).
_PULL_NOT_FOUND_RE = re.compile(r'"(?P<ref>[^"\s]+)": (?P=ref): not found')
# Not resolved: a lookup of the image's registry host, named without its port
# as the resolver names it, that ends in these words.
_PULL_HOST_UNRESOLVED_TEMPLATE = r"lookup {host}(?: on \S+)?: no such host"
_HOST_PORT_SEPARATOR = ":"
# Container Registry's four hosts and Artifact Registry's per-location Docker
# hosts, matched whole. On GKE a pull from one of these with no pull secret
# runs as the node service account; a pull from any other registry with no
# pull secret carries no credential, so the excerpt says the first only here.
_GOOGLE_REGISTRY_HOST_RE = re.compile(r"(?:(?:us|eu|asia)\.)?gcr\.io|[a-z0-9-]+-docker\.pkg\.dev")
# The stated reasons a finding may carry: this closed set, never the
# kubelet's text, which can hold a signed URL.
_PULL_REASON_NOT_FOUND = "the image was not found"
_PULL_REASON_NOT_RESOLVED = "the registry's host name did not resolve"
_PULL_REASON_REFUSED = "the registry refused the pull ({statuses})"
_PULL_REASON_CLAUSE = "the kubelet's stated reason: {reasons}"
_PULL_NO_REASON_CLAUSE = "the kubelet's message states no reason this check reads"
_PULL_EXCERPT_LEAD = "At this audit's read: "
_PULL_PART_JOINER = "; "
_PULL_LIST_JOINER = ", "
_PULL_CONTAINER_LINE = "{container}: {pods} could not pull {image}, waiting since {since}"
_PULL_ONE_POD = "1 pod"
_PULL_MANY_PODS = "{count} pods"
_PULL_AVAILABILITY_NOTE = "{available} of {counted} pods of the workload are available"
# The path the pull ran on, as the pods' own specs name it. The texts say what
# a spec names and nothing a Secret read would show: not that a named pull
# secret was the credential used, nor that it expired.
_PULL_PATH_UNNAMED_NOTE = "the pods name no pull secret"
_PULL_NODE_IDENTITY_NOTE = "the pods name no pull secret, so the pull runs as the node service account"
_PULL_PATH_NAMED_NOTE = "the pods name {named}"
_PULL_REF_ONE = "pull secret"
_PULL_REF_MANY = "pull secrets"
# A workload whose waiting pods disagree, as in a rolling update that added or
# dropped the reference: one clause per group, each with its count.
_PULL_MIXED_NOTE = "of the waiting pods, {groups}"
_PULL_MIXED_UNNAMED = "{count} name no pull secret"
_PULL_MIXED_NODE_IDENTITY = "{count} name no pull secret, so their pull runs as the node service account"
_PULL_MIXED_NAMED = "{count} name {named}"
_IMPACT_IMAGE_PULL_FAILING = (
    "The pods that need this image cannot start. A restart, a node drain, an upgrade "
    "or a scale-up takes capacity away until the pull works, and where older pods "
    "still serve, the rollout cannot finish. The alert for a failing pull is sent "
    "once for the same pods; this finding is filed at each run that finds a pod ten "
    "minutes into a failed pull."
)
# Why the pod read did not answer, in plain words: the reason reaches the
# run's report. The exit code and the stderr go to the collector's log.
_PULL_READ_UNEVALUATED = (
    "{prefix} the pods that have a node and have not started {what}, so a failing "
    "image pull could not be established. This check cleared nothing on this cluster."
)
_PULL_READ_FAILED = "could not be read"
_PULL_READ_TIMED_OUT = "could not be read in time"
_PULL_READ_TOO_MANY = "are more than the {pods} this check reads on one cluster"
_PULL_READ_NOT_A_LIST = "came back as something other than a list of pods"
_PULL_READ_LOG = "{slug}: the pod read did not answer (rc={rc}): {stderr}"


def pod_availability(item: dict) -> tuple[int, int]:
    """`(counted, available)` for one Deployment, StatefulSet or DaemonSet, from
    its own status: the pods its controller counts, and the ones it counts
    available. A pod that cannot pull its image is counted and never
    available, the surge pod of a Deployment's rollout included."""
    status = item.get("status") or {}
    if item.get("kind") == _DAEMONSET_KIND:
        counted, available = status.get("desiredNumberScheduled"), status.get("numberAvailable")
    else:
        counted, available = status.get("replicas"), status.get("availableReplicas")
    return (counted if isinstance(counted, int) else 0, available if isinstance(available, int) else 0)


def _rollout_unfinished(item: dict, counted: int) -> bool:
    """Whether the workload's status counts fewer pods on its current template
    than it counts pods. A DaemonSet counts a node available from its old pod,
    so the surge pod of its rollout lowers neither count `pod_availability`
    reads; this one it does lower."""
    status = item.get("status") or {}
    updated = status.get("updatedNumberScheduled" if item.get("kind") == _DAEMONSET_KIND else "updatedReplicas")
    return isinstance(updated, int) and updated < counted


def workloads_short_of_pods(raw_workloads: list[dict], workloads: list[dict]) -> dict[tuple[str, str, str], tuple[int, int]]:
    """`{(kind, namespace, name): (counted, available)}` for each workload this
    audit judges whose status counts a pod that is not available, or whose
    rollout is not finished. These are the workloads a pod can be failing a
    pull for, and the only ones the pod read is issued and judged for."""
    judged = {(w["kind"], w["ns"], w["name"]) for w in workloads}
    out = {}
    for item in raw_workloads:
        meta = item.get("metadata") or {}
        key = (item.get("kind", ""), meta.get("namespace", ""), meta.get("name", ""))
        counted, available = pod_availability(item)
        if key in judged and (counted > available or _rollout_unfinished(item, counted)):
            out[key] = (counted, available)
    return out


def _pod_pull_refs(item: dict) -> list[str]:
    """The names under `imagePullSecrets` on the pod itself, in order. The
    pod's spec and not the template's: the ServiceAccount admission plugin
    copies an account's references onto the pod, so the pod shows the path the
    pull ran on."""
    refs = (item.get("spec") or {}).get("imagePullSecrets") or []
    return [str(ref.get("name") or "") for ref in refs if isinstance(ref, dict) and ref.get("name")]


def _pull_waiting_states(item: dict) -> dict[str, dict]:
    """`{container: {"message", "last_ran"}}` for the containers of this pod,
    init containers included, that wait on a failed image pull: the kubelet's
    waiting message, and when the container last finished a run, if it ever
    ran (a container that exited and cannot pull again has waited since then,
    not since the pod started). Empty for a terminating pod: its pull failure
    is on the way out with it."""
    if (item.get("metadata") or {}).get("deletionTimestamp"):
        return {}
    status = item.get("status") or {}
    out = {}
    for cs in (status.get("containerStatuses") or []) + (status.get("initContainerStatuses") or []):
        waiting = (cs.get("state") or {}).get("waiting") or {}
        if waiting.get("reason") in _PULL_FAILURE_REASONS:
            last_ran = ((cs.get("lastState") or {}).get("terminated") or {}).get("finishedAt")
            out[cs.get("name", "")] = {"message": str(waiting.get("message") or ""), "last_ran": _rfc3339(str(last_ran or ""))}
    return out


def _pull_could_start(item: dict) -> float | None:
    """Epoch seconds from which a pull in this pod could have been failing, or
    `None` when the pod carries no start time.

    Not `status.startTime` alone, which is when the kubelet took the pod: an
    init container may run for twenty minutes before the main image is pulled
    for the first time. The latest of these recorded times is used: the start
    time, the conditions after which a pull can begin
    (`_PULL_PRECEDING_CONDITIONS`) turning True, and the last init container
    to finish (the next init container's pull begins after it). A second
    container's pull that began only after a first container's long pull is
    not told apart: its wait is counted from the same time."""
    status = item.get("status") or {}
    started = _rfc3339(str(status.get("startTime") or ""))
    if started is None:
        return None
    stamps = [
        str(condition.get("lastTransitionTime") or "")
        for condition in status.get("conditions") or []
        if condition.get("type") in _PULL_PRECEDING_CONDITIONS and condition.get("status") == _CONDITION_TRUE
    ]
    stamps += [
        str(((cs.get("state") or {}).get("terminated") or {}).get("finishedAt") or "")
        for cs in status.get("initContainerStatuses") or []
    ]
    return max([started, *(t for t in map(_rfc3339, stamps) if t is not None)])


def pull_waiting_pod_record(item: dict) -> dict:
    """What `image-pull-failing` keeps of one pod of its read."""
    meta = item.get("metadata") or {}
    return {
        "ns": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "labels": meta.get("labels") or {},
        "owners": _controller_refs(meta),
        "image_refs": _pod_image_refs(item),
        "pull_waiting": _pull_waiting_states(item),
        "pull_refs": _pod_pull_refs(item),
        "pull_could_start": _pull_could_start(item),
    }


def _pod_belongs_to(pod: dict, workload: dict) -> bool:
    """Whether this pod is the workload's: its labels match the workload's
    selector, and its owner resolves to the workload (`_pod_workload_ref`: the
    workload itself, or for a Deployment a ReplicaSet named for it). Both,
    because a bare ReplicaSet can share a name prefix and a stray pod can share
    labels."""
    if pod.get("ns") != workload["ns"]:
        return False
    if not selector_matches((workload.get("spec") or {}).get("selector") or {}, pod.get("labels") or {}):
        return False
    return _pod_workload_ref(pod, [workload]) == f"{workload['kind']}/{workload['name']}"


def _image_registry_host(image: str) -> str:
    """The registry host an image reference names, or "" when it names none
    (a bare `app:1.0` resolves to the runtime's default registry)."""
    first, slash, _ = image.partition("/")
    return first if slash and ("." in first or ":" in first) else ""


def stated_pull_failure(messages: list[str], image: str) -> str:
    """What the kubelet's messages say went wrong with this pull, as text from
    a closed set, or "" when they state nothing this check reads. Every pod's
    message is read: a back-off message may carry no cause ("Back-off pulling
    image" and nothing more), and another pod of the workload may still state it.
    Pods, and attempts within one message, that state different things give
    each, in a fixed order.

    Each reason is read only in a form that names what it is about: the
    resolved reference followed by "not found", a lookup of the image's
    registry host that does not resolve, and the registry's own 401 or 403 for
    a request to that host, one per attempt the kubelet made."""
    host = _image_registry_host(image)
    host_name = host.partition(_HOST_PORT_SEPARATOR)[0]
    unresolved_re = re.compile(_PULL_HOST_UNRESOLVED_TEMPLATE.format(host=re.escape(host_name))) if host_name else None
    not_found = unresolved = False
    statuses: list[str] = []
    for message in messages:
        not_found = not_found or bool(_PULL_NOT_FOUND_RE.search(message))
        unresolved = unresolved or bool(unresolved_re and unresolved_re.search(message))
        statuses += [m.group("status") for m in _REGISTRY_STATUS_RE.finditer(message) if m.group("host") == host]
    reasons = []
    if not_found:
        reasons.append(_PULL_REASON_NOT_FOUND)
    if unresolved:
        reasons.append(_PULL_REASON_NOT_RESOLVED)
    if statuses:
        reasons.append(_PULL_REASON_REFUSED.format(statuses=_PULL_LIST_JOINER.join(dict.fromkeys(statuses))))
    return _PULL_PART_JOINER.join(reasons)


def _named_pull_refs(names: tuple[str, ...]) -> str:
    """`pull secret `a`` or `pull secrets `a`, `b``, in the pod's order."""
    noun = _PULL_REF_ONE if len(names) == 1 else _PULL_REF_MANY
    return f"{noun} {_PULL_LIST_JOINER.join(f'`{name}`' for name in names)}"


def _pull_path_note(ref_lists: list[tuple[str, ...]], google_registry: bool) -> str:
    """What the waiting pods' own specs say about the path their pull ran on:
    one entry of `ref_lists` per waiting pod, empty for a pod that names no
    pull secret. `google_registry` says every waited image is on a Google
    registry host, the one case where a pull with no pull secret is known to
    run as the node service account."""
    groups = list(dict.fromkeys(ref_lists))
    if groups == [()]:
        return _PULL_NODE_IDENTITY_NOTE if google_registry else _PULL_PATH_UNNAMED_NOTE
    if len(groups) == 1:
        return _PULL_PATH_NAMED_NOTE.format(named=_named_pull_refs(groups[0]))
    unnamed = _PULL_MIXED_NODE_IDENTITY if google_registry else _PULL_MIXED_UNNAMED
    clauses = [
        _PULL_MIXED_NAMED.format(count=ref_lists.count(names), named=_named_pull_refs(names))
        if names
        else unnamed.format(count=ref_lists.count(names))
        for names in groups
    ]
    return _PULL_MIXED_NOTE.format(groups=_PULL_PART_JOINER.join(clauses))


def check_image_pull_failing(workload: dict, context: dict) -> dict | None:
    """3.28 -- a workload with a pod that has failed to pull an image for
    `IMAGE_PULL_FAILING_MIN_SECONDS` or more, at this run's read of the pods.

    One hit per workload. Each container line counts the pods that have waited
    that long on the image and gives the earliest time the wait began; the
    kubelet's stated reason follows where its message states one. The last two
    parts are the workload's own availability count and the path the pull ran
    on, from the pods' own specs: the pull secrets a pod names, or none, which
    on a Google registry means the node identity. Quiet for a pod younger than
    the minimum, a terminating pod, a pod that is pulling
    (`ContainerCreating`), and a workload the read did not run for
    (`workloads_short_of_pods`).

    The minimum is each pod's own, on every run: a workload whose failing pods
    were all replaced within the last ten minutes is not named by that run,
    and is named again by the next. Nothing here remembers the run before.
    """
    read_at = context.get("pull_waiting_read_at")
    key = (workload["kind"], workload["ns"], workload["name"])
    availability = (context.get("pod_availability") or {}).get(key)
    if read_at is None or availability is None:
        return None
    waited: dict[tuple[str, str], list[float]] = {}
    messages: dict[tuple[str, str], list[str]] = {}
    ref_lists: list[tuple[str, ...]] = []
    for pod in context.get("pull_waiting_pods") or []:
        if not _pod_belongs_to(pod, workload):
            continue
        could_start = pod.get("pull_could_start")
        counted_pod = False
        for container, state in (pod.get("pull_waiting") or {}).items():
            pull = (container, (pod.get("image_refs") or {}).get(container, ""))
            messages.setdefault(pull, []).append(state["message"])
            if could_start is None:
                continue
            since = max(could_start, state["last_ran"] or could_start)
            if read_at - since >= IMAGE_PULL_FAILING_MIN_SECONDS:
                waited.setdefault(pull, []).append(since)
                counted_pod = True
        if counted_pod:
            ref_lists.append(tuple(pod.get("pull_refs") or ()))
    if not waited:
        return None
    lines = []
    for (container, image), sinces in sorted(waited.items()):
        since = datetime.datetime.fromtimestamp(min(sinces), datetime.timezone.utc).strftime(TIMESTAMP_FORMAT)
        pods = _PULL_ONE_POD if len(sinces) == 1 else _PULL_MANY_PODS.format(count=len(sinces))
        lines.append(_PULL_CONTAINER_LINE.format(container=container, pods=pods, image=image, since=since))
        reasons = stated_pull_failure(messages[(container, image)], image)
        lines.append(_PULL_REASON_CLAUSE.format(reasons=reasons) if reasons else _PULL_NO_REASON_CLAUSE)
    counted, available = availability
    lines.append(_PULL_AVAILABILITY_NOTE.format(available=available, counted=counted))
    google_registry = all(_GOOGLE_REGISTRY_HOST_RE.fullmatch(_image_registry_host(image)) for _, image in waited)
    lines.append(_pull_path_note(ref_lists, google_registry))
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": _PULL_EXCERPT_LEAD + _PULL_PART_JOINER.join(lines)}


def _pull_read_failure(
    result: Run,
    *,
    max_pages: int = PULL_WAITING_PODS_MAX_PAGES,
    item_noun: str | None = None,
) -> str:
    """Why a paged pod or PodMetrics read did not answer, in plain words."""
    if result.rc == TIMEOUT_RC:
        return _PULL_READ_TIMED_OUT
    if result.rc != 0:
        return _PULL_READ_FAILED
    if result.stderr.endswith(PAGE_CEILING_FORMAT.format(pages=max_pages)):
        if item_noun is not None:
            return OBSERVABILITY_QUERY_TOO_MANY.format(limit=max_pages * PAGE_SIZE, items=item_noun)
        return _PULL_READ_TOO_MANY.format(pods=max_pages * PAGE_SIZE)
    if item_noun is not None:
        return OBSERVABILITY_QUERY_NOT_A_LIST.format(items=item_noun)
    return _PULL_READ_NOT_A_LIST


def read_pull_waiting_pods(
    context: dict, commands: dict, record: dict, dump_run: Run, kubeconfig: Path, *, run: RunFn
) -> None:
    """`image-pull-failing`'s read, issued only when the dump shows a judged
    workload that is short of available pods or mid-rollout: one paged list of
    the pods that have a node and have not started (`PULL_WAITING_PODS_QUERY`).
    With every workload whole nothing is read and the check's command stays
    the dump.

    This is the one obtainability check whose verdict reads the clock: how
    long a pull has failed has one recorded end, the pod's, and the other end
    is this read. The time is taken before the read, so a pod is never judged
    older than it was when it was read. A read that fails, or passes
    `PULL_WAITING_PODS_MAX_PAGES`, leaves this one check not evaluated on the
    cluster and every other check as it was."""
    context["pull_waiting_pods"] = []
    context["pod_availability"] = workloads_short_of_pods(context.get("raw_workloads") or [], context.get("workloads") or [])
    if not context["pod_availability"]:
        return
    read_at = time.time()
    parsed, result = paged_dump(
        (PODS_KIND,),
        run=run,
        query=PULL_WAITING_PODS_QUERY,
        max_pages=PULL_WAITING_PODS_MAX_PAGES,
        env={**os.environ, "KUBECONFIG": str(kubeconfig)},
        timeout=DEFAULT_TIMEOUT_S,
    )
    if parsed is None:
        log(_PULL_READ_LOG.format(slug=IMAGE_PULL_FAILING_SLUG, rc=result.rc, stderr=result.stderr.strip()[:ERROR_EXCERPT_CHARS]))
        commands.pop(IMAGE_PULL_FAILING_SLUG, None)
        context.setdefault("unevaluated", {})[IMAGE_PULL_FAILING_SLUG] = _PULL_READ_UNEVALUATED.format(
            prefix=UNDETERMINED_PREFIX, what=_pull_read_failure(result)
        )
        return
    context["pull_waiting_read_at"] = read_at
    context["pull_waiting_pods"] = [pull_waiting_pod_record(item) for item in parsed.get("items") or []]
    commands[IMAGE_PULL_FAILING_SLUG] = _record(
        _PULL_PART_JOINER.join(
            [record["command"], paged_command_text((PODS_KIND,), query=PULL_WAITING_PODS_QUERY, kubeconfig=kubeconfig)]
        ),
        Run([], 0, dump_run.stdout + result.stdout, "", dump_run.duration_s + result.duration_s),
    )


def _is_negative_qps(raw: str) -> bool:
    """True when `raw` parses as a finite float strictly below zero."""
    text = raw.strip()
    if not text:
        return False
    try:
        value = float(text)
    except ValueError:
        return False
    return math.isfinite(value) and value < 0


def _negative_qps_flags(container: dict) -> list[str]:
    """Negative client QPS flags (`--kube-api-qps` or `--qps` < 0) on `container`.

    Reads `_resolve_argv(container).tokens` so inline `sh -c` command strings
    and trailing `args` (including the seeded `state-sync-controller` fixture's
    `command: ["sh", "-c", "exec sleep infinity"]`, `args: ["--kube-api-qps=-1"]`)
    are scanned without duplicating `_resolve_argv`'s shell option parser or
    misreading `args` as a shell command when `command` is omitted.
    """
    tokens = _resolve_argv(container).tokens
    found: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        matched_eq = False
        for prefix in CLIENT_QPS_FLAG_EQ_PREFIXES:
            if token.startswith(prefix):
                matched_eq = True
                val_str = token[len(prefix) :]
                if _is_negative_qps(val_str):
                    found.append(token)
                break
        if not matched_eq and token in CLIENT_QPS_FLAGS and i + 1 < len(tokens):
            val_str = tokens[i + 1]
            if _is_negative_qps(val_str):
                found.append(f"{token}={val_str.strip()}")
                i += 2
                continue
        i += 1
    return found


def check_apiserver_configmap_lease_write_storm(workload: dict, context: dict) -> dict | None:
    """§3.29 -- a workload container or restartable initContainer passing a negative
    client QPS flag (`--kube-api-qps` or `--qps` < 0), which disables client-side
    Kubernetes API rate limiting in client-go (`rest.Config.QPS`).
    """
    del context
    bad: list[str] = []
    for container in _effective_containers(workload):
        flags = _negative_qps_flags(container)
        if flags:
            name = container.get("name") or CLIENT_QPS_CONTAINER_DEFAULT_NAME
            bad.append(f"{name}: {CLIENT_QPS_LIST_JOINER.join(flags)}")
    if not bad:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": CLIENT_QPS_EXCERPT_TEMPLATE.format(
            containers=CLIENT_QPS_CONTAINER_JOINER.join(bad),
        ),
    }


# --------------------------------------------------------------------------- #
# obtainability-audit §3.29 `missing-ephemeral-storage-limit`: a workload whose
# containers omit `resources.limits["ephemeral-storage"]` (with no namespace
# LimitRange default), leaving container logs, writable layers, and disk-backed
# emptyDir volumes unbounded until kubelet DiskPressure evicts pods on the node.
# --------------------------------------------------------------------------- #


def _unbounded_disk_emptydirs(template: dict) -> list[str]:
    """Names of disk-backed `emptyDir` volumes in `template` that set no
    positive `sizeLimit`.

    In Kubernetes core/v1, only the default empty medium (`""` / omitted) is
    backed by node ephemeral disk. Non-empty mediums (`Memory`, `HugePages`,
    `HugePages-*`) are RAM-backed and are skipped.
    """
    unbounded: list[str] = []
    for volume in template.get("volumes") or []:
        if not isinstance(volume, dict) or EMPTY_DIR_VOLUME_KEY not in volume:
            continue
        vol_name = str(volume.get("name") or "")
        if not vol_name:
            continue
        spec = volume.get(EMPTY_DIR_VOLUME_KEY)
        if spec is None:
            unbounded.append(vol_name)
            continue
        if not isinstance(spec, dict):
            continue
        if str(spec.get(EMPTY_DIR_MEDIUM_KEY) or "").strip():
            continue
        size_limit = spec.get(EMPTY_DIR_SIZE_LIMIT_KEY)
        if size_limit is None or str(size_limit).strip() == "" or _is_zero_quantity(size_limit):
            unbounded.append(vol_name)
    return unbounded


def _node_has_disk_pressure(node: dict) -> bool:
    """Whether a Node object currently reports `DiskPressure=True` or carries
    the `node.kubernetes.io/disk-pressure` taint."""
    cond = _condition(node, NODE_CONDITION_DISK_PRESSURE)
    if cond is not None and str(cond.get("status") or "") == NODE_CONDITION_TRUE:
        return True
    taints = (node.get("spec") or {}).get("taints") or []
    return any(isinstance(t, dict) and t.get("key") == DISK_PRESSURE_TAINT_KEY for t in taints)


def _has_positive_default(limitranges: dict, ns: str, field: str, resource: str) -> bool:
    """Whether any LimitRange in `ns` sets a positive `field[resource]`."""
    for lr in limitranges.get(ns, []):
        for limit in (lr.get("spec") or {}).get("limits") or []:
            if _declared(limit, field, resource):
                return True
    return False


def _default_compute_class_for_workload(workload: dict, context: dict) -> str:
    """The namespace- or cluster-default ComputeClass GKE admission applies to
    `workload`, or `""` when the workload already targets a ComputeClass or no
    default ComputeClass applies."""
    template = workload["template"]
    node_selector = template.get("nodeSelector") or {}
    if COMPUTE_CLASS_LABEL in node_selector:
        return ""
    node_affinity = (template.get("affinity") or {}).get("nodeAffinity") or {}
    if _has_compute_class_affinity(node_affinity):
        return ""
    ns_labels = _namespace_labels(context, workload["ns"])
    ns_default = str(ns_labels.get(DEFAULT_COMPUTE_CLASS_LABEL) or "")
    if ns_default:
        return ns_default
    ns_non_ds = str(ns_labels.get(DEFAULT_COMPUTE_CLASS_NON_DAEMONSET_LABEL) or "")
    if ns_non_ds:
        return "" if workload["kind"] == DAEMONSET_KIND else ns_non_ds
    for cc in context.get("compute_classes") or []:
        if not isinstance(cc, dict):
            continue
        meta = cc.get("metadata") or {}
        cc_name = str(meta.get("name") or "")
        annotations = meta.get("annotations") or {}
        if cc_name == DEFAULT_COMPUTE_CLASS_NAME or (
            annotations.get(DEFAULT_COMPUTE_CLASS_ANNOTATION) == DEFAULT_COMPUTE_CLASS_ANNOTATION_TRUE and cc_name
        ):
            return cc_name
    return ""


def _eligible_disk_pressure_nodes(workload: dict, context: dict, pressured_nodes: list[dict]) -> list[str]:
    """Sorted names of pre-filtered `DiskPressure` nodes that `workload` can
    run on, accounting for `nodeName` pinning, namespace/cluster default
    ComputeClasses, `nodeSelector`, required node affinity, and effective
    tolerations."""
    if not pressured_nodes:
        return []
    template = workload["template"]
    pinned_node = str(template.get("nodeName") or "")
    if pinned_node:
        # `spec.nodeName` bypasses scheduling selectors and taint checks; only
        # the named node is eligible.
        return [
            pinned_node
            for node in pressured_nodes
            if isinstance(node, dict)
            and _node_has_disk_pressure(node)
            and str((node.get("metadata") or {}).get("name") or "") == pinned_node
        ][:1]
    effective_template = template
    default_cc = _default_compute_class_for_workload(workload, context)
    if default_cc:
        effective_selector = dict(template.get("nodeSelector") or {})
        effective_selector[COMPUTE_CLASS_LABEL] = default_cc
        effective_template = {**template, "nodeSelector": effective_selector}
    tolerations = _gke_effective_tolerations(effective_template)
    eligible: list[str] = []
    for node in pressured_nodes:
        if not isinstance(node, dict) or not _node_has_disk_pressure(node):
            continue
        if not _node_admits_daemon_pod(effective_template, node):
            continue
        blocking_taints = [
            t
            for t in (node.get("spec") or {}).get("taints") or []
            if isinstance(t, dict)
            and _normalize_taint_effect(t.get("effect")) in TAINT_EFFECTS_KEEPING_PODS_OFF
            and not _is_node_state_taint(t.get("key"))
        ]
        if any(not _tolerates_taint(tolerations, taint) for taint in blocking_taints):
            continue
        name = str((node.get("metadata") or {}).get("name") or "")
        if name:
            eligible.append(name)
    return sorted(eligible)


def check_missing_ephemeral_storage_limit(workload: dict, context: dict) -> dict | None:
    """§3.30 -- a Standard-cluster workload with a container or native sidecar
    omitting a positive `resources.limits["ephemeral-storage"]` (and no
    namespace LimitRange default).

    Inapplicable on Autopilot clusters, where GKE admission injects a default
    ephemeral-storage request and limit onto every container.

    Kubernetes copies `limits["ephemeral-storage"]` into `requests` when a
    request is omitted, so a container declaring a positive limit is both
    reserved and bounded and is not flagged. A container declaring a request
    with no limit remains unbounded and is flagged, with the excerpt naming
    whether each container misses both request and limit or the limit alone.
    """
    if context.get(CONTEXT_AUTOPILOT):
        return None
    limitranges = context["limitranges"]
    namespace = workload["ns"]
    if _has_positive_default(limitranges, namespace, LIMITRANGE_DEFAULT_LIMIT_FIELD, EPHEMERAL_STORAGE_RESOURCE):
        return None
    has_default_request = _has_positive_default(
        limitranges, namespace, LIMITRANGE_DEFAULT_REQUEST_FIELD, EPHEMERAL_STORAGE_RESOURCE
    )
    missing_both: list[str] = []
    missing_limit_only: list[str] = []
    for container in _effective_containers(workload):
        if not isinstance(container, dict):
            continue
        resources = container.get("resources") or {}
        if _declared(resources, RESOURCES_LIMITS_FIELD, EPHEMERAL_STORAGE_RESOURCE):
            continue
        name = str(container.get("name") or "")
        if _declared(resources, RESOURCES_REQUESTS_FIELD, EPHEMERAL_STORAGE_RESOURCE):
            missing_limit_only.append(name)
        else:
            missing_both.append(name)
    if not missing_both and not missing_limit_only:
        return None

    parts: list[str] = []
    if missing_both:
        parts.append(EPHEMERAL_MISSING_BOTH_EXCERPT.format(names=EPHEMERAL_NAME_JOIN.join(missing_both)))
        if missing_limit_only:
            parts.append(EPHEMERAL_MISSING_LIMIT_ONLY_TAIL.format(names=EPHEMERAL_NAME_JOIN.join(missing_limit_only)))
        if has_default_request:
            parts.append(EPHEMERAL_LIMITRANGE_DEFAULT_REQUEST_EXCERPT)
    else:
        parts.append(EPHEMERAL_MISSING_LIMIT_ONLY_EXCERPT.format(names=EPHEMERAL_NAME_JOIN.join(missing_limit_only)))

    unbounded_emptydirs = _unbounded_disk_emptydirs(workload["template"])
    if unbounded_emptydirs:
        parts.append(EPHEMERAL_EMPTYDIR_EXCERPT.format(names=EPHEMERAL_NAME_JOIN.join(unbounded_emptydirs)))

    raw_pressured = context.get(CONTEXT_DISK_PRESSURE_NODES)
    if raw_pressured is None:
        raw_pressured = [
            n for n in context.get(CONTEXT_NODES) or [] if isinstance(n, dict) and _node_has_disk_pressure(n)
        ]
    pressured_nodes = _eligible_disk_pressure_nodes(workload, context, raw_pressured)
    if pressured_nodes:
        named = pressured_nodes[:EPHEMERAL_DISK_PRESSURE_MAX_NODES_NAMED]
        more = len(pressured_nodes) - len(named)
        node_text = EPHEMERAL_NAME_JOIN.join(named) + (
            EPHEMERAL_DISK_PRESSURE_MORE_NODES.format(more=more) if more else ""
        )
        parts.append(EPHEMERAL_DISK_PRESSURE_EXCERPT.format(names=node_text))

    if pressured_nodes:
        severity = SEVERITY_MAJOR
        impact = _IMPACT_EPHEMERAL_STORAGE_DISK_PRESSURE
    else:
        severity = SEVERITY_MINOR
        impact = _IMPACT_EPHEMERAL_STORAGE_UNBOUNDED

    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": EPHEMERAL_EXCERPT_PART_JOIN.join(parts),
        "severity": severity,
        "impact": impact,
    }



def _heavy_list_step(
    cluster: dict, kubeconfig: Path, context: dict, commands: dict, *, run: RunFn, workloads: list[dict]
) -> None:
    """§3.36 for one cluster, Standard or Autopilot: not applicable where the
    request log is off, unevaluated where the listing does not say, else the read."""
    if HEAVY_LIST_CALLER_SLUG not in commands:
        return
    logging_reason = heavy_list_logging_reason(cluster)
    if logging_reason is None:
        _collect_heavy_list_callers(cluster, kubeconfig, context, commands, run=run, workloads=workloads)
        return
    key, reason = logging_reason
    commands.pop(HEAVY_LIST_CALLER_SLUG, None)
    context.setdefault(key, {})[HEAVY_LIST_CALLER_SLUG] = reason

# --------------------------------------------------------------------------- #
# obtainability-audit §3.31 (`boot-disk-log-throughput`): node-pool boot-disk
# sizing against measured log/disk write throughput, kubelet log-rotation
# stalls, DiskPressure conditions, containerLogMaxSize x containerLogMaxFiles
# bounds, and GKE 1.34 pd-standard page-cache regression advisory note.
# --------------------------------------------------------------------------- #


def default_monitoring_session():
    """Return a session for Cloud Monitoring timeSeries.list reads.

    In the shell sandbox and on a profile worker (`CREDENTIAL_PROXY_URL` set),
    reads go through the credential broker's Cloud API relay
    (`gcp.api.monitoring.timeseries-list`), on a profile worker with the task
    credential. Anywhere else, use ADC lazily so `google.auth` is not a
    test-time dependency.
    """
    if os.environ.get(CREDENTIAL_PROXY_URL_ENV):
        return credential_proxy_client.ApiSession()

    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _ = google.auth.default(scopes=[MONITORING_SCOPE])
    return AuthorizedSession(credentials)


def _monitoring_command(project: str, requests: list[dict]) -> str:
    """Reproducible curl stand-in for Cloud Monitoring timeSeries.list reads."""
    url = MONITORING_TIMESERIES_URL.format(project=project)
    curls: list[str] = []
    for params in requests:
        args = [
            f"-d {pair}" if MONITORING_URL_SAFE_PAIR_RE.match(pair) else f"--data-urlencode {shlex.quote(pair)}"
            for key, value in params.items()
            for item in (value if isinstance(value, list) else [value])
            for pair in [f"{key}={item}"]
        ]
        curls.append(" ".join([MONITORING_CURL_PREFIX, url, *args]))
    return " && ".join(curls)


def boot_disk_ceiling(
    disk_type: str,
    disk_size_gb: int,
    *,
    provisioned_throughput: float | None = None,
    provisioned_iops: float | None = None,
) -> tuple[float, float, float] | None:
    """Return (write_mb_s, read_iops, write_iops) ceiling for a GKE node boot disk.

    Formulas follow Google Cloud Compute Engine Persistent Disk and Hyperdisk
    performance documentation. Returns None for unknown disk types or
    non-positive sizes.
    """
    if disk_size_gb <= 0:
        return None
    dtype = (disk_type or "").strip().lower()
    size = float(disk_size_gb)
    if dtype == DISK_TYPE_PD_STANDARD:
        return (
            min(PD_STANDARD_WRITE_MB_PER_GB * size, PD_STANDARD_MAX_WRITE_MB_S),
            min(PD_STANDARD_READ_IOPS_PER_GB * size, PD_STANDARD_MAX_READ_IOPS),
            min(PD_STANDARD_WRITE_IOPS_PER_GB * size, PD_STANDARD_MAX_WRITE_IOPS),
        )
    if dtype == DISK_TYPE_PD_BALANCED:
        mb_s = min(PD_BALANCED_BASE_MB_S + PD_BALANCED_MB_PER_GB * size, PD_BALANCED_MAX_MB_S)
        iops = min(PD_BALANCED_BASE_IOPS + PD_BALANCED_IOPS_PER_GB * size, PD_BALANCED_MAX_IOPS)
        return (mb_s, iops, iops)
    if dtype == DISK_TYPE_PD_SSD:
        mb_s = min(PD_SSD_MB_PER_GB * size, PD_SSD_MAX_MB_S)
        iops = min(PD_SSD_IOPS_PER_GB * size, PD_SSD_MAX_IOPS)
        return (mb_s, iops, iops)
    if dtype in (DISK_TYPE_HYPERDISK_BALANCED, DISK_TYPE_HYPERDISK_BALANCED_HA):
        mb_s = float(provisioned_throughput) if provisioned_throughput and provisioned_throughput > 0 else HYPERDISK_BALANCED_BASE_MB_S
        iops = float(provisioned_iops) if provisioned_iops and provisioned_iops > 0 else HYPERDISK_BALANCED_BASE_IOPS
        return (mb_s, iops, iops)
    if dtype == DISK_TYPE_HYPERDISK_THROUGHPUT:
        mb_s = float(provisioned_throughput) if provisioned_throughput and provisioned_throughput > 0 else HYPERDISK_THROUGHPUT_BASE_MB_S
        return (mb_s, 0.0, 0.0)
    if dtype in (DISK_TYPE_PD_EXTREME, DISK_TYPE_HYPERDISK_EXTREME):
        mb_s = float(provisioned_throughput) if provisioned_throughput and provisioned_throughput > 0 else EXTREME_DISK_BASE_MB_S
        iops = float(provisioned_iops) if provisioned_iops and provisioned_iops > 0 else EXTREME_DISK_BASE_IOPS
        return (mb_s, iops, iops)
    return None


def parse_kubelet_log_size_bytes(raw: object) -> int | None:
    """Parse a kubelet containerLogMaxSize quantity (e.g. '10Mi', '50M') into bytes."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw) if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    match = LOG_SIZE_QUANTITY_RE.match(text)
    if not match:
        return None
    unit = (match.group("unit") or "").lower()
    multiplier = LOG_SIZE_UNIT_BYTES.get(unit)
    if multiplier is None:
        return None
    value = float(match.group("num")) * multiplier
    return int(value) if value > 0 else None


def parse_gke_version(raw: object) -> tuple[int, int, int, int] | None:
    """Parse a GKE node version string into (major, minor, patch, gke_build)."""
    if not raw:
        return None
    match = GKE_VERSION_RE.match(str(raw).strip())
    if not match:
        return None
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        int(match.group("build") or 0),
    )


def is_gke_134_page_cache_advisory(version: object, disk_type: str) -> bool:
    """True when a pd-standard pool runs a GKE 1.34 version affected by the
    logging-agent page-cache drop regression."""
    if (disk_type or "").strip().lower() != DISK_TYPE_PD_STANDARD:
        return False
    parsed = parse_gke_version(version)
    if parsed is None:
        return False
    if (parsed[0], parsed[1]) != (GKE_LOG_CACHE_REGRESSION_MAJOR, GKE_LOG_CACHE_REGRESSION_MINOR):
        return False
    if GKE_LOG_CACHE_FIXED_VERSION is not None:
        return parsed < GKE_LOG_CACHE_FIXED_VERSION
    return True


def _node_has_disk_pressure_condition(node: dict) -> bool:
    """True when a Kubernetes Node reports DiskPressure=True."""
    for cond in (node.get("status") or {}).get("conditions") or []:
        if (
            isinstance(cond, dict)
            and cond.get("type") == NODE_DISK_PRESSURE_CONDITION
            and str(cond.get("status")) == "True"
        ):
            return True
    return False


def _monitoring_point_float(point: dict) -> float | None:
    value = point.get("value") or {}
    if value.get("doubleValue") is not None:
        return float(value["doubleValue"])
    if value.get("int64Value") is not None:
        return float(value["int64Value"])
    return None


def _optional_positive_float(raw: object) -> float | None:
    """Parse an optional positive float from a node-pool field without raising."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _logging_reads_module():
    """Lazily import `logging_reads` when shipped beside the collector, else None.

    The worker image (`a2a/Dockerfile.worker`) ships `collect.py` without
    `logging_reads.py`, so a top-level import breaks worker startup; falling
    back to `gcloud logging read` keeps both layouts working.
    """
    try:
        import logging_reads
    except ModuleNotFoundError:
        return None
    return logging_reads


class _BootDiskMonitoringCache:
    """Share one Monitoring session and one project-wide disk-write sweep across
    Standard clusters in the same project within a single `collect_fleet` run."""

    def __init__(self, session=None) -> None:
        self._lock = threading.Lock()
        self._session = session
        self._session_err: str | None = None
        self._inflight: dict[str, threading.Event] = {}
        self._disk_by_project: dict[str, tuple[list[dict], str, str | None]] = {}

    def get_session(self):
        with self._lock:
            if self._session is not None or self._session_err is not None:
                return self._session, self._session_err
            try:
                self._session = default_monitoring_session()
            except Exception as exc:  # noqa: BLE001 -- credentials unavailable
                self._session_err = (
                    f"Cloud Monitoring session failed ({type(exc).__name__}: "
                    f"{str(exc)[:ERROR_EXCERPT_CHARS]})"
                )
            return self._session, self._session_err

    def disk_series(
        self, project: str, disk_params: dict
    ) -> tuple[list[dict], str, str | None]:
        while True:
            with self._lock:
                cached = self._disk_by_project.get(project)
                if cached is not None:
                    return cached
                waiter = self._inflight.get(project)
                if waiter is None:
                    waiter = threading.Event()
                    self._inflight[project] = waiter
                    owner = True
                else:
                    owner = False
            if not owner:
                waiter.wait()
                continue
            result: tuple[list[dict], str, str | None] | None = None
            try:
                session, session_err = self.get_session()
                cmd = _monitoring_command(project, [disk_params])
                if session is None:
                    result = ([], cmd, session_err)
                else:
                    series, err = _fetch_monitoring_series(session, project, disk_params)
                    result = (series, cmd, err)
            finally:
                with self._lock:
                    if result is not None:
                        self._disk_by_project[project] = result
                    self._inflight.pop(project, None)
                    waiter.set()
            return result


def _fetch_monitoring_series(session, project: str, params: dict) -> tuple[list[dict], str | None]:
    """Read paginated timeSeries.list pages; return (series_list, error_or_None).

    Always fails closed: returns an empty list alongside the error on any HTTP,
    transport, parse, or page-ceiling failure so partial pages never clear a
    pool silently.
    """
    url = MONITORING_TIMESERIES_URL.format(project=project)
    series_out: list[dict] = []
    query = {**params, "pageSize": MONITORING_PAGE_SIZE}
    for _ in range(MONITORING_PAGES_MAX):
        try:
            response = session.get(url, params=query, timeout=MONITORING_TIMEOUT_S)
            status = getattr(response, "status_code", None)
            text = getattr(response, "text", "")
        except Exception as exc:  # noqa: BLE001 -- telemetry error becomes unevaluated reason
            return [], f"{type(exc).__name__}: {str(exc)[:ERROR_EXCERPT_CHARS]}"
        if status != MONITORING_HTTP_OK:
            return [], f"HTTP {status}: {str(text)[:ERROR_EXCERPT_CHARS]}"
        try:
            body = json.loads(text) if isinstance(text, str) else response.json()
        except Exception:  # noqa: BLE001
            return [], "non-JSON response from Cloud Monitoring"
        if not isinstance(body, dict):
            return [], "unexpected response shape from Cloud Monitoring"
        for item in body.get("timeSeries") or []:
            if isinstance(item, dict):
                series_out.append(item)
        token = body.get("nextPageToken")
        if not token:
            return series_out, None
        query = {**params, "pageSize": MONITORING_PAGE_SIZE, "pageToken": token}
    return [], f"exceeded {MONITORING_PAGES_MAX} pages from Cloud Monitoring"


def _read_boot_disk_monitoring(
    project: str,
    cluster_name: str,
    location: str,
    node_names: set[str],
    *,
    session=None,
    cache: _BootDiskMonitoringCache | None = None,
    now: datetime.datetime | None = None,
) -> tuple[dict, str, str | None]:
    """Fetch per-node boot-disk write rates, logging byte rates, and ephemeral-storage usage."""
    end = now or datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(hours=BOOT_DISK_MONITORING_WINDOW_HOURS)
    eph_start = end - datetime.timedelta(hours=BOOT_DISK_EPHEMERAL_WINDOW_HOURS)
    end_s = end.strftime(TIMESTAMP_FORMAT)
    start_s = start.strftime(TIMESTAMP_FORMAT)
    eph_start_s = eph_start.strftime(TIMESTAMP_FORMAT)

    disk_params = {
        "filter": f'metric.type="{DISK_WRITE_BYTES_METRIC}" AND resource.type="gce_instance"',
        "interval.startTime": start_s,
        "interval.endTime": end_s,
        "aggregation.alignmentPeriod": BOOT_DISK_ALIGNMENT_PERIOD,
        "aggregation.perSeriesAligner": BOOT_DISK_RATE_ALIGNER,
        "secondaryAggregation.alignmentPeriod": BOOT_DISK_SECONDARY_ALIGNMENT_PERIOD,
        "secondaryAggregation.perSeriesAligner": BOOT_DISK_MAX_ALIGNER,
    }
    log_params = {
        "filter": (
            f'metric.type="{LOGGING_BYTE_COUNT_METRIC}" AND resource.type="k8s_node" '
            f'AND resource.labels.project_id="{project}" '
            f'AND resource.labels.cluster_name="{cluster_name}" '
            f'AND resource.labels.location="{location}"'
        ),
        "interval.startTime": start_s,
        "interval.endTime": end_s,
        "aggregation.alignmentPeriod": BOOT_DISK_ALIGNMENT_PERIOD,
        "aggregation.perSeriesAligner": BOOT_DISK_RATE_ALIGNER,
        "aggregation.crossSeriesReducer": BOOT_DISK_REDUCE_SUM,
        "aggregation.groupByFields": list(BOOT_DISK_LOG_GROUP_BY),
        "secondaryAggregation.alignmentPeriod": BOOT_DISK_SECONDARY_ALIGNMENT_PERIOD,
        "secondaryAggregation.perSeriesAligner": BOOT_DISK_MAX_ALIGNER,
    }
    eph_params = {
        "filter": (
            f'metric.type="{NODE_EPHEMERAL_USED_METRIC}" AND resource.type="k8s_node" '
            f'AND resource.labels.project_id="{project}" '
            f'AND resource.labels.cluster_name="{cluster_name}" '
            f'AND resource.labels.location="{location}"'
        ),
        "interval.startTime": eph_start_s,
        "interval.endTime": end_s,
        "aggregation.alignmentPeriod": BOOT_DISK_EPHEMERAL_ALIGNMENT_PERIOD,
        "aggregation.perSeriesAligner": BOOT_DISK_MAX_ALIGNER,
    }
    cmd = _monitoring_command(project, [disk_params, log_params])
    metrics: dict[str, dict[str, float]] = {
        "disk_write_mb_s": {},
        "logging_write_mb_s": {},
        "ephemeral_used_bytes": {},
    }
    active_cache = cache or _BootDiskMonitoringCache(session=session)
    active_session, session_err = active_cache.get_session()
    if active_session is None:
        return metrics, cmd, session_err

    disk_series, _, disk_err = active_cache.disk_series(project, disk_params)
    log_series, log_err = _fetch_monitoring_series(active_session, project, log_params)
    # Fail closed if the primary boot-disk write read failed, or if both failed.
    if disk_err:
        return metrics, cmd, f"Cloud Monitoring boot-disk write read failed ({disk_err})"

    for series in disk_series:
        m_labels = (series.get("metric") or {}).get("labels") or {}
        r_labels = (series.get("resource") or {}).get("labels") or {}
        sys_labels = (series.get("metadata") or {}).get("systemLabels") or {}
        node_name = str(
            m_labels.get("instance_name")
            or sys_labels.get("name")
            or r_labels.get("instance_name")
            or ""
        ).strip()
        if not node_name or (node_names and node_name not in node_names):
            continue
        device_type = str(m_labels.get("device_type") or "").strip().lower()
        if device_type == EPHEMERAL_DEVICE_TYPE:
            continue
        device_name = str(m_labels.get("device_name") or "").strip()
        if device_name and device_name not in (BOOT_DEVICE_DEFAULT_NAME, node_name):
            continue
        for point in series.get("points") or []:
            val = _monitoring_point_float(point)
            if val is None or val < 0:
                continue
            mb_s = val / BYTES_PER_MB
            prev = metrics["disk_write_mb_s"].get(node_name)
            if prev is None or mb_s > prev:
                metrics["disk_write_mb_s"][node_name] = mb_s

    for series in log_series:
        r_labels = (series.get("resource") or {}).get("labels") or {}
        node_name = str(r_labels.get("node_name") or "").strip()
        if not node_name or (node_names and node_name not in node_names):
            continue
        for point in series.get("points") or []:
            val = _monitoring_point_float(point)
            if val is None or val < 0:
                continue
            mb_s = val / BYTES_PER_MB
            prev = metrics["logging_write_mb_s"].get(node_name)
            if prev is None or mb_s > prev:
                metrics["logging_write_mb_s"][node_name] = mb_s

    # If any live node on this cluster has no boot-disk write series and the
    # logging fallback failed, fail closed so pools relying on the fallback are
    # never cleared on partial telemetry.
    if log_err and any(node not in metrics["disk_write_mb_s"] for node in node_names):
        return metrics, cmd, f"Cloud Monitoring logging fallback read failed ({log_err})"

    # Best-effort ephemeral-storage watermark read; never blocks throughput evaluation.
    eph_series, eph_err = _fetch_monitoring_series(active_session, project, eph_params)
    if not eph_err:
        for series in eph_series:
            r_labels = (series.get("resource") or {}).get("labels") or {}
            node_name = str(r_labels.get("node_name") or "").strip()
            if not node_name or (node_names and node_name not in node_names):
                continue
            for point in series.get("points") or []:
                val = _monitoring_point_float(point)
                if val is None or val < 0:
                    continue
                prev = metrics["ephemeral_used_bytes"].get(node_name)
                if prev is None or val > prev:
                    metrics["ephemeral_used_bytes"][node_name] = val

    return metrics, cmd, None


def with_time_bound(filter_text: str, freshness: datetime.timedelta) -> str:
    """filter_text with its own time bound when it holds FILTER_TIME_WORD,
    which takes the read's own bound off; filter_text itself otherwise."""
    if FILTER_TIME_WORD not in filter_text:
        return filter_text
    start = datetime.datetime.now(datetime.timezone.utc) - freshness
    return FILTER_TIME_BOUND.format(start=start.strftime(FILTER_TIME_FORMAT), filter=filter_text)


def _read_kubelet_rotation_logs(
    project: str,
    cluster_name: str,
    location: str,
    *,
    run: RunFn,
    filter_override: str | None = None,
) -> tuple[dict[str, set[str]], str, str | None, bool]:
    """Read 24h Cloud Logging entries for kubelet log-rotation stalls on cluster nodes.

    Returns ``(stalls_by_node, cmd, error_or_None, truncated)`` where
    ``truncated`` is True when the query hit ``KUBELET_LOG_LIMIT`` entries.
    """
    filter_text = with_time_bound(
        filter_override
        if filter_override is not None
        else KUBELET_LOG_FILTER_TEMPLATE.format(cluster=cluster_name, location=location),
        datetime.timedelta(hours=KUBELET_LOG_FRESHNESS_HOURS),
    )
    argv = [
        "gcloud", "logging", "read", filter_text,
        "--project", project,
        "--freshness", KUBELET_LOG_FRESHNESS_ARG,
        "--limit", str(KUBELET_LOG_LIMIT),
        "--format", "json",
    ]
    cmd = shlex.join(argv)
    stdout: str | None = None
    lr = _logging_reads_module()
    if lr is not None:
        try:
            stdout = lr.read_json(
                project,
                lr.freshness_filter(filter_text, datetime.timedelta(hours=KUBELET_LOG_FRESHNESS_HOURS)),
                KUBELET_LOG_LIMIT,
                timeout_s=KUBELET_LOG_TIMEOUT_S,
            )
        except lr.ReadTimedOut as exc:
            return {}, cmd, f"Cloud Logging relay timed out ({exc})", False

    if stdout is None:
        result = run(argv, timeout=KUBELET_LOG_TIMEOUT_S)
        if result.rc != 0:
            stderr = result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
            return {}, cmd, f"`gcloud logging read` exited {result.rc} ({stderr})", False
        stdout = result.stdout

    try:
        parsed = json.loads(stdout) if stdout.strip() else []
    except ValueError:
        return {}, cmd, "`gcloud logging read` returned non-JSON output", False
    if not isinstance(parsed, list):
        return {}, cmd, "`gcloud logging read` returned output that is not a JSON list", False

    stalls: dict[str, set[str]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        r_labels = (entry.get("resource") or {}).get("labels") or {}
        node_name = str(r_labels.get("node_name") or "").strip()
        if not node_name:
            continue
        json_payload = entry.get("jsonPayload") if isinstance(entry.get("jsonPayload"), dict) else {}
        text = " ".join(
            str(part)
            for part in (
                entry.get("textPayload") or "",
                json_payload.get("MESSAGE") or "",
                json_payload.get("message") or "",
            )
            if part
        )
        text_lower = text.lower()
        matched: set[str] = set()
        if KUBELET_ROTATE_FAIL_PHRASE.lower() in text_lower:
            matched.add(KUBELET_ROTATE_FAIL_PHRASE)
        if KUBELET_NO_SPACE_PHRASE.lower() in text_lower:
            matched.add(KUBELET_NO_SPACE_PHRASE)
        if matched:
            stalls.setdefault(node_name, set()).update(matched)
    return stalls, cmd, None, len(parsed) >= KUBELET_LOG_LIMIT


def _attribute_replaced_stalls(
    pools: list[dict],
    cluster_name: str,
    live_node_names: set[str],
    rotation_stalls: dict[str, set[str]],
) -> dict[str, list[tuple[str, set[str]]]]:
    """Attribute 24h rotation-stall logs from replaced/auto-repaired nodes to at
    most one pool: longest matching `gke-<cluster>-<pool>-` prefix whose tail
    fits GKE's `<hash>-<suffix>` form (at most one hyphen)."""
    replaced_stalls_by_pool: dict[str, list[tuple[str, set[str]]]] = {}
    if not (cluster_name and rotation_stalls):
        return replaced_stalls_by_pool
    pool_prefixes = sorted(
        (
            (p_name, GKE_NODE_NAME_PREFIX_TEMPLATE.format(cluster=cluster_name, pool=p_name))
            for p in pools
            if isinstance(p, dict)
            for p_name in [str(p.get("name") or "").strip()]
            if p_name
        ),
        key=lambda item: (-len(item[0]), item[0]),
    )
    for stalled_node, phrases in rotation_stalls.items():
        if stalled_node in live_node_names:
            continue
        for p_name, prefix in pool_prefixes:
            if stalled_node.startswith(prefix):
                tail = stalled_node[len(prefix) :]
                if tail and tail.count("-") <= GKE_NODE_TAIL_MAX_HYPHENS:
                    replaced_stalls_by_pool.setdefault(p_name, []).append((stalled_node, phrases))
                break
    return replaced_stalls_by_pool


def _collect_boot_disk_signals(
    cluster: dict,
    context: dict,
    commands: dict,
    *,
    run: RunFn,
    node_pools_loaded: bool,
    node_pools_cmd: str,
    node_pools_err: str | None,
    monitoring_session=None,
    boot_disk_cache: _BootDiskMonitoringCache | None = None,
) -> None:
    """Gather node-pool boot-disk telemetry (Monitoring + Logging) for §3.31."""
    if not node_pools_loaded:
        commands.pop(BOOT_DISK_LOG_THROUGHPUT_SLUG, None)
        context.setdefault("unevaluated", {})[BOOT_DISK_LOG_THROUGHPUT_SLUG] = (
            f"{UNDETERMINED_PREFIX} {node_pools_err or 'node pool inventory could not be verified'}. "
            "This check cleared nothing on this cluster."
        )
        return

    pools = context.get("node_pools") or []
    nodes = context.get("nodes") or []
    node_names: set[str] = set()
    nodes_by_pool_names: dict[str, set[str]] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        n_name = str((node.get("metadata") or {}).get("name") or "").strip()
        if not n_name:
            continue
        node_names.add(n_name)
        pname = str(((node.get("metadata") or {}).get("labels") or {}).get(NODE_POOL_LABEL) or "").strip()
        if pname:
            nodes_by_pool_names.setdefault(pname, set()).add(n_name)

    context["boot_disk_cluster_name"] = cluster["name"]
    context["boot_disk_metrics"] = {
        "disk_write_mb_s": {},
        "logging_write_mb_s": {},
        "ephemeral_used_bytes": {},
    }
    context["kubelet_rotation_stalls"] = {}

    if not pools:
        commands[BOOT_DISK_LOG_THROUGHPUT_SLUG] = _record(
            node_pools_cmd, Run([], 0, json.dumps(pools), "", 0.0)
        )
        return

    metrics, mon_cmd, mon_err = _read_boot_disk_monitoring(
        cluster["project"],
        cluster["name"],
        cluster["location"],
        node_names,
        session=monitoring_session,
        cache=boot_disk_cache,
    )
    stalls, log_cmd, log_err, log_truncated = _read_kubelet_rotation_logs(
        cluster["project"],
        cluster["name"],
        cluster["location"],
        run=run,
    )
    log_cmds = [log_cmd] if log_cmd else []

    # When the cluster-wide log query hits KUBELET_LOG_LIMIT, one noisy stalling
    # node can push earlier stalls on other node pools out of the 50-entry window.
    # Run targeted per-pool follow-up queries for every active pool not yet
    # confirmed to have a stall, excluding longer-prefix sibling pools, and fail
    # closed if a follow-up still hits the cap without confirming that pool.
    if not log_err and log_truncated:
        all_pool_names = [
            p_name
            for p in pools
            if isinstance(p, dict)
            for p_name in [str(p.get("name") or "").strip()]
            if p_name
        ]
        active_pools = [
            p_name
            for p in pools
            if isinstance(p, dict)
            for p_name in [str(p.get("name") or "").strip()]
            if p_name
            and (
                (p.get("status") in _AUDITABLE_NODE_POOL_STATUSES)
                or (not p.get("status") and bool(nodes_by_pool_names.get(p_name)))
            )
        ]
        replaced_map = _attribute_replaced_stalls(pools, cluster["name"], node_names, stalls)
        uncovered_pools = [
            p_name
            for p_name in active_pools
            if not any(n in stalls for n in nodes_by_pool_names.get(p_name, ()))
            and not replaced_map.get(p_name)
        ]
        base_filter = KUBELET_LOG_FILTER_TEMPLATE.format(
            cluster=cluster["name"], location=cluster["location"]
        )
        for p_name in uncovered_pools:
            prefix = GKE_NODE_NAME_PREFIX_TEMPLATE.format(cluster=cluster["name"], pool=p_name)
            longer_prefixes = sorted(
                {
                    GKE_NODE_NAME_PREFIX_TEMPLATE.format(cluster=cluster["name"], pool=other)
                    for other in all_pool_names
                    if other != p_name
                    and GKE_NODE_NAME_PREFIX_TEMPLATE.format(cluster=cluster["name"], pool=other).startswith(prefix)
                }
            )
            extra_nodes = sorted(
                n for n in nodes_by_pool_names.get(p_name, ()) if not n.startswith(prefix)
            )
            if extra_nodes:
                node_clauses = [f'resource.labels.node_name:"{prefix}"'] + [
                    f'resource.labels.node_name="{n}"' for n in extra_nodes
                ]
                pool_filter = f"{base_filter} AND ({' OR '.join(node_clauses)})"
            else:
                pool_filter = f'{base_filter} AND resource.labels.node_name:"{prefix}"'
            for lp in longer_prefixes:
                pool_filter += f' AND NOT resource.labels.node_name:"{lp}"'

            p_stalls, p_cmd, p_err, p_truncated = _read_kubelet_rotation_logs(
                cluster["project"],
                cluster["name"],
                cluster["location"],
                run=run,
                filter_override=pool_filter,
            )
            if p_cmd:
                log_cmds.append(p_cmd)
            if p_err:
                log_err = p_err
                break
            for stalled_node, phrases in p_stalls.items():
                stalls.setdefault(stalled_node, set()).update(phrases)
            if p_truncated:
                updated_replaced = _attribute_replaced_stalls(pools, cluster["name"], node_names, stalls)
                confirmed = any(n in stalls for n in nodes_by_pool_names.get(p_name, ())) or bool(
                    updated_replaced.get(p_name)
                )
                if not confirmed:
                    log_err = (
                        f"kubelet rotation log query for pool {p_name} hit the "
                        f"{KUBELET_LOG_LIMIT}-entry cap without confirming pool status"
                    )
                    break

    context["boot_disk_metrics"] = metrics
    context["kubelet_rotation_stalls"] = stalls

    # Fail closed on any Monitoring or Logging read failure so unaffected pools
    # on the same cluster are never cleared or resolved on missing telemetry.
    if mon_err or log_err:
        reasons = []
        if mon_err:
            reasons.append(f"monitoring read failed: {mon_err}")
        if log_err:
            reasons.append(f"kubelet log read failed: {log_err}")
        commands.pop(BOOT_DISK_LOG_THROUGHPUT_SLUG, None)
        context.setdefault("unevaluated", {})[BOOT_DISK_LOG_THROUGHPUT_SLUG] = (
            f"{UNDETERMINED_PREFIX} {'; '.join(reasons)}, so boot-disk log throughput "
            "and kubelet rotation stalls could not be established. "
            "This check cleared nothing on this cluster."
        )
        return

    base_cmd_parts = [part for part in (node_pools_cmd, mon_cmd, *log_cmds[:1]) if part]
    commands[BOOT_DISK_LOG_THROUGHPUT_SLUG] = _record(
        _join_boot_disk_command_chain(base_cmd_parts, log_cmds[1:]),
        Run([], 0, json.dumps({"pools": len(pools), "stalls": len(stalls)}), "", 0.0),
    )


def _join_boot_disk_command_chain(
    base_parts: list[str],
    followup_cmds: list[str],
    *,
    max_chars: int = BOOT_DISK_MAX_COMMAND_CHARS,
) -> str:
    """Join the recorded boot-disk command chain within ``max_chars`` so
    ``audit_report.validate_check_command`` never rejects multi-pool follow-up
    log reads. Every follow-up query still runs; only the recorded command
    string is bounded, with a trailing shell comment naming any omitted count."""
    parts = [part for part in base_parts if part]
    clean_followups = [cmd for cmd in followup_cmds if cmd]
    omitted = 0
    total_followups = len(clean_followups)
    for idx, extra in enumerate(clean_followups):
        remaining_after = total_followups - idx - 1
        suffix = ""
        if remaining_after > 0:
            noun = "read" if remaining_after == 1 else "reads"
            suffix = f" # (+{remaining_after} more per-pool log {noun})"
        candidate = BOOT_DISK_COMMAND_JOIN.join([*parts, extra]) + suffix
        if len(candidate) > max_chars:
            omitted = total_followups - idx
            break
        parts.append(extra)
    chain = BOOT_DISK_COMMAND_JOIN.join(parts)
    if omitted > 0:
        noun = "read" if omitted == 1 else "reads"
        note = f" # (+{omitted} more per-pool log {noun})"
        if len(chain) + len(note) <= max_chars:
            chain += note
    return chain


def check_boot_disk_log_throughput(context: dict) -> list[dict]:
    """Cluster-scoped (§3.31): size node boot disks against measured log/disk
    write throughput and flag kubelet log-rotation stalls, DiskPressure, and
    unset kubelet log bounds on high-throughput pools (attaching the GKE 1.34
    pd-standard page-cache advisory note when a finding fires)."""
    if context.get(CONTEXT_AUTOPILOT):
        return []
    pools = context.get("node_pools") or []
    if not pools:
        return []
    nodes = context.get("nodes") or []
    cluster_name = str(context.get("boot_disk_cluster_name") or "").strip()
    metrics = context.get("boot_disk_metrics") or {}
    disk_rates: dict[str, float] = metrics.get("disk_write_mb_s") or {}
    log_rates: dict[str, float] = metrics.get("logging_write_mb_s") or {}
    ephemeral_used: dict[str, float] = metrics.get("ephemeral_used_bytes") or {}
    rotation_stalls: dict[str, set[str]] = context.get("kubelet_rotation_stalls") or {}

    nodes_by_pool: dict[str, list[dict]] = {}
    live_node_names: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        n_name = str((node.get("metadata") or {}).get("name") or "").strip()
        if n_name:
            live_node_names.add(n_name)
        pname = str(((node.get("metadata") or {}).get("labels") or {}).get(NODE_POOL_LABEL) or "").strip()
        if pname:
            nodes_by_pool.setdefault(pname, []).append(node)

    replaced_stalls_by_pool = _attribute_replaced_stalls(
        pools, cluster_name, live_node_names, rotation_stalls
    )

    hits: list[dict] = []
    for pool in pools:
        if not isinstance(pool, dict):
            continue
        pool_name = str(pool.get("name") or "").strip()
        if not pool_name:
            continue
        status = pool.get("status")
        pool_nodes = nodes_by_pool.get(pool_name, [])
        if status and status not in _AUDITABLE_NODE_POOL_STATUSES:
            continue
        if not status and not pool_nodes:
            continue

        config = pool.get("config") if isinstance(pool.get("config"), dict) else {}
        boot_disk_cfg = config.get("bootDisk") if isinstance(config.get("bootDisk"), dict) else {}
        disk_type = str(
            config.get("diskType") or boot_disk_cfg.get("diskType") or DEFAULT_BOOT_DISK_TYPE
        ).strip().lower()
        raw_size = config.get("diskSizeGb") or boot_disk_cfg.get("sizeGb") or DEFAULT_BOOT_DISK_SIZE_GB
        try:
            disk_size_gb = int(raw_size)
        except (TypeError, ValueError):
            disk_size_gb = DEFAULT_BOOT_DISK_SIZE_GB
        prov_tp = _optional_positive_float(boot_disk_cfg.get("provisionedThroughput"))
        prov_iops = _optional_positive_float(boot_disk_cfg.get("provisionedIops"))
        ceiling = boot_disk_ceiling(
            disk_type,
            disk_size_gb,
            provisioned_throughput=prov_tp,
            provisioned_iops=prov_iops,
        )

        kubelet_cfg = config.get("kubeletConfig") if isinstance(config.get("kubeletConfig"), dict) else {}
        raw_max_size = kubelet_cfg.get("containerLogMaxSize")
        raw_max_files = kubelet_cfg.get("containerLogMaxFiles")
        log_bounds_unset = raw_max_size is None and raw_max_files is None
        max_size_bytes = parse_kubelet_log_size_bytes(raw_max_size) or DEFAULT_CONTAINER_LOG_MAX_SIZE_BYTES
        try:
            max_files = int(raw_max_files) if raw_max_files is not None else DEFAULT_CONTAINER_LOG_MAX_FILES
        except (TypeError, ValueError):
            max_files = DEFAULT_CONTAINER_LOG_MAX_FILES
        if max_files <= 0:
            max_files = DEFAULT_CONTAINER_LOG_MAX_FILES
        per_container_budget_bytes = max_size_bytes * max_files

        pool_version = str(pool.get("version") or "").strip()
        if not pool_version and pool_nodes:
            pool_version = str(((pool_nodes[0].get("status") or {}).get("nodeInfo") or {}).get("kubeletVersion") or "").strip()

        disk_pressure_nodes: list[str] = []
        stall_nodes: list[str] = []
        stall_phrases: set[str] = set()
        peak_rate_mb_s: float | None = None
        peak_node = ""
        metric_source = ""
        peak_ephemeral_bytes = 0.0
        peak_ephemeral_node = ""
        ephemeral_watermark_breach = False
        fallback_eph_capacity = float(disk_size_gb) * BYTES_PER_GIB if disk_size_gb > 0 else 0.0

        # Order-independent per-node metric selection: take primary boot-disk
        # write rate when present for that node, otherwise fall back to its
        # logging byte_count rate, then pick the pool-wide peak (tie-breaking on
        # node name).
        for node in pool_nodes:
            n_name = str((node.get("metadata") or {}).get("name") or "").strip()
            if not n_name:
                continue
            if _node_has_disk_pressure_condition(node):
                disk_pressure_nodes.append(n_name)
            if n_name in rotation_stalls:
                stall_nodes.append(n_name)
                stall_phrases.update(rotation_stalls[n_name])
            node_rate: float | None = None
            node_source = ""
            if n_name in disk_rates:
                node_rate = disk_rates[n_name]
                node_source = DISK_WRITE_BYTES_METRIC
            elif n_name in log_rates:
                node_rate = log_rates[n_name]
                node_source = LOGGING_BYTE_COUNT_METRIC
            if node_rate is not None and (
                peak_rate_mb_s is None
                or node_rate > peak_rate_mb_s
                or (node_rate == peak_rate_mb_s and n_name < peak_node)
            ):
                peak_rate_mb_s = node_rate
                peak_node = n_name
                metric_source = node_source
            if n_name in ephemeral_used:
                used = ephemeral_used[n_name]
                if used > peak_ephemeral_bytes or (
                    used == peak_ephemeral_bytes and (not peak_ephemeral_node or n_name < peak_ephemeral_node)
                ):
                    peak_ephemeral_bytes = used
                    peak_ephemeral_node = n_name
                cap_raw = ((node.get("status") or {}).get("capacity") or {}).get("ephemeral-storage")
                node_cap = float(parse_kubelet_log_size_bytes(cap_raw) or 0) or fallback_eph_capacity
                if node_cap > 0 and (used / node_cap) >= BOOT_DISK_EPHEMERAL_WARN_RATIO:
                    ephemeral_watermark_breach = True

        for stalled_node, phrases in replaced_stalls_by_pool.get(pool_name, ()):
            stall_nodes.append(stalled_node)
            stall_phrases.update(phrases)

        disk_pressure_nodes.sort()
        stall_nodes.sort()

        throughput_breach = False
        ratio_pct: float | None = None
        if ceiling is not None and ceiling[0] > 0 and peak_rate_mb_s is not None:
            ratio = peak_rate_mb_s / ceiling[0]
            ratio_pct = ratio * PERCENT_SCALE
            throughput_breach = ratio >= BOOT_DISK_THROUGHPUT_WARN_RATIO

        advisory_134 = is_gke_134_page_cache_advisory(pool_version, disk_type)

        if not (disk_pressure_nodes or stall_nodes or throughput_breach or ephemeral_watermark_breach):
            continue

        if disk_pressure_nodes or stall_nodes or ephemeral_watermark_breach:
            severity = SEVERITY_CRITICAL
            impact = _IMPACT_BOOT_DISK_STALL
        else:
            severity = SEVERITY_MAJOR
            impact = _IMPACT_BOOT_DISK_THROUGHPUT

        parts: list[str] = []
        if ceiling is not None:
            parts.append(
                f"pool={pool_name} diskType={disk_type} diskSizeGb={disk_size_gb} "
                f"ceiling={ceiling[0]:.1f} MB/s ({ceiling[1]:.0f} read IOPS)"
            )
        else:
            parts.append(f"pool={pool_name} diskType={disk_type} diskSizeGb={disk_size_gb}")

        if peak_rate_mb_s is not None and ratio_pct is not None and ceiling is not None:
            parts.append(
                f"measured={peak_rate_mb_s:.2f} MB/s ({ratio_pct:.0f}% of {ceiling[0]:.1f} MB/s ceiling "
                f"on {peak_node} via {metric_source})"
            )
        elif peak_rate_mb_s is not None:
            parts.append(f"measured={peak_rate_mb_s:.2f} MB/s on {peak_node} via {metric_source}")

        if disk_pressure_nodes:
            parts.append(
                f"DiskPressure=True on {len(disk_pressure_nodes)} node(s): "
                f"{', '.join(disk_pressure_nodes[:MAX_EXCERPT_NODES])}"
            )
        if stall_nodes:
            phrases = ", ".join(sorted(stall_phrases))
            parts.append(
                f"kubelet log-rotation stall ({phrases}) on {len(stall_nodes)} node(s): "
                f"{', '.join(stall_nodes[:MAX_EXCERPT_NODES])}"
            )

        if peak_ephemeral_bytes > 0:
            eph_gib = peak_ephemeral_bytes / BYTES_PER_GIB
            budget_mib = per_container_budget_bytes / BYTES_PER_MIB
            parts.append(
                f"ephemeral_used={eph_gib:.1f} GiB on {peak_ephemeral_node} "
                f"(per-container log budget {budget_mib:.0f} MiB)"
            )

        if log_bounds_unset:
            parts.append(
                f"kubeletConfig.containerLogMaxSize/containerLogMaxFiles unset "
                f"(defaults {DEFAULT_CONTAINER_LOG_MAX_SIZE_LABEL} x {DEFAULT_CONTAINER_LOG_MAX_FILES})"
            )
        else:
            size_label = str(raw_max_size) if raw_max_size is not None else f"{DEFAULT_CONTAINER_LOG_MAX_SIZE_LABEL} (default)"
            files_label = str(raw_max_files) if raw_max_files is not None else f"{DEFAULT_CONTAINER_LOG_MAX_FILES} (default)"
            parts.append(
                f"kubeletConfig containerLogMaxSize={size_label} containerLogMaxFiles={files_label}"
            )

        if advisory_134:
            parts.append(
                f"advisory: GKE {pool_version} on {DISK_TYPE_PD_STANDARD} is exposed to the 1.34 "
                "logging-agent page-cache drop regression"
            )

        hits.append(
            {
                "namespace": "",
                "object": f"{NODE_POOL_OBJECT_PREFIX}{pool_name}",
                "severity": severity,
                "impact": impact,
                "excerpt": "; ".join(parts),
            }
        )
    return hits


# --------------------------------------------------------------------------- #
# obtainability-audit §3.32 `observability-agent-oom-or-crashloop` and
# §3.33 `fluentbit-cpu-throttling-backpressure`: live pod OOMKill/CrashLoop
# detection and `pods.metrics.k8s.io` CPU-limit saturation for in-cluster
# observability collectors (FluentBit, GMP, kube-state-metrics,
# gke-metrics-agent, DCGM exporter).
#
# Both checks apply an explicit allowlisted exception to S1 (and S2 for
# GKE-managed collectors) for named system observability namespaces while also
# covering user-deployed observability collectors in non-system namespaces.
# --------------------------------------------------------------------------- #


def _matches_collector_prefix(value: str, prefixes: tuple[str, ...]) -> bool:
    """Whether `value` equals one of `prefixes` or starts with it followed by a separator."""
    lower = (value or "").strip().lower()
    if not lower:
        return False
    for prefix in prefixes:
        if lower == prefix:
            return True
        if lower.startswith(prefix) and lower[len(prefix)] in OBSERVABILITY_PREFIX_SEPARATORS:
            return True
    return False


def _collector_identity_values(item: dict) -> list[str]:
    """Workload name and standard app labels used to classify observability collectors."""
    meta = item.get("metadata") or {}
    values = [str(meta.get("name") or "")]
    meta_labels = meta.get("labels") or {}
    tmpl_labels = (((item.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    for labels in (meta_labels, tmpl_labels):
        for key in OBSERVABILITY_NAME_LABELS:
            val = labels.get(key)
            if isinstance(val, str) and val.strip():
                values.append(val.strip())
    return values


def _is_inactive_observability_workload(item: dict) -> bool:
    """Whether a workload is scaled to zero (or a dormant DaemonSet with desired=0)."""
    kind = item.get("kind")
    spec = item.get("spec") or {}
    if kind in SCALABLE_WORKLOAD_KINDS:
        return spec.get("replicas") == 0
    if kind == DAEMONSET_KIND:
        status = item.get("status") or {}
        desired = status.get(DAEMONSET_STATUS_DESIRED)
        current = status.get(DAEMONSET_STATUS_CURRENT, 0)
        return isinstance(desired, int) and desired == 0 and (not isinstance(current, int) or current == 0)
    return False


def _is_gke_managed_observability_collector(ns: str, meta: dict) -> bool:
    """Whether an observability collector is GKE-managed rather than user-deployed."""
    labels = meta.get("labels") or {}
    annotations = meta.get("annotations") or {}
    if ADDON_MANAGER_MODE_LABEL in labels:
        return True
    if annotations.get(_GKE_COMPONENT_ANNOTATION):
        return True
    if ns in OBSERVABILITY_GKE_MANAGED_NAMESPACES:
        return True
    managed_by = str(labels.get(_MANAGED_BY_LABEL) or "").strip().lower()
    return managed_by in OBSERVABILITY_GKE_MANAGED_BY_VALUES


def _is_observability_collector(item: dict) -> bool:
    """Whether `item` is an active in-scope observability collector workload."""
    if item.get("kind") not in WORKLOAD_KINDS:
        return False
    meta = item.get("metadata") or {}
    labels = meta.get("labels") or {}
    annotations = meta.get("annotations") or {}
    if labels.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE or annotations.get(OPT_OUT_KEY) == OPT_OUT_EXEMPT_VALUE:
        return False
    if _defers_to_owner(meta):
        return False
    if _is_inactive_observability_workload(item):
        return False
    ns = str(meta.get("namespace") or "")
    if not ns:
        return False
    identities = _collector_identity_values(item)
    system_prefixes = OBSERVABILITY_SYSTEM_COLLECTOR_PREFIXES.get(ns)
    if system_prefixes is not None:
        return any(_matches_collector_prefix(val, system_prefixes) for val in identities)
    if _is_system_namespace(ns):
        return False
    if ADDON_MANAGER_MODE_LABEL in labels:
        return False
    return any(_matches_collector_prefix(val, OBSERVABILITY_USER_COLLECTOR_PREFIXES) for val in identities)


def _parse_cpu_cores(quantity: object, *, allow_zero: bool = False) -> Decimal | None:
    """Parse a Kubernetes CPU quantity (`n`, `u`, `m`, decimal, or scientific) to exact Decimal cores."""
    if quantity is None:
        return None
    text = str(quantity).strip()
    match = OBSERVABILITY_CPU_QUANTITY_RE.fullmatch(text)
    if not match:
        return None
    try:
        amount = Decimal(match.group(1))
    except InvalidOperation:
        return None
    scale = OBSERVABILITY_CPU_UNIT_SCALE[match.group(2)]
    cores = amount * scale
    if not cores.is_finite() or (
        cores < OBSERVABILITY_ZERO_DECIMAL if allow_zero else cores <= OBSERVABILITY_ZERO_DECIMAL
    ):
        return None
    return cores


def _format_cpu_millicores(cores: Decimal) -> str:
    """Format a CPU value in cores as millicores (`50m` or `0.5m` for sub-millicore)."""
    millicores = cores * OBSERVABILITY_MILLICORES_PER_CORE
    if millicores >= OBSERVABILITY_ONE_DECIMAL:
        return f"{round(millicores)}m"
    return f"{millicores:.1f}m"


def _container_cpu_limits_from_pod_spec(pod_spec: dict) -> dict[str, Decimal]:
    """Positive CPU limits in exact cores per container (regular containers and native sidecars)."""
    out: dict[str, Decimal] = {}
    containers = list(pod_spec.get("containers") or [])
    for init in pod_spec.get("initContainers") or []:
        if isinstance(init, dict) and init.get("restartPolicy") == RESTART_POLICY_ALWAYS:
            containers.append(init)
    for container in containers:
        if not isinstance(container, dict):
            continue
        cname = str(container.get("name") or "")
        if not cname:
            continue
        limit_raw = ((container.get("resources") or {}).get("limits") or {}).get("cpu")
        cores = _parse_cpu_cores(limit_raw)
        if cores is not None:
            out[cname] = cores
    return out


def _container_memory_limits_from_pod_spec(pod_spec: dict) -> dict[str, str]:
    """Raw memory limit string per container (regular and init containers)."""
    out: dict[str, str] = {}
    for container in list(pod_spec.get("containers") or []) + list(pod_spec.get("initContainers") or []):
        if not isinstance(container, dict):
            continue
        cname = str(container.get("name") or "")
        limit_raw = ((container.get("resources") or {}).get("limits") or {}).get("memory")
        if cname and limit_raw is not None and str(limit_raw).strip():
            out[cname] = str(limit_raw).strip()
    return out


def _observability_label_selector(spec: dict) -> str | None:
    """Deterministic `k=v,...` labelSelector from `spec.selector.matchLabels`, or None."""
    match_labels = ((spec.get("selector") or {}).get("matchLabels")) or {}
    if not isinstance(match_labels, dict) or not match_labels:
        return None
    pairs: list[str] = []
    for key, val in sorted(match_labels.items()):
        if not isinstance(key, str) or not isinstance(val, str) or not key.strip() or not val.strip():
            return None
        pairs.append(f"{key.strip()}{OBSERVABILITY_SELECTOR_ASSIGN}{val.strip()}")
    selector = OBSERVABILITY_SELECTOR_JOIN.join(pairs)
    return selector if OBSERVABILITY_SELECTOR_SAFE_RE.fullmatch(selector) else None


def observability_collector_workloads(dump: dict) -> list[dict]:
    """Active observability collector workloads across allowlisted system and user namespaces."""
    out: list[dict] = []
    for item in dump.get("items", []) or []:
        if not isinstance(item, dict) or not _is_observability_collector(item):
            continue
        meta = item.get("metadata") or {}
        ns = str(meta.get("namespace") or "")
        spec = item.get("spec") or {}
        identities = _collector_identity_values(item)
        out.append(
            {
                "kind": str(item.get("kind") or ""),
                "ns": ns,
                "name": str(meta.get("name") or ""),
                "spec": spec,
                "label_selector": _observability_label_selector(spec),
                "gke_managed": _is_gke_managed_observability_collector(ns, meta),
                "is_dcgm": any(_matches_collector_prefix(val, OBSERVABILITY_DCGM_PREFIXES) for val in identities),
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    out.sort(key=lambda w: (w["ns"], w["kind"], w["name"]))
    return out


def _observability_pod_record(item: dict) -> dict:
    """Minimal live Pod fields kept for §3.32 and §3.33."""
    meta = item.get("metadata") or {}
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    return {
        "ns": str(meta.get("namespace") or ""),
        "name": str(meta.get("name") or ""),
        "labels": meta.get("labels") or {},
        "owners": _controller_refs(meta),
        "deleting": bool(meta.get("deletionTimestamp")),
        "phase": str(status.get("phase") or ""),
        "conditions": [c for c in status.get("conditions") or [] if isinstance(c, dict)],
        "container_statuses": [
            cs
            for cs in (status.get("containerStatuses") or []) + (status.get("initContainerStatuses") or [])
            if isinstance(cs, dict)
        ],
        "cpu_limits": _container_cpu_limits_from_pod_spec(spec),
        "mem_limits": _container_memory_limits_from_pod_spec(spec),
    }


def _parse_pod_metrics(items: list[dict]) -> dict[tuple[str, str, str], Decimal]:
    """`(namespace, pod_name, container_name) -> cpu_cores` from `PodMetrics` items."""
    usage: dict[tuple[str, str, str], Decimal] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        ns = str(meta.get("namespace") or "")
        pod_name = str(meta.get("name") or "")
        if not ns or not pod_name:
            continue
        for container in item.get("containers") or []:
            if not isinstance(container, dict):
                continue
            cname = str(container.get("name") or "")
            raw_cpu = (container.get("usage") or {}).get("cpu")
            if not cname:
                continue
            cores = _parse_cpu_cores(raw_cpu, allow_zero=True)
            if cores is not None:
                usage[(ns, pod_name, cname)] = cores
    return usage


def _observability_query_scopes(workloads: list[dict]) -> list[tuple[str, str | None]]:
    """Deduplicated `(namespace, labelSelector)` scopes; an unselected workload
    in a namespace subsumes selector-scoped queries in that same namespace."""
    unfiltered_ns = {w["ns"] for w in workloads if not w.get("label_selector")}
    scopes: set[tuple[str, str | None]] = {(ns, None) for ns in unfiltered_ns}
    for workload in workloads:
        if workload["ns"] not in unfiltered_ns:
            scopes.add((workload["ns"], workload.get("label_selector")))
    return sorted(scopes, key=lambda s: (s[0], s[1] or ""))


def _observability_command_chain(
    resource: str,
    scopes: list[tuple[str, str | None]],
    kubeconfig: Path,
) -> str:
    """Join per-scope paged reads under one `KUBECONFIG` while staying below `MAX_COMMAND_CHARS`."""
    kc = shlex.quote(str(kubeconfig))
    reads = [
        shlex.join(
            list_argv(
                resource,
                namespace=ns,
                query={OBSERVABILITY_LABEL_SELECTOR_KEY: selector} if selector else None,
            )
        )
        for ns, selector in scopes
    ]
    if not reads:
        return paged_command_text((resource,), kubeconfig=kubeconfig)
    fallback_ns = scopes[0][0]
    if len(reads) == 1:
        single = OBSERVABILITY_COMMAND_SINGLE.format(kubeconfig=kc, read=reads[0])
        return (
            single
            if len(single) <= WI_MAX_COMMAND_CHARS
            else paged_command_text((resource,), namespace=fallback_ns, kubeconfig=kubeconfig)
        )
    kept: list[str] = []
    for read in reads:
        candidate = OBSERVABILITY_COMMAND_CHAIN_PREFIX.format(
            kubeconfig=kc,
            reads=OBSERVABILITY_COMMAND_JOIN.join([*kept, read]),
        )
        if len(candidate) > WI_MAX_COMMAND_CHARS:
            break
        kept.append(read)
    if not kept:
        return paged_command_text((resource,), namespace=fallback_ns, kubeconfig=kubeconfig)
    if len(kept) == 1:
        return OBSERVABILITY_COMMAND_SINGLE.format(kubeconfig=kc, read=kept[0])
    return OBSERVABILITY_COMMAND_CHAIN_PREFIX.format(
        kubeconfig=kc,
        reads=OBSERVABILITY_COMMAND_JOIN.join(kept),
    )


def _observability_mode_tag(workload: dict, autopilot: bool) -> str:
    """Short management and cluster-mode note for §3.32/§3.33 excerpts."""
    managed = OBSERVABILITY_GKE_MANAGED_NOTE if workload.get("gke_managed") else OBSERVABILITY_USER_MANAGED_NOTE
    mode = OBSERVABILITY_AUTOPILOT_NOTE if autopilot else OBSERVABILITY_STANDARD_NOTE
    return f"{managed}, {mode} cluster"


def _format_termination_detail(term: dict) -> str:
    """Format the observed termination `reason` and `exitCode` without fabricating either."""
    reason = str(term.get("reason") or "")
    exit_code = term.get("exitCode")
    has_code = isinstance(exit_code, int)
    if reason and has_code:
        return f"{reason} (exitCode {exit_code})"
    if reason:
        return reason
    if has_code:
        return f"exitCode {exit_code}"
    return OBSERVABILITY_OOM_REASON


def _container_oom_or_crashloop_reason(cs: dict) -> tuple[str, int] | None:
    """`(reason_summary, restart_count)` if `cs` shows OOMKill, CrashLoopBackOff, or high restarts."""
    restarts = cs.get("restartCount")
    restart_count = restarts if isinstance(restarts, int) and restarts >= 0 else 0
    ready = bool(cs.get("ready"))
    state = cs.get("state") or {}
    waiting = state.get("waiting") or {}
    waiting_reason = str(waiting.get("reason") or "")
    terminated = state.get("terminated") or {}
    last_terminated = (cs.get("lastState") or {}).get("terminated") or {}

    is_crashloop = waiting_reason == OBSERVABILITY_CRASHLOOP_REASON
    term_oom = (
        str(terminated.get("reason") or "") == OBSERVABILITY_OOM_REASON
        or terminated.get("exitCode") == OBSERVABILITY_OOM_EXIT_CODE
    )
    last_oom = restart_count > 0 and (
        str(last_terminated.get("reason") or "") == OBSERVABILITY_OOM_REASON
        or last_terminated.get("exitCode") == OBSERVABILITY_OOM_EXIT_CODE
    )
    if last_oom or term_oom:
        detail = _format_termination_detail(last_terminated if last_oom else terminated)
        if is_crashloop:
            return f"{OBSERVABILITY_CRASHLOOP_REASON} after {detail}", restart_count
        return detail, restart_count
    if is_crashloop:
        exit_code = last_terminated.get("exitCode")
        last_reason = str(last_terminated.get("reason") or "")
        if last_reason and isinstance(exit_code, int) and exit_code != 0:
            return f"{OBSERVABILITY_CRASHLOOP_REASON} (last {last_reason}, exitCode {exit_code})", restart_count
        return OBSERVABILITY_CRASHLOOP_REASON, restart_count
    last_exit = last_terminated.get("exitCode")
    if restart_count >= OBSERVABILITY_HIGH_RESTART_THRESHOLD and (
        not ready or (isinstance(last_exit, int) and last_exit != 0)
    ):
        last_reason = str(last_terminated.get("reason") or "")
        if last_reason and isinstance(last_exit, int) and last_exit != 0:
            return f"repeated restarts ({last_reason}, exitCode {last_exit})", restart_count
        return "repeated restarts", restart_count
    return None


def _pod_unschedulable_message(pod: dict) -> str:
    """Non-empty reason when a Pending pod has `PodScheduled=False` with `Unschedulable`."""
    if pod.get("phase") != OBSERVABILITY_PENDING_POD_PHASE:
        return ""
    for cond in pod.get("conditions") or []:
        if (
            cond.get("type") == OBSERVABILITY_POD_SCHEDULED_CONDITION
            and cond.get("status") == OBSERVABILITY_CONDITION_FALSE
            and cond.get("reason") == OBSERVABILITY_UNSCHEDULABLE_REASON
        ):
            return OBSERVABILITY_UNSCHEDULABLE_REASON
    return ""


def check_observability_agent_oom_or_crashloop(context: dict) -> list[dict]:
    """§3.32 -- an in-cluster observability collector whose pods are OOM-killed,
    crash-looping, restarting repeatedly, or (for DCGM exporters) unschedulable."""
    if OBSERVABILITY_AGENT_OOM_SLUG in (context.get("unevaluated") or {}):
        return []
    obs_workloads = context.get(OBSERVABILITY_WORKLOADS_KEY) or []
    pods = context.get(OBSERVABILITY_PODS_KEY) or []
    if not obs_workloads or not pods:
        return []
    autopilot = bool(context.get(CONTEXT_AUTOPILOT))
    hits: list[dict] = []
    for workload in obs_workloads:
        live_pods = [
            pod
            for pod in pods
            if not pod.get("deleting")
            and pod.get("phase") not in OBSERVABILITY_TERMINAL_POD_PHASES
            and _pod_belongs_to(pod, workload)
        ]
        if not live_pods:
            continue
        container_findings: dict[str, dict] = {}
        unschedulable_pods = 0
        for pod in live_pods:
            pod_hit = False
            for cs in pod.get("container_statuses") or []:
                detected = _container_oom_or_crashloop_reason(cs)
                if detected is None:
                    continue
                reason_text, restarts = detected
                cname = str(cs.get("name") or "")
                mem_limit = (pod.get("mem_limits") or {}).get(cname) or ""
                entry = container_findings.setdefault(
                    cname, {"reasons": [], "pods": 0, "max_restarts": 0, "mem_limit": ""}
                )
                entry["pods"] += 1
                entry["max_restarts"] = max(entry["max_restarts"], restarts)
                if reason_text not in entry["reasons"]:
                    entry["reasons"].append(reason_text)
                if mem_limit and not entry["mem_limit"]:
                    entry["mem_limit"] = mem_limit
                pod_hit = True
            if not pod_hit and workload.get("is_dcgm") and _pod_unschedulable_message(pod):
                unschedulable_pods += 1
        if not container_findings and unschedulable_pods == 0:
            continue
        parts: list[str] = []
        total_pods = len(live_pods)
        for cname in sorted(container_findings):
            info = container_findings[cname]
            reasons = OBSERVABILITY_LIST_JOIN.join(info["reasons"])
            limit_clause = f" at memory limit {info['mem_limit']}" if info["mem_limit"] else ""
            parts.append(
                f"container {cname}: {info['pods']} of {total_pods} pod(s) in {reasons}{limit_clause} "
                f"(max restartCount={info['max_restarts']})"
            )
        if unschedulable_pods:
            parts.append(f"{unschedulable_pods} of {total_pods} GPU exporter pod(s) Pending ({OBSERVABILITY_UNSCHEDULABLE_REASON})")
        mode_tag = _observability_mode_tag(workload, autopilot)
        hits.append(
            {
                "namespace": workload["ns"],
                "object": f"{workload['kind']}/{workload['name']}",
                "severity": SEVERITY_MAJOR,
                "excerpt": f"{OBSERVABILITY_COMMAND_JOIN.join(parts)} ({mode_tag})",
                "reconciler": workload.get("reconciler"),
                "release": workload.get("release"),
            }
        )
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


def check_fluentbit_cpu_throttling_backpressure(context: dict) -> list[dict]:
    """§3.33 -- an in-cluster observability collector container running at or above
    80% of its CPU limit according to `pods.metrics.k8s.io`, risking CFS throttling
    and log/metric backpressure behind Running pods with zero restarts."""
    if FLUENTBIT_CPU_THROTTLING_SLUG in (context.get("unevaluated") or {}):
        return []
    obs_workloads = context.get(OBSERVABILITY_WORKLOADS_KEY) or []
    pods = context.get(OBSERVABILITY_PODS_KEY) or []
    pod_metrics = context.get(OBSERVABILITY_POD_METRICS_KEY) or {}
    if not obs_workloads or not pods or not pod_metrics:
        return []
    autopilot = bool(context.get(CONTEXT_AUTOPILOT))
    hits: list[dict] = []
    for workload in obs_workloads:
        running_pods = [
            pod
            for pod in pods
            if not pod.get("deleting")
            and pod.get("phase") == OBSERVABILITY_RUNNING_POD_PHASE
            and _pod_belongs_to(pod, workload)
        ]
        if not running_pods:
            continue
        by_container: dict[str, dict] = {}
        throttled_pod_names: set[str] = set()
        max_workload_ratio = OBSERVABILITY_ZERO_DECIMAL
        for pod in running_pods:
            limits = pod.get("cpu_limits") or {}
            for cname, limit_cores in sorted(limits.items()):
                if limit_cores <= OBSERVABILITY_ZERO_DECIMAL:
                    continue
                usage_cores = pod_metrics.get((pod["ns"], pod["name"], cname))
                if usage_cores is None:
                    continue
                ratio = usage_cores / limit_cores
                if ratio < OBSERVABILITY_CPU_THROTTLE_RATIO:
                    continue
                throttled_pod_names.add(pod["name"])
                max_workload_ratio = max(max_workload_ratio, ratio)
                entry = by_container.setdefault(
                    cname,
                    {
                        "pods": 0,
                        "max_usage": OBSERVABILITY_ZERO_DECIMAL,
                        "limit": limit_cores,
                        "max_ratio": OBSERVABILITY_ZERO_DECIMAL,
                    },
                )
                entry["pods"] += 1
                if ratio >= entry["max_ratio"]:
                    entry["max_usage"] = usage_cores
                    entry["limit"] = limit_cores
                    entry["max_ratio"] = ratio
        if not by_container:
            continue
        severity = (
            SEVERITY_MAJOR
            if max_workload_ratio >= OBSERVABILITY_CPU_THROTTLE_MAJOR_RATIO
            or len(throttled_pod_names) >= OBSERVABILITY_CPU_THROTTLE_MAJOR_POD_COUNT
            else SEVERITY_MINOR
        )
        total_pods = len(running_pods)
        parts = [
            (
                f"container {cname}: {info['pods']} of {total_pods} Running pod(s) using "
                f"{_format_cpu_millicores(info['max_usage'])} against CPU limit "
                f"{_format_cpu_millicores(info['limit'])} "
                f"({round(info['max_ratio'] * OBSERVABILITY_PERCENT_SCALE)}% of limit)"
            )
            for cname, info in sorted(by_container.items())
        ]
        mode_tag = _observability_mode_tag(workload, autopilot)
        hits.append(
            {
                "namespace": workload["ns"],
                "object": f"{workload['kind']}/{workload['name']}",
                "severity": severity,
                "excerpt": f"{OBSERVABILITY_COMMAND_JOIN.join(parts)} ({mode_tag})",
                "reconciler": workload.get("reconciler"),
                "release": workload.get("release"),
            }
        )
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


def read_observability_pods_and_metrics(
    context: dict,
    commands: dict,
    dump: dict,
    kubeconfig: Path,
    *,
    run: RunFn,
) -> None:
    """Targeted selector-narrowed pod and `pods.metrics.k8s.io` reads for §3.32 and §3.33.

    Issued only when the dump contains active observability collector workloads.
    A failed pod read leaves both checks unevaluated; a failed metrics read
    leaves §3.33 unevaluated while keeping §3.32 evaluated.
    """
    obs_workloads = observability_collector_workloads(dump)
    context[OBSERVABILITY_WORKLOADS_KEY] = obs_workloads
    context[OBSERVABILITY_PODS_KEY] = []
    context[OBSERVABILITY_POD_METRICS_KEY] = {}
    if not obs_workloads:
        return
    pod_scopes = _observability_query_scopes(obs_workloads)
    env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
    pods_by_key: dict[tuple[str, str], dict] = {}
    pod_runs: list[Run] = []
    for ns, selector in pod_scopes:
        query = {OBSERVABILITY_LABEL_SELECTOR_KEY: selector} if selector else None
        parsed, result = paged_dump(
            (PODS_KIND,),
            namespace=ns,
            query=query,
            max_pages=OBSERVABILITY_PODS_MAX_PAGES,
            run=run,
            env=env,
            timeout=DEFAULT_TIMEOUT_S,
        )
        if parsed is None:
            log(
                OBSERVABILITY_READ_LOG.format(
                    slug=OBSERVABILITY_AGENT_OOM_SLUG,
                    what=PODS_KIND,
                    namespace=ns,
                    rc=result.rc,
                    stderr=result.stderr.strip()[:ERROR_EXCERPT_CHARS],
                )
            )
            reason = OBSERVABILITY_POD_READ_UNEVALUATED.format(
                prefix=UNDETERMINED_PREFIX,
                namespace=ns,
                what=_pull_read_failure(
                    result,
                    max_pages=OBSERVABILITY_PODS_MAX_PAGES,
                    item_noun=OBSERVABILITY_PODS_ITEM_NOUN,
                ),
            )
            for slug in (OBSERVABILITY_AGENT_OOM_SLUG, FLUENTBIT_CPU_THROTTLING_SLUG):
                if slug in commands:
                    commands.pop(slug, None)
                    context.setdefault("unevaluated", {})[slug] = reason
            return
        pod_runs.append(result)
        for item in parsed.get("items") or []:
            if not isinstance(item, dict):
                continue
            rec = _observability_pod_record(item)
            pods_by_key[(rec["ns"], rec["name"])] = rec

    all_pods = [pods_by_key[k] for k in sorted(pods_by_key)]
    context[OBSERVABILITY_PODS_KEY] = all_pods
    pod_cmd = _observability_command_chain(PODS_KIND, pod_scopes, kubeconfig)
    pod_record = _record(
        pod_cmd,
        Run([], 0, "".join(r.stdout for r in pod_runs), "", sum(r.duration_s for r in pod_runs)),
    )
    if OBSERVABILITY_AGENT_OOM_SLUG in commands:
        commands[OBSERVABILITY_AGENT_OOM_SLUG] = pod_record

    if FLUENTBIT_CPU_THROTTLING_SLUG not in commands:
        return
    limited_workloads: list[dict] = []
    for workload in obs_workloads:
        for pod in all_pods:
            if (
                not pod.get("deleting")
                and pod.get("phase") == OBSERVABILITY_RUNNING_POD_PHASE
                and pod.get("cpu_limits")
                and _pod_belongs_to(pod, workload)
            ):
                limited_workloads.append(workload)
                break
    if not limited_workloads:
        commands[FLUENTBIT_CPU_THROTTLING_SLUG] = pod_record
        return
    metrics_scopes = _observability_query_scopes(limited_workloads)
    metrics_items: list[dict] = []
    metrics_runs: list[Run] = []
    for ns, selector in metrics_scopes:
        query = {OBSERVABILITY_LABEL_SELECTOR_KEY: selector} if selector else None
        parsed, result = paged_dump(
            (POD_METRICS_KIND,),
            namespace=ns,
            query=query,
            max_pages=OBSERVABILITY_PODS_MAX_PAGES,
            run=run,
            env=env,
            timeout=DEFAULT_TIMEOUT_S,
        )
        if parsed is None:
            log(
                OBSERVABILITY_READ_LOG.format(
                    slug=FLUENTBIT_CPU_THROTTLING_SLUG,
                    what=POD_METRICS_KIND,
                    namespace=ns,
                    rc=result.rc,
                    stderr=result.stderr.strip()[:ERROR_EXCERPT_CHARS],
                )
            )
            commands.pop(FLUENTBIT_CPU_THROTTLING_SLUG, None)
            context.setdefault("unevaluated", {})[FLUENTBIT_CPU_THROTTLING_SLUG] = (
                OBSERVABILITY_METRICS_READ_UNEVALUATED.format(
                    prefix=UNDETERMINED_PREFIX,
                    namespace=ns,
                    what=_pull_read_failure(
                        result,
                        max_pages=OBSERVABILITY_PODS_MAX_PAGES,
                        item_noun=OBSERVABILITY_METRICS_ITEM_NOUN,
                    ),
                )
            )
            return
        metrics_runs.append(result)
        metrics_items.extend(parsed.get("items") or [])
    context[OBSERVABILITY_POD_METRICS_KEY] = _parse_pod_metrics(metrics_items)
    metrics_cmd = _observability_command_chain(POD_METRICS_KIND, metrics_scopes, kubeconfig)
    commands[FLUENTBIT_CPU_THROTTLING_SLUG] = _record(
        metrics_cmd,
        Run([], 0, "".join(r.stdout for r in metrics_runs), "", sum(r.duration_s for r in metrics_runs)),
    )


def _receives_pod_volumes(path: str) -> bool:
    """Whether a host path is `/var/lib/kubelet/pods`, a directory under it, or
    a parent of it other than `/`: the paths through which a container receives
    other pods' volume mounts."""
    norm = posixpath.normpath(REPEATED_SEPARATORS.sub(HOST_PATH_SEPARATOR, path))
    if norm == HOST_PATH_SEPARATOR:
        return False
    return (
        norm == KUBELET_PODS_DIR
        or norm.startswith(KUBELET_PODS_DIR + HOST_PATH_SEPARATOR)
        or KUBELET_PODS_DIR.startswith(norm + HOST_PATH_SEPARATOR)
    )


def check_hostpath_mount_propagation(workload: dict, context: dict) -> dict | None:
    """§3.34 -- a container or init container mounting a `hostPath` volume with
    `mountPropagation: Bidirectional` (any path) or `HostToContainer` on a path
    that receives other pods' volume mounts (`_receives_pod_volumes`). A pod running the CSI node-driver-registrar
    is a CSI node plugin, which needs `Bidirectional`, and is skipped."""
    del context
    template = workload["template"]
    host_paths = {
        volume["name"]: volume[HOST_PATH_VOLUME]["path"]
        for volume in template.get("volumes") or []
        if isinstance(volume, dict)
        and volume.get("name")
        and isinstance(volume.get(HOST_PATH_VOLUME), dict)
        and volume[HOST_PATH_VOLUME].get("path")
    }
    if not host_paths:
        return None
    containers = (template.get("containers") or []) + (template.get("initContainers") or [])
    if any(CSI_NODE_DRIVER_REGISTRAR_IMAGE in str(c.get("image") or "") for c in containers):
        return None
    hits: list[str] = []
    bidirectional = False
    for container in containers:
        for mount in container.get("volumeMounts") or []:
            if not isinstance(mount, dict) or mount.get("name") not in host_paths:
                continue
            mode = mount.get(MOUNT_PROPAGATION_KEY)
            path = host_paths[mount["name"]]
            if mount.get("subPath"):
                path = posixpath.join(path, mount["subPath"])
            if mode == MOUNT_PROPAGATION_BIDIRECTIONAL:
                bidirectional = True
            elif not (mode == MOUNT_PROPAGATION_HOST_TO_CONTAINER and _receives_pod_volumes(path)):
                continue
            hits.append(
                MOUNT_PROPAGATION_HIT_TEMPLATE.format(
                    container=container.get("name") or MOUNT_PROPAGATION_CONTAINER_DEFAULT_NAME,
                    path=path,
                    mode=mode,
                )
            )
    if not hits:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": MOUNT_PROPAGATION_EXCERPT_TEMPLATE.format(hits=MOUNT_PROPAGATION_HIT_JOIN.join(hits)),
        "impact": (
            _IMPACT_HOSTPATH_MOUNT_PROPAGATION_BIDIRECTIONAL
            if bidirectional
            else _IMPACT_HOSTPATH_MOUNT_PROPAGATION_HOST_TO_CONTAINER
        ),
    }


def _group_oom_kill_rule():
    """The readiness rule module whose `multi_process_shape` names a forking container."""
    _upgrade_readiness()
    return importlib.import_module(GROUP_OOM_KILL_MODULE)


def _forking_shape(container: dict) -> str | None:
    """How a container starts other processes, by the readiness rule's predicate, or
    None; a script that predicate cannot read is None here."""
    rule = _group_oom_kill_rule()
    shape = rule.multi_process_shape(container)
    return None if shape == rule.SHAPE_UNREADABLE else shape


def _pool_listed_label_sets(pool: dict) -> list[dict]:
    """The node labels a pool listing states for the pool's nodes, one set per zone:
    the labels GKE derives from pool fields, the pool name, and `config.labels`."""
    config = pool.get("config") or {}
    machine = str(config.get(MACHINE_TYPE_FIELD) or "")
    family = machine.split(MACHINE_FAMILY_SEPARATOR, 1)[0]
    if family in PID_N1_TYPE_PREFIXES:
        family = PID_N1_FAMILY
    image = str(config.get(IMAGE_TYPE_FIELD) or "").upper()
    labels: dict = {NODE_POOL_LABEL: pool.get("name") or ""}
    for key in OS_LABEL_KEYS:
        labels[key] = OS_WINDOWS if image.startswith(WINDOWS_IMAGE_PREFIX) else OS_LINUX
    if family:
        labels[MACHINE_FAMILY_LABEL] = family
        for key in ARCH_LABEL_KEYS:
            labels[key] = ARCH_ARM64_VALUE if family in ARM_MACHINE_FAMILIES else ARCH_AMD64_VALUE
    if machine:
        for key in INSTANCE_TYPE_LABEL_KEYS:
            labels[key] = machine
    for prefix, distribution in OS_DISTRIBUTION_BY_IMAGE_PREFIX:
        if image.startswith(prefix):
            labels[OS_DISTRIBUTION_LABEL] = distribution
    if (config.get(WORKLOAD_METADATA_FIELD) or {}).get(WORKLOAD_METADATA_MODE_FIELD) == WORKLOAD_METADATA_GKE_MODE:
        labels[METADATA_SERVER_LABEL] = LABEL_TRUE
    if (config.get(SANDBOX_CONFIG_FIELD) or {}).get(SANDBOX_TYPE_FIELD) == SANDBOX_TYPE_GVISOR:
        labels[GVISOR_SANDBOX_TAINT_KEY] = GVISOR_RUNTIME_CLASS
    if config.get(SPOT_FIELD):
        labels[SPOT_LABEL] = LABEL_TRUE
    if config.get(PREEMPTIBLE_FIELD):
        labels[PREEMPTIBLE_LABEL] = LABEL_TRUE
    accelerators = [a.get(ACCELERATOR_TYPE_FIELD) for a in config.get(ACCELERATORS_FIELD) or [] if isinstance(a, dict)]
    if accelerators and accelerators[0]:
        labels[ACCELERATOR_LABEL] = accelerators[0]
    labels.update(config.get("labels") or {})
    zones = [z for z in pool.get(POOL_LOCATIONS_FIELD) or [] if z]
    if not zones:
        return [labels]
    return [{**labels, **{key: zone for key in ZONE_LABEL_KEYS}} for zone in zones]


def _template_selector_keys(template: dict) -> set[str]:
    """Every key the template's node selector and required node affinity name. A `matchFields`
    term or a `Gt`/`Lt` expression, which the scheduling helpers do not read, adds a key no
    listing decides."""
    keys = set(template.get("nodeSelector") or {})
    required = ((template.get("affinity") or {}).get(NODE_AFFINITY_FIELD) or {}).get(REQUIRED_NODE_AFFINITY_FIELD) or {}
    for term in required.get(NODE_SELECTOR_TERMS_FIELD) or []:
        for e in term.get(MATCH_EXPRESSIONS_FIELD) or []:
            if not e.get("key"):
                continue
            unread = e.get("operator") in UNREAD_AFFINITY_OPERATORS
            keys.add(UNREAD_AFFINITY_KEY_TEMPLATE.format(part=e.get("operator"), key=e["key"]) if unread else e["key"])
        keys.update(
            UNREAD_AFFINITY_KEY_TEMPLATE.format(part=MATCH_FIELDS_FIELD, key=f.get("key"))
            for f in term.get(MATCH_FIELDS_FIELD) or []
        )
    return keys


def _pool_with_labels(pool: dict, labels: dict) -> dict:
    """The pool as `_pool_satisfies_scheduling_selectors` reads it, carrying `labels`."""
    return {**pool, "config": {**(pool.get("config") or {}), "labels": labels}}


def _pool_pod_pids_limited(pool: dict) -> bool:
    """Whether a node pool's kubelet configuration sets a pod PID limit."""
    raw = ((pool.get("config") or {}).get(KUBELET_CONFIG_FIELD) or {}).get(POD_PIDS_LIMIT_FIELD)
    try:
        return int(raw or 0) > 0
    except (TypeError, ValueError):
        return False


def check_pid_exhaustion(workload: dict, context: dict) -> dict | None:
    """§3.35 -- a container or init container that starts other processes
    (`_forking_shape`), where a pool the workload can run on sets no pod PID
    limit: its node selector and required node affinity match the labels the
    listing states for the pool's nodes (`_pool_listed_label_sets`, any zone),
    and it tolerates the pool's taints. A selector key the listing does not
    decide leaves the pools unknown and names nothing."""
    pools = context.get(PID_POOLS_KEY) or []
    if not pools:
        # Not read (Autopilot, a failed pool read or a missing predicate): nothing to name.
        return None
    template = workload["template"]
    containers = (template.get("containers") or []) + (template.get("initContainers") or [])
    hits = [
        PID_CONTAINER_HIT_TEMPLATE.format(container=c.get("name") or MOUNT_PROPAGATION_CONTAINER_DEFAULT_NAME, how=how)
        for c in containers
        if isinstance(c, dict) and (how := _forking_shape(c))
    ]
    if not hits:
        return None
    # The selectors GKE admission adds to the pods: a namespace or cluster default ComputeClass
    # (as §3.30 reads it), and the gvisor RuntimeClass's sandbox node selector.
    effective_selector = dict(template.get("nodeSelector") or {})
    default_cc = _default_compute_class_for_workload(workload, context)
    if default_cc:
        effective_selector[COMPUTE_CLASS_LABEL] = default_cc
    if template.get("runtimeClassName") == GVISOR_RUNTIME_CLASS:
        effective_selector[GVISOR_SANDBOX_TAINT_KEY] = GVISOR_RUNTIME_CLASS
    effective_template = {**template, "nodeSelector": effective_selector}
    decided = set(LISTING_DECIDED_LABEL_KEYS)
    for pool in pools:
        decided.update((pool.get("config") or {}).get("labels") or {})
    if not _template_selector_keys(effective_template) <= decided:
        return None
    tolerations = _gke_effective_tolerations(effective_template)
    reachable = [
        p for p in pools
        if _tolerates_pool(tolerations, p)
        and any(
            _pool_satisfies_scheduling_selectors(effective_template, _pool_with_labels(p, labels))
            for labels in _pool_listed_label_sets(p)
        )
    ]
    open_pools = [p for p in reachable if not _pool_pod_pids_limited(p)]
    if not open_pools:
        return None
    named = PID_POOL_JOIN.join(
        PID_POOL_TEMPLATE.format(
            name=p.get("name") or "",
            machine=(p.get("config") or {}).get(MACHINE_TYPE_FIELD) or MACHINE_TYPE_UNKNOWN,
        )
        for p in open_pools
    )
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": PID_EXHAUSTION_EXCERPT_TEMPLATE.format(hits=PID_HIT_JOIN.join(hits), pools=named),
        "impact": _IMPACT_PID_EXHAUSTION,
    }


def apiserver_logging_components(item: dict) -> list[str] | None:
    """The logging components a `clusters list` item enables, or None when the
    item carries no `loggingConfig` (an older listing, or a field mask).
    A cluster whose `loggingService` is `none` sends nothing to Cloud Logging,
    whatever its components say, so it reads as no component at all."""
    if str(item.get(LOGGING_SERVICE_FIELD) or "") == LOGGING_SERVICE_NONE:
        return []
    config = item.get(LOGGING_CONFIG_FIELD)
    if not isinstance(config, dict):
        return None
    components = (config.get(LOGGING_COMPONENT_CONFIG_FIELD) or {}).get(LOGGING_ENABLE_COMPONENTS_FIELD) or []
    return [str(c) for c in components if isinstance(c, str)]


def heavy_list_logging_reason(cluster: dict) -> tuple[str, str] | None:
    """Why §3.36 cannot read this cluster's callers, as (context key, reason):
    `not_applicable` where the API server request log is off, `unevaluated`
    where the listing did not say; None when the log is on and the read may run."""
    components = cluster.get(APISERVER_LOGGING_KEY)
    if components is None:
        return CONTEXT_UNEVALUATED_KEY, APISERVER_LOGGING_UNKNOWN_REASON.format(prefix=UNDETERMINED_PREFIX)
    if APISERVER_LOGGING_COMPONENT in components:
        return None
    return CONTEXT_NOT_APPLICABLE_KEY, APISERVER_LOGGING_OFF_REASON.format(
        components=LOGGING_COMPONENTS_JOIN.join(components) or LOGGING_COMPONENTS_NONE_TEXT,
    )


def check_heavy_list_caller(context: dict) -> list[dict]:
    """§3.36 -- the callers the request-log read put on the context; that read
    names each one it counted at or above the threshold (`_collect_heavy_list_callers`)."""
    return list(context.get(HEAVY_LIST_CALLER_SLUG) or [])


def parse_httplog(message: str) -> dict[str, str]:
    """The key="value" pairs of one API server httplog line."""
    return {key: quoted if quoted else bare for key, quoted, bare in HTTPLOG_PAIR_RE.findall(message or "")}


def list_query_params(query: str) -> dict[str, str]:
    """Each key's first value in a request's query, as the API server reads it."""
    params: dict[str, str] = {}
    for pair in query.split(QUERY_PAIR_SEPARATOR):
        if not pair or QUERY_REFUSED_SEPARATOR in pair or QUERY_BAD_ESCAPE_RE.search(pair):
            continue
        key, _, value = pair.partition(QUERY_VALUE_SEPARATOR)
        params.setdefault(urllib.parse.unquote_plus(key), urllib.parse.unquote_plus(value))
    return params


def cluster_wide_list_resource(uri: str) -> str | None:
    """The resource a request lists across the whole cluster, as `<plural>` in
    the core group and `<plural>.<group>` in any other, or None when the
    request is namespaced, narrowed by a selector, a watch or a later page, is
    a count read, or lists the metrics API."""
    path, _, query = (uri or "").partition(URI_QUERY_START)
    match = CLUSTER_WIDE_LIST_PATH_RE.match(path)
    if not match or match.group(1) in UNCOUNTED_LIST_GROUPS:
        return None
    params = list_query_params(query)
    if any(params.get(key, "").strip(BLANK_SELECTOR_CHARS) for key in NARROWING_QUERY_KEYS):
        return None
    watch = params.get(WATCH_QUERY_KEY)
    if watch is not None and watch.lower() not in WATCH_FALSE_VALUES:
        return None
    one_object = COUNT_READ_LIMIT_RE.fullmatch(params.get(LIMIT_QUERY_KEY, "")) is not None
    cached = match.groups() not in UNCACHED_LIST_TYPES
    if one_object and not (cached and params.get(RESOURCE_VERSION_QUERY_KEY) == RESOURCE_VERSION_FROM_CACHE):
        return None
    group, plural = match.groups()
    return f"{plural}{RESOURCE_GROUP_SEPARATOR}{group}" if group else plural


def count_cluster_wide_lists(entries: list) -> dict[tuple[str, str, str], int]:
    """(source address without its port, user agent, resource) -> how many
    cluster-wide lists of that resource the caller made in the entries."""
    counts: dict[tuple[str, str, str], int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        payload = entry.get(LOG_ENTRY_PAYLOAD_KEY)
        line = parse_httplog(str((payload if isinstance(payload, dict) else {}).get(LOG_ENTRY_MESSAGE_KEY) or ""))
        if line.get(HTTPLOG_VERB_KEY) != HTTPLOG_VERB_LIST:
            continue
        if not line.get(HTTPLOG_RESP_KEY, "").startswith(HTTPLOG_RESP_COUNTED_PREFIXES):
            continue
        resource = cluster_wide_list_resource(line.get(HTTPLOG_URI_KEY, ""))
        if resource is None:
            continue
        source = line.get(HTTPLOG_SOURCE_KEY, "")
        address = source.rpartition(":")[0] or source
        key = (address, line.get(HTTPLOG_AGENT_KEY, ""), resource)
        counts[key] = counts.get(key, 0) + 1
    return counts


def heavy_list_source_kind(
    address: str, pod_cidrs: tuple[str, ...], node_addresses: frozenset[str] = frozenset()
) -> str:
    """'pod' for an address in one of the cluster's pod ranges, 'outside' for
    any other public address that is not a node's own (a client outside the
    cluster, kube-agents' own host included; also a VPC client where the VPC
    uses public ranges privately, and a caller at a node's external address),
    and 'provider' for every other address: loopback, a node's own address
    (its `InternalIP`), private ranges and the shared range 100.64.0.0/10 (the
    control plane, the nodes' own components and the VPC's clients), which
    are not named."""
    if address.startswith(LOOPBACK_SOURCE_PREFIXES):
        return HEAVY_LIST_SOURCE_PROVIDER
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return HEAVY_LIST_SOURCE_PROVIDER
    networks = (_pod_network(cidr) for cidr in pod_cidrs)
    if any(network is not None and ip in network for network in networks):
        return HEAVY_LIST_SOURCE_POD
    if str(ip) in node_addresses:
        return HEAVY_LIST_SOURCE_PROVIDER
    return HEAVY_LIST_SOURCE_OUTSIDE if ip.is_global else HEAVY_LIST_SOURCE_PROVIDER


def _pod_network(pod_cidr: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """A pod range as a network, or None for an empty one or one that does
    not parse."""
    try:
        return ipaddress.ip_network(pod_cidr, strict=False) if pod_cidr else None
    except ValueError:
        return None


def heavy_list_pod_cidrs(cluster: dict) -> tuple[str, ...]:
    """The cluster's pod ranges from its listing: its own (`clusterIpv4Cidr`)
    first, then each listed node pool's where it differs. Empty when the
    cluster's own is absent or does not parse; a pool with no readable range
    adds none."""
    own = str(cluster.get(POD_CIDR_KEY) or "")
    if _pod_network(own) is None:
        return ()
    cidrs = [own]
    pools = cluster.get(LISTED_NODE_POOLS_KEY)
    for pool in pools if isinstance(pools, list) else []:
        config = pool.get(NODE_POOL_NETWORK_CONFIG_FIELD) if isinstance(pool, dict) else None
        cidr = str((config if isinstance(config, dict) else {}).get(NODE_POOL_POD_CIDR_FIELD) or "")
        if cidr not in cidrs and _pod_network(cidr) is not None:
            cidrs.append(cidr)
    return tuple(cidrs)


def node_internal_addresses(nodes: list) -> frozenset[str]:
    """Each node's internal addresses (`status.addresses`), from the nodes the
    audit read."""
    found: set[str] = set()
    for node in nodes:
        status = node.get("status") if isinstance(node, dict) else None
        for entry in (status if isinstance(status, dict) else {}).get("addresses") or []:
            if isinstance(entry, dict) and entry.get("type") == NODE_INTERNAL_ADDRESS_TYPE and entry.get("address"):
                found.add(str(entry["address"]))
    return frozenset(found)


def _controlling_owner_ref(pod: dict) -> dict:
    """The owner reference that controls a pod (the one marked `controller`,
    else the first), whole, or {} for a pod with none."""
    refs = [o for o in (pod.get("metadata") or {}).get("ownerReferences") or [] if isinstance(o, dict)]
    return next(iter(sorted(refs, key=lambda o: not o.get("controller"))), {})


def _pod_owner(pod: dict) -> tuple[str, str, str]:
    """(namespace, kind, name) of the workload that owns a pod: a ReplicaSet
    whose name ends in its pod's pod-template-hash is read as its Deployment
    (any other ReplicaSet is named itself); a pod with no owner is named
    itself."""
    meta = pod.get("metadata") or {}
    namespace = str(meta.get("namespace") or "")
    owner = _controlling_owner_ref(pod)
    if not owner:
        return namespace, POD_KIND, str(meta.get("name") or "")
    kind, name = str(owner.get("kind") or ""), str(owner.get("name") or "")
    template_hash = (meta.get("labels") or {}).get(POD_TEMPLATE_HASH_LABEL)
    if kind == REPLICASET_KIND and template_hash and name.endswith(f"-{template_hash}"):
        return namespace, DEPLOYMENT_KIND, name[: -len(template_hash) - 1]
    return namespace, kind, name


def _heavy_list_pod_excluded(pod: dict, owner_kind: str, owner: tuple[str, str, str], survivors: frozenset) -> bool:
    """The standard exclusions for §3.36's pod caller. A Job's pod is S5. A pod
    of a workload this audit reads is named only when that workload survives
    S1–S5 (`survivors`, `normalize_workloads`'s output), so the label, opt-out
    and replica rules are decided on the workload as for every other check. A
    pod with no such owner is read for S2 and S4 on its own metadata."""
    first = _controlling_owner_ref(pod)
    if first.get("kind") == HEAVY_LIST_S5_OWNER_KIND and str(first.get("apiVersion") or "").startswith(BATCH_API_GROUP_PREFIX):
        return True
    if owner_kind in WORKLOAD_KINDS:
        return owner not in survivors
    meta = pod.get("metadata") or {}
    labels, annotations = meta.get("labels") or {}, meta.get("annotations") or {}
    return ADDON_MANAGER_MODE_LABEL in labels or _opted_out(labels, annotations)  # S2, S4


def heavy_list_hits(
    counts: dict,
    pod_cidrs: tuple[str, ...],
    pods_by_ip: dict[str, dict],
    *,
    truncated: bool,
    survivors: frozenset,
    node_addresses: frozenset[str] = frozenset(),
    workload_records: dict[tuple[str, str, str], dict] | None = None,
) -> list[dict]:
    """§3.36's hits: each caller with a resource listed at least
    `HEAVY_LIST_MIN_COUNT` times, grouped by the workload (or outside caller)
    it resolves to. A provider address and a pod the standard exclusions drop
    (`_heavy_list_pod_excluded`, S1 here) are left out, and so is a pod address
    with no pod (gone since): the exclusions are read from the pod. A hit on a
    workload carries that workload's `reconciler` and `release` from
    `workload_records`, keyed as `survivors` is, since a cluster check's
    finding takes them from its hit."""
    grouped: dict[tuple[str, str], dict] = {}
    for (address, agent, resource), count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if count < HEAVY_LIST_MIN_COUNT:
            continue
        kind = heavy_list_source_kind(address, pod_cidrs, node_addresses)
        if kind == HEAVY_LIST_SOURCE_PROVIDER:
            continue
        namespace, obj = "", HEAVY_LIST_OUTSIDE_OBJECT.format(ip=address)
        pod = pods_by_ip.get(address) if kind == HEAVY_LIST_SOURCE_POD else None
        if kind == HEAVY_LIST_SOURCE_POD and pod is None:
            # Gone since its lists. Its namespace and owner decide the standard
            # exclusions, so the address alone is not named.
            continue
        if pod is not None:
            namespace, owner_kind, owner_name = _pod_owner(pod)
            if _is_system_namespace(namespace):  # S1
                continue
            if _heavy_list_pod_excluded(pod, owner_kind, (namespace, owner_kind, owner_name), survivors):
                continue
            obj = f"{owner_kind}/{owner_name}"
        hit = grouped.setdefault((namespace, obj), {"namespace": namespace, "object": obj, "parts": []})
        if pod is not None:
            record = (workload_records or {}).get((namespace, owner_kind, owner_name)) or {}
            for key in (RECONCILER_HIT_KEY, RELEASE_HIT_KEY):
                if record.get(key):
                    hit[key] = record[key]
        hit["parts"].append(
            HEAVY_LIST_EXCERPT_TEMPLATE.format(
                resource=resource,
                count=count,
                window=HEAVY_LIST_WINDOW_MINUTES,
                ip=address,
                agent=agent[:HEAVY_LIST_AGENT_MAX_CHARS],
            )
        )
    hits = []
    for hit in grouped.values():
        parts = hit.pop("parts")
        kept, used = parts[:1], len(parts[0])
        for part in parts[1:]:
            used += len(HEAVY_LIST_EXCERPT_JOIN) + len(part)
            if used > HEAVY_LIST_EXCERPT_BUDGET_CHARS:
                break
            kept.append(part)
        if len(kept) < len(parts):
            kept.append(HEAVY_LIST_MORE_PARTS.format(count=len(parts) - len(kept)))
        excerpt = HEAVY_LIST_EXCERPT_JOIN.join(kept)
        if truncated:
            excerpt += HEAVY_LIST_TRUNCATED_NOTE.format(limit=HEAVY_LIST_LOG_LIMIT)
        hits.append({**hit, "excerpt": excerpt})
    return hits


def _read_heavy_list_log(cluster: dict, *, run: RunFn) -> tuple[list, str, str | None, bool]:
    """(entries, command, error or None, truncated) for the window's LIST lines.
    The filter names the cluster, so it takes its own time bound when that name
    holds the word that takes the read's bound off (`with_time_bound`)."""
    window = datetime.timedelta(minutes=HEAVY_LIST_WINDOW_MINUTES)
    filter_text = with_time_bound(
        HEAVY_LIST_LOG_FILTER_TEMPLATE.format(cluster=cluster["name"], location=cluster["location"]), window
    )
    argv = [
        "gcloud", "logging", "read", filter_text,
        "--project", cluster["project"],
        "--freshness", HEAVY_LIST_FRESHNESS_ARG,
        "--limit", str(HEAVY_LIST_LOG_LIMIT),
        "--format", "json",
    ]
    cmd = shlex.join(argv)
    stdout: str | None = None
    lr = _logging_reads_module()
    if lr is not None:
        try:
            stdout = lr.read_json(
                cluster["project"],
                lr.freshness_filter(filter_text, window),
                HEAVY_LIST_LOG_LIMIT,
                timeout_s=HEAVY_LIST_LOG_TIMEOUT_S,
            )
        except lr.ReadTimedOut as exc:
            return [], cmd, HEAVY_LIST_RELAY_TIMEOUT_ERROR.format(error=exc), False
    if stdout is None:
        result = run(argv, timeout=HEAVY_LIST_LOG_TIMEOUT_S)
        if result.rc != 0:
            stderr = result.stderr.strip()[:ERROR_EXCERPT_CHARS] or NO_STDERR_TEXT
            return [], cmd, HEAVY_LIST_READ_EXIT_ERROR.format(rc=result.rc, stderr=stderr), False
        stdout = result.stdout
    try:
        parsed = json.loads(stdout) if stdout.strip() else []
    except ValueError:
        return [], cmd, HEAVY_LIST_READ_NOT_JSON_ERROR, False
    if not isinstance(parsed, list):
        return [], cmd, HEAVY_LIST_READ_NOT_A_LIST_ERROR, False
    return parsed, cmd, None, len(parsed) >= HEAVY_LIST_LOG_LIMIT


def _heavy_list_unevaluated(context: dict, commands: dict, reason: str) -> None:
    """Record §3.36 as not evaluated with `reason` and drop its command, so the
    cluster reads as partial and no earlier finding of the check is resolved."""
    context.setdefault(CONTEXT_UNEVALUATED_KEY, {})[HEAVY_LIST_CALLER_SLUG] = reason
    commands.pop(HEAVY_LIST_CALLER_SLUG, None)


def _collect_heavy_list_callers(
    cluster: dict, kubeconfig: Path, context: dict, commands: dict, *, run: RunFn, workloads: list[dict]
) -> None:
    """§3.36 step two: count the window's cluster-wide lists by caller, look up
    the pod behind each pod address at or above the threshold, and put the hits
    on the context. A listing with no readable pod range, a failed log read,
    a pod read that fails or does not fit one page, and a cut-off log read that
    names no caller each leave the check not evaluated; the pod reads stop at
    the first that fails."""
    pod_cidrs = heavy_list_pod_cidrs(cluster)
    if not pod_cidrs:
        _heavy_list_unevaluated(context, commands, HEAVY_LIST_NO_POD_RANGE_REASON.format(prefix=UNDETERMINED_PREFIX))
        return
    entries, log_cmd, log_err, truncated = _read_heavy_list_log(cluster, run=run)
    if log_err is not None:
        _heavy_list_unevaluated(
            context, commands, HEAVY_LIST_READ_FAILED_REASON.format(prefix=UNDETERMINED_PREFIX, error=log_err)
        )
        return
    commands[HEAVY_LIST_CALLER_SLUG] = _record(log_cmd, Run([], 0, json.dumps(entries, sort_keys=True), "", 0.0))
    counts = count_cluster_wide_lists(entries)
    addresses = sorted(
        {
            address
            for (address, _agent, _resource), count in counts.items()
            if count >= HEAVY_LIST_MIN_COUNT and heavy_list_source_kind(address, pod_cidrs) == HEAVY_LIST_SOURCE_POD
        }
    )
    pods_by_ip: dict[str, dict] = {}
    env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
    for address in addresses:
        parsed, lookup = paged_dump(
            (PODS_KIND,),
            run=run,
            query={FIELD_SELECTOR_QUERY_KEY: HEAVY_LIST_POD_IP_SELECTOR.format(ip=address)},
            max_pages=HEAVY_LIST_POD_JOIN_MAX_PAGES,
            env=env,
            timeout=DEFAULT_TIMEOUT_S,
        )
        if parsed is None:
            error = (lookup.stderr or "").strip()[:ERROR_EXCERPT_CHARS] or NO_STDERR_TEXT
            _heavy_list_unevaluated(
                context,
                commands,
                HEAVY_LIST_POD_READ_FAILED_REASON.format(prefix=UNDETERMINED_PREFIX, address=address, error=error),
            )
            return
        items = parsed.get("items") or []
        running = [p for p in items if isinstance(p, dict) and (p.get("status") or {}).get("phase") == POD_PHASE_RUNNING]
        if running or items:
            pods_by_ip[address] = (running or items)[0]
    workload_records = {(w["ns"], w["kind"], w["name"]): w for w in workloads}
    node_addresses = node_internal_addresses(context.get(CONTEXT_NODES) or [])
    hits = heavy_list_hits(
        counts,
        pod_cidrs,
        pods_by_ip,
        truncated=truncated,
        survivors=frozenset(workload_records),
        node_addresses=node_addresses,
        workload_records=workload_records,
    )
    if truncated and not hits:
        _heavy_list_unevaluated(
            context,
            commands,
            HEAVY_LIST_TRUNCATED_CLEAN_REASON.format(prefix=UNDETERMINED_PREFIX, limit=HEAVY_LIST_LOG_LIMIT),
        )
        return
    context[HEAVY_LIST_CALLER_SLUG] = hits

# --------------------------------------------------------------------------- #
# obtainability-audit §3.31 (`boot-disk-log-throughput`): node-pool boot-disk
# sizing against measured log/disk write throughput, kubelet log-rotation
# stalls, DiskPressure conditions, containerLogMaxSize x containerLogMaxFiles
# bounds, and GKE 1.34 pd-standard page-cache regression advisory note.
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# compliance-audit: all twenty-two checks of §2.
#
# Unlike obtainability's Deployment/StatefulSet/DaemonSet templates, this
# stream's workload dump includes bare Pods (owned ones excluded — audit the
# owning controller, per the SOP's own reasoning) and reads `.spec` directly,
# resolved per kind: a Pod's `.spec` *is* the pod spec; a CronJob's is nested
# two objects deeper. `_pod_spec_of` is that resolution, done once instead of
# three times.
# --------------------------------------------------------------------------- #

COMPLIANCE_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "CronJob", "Pod")
# The subset carrying `spec.replicas`, so a zero there means "no pod". A
# DaemonSet has no such field (its count is the node count), and a bare Pod
# either exists or does not.
_SCALABLE_WORKLOAD_KINDS = ("Deployment", "StatefulSet")
COMPLIANCE_DUMP_KINDS = "deploy,sts,ds,cronjob,pod"
# The other built-in kinds compliance-audit reads, each list one paged read per
# kind (`paged_and_gate`); the two single kinds are spelled the same way so
# every read takes the same path.
RBAC_DUMP_KINDS = "clusterroles,roles,clusterrolebindings,rolebindings"
NETPOL_DUMP_KINDS = "netpol,ns"
SERVICE_DUMP_KINDS = "svc"
SERVICEACCOUNT_DUMP_KINDS = "sa"
_SYSTEM_SA_NAMESPACE_RE_PARTS = (
    "kube-system", "gmp-system", "cnrm-system", "configconnector-operator-system", "krmapihosting-system",
)


def _pod_spec_of(item: dict) -> dict:
    kind, spec = item.get("kind"), item.get("spec") or {}
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        return (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
    return (spec.get("template") or {}).get("spec") or {}


def _pod_annotations_of(item: dict) -> dict:
    """The annotations on the pod `_pod_spec_of` resolves, from the same place."""
    kind, spec = item.get("kind"), item.get("spec") or {}
    if kind == "Pod":
        meta = item.get("metadata") or {}
    elif kind == "CronJob":
        meta = (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("metadata") or {}
    else:
        meta = (spec.get("template") or {}).get("metadata") or {}
    return meta.get("annotations") or {}


# What every excerpt on a suspended CronJob gains, and why one is not enough to
# drop the finding. `spec.suspend: true` stops the controller creating Jobs, so
# nothing in the template is running now and nothing will start on a schedule --
# but the template is still what runs the moment someone unsuspends it, which is
# the shape both compliance and ai-security exist to audit, and suspension is a
# field one `kubectl patch` undoes.
#
# What it does change is the tense a reader should give the impact. The
# 2026-09-05 ai-security report told an operator that `CronJob/ai-batch-finetune`
# pulls an unpinned model and that "the bytes that arrive at the next pod restart
# are whatever the source serves then" -- about a CronJob suspended since it was
# created, whose `status.lastScheduleTime` is empty and which has never produced
# a Job. Every word of the detection was right and the sentence built on it
# described something that cannot currently happen.
#
# Stated here rather than left to the model because `adopt_collector_evidence`
# overwrites the model's excerpt with this one: prose in an SOP would not reach
# the reader, and the excerpt is what the impact gets written from.
_SUSPENDED_CRONJOB_NOTE = (
    " (CronJob is suspended: spec.suspend=true, so no Job runs on the schedule "
    "until it is resumed -- the template below is still what runs when it is)"
)


def _is_suspended_cronjob(item: dict) -> bool:
    return item.get("kind") == "CronJob" and (item.get("spec") or {}).get("suspend") is True


# The same defect in the other direction, for the kinds that cannot suspend. A
# Deployment or StatefulSet at `spec.replicas: 0` has no pod, so every present
# tense in an impact is wrong for the same reason, and it is undone by the same
# one-field patch -- audit the template, correct the tense.
#
# The instance: the 2026-09-06 08:55Z ai-security report told an operator that
# `Deployment/ai-embeddings-tei` "executes arbitrary code shipped inside the
# model repository, with this pod's ServiceAccount, network access, and mounted
# volumes". That Deployment has sat at `replicas: 0` throughout -- there is no
# pod, so there is no ServiceAccount in use and nothing is mounted. The same
# finding then told them to confirm the fix with `kubectl logs
# deploy/ai-embeddings-tei --tail=50`, which returns nothing at zero replicas.
# That is the sharper half of the cost: a wrong tense misleads, but a
# verification step that cannot produce output sends the operator looking for a
# broken cluster.
#
# Not folded into `_SUSPENDED_CRONJOB_NOTE`: the two are disjoint by kind, and
# the field a reader has to go look at differs. The note names the kind because,
# unlike suspension, this reaches two of them.
def _scaled_to_zero_note(kind: str) -> str:
    return (
        f" ({kind} is scaled to zero: spec.replicas=0, so no pod is running from "
        "this template and commands that read one return nothing until it is "
        "scaled back up -- the template below is still what runs when it is)"
    )


# Explicit `0` only. An absent `replicas` means one, not none, and a `None` from
# a partial object is unknown rather than zero -- both are the running case.
def _is_scaled_to_zero(item: dict) -> bool:
    return (
        item.get("kind") in _SCALABLE_WORKLOAD_KINDS
        and (item.get("spec") or {}).get("replicas") == 0
    )


def normalize_compliance_workloads(dump: dict) -> list[dict]:
    """Every object surviving compliance's universal suppressions, as
    `{kind, ns, name, spec}` where `spec` is the resolved **pod** spec —
    compliance's checks read `securityContext`, `hostNetwork`, `volumes`,
    never the owning object's own fields. Bare Pods are included and owned
    ones excluded (audit the controller, never the pod, whose name carries a
    random suffix) — the opposite inclusion rule from `normalize_workloads`,
    which drops Pods from its kind list entirely because obtainability reads
    templates, not live objects.
    """
    out = []
    for item in dump.get("items", []) or []:
        if item.get("kind") not in COMPLIANCE_WORKLOAD_KINDS:
            continue
        meta = item.get("metadata") or {}
        ns = meta.get("namespace", "")
        if _is_system_namespace(ns):
            continue
        labels = meta.get("labels") or {}
        if "addonmanager.kubernetes.io/mode" in labels:
            continue
        if (meta.get("annotations") or {}).get("components.gke.io/component-name"):
            continue
        if item.get("kind") == "Pod" and meta.get("ownerReferences"):
            continue
        out.append({
            "kind": item["kind"], "ns": ns, "name": meta.get("name", ""),
            "spec": _pod_spec_of(item), "pod_annotations": _pod_annotations_of(item),
            "suspended": _is_suspended_cronjob(item),
            "scaled_to_zero": _is_scaled_to_zero(item),
            "reconciler": reconciler_of(meta),
            "release": release_of(meta),
        })
    return out


def check_privileged_container(workload: dict, context: dict) -> dict | None:
    bad = [
        c.get("name", "")
        for c in (workload["spec"].get("containers") or []) + (workload["spec"].get("initContainers") or [])
        if (c.get("securityContext") or {}).get("privileged") is True
        or "SYS_ADMIN" in ((c.get("securityContext") or {}).get("capabilities") or {}).get("add", [])
    ]
    if not bad:
        return None
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": f"privileged/SYS_ADMIN: {', '.join(bad)}"}


# §2.2's flag-when is an **or** over three independent namespaces, so one
# sentence covering all three is false on most of what the check catches: a
# hostNetwork-only pod crosses no process boundary, and a hostPID/hostIPC-only
# pod is still fully inside NetworkPolicy. Each flag contributes its own clause
# and only the ones actually set are published.
_IMPACT_HOST_PID = (
    "hostPID puts every other pod's process table in this workload's /proc, so "
    "the command lines and argv-borne configuration of every tenant on the node "
    "are readable from here; where the container runs as root, which is the "
    "default, /proc/<pid>/root also reaches into those containers' filesystems."
)
_IMPACT_HOST_IPC = (
    "hostIPC shares the node's System V IPC and POSIX shared-memory segments, "
    "so this workload can read and write memory that other tenants' processes "
    "expect to be private to their own pod."
)
# Not "bypasses enforcement", which reads as a policy that is merely weaker.
# Neither GKE Dataplane V2 nor Calico enforces NetworkPolicy on a host-networked
# pod at all -- upstream leaves the behaviour undefined, and Calico's
# `IsValidCalicoWorkloadEndpoint` rejects such pods outright, which is why they
# vanish as rule peers as well as targets (projectcalico#1987, closed
# not_planned).
_IMPACT_HOST_NETWORK = (
    "hostNetwork takes this pod out of NetworkPolicy rather than loosening it: "
    "neither GKE Dataplane V2 nor Calico enforces policy on a host-networked "
    "pod, and it disappears as a rule peer as well, so a podSelector elsewhere "
    "written to admit it never matches. From another node its traffic arrives "
    "as the node IP, which only an ipBlock over the node CIDR can describe; "
    "from the same node it is allowed unconditionally, with no ipBlock "
    "recourse. It also reaches every node-local listener bound to 127.0.0.1, "
    "including ones whose owners took loopback for an isolation boundary."
)


def _workload_pool(context: dict) -> str:
    describe = context.get("cluster_describe") or {}
    return ((describe.get("workloadIdentityConfig") or {}).get("workloadPool") or "").strip()


def check_host_namespace(workload: dict, context: dict) -> dict | None:
    spec = workload["spec"]
    host_pid, host_ipc, host_net = bool(spec.get("hostPID")), bool(spec.get("hostIPC")), bool(spec.get("hostNetwork"))
    if not (host_pid or host_ipc or host_net):
        return None
    severity = "critical" if (host_pid or host_ipc) else "major"
    has_host_port = any(p.get("hostPort") for c in spec.get("containers") or [] for p in c.get("ports") or [])
    if severity == "major" and workload["kind"] == "DaemonSet" and has_host_port:
        # §2.2's ingress/gateway data-plane downgrade: hostNetwork is the
        # only flag set and a hostPort is declared -- record it rather than
        # suppressing silently.
        severity = "minor"
    clauses = [
        clause
        for flag, clause in (
            (host_pid, _IMPACT_HOST_PID),
            (host_ipc, _IMPACT_HOST_IPC),
            (host_net, _IMPACT_HOST_NETWORK),
            (host_net and _workload_pool(context), _IMPACT_HOST_NETWORK_WORKLOAD_IDENTITY),
        )
        if flag
    ]
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": f"hostNetwork={host_net} hostPID={host_pid} hostIPC={host_ipc}",
        "severity": severity,
        "impact": " ".join(clauses),
    }


_SENSITIVE_HOSTPATHS = ("/", "/etc", "/proc", "/var/run/docker.sock", "/run/containerd/containerd.sock")
# §2.3's log-shipper pattern, `minor` when every mount of it is read-only.
_LOG_SHIPPER_HOSTPATHS = ("/var/log", "/var/lib/docker/containers")


def check_hostpath_mount(workload: dict, context: dict) -> dict | None:
    host_volumes = {
        v["name"]: v["hostPath"]["path"]
        for v in workload["spec"].get("volumes") or []
        if v.get("hostPath", {}).get("path")
    }
    if not host_volumes:
        return None
    mounted = []
    for container in (workload["spec"].get("containers") or []) + (workload["spec"].get("initContainers") or []):
        for vm in container.get("volumeMounts") or []:
            if vm.get("name") in host_volumes:
                mounted.append((host_volumes[vm["name"]], bool(vm.get("readOnly"))))
    if not mounted:
        return None

    def sensitive(path: str) -> bool:
        return path in _SENSITIVE_HOSTPATHS or path.startswith("/var/lib/kubelet")

    critical = any(sensitive(p) or not ro for p, ro in mounted)
    log_shipper = all(ro and p.startswith(_LOG_SHIPPER_HOSTPATHS) for p, ro in mounted)
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": "; ".join(f"{p} readOnly={ro}" for p, ro in mounted),
        "severity": "critical" if critical else "minor" if log_shipper else "major",
    }


_SYSTEM_PRINCIPAL_RE = re.compile(r"^system:")
# Kubernetes' own groups: dotless (`apps`, `batch`, `policy`) or under
# `k8s.io` (`rbac.authorization.k8s.io`). `x-k8s.io` is the SIG-project
# namespace for CRDs and stays a vendor group.
_BUILTIN_API_GROUP_SUFFIX = ".k8s.io"


def _is_builtin_api_group(group: str) -> bool:
    """A `*`/`*` over one of these is not an operator owning its own CRDs:
    over `rbac.authorization.k8s.io` it can grant itself cluster-admin."""
    return "." not in group or group.endswith(_BUILTIN_API_GROUP_SUFFIX)
_MANAGED_IDENTITY_RE = re.compile(r"^gke-|^service-\d+@|\.gserviceaccount\.com$")
_ORG_EMAIL_GROUP_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _is_non_system_subject(subject: dict) -> tuple[bool, bool]:
    """Returns (flagged, is_org_email_group) for one binding subject."""
    kind, name, ns = subject.get("kind"), subject.get("name", ""), subject.get("namespace", "")
    if kind == "ServiceAccount":
        return ns not in _SYSTEM_SA_NAMESPACE_RE_PARTS and not ns.startswith("gke-") and not ns.startswith("config-management-"), False
    if kind in ("User", "Group"):
        if _SYSTEM_PRINCIPAL_RE.match(name) or _MANAGED_IDENTITY_RE.search(name):
            return False, False
        is_org_group = kind == "Group" and bool(_ORG_EMAIL_GROUP_RE.match(name))
        return True, is_org_group
    return False, False


def check_cluster_admin_binding(context: dict) -> list[dict]:
    hits = []
    for crb in context.get("clusterrolebindings") or []:
        role_ref = crb.get("roleRef") or {}
        if role_ref.get("name") != "cluster-admin":
            continue
        crb_meta = crb.get("metadata") or {}
        name = crb_meta.get("name", "")
        # One candidate per binding, naming every flagged subject: the finding
        # id is (check, cluster, namespace, object), so a hit per subject
        # would hand `finish` two candidates with one identity -- a document
        # carrying both is refused, and one carrying either loses the other
        # subject from the excerpt. The worst subject sets the severity: an
        # org group beside a ServiceAccount does not make the SA's grant minor.
        targets, all_org_groups = [], True
        for subject in crb.get("subjects") or []:
            flagged, is_org_group = _is_non_system_subject(subject)
            if not flagged:
                continue
            targets.append(f"{subject.get('kind')}/{subject.get('namespace', '-')}/{subject.get('name')}")
            all_org_groups = all_org_groups and is_org_group
        if not targets:
            continue
        hits.append(
            {
                "namespace": "",
                "object": f"ClusterRoleBinding/{name}",
                "excerpt": f"{name} -> {', '.join(targets)}",
                "severity": "minor" if all_org_groups else "critical",
                "reconciler": reconciler_of(crb_meta),
                "release": release_of(crb_meta),
            }
        )
    return hits


_WILDCARD_BOOTSTRAP_LABEL = "kubernetes.io/bootstrapping"

# Verbs that make a wildcard *scope* an escalation rather than a broad read.
# Used only by the second stage-1 branch below, the one that fires without a
# `*` in `verbs`; a rule that already carries the verb wildcard is caught
# whatever it lists.
#
# Deliberately excludes get/list/watch. A ClusterRole of `apiGroups: ["*"],
# resources: ["*"], verbs: ["get","list","watch"]` is the ordinary
# cluster-monitoring shape -- Prometheus, a backup agent, the `view` role's
# cousins -- and reporting every one of those as critical is the
# false-positive flood this audit already learned to avoid once. Reading every
# Secret in the fleet is a real concern and it is not this check's; it needs a
# rule that can tell a scraper from an escalation, which this one cannot.
_ESCALATING_VERBS = frozenset(
    {"create", "update", "patch", "delete", "deletecollection", "impersonate", "escalate", "bind"}
)

# The three verbs RBAC escalation prevention keys on. A subject holding one of
# them reaches the ceiling directly; every other enumerated verb reaches it the
# long way, and §2.5 forbids describing the two the same way.
_RBAC_DIRECT_VERBS = ("bind", "escalate", "impersonate")
_IMPACT_RBAC_ANY_VERB = (
    "Subject can perform any verb on any resource in this scope, including "
    "reading Secrets and creating privileged pods -- an unbounded escalation path."
)
# §2.5 branch 3, one clause per verb family actually present and no others.
# Ordered by what an owner acts on first, not alphabetically.
_RBAC_VERB_CLAUSES = (
    (("get", "list"), "read every Secret in every namespace"),
    (("create",), "create privileged pods directly"),
    (
        ("patch", "update"),
        "rewrite an existing privileged workload into one it controls and take the node that runs it",
    ),
    (("delete", "deletecollection"), "destroy any object in the cluster"),
)
# §2.5 says `delete` *alone* is "data loss and denial of service rather than
# credential theft". Alone is load-bearing: appended to a list that also grants
# `get`, it would deny the credential theft the sentence just described.
_RBAC_DELETE_ONLY_TAIL = " That is data loss and denial of service rather than credential theft."
_IMPACT_RBAC_INDIRECT_TAIL = (
    " RBAC escalation prevention refuses a subject holding none of `bind`, "
    "`escalate` or `impersonate` a binding granting more than it already has, "
    "so the route to cluster-admin here is real but indirect."
)


def _wildcard_rbac_impact(verbs: set[str]) -> str:
    """§2.5's Impact, chosen by the verbs the matched rules actually grant.

    The model was asked to do this from the excerpt and did it for one finding
    out of two: `ClusterRole/argocd-server` holds `delete`, `get`, `patch` on
    every resource in every group and published the wildcard sentence, which
    collapses exactly the direct/indirect distinction the branch exists to
    keep. The verbs are already parsed here, so the branch is arithmetic rather
    than a reading comprehension task.
    """
    if "*" in verbs:
        return _IMPACT_RBAC_ANY_VERB
    direct = [v for v in _RBAC_DIRECT_VERBS if v in verbs]
    if direct:
        # Same ceiling as the wildcard, so the sentence holds -- but say which
        # verb reaches it: that one verb is the whole finding, and an owner
        # trimming the list needs to know it cannot stay.
        return f"{_IMPACT_RBAC_ANY_VERB} `{direct[0]}` is the verb that reaches it."
    clauses = [text for family, text in _RBAC_VERB_CLAUSES if verbs.intersection(family)]
    if not clauses:
        # A verb list matching none of the shapes above. No hit reaches here
        # today -- stage 1 admits a rule only for a `*` verb or a member of
        # `_ESCALATING_VERBS`, and every one of those is a direct verb or a
        # clause family. It stays because the two lists are edited separately:
        # widening `_ESCALATING_VERBS` alone must not silently promote a new
        # verb to the wildcard sentence. §2.5 picks this direction on purpose --
        # understating an escalation costs a reader one follow-up, overstating
        # one costs the audit its standing.
        return (
            "The rule's scope is every resource in every API group. Read the verbs in the "
            "excerpt for what that grants; it is not a grant of every verb."
            + _IMPACT_RBAC_INDIRECT_TAIL
        )
    if len(clauses) > 1:
        listed = f"{', '.join(clauses[:-1])}, and {clauses[-1]}"
        tail = ""
    else:
        listed = clauses[0]
        tail = _RBAC_DELETE_ONLY_TAIL if verbs & set(_RBAC_VERB_CLAUSES[-1][0]) else ""
    return (
        f"The verbs are enumerated rather than wildcarded, so this is not a grant of every "
        f"verb. With what it does grant, the subject can {listed}."
        + tail
        + _IMPACT_RBAC_INDIRECT_TAIL
    )


def _binding_principal(subject: dict) -> str:
    """How a subject is spelled to `kubectl auth can-i --as`.

    The remediation §2.5 mandates is `kubectl auth can-i --list --as=<subject>`,
    and until this was carried on the hit the model had to invent the subject:
    `ClusterRole/argocd-server`'s finding told the operator to enumerate
    `argocd-application-controller` instead -- the *other* finding's subject,
    holding `verbs: ["*"]` on `["*"]`, a strict superset. Diffing a proposed
    replacement against a superset passes whatever the replacement says.
    """
    kind, name = subject.get("kind"), str(subject.get("name") or "")
    if kind == "ServiceAccount":
        return f"system:serviceaccount:{subject.get('namespace', '')}:{name}"
    return name


def _role_ref_key(ref: dict, namespace: str, name: str | None = None) -> tuple:
    """(kind, name, namespace) for a Role, (kind, name, "") for a ClusterRole.

    A RoleBinding's `roleRef` to a Role names one in the binding's own
    namespace; keyed on name alone, team-b's binding of its own `manager`
    Role would mark team-a's unbound `manager` as bound.
    """
    kind = ref.get("kind")
    return (kind, ref.get("name") if name is None else name, namespace if kind == "Role" else "")


def check_wildcard_rbac(context: dict) -> list[dict]:
    """The universal suppressions in §2 of the SOP say "every check in
    this section", and this is the check that never applied them: it has two
    suppressions of its own -- the `rbac-defaults` label and the `system:` name
    prefix -- and neither covers a GKE add-on.

    `kubelet-api-admin` is the one that costs. GKE ships it on every cluster
    with `verbs: ["*"]` over five `nodes/*` subresources in the core group,
    bound to `User/kube-apiserver` so the API server can reach kubelets for
    `kubectl logs` and `kubectl exec`. The subject test reads that user as
    non-system because the name carries no `system:` prefix, so the role
    counted as bound, and every cluster in the fleet reported one `critical`.
    Four of the eight stored compliance runs rendered it and four dropped it,
    which is worse than either -- the ledger is keyed on (check, cluster,
    namespace, object), so the same object churned as new and resolved run to
    run. The run that rendered it per cluster made it 16 of 34 findings. It is
    also unfixable: the label is `Reconcile`, so the add-on manager reverts an
    edit, and a server-side dry-run patch is refused outright.

    The label test is the same S2 rung the workload checks use, and the SOP
    names this exact failure -- "flagging these is the fastest way to get this
    audit switched off".
    """
    # Keyed the same as before, but keeping the subjects rather than throwing
    # them away: the remediation names a principal, and the only place that
    # principal exists is the binding.
    bound_non_system: dict[tuple, list[str]] = {}
    for kind_key in ("clusterrolebindings", "rolebindings"):
        for binding in context.get(kind_key) or []:
            role_ref = binding.get("roleRef") or {}
            for subject in binding.get("subjects") or []:
                flagged, _ = _is_non_system_subject(subject)
                if flagged:
                    key = _role_ref_key(role_ref, (binding.get("metadata") or {}).get("namespace", ""))
                    principal = _binding_principal(subject)
                    if principal not in bound_non_system.setdefault(key, []):
                        bound_non_system[key].append(principal)

    hits = []
    for role in (context.get("roles") or []):
        meta = role.get("metadata") or {}
        if (meta.get("labels") or {}).get(_WILDCARD_BOOTSTRAP_LABEL) == "rbac-defaults":
            continue
        if meta.get("name", "").startswith("system:"):
            continue
        if "addonmanager.kubernetes.io/mode" in (meta.get("labels") or {}):  # S2
            continue
        wildcard_rules = [
            rule
            for rule in role.get("rules") or []
            if (
                "*" in (rule.get("verbs") or [])
                and (
                    (rule.get("apiGroups") or []) == [""]
                    or "*" in (rule.get("resources") or [])
                    or "*" in (rule.get("apiGroups") or [])
                )
            )
            # Second branch: the scope is every resource in every apiGroup and
            # the verbs are written out instead of wildcarded. Requiring a `*`
            # in `verbs` missed those, and the miss is not academic -- on the
            # reference fleet `ClusterRole/argocd-server` holds
            # `apiGroups: ["*"], resources: ["*"], verbs: ["delete","get",
            # "patch"]`, bound to `ServiceAccount/argocd/argocd-server`, and
            # graded clean. `get` on every resource in every group is every
            # Secret in every namespace; `patch` on every resource is enough to
            # rewrite a Deployment into a privileged pod. Enumerating three
            # verbs rather than typing `*` is a spelling, not a boundary.
            or (
                (rule.get("apiGroups") or []) == ["*"]
                and "*" in (rule.get("resources") or [])
                and _ESCALATING_VERBS & {str(v).lower() for v in (rule.get("verbs") or [])}
            )
        ]
        # Vendor-apiGroup exception: a wildcard confined to one non-core
        # apiGroup that is not "*" itself is the operator-owns-its-own-CRDs
        # pattern, not an escalation. A wildcard over the core group ("")
        # is never suppressed, which the list-equality check above already
        # requires explicitly rather than falling out of the "*" membership
        # test (an apiGroups list of [""] contains no "*" at all).
        wildcard_rules = [
            r
            for r in wildcard_rules
            if (r.get("apiGroups") or []) == [""]
            or "*" in (r.get("apiGroups") or [])
            or len(set(r.get("apiGroups") or [])) != 1
            or _is_builtin_api_group((r.get("apiGroups") or [""])[0])
        ]
        if not wildcard_rules:
            continue
        key = _role_ref_key(role, meta.get("namespace", ""), name=meta.get("name"))
        if key not in bound_non_system:
            continue
        ns = meta.get("namespace", "")
        verbs = {
            str(v).lower() for rule in wildcard_rules for v in (rule.get("verbs") or [])
        }
        # The subjects go in the excerpt rather than the recommendation because
        # `adopt_collector_evidence` restores the excerpt over whatever the run
        # published: a principal written anywhere else is a principal the model
        # is free to replace with a plausible-looking wrong one.
        principals = ", ".join(bound_non_system[key])
        hits.append(
            {
                "namespace": ns,
                "object": f"{role['kind']}/{meta.get('name')}",
                "excerpt": f"{json.dumps(wildcard_rules)}; bound to {principals}",
                "severity": "critical" if role.get("kind") == "ClusterRole" else "major",
                "impact": _wildcard_rbac_impact(verbs),
                # The role's, not the binding's. Both appear in this check --
                # the principals in the excerpt come from `bound_non_system` --
                # but the remediation narrows the rule, so the reader needs
                # whatever holds the role.
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return hits


# The two subjects that name a caller which presented no credential at all.
# `system:anonymous` is the user the API server assigns such a request;
# `system:unauthenticated` is the group it puts that user in. They are
# interchangeable in a binding, so a check reading one and not the other
# reports half of the shape.
_ANONYMOUS_SUBJECTS = frozenset({"system:anonymous", "system:unauthenticated"})

# Every principal that did present a credential. On GKE that is every Google
# account with `container.clusters.get` on the project, which is a set nobody
# enumerated and one that grows with the project's IAM rather than with any
# decision about this cluster.
_AUTHENTICATED_SUBJECT = "system:authenticated"

_IMPACT_ANONYMOUS_RBAC_ANONYMOUS = (
    "This binding grants a caller that presented no credential at all. Every "
    "other control in the cluster -- Workload Identity, ServiceAccount tokens, "
    "authorized networks, the whole of RBAC -- is written on the assumption "
    "that reaching the API server means holding an identity, and this binding "
    "removes that assumption for the resources it names. If the control plane "
    "has a public endpoint, the caller is the internet."
)

_IMPACT_ANONYMOUS_RBAC_AUTHENTICATED = (
    "This binding grants write access to `system:authenticated`, which is not "
    "a team -- it is every principal the API server accepts a credential from. "
    "On GKE that is every Google account holding `container.clusters.get` on "
    "the project, so the set of people who can write to this cluster is "
    "whatever the project's IAM happens to say today, and it widens every time "
    "someone is added to the project for an unrelated reason."
)


def _rules_of_role_ref(context: dict, role_ref: dict, namespace: str) -> list[dict] | None:
    """The rules of the Role or ClusterRole a binding names, or `None` if absent.

    `None` and `[]` are different answers and the caller has to tell them
    apart: an empty rule list is a role that grants nothing, while a missing
    role is a binding pointing at an object that does not exist, which grants
    nothing today and everything the role is written to grant on the day
    someone creates it.
    """
    kind, name = role_ref.get("kind"), role_ref.get("name")
    for role in context.get("roles") or []:
        meta = role.get("metadata") or {}
        if role.get("kind") != kind or meta.get("name") != name:
            continue
        # A ClusterRole is cluster-scoped, so the binding's namespace does not
        # narrow which one it means; a Role only resolves inside its own.
        if kind == "Role" and meta.get("namespace", "") != namespace:
            continue
        return role.get("rules") or []
    return None


def _rules_write(rules: list[dict]) -> list[str]:
    """The escalating verbs these rules carry, sorted, or `[]` for read-only."""
    return sorted({verb for rule in rules for verb in (rule.get("verbs") or []) if verb in _ESCALATING_VERBS or verb == "*"})


def check_anonymous_rbac_binding(context: dict) -> list[dict]:
    """§2.16 -- a binding whose subject is everyone rather than someone.

    §2.4 and §2.5 both run every subject through `_is_non_system_subject`,
    which returns `False` for any `User` or `Group` whose name starts
    `system:`. That exclusion is load-bearing and correct for what it was
    written for: GKE ships dozens of `system:`-prefixed bootstrap bindings on
    every cluster, and reporting them was the flood §1 exists to avoid. What
    it also swallows is the three `system:` subjects that are not a component
    identity but a wildcard over callers -- `system:anonymous`,
    `system:unauthenticated`, and `system:authenticated`. So the single worst
    RBAC mistake anyone makes is the one shape those two checks are
    structurally unable to report, and it stays invisible however severe the
    role behind it is: a ClusterRoleBinding of `cluster-admin` to
    `system:anonymous` produces nothing from either.

    It is a mistake people make on purpose. `kubectl create clusterrolebinding
    <x> --clusterrole=cluster-admin --user=system:anonymous` is the accepted
    answer to a dozen "my dashboard says forbidden" questions, and
    `--group=system:authenticated` is how a team gets `edit` without anyone
    writing down who is on it.

    The two arms are graded differently because they fail differently. For an
    anonymous subject any role at all is the finding, resolved or not: `view`
    bound to `system:anonymous` hands every ConfigMap and every pod spec in
    the cluster to whoever can reach the endpoint. For
    `system:authenticated` the role decides, and a read-only one is not
    reported at all -- `view` bound to that group is how a great many
    organisations make a cluster browsable, `_sa_groups_granted` already
    treats it as a legitimate posture rather than a defect, and a check that
    called it critical here would be arguing with the same file.

    The baseline exclusions differ by arm, because Kubernetes binds different
    roles to each. `_BASELINE_AUTHENTICATED_ROLES` is the four it binds to
    `system:authenticated` (or to the ServiceAccount groups) on every cluster;
    `_BASELINE_ANONYMOUS_ROLES` is the one it binds to
    `system:unauthenticated`. `system:discovery` and `system:basic-user` lost
    that subject in Kubernetes 1.14, so binding either to an anonymous subject
    is how anonymous discovery is re-enabled -- a choice someone made, and one
    this check reports.

    One candidate per binding, naming every universal subject it matched: the
    finding id is (check, cluster, namespace, object), and a hit per subject
    would hand `finish` two candidates with one identity. An anonymous subject
    sets the impact whenever one is present, since it is the wider grant.

    `system:serviceaccounts` is deliberately absent. It is universal in the
    same way, but it names workloads rather than people, the remediation is a
    different one, and §2.14 already reasons about it where it matters.
    """
    hits = []
    for binding in (context.get("clusterrolebindings") or []) + (context.get("rolebindings") or []):
        role_ref = binding.get("roleRef") or {}
        role_name = role_ref.get("name")
        meta = binding.get("metadata") or {}
        namespace = meta.get("namespace", "")
        kind = binding.get("kind") or ""
        ref = f"{role_ref.get('kind', '')}/{role_ref.get('name', '')}"
        anonymous, authenticated = [], []
        for subject in binding.get("subjects") or []:
            if subject.get("kind") not in ("User", "Group"):
                continue
            name = subject.get("name") or ""
            if name in _ANONYMOUS_SUBJECTS and role_name not in _BASELINE_ANONYMOUS_ROLES:
                anonymous.append(f"{subject.get('kind')}/{name}")
            elif name == _AUTHENTICATED_SUBJECT and role_name not in _BASELINE_AUTHENTICATED_ROLES:
                authenticated.append(f"Group/{name}")
        writes: list[str] = []
        if authenticated:
            rules = _rules_of_role_ref(context, role_ref, namespace)
            # A role absent from the dump grants nothing and has no verb list
            # to build the sentence from, and a read-only one is a legitimate
            # posture (§2.16); either way the authenticated subject drops out.
            writes = _rules_write(rules) if rules is not None else []
            if not writes:
                authenticated = []
        if not anonymous and not authenticated:
            continue
        excerpt = f"{kind}/{meta.get('name', '')} -> {ref} for {', '.join(anonymous + authenticated)}"
        if authenticated:
            excerpt += f"; {ref} grants {', '.join(writes)}"
        hits.append(
            {
                "namespace": namespace,
                "object": f"{kind}/{meta.get('name', '')}",
                "excerpt": excerpt,
                "impact": _IMPACT_ANONYMOUS_RBAC_ANONYMOUS if anonymous else _IMPACT_ANONYMOUS_RBAC_AUTHENTICATED,
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return hits


# Cilium writes the pod's namespace into the endpoint's label set under this
# key, and Dataplane V2's ClusterNetworkPolicy selects on it. `k8s:` is the
# source prefix Cilium adds to labels it learned from Kubernetes; a policy may
# be written with or without it.
_CILIUM_NAMESPACE_LABELS = ("k8s:io.kubernetes.pod.namespace", "io.kubernetes.pod.namespace")


def _ccnp_coverage(policies: list[dict]) -> tuple[bool, set[str]]:
    """Which namespaces the cluster-wide policies actually put behind ingress
    enforcement: `(covers_every_namespace, the_named_ones)`.

    This used to be `bool(policies)` — one ClusterNetworkPolicy anywhere in the
    cluster suppressed §2.6 in every namespace. GKE installs Dataplane V2
    policies of its own, and a single one selecting one workload's labels was
    enough to make the whole cluster report no default-allow namespaces, which
    is the same silence a cluster with real coverage produces.

    Two independent questions, and a policy has to answer both to suppress a
    namespace. *Which endpoints* — an empty `endpointSelector` matches every
    endpoint in the cluster, and a selector naming the namespace label covers
    that namespace; any other selector picks out particular pods and leaves the
    namespace's posture unchanged. *Enforcing what* — Cilium isolates ingress
    only for a policy that carries an `ingress` section, so an egress-only
    cluster policy suppresses nothing here: §2.6 is about who can reach these
    pods.
    """
    covers_all = False
    covered: set[str] = set()
    for policy in policies:
        spec = policy.get("spec") or {}
        specs = [spec] + [s for s in (policy.get("specs") or []) if isinstance(s, dict)]
        for one in specs:
            if not one.get("ingress") and not one.get("ingressDeny"):
                continue
            selector = one.get("endpointSelector")
            if not selector:
                covers_all = True
                continue
            labels = (selector.get("matchLabels") or {}) if isinstance(selector, dict) else {}
            for key in _CILIUM_NAMESPACE_LABELS:
                if labels.get(key):
                    covered.add(labels[key])
    return covers_all, covered


# §2.6's partial-coverage arm. The table's sentence -- "every pod in this
# namespace accepts traffic from every pod in the cluster" -- is true of the
# other two arms and flatly false of this one, where the policies that exist
# are working and cover everything except the pods named in the excerpt. The
# SOP forbids that sentence here by name, and the run published it anyway over
# `kubeagents-system`, whose four policies police five of six pods; the title
# took the right branch while the Impact told the operator their policies do
# nothing. Written on the hit so `adopt_arm_impact` can hold it.
_IMPACT_NETPOL_PARTIAL = (
    "The named workloads accept traffic from every pod in the cluster, while "
    "the rest of the namespace is policed -- so the gap is invisible in a "
    "policy review that only asks whether this namespace has NetworkPolicies."
)


def check_netpol_missing(context: dict) -> list[dict]:
    """§2.6's exposure test is `kubectl get pods -n <ns> | wc -l`, so it reads
    `pod_namespaces` — every namespace holding a live Pod — and not the audited
    workload set.

    Those are different sets, and the difference swallowed the check.
    `normalize_compliance_workloads` drops any Pod carrying `ownerReferences`,
    because compliance audits the controller and never the pod, whose name
    carries a random suffix. Every pod a Deployment, StatefulSet, DaemonSet or
    Job creates carries one — so counting Pods in that set returned zero for
    the ordinary namespace, which then read as "zero workloads, no exposure,
    pure churn" and was skipped. The namespace the check exists to find, one
    running a Deployment with no NetworkPolicy, was the exact case it could not
    report: on this 16-cluster fleet `cert-manager` had three pods and no
    policy across every run, and the stream flagged nothing.
    """
    hits = []
    netpols_by_ns: dict[str, list[dict]] = {}
    for netpol in context.get("networkpolicies") or []:
        ns = (netpol.get("metadata") or {}).get("namespace", "")
        netpols_by_ns.setdefault(ns, []).append(netpol)
    pod_namespaces = context["pod_namespaces"]
    # §2.6's Do-NOT-flag case: a namespace already covered by a Dataplane V2
    # ClusterNetworkPolicy is not a default-allow posture just because it has
    # no *namespaced* NetworkPolicy of its own.
    ccnp_all, ccnp_covered = _ccnp_coverage(context.get("cluster_network_policies") or [])

    for ns_item in context.get("namespaces") or []:
        ns = (ns_item.get("metadata") or {}).get("name", "")
        if _is_system_namespace(ns):
            continue
        policies = netpols_by_ns.get(ns, [])
        if not policies:
            if ns not in pod_namespaces:
                continue  # no pods, no exposure, pure churn
            if ccnp_all or ns in ccnp_covered:
                continue
            # Namespace-scoped, because `adopt_collector_evidence` puts this
            # string under a cluster-wide `kubectl get netpol -A` command. Bare
            # "zero NetworkPolicies" then reads as a claim about the cluster,
            # and on kube-agents-host -- which has eleven, none of them in
            # cert-manager -- the one false line on an otherwise accurate
            # finding is what gets the audit switched off.
            # A plain count, with no verdict attached to it. The tally includes
            # policies in system namespaces and allow-all ones, so "and this
            # namespace is the gap" would be reading more into the number than
            # it carries; the reader needs to know the cluster is not
            # uniformly unpoliced, which the count alone says.
            elsewhere = sum(len(v) for k, v in netpols_by_ns.items() if k != ns)
            excerpt = "no NetworkPolicy in this namespace"
            if elsewhere:
                excerpt += f"; {elsewhere} in other namespaces of this cluster"
            hits.append({"namespace": ns, "object": f"Namespace/{ns}", "excerpt": excerpt, "severity": "major"})
            continue
        # An empty ingress rule on a policy that enforces Ingress, and nothing
        # else. `podSelector: {}` with no `policyTypes` and no rules derives to
        # `[Ingress]` with nothing admitted -- the deny-all §2.6 remediates
        # *to* -- so reading an absent `policyTypes` as allow-all flagged the fix.
        allow_all = [
            p
            for p in policies
            if (p.get("spec") or {}).get("podSelector") == {}
            and _enforces_ingress(p)
            and any(rule == {} for rule in (p.get("spec") or {}).get("ingress") or [])
        ]
        # Any allow-all, not only an all-allow-all namespace: policies are
        # additive, so one `ingress: [{}]` over every pod admits all traffic
        # to every pod whatever the narrower policies beside it say.
        if allow_all:
            for p in allow_all:
                hits.append(
                    {
                        "namespace": ns,
                        "object": f"NetworkPolicy/{(p.get('metadata') or {}).get('name', '')}",
                        "excerpt": "allow-all (podSelector: {} with an empty ingress rule)",
                        "severity": "minor",
                    }
                )
            continue
        # A namespace holding policies is not therefore a covered namespace.
        # NetworkPolicy is additive and pod-scoped: a pod no policy selects has
        # no policy applied to it and stays reachable from anywhere, exactly as
        # if the namespace had none. The branch above answers "does this
        # namespace have a policy"; only the pod labels answer "does this pod
        # have one", and the second is the question the exposure turns on.
        # On the reference fleet that is `kubeagents-system`, whose four
        # policies name four workloads by label and leave the operator's own
        # manager pod -- 8081 and a 10250 webhook -- selected by none.
        if ccnp_all or ns in ccnp_covered:
            continue
        uncovered = _pods_no_policy_selects(context.get("pods") or [], ns, policies)
        if uncovered:
            # Namespace-scoped, not pod-scoped: a pod name carries a
            # ReplicaSet hash and a random suffix, so keying the ledger on one
            # would resolve and re-raise this finding on every rollout. The
            # workload names go in the excerpt, where churn costs nothing.
            live = sum(1 for p in context.get("pods") or [] if p.get("ns") == ns and _is_live_pod(p))
            # Only the policies that police ingress cover anything here; an
            # Egress-only policy selects pods without restricting who reaches them.
            enforcing = sum(1 for p in policies if _enforces_ingress(p))
            names = sorted({_pod_workload_ref(p, context.get("workloads") or []) for p in uncovered})
            hits.append(
                {
                    "namespace": ns,
                    "object": f"Namespace/{ns}",
                    "excerpt": (
                        f"{len(uncovered)} of {live} pods here are selected by no NetworkPolicy that "
                        f"enforces Ingress: {', '.join(names)}; {enforcing} Ingress "
                        f"{'policy' if enforcing == 1 else 'policies'} in this namespace cover the rest"
                    ),
                    "severity": "major",
                    "impact": _IMPACT_NETPOL_PARTIAL,
                }
            )
    return hits


def _is_live_pod(pod: dict) -> bool:
    """A finished Job pod is not an exposure and its name is pure churn."""
    return str(pod.get("phase") or "") not in ("Succeeded", "Failed")


# A ReplicaSet is always named `<deployment>-<pod-template-hash>` and a
# CronJob's Job `<cronjob>-<timestamp>`. Neither intermediate object is in
# `COMPLIANCE_DUMP_KINDS`, so the parent is derived by dropping that last
# segment and then confirmed against the dump rather than assumed.
_OWNER_PARENT_KIND = {"ReplicaSet": "Deployment", "Job": "CronJob"}


def _controller_refs(meta: dict) -> list[dict]:
    """Owner references, the controlling one first.

    A pod may carry several; at most one is the controller, and that is the
    object that recreates it and the object whose template a fix has to edit.
    The rest are kept behind it rather than dropped, because an owner set with
    no `controller: true` at all is legal and still names something better than
    the pod.
    """
    refs = (meta.get("ownerReferences") or [])
    return [
        {"kind": o.get("kind", ""), "name": o.get("name", "")}
        for o in sorted(refs, key=lambda o: not o.get("controller"))
    ]


def _pod_workload_ref(pod: dict, workloads: list[dict]) -> str:
    """`Kind/name` of an object the reader can actually `kubectl get`.

    Not the `app.kubernetes.io/name` label, which this used to return. A label
    value is not a name and nothing requires it to match one: on this fleet
    `Deployment/kube-agents-controller-manager` carries
    `app.kubernetes.io/name: kube-agents-operator`, and the 2026-09-05
    compliance report named `kube-agents-operator` as the uncovered workload in
    `kubeagents-system`. No object anywhere in the cluster has that name, so
    the one actionable string in the finding resolved to `NotFound`.

    Nor the pod's own name, which the label was reached for to avoid -- it
    carries a ReplicaSet hash and a random suffix, and this excerpt is
    rewritten on every rollout if it moves. `ownerReferences` gives both
    properties at once: the controller behind the pod is a real object and its
    name is stable across restarts. Where the walk cannot land on something the
    dump confirms, it degrades to the pod, which is at least a thing that
    exists.
    """
    ns = pod.get("ns", "")
    declared = {(w.get("kind"), w.get("ns"), w.get("name")) for w in workloads}
    for owner in pod.get("owners") or []:
        kind, name = owner.get("kind", ""), owner.get("name", "")
        if not kind or not name:
            continue
        parent = _OWNER_PARENT_KIND.get(kind)
        if parent and (parent, ns, name.rpartition("-")[0]) in declared:
            return f"{parent}/{name.rpartition('-')[0]}"
        return f"{kind}/{name}"
    return f"Pod/{pod.get('name') or ''}"


def _enforces_ingress(policy: dict) -> bool:
    """`policyTypes` is optional. Kubernetes derives it from which rule blocks
    are present, and an empty spec derives to `["Ingress"]` -- a deny-all. So
    absent means ingress is enforced unless the policy is egress-only.
    """
    spec = policy.get("spec") or {}
    declared = spec.get("policyTypes")
    if declared:
        return "Ingress" in declared
    return not (spec.get("egress") and "ingress" not in spec)


def _pods_no_policy_selects(pods: list[dict], ns: str, policies: list[dict]) -> list[dict]:
    ingress_policies = [p for p in policies if _enforces_ingress(p)]
    out = []
    for pod in pods:
        if pod.get("ns") != ns or not _is_live_pod(pod):
            continue
        labels = pod.get("labels") or {}
        if not any(selector_matches((p.get("spec") or {}).get("podSelector") or {}, labels) for p in ingress_policies):
            out.append(pod)
    return out


def check_default_sa_automount(context: dict) -> list[dict]:
    unsafe_sa_namespaces = set()
    for sa in context.get("serviceaccounts") or []:
        meta = sa.get("metadata") or {}
        if meta.get("name") != DEFAULT_SERVICE_ACCOUNT:
            continue
        if sa.get("automountServiceAccountToken") is not False:
            unsafe_sa_namespaces.add(meta.get("namespace", ""))

    hits = []
    for wl in context.get("workloads") or []:
        sa_name = wl["spec"].get("serviceAccountName") or wl["spec"].get("serviceAccount") or "default"
        if sa_name != "default":
            continue
        if wl["ns"] not in unsafe_sa_namespaces:
            continue
        if wl["spec"].get("automountServiceAccountToken") is False:
            continue
        hits.append(
            {
                "namespace": wl["ns"],
                "object": f"{wl['kind']}/{wl['name']}",
                "excerpt": "resolves to the default ServiceAccount with automount not disabled",
                # A cluster check that nonetheless names a workload: it walks
                # `context["workloads"]` itself rather than being called once
                # per workload, because the ServiceAccount half of the test is
                # a namespace fact. The record carries the same field the
                # workload checks read.
                "reconciler": wl.get("reconciler"),
                "release": wl.get("release"),
            }
        )
    return hits


# The four `system:` ClusterRoles Kubernetes binds to a group every principal
# is in, on every cluster, out of the box. They are what "this token grants
# nothing" means: API discovery, `/version`, `/healthz`, a self-review of one's
# own permissions, and the OIDC issuer document. §2.14 has to know them by name
# because it reads group-subject bindings to decide whether an unbound
# ServiceAccount is really unbound -- and if these four counted, no
# ServiceAccount on any cluster would ever qualify.
_UNIVERSAL_SA_GROUPS = frozenset({"system:authenticated", "system:serviceaccounts"})
_SA_NAMESPACE_GROUP_PREFIX = "system:serviceaccounts:"
# Vault Agent's injector adds its sidecar on this pod annotation, and the
# sidecar logs in to Vault's `kubernetes` auth method with the default mounted
# token. Vault reviews that token with its own identity, so the ServiceAccount
# needs no binding in the cluster and §2.14's unbound test says nothing about
# whether the token is used. The values are exactly the spellings of true the
# injector's `strconv.ParseBool` accepts; anything else gets no sidecar there,
# so it is not skipped here either.
_VAULT_AGENT_INJECT_ANNOTATION = "vault.hashicorp.com/agent-inject"
_VAULT_AGENT_INJECT_TRUE = frozenset({"1", "t", "T", "true", "True", "TRUE"})
_BASELINE_AUTHENTICATED_ROLES = frozenset({
    "system:basic-user",
    "system:discovery",
    "system:public-info-viewer",
    "system:service-account-issuer-discovery",
})
# The one role Kubernetes binds to `system:unauthenticated` out of the box.
# The other three above are bound to authenticated callers or ServiceAccounts
# only, so an anonymous binding of any of them was written by someone.
_BASELINE_ANONYMOUS_ROLES = frozenset({"system:public-info-viewer"})

_IMPACT_UNBOUND_SA_AUTOMOUNT = (
    "This workload mounts a live API-server credential into every container, "
    "and no RoleBinding or ClusterRoleBinding grants the ServiceAccount it "
    "belongs to anything. An attacker reaching the filesystem -- through a "
    "path-traversal read, an SSRF the container proxies, a leaked log of the "
    "token, or code execution -- gets an authenticated identity on the API "
    "server for free, and authenticated is the boundary most of a cluster's "
    "defences are written against. No grant in this cluster stands behind the "
    "token, so the workload loses nothing here by turning the mount off."
)


def _is_fleet_membership_reader(role_ref: dict, context: dict) -> bool:
    """Whether a binding's role is GKE's fleet membership read grant.

    True only for a ClusterRole named `membership-reader` that the dump
    carries and whose every rule reads `memberships.hub.gke.io` and nothing
    else: no other API group, resource (a subresource such as
    `memberships/status` is another resource), non-resource URL or verb.
    The rules read are the ones the dump holds, which for a role with an
    `aggregationRule` are the effective rules the controller filled in. A role
    the dump does not carry (`None` from `_rules_of_role_ref`), an empty one, a
    Role of that name, or one with any wider rule is not this grant and keeps
    counting as one.
    """
    if role_ref.get("kind") != "ClusterRole" or role_ref.get("name") != _FLEET_MEMBERSHIP_READER_ROLE:
        return False
    rules = _rules_of_role_ref(context, role_ref, "")
    if not rules:
        return False
    for rule in rules:
        if rule.get("nonResourceURLs"):
            return False
        if set(rule.get("apiGroups") or []) != {_FLEET_MEMBERSHIP_API_GROUP}:
            return False
        if set(rule.get("resources") or []) != {_FLEET_MEMBERSHIP_RESOURCE}:
            return False
        verbs = set(rule.get("verbs") or [])
        if not verbs or not verbs <= _READ_ONLY_VERBS:
            return False
    return True


def _sa_groups_granted(context: dict) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Which ServiceAccounts this cluster grants something by group.

    §2.14's whole claim is "no binding grants this ServiceAccount anything",
    and a binding whose subject is a *group* covering service accounts breaks
    it without naming any of them. Some organisations do exactly that --
    `view` bound to `system:authenticated` is a common way to make a cluster
    browsable -- and on such a cluster every finding this check could emit
    would be false.

    Returns `(universal, namespaces, fleet_reads)`: `universal` names each
    binding (`Kind/[namespace/]name`) that grants a group in
    `_UNIVERSAL_SA_GROUPS` anything, which covers every ServiceAccount, and is
    empty when none does; `namespaces` maps each `<ns>` whose
    `system:serviceaccounts:<ns>` group is granted anything to the bindings
    that grant it, which covers only the ServiceAccounts in `<ns>` -- one
    namespace's grant must not silence the check for the rest of the cluster.
    The names are what `_unbound_sa_set_aside` writes into the manifest's `notes`.
    `fleet_reads` names each ClusterRoleBinding of GKE's fleet membership read
    grant to one of the universal groups that was set aside
    (`_is_fleet_membership_reader`), so a finding can say what the check did
    not count. A RoleBinding of that role, or a binding of it to a
    per-namespace group, is not set aside: it counts like any other grant.

    The four roles in `_BASELINE_AUTHENTICATED_ROLES` are excluded because
    Kubernetes ships them bound this way on every cluster, and GKE's fleet
    membership read grant because a fleet-registered cluster carries it
    (`_is_fleet_membership_reader`): counted, it silenced the check on every
    fleet member.
    """
    universal: set[str] = set()
    namespaces: dict[str, set[str]] = {}
    fleet_reads: set[str] = set()
    for binding in (context.get("clusterrolebindings") or []) + (context.get("rolebindings") or []):
        role_ref = binding.get("roleRef") or {}
        if role_ref.get("name") in _BASELINE_AUTHENTICATED_ROLES:
            continue
        fleet_read = _is_fleet_membership_reader(role_ref, context)
        meta = binding.get("metadata") or {}
        ns_part = f"{meta['namespace']}/" if meta.get("namespace") else ""
        ref = f"{binding.get('kind')}/{ns_part}{meta.get('name')}"
        for subject in binding.get("subjects") or []:
            if subject.get("kind") != "Group":
                continue
            name = subject.get("name") or ""
            if fleet_read and binding.get("kind") == "ClusterRoleBinding" and name in _UNIVERSAL_SA_GROUPS:
                fleet_reads.add(ref)
            elif name in _UNIVERSAL_SA_GROUPS:
                universal.add(ref)
            elif name.startswith(_SA_NAMESPACE_GROUP_PREFIX):
                namespaces.setdefault(name[len(_SA_NAMESPACE_GROUP_PREFIX):], set()).add(ref)
    return sorted(universal), {ns: sorted(refs) for ns, refs in namespaces.items()}, sorted(fleet_reads)


def _name_first(refs: list[str]) -> str:
    """The first `_SET_ASIDE_NAMES_SHOWN` names, then a count of the rest."""
    shown = ", ".join(refs[:_SET_ASIDE_NAMES_SHOWN])
    more = len(refs) - _SET_ASIDE_NAMES_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


def _name_hidden(workloads: list[dict]) -> str:
    """How many workloads a set-aside hid, and the first of them."""
    noun = "workload" if len(workloads) == 1 else "workloads"
    refs = [f"{wl['kind']}/{wl['ns']}/{wl['name']}" for wl in workloads]
    return f"it hid {len(workloads)} {noun}: {_name_first(refs)}"


def _unbound_sa_set_aside(context: dict) -> tuple[str, list[str]]:
    """The manifest `notes` sentence for what §2.14 set aside on this cluster,
    and the `set_aside` keys for it: `unbound-sa-automount` for the cluster,
    `unbound-sa-automount:<ns>` for each namespace. Both empty together.

    Without it a cluster where a broad group grant silenced the check and a
    clean cluster read the same: no candidate, and a command recorded as run.

    A grant to a group covering every ServiceAccount (`_sa_groups_granted`'s
    `universal`) sets the check aside for the cluster; a
    `system:serviceaccounts:<ns>` grant, for that namespace. The sentence
    names the bindings and the workloads the check would otherwise have
    reported, and is empty when the grant hid none.

    A note, not a coverage gap: such a grant is a lasting posture, and as a
    gap it would hold every run partial and stop `finish` resolving any
    finding in the stream for as long as it stands. The check did run, so
    an open 2.14 finding on the cluster resolves: with the grant in place
    its claim that nothing grants the ServiceAccount anything no longer
    holds.
    """
    universal, granted_namespaces, _ = _sa_groups_granted(context)
    shielded = [wl for wl, _ in _unbound_sa_workloads(context, granted_namespaces={})]
    if universal:
        if not shielded:
            return "", []
        verb = "grants" if len(universal) == 1 else "grant"
        note = (
            f"§2.14 (unbound-sa-automount) was set aside: {_name_first(universal)} {verb} a role "
            "to every ServiceAccount by group, so the check's claim that nothing has granted a "
            f"ServiceAccount anything is false on this cluster; {_name_hidden(shielded)}. The "
            "note goes when the grant does, or once each of these workloads turns its token "
            "off or gets a binding of its own."
        )
        return note, [_UNBOUND_SA_SLUG]
    by_ns: dict[str, list[dict]] = {}
    for wl in shielded:
        if wl["ns"] in granted_namespaces:
            by_ns.setdefault(wl["ns"], []).append(wl)
    if not by_ns:
        return "", []
    named = "; ".join(
        f"namespace {ns} by {_name_first(granted_namespaces[ns])} ({_name_hidden(by_ns[ns])})"
        for ns in sorted(by_ns)
    )
    note = (
        "§2.14 (unbound-sa-automount) was set aside where a binding grants a role to every "
        f"ServiceAccount in the namespace by group: {named}. Those workloads were not checked."
    )
    return note, [f"{_UNBOUND_SA_SLUG}{_SET_ASIDE_SCOPE_SEPARATOR}{ns}" for ns in sorted(by_ns)]


def _unbound_sa_workloads(context: dict, granted_namespaces: dict[str, list[str]]) -> list[tuple[dict, str]]:
    """The workloads §2.14 reports, with the ServiceAccount each one names.

    A workload in a namespace in `granted_namespaces` is left out: its
    `system:serviceaccounts:<ns>` group holds a grant. Pass an empty mapping
    to see what such grants set aside. A group grant covering every
    ServiceAccount is the caller's to handle.
    """
    # A RoleBinding may leave a ServiceAccount subject's `namespace` out, and
    # the API server then reads it as the binding's own. Keyed on "" instead,
    # that grant matched no workload and the ServiceAccount it binds was
    # reported as bound to nothing.
    bound = set()
    for binding in (context.get("clusterrolebindings") or []) + (context.get("rolebindings") or []):
        binding_ns = (binding.get("metadata") or {}).get("namespace") or ""
        for subject in binding.get("subjects") or []:
            if subject.get("kind") == "ServiceAccount":
                bound.add((subject.get("namespace") or binding_ns, subject.get("name") or ""))
    # Only the SAs that exist. A `serviceAccountName` naming an absent object
    # mounts no token at all -- the pod does not start -- so it is not this
    # check's finding, and reporting it as one would send a pull request to
    # turn off a mount that is not happening.
    declared = {
        ((sa.get("metadata") or {}).get("namespace", ""), (sa.get("metadata") or {}).get("name", "")): sa
        for sa in context.get("serviceaccounts") or []
    }
    hits = []
    for wl in context.get("workloads") or []:
        sa_name = wl["spec"].get("serviceAccountName") or wl["spec"].get("serviceAccount") or "default"
        if sa_name == "default":
            continue  # §2.7's finding; never emit both on one object
        key = (wl["ns"], sa_name)
        sa = declared.get(key)
        if sa is None:
            continue
        if wl["spec"].get("automountServiceAccountToken") is False:
            continue
        if sa.get("automountServiceAccountToken") is False:
            continue
        if key in bound or wl["ns"] in granted_namespaces:
            continue
        inject = str((wl.get("pod_annotations") or {}).get(_VAULT_AGENT_INJECT_ANNOTATION, ""))
        if inject in _VAULT_AGENT_INJECT_TRUE:
            continue
        hits.append((wl, sa_name))
    return hits


def check_unbound_sa_automount(context: dict) -> list[dict]:
    """§2.14 -- a token mounted for a ServiceAccount nothing has granted.

    §2.7 covers the `default` ServiceAccount and stops there, which was the
    right scope when it was written and is no longer where the shape lives. A
    chart that follows current practice creates a ServiceAccount of its own,
    so `serviceAccountName` is set and §2.7 goes quiet -- and then most charts
    bind that ServiceAccount to nothing, because the workload never calls the
    API server, and leave `automountServiceAccountToken` alone, because it
    defaults to on. The result is a credential in the container filesystem
    that exists for no reason, on a workload §2.7 by construction cannot see.

    The unbound test is what makes this safe to open a pull request against.
    "This workload does not use its token" is not readable from a manifest and
    a finding asserting it is one an owner can refute from memory, which is
    why §2.7's impact sentence deliberately does not claim it. "Nothing has
    granted this ServiceAccount anything" is a different statement: it is
    provable from the RBAC dump, and it means the API server gives the token
    nothing. It does not prove that nothing else reads the token: an external
    verifier that reviews it with its own identity -- Vault's `kubernetes`
    auth method, fed by the Vault Agent injector's sidecar -- needs no binding
    here. The injector announces itself on the pod template, so that case is
    skipped; any other such consumer is what the remediation's `risk` tells
    the reviewer to rule out.

    An explicit projected `serviceAccountToken` volume is unaffected by
    `automountServiceAccountToken` and is therefore not an exclusion: a
    workload federating to an external audience through its own declared
    volume keeps working across this fix (the Vault Agent sidecar reads the
    default mount, hence the skip above). GKE Workload Identity likewise reaches Google Cloud
    through the metadata server rather than this token.
    """
    universal, granted_namespaces, fleet_reads = _sa_groups_granted(context)
    if universal:
        return []  # `_unbound_sa_set_aside` records why in the manifest's `notes`
    hits = []
    for wl, sa_name in _unbound_sa_workloads(context, granted_namespaces):
        hits.append(
            {
                "namespace": wl["ns"],
                "object": f"{wl['kind']}/{wl['name']}",
                # Name the ServiceAccount. The fix goes on the workload, but a
                # reviewer's first question is which identity is unbound, and
                # the object name does not answer it -- charts routinely name
                # the ServiceAccount something other than the Deployment.
                "excerpt": (
                    f"serviceAccountName={sa_name}, automountServiceAccountToken unset on both "
                    f"the pod and the ServiceAccount; no RoleBinding or ClusterRoleBinding "
                    f"names ServiceAccount {wl['ns']}/{sa_name} as a subject"
                    + (
                        f"; a group binding grants every ServiceAccount a read of its fleet "
                        f"membership ({', '.join(fleet_reads)}), which this check does not count"
                        if fleet_reads
                        else ""
                    )
                ),
                # Same reason as §2.7's: a cluster-kind check that walks the
                # workload list itself still owes each hit the workload's
                # reconciler, or the finding cannot say a hand-applied fix
                # would be reverted.
                "reconciler": wl.get("reconciler"),
                "release": wl.get("release"),
                **({"impact": _IMPACT_UNBOUND_SA_AUTOMOUNT_FLEET_READ} if fleet_reads else {}),
            }
        )
    return hits


def _cluster_object(context: dict) -> str:
    """`Cluster/<name>` for a finding whose object is the cluster itself.

    A bare `Cluster` was what these two checks emitted until 2026-08-29, and it
    is not a name: the finding id derives from `object`, so the compliance
    stream reported the same four public control planes as resolved and
    re-opened them as new the day the collector started supplying the string.
    `audit_report.validate_findings` now refuses a bare kind outright; this is
    the other half, so the collector never asks for the refusal.
    """
    name = str(context.get("cluster_name") or "").strip()
    if not name:
        raise GateFailure(
            "the collector context carries no cluster_name, so a cluster-scoped "
            "finding cannot name its object"
        )
    return f"Cluster/{name}"


def check_workload_identity_off(context: dict) -> list[dict]:
    pool = _workload_pool(context)
    if pool:
        return []
    return [{"namespace": "", "object": _cluster_object(context), "excerpt": "workloadIdentityConfig.workloadPool is empty"}]


def check_legacy_metadata(context: dict) -> list[dict]:
    hits = []
    for pool in context.get("node_pools") or []:
        mode = ((pool.get("config") or {}).get("workloadMetadataConfig") or {}).get("mode") or ""
        if mode == "GKE_METADATA":
            continue
        hits.append(
            {
                "namespace": "",
                "object": f"NodePool/{pool.get('name', '')}",
                "excerpt": f"workloadMetadataConfig.mode={mode or '(empty)'}",
            }
        )
    return hits


def _is_default_route(cidr: str) -> bool:
    """Whether this CIDR admits every address of its family.

    A prefix length of zero rather than a string match, so `::/0` is caught
    beside `0.0.0.0/0`. An allowlist is only worth the name if something is
    outside it, and a dual-stack cluster can write the v6 default route into a
    field where only the v4 one was ever recognised.
    """
    try:
        return ipaddress.ip_network(cidr.strip(), strict=False).prefixlen == 0
    except ValueError:
        return False


def _grants_google_cloud_access(cfg: dict) -> bool:
    """Whether this authorized-networks config excepts Google Cloud's own public IPs.

    `gcpPublicCidrsAccessEnabled` (the `--enable-google-cloud-access` flag)
    admits every external address Google Cloud owns, on top of whatever
    `cidrBlocks` says. Absent reads as granted, because the API default is on:
    `gcloud container clusters update --enable-master-authorized-networks
    --master-authorized-networks=<CIDR>` leaves the field `true` on a cluster
    that never mentioned it, which was confirmed against a live cluster rather
    than inferred. Reading absent as `false` would call that cluster narrowed.
    """
    return cfg.get("gcpPublicCidrsAccessEnabled") is not False


def _has_restrictive_authorized_networks(describe: dict) -> bool:
    """Whether some authorized-networks surface narrows control-plane access.

    GKE carries the config on either `masterAuthorizedNetworksConfig` or
    `controlPlaneEndpointsConfig.ipEndpointsConfig.authorizedNetworksConfig` and
    rejects a cluster that sets both, so reading one field alone calls a cluster
    restricted through the other wide open. `cidrBlocks` holds CidrBlock objects
    (`{displayName, cidrBlock}`), never bare strings, so the allow-all entry is
    matched on the field rather than by membership in the list.

    Google Cloud access disqualifies a config however narrow its `cidrBlocks`
    are. The addresses it admits are not Google's own infrastructure -- they are
    the external IPs of every Compute Engine VM, Cloud Run service and Cloud
    Function in every Google Cloud project, so an attacker rents one and is
    inside the allowlist. That is not a narrowing worth suppressing a
    control-plane-exposure finding over, and suppressing on it was the worse
    half of a pair: the published remediation for that finding did not turn the
    grant off, so acting on the finding cleared it while leaving the endpoint
    reachable from anywhere a VM can be started.

    An enabled config with no blocks at all is caught by the same rule rather
    than by one of its own. It used to be read as the strict end of the setting
    -- shut to everything but "Google's own access" -- which had the sense of
    the field backwards.
    """
    ip_cfg = (describe.get("controlPlaneEndpointsConfig") or {}).get("ipEndpointsConfig") or {}
    for cfg in (describe.get("masterAuthorizedNetworksConfig"), ip_cfg.get("authorizedNetworksConfig")):
        cfg = cfg or {}
        if cfg.get("enabled") is not True or _grants_google_cloud_access(cfg):
            continue
        blocks = [b.get("cidrBlock") if isinstance(b, dict) else b for b in (cfg.get("cidrBlocks") or [])]
        if not any(_is_default_route(str(b or "")) for b in blocks):
            return True
    return False


def _json_scalar(value: object) -> str:
    """A field's value the way the `gcloud … --format=json` output spelled it.

    An excerpt quotes a JSON read, so `true` belongs there rather than Python's
    `True`, and a field GKE omitted has to read as omitted rather than as the
    `False` a `.get()` default would put in its place -- absent and `false` are
    different states on every field this renders.
    """
    if value is None:
        return "absent"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _authorized_networks_excerpt(describe: dict) -> str:
    """Both authorized-networks surfaces, as read, for the finding's excerpt.

    Named even when empty. GKE carries the config on one surface or the other
    and returns the unused one as `{}`, so a reader who sees only the populated
    field cannot tell a cluster that left the feature off from one this check
    forgot to look at. `gcpPublicCidrsAccessEnabled` is rendered where GKE set
    it because it is the field that distinguishes clusters this check otherwise
    grades identically -- it is what GKE writes into an otherwise-empty
    `masterAuthorizedNetworksConfig` on a cluster that never enabled the
    feature.

    Which way that field cuts depends on `enabled`, and the excerpt says which,
    because the reader's next move differs. With `enabled` off the grant is
    inert: every address already reaches the endpoint, and excepting some of
    them from an allowlist nobody is applying adds nothing. With `enabled` on
    it is the finding -- the `cidrBlocks` beside it can be a single `/32` and
    the endpoint still answers every Compute Engine VM on Google Cloud. That
    case is annotated even where GKE returned no field at all, because the
    default is on and a reader who sees a tight `cidrBlocks` with no mention of
    the grant concludes the opposite of the truth.
    """
    ip_cfg = (describe.get("controlPlaneEndpointsConfig") or {}).get("ipEndpointsConfig") or {}
    parts: list[str] = []
    for label, cfg in (
        ("masterAuthorizedNetworksConfig", describe.get("masterAuthorizedNetworksConfig")),
        ("ipEndpointsConfig.authorizedNetworksConfig", ip_cfg.get("authorizedNetworksConfig")),
    ):
        cfg = cfg or {}
        blocks = [str(b.get("cidrBlock") if isinstance(b, dict) else b) for b in (cfg.get("cidrBlocks") or [])]
        part = f"{label}.enabled={_json_scalar(cfg.get('enabled'))}, cidrBlocks=[{','.join(blocks)}]"
        live = cfg.get("enabled") is True and _grants_google_cloud_access(cfg)
        if cfg.get("gcpPublicCidrsAccessEnabled") is not None or live:
            part += f", gcpPublicCidrsAccessEnabled={_json_scalar(cfg.get('gcpPublicCidrsAccessEnabled'))}"
            if live:
                part += " (admits every Google Cloud external IP on top of cidrBlocks)"
            elif cfg.get("enabled") is not True:
                part += " (inert: authorized networks not enabled)"
        parts.append(part)
    return "; ".join(parts)


def _external_control_plane_paths(describe: dict) -> list[str]:
    """Every way the control plane answers from outside the VPC, as read.

    Two independent endpoints, and authorized networks gates only one of them.
    The IP endpoint is the one this check was written for. The DNS endpoint is
    a separate address (`gke-<hash>.<region>.gke.goog`) that GKE serves when
    `dnsEndpointConfig.allowExternalTraffic` is set, and no IP allowlist
    applies to it at all -- it is gated by IAM alone, so enabling authorized
    networks does not close it and a reader who acts on this finding would be
    left with the cluster still reachable.

    `ipEndpointsConfig.enabled` is the master switch under which
    `enablePublicEndpoint` sits. A cluster created with `--no-enable-ip-access`
    serves no IP endpoint at all, and reading `enablePublicEndpoint` alone
    calls it internet-reachable over an address it does not have. That
    combination does not exist on this fleet, so this is a false positive the
    check has not made yet rather than one it made.
    """
    endpoints = describe.get("controlPlaneEndpointsConfig") or {}
    ip_cfg = endpoints.get("ipEndpointsConfig") or {}
    private_cfg = describe.get("privateClusterConfig") or {}
    paths = []
    if ip_cfg.get("enabled") is False:
        pass  # No IP endpoint at all; `enablePublicEndpoint` below it is moot.
    elif ip_cfg.get("enablePublicEndpoint") is not None:
        if ip_cfg.get("enablePublicEndpoint") is True:
            paths.append(
                "controlPlaneEndpointsConfig.ipEndpointsConfig.enablePublicEndpoint="
                f"{_json_scalar(ip_cfg.get('enablePublicEndpoint'))}"
            )
    elif private_cfg.get("enablePrivateEndpoint") is not True:
        # The legacy inversion, read only where GKE returns no current field.
        paths.append(
            "privateClusterConfig.enablePrivateEndpoint="
            f"{_json_scalar(private_cfg.get('enablePrivateEndpoint'))}"
        )
    dns_cfg = endpoints.get("dnsEndpointConfig") or {}
    if dns_cfg.get("allowExternalTraffic") is True:
        paths.append(
            "controlPlaneEndpointsConfig.dnsEndpointConfig.allowExternalTraffic=true "
            "(DNS endpoint, not gated by authorized networks)"
        )
    return paths


def _allowlisted_but_for_google_cloud(describe: dict) -> bool:
    """Whether an allowlist is configured and Google Cloud access is what defeats it.

    Distinguishes the cluster that never enabled authorized networks from the
    one that enabled them and left the grant on. Both reach the internet, but
    only the second has an operator who believes the endpoint is closed, and
    the sentence each needs is different.
    """
    ip_cfg = (describe.get("controlPlaneEndpointsConfig") or {}).get("ipEndpointsConfig") or {}
    for cfg in (describe.get("masterAuthorizedNetworksConfig"), ip_cfg.get("authorizedNetworksConfig")):
        cfg = cfg or {}
        if cfg.get("enabled") is not True or not _grants_google_cloud_access(cfg):
            continue
        blocks = [b.get("cidrBlock") if isinstance(b, dict) else b for b in (cfg.get("cidrBlocks") or [])]
        if not any(_is_default_route(str(b or "")) for b in blocks):
            return True
    return False


_IMPACT_PUBLIC_IP_ENDPOINT = (
    "The cluster's API server accepts connections from any address on the "
    "internet; credential compromise or an API-server CVE is directly "
    "exploitable from outside the network."
)
# Separated from the sentence above because the operator here has already done
# the thing that sentence would prompt -- turned authorized networks on -- and
# telling them the endpoint answers the whole internet reads as a check that
# did not notice. The exposure is narrower and the remaining work is a
# different flag, so the finding has to say which.
_IMPACT_GOOGLE_CLOUD_ACCESS = (
    "Authorized networks is enabled on the cluster's public IP endpoint, but "
    "gcpPublicCidrsAccessEnabled excepts Google Cloud's external addresses "
    "from the allowlist — those of every Compute Engine VM, Cloud Run service "
    "and Cloud Function in every Google Cloud project, not this project's "
    "alone. An attacker starts a VM anywhere on Google Cloud and is inside the "
    "allowlist, so the allowlist narrows reachability to whoever can create a "
    "Google Cloud resource rather than closing it."
)
# The two endpoints are not the same exposure, and saying so overstates the
# one that is left. Reaching the DNS endpoint costs an attacker a Google
# identity carrying `container.clusters.connect` before a single byte reaches
# the API server, where the IP endpoint puts the server itself on the internet.
# Still a finding: authorized networks is the control an operator reaches for
# here and it does not apply, so the sentence has to say what does.
# The DNS-only arm opens with why the IP endpoint contributed nothing: an
# allowlist suppressed it, or the cluster serves no public IP endpoint at all.
# Claiming an allowlist on a cluster that has none tells the operator to look
# for a control they never configured.
_DNS_ENDPOINT_IP_ALLOWLISTED = "The IP endpoint is allowlisted, but the cluster also serves"
_DNS_ENDPOINT_IP_NOT_PUBLIC = "The cluster serves no public IP endpoint, but it does serve"
_IMPACT_PUBLIC_DNS_ENDPOINT = (
    " a DNS "
    "endpoint that resolves and answers from any address on the internet. "
    "Authorized networks do not gate it — IAM does, so reaching the API "
    "server needs a Google identity holding container.clusters.connect, and "
    "the exposure is that identity's blast radius rather than an unauthenticated "
    "API server. Widening the authorized-network list, or narrowing it, changes "
    "nothing about this path."
)


def check_public_control_plane(context: dict) -> list[dict]:
    """Whether the API server answers from the internet.

    Two generations of the same setting, and only one of them is authoritative
    on any given cluster. `controlPlaneEndpointsConfig.ipEndpointsConfig.
    enablePublicEndpoint` is the current field and says outright whether the
    public endpoint is served; `privateClusterConfig.enablePrivateEndpoint` is
    the legacy inversion of it, and GKE keeps returning that block for
    compatibility with only the addresses filled in. Reading them as an `or`
    took the union of two readings of the same fact: a cluster that turned the
    public endpoint off the current way, and so carries no legacy
    `enablePrivateEndpoint: true`, was reported as reachable from the internet
    at `critical`. Prefer the current field wherever GKE returns it and fall
    back to the legacy one only when it does not.

    Authorized networks answers for the IP endpoint and for nothing else, so it
    suppresses that path rather than the whole finding. A cluster whose IP
    endpoint is allowlisted and whose DNS endpoint takes external traffic is
    still answering the internet, and returning nothing for it told the
    operator the opposite -- the one shape where this check's silence was a
    false negative rather than a pass.

    An allowlist that excepts Google Cloud's own external addresses does not
    suppress the IP endpoint either, and that is the shape the fleet's own
    remediation used to produce: `--enable-master-authorized-networks
    --master-authorized-networks=<CIDR>` leaves `gcpPublicCidrsAccessEnabled`
    on, so acting on this finding closed it while the endpoint still answered
    every VM on Google Cloud. See `_has_restrictive_authorized_networks`.
    """
    describe = context.get("cluster_describe") or {}
    paths = _external_control_plane_paths(describe)
    ip_open = any("dnsEndpointConfig" not in p for p in paths)
    if _has_restrictive_authorized_networks(describe):
        paths = [p for p in paths if "dnsEndpointConfig" in p]
    if not paths:
        return []
    dns_only = all("dnsEndpointConfig" in path for path in paths)
    impact = _IMPACT_PUBLIC_IP_ENDPOINT
    if dns_only:
        lead = _DNS_ENDPOINT_IP_ALLOWLISTED if ip_open else _DNS_ENDPOINT_IP_NOT_PUBLIC
        impact = lead + _IMPACT_PUBLIC_DNS_ENDPOINT
    elif _allowlisted_but_for_google_cloud(describe):
        impact = _IMPACT_GOOGLE_CLOUD_ACCESS
    decided = "; ".join(paths)
    # Name the fields and the values, not the conclusion. `adopt_collector_evidence`
    # overwrites the model's excerpt with this string, so it is the only evidence
    # the finding will ever carry, and the constant sentence it used to be --
    # "public endpoint reachable with no restrictive authorized networks" -- was
    # byte-identical on all sixteen clusters of this fleet. That is unfalsifiable
    # by a reader and it hid a real difference: a cluster serving the endpoint
    # through the current field with `gcpPublicCidrsAccessEnabled` set read the
    # same as one caught by the legacy inversion with the whole config absent.
    excerpt = f"{decided}; {_authorized_networks_excerpt(describe)}"
    return [
        {
            "namespace": "",
            "object": _cluster_object(context),
            "excerpt": excerpt,
            "impact": impact,
        }
    ]


def check_podsecurity_gaps(workload: dict, context: dict) -> dict | None:
    if check_privileged_container(workload, context) is not None:
        return None  # 2.1's finding subsumes this one; never emit both
    if _namespace_labels(context, workload["ns"]).get("pod-security.kubernetes.io/enforce") == "restricted":
        return None  # admission already guarantees it
    pod_sc = workload["spec"].get("securityContext") or {}
    bad = []
    for container in (workload["spec"].get("containers") or []) + (workload["spec"].get("initContainers") or []):
        c_sc = container.get("securityContext") or {}
        if "runAsNonRoot" in c_sc:
            non_root = c_sc["runAsNonRoot"]
        elif "runAsNonRoot" in pod_sc:
            non_root = pod_sc["runAsNonRoot"]
        else:
            non_root = None
        run_as_user = c_sc.get("runAsUser", pod_sc.get("runAsUser"))
        seccomp_type = ((c_sc.get("seccompProfile") or {}).get("type") or (pod_sc.get("seccompProfile") or {}).get("type") or "")
        # Which of the five fired, not just that one did. This check reads
        # five independent settings and a bare container name throws away the
        # only part a reader needs: the fix for `runAsUser=0` is not the fix
        # for a missing seccomp profile. `audit_report.py`'s
        # `adopt_collector_evidence` cites "a full securityContext breakdown
        # [coming back] as `containers: litellm-container`" as the detail loss
        # it exists to stop -- and then publishes this excerpt over the model's,
        # so the collector has to be the one carrying the detail.
        # `allowPrivilegeEscalation` and `capabilities` have no pod-level
        # fallback to read: `PodSecurityContext` carries neither field, so the
        # container's own value is the only one there is.
        allow_escalation = c_sc.get("allowPrivilegeEscalation")
        dropped = [str(cap).upper() for cap in ((c_sc.get("capabilities") or {}).get("drop") or [])]
        reasons = []
        if non_root is not True:
            reasons.append(f"runAsNonRoot={json.dumps(non_root)}")
        if run_as_user == 0:
            reasons.append("runAsUser=0")
        if seccomp_type not in ("RuntimeDefault", "Localhost"):
            reasons.append(f"seccompProfile.type={seccomp_type or 'absent'}")
        if allow_escalation is not False:
            reasons.append(f"allowPrivilegeEscalation={json.dumps(allow_escalation)}")
        if "ALL" not in dropped:
            reasons.append(f"capabilities.drop={json.dumps(dropped)}")
        if reasons:
            bad.append(f"{container.get('name', '')} ({', '.join(reasons)})")
    if not bad:
        return None
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": f"containers: {'; '.join(bad)}"}


# --------------------------------------------------------------------------- #
# ai-security-audit: §3.1 `inference-endpoint-public` … §3.6
# `model-image-floating-tag`. Same dump kinds as compliance (`deploy,sts,ds,
# cronjob,pod`), plus a `svc` dump for §3.1's exposure check, so the workload
# normalizer here mirrors `normalize_compliance_workloads`'s suppressions but
# adds `lbl` (the pod template's labels, needed to match a Service selector
# against a workload in §3.1) and the §2 AI-workload discriminator, so the
# list this collector hands every check is already narrowed to AI workloads
# the way `$PRE`'s last `select` narrows the SOP's own pipeline.
# --------------------------------------------------------------------------- #

# Serving runtimes only. A name earns a place here by being a process that
# loads a model and answers inference requests, and by being distinctive enough
# that the `(^|/)`/`([-:@/]|$)` anchors cannot land it on something else. Two
# rejected candidates say where the line is: `litellm` is a proxy in front of
# model servers rather than one itself, so it holds no weights and belongs to
# the credential prong below instead; `nim` would match `nimlang/nim:2.0` under
# these anchors, and NVIDIA's NIM containers request a GPU anyway, so the
# accelerator prong already has them. `tei` is left off for the same reason
# `nim` is -- three letters, no distinctiveness -- while its full name is
# spelled out.
AI_MODEL_IMAGE_RE = re.compile(
    r"(^|/)(vllm|sglang|text-generation-inference|tgi|text-embeddings-inference|"
    r"tritonserver|torchserve|tensorflow-serving|kserve|ollama|ray|llama|mlserver|"
    r"seldon|lorax|aibrix|lmdeploy|xinference|localai|openllm)([-:@/]|$)"
)
AI_ACCELERATOR_KEY_RE = re.compile(r"nvidia\.com/gpu|google\.com/tpu")

# The third prong, and the only one that does not depend on recognising a name.
# An image allowlist is never finished, and the gap is not hypothetical: the
# `_EMPTY_SCOPE_REASON` comment further down names this stream's real exposure
# as a model server whose runtime nobody has listed, serving on CPU so no
# accelerator gives it away, reported as a clean cluster. A container holding
# `OPENAI_API_KEY` is talking to a model provider whatever its image is called.
#
# This is what puts a model gateway in scope, which the image prong deliberately
# will not do. That prong is right that a gateway holds no weights, and wrong
# about the consequence: of the six checks it opens, four cannot fire on a
# weightless workload at all -- 3.3 needs a CSI or PVC volume, 3.2 a
# `trust_remote_code` directive, 3.4 a `--model` flag or a plaintext artifact
# URL, 3.6 a floating tag. The two that remain are the two worth asking about a
# gateway, because a gateway is defined by holding provider credentials on
# behalf of everything behind it: whether its endpoint is public (3.1) and
# whether those credentials are literals (3.5). This fleet's `litellm` answers
# no to both -- ClusterIP, three `secretKeyRef`s -- which is a verdict the
# stream could not previously reach.
#
# Whole-name and named-provider only, which is stricter than §3.5's name rule
# below and deliberately so. Admitting a workload here subjects it to all six
# checks, including being asked whether its endpoint is a public *inference*
# endpoint; `(MODEL|REGISTRY|INFERENCE).*KEY` is a fair heuristic once a
# workload is known to serve models and a bad one for deciding that it does.
# §3.5 unions the two, so a provider named only here is still read for a
# plaintext value.
#
# `envFrom` is deliberately not read. The credential's name lives in the Secret
# rather than in the pod spec, so all a pod spec can say is "this container has
# some envFrom" -- true on this fleet of `ip-masq-agent` on five clusters and of
# no model server anywhere.
AI_PROVIDER_CREDENTIAL_ENV_RE = re.compile(
    r"^(OPENAI|ANTHROPIC|GEMINI|COHERE|MISTRAL|TOGETHER|GROQ|PERPLEXITY|DEEPSEEK|"
    r"FIREWORKS|ANYSCALE|AZURE_OPENAI|VERTEXAI|XAI|HOSTED_VLLM|WANDB)_API_KEY$"
    r"|^(HF|HUGGING_FACE_HUB|HUGGINGFACE)_(TOKEN|API_TOKEN)$"
    r"|^REPLICATE_API_TOKEN$",
    re.IGNORECASE,
)


def _is_inference_workload(spec: dict) -> bool:
    """The serving half of `_is_ai_workload`: a serving image or an
    accelerator request. `fleet_stockout.py` §3.2 reads this half alone,
    because a provider credential marks a workload that calls a model."""
    containers = spec.get("containers") or []
    if any(AI_MODEL_IMAGE_RE.search(c.get("image") or "") for c in containers):
        return True
    for c in containers:
        limits = (c.get("resources") or {}).get("limits") or {}
        if any(AI_ACCELERATOR_KEY_RE.search(key) for key in limits):
            return True
    return False


def _is_ai_workload(spec: dict) -> bool:
    if _is_inference_workload(spec):
        return True
    containers = spec.get("containers") or []
    for c in containers:
        # Named, not valued: a `secretKeyRef` is the correct way to hold one of
        # these and still means the workload holds it. Whether the value is a
        # literal is 3.5's question, and answering it here would put exactly the
        # workloads that got it right out of the audit's reach.
        if any(AI_PROVIDER_CREDENTIAL_ENV_RE.search(e.get("name") or "") for e in c.get("env") or []):
            return True
    return False


def _pod_template_labels_of(item: dict) -> dict:
    """The same three-way fallback chain as the SOP's `lbl` field: a
    Deployment/StatefulSet/DaemonSet's pod template labels, a CronJob's
    (nested one level deeper), or a bare Pod's own labels."""
    spec = item.get("spec") or {}
    labels = ((spec.get("template") or {}).get("metadata") or {}).get("labels")
    if labels:
        return labels
    labels = (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("metadata", {}).get("labels")
    if labels:
        return labels
    return (item.get("metadata") or {}).get("labels") or {}


def normalize_ai_workloads(dump: dict) -> list[dict]:
    out = []
    for item in dump.get("items", []) or []:
        if item.get("kind") not in COMPLIANCE_WORKLOAD_KINDS:
            continue
        meta = item.get("metadata") or {}
        ns = meta.get("namespace", "")
        if _is_system_namespace(ns):
            continue
        labels = meta.get("labels") or {}
        if "addonmanager.kubernetes.io/mode" in labels:
            continue
        if (meta.get("annotations") or {}).get("components.gke.io/component-name"):
            continue
        if item.get("kind") == "Pod" and meta.get("ownerReferences"):
            continue
        spec = _pod_spec_of(item)
        if not _is_ai_workload(spec):
            continue
        out.append({
            "kind": item["kind"], "ns": ns, "name": meta.get("name", ""), "spec": spec,
            "lbl": _pod_template_labels_of(item), "suspended": _is_suspended_cronjob(item),
            "scaled_to_zero": _is_scaled_to_zero(item),
            "reconciler": reconciler_of(meta),
            "release": release_of(meta),
        })
    return out


def _ai_containers(spec: dict) -> list[dict]:
    return (spec.get("containers") or []) + (spec.get("initContainers") or [])


# Programs whose inline-code flag turns the token after it into a command line
# (`sh`, and the shells that accept `-c`), and programs where it turns that token
# into source in some other language (`python -c`, `node -e`). The distinction
# decides what the tokens are worth reading as, so the two lists stay separate.
_INLINE_CODE_SHELLS = ("sh", "bash", "ash", "dash", "zsh", "ksh")
_INLINE_CODE_INTERPRETERS = ("python", "python2", "python3", "node", "nodejs", "perl", "ruby")
# `-c`, and the bundles a shell is routinely invoked with: `-ec`, `-lc`, `-exc`.
_SHELL_INLINE_FLAG_RE = re.compile(r"^-[a-z]*c$")
# Each family's inline-code flag, alone or after the value-less switches it is
# routinely bundled with: `python3 -uc`, `perl -le`, `ruby -ne`, `node -pe`.
_INTERPRETER_INLINE_FLAG_RES = {
    "python": re.compile(r"^-[bBdEhiIOPqRsSuvVx]*c$"),
    "perl": re.compile(r"^-[alnpswtTWX]*[eE]$"),
    "ruby": re.compile(r"^-[acdlnpswvWy]*e$"),
    "node": re.compile(r"^(-p?e|-p|--eval|--print)$"),
}
# The interpreter's own options stop at the first operand -- a script path, or
# the module `-m` names -- and every token after it belongs to that program. A
# `-c` there is the script's flag, so the scan stops rather than reading the
# token after it as inline code. The few options that take a separate value
# are skipped with their value so it is not mistaken for that operand. Both
# tables are per family: Python's `-O` and `-I` are switches where bash's `-O`
# takes a value, and `-m` names a module only to Python -- to a shell it is
# the monitor switch.
SHELL_FAMILY = "shell"
_DEFAULT_INLINE_OPTIONS_END = ("--",)
_INLINE_OPTIONS_END = {SHELL_FAMILY: _DEFAULT_INLINE_OPTIONS_END, "python": ("--", "-m")}
_INLINE_OPTIONS_WITH_VALUE = {
    SHELL_FAMILY: frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}),
    "python": frozenset({"-W", "-X", "--check-hash-based-pycs"}),
    "node": frozenset(
        {"-r", "--require", "-C", "--conditions", "--import", "--loader", "--experimental-loader", "--input-type"}
    ),
    "ruby": frozenset({"-I", "-r", "-C", "-E"}),
    "perl": frozenset({"-I"}),
}
_INTERPRETER_FAMILIES = {"python": "python", "python2": "python", "python3": "python", "nodejs": "node"}


class _Argv(NamedTuple):
    """How one container's `command`/`args` resolve for the checks that read them.

    `tokens` is everything worth searching for a literal; `flags` is the subset a
    flag parser actually receives, which is empty when nothing in the container
    parses flags at all. See `_resolve_argv`.
    """

    tokens: list[str]
    flags: list[str]


def _resolve_argv(container: dict) -> _Argv:
    """The tokens a flag-parsing model loader in this container actually receives.

    A check that reads `--model` out of a manifest is claiming some argument
    parser will act on it, and `command:` is what decides whether one ever sees
    it. Three shapes, and only the third differs from the flat token list:

    * **No `command:`** -- the image's own ENTRYPOINT is the model server and
      `args` are the flags it parses. Every workload that runs its image the way
      the publisher shipped it, including this fleet's `ai-embeddings-tei`.
    * **A `command:` naming a program** -- `["python3", "-m", "vllm.entrypoints.
      openai.api_server"]`, `["text-generation-launcher"]`. The program parses the
      rest, so the whole argv counts.
    * **A `command:` invoking inline code** -- everything after the code string is
      a positional argument to that inline program (`$0`, `$1`, `sys.argv[1:]`),
      not a flag. Under `sh -c` the code string *is* a command line, so its words
      are what a parser sees and are returned in place of the positionals -- which
      also finds the `--model` in `sh -c "vllm serve --model foo"` that a
      token-prefix match cannot see, because no single token starts with it. Under
      `python -c` or `node -e` the code string is source in another language and
      nothing here parses flags at all, so this returns nothing.

    That last case is not hypothetical. On 2026-09-06 this fleet published
    `CronJob/ai-batch-finetune` as a `major` 3.4 finding reading `--model
    meta-llama/Llama-3.1-8B-Instruct with no --revision`, against a container whose
    entrypoint is `python3 -c "print('fixture; never scheduled')"`. The flag lands
    in `sys.argv` beside a print statement, no model is fetched at any point, the
    published impact ("the bytes that arrive at the next pod restart are whatever
    the source serves then") describes something that cannot happen, and the
    prescribed fix -- add `--revision <sha>` beside it -- changes nothing.

    3.2 deliberately does not use this. Its predicate is the textual presence of a
    trust directive anywhere the container carries one, and `trust_remote_code=True`
    written inside a `python -c` one-liner is a real instruction to the loader, not
    an inert flag. Different claim, different token set -- so this returns both.
    """
    command = [str(t) for t in (container.get("command") or [])]
    args = [str(t) for t in (container.get("args") or [])]
    argv = command + args
    if not command:
        return _Argv(argv, args)
    program = command[0].rsplit("/", 1)[-1]
    shell = program in _INLINE_CODE_SHELLS
    if not shell and program not in _INLINE_CODE_INTERPRETERS:
        return _Argv(argv, argv)
    family = SHELL_FAMILY if shell else _INTERPRETER_FAMILIES.get(program, program)
    flag_re = _SHELL_INLINE_FLAG_RE if shell else _INTERPRETER_INLINE_FLAG_RES[family]
    options_end = _INLINE_OPTIONS_END.get(family, _DEFAULT_INLINE_OPTIONS_END)
    options_with_value = _INLINE_OPTIONS_WITH_VALUE.get(family, frozenset())
    skip_value = False
    for i, token in enumerate(argv[1:], start=1):
        if skip_value:
            skip_value = False
            continue
        if token in options_end or not token.startswith(("-", "+")):
            break
        if token in options_with_value:
            skip_value = True
            continue
        if not flag_re.fullmatch(token) or i + 1 >= len(argv):
            continue
        if not shell:
            return _Argv(argv, [])
        try:
            words = shlex.split(argv[i + 1])
        except ValueError:
            # Unbalanced quoting. Read nothing rather than guess at a split, for
            # the same reason the interpreter arm returns nothing: a wrong token
            # list is a finding about an argument the process never receives.
            return _Argv(argv, [])
        # The words replace the code string rather than joining it, so a URL
        # inside a `sh -c` line is reported once, as itself, instead of twice --
        # once more with the whole command line labelled "plaintext URL".
        return _Argv(argv[: i + 1] + words + argv[i + 2 :], words)
    return _Argv(argv, argv)


# The setting and whatever value is written against it: `=false`,
# `"trust_remote_code": false` inside an `--hf-overrides` JSON, or nothing, when
# the value (if any) is the next argument. `no-`/`no_` is the explicit opt-out.
TRUST_REMOTE_CODE_ARG_RE = re.compile(
    r"(no[-_])?trust[-_]remote[-_]code[\"']?(?:\s*[=:]\s*[\"']?(\w+))?", re.IGNORECASE
)
TRUST_REMOTE_CODE_FALSE_VALUES = ("0", "false", "no", "off")
TRUST_REMOTE_CODE_ENV_NAME_RE = re.compile(r"TRUST_REMOTE_CODE", re.IGNORECASE)


# Returns which setting trusts remote code, not merely that one does. The two
# arms take different fixes -- a token in `args` is removed from the command
# line, an env var from the container's `env` -- so a bare container name leaves
# the reader unable to check the recommendation against the evidence.
# `check_podsecurity_gaps` above carries the same reasoning at length, including
# why the collector rather than the model has to be the one holding the detail.
#
# The 2026-09-06 08:55Z report is the instance: evidence `containers: embeddings`
# under a recommendation to "remove the TRUST_REMOTE_CODE=true environment
# variable". The recommendation was right and nothing published alongside it
# said so. `str | None` rather than a reason list because the arms are not
# independent settings the way §2.4's five are -- either one alone is the whole
# finding, and the first one found is enough to act on.
def _container_trusts_remote_code(c: dict) -> str | None:
    tokens = _resolve_argv(c).tokens
    for i, t in enumerate(tokens):
        for match in TRUST_REMOTE_CODE_ARG_RE.finditer(t):
            if match.group(1):
                continue  # `--no-trust-remote-code` refuses it
            value = match.group(2)
            if value is None and match.end() == len(t) and i + 1 < len(tokens):
                # `--trust-remote-code false`: the value is the next argument.
                # A flag followed by another flag, or by anything else, is the
                # bare boolean switch and does enable it.
                nxt = tokens[i + 1].lower()
                value = nxt if nxt in TRUST_REMOTE_CODE_FALSE_VALUES else None
            if value is not None and value.lower() in TRUST_REMOTE_CODE_FALSE_VALUES:
                continue
            # The match, not the token: an inline `python3 -c` program is one
            # token, and it can carry a `token=` literal beside the setting.
            return f"arg setting {match.group(0)}"
    for e in c.get("env") or []:
        if TRUST_REMOTE_CODE_ENV_NAME_RE.search(e.get("name") or "") and str(e.get("value", "")).lower() in ("1", "true", "yes"):
            return f"env {e.get('name')}={e.get('value')}"
    return None


def check_model_remote_code_trusted(workload: dict, context: dict) -> dict | None:
    bad = []
    for c in _ai_containers(workload["spec"]):
        reason = _container_trusts_remote_code(c)
        if reason:
            bad.append(f"{c.get('name', '')} ({reason})")
    if not bad:
        return None
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": f"containers: {', '.join(bad)}"}


def _env_paths_under(container: dict, mount_path: str) -> list[str]:
    """Env vars on this container whose literal value is a path inside `mount_path`.

    A container that keeps HOME, a cache directory, or a model directory inside the
    weights mount writes to that mount, so adding `readOnly: true` to it stops the
    process instead of hardening it -- ollama derives OLLAMA_MODELS=$HOME/.ollama/models
    and prunes it at every start, vLLM writes HF_HOME, and both exit on boot. The
    remediation for 3.3 only sees this finding's evidence, so the conflict has to be
    named here for it to move the write path out in the same change rather than
    flipping the flag blind.
    """
    if not mount_path:
        return []
    base = mount_path.rstrip("/")
    hits = []
    for e in container.get("env") or []:
        v = e.get("value")
        if not isinstance(v, str) or e.get("valueFrom") is not None:
            continue
        if v == base or v.startswith(base + "/"):
            hits.append(f"{e.get('name')}={v}")
    return hits


def check_weights_mount_writable(workload: dict, context: dict) -> dict | None:
    vols_by_name = {v.get("name"): v for v in workload["spec"].get("volumes") or []}
    bad = []
    for c in workload["spec"].get("containers") or []:
        for m in c.get("volumeMounts") or []:
            if m.get("readOnly", False):
                continue
            vol = vols_by_name.get(m.get("name"))
            if vol is None:
                continue
            csi, pvc = vol.get("csi"), vol.get("persistentVolumeClaim")
            if (csi is not None and not csi.get("readOnly", False)) or (pvc is not None and not pvc.get("readOnly", False)):
                entry = f"{c.get('name', '')}:{m.get('name')}:{m.get('mountPath')}"
                writers = _env_paths_under(c, m.get("mountPath"))
                if writers:
                    entry += " (container writes here: " + ", ".join(writers) + ")"
                bad.append(entry)
    if not bad:
        return None
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": "; ".join(bad)}


AI_URL_RE = re.compile(r"(^|=)(http|ftp)://")
# The URL itself, cut out of whatever token or value carries it: a token like
# `--opts=--api-key=K,src=http://m/x` is published only as `http://m/x`.
AI_URL_EXTRACT_RE = re.compile(r"(?:http|ftp)://[^\s,;'\"]+")
# §3.4(a) is about a model artifact, not every plaintext URL an AI container
# holds: `OPENAI_API_BASE=http://vllm:8000/v1` is a service endpoint. A URL
# counts when the flag or variable carrying it names a model artifact, or when
# its path ends in a model file.
AI_MODEL_URL_FLAG_RE = re.compile(
    r"^--(model|model-id|model-path|model-url|model-name|tokenizer|weights|checkpoint|adapter|lora[\w-]*)(=|$)"
)
AI_MODEL_ENV_NAME_RE = re.compile(r"MODEL|WEIGHT|CHECKPOINT|TOKENIZER|ADAPTER|LORA|HF_ENDPOINT|HF_HUB", re.IGNORECASE)
AI_MODEL_FILE_RE = re.compile(r"\.(safetensors|gguf|bin|pt|pth|onnx|ckpt|h5|tflite|pb|tar|tgz|tar\.gz|zip)$", re.IGNORECASE)
AI_MODEL_FLAG_RE = re.compile(r"^--model(-id)?(=|$)")
AI_REVISION_FLAG_RE = re.compile(r"^--revision(=|$)")
AI_UNPINNABLE_MODEL_PREFIXES = ("/", "./", "../", "gs://", "s3://", "file://")


def _model_value(flag: str) -> str:
    """`--model=x` and `--model x` both give `x`."""
    return re.split(r"[=\s]", flag, maxsplit=1)[-1] if re.search(r"[=\s]", flag) else ""
# Userinfo and query string are where a signed-URL token or a basic-auth
# password rides along, and this excerpt is published to a public GitHub
# issue. The scheme, host and path are the whole of what the finding needs.
AI_URL_CREDENTIAL_RE = re.compile(r"://[^@\s]*@|\?\S*")


def _ai_safe_url(value: str) -> str:
    return AI_URL_CREDENTIAL_RE.sub(lambda m: "://" if m.group(0).endswith("@") else "?…", value)


def _names_model_file(url: str) -> bool:
    return bool(AI_MODEL_FILE_RE.search(url.split("?", 1)[0].rstrip("/")))


def _model_artifact_urls(tokens: list[str], env: list[dict]) -> list[str]:
    """Plaintext URLs that name a model artifact (§3.4(a)), as bare URLs.

    Only the URL is returned, never the token around it: the excerpt is
    published, and the rest of a token or value can be a credential.
    """
    found = []
    for i, token in enumerate(tokens):
        if not AI_URL_RE.search(token):
            continue
        flag = token.split("=", 1)[0] if token.startswith("--") and "=" in token else (tokens[i - 1] if i else "")
        for url in AI_URL_EXTRACT_RE.findall(token):
            if AI_MODEL_URL_FLAG_RE.search(flag) or _names_model_file(url):
                found.append(url)
    for e in env:
        value = str(e.get("value", ""))
        if not AI_URL_RE.search(value):
            continue
        named = bool(AI_MODEL_ENV_NAME_RE.search(str(e.get("name", ""))))
        found.extend(url for url in AI_URL_EXTRACT_RE.findall(value) if named or _names_model_file(url))
    return found


def check_model_artifact_unpinned_source(workload: dict, context: dict) -> dict | None:
    bad = []
    escalate = False
    for c in _ai_containers(workload["spec"]):
        argv = _resolve_argv(c)
        urls = list(dict.fromkeys(_model_artifact_urls(argv.tokens, c.get("env") or [])))
        # The flag arm reads only what a flag parser in this container would see,
        # which is not always the whole argv -- see `_resolve_argv`. The URL arm
        # above stays on every token, because a plaintext fetch is a plaintext
        # fetch whoever issues it.
        flag_argv = argv.flags
        # `--model=x` carries its value; bare `--model x` leaves it in the next
        # argument, and reporting the flag without the model name names nothing.
        models = [
            a if "=" in a else " ".join(flag_argv[i : i + 2])
            for i, a in enumerate(flag_argv)
            if AI_MODEL_FLAG_RE.search(a)
        ]
        # The SOP's Do-NOT-flag: a path an image layer or volume already
        # populated fetches nothing, and an object store's control is its
        # versioning and IAM, which `--revision` does not touch.
        models = [m for m in models if not _model_value(m).startswith(AI_UNPINNABLE_MODEL_PREFIXES)]
        has_revision_flag = any(AI_REVISION_FLAG_RE.search(a) for a in flag_argv)
        # Name the value that tripped the check, not just the container it sat
        # in. The two conditions fail for different reasons and take different
        # fixes -- a plaintext URL wants a digest-addressed source, an
        # unpinned `--model` wants a `--revision` -- and an excerpt reading
        # `containers: inference` distinguishes neither, nor says what to go
        # and look at. Both can hold on one container, so both are reported.
        reasons = []
        if urls:
            reasons.append("plaintext URL " + ", ".join(_ai_safe_url(u) for u in urls[:3]))
        if models and not has_revision_flag:
            # Redacted for the same reason the URL clause above is: a `--model`
            # value is very often a URL, and this one reaches the same public
            # issue. Leaving a token here would have made the redaction on the
            # line above decorative -- the identical string arrives through
            # both clauses whenever a container passes its model as a URL.
            safe_models = [_ai_safe_url(m) for m in models[:3]]
            reasons.append(f"{', '.join(safe_models)} with no --revision")
        if reasons:
            bad.append(f"{c.get('name', '')}: {'; '.join(reasons)}")
            if _container_trusts_remote_code(c):
                escalate = True  # §3.4: escalates to critical alongside a 3.2 finding on the same container
    if not bad:
        return None
    hit = {"object": f"{workload['kind']}/{workload['name']}", "excerpt": " | ".join(bad)}
    if escalate:
        hit["severity"] = "critical"
    return hit


# Unioned with `AI_PROVIDER_CREDENTIAL_ENV_RE` at the call site rather than
# merged into it: that one is anchored whole-name because it decides scope,
# while the `(MODEL|REGISTRY|INFERENCE).*` heuristic here is safe only because
# everything reaching it is already a known AI workload. Keeping both means a
# provider that only the anchored list names -- `COHERE_API_KEY`,
# `MISTRAL_API_KEY` -- cannot admit a workload to the audit and then go unread
# for a plaintext value once it is in.
AI_CREDENTIAL_ENV_NAME_RE = re.compile(
    r"HF_[A-Z_]*TOKEN|HUGGING_?FACE.*TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY|WANDB_API_KEY|"
    r"(MODEL|REGISTRY|INFERENCE).*(TOKEN|KEY|SECRET|PASSWORD)",
    re.IGNORECASE,
)
# §3.5's own named non-secret examples (`HF_TOKEN_PATH`, `OPENAI_API_KEY_FILE`,
# `MODEL_REGISTRY_KEY_ID`): a name ending in one of these suffixes names a
# path, a file, or an identifier *about* a credential, never the credential's
# value itself, no matter what it matches upstream of the suffix.
AI_CREDENTIAL_ENV_NAME_SAFE_SUFFIX_RE = re.compile(r"_(PATH|FILE|ID)$", re.IGNORECASE)


# The name rule says a literal is there; only the value says whether it is a
# secret. `HF_TOKEN=hf_EXAMPLE_PLACEHOLDER_NOT_A_REAL_TOKEN` -- shipped in this
# fleet's own ai-inference demo -- is the same shape to a name-only rule as a
# live Hugging Face token, so any fleet carrying example manifests turns this
# check into noise at `major`.
AI_CREDENTIAL_PLACEHOLDER_WORD_RE = re.compile(
    r"EXAMPLE|PLACEHOLDER|CHANGE|DUMMY|FAKE|SAMPLE|REDACTED|NOT_?A_?REAL|TODO|FIXME"
    r"|YOUR|HERE|TOKEN|KEY|SECRET|PASSWORD|PASS|CRED|API|VALUE|NONE|REAL|NOT|ME|X{4,}",
    re.IGNORECASE,
)
# `$(FOO)` is Kubernetes' own env expansion, `${FOO}` and `{{ FOO }}` a
# templater's: the literal holds a reference to a value kept elsewhere, which
# is the opposite of the thing this check is looking for. Closing delimiter
# required -- an unterminated `$(` expands to nothing, so treating it as a
# reference would let it swallow the secret that follows it.
AI_CREDENTIAL_REFERENCE_RE = re.compile(r"\$\([^)]*\)|\$\{[^}]*\}|\{\{.*?\}\}")
_WORD_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
#: An opaque run this long is the secret itself. Below it, a fragment is
#: decoration -- the `hf` in `hf_EXAMPLE_...`, the `sk` in `sk-...`.
_OPAQUE_RUN = 4


def _reads_as_inert(value: str) -> bool:
    """Does the whole value read as a placeholder or an unexpanded reference?

    Whole value, not any part of it: a substring test downgrades
    ``sk-proj-Todo7x...`` because it contains "todo", and a DSN whose *host* is
    ``db.example.com`` because of the host, while its password is live. So
    strip the reference expressions, split what is left on punctuation, and
    require every remaining run of ``_OPAQUE_RUN`` characters or more to be a
    placeholder word. One high-entropy run is enough to fail the test, which is
    the safe direction -- failing it keeps the finding at ``major``.

    The cost is the other direction: ``Bearer ${TOKEN}`` and AWS's own
    ``AKIAIOSFODNN7EXAMPLE`` do not read as inert here, because "bearer" is not
    a placeholder word and the AWS key is a single unbroken run. Both stay at
    ``major``, which is a wrong severity on a real finding rather than a
    suppressed one.
    """
    residue = AI_CREDENTIAL_REFERENCE_RE.sub(" ", value)
    referenced = residue != value
    matched = False
    for token in _WORD_SPLIT_RE.split(residue):
        if not token:
            continue
        if AI_CREDENTIAL_PLACEHOLDER_WORD_RE.fullmatch(token):
            matched = True
        elif len(token) >= _OPAQUE_RUN:
            return False
    return matched or referenced


#: The inert arm's consequence. The `CheckSpec` default states a credential *is*
#: embedded and must be rotated, which is the one sentence §3.5 of the SOP names
#: as false here: this arm fired precisely because every value reads as a
#: placeholder, so asserting a live credential contradicts the reason the finding
#: is `minor` and sends the owner to rotate something that does not exist.
_IMPACT_CREDENTIAL_INERT = (
    "A variable named for a model-registry credential carries a literal value "
    "rather than a `secretKeyRef`. Every value reads as a placeholder, so "
    "probably nothing is exposed today -- but the workload is shaped so that the "
    "day a real token is pasted in, it lands in `kubectl describe` output and in "
    "Git with no further change."
)


# What a literal credential can be replaced with, read off a live object instead
# of invented: `<variable name>` -> `(secret name, secret key)`, for the
# variables some container in `namespace` already sources from a `secretKeyRef`.
#
# `optional: true` is required, and it is the whole safety argument. This audit
# cannot read Secrets -- RBAC denies `secrets.get` and `secrets.list` fleet-wide,
# which is what makes §5's "never paste a credential into an excerpt" true by
# construction rather than by instruction -- so it can never confirm that the
# Secret behind a reference exists. Under `optional: true` it does not have to: a
# missing Secret leaves the variable unset, which is exactly as harmless as the
# placeholder being replaced. Under `optional: false` a missing Secret is
# `CreateContainerConfigError`, and the audit would have stopped a running
# workload to fix a `minor` finding about a value that was never a credential.
#
# One namespace, because a Secret is namespaced and a reference across namespaces
# does not resolve. Disagreement is dropped rather than arbitrated: two containers
# naming different Secrets for one variable means the namespace has no single
# answer, and choosing between them would be this collector inventing the Secret
# name the SOP's §4 forbids it to invent.
def _namespace_secret_refs(namespace: str, workloads: list[dict]) -> dict[str, tuple[str, str]]:
    seen: dict[str, set[tuple[str, str]]] = {}
    for other in workloads:
        if other.get("ns") != namespace:
            continue
        for c in _ai_containers(other.get("spec") or {}):
            for e in c.get("env") or []:
                ref = ((e.get("valueFrom") or {}).get("secretKeyRef")) or {}
                name, key, var = ref.get("name"), ref.get("key"), e.get("name") or ""
                if not (ref.get("optional") and name and key and var):
                    continue
                seen.setdefault(var, set()).add((str(name), str(key)))
    return {var: refs.pop() for var, refs in seen.items() if len(refs) == 1}


def check_model_credential_plaintext_env(workload: dict, context: dict) -> dict | None:
    bad, inert = [], []
    for c in _ai_containers(workload["spec"]):
        for e in c.get("env") or []:
            name, value = e.get("name") or "", e.get("value")
            if (
                value
                and e.get("valueFrom") is None
                and (
                    AI_CREDENTIAL_ENV_NAME_RE.search(name)
                    or AI_PROVIDER_CREDENTIAL_ENV_RE.search(name)
                )
                and not AI_CREDENTIAL_ENV_NAME_SAFE_SUFFIX_RE.search(name)
            ):
                bad.append(f"{c.get('name', '')}:{name}")
                if _reads_as_inert(value):
                    inert.append(f"{c.get('name', '')}:{name}")
    if not bad:
        return None
    hit = {"object": f"{workload['kind']}/{workload['name']}", "excerpt": f"set with a literal value: {', '.join(bad)}"}
    # Downgraded, never dropped: looking like a placeholder is not proof of
    # being one, and suppressing a real credential is the worse error by far.
    # A mixed workload keeps `major` -- one live token is not made safe by the
    # placeholders beside it.
    if len(inert) == len(bad):
        hit["severity"] = "minor"
        # Both arms, or neither. Setting `severity` alone leaves `emit` falling
        # back to `spec.impact` -- the `major` sentence -- and leaves
        # `impact_authoritative` unset, so `adopt_arm_impact` never corrects it
        # and `carry_unchanged_findings` republishes it forever.
        hit["impact"] = _IMPACT_CREDENTIAL_INERT
        # What was measured, not what it proves. `adopt_collector_evidence`
        # forces this excerpt onto the finding but never copies `severity`, so
        # the sentence has to still read correctly under a `major` the model
        # kept -- and "not a live secret" beside `major` reads as the report
        # contradicting itself.
        hit["excerpt"] += "; every value matches this check's placeholder or unexpanded-reference patterns"
        # Named here so the model can promote the remediation to `manifest`.
        # Only on the inert arm: on the `major` arm a value may be a live token,
        # and swapping it for a reference to a Secret whose contents this audit
        # cannot read would silently change which credential the workload uses
        # -- or drop it. The placeholder this arm fired on has no such value to
        # preserve, so the swap can only improve the declaration.
        #
        # All or nothing across `bad`. A partial rewrite leaves the finding open
        # against the variables it did not reach, and §3.1's suppression of a
        # resize that leaves its own finding standing is the same rule.
        refs = _namespace_secret_refs(workload.get("ns") or "", context.get("ai_workloads") or [])
        wanted = {entry.split(":", 1)[1] for entry in bad}
        if wanted and wanted <= refs.keys():
            shape = ", ".join(
                f"{var} -> secretKeyRef name={refs[var][0]} key={refs[var][1]} optional=true"
                for var in sorted(wanted)
            )
            hit["excerpt"] += (
                f"; a container in namespace {workload.get('ns') or ''} already sources every one "
                f"of them from a Secret ({shape}), so copying that reference over these literals "
                f"fixes the finding without this audit creating a Secret or reading a value"
            )
    return hit


AI_FLOATING_TAG_RE = re.compile(r":(latest|main|master|dev|nightly|stable)$")
AI_TAG_RE = re.compile(r":[^/]*$")
AI_DIGEST_RE = re.compile(r"@sha256:")


def check_model_image_floating_tag(workload: dict, context: dict) -> dict | None:
    bad = []
    for c in _ai_containers(workload["spec"]):
        img = c.get("image") or ""
        if not img or AI_DIGEST_RE.search(img):
            continue
        if AI_FLOATING_TAG_RE.search(img) or not AI_TAG_RE.search(img):
            bad.append(f"{c.get('name', '')}:{img}")
    if not bad:
        return None
    return {"object": f"{workload['kind']}/{workload['name']}", "excerpt": "; ".join(bad)}


def _is_private_address(value: str) -> bool:
    """Is this load-balancer address unreachable from the public internet?

    A hostname is not resolved -- the collector makes no network calls -- so it
    counts as public. That keeps the finding on something unverifiable rather
    than dropping it, which is the safe direction for this check.
    """
    try:
        return ipaddress.ip_address(value).is_private
    except ValueError:
        return False


def _restricting_source_ranges(spec: dict) -> list[str]:
    """The Service's source-range allowlist, or ``[]`` if it restricts nothing.

    GKE programs ``loadBalancerSourceRanges`` into the firewall rule in front of
    the forwarding rule, so it is enforcement rather than intent. Three ways a
    populated field still restricts nothing, all of which return ``[]``: a
    default route (``0.0.0.0/0``, ``::/0``) admits the whole internet, an
    unparseable entry means the allowlist cannot be read at all, and an empty
    list was never a restriction. Erring towards "unrestricted" keeps the
    severity where it was.

    The unparseable case is why this does not simply call `_is_default_route`
    for everything: there, a CIDR that will not parse is "not the allow-all
    entry" and keeps the control-plane finding, which is that caller's safe
    direction. Here it is "cannot vouch for this allowlist", and the safe
    direction is the opposite one.
    """
    ranges = [r.strip() for r in (spec.get("loadBalancerSourceRanges") or []) if isinstance(r, str) and r.strip()]
    for r in ranges:
        try:
            ipaddress.ip_network(r, strict=False)
        except ValueError:
            return []
        if _is_default_route(r):
            return []
    return ranges


# Prefixes reserved for documentation and examples, which no host anywhere is
# ever assigned: RFC 5737's three IPv4 blocks, RFC 3849's IPv6 block, and RFC
# 6666's discard prefix. Deliberately *not* the RFC 1918 ranges -- those address
# real hosts, and an operator who allowlists one on an external load balancer may
# be admitting traffic that arrives over Interconnect or a VPN with its source
# intact. Only these can be asserted to admit nobody.
_DOCUMENTATION_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32", "100::/64")
)


def _is_documentation_range(cidr: str) -> bool:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    return any(net.version == doc.version and net.subnet_of(doc) for doc in _DOCUMENTATION_NETWORKS)


def check_inference_endpoint_public(context: dict) -> list[dict]:
    hits = []
    for svc in context.get("services") or []:
        meta, spec = svc.get("metadata") or {}, svc.get("spec") or {}
        if spec.get("type") != "LoadBalancer":
            continue
        if _is_internal_load_balancer(meta):
            continue
        selector = spec.get("selector") or {}
        if not selector:
            continue
        ns = meta.get("namespace", "")
        matched = any(
            w["ns"] == ns and all(w.get("lbl", {}).get(k) == v for k, v in selector.items())
            for w in context.get("ai_workloads") or []
        )
        if not matched:
            continue
        # An annotation records what was asked for; `status.loadBalancer` records
        # what was handed out, and it is already in the same dump. A Service whose
        # every assigned address is private is not reachable from the internet
        # whatever its annotations say, so calling it a public endpoint is just
        # wrong. With no address yet the load balancer is still provisioning and
        # the annotations are all there is -- the behaviour before this check
        # looked at status at all.
        # Both fields, not `ip or hostname`: an ingress entry may carry each,
        # and short-circuiting on `ip` would throw away a hostname that
        # `_is_private_address` treats as public. That is the one direction
        # that loses a finding.
        assigned = [
            addr
            for ing in ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
            for addr in (ing.get("ip") or "", ing.get("hostname") or "")
            if addr
        ]
        public = [addr for addr in assigned if not _is_private_address(addr)]
        # Dropped rather than downgraded, unlike the placeholder branch in
        # `check_model_credential_plaintext_env`. That one guesses at intent
        # from a value's shape and can be wrong about a live secret; this one
        # reads routability off the assigned address, and an RFC 1918 address
        # is not reachable from the internet whatever else is true. A hostname
        # never lands here -- `_is_private_address` calls it public -- so the
        # branch needs every entry to be an unambiguously private literal.
        if assigned and not public:
            continue
        hit = {
            "namespace": ns,
            "object": f"Service/{meta.get('name', '')}",
            # §3.1 is always `manual` -- the correct caller range is a fact
            # about intended usage this audit cannot read -- so the reader is
            # being told to go and edit something, and on 2026-09-06 that
            # something was a Service the Argo CD Application
            # `workloads-adamparco-gitops` reasserts on every sync.
            "reconciler": reconciler_of(meta),
            "release": release_of(meta),
            # The count, never the address. `ai_security_audit_sop.md`
            # (Red Lines, and again under check 3.5) forbids publishing
            # the address of a reachable model endpoint, and these
            # findings are filed as issues on a public repository --
            # writing one here would hand a reader the target. It is not
            # advisory either: `adopt_collector_evidence` overwrites the
            # model's excerpt with this string, so an SOP-compliant
            # excerpt would be replaced by whatever is written here.
            "excerpt": "type=LoadBalancer, no internal-LB annotation, selects an AI workload in this namespace"
            + (_address_count_clause(assigned, public) if public else ""),
        }
        # Downgraded rather than dropped, the opposite of the private-address
        # branch above. A private address settles reachability outright; an
        # allowlist only bounds who reaches it, and a `/8` of public space
        # bounds very little. So the endpoint stays a finding and the severity
        # stops claiming what `impact` says of an unrestricted one -- that
        # anyone who finds the address can use it.
        #
        # Counts again, not the ranges themselves: which networks are trusted
        # is the other half of the target, and this goes in a public issue.
        ranges = _restricting_source_ranges(spec)
        if ranges:
            hit["severity"] = "major"
            # Set alongside the severity, never without it. `emit` derives
            # `impact_authoritative` from `hit["impact"]` alone, so an arm that
            # moved the severity and left the impact published the unrestricted
            # `critical` sentence -- "anyone who finds the address" -- on a
            # `major` finding, with nothing to stop the model rewriting it and
            # nothing for `adopt_arm_impact` to hold it to afterwards. That is
            # the flaw `test_a_downgraded_credential_candidate_is_impact_authoritative`
            # was written for on 3.5; this arm had it too.
            hit["impact"] = (
                "This model server is reachable from outside the cluster, bounded by the CIDR "
                "allowlist in spec.loadBalancerSourceRanges. Any caller inside an allowlisted "
                "range can send it inference traffic, consume its accelerator capacity, and probe "
                "whatever the model can reach."
            )
            hit["excerpt"] += (
                f"; loadBalancerSourceRanges admits {len(ranges)} CIDR{'s' if len(ranges) > 1 else ''}, not the whole internet"
            )
            # One more step down, for the same reason `major` is a step down
            # from `critical`: the severity should not claim an exposure the
            # allowlist rules out. Where every entry is a documentation prefix
            # no host is ever assigned, the allowlist admits nobody, and the
            # 2026-09-05 report nevertheless told an operator that "anyone
            # connecting from within that allowed range can send it inference
            # traffic, consume its accelerator capacity, and probe whatever the
            # model can reach" about `192.0.2.0/24`. Not dropped, unlike the
            # all-private-address branch above: that one settles reachability
            # from what the platform assigned, while this one is a Service
            # holding a public address and forwarding rule for callers who
            # cannot exist -- a real misconfiguration, just not an exposure.
            if all(_is_documentation_range(r) for r in ranges):
                hit["severity"] = "minor"
                hit["impact"] = (
                    "This Service holds a public load-balancer address and forwarding rule that no "
                    "caller can reach: every CIDR in its allowlist is a prefix reserved for "
                    "documentation, so no host is ever assigned one. Nothing is exposed. What is "
                    "wrong is the allowlist -- an example value left in place -- which means the "
                    "endpoint costs a public address and serves no one, and whoever set it "
                    "intended some real range."
                )
                hit["excerpt"] += (
                    "; every one of them is a reserved documentation prefix (RFC 5737/RFC 3849), "
                    "which no host is ever assigned -- the allowlist admits no caller at all, so "
                    "this endpoint holds a public address and reaches nobody"
                )
        hits.append(hit)
    return hits


# Management ports: remote access (22, 3389), the control plane's own (2379,
# 2380, 10250), and the datastores -- ports whose service admits a caller on a
# credential, so opening one to the internet makes that credential the whole
# perimeter. The networking audit's firewall-world-open-ingress check keeps the
# second copy (`networking_audit.MANAGEMENT_PORTS`), and
# `test_networking_audit.ManagementPortsPinTest` pins the pair: a port admitted
# on one side and not the other is a firewall rule reported daily for a Service
# this check leaves open.
#
# 80, 443 and 8080 are absent on purpose: a LoadBalancer Service
# publishing a web port to the internet is a LoadBalancer Service doing its job,
# and admitting them would flag every one in the fleet.
_WORLD_OPEN_LB_PORTS: dict[int, str] = {
    22: "SSH",
    1433: "MSSQL",
    2379: "etcd",
    2380: "etcd-peer",
    3306: "MySQL",
    3389: "RDP",
    5432: "PostgreSQL",
    6379: "Redis",
    9200: "Elasticsearch",
    10250: "kubelet",
    27017: "MongoDB",
}

# The two annotations GKE accepts for "give me an internal load balancer". The
# second is the legacy spelling and still honoured, so reading only the first
# would report an internal Service as world-open.
_INTERNAL_LB_ANNOTATIONS = (
    "networking.gke.io/load-balancer-type",
    "cloud.google.com/load-balancer-type",
)
_INTERNAL_LB_ANNOTATION_VALUE = "Internal"

# `spec.ports[].protocol` when the field is omitted.
_DEFAULT_SERVICE_PROTOCOL = "TCP"

_IMPACT_LB_WORLD_OPEN = (
    "This Service holds a public load-balancer address that forwards a "
    "management or datastore port straight to its pods, with no source-range "
    "allowlist in front of it. Anyone on the internet can open a connection to "
    "it, so the only thing standing between the service behind that port and "
    "the whole internet is whatever authentication that service does itself -- "
    "and the ports here belong to software that is routinely deployed with "
    "none, on the assumption that the network is the boundary. Public address "
    "ranges are scanned continuously, so this is found without being looked for."
)


def _is_internal_load_balancer(meta: dict) -> bool:
    """Whether either GKE internal-load-balancer annotation is set on this Service."""
    annotations = meta.get("annotations") or {}
    return any(
        annotations.get(key) == _INTERNAL_LB_ANNOTATION_VALUE for key in _INTERNAL_LB_ANNOTATIONS
    )


def _assigned_public_addresses(svc: dict) -> tuple[list[str], list[str]]:
    """`(assigned, public)` load-balancer addresses, per `_is_private_address`.

    Both `ip` and `hostname` off every ingress entry, for the reason
    `check_inference_endpoint_public` gives where it does the same thing: an
    entry may carry each, and short-circuiting on `ip` throws away a hostname
    that counts as public.
    """
    assigned = [
        addr
        for ing in ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
        for addr in (ing.get("ip") or "", ing.get("hostname") or "")
        if addr
    ]
    return assigned, [addr for addr in assigned if not _is_private_address(addr)]


def _address_count_clause(assigned: list[str], public: list[str]) -> str:
    """How many load-balancer addresses were assigned and how many route, never which.

    Counted over `assigned`, with the routable share stated when it is not all
    of them: an ingress of one private and one public address is two assigned
    addresses, and an excerpt that said "1 assigned address" would be
    contradicted by the first `kubectl get svc` a reader runs.
    """
    plural = "es" if len(assigned) > 1 else ""
    if len(public) == len(assigned):
        return f"; {len(assigned)} assigned address{plural}, none of them private"
    return f"; {len(assigned)} assigned address{plural}, {len(public)} of them not private"


def check_lb_world_open(context: dict) -> list[dict]:
    """Cluster-scoped: a LoadBalancer Service publishing a management port to the internet.

    A `type: LoadBalancer` Service is an instruction to GCP to put a public
    address and a forwarding rule in front of some pods, and GKE carries it out
    without asking what is behind them. Point one at a database and the database
    is on the internet -- reachable by anyone who scans the address space, which
    for a Postgres or Redis port is a matter of hours. Nothing in Kubernetes
    objects to it. The Service admits, the load balancer provisions, the
    `EXTERNAL-IP` column fills in, and every check anyone would think to run says
    the Service is healthy, because it is: it is doing exactly what the manifest
    asked.

    It is one field that does it, and usually a copied one. A Service written
    `type: ClusterIP` for local development, promoted with `type: LoadBalancer`
    to reach it from a laptop, and merged. A Helm chart whose `service.type` is
    set in the values file used for every environment. A datastore moved out of
    `kube-system` into its own namespace with the Service carried across intact.

    Scoped by port, and that is what makes the finding decidable. §3.1's
    `inference-endpoint-public` flags any world-reachable model endpoint and is
    always `manual`, because the range of callers a model server is supposed to
    serve is a fact about intended usage this audit cannot read. Here there is
    no such range: nothing legitimately reaches a cluster's Redis, etcd or
    kubelet port from the open internet, so the fix does not depend on knowing
    who the caller was meant to be, and a pull request can carry it.

    Deliberately not the web ports, which is the one exclusion that keeps this
    check usable -- see `_WORLD_OPEN_LB_PORTS`.

    Three conditions beyond the port, each of which would otherwise produce a
    finding on something that is not exposed:

    - An internal load balancer is not on the internet whatever ports it
      publishes, and both annotation spellings say so.
    - `spec.loadBalancerSourceRanges` is enforcement, not intent: GKE programs it
      into the firewall in front of the forwarding rule. A Service that restricts
      to real CIDRs is bounded rather than open. `_restricting_source_ranges`
      already reads a `0.0.0.0/0` entry as no restriction at all.
    - `status.loadBalancer` records the address that was actually handed out. A
      Service whose every assigned address is private -- an internal balancer
      configured some other way, or a cluster whose provider ignores the type --
      is not reachable from the internet, so calling it exposed is just wrong.
      No address yet means the balancer is still provisioning, and the spec is
      all there is.

    UDP is excluded because none of these ports are UDP services; a UDP 27017 is
    not MongoDB, and flagging it would be flagging the number rather than the
    thing.

    The address is never published. This finding is filed as a comment on a
    public GitHub issue, and the whole content of the vulnerability is where to
    connect -- the port names what it is, the count carries the scale, and
    neither hands a reader the target. `adopt_collector_evidence` overwrites the
    model's excerpt with this string, so it is the excerpt that ships.
    """
    hits = []
    for svc in context.get("services") or []:
        meta, spec = svc.get("metadata") or {}, svc.get("spec") or {}
        if spec.get("type") != SERVICE_TYPE_LOAD_BALANCER:
            continue
        if _is_system_namespace(meta.get("namespace", "")):  # S1
            continue
        if _ADDON_MANAGER_MODE_LABEL in (meta.get("labels") or {}):  # S2
            continue
        if _is_internal_load_balancer(meta):
            continue
        if _restricting_source_ranges(spec):
            continue
        assigned, public = _assigned_public_addresses(svc)
        if assigned and not public:
            continue
        exposed = sorted(
            {
                port
                for entry in spec.get("ports") or []
                if isinstance(entry, dict)
                and (entry.get("protocol") or _DEFAULT_SERVICE_PROTOCOL) == _DEFAULT_SERVICE_PROTOCOL
                for port in (entry.get("port"),)
                if isinstance(port, int) and port in _WORLD_OPEN_LB_PORTS
            }
        )
        if not exposed:
            continue
        named = ", ".join(f"{port}/TCP ({_WORLD_OPEN_LB_PORTS[port]})" for port in exposed)
        ranges = [str(r) for r in spec.get("loadBalancerSourceRanges") or []]
        ranges_clause = (
            f"loadBalancerSourceRanges {', '.join(ranges[:3])} that restrict nothing"
            if ranges
            else "no loadBalancerSourceRanges"
        )
        hits.append(
            {
                "namespace": meta.get("namespace", ""),
                "object": f"Service/{meta.get('name', '')}",
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
                "excerpt": (
                    f"type=LoadBalancer, no internal-LB annotation and "
                    f"{ranges_clause}, publishing {named} to 0.0.0.0/0"
                    + (_address_count_clause(assigned, public) if public else "; no address assigned yet")
                ),
            }
        )
    return hits


def _kcc_ready_condition(item: dict) -> dict | None:
    """The `Ready` condition off a Config Connector object, if it has one.

    `kcc_health.ready_condition`, so this check and the `kcc_unready` keys on
    the manifest read one condition the same way.
    """
    return kcc_health.ready_condition(item)


def check_kcc_object_wedged(context: dict) -> list[dict]:
    """Cluster-scoped: Config Connector objects stuck `Ready=False`.

    The audit reads GCP and reads the cluster. It never reads the thing that
    turns the GitOps repository into either of them, so a Config Connector that
    has stopped applying is invisible to every other check in this skill --
    while being the one condition that makes every `manifest` remediation the
    skill produces a no-op. `audit_report.disclose_stalled_kcc_remediations`
    covers the half where some finding's fix edits the stalled object's file,
    from the `kcc_unready` keys this read also gives the manifest entry
    (`kcc_health`). This covers the rest, which is most of it: nothing in the
    ledger has to point at an object for it to be wedged.

    Twice in two days on this fleet, and neither showed up anywhere a person
    was looking. On 2026-09-05 a `PubSubTopic` failed on a missing
    `roles/pubsub.editor` and took fifteen `ContainerCluster`s down with it. On
    2026-09-06 two `ComputeFirewall`s -- the merged remediation for a
    `firewall-world-open-ingress` critical -- retried a 403 every two minutes
    from 17:33 to 19:41 because the controller's service account had
    `compute.networkAdmin`, which grants the firewall read, and not
    `compute.securityAdmin`, which is where `compute.firewalls.update` lives.
    The rules stayed open to `0.0.0.0/0` on tcp:22 and tcp:3389 across fourteen
    nodes holding an external IP for four hours after the fix merged. Nothing
    crash-loops, no event lands outside the object, and the audit went on
    republishing the finding with no way to say why it was not clearing.

    One hit per *cause*. An object reporting `DependencyNotReady` is fine in
    itself and waiting on another object, so emitting one finding each would
    have turned that first incident into sixteen findings with one fix -- the
    flood this skill's `60k` body budget then spends on symptoms instead of
    causes. They are counted onto every cause's excerpt instead. The exception
    is a cluster where *every* unready object is a dependent: the cause is then
    not a Config Connector object at all (an external reference, or one deleted
    out from under its dependents), there is nothing else to name, and a
    `minor` hit each is the only way the reader hears about it.

    A dependent is only ever `DependencyNotReady`. `DependencyNotFound` reads
    like its neighbour and means the opposite thing for this check: the
    referent does not exist, so no other object here is going to be repaired
    into clearing it, and the object naming the missing reference *is* the
    cause. It stays a cause, and folding it in with the symptoms would drop the
    one object anybody can act on.
    """
    items = [i for i in context.get("kcc_objects") or [] if isinstance(i, dict)]
    causes: list[tuple[str, str, str, str]] = []  # kind, namespace, name, why
    blocked: list[tuple[str, str, str, str]] = []
    for item in items:
        ready = _kcc_ready_condition(item)
        # No condition yet means KCC has not reached the object, which is the
        # normal state for seconds after an apply and is not evidence of
        # anything. Only an explicit `False` is. This check flags every
        # `Ready=False`, the transient reasons `Updating` and `Deleting`
        # included, and its finding does not call them transient;
        # `kcc_health.unready_objects` leaves those two out of `kcc_unready`,
        # because the manifest note says that Config Connector is not applying
        # the object.
        if ready is None or str(ready.get("status")) != "False":
            continue
        meta = item.get("metadata") or {}
        kind = str(item.get("kind") or "")
        name = str(meta.get("name") or "")
        if not kind or not name:
            continue
        namespace = str(meta.get("namespace") or "")
        reason = str(ready.get("reason") or "").strip()
        message = str(ready.get("message") or "").strip()
        if reason and message:
            why = f"{reason}: {message}"
        else:
            why = reason or message or "no reason given"
        why = " ".join(why.split())[:MAX_KCC_WEDGE_MESSAGE_CHARS]
        entry = (kind, namespace, name, why)
        if reason == KCC_DEPENDENCY_NOT_READY_REASON:
            blocked.append(entry)
        else:
            causes.append(entry)

    if not causes and not blocked:
        return []

    def _tail(exclude: tuple[str, str, str, str] | None) -> str:
        others = [b for b in blocked if b != exclude]
        if not others:
            return ""
        named = ", ".join(f"{k}/{n}" for k, _, n, _ in sorted(others)[:MAX_KCC_BLOCKED_NAMED])
        if len(others) > MAX_KCC_BLOCKED_NAMED:
            named += f", +{len(others) - MAX_KCC_BLOCKED_NAMED} more"
        return (
            f"; {len(others)} other Config Connector object(s) here report "
            f"{KCC_DEPENDENCY_NOT_READY_REASON} behind an unready dependency ({named})"
        )

    symptoms_only = not causes
    hits = []
    for entry in sorted(causes if causes else blocked):
        kind, namespace, name, why = entry
        hit = {
            "namespace": namespace,
            "object": f"{kind}/{name}",
            "excerpt": (
                f"Config Connector reports {KCC_READY_CONDITION}=False on "
                f"{kind}/{name}: {why}" + _tail(entry)
            ),
        }
        if symptoms_only:
            # Symptom-only: see the docstring. Rated below a cause because the
            # object itself is correct and the fix is somewhere this read
            # cannot see, so the reader's first move is to find the dependency
            # rather than to edit this file.
            hit["severity"] = "minor"
            hit["impact"] = (
                "This Config Connector object is waiting on a dependency that is not itself a "
                "Config Connector object on this cluster, so nothing here declares the thing it "
                "needs. Its GCP resource holds whatever state it had when the reference broke, "
                "and any change merged to its manifest is not applied."
            )
        hits.append(hit)
    return hits


def _kcc_namespace_project_map(namespaces: list[dict]) -> dict[str, str]:
    """Map namespace name -> GCP project ID (annotation if present, else name)."""
    mapping: dict[str, str] = {}
    for ns in namespaces or []:
        if not isinstance(ns, dict):
            continue
        meta = ns.get("metadata") if isinstance(ns.get("metadata"), dict) else {}
        ns_name = str(meta.get("name") or "")
        if not ns_name:
            continue
        annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
        mapping[ns_name] = str(annotations.get(KCC_PROJECT_ANNOTATION) or "") or ns_name
    return mapping


def _kcc_cluster_index(
    kcc_objects: list[dict], ns_projects: dict[str, str]
) -> dict[tuple[str, str], tuple[str, str, str]]:
    """Index Config Connector `ContainerCluster` objects by `(namespace, name)`
    to `(project, location, gke_cluster_name)`."""
    index: dict[tuple[str, str], tuple[str, str, str]] = {}
    for item in kcc_objects:
        if not isinstance(item, dict) or item.get("kind") != KCC_CONTAINER_CLUSTER_KIND:
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        ns = str(meta.get("namespace") or "")
        name = str(meta.get("name") or "")
        if not name:
            continue
        annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
        project = str(annotations.get(KCC_PROJECT_ANNOTATION) or "") or ns_projects.get(ns, "")
        location = str(spec.get("location") or "")
        gke_name = str(spec.get("resourceID") or "") or name
        index[(ns, name)] = (project, location, gke_name)
    return index


def _resolve_kcc_node_pool_target(
    item: dict,
    kcc_clusters: dict[tuple[str, str], tuple[str, str, str]],
    ns_projects: dict[str, str],
) -> tuple[str, str, str, str]:
    """Resolve `(project, location, cluster_name, pool_name)` for a KCC
    `ContainerNodePool` object."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    ns = str(meta.get("namespace") or "")
    name = str(meta.get("name") or "")
    pool_name = str(spec.get("resourceID") or "") or name
    annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
    project = str(annotations.get(KCC_PROJECT_ANNOTATION) or "")
    location = str(spec.get("location") or "")
    cluster_name = ""

    ref = spec.get("clusterRef") if isinstance(spec.get("clusterRef"), dict) else {}
    external = str(ref.get("external") or "").strip()
    if external:
        match = KCC_CLUSTER_REF_EXTERNAL_RE.match(external.strip("/"))
        if match:
            project = project or match.group("project")
            location = location or match.group("location")
            cluster_name = match.group("cluster")
    elif ref.get("name"):
        ref_name = str(ref.get("name") or "")
        ref_ns = str(ref.get("namespace") or "") or ns
        resolved = kcc_clusters.get((ref_ns, ref_name))
        if resolved is not None:
            ref_project, ref_location, ref_cluster = resolved
            project = project or ref_project
            location = location or ref_location
            cluster_name = ref_cluster

    if not project and ns:
        project = ns_projects.get(ns, "")
    return project, location, cluster_name, pool_name


def _kcc_node_pool_target_valid(project: str, location: str, cluster_name: str, pool_name: str) -> bool:
    """Whether a resolved KCC node-pool target is four well-formed GCP names
    (`KCC_TARGET_*_RE`), so each can go to gcloud as an argument."""
    return bool(
        KCC_TARGET_PROJECT_RE.match(project)
        and KCC_TARGET_LOCATION_RE.match(location)
        and KCC_TARGET_NAME_RE.match(cluster_name)
        and KCC_TARGET_NAME_RE.match(pool_name)
    )


def _declared_cfs_quota_state(spec: dict) -> str | None:
    """Describe why `spec` disagrees with effective `cpuCfsQuota=false`, or
    return `None` when `spec` explicitly declares `cpuCfsQuota: false`."""
    node_config = spec.get("nodeConfig") if isinstance(spec.get("nodeConfig"), dict) else {}
    kubelet = node_config.get("kubeletConfig")
    if isinstance(kubelet, dict):
        value = kubelet.get(KCC_CFS_QUOTA_FIELD)
        if value is False:
            return None
        if value is True:
            return f"spec.nodeConfig.kubeletConfig.{KCC_CFS_QUOTA_FIELD} is true"
        return f"spec.nodeConfig.kubeletConfig omits {KCC_CFS_QUOTA_FIELD} (GKE default is true)"
    return f"spec.nodeConfig omits kubeletConfig (GKE default for {KCC_CFS_QUOTA_FIELD} is true)"


def check_kcc_kubelet_cfs_quota_drift(context: dict) -> list[dict]:
    """Cluster-scoped: Config Connector `ContainerNodePool` resources whose
    declared `spec.nodeConfig.kubeletConfig` does not set `cpuCfsQuota: false`
    while the target GKE node pool's effective `config.kubeletConfig.cpuCfsQuota`
    is `false`."""
    entries = context.get("kcc_node_pool_effective") or []
    hits: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        gke_pool = entry.get("gke_pool")
        if not isinstance(item, dict) or not isinstance(gke_pool, dict):
            continue
        config = gke_pool.get("config") if isinstance(gke_pool.get("config"), dict) else {}
        kubelet = config.get("kubeletConfig") if isinstance(config.get("kubeletConfig"), dict) else {}
        if kubelet.get(KCC_CFS_QUOTA_FIELD) is not False:
            continue
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        declared_desc = _declared_cfs_quota_state(spec)
        if declared_desc is None:
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        ns = str(meta.get("namespace") or "")
        name = str(meta.get("name") or "")
        if not name:
            continue
        target_project = str(entry.get("project") or "")
        target_location = str(entry.get("location") or "")
        target_cluster = str(entry.get("cluster") or "")
        target_pool = str(entry.get("pool") or name)
        target_ref = target_name(target_project, target_location, target_cluster)
        hit = {
            "namespace": ns,
            "object": f"{KCC_CONTAINER_NODE_POOL_KIND}/{name}",
            "excerpt": (
                f"Config Connector {KCC_CONTAINER_NODE_POOL_KIND}/{ns}/{name} targets "
                f"{target_ref} NodePool/{target_pool}: declared {declared_desc}, "
                f"while effective GKE config.kubeletConfig.{KCC_CFS_QUOTA_FIELD} is false; "
                f"set spec.nodeConfig.kubeletConfig.{KCC_CFS_QUOTA_FIELD}: true explicitly "
                "in the ContainerNodePool spec."
            ),
            "reconciler": reconciler_of(meta),
            "release": release_of(meta),
        }
        cmd = str(entry.get("command") or "").strip()
        if cmd:
            hit["command"] = cmd
        hits.append(hit)
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


# A tag that moves. `latest` is the one everybody names; the other five are
# the branch- and channel-shaped tags that move exactly as often and get
# treated as though they do not. Deliberately not a general "does this tag
# look like a version" heuristic: `v2`, `stable-3` and `python3.12` are all
# mutable in practice and all indistinguishable from a pin by shape, so a
# heuristic either misses them or flags every tag in the fleet. This list is
# the set that can be asserted.
FLOATING_TAG_RE = re.compile(r":(latest|main|master|dev|nightly|stable|edge)$")
# An image reference with no tag at all, which the runtime resolves to
# `:latest`. The registry host may carry a port (`registry:5000/app`), so the
# tag is only the part after the last `/`.
UNTAGGED_IMAGE_RE = re.compile(r":[^/]*$")
DIGEST_RE = re.compile(r"@sha256:")
# What joins a reference to the digest an admission webhook may have added to it.
DIGEST_SEPARATOR = "@"
# `status.containerStatuses[].imageID` is not always a digest reference. A
# locally-loaded image (kind, minikube, `docker save`) records `docker://` or
# a bare id, and pinning to one of those produces a manifest no other node can
# pull -- worse than the floating tag it replaced.
_IMAGE_ID_DIGEST_RE = re.compile(r"^(?:docker-pullable://)?(?P<ref>[^@]+@sha256:[0-9a-f]{64})$")

_IMPACT_IMAGE_FLOATING = (
    "The manifest does not say which bytes run here, so every restart, "
    "rescale, node replacement and preemption re-resolves the tag and can "
    "bring back different code with no deploy and no record. A rollback "
    "resolves the same reference, so it does not go back."
)
_IMPACT_IMAGE_SPLIT = (
    "This workload's live pods are already running different builds of "
    "{containers} at the same time, because the tag was re-resolved when "
    "a pod restarted, rescaled or was replaced. Which version a request gets "
    "depends on which pod it lands on, and no deploy was made to cause it."
)
_IMPACT_IMAGE_REVISION_DRIFT = (
    "This workload's live pods are running different builds of {containers} "
    "under one image reference: a template change made a new revision without "
    "changing the reference, and the tag resolved to different bytes for it. "
    "The revision was deployed on purpose; the bytes it brought were not chosen "
    "by anyone, and which build a request gets depends on which pod it lands on."
)


def _running_digests(pod: dict) -> dict[str, str]:
    """`{container name: fully-qualified digest reference}` for this pod.

    Only entries that are a real registry digest reference; see
    `_IMAGE_ID_DIGEST_RE`. Init containers are included because they are
    pinned by the same edit and fail the same way.
    """
    status = pod.get("status") or {}
    out = {}
    for cs in (status.get("containerStatuses") or []) + (status.get("initContainerStatuses") or []):
        match = _IMAGE_ID_DIGEST_RE.match(str(cs.get("imageID") or ""))
        if match:
            out[cs.get("name", "")] = match.group("ref")
    return out


def _pod_image_refs(pod: dict) -> dict[str, str]:
    """`{container name: image reference as the pod spec writes it}`, init containers included."""
    spec = pod.get("spec") or {}
    return {
        c.get("name", ""): str(c.get("image") or "")
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or [])
    }


#: The pod labels a controller stamps with the pod template revision a pod was
#: created from: a Deployment's ReplicaSet, and a StatefulSet's or DaemonSet's
#: ControllerRevision.
_POD_REVISION_LABELS = ("pod-template-hash", "controller-revision-hash")


def _pod_revision(pod: dict) -> str:
    """Which pod-template revision this pod came from, for grouping its digests.

    Pods of two revisions running two digests is a rollout in progress -- the
    template changed, and possibly the image with it -- not a tag re-resolving
    under one template. Falls back to the controlling owner's name, which is a
    ReplicaSet's for a Deployment and so names the revision as well.
    """
    labels = pod.get("labels") or {}
    for label in _POD_REVISION_LABELS:
        if labels.get(label):
            return labels[label]
    owners = pod.get("owners") or []
    return owners[0].get("name", "") if owners else ""


def _workload_running_images(
    workload: dict, context: dict
) -> tuple[dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]]]:
    """`({container: {revision: digests}}, {container: {revision: image references}})` over the live pods.

    Joined through the same owner-reference walk `netpol-missing` uses, so a
    Deployment's pods reach it through their ReplicaSet, in one pass because
    that walk is the expensive part.

    Digests are a set because the size of it is the finding's severity. One
    digest means the tag has resolved consistently and the pin is a no-op
    diff; more than one means the same container is running different bytes
    on different nodes *right now*. Keyed by revision (`_pod_revision`)
    because a split across revisions can be a rollout that changed the image,
    and the references the pods' specs write are what tells the two apart: a
    rollout leaves two references live, while one reference resolving to two
    digests is the tag moving under a template-only change -- an env edit, a
    `rollout restart` -- which is the drift itself. References are keyed by
    revision too, so a rollout's old revision beside two restarted ones does
    not hide the drift between the two.

    A reference carrying a digest an admission webhook added -- appended to
    the tag, or in place of it -- is read as the template's reference when
    the repository is the same, so a digest-pinning policy does not make
    every pod look as though it runs another reference than its template.
    """
    templates = {
        c.get("name", ""): c.get("image") or ""
        for c in (workload["spec"].get("containers") or []) + (workload["spec"].get("initContainers") or [])
    }
    digests: dict[str, dict[str, set[str]]] = {}
    refs: dict[str, dict[str, set[str]]] = {}
    ref = f"{workload['kind']}/{workload['name']}"
    for pod in context.get("pods") or []:
        if pod.get("ns") != workload["ns"] or not _is_live_pod(pod):
            continue
        if _pod_workload_ref(pod, context.get("workloads") or []) != ref:
            continue
        revision = _pod_revision(pod)
        for name, digest in (pod.get("images") or {}).items():
            digests.setdefault(name, {}).setdefault(revision, set()).add(digest)
        for name, image in (pod.get("image_refs") or {}).items():
            if DIGEST_SEPARATOR in image:
                base = image.split(DIGEST_SEPARATOR, 1)[0]
                template = templates.get(name, "")
                image = template if base in (template, UNTAGGED_IMAGE_RE.sub("", template)) else base
            refs.setdefault(name, {}).setdefault(revision, set()).add(image)
    return digests, refs


def check_image_floating_tag(workload: dict, context: dict) -> dict | None:
    """§2.13. A container whose image reference does not name specific bytes.

    Every restart, rescale, node replacement and preemption re-resolves the
    tag, so the pod that comes back can be running different code from the one
    that went away -- with no deploy, no change to the manifest, and nothing
    in the cluster recording that it happened. The same reference is what a
    rollback resolves, so rolling back does not go back either.

    The excerpt carries the digest the tag currently resolves to, where the
    live pods agree on one, because that digest is what turns this from a
    request the reviewer has to research into a diff that changes no bytes.
    """
    running, image_refs = _workload_running_images(workload, context)
    bad, split, moved = [], [], []
    for container in (workload["spec"].get("containers") or []) + (workload["spec"].get("initContainers") or []):
        image = container.get("image") or ""
        if not image or DIGEST_RE.search(image):
            continue
        if not (FLOATING_TAG_RE.search(image) or not UNTAGGED_IMAGE_RE.search(image)):
            continue
        name = container.get("name", "")
        by_revision = running.get(name) or {}
        digests = sorted(set().union(*by_revision.values())) if by_revision else []
        refs_by_revision = image_refs.get(name) or {}
        live_refs = set().union(*refs_by_revision.values()) if refs_by_revision else set()
        # Revisions whose pods all write the template's reference: across
        # those, more than one digest is the tag moving, not a rollout.
        same_ref = [rev for rev, refs in refs_by_revision.items() if refs == {image} and rev in by_revision]
        same_ref_digests = sorted(set().union(*(by_revision[rev] for rev in same_ref))) if same_ref else []
        split_digests = sorted(set().union(*(d for d in by_revision.values() if len(d) > 1))) if by_revision else []
        if split_digests:
            split.append(name)
            # Only the split revisions' digests: a rollout's older revision
            # beside them runs another reference, and pinning to it reverts.
            stale = (
                f"; the pods still write {', '.join(sorted(live_refs))}, not this reference"
                if live_refs and image not in live_refs
                else ""
            )
            bad.append(
                f"{name}: {image} -> live pods are split across {len(split_digests)} digests: "
                f"{', '.join(split_digests)}{stale}"
            )
        elif live_refs and image not in live_refs:
            # The template names a reference no live pod runs yet -- an
            # `OnDelete` StatefulSet or DaemonSet, a paused Deployment after
            # `set image`. The running digest belongs to the old reference, so
            # pinning to it would undo the change rather than change no bytes.
            bad.append(
                f"{name}: {image} -> no live pod runs this reference yet; they still write "
                f"{', '.join(sorted(live_refs))}"
            )
        elif len(digests) == 1:
            bad.append(f"{name}: {image} -> currently running {digests[0]}")
        elif len(same_ref_digests) > 1:
            # One digest per revision, but revisions writing the template's
            # reference disagree: the template changed without the image, and
            # the tag resolved differently at each revision's pull. That is
            # the drift.
            moved.append(name)
            bad.append(
                f"{name}: {image} -> {len(same_ref)} pod-template revisions live, all writing this "
                f"reference, resolved to {len(same_ref_digests)} digests: {', '.join(same_ref_digests)}"
            )
        elif digests:
            # One digest per revision under different references: a rollout
            # mid-flight that changed the image, which proves no drift, so it
            # stays at the unpinned-reference severity.
            bad.append(
                f"{name}: {image} -> {len(by_revision)} pod-template revisions live, "
                f"one digest each: {', '.join(digests)}"
            )
        else:
            bad.append(f"{name}: {image} (no running pod to read a digest from)")
    if not bad:
        return None
    return {
        "object": f"{workload['kind']}/{workload['name']}",
        "excerpt": "; ".join(bad),
        # Severity is proven drift, not the unpinned reference itself. An
        # unpinned tag is everywhere in every fleet, and grading all of it
        # `major` would flood the promotion queue with hygiene while burying
        # the workloads whose pods have *already* diverged.
        "severity": "major" if split or moved else "minor",
        "impact": (
            _IMPACT_IMAGE_SPLIT.format(containers=", ".join(split))
            if split
            else _IMPACT_IMAGE_REVISION_DRIFT.format(containers=", ".join(moved))
            if moved
            else _IMPACT_IMAGE_FLOATING
        ),
    }


class CheckSpec(NamedTuple):
    slug: str
    kind: str  # "workload": run(workload, context) -> hit|None, one call per workload.
    #             "cluster": run(context) -> list[hit], one call per cluster.
    run: Callable
    severity: str  # A hit's own "severity" key overrides this (§3.4, §3.6, §3.7's two-condition checks).
    autopilot_severity: str | None  # None: severity is mode-independent
    impact: str  # A hit's own "impact" key overrides this (§3.1's non-BestEffort arms).


OBTAINABILITY_CHECKS: tuple[CheckSpec, ...] = (
    CheckSpec(
        "no-requests",
        "workload",
        check_no_requests,
        "major",
        "minor",
        # Every arm of §3.1 sets its own, so this is unreachable in practice;
        # it stays as the BestEffort arm's own string rather than a fourth
        # sentence nothing produces.
        _IMPACT_BEST_EFFORT,
    ),
    CheckSpec(
        "no-memory-limit",
        "workload",
        check_no_memory_limit,
        "major",
        "minor",
        # Both arms of §3.2 set their own, so this is unreachable in practice.
        # It stays as the arm that describes a container with no memory request
        # -- the shape the fleet is actually made of -- rather than a third
        # sentence nothing produces.
        _IMPACT_NO_LIMIT_UNREQUESTED,
    ),
    CheckSpec(
        "no-pdb",
        "workload",
        check_no_pdb,
        "major",
        None,
        "Nothing limits how many replicas the eviction API may take at once, "
        "so the workload is unprotected during voluntary disruptions such as "
        "node upgrades and autoscaler scale-downs: one drain evicts every "
        "replica on that node, and back-to-back drains can evict the next "
        "replica before its replacement is Ready.",
    ),
    CheckSpec(
        "blocking-pdb",
        "cluster",
        check_blocking_pdb,
        "critical",
        None,
        "Blocks every node drain in this cluster indefinitely: node-pool "
        "upgrades, node auto-repair, and autoscaler scale-down all stall "
        "until a human deletes or edits this PDB.",
    ),
    CheckSpec(
        "pdb-overlapping",
        "cluster",
        check_pdb_overlapping,
        "critical",
        None,
        _IMPACT_PDB_OVERLAPPING,
    ),
    CheckSpec(
        "no-hpa",
        "workload",
        check_no_hpa,
        "minor",
        None,
        "Capacity is pinned at a hand-chosen number: the workload cannot "
        "absorb a traffic spike and cannot give capacity back when idle.",
    ),
    CheckSpec(
        "hpa-cannot-scale",
        "cluster",
        check_hpa_cannot_scale,
        "major",  # overridden per hit; see check_hpa_cannot_scale
        None,
        "An HPA is attached but cannot scale this workload in either "
        "direction, or targets an object that no longer exists.",
    ),
    CheckSpec(
        "hpa-floors-at-one",
        "cluster",
        check_hpa_floors_at_one,
        "minor",
        None,
        "The autoscaler is allowed to take this Service-backed workload down "
        "to one pod, and at that floor every rollout, node drain, and "
        "preemption is a full outage -- during exactly the quiet hours the "
        "floor is reached.",
    ),
    CheckSpec(
        "rigid-scheduling",
        "workload",
        check_rigid_scheduling,
        "major",  # overridden per hit: critical for a hostname pin
        None,
        "This pod's scheduling is pinned to one node or one zone: the next "
        "node upgrade, repair, or zonal event takes it down and it may not "
        "come back.",
    ),
    CheckSpec(
        "no-spread",
        "workload",
        check_no_spread,
        "minor",
        None,
        "Nothing guarantees these replicas are on different nodes; losing "
        "one node can take the whole workload out despite the replica count.",
    ),
    CheckSpec(
        "probes-readiness",
        "workload",
        check_probes_readiness,
        "major",
        None,
        "Every rollout sends production traffic to pods that are not yet "
        "serving, and a broken new version is never detected as broken.",
    ),
    CheckSpec(
        "probes-liveness",
        "workload",
        check_probes_liveness,
        "minor",
        None,
        "A wedged process is never restarted automatically; recovery "
        "requires a human.",
    ),
    CheckSpec(
        "single-replica",
        "workload",
        check_single_replica,
        "minor",
        None,
        "Zero-downtime is impossible: every rollout, node drain, and node "
        "repair is a full outage for this service.",
    ),
    CheckSpec(
        "schedule-never-succeeds",
        "cluster",
        check_schedule_never_succeeds,
        "major",
        None,
        "Whatever this schedule exists to do has not been done since its last "
        "successful run, and nothing reports that on its own: the CronJob is "
        "still listed, still enabled, and still firing on time.",
    ),
    CheckSpec(
        "rollout-drops-traffic",
        "workload",
        check_rollout_drops_traffic,
        "major",
        None,
        "Every rollout, node drain, and preemption resets the connections in "
        "flight to the terminating pod: the container is sent SIGTERM while "
        "the endpoint removal is still propagating, so requests arrive at a "
        "process that has already begun shutting down.",
    ),
    CheckSpec(
        "strategy-causes-downtime",
        "workload",
        check_strategy_causes_downtime,
        "major",
        None,
        "The update strategy permits every replica to be down at once, so a "
        "rollout is a full outage lasting until the first replacement pod "
        "passes its readiness probe -- an image pull plus a cold start.",
    ),
    CheckSpec(
        "cronjob-runs-overlap",
        "cluster",
        check_cronjob_runs_overlap,
        "major",
        None,
        "Runs of this schedule are piling up on each other: each period starts "
        "another copy without the last one having finished, so the load on "
        "whatever the job writes to grows until something there gives out.",
    ),
    CheckSpec(
        "service-selects-nothing",
        "cluster",
        check_service_selects_nothing,
        "major",
        None,
        "This Service resolves to no pod, so every caller that reaches it -- by "
        "DNS name, by cluster IP, or through whatever is pointed at its "
        "external address -- has its connection refused. The Service object "
        "itself stays healthy, which is why nothing has reported this.",
    ),
    CheckSpec(
        "service-port-unresolved",
        "cluster",
        check_service_port_unresolved,
        "major",
        None,
        "This Service asks for a port by a name none of its pods declare, so "
        "the endpoint controller left that port out and the port refuses. The "
        "pods are up and the EndpointSlices list their addresses, while kubectl "
        "get endpoints lists them only under the Service's ports that do "
        "resolve, none on a one-port Service, so reading the addresses does not "
        "lead to the port name.",
    ),
    CheckSpec(
        "liveness-preempts-readiness",
        "workload",
        check_liveness_preempts_readiness,
        "major",
        None,
        _IMPACT_LIVENESS_PREEMPTS,
    ),
    CheckSpec(
        "spread-not-achieved",
        "workload",
        check_spread_not_achieved,
        # `major`, where §3.8's hypothetical is `minor`: this one has already
        # happened. The replicas are on one node now, so the workload has the
        # availability of a single pod whatever its replica count says.
        "major",
        None,
        _IMPACT_SPREAD_NOT_ACHIEVED,
    ),
    CheckSpec(
        "prestop-outlives-grace",
        "workload",
        check_prestop_outlives_grace,
        # `minor`: the hook's wait still covers §3.13's endpoint race where
        # the grace period outlasts propagation, and what is lost is the
        # process's drain after SIGTERM, cut to the kubelet's two-second
        # minimum window. A process that stops within two seconds loses
        # nothing, and this audit cannot tell how long one needs.
        "minor",
        None,
        _IMPACT_PRESTOP_TRUNCATED,
    ),
    CheckSpec(
        "rwo-claim-contended",
        "workload",
        check_rwo_claim_contended,
        # `major` on both arms, and the hit carries the Impact that says which
        # one. Not `critical`: nothing is down. The rollout arm leaves the old
        # pod serving indefinitely and the replica arm leaves one pod serving,
        # so in both the workload answers requests while being unable to change
        # or to grow. Not `minor` either -- a Deployment that cannot take an
        # update is one no patch reaches, and it says nothing about it.
        "major",
        None,
        # Overridden per hit; kept here because `CheckSpec` requires one and a
        # placeholder would ship if an arm ever forgot its own.
        _IMPACT_RWO_ROLLOUT_DEADLOCK,
    ),
    CheckSpec(
        "untargeted-compute-class-workload",
        "workload",
        check_untargeted_compute_class_workload,
        "major",
        None,
        _IMPACT_UNTARGETED_COMPUTE_CLASS,
    ),
    CheckSpec(
        HPA_AGGRESSIVE_SCALEDOWN_SLUG,
        CHECK_KIND_CLUSTER,
        check_hpa_aggressive_scaledown,
        SEVERITY_MAJOR,
        None,
        IMPACT_HPA_AGGRESSIVE_SCALEDOWN,
    ),
    CheckSpec(
        INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG,
        "cluster",
        check_ingress_gateway_healthcheck_mismatch,
        "major",
        None,
        _IMPACT_INGRESS_GATEWAY_HEALTHCHECK_MISMATCH,
    ),
    CheckSpec(
        NETWORK_DAEMONSET_MISSING_TOLERATION_SLUG,
        CHECK_KIND_CLUSTER,
        check_network_daemonset_missing_toleration,
        SEVERITY_MAJOR,
        None,
        IMPACT_NETWORK_DAEMONSET_MISSING_TOLERATION,
    ),
    CheckSpec(
        IMAGE_PULL_FAILING_SLUG,
        "workload",
        check_image_pull_failing,
        SEVERITY_MAJOR,
        None,
        _IMPACT_IMAGE_PULL_FAILING,
    ),
    CheckSpec(
        APISERVER_CONFIGMAP_LEASE_WRITE_STORM_SLUG,
        "workload",
        check_apiserver_configmap_lease_write_storm,
        SEVERITY_MAJOR,
        None,
        _IMPACT_APISERVER_CONFIGMAP_LEASE_WRITE_STORM,
    ),
    CheckSpec(
        MISSING_EPHEMERAL_STORAGE_LIMIT_SLUG,
        CHECK_KIND_WORKLOAD,
        check_missing_ephemeral_storage_limit,
        SEVERITY_MINOR,
        None,
        _IMPACT_EPHEMERAL_STORAGE_UNBOUNDED,
    ),
    CheckSpec(
        BOOT_DISK_LOG_THROUGHPUT_SLUG,
        CHECK_KIND_CLUSTER,
        check_boot_disk_log_throughput,
        SEVERITY_MAJOR,
        None,
        _IMPACT_BOOT_DISK_THROUGHPUT,
    ),
    CheckSpec(
        OBSERVABILITY_AGENT_OOM_SLUG,
        CHECK_KIND_CLUSTER,
        check_observability_agent_oom_or_crashloop,
        SEVERITY_MAJOR,
        None,
        _IMPACT_OBSERVABILITY_OOM_CRASHLOOP,
    ),
    CheckSpec(
        FLUENTBIT_CPU_THROTTLING_SLUG,
        CHECK_KIND_CLUSTER,
        check_fluentbit_cpu_throttling_backpressure,
        SEVERITY_MAJOR,  # overridden per hit: minor when 80%-89% on a single pod
        None,
        _IMPACT_FLUENTBIT_CPU_THROTTLING,
    ),
    CheckSpec(
        HOSTPATH_MOUNT_PROPAGATION_SLUG,
        CHECK_KIND_WORKLOAD,
        check_hostpath_mount_propagation,
        SEVERITY_MINOR,
        None,
        _IMPACT_HOSTPATH_MOUNT_PROPAGATION_HOST_TO_CONTAINER,
    ),
    CheckSpec(
        PID_EXHAUSTION_SLUG,
        CHECK_KIND_WORKLOAD,
        check_pid_exhaustion,
        SEVERITY_MINOR,
        None,
        _IMPACT_PID_EXHAUSTION,
    ),
    CheckSpec(
        HEAVY_LIST_CALLER_SLUG,
        CHECK_KIND_CLUSTER,
        check_heavy_list_caller,
        SEVERITY_MINOR,
        None,
        _IMPACT_HEAVY_LIST_CALLER,
    ),
)

def _condition(item: dict, condition_type: str) -> dict | None:
    """One typed condition off an object's `status.conditions`, if it has one."""
    status = item.get("status")
    conditions = status.get("conditions") if isinstance(status, dict) else None
    for condition in conditions or []:
        if isinstance(condition, dict) and condition.get("type") == condition_type:
            return condition
    return None


def _condition_why(condition: dict) -> str:
    reason = str(condition.get("reason") or "").strip()
    message = str(condition.get("message") or "").strip()
    why = f"{reason}: {message}" if reason and message else (reason or message or "no reason given")
    return " ".join(why.split())[:MAX_CONFIGSYNC_MESSAGE_CHARS]


def _configsync_stage_errors(item: dict, ref: str) -> list[dict]:
    """The error list an `errorSourceRefs` entry such as `status.source.errors` names."""
    node: object = item
    for part in str(ref).split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return [e for e in node if isinstance(e, dict)] if isinstance(node, list) else []


def _configsync_oom_loop(pods: list, kind: str, name: str, namespace: str, now_s: float) -> str:
    """Why this sync object's reconciler is down for memory, or "".

    The pod is the one signal that held at every moment of a live loop. The
    sync object flipped: each restart made the Deployment available for a
    moment, `Reconciling` went False, and the next kill started it again.

    Only the container that applies the repository is read. Another container
    of the pod in the same loop is not this finding: whether the repository is
    still applied then was not tested. The words carry no count and no time:
    both move at every kill, and the ledger compares an excerpt byte for byte
    to tell a finding that changed from one that did not.
    """
    for pod in pods:
        if not isinstance(pod, dict):
            continue
        # A pod that ended (phase Failed, left beside its replacement) is not
        # the reconciler any more; a container in a restart loop keeps its pod
        # in phase Running.
        if not _is_live_pod({"phase": (pod.get("status") or {}).get("phase")}):
            continue
        labels = (pod.get("metadata") or {}).get("labels") or {}
        if (
            labels.get(CONFIGSYNC_SYNC_KIND_LABEL) != kind
            or labels.get(CONFIGSYNC_SYNC_NAME_LABEL) != name
            or labels.get(CONFIGSYNC_SYNC_NAMESPACE_LABEL) != namespace
        ):
            continue
        for status in (pod.get("status") or {}).get("containerStatuses") or []:
            if not isinstance(status, dict) or status.get("name") != CONFIGSYNC_RECONCILER_CONTAINER:
                continue
            restarts = status.get("restartCount") or 0
            for state_key in ("state", "lastState"):
                killed = ((status.get(state_key) or {}).get("terminated")) or {}
                if killed.get("reason") != CONFIGSYNC_OOM_REASON:
                    continue
                finished = _rfc3339(str(killed.get("finishedAt") or ""))
                if finished is None or now_s - finished > CONFIGSYNC_OOM_RECENT_SECONDS:
                    continue
                if restarts < CONFIGSYNC_OOM_MIN_RESTARTS:
                    continue
                return (
                    f"its reconciler container `{CONFIGSYNC_RECONCILER_CONTAINER}` was killed for memory "
                    f"({CONFIGSYNC_OOM_REASON}) and has restarted more than once "
                    f"(pod {(pod.get('metadata') or {}).get('name', '')})"
                )
    return ""


def _configsync_deployment_down(item: dict, now_s: float) -> str:
    """Why this sync object's reconciler Deployment has no available replica, or "".

    The age is the age of the condition: the time `Reconciling` last became
    True. A reason that changed to `Deployment` later does not restart it, so
    the rollout that repairs a reconciler that was down for longer than the
    wait is still named until `Reconciling` goes False.
    """
    reconciling = _condition(item, CONFIGSYNC_RECONCILING_CONDITION)
    if (
        reconciling is None
        or str(reconciling.get("status")) != "True"
        or reconciling.get("reason") != CONFIGSYNC_DEPLOYMENT_REASON
    ):
        return ""
    since = _rfc3339(str(reconciling.get("lastTransitionTime") or ""))
    if since is None or now_s - since < CONFIGSYNC_DEPLOYMENT_WAIT_SECONDS:
        return ""
    # The time, not the age: an age would change the excerpt on every run.
    return f"its reconciler has not come up since {reconciling.get('lastTransitionTime')} ({_condition_why(reconciling)})"


def check_configsync_reconciler_stalled(context: dict, *, now: datetime.datetime | None = None) -> list[dict]:
    """Cluster-scoped: Config Sync RootSync and RepoSync objects whose
    reconciler has stopped applying the repository.

    §2.12 covers Config Connector, the controller that turns the repository
    into GCP state. This covers Config Sync, the one that turns it into
    cluster state, which nothing else in the skill reads either: a stalled
    RootSync drifts the cluster from Git while every `manifest` remediation
    this audit opens against that cluster merges and applies nothing.

    Four signals. `Stalled=True` is the reconciler-manager saying it cannot
    create or run the reconciler: Config Sync writes it when the reconciler's
    Deployment has made no progress for ten minutes (read live for a pod that
    could not be scheduled) or the spec is invalid. A `Syncing` condition
    naming `errorSourceRefs` is the reconciler saying the current commit
    failed to fetch, render or apply, and the stage it names holds the error
    line. The stage summaries are not read on their own: they keep the
    previous commit's errors until the next stage overwrites them, and a
    render in progress writes a transient error there that clears by itself,
    so a count over them fires on a fix in flight.

    The other two cover a reconciler that is down and did not read `Stalled`
    in the live tests (Config Sync v1.25.2, loops of up to 23 minutes): the
    Deployment of a reconciler killed for memory at every start kept
    `Progressing` True through the loop, and the object read `Reconciling`
    True or, between two kills, False. Its pod says what the object does not
    (`_configsync_oom_loop`). A reconciler that has not come up at all holds
    `Reconciling=True` with the reason `Deployment`
    (`_configsync_deployment_down`). `Reconciling=True` for any other reason,
    or for less than the wait, is not a finding: it is the state of every
    first sync.

    Both ages are measured from the moment the check runs, which is after the
    stream's last read of the cluster and so later than the read of the pods
    by the time those reads took.
    """
    now_s = (now if now is not None else datetime.datetime.now(datetime.timezone.utc)).timestamp()
    pods = context.get("configsync_reconciler_pods") or []
    hits = []
    for item in context.get("configsync_objects") or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        kind = str(item.get("kind") or "")
        name = str(meta.get("name") or "")
        if not kind or not name:
            continue
        why = ""
        stalled = _condition(item, CONFIGSYNC_STALLED_CONDITION)
        syncing = _condition(item, CONFIGSYNC_SYNCING_CONDITION)
        if stalled is not None and str(stalled.get("status")) == "True":
            why = _condition_why(stalled)
        elif syncing is not None and syncing.get("errorSourceRefs"):
            refs = [str(r) for r in syncing["errorSourceRefs"] if r]
            errors = [e for ref in refs for e in _configsync_stage_errors(item, ref)]
            real = [e for e in errors if str(e.get("code")) not in CONFIGSYNC_TRANSIENT_ERROR_CODES]
            # Only transient errors is a render in flight, not a verdict: the
            # object gives no finding by this signal. The two rules below
            # read the reconciler itself and still apply.
            if real or not errors:
                first = next((str(e.get("errorMessage") or "").strip() for e in real if e.get("errorMessage")), "")
                why = _condition_why({"reason": syncing.get("reason"), "message": first or syncing.get("message")})
                if refs:
                    why = f"{why} (errors in {', '.join(refs)})"
        # Config Sync's own verdict leads the excerpt when there is one. A
        # reconciler that is down has none, so the excerpt says what was read:
        # the kill for memory first, which names a cause, then the age.
        lead = f"Config Sync reports {kind}/{name} is not applying its repository"
        if not why:
            lead = f"{kind}/{name} is not applying its repository"
            why = _configsync_oom_loop(pods, kind, name, str(meta.get("namespace") or ""), now_s)
        if not why:
            why = _configsync_deployment_down(item, now_s)
        if not why:
            continue
        hits.append(
            {
                "namespace": str(meta.get("namespace") or ""),
                "object": f"{kind}/{name}",
                "excerpt": f"{lead}: {why}",
            }
        )
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


_IMPACT_SERVICEENTRY_HOST_COLLISION = (
    "Istio never merges ServiceEntries declared in different namespaces. A sidecar in a "
    "namespace that can see two of them for one host uses its own namespace's entry when "
    "it has one, and otherwise whichever one Istio picks, so that namespace's traffic to "
    "the host follows a declaration neither owner chose for it. Calls can fail DNS "
    "resolution or reach the wrong address, and nothing on either entry reports it."
)


def _serviceentry_visibility(export_to: object, namespace: str) -> tuple[bool, frozenset[str]]:
    """`(public, namespaces)`: whether an entry is exported to every namespace,
    else the namespaces it is exported to. `~` exports to none."""
    values = [str(v) for v in export_to] if isinstance(export_to, list) else []
    if not values:
        return True, frozenset()
    if EXPORT_TO_PUBLIC in values:
        return True, frozenset()
    names = {namespace if v == EXPORT_TO_PRIVATE else v for v in values if v != EXPORT_TO_NONE}
    return False, frozenset(names)


def _canonical(value: object) -> str:
    """A field's value in a form two equal values always print the same."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _serviceentry_port_text(port: dict) -> str:
    """A port as a person reads it: `443/TLS https`, `443/TLS https->8443` with a
    target port. The name stays even with a protocol set: an endpoint's `ports`
    map is keyed by the service port's name, so a renamed port routes elsewhere."""
    text = f"{port.get('number', '?')}/{port.get('protocol') or 'unset'}"
    if port.get("name"):
        text += f" {port['name']}"
    if port.get("targetPort"):
        text += f"->{port['targetPort']}"
    return text


def _serviceentry_endpoint_text(endpoint: dict) -> str:
    """An endpoint as its address, then any other field as `key=value`."""
    extras = [f"{k}={_canonical(v)}" for k, v in sorted(endpoint.items()) if k != "address"]
    return str(endpoint.get("address") or "?") + (f" ({', '.join(extras)})" if extras else "")


def _serviceentry_fields(spec: dict) -> dict[str, str]:
    """What a sidecar routes by, one readable string per field, in a fixed order:
    every spec field but `hosts` and `exportTo`, which are what make two entries
    collide rather than how each routes. Two entries route the same when these
    are equal, and the excerpt names the fields where they are not. Lists whose
    order carries no meaning are sorted."""
    fields = {
        "location": str(spec.get("location") or "unset"),
        "resolution": str(spec.get("resolution") or "unset"),
        "ports": ", ".join(sorted(_serviceentry_port_text(p) for p in spec.get("ports") or [] if isinstance(p, dict))) or "none",
        "addresses": ", ".join(sorted(str(a) for a in spec.get("addresses") or [])) or "none",
        "endpoints": ", ".join(sorted(_serviceentry_endpoint_text(e) for e in spec.get("endpoints") or [] if isinstance(e, dict))) or "none",
        "subjectAltNames": ", ".join(sorted(str(n) for n in spec.get("subjectAltNames") or [])) or "none",
    }
    for key in sorted(k for k in spec if k not in fields and k not in ("hosts", "exportTo")):
        fields[key] = _canonical(spec[key])
    return fields


def _clipped(text: str) -> str:
    return text if len(text) <= MAX_SERVICEENTRY_VALUE_CHARS else text[: MAX_SERVICEENTRY_VALUE_CHARS - 1] + "…"


def _serviceentry_difference(seen: list[tuple[str, dict[str, str]]]) -> str:
    """The fields the seen entries disagree on, each value with the entries that
    carry it: `addresses 192.0.2.10 in team-a/x, 192.0.2.20 in team-b/y`. The
    number of fields, of values per field and of entries per value are capped,
    and each value is cut at MAX_SERVICEENTRY_VALUE_CHARS, so the sentence stays
    bounded."""
    keys = list(dict.fromkeys(k for _, fields in seen for k in fields))
    differing = [k for k in keys if len({fields.get(k, "unset") for _, fields in seen}) > 1]
    parts = []
    for key in differing[:MAX_SERVICEENTRY_NAMED]:
        by_value: dict[str, list[str]] = {}
        for ref, fields in seen:
            by_value.setdefault(fields.get(key, "unset"), []).append(ref)
        values = [f"{_clipped(value)} in {_named(sorted(refs))}" for value, refs in sorted(by_value.items())]
        parts.append(f"{key} {_named(values)}")
    more = len(differing) - len(parts)
    return "; ".join(parts) + (f"; and {more} more field(s)" if more > 0 else "")


def _named(values: list[str]) -> str:
    shown = ", ".join(values[:MAX_SERVICEENTRY_NAMED])
    rest = len(values) - MAX_SERVICEENTRY_NAMED
    return f"{shown} and {rest} more" if rest > 0 else shown


def check_serviceentry_host_collision(context: dict) -> list[dict]:
    """Cluster-scoped: one host declared by ServiceEntries in two or more
    namespaces, where some other namespace can see more than one of them.

    Istio builds each sidecar's view from the ServiceEntries exported to its
    namespace. When several namespaces export the same host there, the sidecar
    keeps its own namespace's entry if it has one, and otherwise the first one
    Istio meets (`pilot/pkg/model/sidecar.go`, `selectServices`); entries from
    different namespaces are never merged (`canMergeServices` requires one
    namespace). So a namespace whose own entry is exported to itself is fine,
    on that entry, and the defect is any other namespace that sees two: its
    traffic follows a declaration neither owner chose for it.

    Declarations are grouped by host first, so the work is linear in the
    entries read: one pass to group, then per host one pass over the
    namespaces each declaring namespace exports to. A namespace that declares
    the host twice is one declarer here, since Istio merges or orders those
    itself and the fix is one team's; that is not this check's question.
    Wildcard hosts are compared as strings: `*.example.com` beside
    `api.example.com` is Envoy's most-specific match, not a collision.
    """
    by_host: dict[str, dict[str, dict]] = {}
    for item in context.get("serviceentries") or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        namespace = str(meta.get("namespace") or "")
        name = str(meta.get("name") or "")
        if not namespace or not name:
            continue
        public, names = _serviceentry_visibility(spec.get("exportTo"), namespace)
        fields = _serviceentry_fields(spec)
        for host in {str(h).strip().lower() for h in spec.get("hosts") or [] if str(h).strip()}:
            declarer = by_host.setdefault(host, {}).setdefault(
                namespace, {"public": False, "names": set(), "items": []}
            )
            declarer["public"] = declarer["public"] or public
            declarer["names"] |= names
            declarer["items"].append((f"{namespace}/{name}", public, names, fields))

    hits = []
    for host, declarers in by_host.items():
        if len(declarers) < SERVICEENTRY_COLLISION_MINIMUM:
            continue
        # A declaring namespace is on its own entry only when that entry is
        # exported to it: one exported to `~`, or only to other namespaces,
        # leaves its own sidecars choosing among the others like anyone's.
        self_served = {ns for ns, d in declarers.items() if d["public"] or ns in d["names"]}
        public = sorted(ns for ns, d in declarers.items() if d["public"])
        # Every non-declaring namespace an explicit list names, with the
        # declarers visible to it: the public ones, plus each that lists it.
        seen_by: dict[str, set[str]] = {}
        for ns, d in declarers.items():
            for target in d["names"] - self_served:
                seen_by.setdefault(target, set(public)).add(ns)
        affected = sorted(t for t, seers in seen_by.items() if len(seers) >= SERVICEENTRY_COLLISION_MINIMUM)
        colliding: set[str] = set().union(*(seen_by[t] for t in affected)) if affected else set()
        if len(public) >= SERVICEENTRY_COLLISION_MINIMUM:
            colliding |= set(public)
        if not colliding:
            continue
        involved = sorted(colliding)
        # Only the entries a colliding viewer can see: a namespace's other
        # entry for the host, exported to `.` or to no affected namespace, is
        # not part of the collision and must not name it or move its severity.
        viewers = set(affected)
        seen = sorted(
            (ref, fields)
            for ns in involved
            for ref, entry_public, entry_names, fields in declarers[ns]["items"]
            if entry_public or entry_names & viewers
        )
        entries = [ref for ref, _ in seen]
        difference = _serviceentry_difference(seen)
        where = (
            "every namespace that declares none of them"
            if len(public) >= SERVICEENTRY_COLLISION_MINIMUM
            else f"namespace {_named(affected)}"
        )
        if difference:
            severity = SERVICEENTRY_SEVERITY_CONFLICTING
            detail = f"They differ in {difference}."
        else:
            severity = SERVICEENTRY_SEVERITY_IDENTICAL
            detail = "They are identical today, so routing does not change until one is edited."
        hits.append(
            {
                "namespace": "",
                "object": f"ServiceEntry host {host}",
                "severity": severity,
                # The fix comes before the difference: publication trims a long
                # excerpt from the end, and the SOP has the agent start from it.
                "excerpt": f"host {host} is declared by ServiceEntries in {len(involved)} namespaces "
                f"({_named(entries)}), and {where} sees more than one of them. "
                f"First fix to consider, if no namespace that declares none of them needs the host: set "
                f"exportTo: [\".\"] on {_named(entries)}, so each team keeps its own entry and no other "
                f"namespace sees two. {detail}",
            }
        )
    return sorted(hits, key=lambda h: h["object"])


# §2.18 `webhook-backend-unreachable`: a fail-closed admission webhook whose
# backend the API server cannot reach. The predicate is the upgrade readiness
# report's (`backend_problem` in the fleet-upgrade-verification skill: the
# Service is missing, has no port equal to the webhook's, or has no ready
# endpoint behind that port), imported from that skill's `scripts/`, which the
# image and the repository lay out beside this one (`patch_readiness.py` reaches
# the same directory for 3.11's reporter). The readiness report grades such a
# webhook only when its rules reach the upgrade's path; this check names every
# one, because a fail-closed webhook with a dead backend refuses every request
# its rules match today, and a config-management system is the first caller to
# find out. Both reads are best-effort, like `ccnp` above: a cluster whose
# identity cannot list webhook configurations keeps its other nineteen checks
# (or twenty when EndpointSlices alone fails), and any uncovered check reads
# `Undetermined` there.
WEBHOOK_DUMP_KINDS = "validatingwebhookconfigurations,mutatingwebhookconfigurations"
ENDPOINTSLICE_DUMP_KINDS = "endpointslices"
UPGRADE_READINESS_SCRIPTS = Path(__file__).resolve().parents[2] / "fleet-upgrade-verification" / "scripts"
UPGRADE_READINESS_MODULE = "upgrade_readiness"
# admissionregistration.k8s.io/v1 defaults `failurePolicy` to Fail: an absent
# field reads as Fail, as the API server reads it.
WEBHOOK_FAILURE_POLICY_FAIL = "Fail"
# The namespaces whose writes a dead fail-closed webhook hurts most, judged for
# severity: the platform's own controllers (`kube-system`) and the
# config-management system (Config Sync's `config-management-system`). A webhook
# whose `namespaceSelector` is absent, empty, or admits either is `critical`;
# one that reaches neither is `major`, a real outage for whatever it does gate.
# Each is judged on the Namespace object the read returned, or on the name label
# every namespace carries when the read returned none (`config-management-system`
# is absent on a cluster without Config Sync, and a selector on its name must
# still read the way it would once it exists).
WEBHOOK_SEVERITY_NAMESPACES = ("kube-system", "config-management-system")
WEBHOOK_SEVERITY_REACHES = "critical"
WEBHOOK_SEVERITY_OFF_PATH = "major"
NAMESPACE_NAME_LABEL = "kubernetes.io/metadata.name"
_GKE_COMPONENT_ANNOTATION = "components.gke.io/component-name"
_WEBHOOK_RULE_CORE_GROUP = "core"
_WEBHOOK_HIT_JOIN = " | "
_IMPACT_WEBHOOK_BACKEND_UNREACHABLE = (
    "This admission webhook fails closed and the API server cannot reach its backend, so "
    "every request its rules match is refused until the backend answers again. A "
    "config-management system or a controller that writes a matching object cannot apply, "
    "and the cluster drifts from its repository while every object reads healthy."
)


@functools.lru_cache(maxsize=1)
def _upgrade_readiness():
    """The fleet-upgrade-verification skill's readiness module, imported once from the
    `scripts/` directory beside this skill's. Imported on first use so this module's own
    import stays as it was; a missing sibling raises ImportError to the caller, which
    records the check as unevaluated rather than failing the cluster closed."""
    scripts_dir = str(UPGRADE_READINESS_SCRIPTS)
    if scripts_dir not in sys.path:
        sys.path.append(scripts_dir)
    return importlib.import_module(UPGRADE_READINESS_MODULE)


def _webhook_rules_text(rules: list[dict]) -> str:
    parts = []
    for rule in rules:
        groups = ",".join(g or _WEBHOOK_RULE_CORE_GROUP for g in rule.get("apiGroups") or ["*"])
        resources = ",".join(rule.get("resources") or ["*"])
        operations = "/".join(rule.get("operations") or ["*"])
        parts.append(f"{operations} {resources} in {groups}")
    return "; ".join(parts)


def _webhook_severity_namespaces(context: dict) -> dict[str, dict]:
    by_name: dict[str, dict] = {}
    for item in context.get("namespaces") or []:
        meta = item.get("metadata") or {}
        name = meta.get("name", "")
        by_name[name] = {**(meta.get("labels") or {}), NAMESPACE_NAME_LABEL: name}
    return {name: by_name.get(name, {NAMESPACE_NAME_LABEL: name}) for name in WEBHOOK_SEVERITY_NAMESPACES}


def check_webhook_backend_unreachable(context: dict) -> list[dict]:
    """Cluster-scoped: a fail-closed admission webhook whose backend the API server cannot reach.

    One hit per configuration, since the finding id is (check, cluster, namespace,
    object): the excerpt names each failing webhook of it, its backend problem, its
    rules, and whether its selector admits the severity namespaces. Skipped: a webhook
    with `failurePolicy: Ignore` (admission skips it in silence), one whose backend is
    a URL (its reachability is not readable from the cluster), one with no rules (the
    server never calls it), and a configuration carrying GKE's add-on label or
    component annotation (the universal suppressions, which the webhook configurations
    of GKE's own operators carry).
    """
    if WEBHOOK_BACKEND_UNREACHABLE_SLUG in (context.get("unevaluated") or {}):
        return []
    configurations = context.get("webhook_configurations") or []
    if not configurations:
        # Nothing to judge, and the one state the collector leaves when the
        # webhook read failed (the check is then unevaluated): import nothing.
        return []
    readiness = _upgrade_readiness()
    services = context.get("services") or []
    slices = context.get("endpointslices") or []
    severity_labels = _webhook_severity_namespaces(context)
    hits = []
    for config in configurations:
        meta = config.get("metadata") or {}
        if _ADDON_MANAGER_MODE_LABEL in (meta.get("labels") or {}):
            continue
        if (meta.get("annotations") or {}).get(_GKE_COMPONENT_ANNOTATION):
            continue
        lines, reaches = [], False
        for hook in config.get("webhooks") or []:
            if not isinstance(hook, dict):
                continue
            if hook.get("failurePolicy", WEBHOOK_FAILURE_POLICY_FAIL) != WEBHOOK_FAILURE_POLICY_FAIL:
                continue
            rules = [rule for rule in hook.get("rules") or [] if isinstance(rule, dict)]
            if not rules:
                continue
            service_ref = (hook.get("clientConfig") or {}).get("service")
            if not isinstance(service_ref, dict):
                continue
            problem = readiness.backend_problem(service_ref, services, slices)
            if problem is None:
                continue
            admitted = [ns for ns, labels in severity_labels.items() if readiness.namespace_selector_reaches(hook, labels)]
            reaches = reaches or bool(admitted)
            reach = (
                f"its namespaceSelector admits {', '.join(admitted)}"
                if admitted
                else f"its namespaceSelector admits neither {' nor '.join(WEBHOOK_SEVERITY_NAMESPACES)}"
            )
            lines.append(
                f"{hook.get('name', '')}: failurePolicy Fail and {problem}; rules: {_webhook_rules_text(rules)}; {reach}"
            )
        if not lines:
            continue
        hits.append(
            {
                "namespace": "",
                "object": f"{config.get('kind', '')}/{meta.get('name', '')}",
                "excerpt": _WEBHOOK_HIT_JOIN.join(lines),
                "severity": WEBHOOK_SEVERITY_REACHES if reaches else WEBHOOK_SEVERITY_OFF_PATH,
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return hits


def _der_read_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Read one ASN.1 DER `(tag, content, next_offset)` tuple at `offset`."""
    if offset < 0 or offset >= len(data):
        raise ValueError("DER offset past end of buffer")
    tag = data[offset]
    if (tag & DER_HIGH_TAG_NUMBER_MASK) == DER_HIGH_TAG_NUMBER_MASK:
        raise ValueError("unsupported high-tag-number DER tag")
    offset += 1
    if offset >= len(data):
        raise ValueError("truncated DER length")
    first_len = data[offset]
    offset += 1
    if first_len < DER_LONG_LENGTH_FLAG:
        length = first_len
    else:
        num_octets = first_len & DER_LONG_LENGTH_MASK
        if (
            num_octets == 0
            or num_octets > DER_MAX_LENGTH_OCTETS
            or offset + num_octets > len(data)
            or data[offset] == 0
        ):
            raise ValueError("invalid DER multi-octet length")
        length = int.from_bytes(data[offset : offset + num_octets], BIG_ENDIAN)
        if length < DER_LONG_LENGTH_FLAG:
            raise ValueError("non-minimal DER length encoding")
        offset += num_octets
    end = offset + length
    if end > len(data):
        raise ValueError("DER element extends past buffer")
    return tag, data[offset:end], end


def _parse_asn1_time(tag: int, raw: bytes) -> datetime.datetime:
    """Parse RFC 5280 §4.1.2.5 `UTCTime` (`0x17`) or `GeneralizedTime` (`0x18`) to UTC."""
    try:
        text = raw.decode(ASCII_ENCODING)
    except UnicodeDecodeError as exc:
        raise ValueError("non-ASCII ASN.1 time") from exc
    frac = None
    if tag == DER_TAG_UTC_TIME:
        match = ASN1_UTC_TIME_RE.match(text)
        if not match:
            raise ValueError("malformed ASN.1 UTCTime")
        yy_str, month, day, hour, minute, second, tz_str = match.groups()
        yy = int(yy_str)
        year = (ASN1_UTC_CENTURY_1900 if yy >= ASN1_UTC_PIVOT_YEAR else ASN1_UTC_CENTURY_2000) + yy
    elif tag == DER_TAG_GENERALIZED_TIME:
        match = ASN1_GENERALIZED_TIME_RE.match(text)
        if not match:
            raise ValueError("malformed ASN.1 GeneralizedTime")
        yyyy_str, month, day, hour, minute, second, frac, tz_str = match.groups()
        year = int(yyyy_str)
    else:
        raise ValueError(f"unexpected ASN.1 Time tag 0x{tag:02x}")
    if tz_str == ASN1_UTC_Z:
        tz = datetime.timezone.utc
    else:
        sign = -1 if tz_str[0] == ASN1_MINUS_SIGN else 1
        tz_hours = int(tz_str[1:ASN1_OFFSET_HOURS_END])
        tz_minutes = int(tz_str[ASN1_OFFSET_HOURS_END:])
        if tz_hours >= HOURS_PER_DAY or tz_minutes >= MINUTES_PER_HOUR:
            raise ValueError("invalid ASN.1 timezone offset")
        tz = datetime.timezone(datetime.timedelta(hours=sign * tz_hours, minutes=sign * tz_minutes))
    microsecond = int((frac + "0" * MICROSECOND_DIGITS)[:MICROSECOND_DIGITS]) if frac else 0
    dt = datetime.datetime(
        year, int(month), int(day), int(hour), int(minute), int(second or 0), microsecond, tzinfo=tz
    )
    try:
        return dt.astimezone(datetime.timezone.utc)
    except OverflowError as exc:
        raise ValueError("ASN.1 time out of UTC range") from exc


def _x509_not_after_utc(der: bytes) -> datetime.datetime:
    """Extract `TBSCertificate.validity.notAfter` from a DER-encoded X.509 certificate."""
    tag, cert_body, end = _der_read_tlv(der, 0)
    if tag != DER_TAG_SEQUENCE or end != len(der):
        raise ValueError("not a DER Certificate SEQUENCE")
    tag, tbs_body, _ = _der_read_tlv(cert_body, 0)
    if tag != DER_TAG_SEQUENCE:
        raise ValueError("missing TBSCertificate SEQUENCE")
    pos = 0
    tag, _, pos = _der_read_tlv(tbs_body, pos)
    if tag == DER_TAG_EXPLICIT_VERSION:
        tag, _, pos = _der_read_tlv(tbs_body, pos)
    if tag != DER_TAG_INTEGER:
        raise ValueError("missing CertificateSerialNumber INTEGER")
    tag, _, pos = _der_read_tlv(tbs_body, pos)
    if tag != DER_TAG_SEQUENCE:
        raise ValueError("missing signature AlgorithmIdentifier SEQUENCE")
    tag, _, pos = _der_read_tlv(tbs_body, pos)
    if tag != DER_TAG_SEQUENCE:
        raise ValueError("missing issuer Name SEQUENCE")
    tag, validity_body, _ = _der_read_tlv(tbs_body, pos)
    if tag != DER_TAG_SEQUENCE:
        raise ValueError("missing Validity SEQUENCE")
    nb_tag, nb_raw, vpos = _der_read_tlv(validity_body, 0)
    _parse_asn1_time(nb_tag, nb_raw)
    na_tag, na_raw, vend = _der_read_tlv(validity_body, vpos)
    if vend != len(validity_body):
        raise ValueError("unexpected trailing bytes in Validity")
    return _parse_asn1_time(na_tag, na_raw)


def _ca_bundle_not_afters(ca_bundle_b64: object) -> list[datetime.datetime]:
    """All valid PEM X.509 `notAfter` timestamps decoded from a base64 `clientConfig.caBundle`."""
    if not isinstance(ca_bundle_b64, str):
        return []
    compact = "".join(ca_bundle_b64.split())
    if not compact:
        return []
    try:
        pem_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return []
    pem_text = pem_bytes.decode(LATIN1_ENCODING)
    expiries: list[datetime.datetime] = []
    for chunk in pem_text.split(PEM_CERT_BEGIN_MARKER)[1:]:
        if PEM_CERT_END_MARKER not in chunk:
            continue
        body, _, _ = chunk.partition(PEM_CERT_END_MARKER)
        block_b64 = "".join(body.split())
        if not block_b64:
            continue
        try:
            der = base64.b64decode(block_b64, validate=True)
            expiries.append(_x509_not_after_utc(der))
        except (binascii.Error, ValueError):
            continue
    return expiries


def check_webhook_ca_bundle_expired(
    context: dict,
    *,
    now: datetime.datetime | None = None,
) -> list[dict]:
    """Cluster-scoped (§2.20): an admission webhook whose CA bundle certificate has expired
    or expires within 30 days.

    `kube-apiserver` loads every PEM certificate in `clientConfig.caBundle` into one X.509
    root pool (`x509.CertPool.AppendCertsFromPEM`), so a rotation bundle carrying an
    expired CA beside a newly injected valid CA still verifies serving certificates signed
    by the active CA. A webhook is flagged when its `caBundle` parses to at least one
    certificate and `max(notAfter)` across the bundle is in the past or within 30 days.
    """
    if WEBHOOK_CA_BUNDLE_EXPIRED_SLUG in (context.get("unevaluated") or {}):
        return []
    configurations = context.get("webhook_configurations") or []
    if not configurations:
        return []
    eval_now = (
        now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    ).astimezone(datetime.timezone.utc)
    horizon = eval_now + datetime.timedelta(days=WEBHOOK_CA_EXPIRY_WARNING_DAYS)
    severity_labels = _webhook_severity_namespaces(context)
    hits: list[dict] = []
    for config in configurations:
        if not isinstance(config, dict):
            continue
        meta = config.get("metadata") or {}
        if _ADDON_MANAGER_MODE_LABEL in (meta.get("labels") or {}):
            continue
        if (meta.get("annotations") or {}).get(_GKE_COMPONENT_ANNOTATION):
            continue
        lines: list[str] = []
        has_fail_reaching_sys = False
        has_fail_expired = False
        has_fail_expiring = False
        has_ignore_expired = False
        for hook in config.get("webhooks") or []:
            if not isinstance(hook, dict):
                continue
            rules = [rule for rule in hook.get("rules") or [] if isinstance(rule, dict)]
            if not rules:
                continue
            client_cfg = hook.get("clientConfig")
            if not isinstance(client_cfg, dict):
                continue
            expiries = _ca_bundle_not_afters(client_cfg.get("caBundle"))
            if not expiries:
                continue
            latest_not_after = max(expiries)
            if latest_not_after > horizon:
                continue
            is_expired = latest_not_after < eval_now
            stamp = latest_not_after.strftime(WEBHOOK_CA_TIMESTAMP_FORMAT)
            if is_expired:
                days_ago = int((eval_now - latest_not_after).total_seconds() // SECONDS_PER_DAY)
                ca_problem = (
                    f"all {len(expiries)} caBundle certificates expired (latest notAfter {stamp}, {days_ago}d ago)"
                    if len(expiries) > 1
                    else f"caBundle notAfter {stamp} passed ({days_ago}d ago)"
                )
            else:
                days_left = int((latest_not_after - eval_now).total_seconds() // SECONDS_PER_DAY)
                ca_problem = (
                    f"caBundle ({len(expiries)} certificates) latest notAfter {stamp} is within "
                    f"{WEBHOOK_CA_EXPIRY_WARNING_DAYS}d ({days_left}d remaining)"
                    if len(expiries) > 1
                    else f"caBundle notAfter {stamp} is within {WEBHOOK_CA_EXPIRY_WARNING_DAYS}d ({days_left}d remaining)"
                )
            policy = hook.get("failurePolicy") or WEBHOOK_FAILURE_POLICY_FAIL
            if policy == WEBHOOK_FAILURE_POLICY_FAIL:
                raw_selector = hook.get("namespaceSelector")
                selector = raw_selector if isinstance(raw_selector, dict) else {}
                admitted = [
                    ns for ns, labels in severity_labels.items() if selector_matches(selector, labels)
                ]
                if admitted:
                    has_fail_reaching_sys = True
                if is_expired:
                    has_fail_expired = True
                else:
                    has_fail_expiring = True
                reach = (
                    f"its namespaceSelector admits {', '.join(admitted)}"
                    if admitted
                    else f"its namespaceSelector admits neither {' nor '.join(WEBHOOK_SEVERITY_NAMESPACES)}"
                )
                lines.append(
                    f"{hook.get('name', '')}: failurePolicy Fail and {ca_problem}; rules: {_webhook_rules_text(rules)}; {reach}"
                )
            else:
                if is_expired:
                    has_ignore_expired = True
                lines.append(
                    f"{hook.get('name', '')}: failurePolicy {policy} and {ca_problem}; rules: {_webhook_rules_text(rules)}"
                )
        if not lines:
            continue
        if has_fail_reaching_sys:
            severity = WEBHOOK_SEVERITY_REACHES
        elif has_fail_expired or has_fail_expiring or has_ignore_expired:
            severity = WEBHOOK_SEVERITY_OFF_PATH
        else:
            severity = WEBHOOK_SEVERITY_CA_IGNORE_EXPIRING
        if has_fail_expired:
            impact = _IMPACT_WEBHOOK_CA_FAIL_EXPIRED
        elif has_fail_expiring:
            impact = _IMPACT_WEBHOOK_CA_FAIL_EXPIRING
        elif has_ignore_expired:
            impact = _IMPACT_WEBHOOK_CA_IGNORE_EXPIRED
        else:
            impact = _IMPACT_WEBHOOK_CA_IGNORE_EXPIRING
        hits.append(
            {
                "namespace": "",
                "object": f"{config.get('kind', '')}/{meta.get('name', '')}",
                "excerpt": _WEBHOOK_HIT_JOIN.join(lines),
                "severity": severity,
                "impact": impact,
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return hits


# §2.21 `wi-gsa-iam-binding-unverifiable` (arm A): on a cluster with Workload
def _classify_wi_project_describe(proj_run: Run) -> str:
    """Classify a `gcloud projects describe` `Run` as readable, refused, or unread.

    Only an explicit target-project refusal (`PERMISSION_DENIED`, `NOT_FOUND`,
    or `INVALID_ARGUMENT` / `Bad Request` on the project ID, without consumer
    `SERVICE_DISABLED`, `USER_PROJECT_DENIED`, or insufficient auth scopes)
    establishes Arm A. Any timeout, spawn failure, policy/session-cap refusal,
    credential-broker error, auth refresh failure, consumer/quota-project error,
    429/5xx, or unrecognized stderr leaves the project unread (`Undetermined`).
    """
    if proj_run.rc == 0:
        return WI_PROJECT_READABLE
    if proj_run.rc < 0 or proj_run.rc in (
        TIMEOUT_RC,
        credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED,
    ):
        return WI_PROJECT_UNREAD
    stderr = str(proj_run.stderr or "").strip()
    if not stderr:
        return WI_PROJECT_UNREAD
    if any(code in stderr for code in credential_proxy_client.POLICY_BLOCKED_CODES):
        return WI_PROJECT_UNREAD
    if any(marker in stderr for marker in API_DISABLED_MARKERS):
        return WI_PROJECT_UNREAD
    if any(pattern.search(stderr) for pattern in WI_PROJECT_UNREAD_PATTERNS):
        return WI_PROJECT_UNREAD
    if any(pattern.search(stderr) for pattern in WI_PROJECT_REFUSAL_PATTERNS):
        return WI_PROJECT_REFUSED
    return WI_PROJECT_UNREAD


class _WiProjectDescribeCache:
    """Deduplicates `gcloud projects describe <project>` across a collector sweep."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        self._results: dict[str, Run] = {}

    def describe(self, gsa_project: str, *, run: RunFn) -> tuple[str, Run]:
        argv = [
            *PROJECT_DESCRIBE_ARGV,
            gsa_project,
            WI_PROJECT_DESCRIBE_FORMAT_FLAG,
            WI_PROJECT_DESCRIBE_FORMAT,
        ]
        cmd_text = shlex.join(argv)
        while True:
            with self._lock:
                cached = self._results.get(gsa_project)
                if cached is not None:
                    return cmd_text, cached
                waiter = self._inflight.get(gsa_project)
                if waiter is None:
                    waiter = threading.Event()
                    self._inflight[gsa_project] = waiter
                    owner = True
                else:
                    owner = False
            if not owner:
                waiter.wait()
                continue
            cacheable = False
            result: Run | None = None
            try:
                result = run(argv)
                verdict = _classify_wi_project_describe(result)
                cacheable = verdict != WI_PROJECT_UNREAD or result.rc == TIMEOUT_RC
            finally:
                with self._lock:
                    if cacheable and result is not None:
                        self._results[gsa_project] = result
                    self._inflight.pop(gsa_project, None)
                    waiter.set()
            return cmd_text, result


def _wi_gsa_project(gsa_email: str) -> str:
    """The GCP project id or number `gsa_email` belongs to, or `""` when none."""
    email = str(gsa_email or "").strip()
    if not email:
        return ""
    iam_match = WI_GSA_IAM_DOMAIN_RE.match(email)
    if iam_match:
        project = iam_match.group(1).lower()
        if (
            len(project) > WI_MAX_PROJECT_ID_CHARS
            or project.startswith(WI_GOOGLE_MANAGED_PROJECT_PREFIX)
            or project in WI_GOOGLE_MANAGED_PROJECTS
        ):
            return ""
        return project
    compute_match = WI_GSA_COMPUTE_DEFAULT_RE.match(email)
    if compute_match:
        return compute_match.group(1)
    appspot_match = WI_GSA_APPSPOT_DEFAULT_RE.match(email)
    if appspot_match:
        project = appspot_match.group(1).lower()
        return project if len(project) <= WI_MAX_PROJECT_ID_CHARS else ""
    return ""


def _in_scope_annotated_serviceaccounts(
    serviceaccounts: list[dict],
) -> list[tuple[dict, str, str, str, str]]:
    """In-scope ServiceAccounts carrying a Workload Identity GSA annotation."""
    annotated: list[tuple[dict, str, str, str, str]] = []
    for item in serviceaccounts or []:
        meta = item.get("metadata") or {}
        ns = str(meta.get("namespace") or "")
        sa_name = str(meta.get("name") or "")
        if not ns or not sa_name or _is_system_namespace(ns):
            continue
        if _ADDON_MANAGER_MODE_LABEL in (meta.get("labels") or {}):
            continue
        annotations = meta.get("annotations") or {}
        if annotations.get(_GKE_COMPONENT_ANNOTATION):
            continue
        gsa_email = str(annotations.get(WI_GSA_ANNOTATION) or "").strip()
        gsa_project = _wi_gsa_project(gsa_email)
        if not gsa_project:
            continue
        annotated.append((meta, ns, sa_name, gsa_email, gsa_project))
    return annotated


def check_wi_gsa_iam_binding_unverifiable(context: dict) -> list[dict]:
    """§2.21 (arm A): a ServiceAccount naming a GSA in a project this install cannot read."""
    workload_pool = _workload_pool(context)
    if not workload_pool:
        return []
    project_runs = context.get(WI_PROJECT_RUNS_KEY) or {}
    if not project_runs:
        return []
    sa_cmd = str(context.get(WI_SA_COMMAND_KEY) or "").strip()
    hits = []
    for meta, ns, sa_name, gsa_email, gsa_project in _in_scope_annotated_serviceaccounts(
        context.get("serviceaccounts") or []
    ):
        entry = project_runs.get(gsa_project)
        if entry is None:
            continue
        cmd_text, proj_run = entry
        if _classify_wi_project_describe(proj_run) != WI_PROJECT_REFUSED:
            continue
        hits.append(
            {
                "namespace": ns,
                "object": f"{WI_SERVICEACCOUNT_KIND}/{sa_name}",
                "command": f"{sa_cmd}{WI_COMMAND_JOIN}{cmd_text}" if sa_cmd else cmd_text,
                "excerpt": (
                    f"{WI_GSA_ANNOTATION}={gsa_email}; `{cmd_text}` exited {proj_run.rc}, "
                    f"so this install cannot read project {gsa_project} or vouch that {gsa_email} "
                    f"grants {WI_IAM_ROLE} to serviceAccount:{workload_pool}[{ns}/{sa_name}]"
                ),
                "severity": WI_GSA_BINDING_SEVERITY,
                "impact": _IMPACT_WI_GSA_BINDING_MISSING,
                "reconciler": reconciler_of(meta),
                "release": release_of(meta),
            }
        )
    return sorted(hits, key=lambda h: (h["namespace"], h["object"]))


COMPLIANCE_CHECKS: tuple[CheckSpec, ...] = (
    CheckSpec(
        "privileged-container",
        "workload",
        check_privileged_container,
        "critical",
        None,
        "Container has full host device and kernel access; compromising this "
        "workload compromises the node.",
    ),
    CheckSpec(
        "host-namespace",
        "workload",
        check_host_namespace,
        "major",  # overridden per hit: critical for hostPID/hostIPC
        None,
        # Every hit composes its own from the flags actually set, so this is
        # unreachable in practice; it stays as the arm that carries the check's
        # own severity default rather than a fourth sentence nothing produces.
        _IMPACT_HOST_NETWORK,
    ),
    CheckSpec(
        "hostpath-mount",
        "workload",
        check_hostpath_mount,
        "major",  # overridden per hit: critical for a sensitive or writable path
        None,
        "Workload mounts a node filesystem path, giving it access to state "
        "belonging to the node and to other tenants' pods.",
    ),
    CheckSpec(
        "cluster-admin-binding",
        "cluster",
        check_cluster_admin_binding,
        "critical",  # overridden per hit: minor for an org-email Group
        None,
        "Subject holds unrestricted read/write on every resource in the "
        "cluster, including Secrets in every namespace.",
    ),
    CheckSpec(
        "wildcard-rbac",
        "cluster",
        check_wildcard_rbac,
        "critical",  # overridden per hit: major for a namespaced Role
        None,
        "Subject holds write access to every resource in this scope — enough "
        "to read Secrets in any namespace it covers and rewrite a workload "
        "into a privileged pod. Wildcarding the verbs and enumerating them "
        "reach the same ceiling.",
    ),
    CheckSpec(
        "netpol-missing",
        "cluster",
        check_netpol_missing,
        "major",  # overridden per hit: minor for allow-all-only
        None,
        "Every pod in this namespace accepts traffic from every pod in the "
        "cluster; a compromise anywhere reaches these workloads unimpeded.",
    ),
    CheckSpec(
        "default-sa-automount",
        "cluster",
        check_default_sa_automount,
        "major",
        None,
        # Not "a credential it does not use": the check reads the SA reference
        # and the automount flag, and neither says whether the workload calls
        # the API server. A finding that asserts an unobservable is one an owner
        # can refute from memory, and refuting a true finding on a false clause
        # is how a whole audit stops being read.
        "Workload mounts an API-server credential by default rather than by "
        "request, handing an attacker who lands in the container an "
        "authenticated foothold for free.",
    ),
    CheckSpec(
        "workload-identity-off",
        "cluster",
        check_workload_identity_off,
        "critical",
        None,
        "All pods on this cluster share the node service account's Google "
        "Cloud permissions; there is no per-workload IAM boundary.",
    ),
    CheckSpec(
        "legacy-metadata",
        "cluster",
        check_legacy_metadata,
        "critical",
        None,
        "Any pod on this node pool can read the node service account's "
        "access token from the legacy metadata endpoint and escalate to "
        "that identity's full Google Cloud permissions.",
    ),
    CheckSpec(
        "public-control-plane",
        "cluster",
        check_public_control_plane,
        "critical",
        None,
        # Both arms set their own, so this is unreachable in practice; it stays
        # as the IP-endpoint arm rather than a third sentence nothing produces.
        _IMPACT_PUBLIC_IP_ENDPOINT,
    ),
    CheckSpec(
        "podsecurity-gaps",
        "workload",
        check_podsecurity_gaps,
        "minor",
        None,
        "Containers miss the container-level settings the restricted Pod "
        "Security Standard requires: running as root, an unfiltered syscall "
        "surface, retained Linux capabilities, or privilege escalation left "
        "enabled. A runtime escape starts with capabilities to use rather "
        "than having to acquire them.",
    ),
    CheckSpec(
        "kcc-object-wedged",
        "cluster",
        check_kcc_object_wedged,
        "critical",
        None,
        # Overridden on the symptom-only arm; see check_kcc_object_wedged.
        "Config Connector has stopped applying this declaration. The GCP "
        "resource holds whatever state it drifted to, the repository says "
        "something else, and every pull request merged against this object -- "
        "including a remediation this audit proposes -- changes nothing on the "
        "cloud until the controller is unblocked.",
    ),
    CheckSpec(
        "image-floating-tag",
        "workload",
        check_image_floating_tag,
        "minor",  # overridden per hit: major where the live pods already disagree
        None,
        _IMPACT_IMAGE_FLOATING,
    ),
    CheckSpec(
        "unbound-sa-automount",
        "cluster",
        check_unbound_sa_automount,
        "major",
        None,
        _IMPACT_UNBOUND_SA_AUTOMOUNT,
    ),
    CheckSpec(
        "lb-world-open",
        "cluster",
        check_lb_world_open,
        "critical",
        None,
        _IMPACT_LB_WORLD_OPEN,
    ),
    CheckSpec(
        "anonymous-rbac-binding",
        "cluster",
        check_anonymous_rbac_binding,
        "critical",
        None,
        # Every hit carries its own, because the two arms grant to different
        # sets of callers and a sentence true of one is false of the other.
        # This is the anonymous arm's, which is the one a reader reaches for.
        _IMPACT_ANONYMOUS_RBAC_ANONYMOUS,
    ),
    CheckSpec(
        "configsync-reconciler-stalled",
        "cluster",
        check_configsync_reconciler_stalled,
        "critical",
        None,
        "Config Sync has stopped applying this repository to the cluster. The "
        "cluster holds whatever state it drifted to, the repository says "
        "something else, and every pull request merged for this cluster -- "
        "including a remediation this audit proposes -- changes nothing on it "
        "until the reconciler is unblocked.",
    ),
    CheckSpec(
        "webhook-backend-unreachable",
        "cluster",
        check_webhook_backend_unreachable,
        "critical",  # overridden per hit: major when the selector reaches no severity namespace
        None,
        _IMPACT_WEBHOOK_BACKEND_UNREACHABLE,
    ),
    CheckSpec(
        SERVICEENTRY_HOST_COLLISION_SLUG,
        "cluster",
        check_serviceentry_host_collision,
        SERVICEENTRY_SEVERITY_CONFLICTING,  # overridden per hit: minor when the declarations are identical
        None,
        _IMPACT_SERVICEENTRY_HOST_COLLISION,
    ),
    CheckSpec(
        WEBHOOK_CA_BUNDLE_EXPIRED_SLUG,
        "cluster",
        check_webhook_ca_bundle_expired,
        "critical",  # overridden per hit by failurePolicy, selector reach, and expired vs 30-day window
        None,
        _IMPACT_WEBHOOK_CA_FAIL_EXPIRED,
    ),
    CheckSpec(
        WI_GSA_BINDING_UNVERIFIABLE_SLUG,
        "cluster",
        check_wi_gsa_iam_binding_unverifiable,
        WI_GSA_BINDING_SEVERITY,
        None,
        _IMPACT_WI_GSA_BINDING_MISSING,
    ),
    CheckSpec(
        KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG,
        "cluster",
        check_kcc_kubelet_cfs_quota_drift,
        KCC_KUBELET_CFS_QUOTA_SEVERITY,
        None,
        _IMPACT_KCC_KUBELET_CFS_QUOTA_DRIFT,
    ),
)

AI_SECURITY_CHECKS: tuple[CheckSpec, ...] = (
    CheckSpec(
        "inference-endpoint-public",
        "cluster",
        check_inference_endpoint_public,
        "critical",
        None,
        "This model server is reachable from the public internet. Anyone who finds the address can "
        "send it inference traffic, consume its accelerator capacity, and probe whatever the model "
        "can reach.",
    ),
    CheckSpec(
        "model-remote-code-trusted",
        "workload",
        check_model_remote_code_trusted,
        "critical",
        None,
        "The model loader executes arbitrary code shipped inside the model repository, with this "
        "pod's ServiceAccount, network access, and mounted volumes. A compromised or swapped model "
        "artifact is remote code execution in this namespace.",
    ),
    CheckSpec(
        "weights-mount-writable",
        "workload",
        check_weights_mount_writable,
        "major",
        None,
        "The serving process can overwrite its own model weights. Any code execution in this pod "
        "becomes a persistent, replica-wide model swap that outlives the compromised pod and is "
        "invisible to an image scanner.",
    ),
    CheckSpec(
        "model-artifact-unpinned-source",
        "workload",
        check_model_artifact_unpinned_source,
        "major",  # overridden per hit: critical alongside a model-remote-code-trusted finding on the same container
        None,
        "The model artifact this container loads is not pinned: the bytes that arrive at the next "
        "pod restart are whatever the source serves then. Nothing in the manifest records which "
        "model is actually running.",
    ),
    CheckSpec(
        "model-credential-plaintext-env",
        "workload",
        check_model_credential_plaintext_env,
        "major",
        None,
        "A model-registry credential is embedded in this workload's pod spec in plaintext. It is "
        "visible to anyone who can describe the pod or read the manifest in Git, and it is not "
        "rotatable without a redeploy.",
    ),
    CheckSpec(
        "model-image-floating-tag",
        "workload",
        check_model_image_floating_tag,
        "minor",
        None,
        "The image this container runs is not reproducible: a restart can pull different bytes than "
        "the ones running now, with no manifest change to review.",
    ),
)

CHECK_TABLES: dict[str, tuple[CheckSpec, ...]] = {
    "obtainability-audit": OBTAINABILITY_CHECKS,
    "compliance-audit": COMPLIANCE_CHECKS,
    "ai-security-audit": AI_SECURITY_CHECKS,
}


# --------------------------------------------------------------------------- #
# Orchestration
#
# A stream's *context builder* owns how it collects (one dump, or several —
# compliance-audit's RBAC/NetworkPolicy/ServiceAccount/gcloud reads have no
# single-dump shape to share); `collect_cluster` owns what every stream does
# with the result once collected, which is identical regardless of shape:
# run each check, apply the autopilot/per-hit severity rule, emit candidates.
# --------------------------------------------------------------------------- #


class CollectedContext(NamedTuple):
    context: dict
    workloads: list[dict]  # for "workload"-kind checks; [] for a stream with none
    commands: dict[str, dict]  # check slug -> {command, rc, duration_s, output_sha256}


def _record(argv_str: str, result: Run) -> dict:
    return {
        "command": argv_str,
        "rc": result.rc,
        "duration_s": round(result.duration_s, 2),
        "output_sha256": output_digest(result.stdout),
    }


def _collect_obtainability(
    cluster: dict,
    kubeconfig: Path,
    checks: tuple[CheckSpec, ...],
    *,
    run: RunFn,
    monitoring_session=None,
    boot_disk_cache: _BootDiskMonitoringCache | None = None,
) -> CollectedContext:
    dump, dump_run, gate_ok = dump_state(
        kubeconfig, cluster["name"], project=cluster["project"], location=cluster["location"], run=run
    )
    if not gate_ok:
        raise GateFailure(f"dump gate failed (rc={dump_run.rc}): {dump_run.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    workloads = normalize_workloads(dump)
    record = _record(paged_command_text(DUMP_COMMAND_KINDS.split(","), kubeconfig=kubeconfig), dump_run)

    context = build_context(dump, workloads)
    # 3.27 reads system namespaces on a Standard cluster and not on Autopilot.
    context[CONTEXT_AUTOPILOT] = bool(cluster.get("autopilot"))
    commands = {spec.slug: record for spec in checks}
    if any(spec.slug == INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG for spec in checks):
        served_crd_runs: list[tuple[str, Run]] = []
        for crd_resource in INGRESS_GATEWAY_CRD_RESOURCES:
            expected_kind, context_key = INGRESS_GATEWAY_CRD_META[crd_resource]
            crd_argv = ["kubectl", "get", crd_resource, "-A", KUBECTL_CHUNK_SIZE_ARG, "-o", "json"]
            crd_parsed, crd_result = run_and_gate(crd_argv, kubeconfig, run=run)
            if isinstance(crd_parsed, dict) and isinstance(crd_parsed.get("items"), list):
                context[context_key] = [
                    i for i in crd_parsed["items"] if isinstance(i, dict) and i.get("kind") == expected_kind
                ]
                served_crd_runs.append(
                    (f"KUBECONFIG={shlex.quote(str(kubeconfig))} {shlex.join(crd_argv)}", crd_result)
                )
            elif (
                crd_result.rc != TIMEOUT_RC
                and crd_result.rc != 0
                and RESOURCE_TYPE_ABSENT_MARKER in crd_result.stderr
            ):
                context[context_key] = []
            else:
                commands.pop(INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG, None)
                served_crd_runs = []
                stderr = crd_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
                what = (
                    f"did not finish within {DEFAULT_TIMEOUT_S}s and was killed"
                    if crd_result.rc == TIMEOUT_RC
                    else f"exited {crd_result.rc} without saying the type is unserved ({stderr})"
                    if crd_result.rc != 0
                    else f"returned output that is not a {expected_kind} list (rc=0)"
                )
                context.setdefault("unevaluated", {})[INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG] = (
                    f"{UNDETERMINED_PREFIX} `kubectl get {crd_resource} -A` {what}, so route and "
                    "health-check port alignment could not be established. "
                    "This check cleared nothing on this cluster."
                )
                break
        if served_crd_runs and INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG in commands:
            commands[INGRESS_GATEWAY_HEALTHCHECK_MISMATCH_SLUG] = _record(
                "; ".join([record["command"], *(cmd for cmd, _ in served_crd_runs)]),
                Run(
                    [],
                    0,
                    dump_run.stdout + "".join(r.stdout for _, r in served_crd_runs),
                    "",
                    dump_run.duration_s + sum(r.duration_s for _, r in served_crd_runs),
                ),
            )

    if IMAGE_PULL_FAILING_SLUG in commands:
        read_pull_waiting_pods(context, commands, record, dump_run, kubeconfig, run=run)

    if OBSERVABILITY_AGENT_OOM_SLUG in commands or FLUENTBIT_CPU_THROTTLING_SLUG in commands:
        read_observability_pods_and_metrics(context, commands, dump, kubeconfig, run=run)

    # §3.36 reads the API server, which Autopilot runs as Standard does, so it
    # runs before the two modes part.
    _heavy_list_step(cluster, kubeconfig, context, commands, run=run, workloads=workloads)

    if cluster.get("autopilot"):
        if "untargeted-compute-class-workload" in commands:
            commands.pop("untargeted-compute-class-workload", None)
            context.setdefault("not_applicable", {})["untargeted-compute-class-workload"] = (
                "Autopilot clusters manage node provisioning automatically and do not support "
                "user-managed node pools bound to custom ComputeClasses."
            )
        if MISSING_EPHEMERAL_STORAGE_LIMIT_SLUG in commands:
            commands.pop(MISSING_EPHEMERAL_STORAGE_LIMIT_SLUG, None)
            context.setdefault("not_applicable", {})[MISSING_EPHEMERAL_STORAGE_LIMIT_SLUG] = (
                EPHEMERAL_STORAGE_AUTOPILOT_NA_REASON
            )
        if BOOT_DISK_LOG_THROUGHPUT_SLUG in commands:
            commands.pop(BOOT_DISK_LOG_THROUGHPUT_SLUG, None)
            context.setdefault("not_applicable", {})[BOOT_DISK_LOG_THROUGHPUT_SLUG] = (
                AUTOPILOT_BOOT_DISK_NOT_APPLICABLE_REASON
            )
        if PID_EXHAUSTION_SLUG in commands:
            commands.pop(PID_EXHAUSTION_SLUG, None)
            context.setdefault("not_applicable", {})[PID_EXHAUSTION_SLUG] = PID_EXHAUSTION_AUTOPILOT_NA_REASON
        return CollectedContext(context, workloads, commands)

    np_state: dict[str, object] = {"done": False, "ok": False, "pools": [], "cmd": "", "err": None}

    def _ensure_node_pools() -> tuple[bool, list[dict], str, str | None]:
        if np_state["done"]:
            return (
                bool(np_state["ok"]),
                list(np_state["pools"]),
                str(np_state["cmd"]),
                np_state["err"] if isinstance(np_state["err"], str) else None,
            )
        np_result, unlisted = listed_node_pools(cluster)
        if np_result is not None:
            np_parsed = json.loads(np_result.stdout)
            np_cmd = shlex.join(np_result.argv)
        else:
            log(f"{cluster.get('target', cluster['name'])}: {unlisted}; reading node-pools list")
            np_argv = [
                "gcloud", "container", "node-pools", "list",
                "--cluster", cluster["name"],
                "--location", cluster["location"],
                "--project", cluster["project"],
                "--format", "json",
            ]
            np_parsed, np_result = run_and_gate(np_argv, kubeconfig, run=run)
            np_cmd = shlex.join(np_argv)
        pools_listed = isinstance(np_parsed, list) and all(isinstance(p, dict) for p in np_parsed)
        if not pools_listed:
            stderr = np_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
            what = (
                f"exited {np_result.rc}" if np_result.rc != 0
                else "returned output that is not a JSON list of node pools (rc=0)"
            )
            err = f"`gcloud container node-pools list` {what} ({stderr}), so node pool inventory could not be verified"
            np_state.update({"done": True, "ok": False, "pools": [], "cmd": np_cmd, "err": err})
            return False, [], np_cmd, err
        np_state.update({"done": True, "ok": True, "pools": np_parsed, "cmd": np_cmd, "err": None})
        context["node_pools"] = np_parsed
        return True, np_parsed, np_cmd, None

    cc_argv = ["kubectl", "get", "computeclasses", "-A", "-o", "json"]
    cc_parsed, cc_result = run_and_gate(cc_argv, kubeconfig, run=run)
    if isinstance(cc_parsed, dict) and isinstance(cc_parsed.get("items"), list):
        cc_items = [i for i in cc_parsed["items"] if i.get("kind") == "ComputeClass"]
        dump.setdefault("items", []).extend(cc_items)
        context["compute_classes"] = cc_items
        if "untargeted-compute-class-workload" in commands:
            commands["untargeted-compute-class-workload"] = _record(
                f"KUBECONFIG={kubeconfig} {shlex.join(cc_argv)}", cc_result
            )
        if cc_items:
            pools_listed, np_parsed, _, np_err = _ensure_node_pools()
            if not pools_listed:
                commands.pop("untargeted-compute-class-workload", None)
                context.setdefault("unevaluated", {})["untargeted-compute-class-workload"] = (
                    f"{UNDETERMINED_PREFIX} {np_err}. "
                    "This check cleared nothing on this cluster."
                )
            else:
                has_default_cc = any(
                    cc.get("metadata", {}).get("name") == "default"
                    or (cc.get("metadata", {}).get("annotations") or {}).get("computeclass.cloud.google.com/is-default-class") == "true"
                    for cc in cc_items
                )
                if not has_default_cc:
                    live_nodes_by_pool = {}
                    for n in (context.get("nodes") or []):
                        pname = (n.get("metadata", {}).get("labels") or {}).get("cloud.google.com/gke-nodepool") or ""
                        if pname:
                            live_nodes_by_pool[pname] = live_nodes_by_pool.get(pname, 0) + 1

                    def _pool_active(p: dict) -> bool:
                        if p.get("status") not in _AUDITABLE_NODE_POOL_STATUSES:
                            return False
                        autoscaling = p.get("autoscaling")
                        if autoscaling and autoscaling.get("enabled"):
                            return True
                        return live_nodes_by_pool.get(p.get("name", ""), 0) > 0

                    active_pools = [p for p in (np_parsed or []) if _pool_active(p)]
                    if active_pools and all(_pool_has_workload_taints(p) for p in active_pools):
                        commands.pop("untargeted-compute-class-workload", None)
                        context.setdefault("unevaluated", {})["untargeted-compute-class-workload"] = (
                            f"{UNDETERMINED_PREFIX} all node pools carry workload taints on this cluster, "
                            "so untargeted workload eligibility could not be evaluated. "
                            "This check cleared nothing on this cluster."
                        )
        else:
            context["node_pools"] = []
    elif RESOURCE_TYPE_ABSENT_MARKER in cc_result.stderr:
        commands.pop("untargeted-compute-class-workload", None)
        context.setdefault("not_applicable", {})["untargeted-compute-class-workload"] = (
            "ComputeClass CRD is not installed on this cluster: "
            f"`kubectl get computeclasses -A` answered that the server does not serve the type."
        )
    else:
        commands.pop("untargeted-compute-class-workload", None)
        stderr = cc_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        what = (
            f"exited {cc_result.rc} without saying the type is unserved"
            if cc_result.rc != 0
            else "returned output that is not a ComputeClass list (rc=0)"
        )
        context.setdefault("unevaluated", {})["untargeted-compute-class-workload"] = (
            f"{UNDETERMINED_PREFIX} `kubectl get computeclasses -A` {what} "
            f"({stderr}), so whether ComputeClasses are configured was not established. "
            "This check cleared nothing on this cluster."
        )

    if BOOT_DISK_LOG_THROUGHPUT_SLUG in commands:
        pools_listed, _, np_cmd, np_err = _ensure_node_pools()
        _collect_boot_disk_signals(
            cluster,
            context,
            commands,
            run=run,
            node_pools_loaded=pools_listed,
            node_pools_cmd=np_cmd,
            node_pools_err=np_err,
            monitoring_session=monitoring_session,
            boot_disk_cache=boot_disk_cache,
        )

    if PID_EXHAUSTION_SLUG in commands:
        try:
            _group_oom_kill_rule()
        except ImportError as exc:
            commands.pop(PID_EXHAUSTION_SLUG, None)
            context.setdefault("unevaluated", {})[PID_EXHAUSTION_SLUG] = PID_SHAPE_IMPORT_FAILED_REASON.format(
                prefix=UNDETERMINED_PREFIX, module=GROUP_OOM_KILL_MODULE, error=exc
            )
    if PID_EXHAUSTION_SLUG in commands:
        pools_listed, pid_pools, np_cmd, np_err = _ensure_node_pools()
        if pools_listed:
            context[PID_POOLS_KEY] = pid_pools
            pools_text = json.dumps(pid_pools, sort_keys=True)
            commands[PID_EXHAUSTION_SLUG] = _record(
                PID_COMMAND_JOIN.join([record["command"], np_cmd]),
                Run([], 0, dump_run.stdout + pools_text, "", dump_run.duration_s),
            )
        else:
            commands.pop(PID_EXHAUSTION_SLUG, None)
            context.setdefault("unevaluated", {})[PID_EXHAUSTION_SLUG] = PID_EXHAUSTION_POOLS_UNREAD_REASON.format(
                prefix=UNDETERMINED_PREFIX, error=np_err
            )

    return CollectedContext(context, workloads, commands)


# check slug -> which named collection(s) it reads. Only the keys are used:
# a slug listed here gets its `commands` record from the collection that feeds
# it, and every slug not listed is attributed to the workload dump. The values
# document the dependency; they do not isolate failures -- every gate failure
# raises GateFailure for the whole cluster, whichever collection it hit.
_COMPLIANCE_CHECK_SOURCES: dict[str, tuple[str, ...]] = {
    "cluster-admin-binding": ("rbac",),
    "wildcard-rbac": ("rbac",),
    "anonymous-rbac-binding": ("rbac",),
    "netpol-missing": ("netpol", "namespaces", "workloads", "ccnp"),
    "default-sa-automount": ("serviceaccounts", "workloads"),
    "unbound-sa-automount": ("serviceaccounts", "rbac", "workloads"),
    "workload-identity-off": ("describe",),
    "legacy-metadata": ("node_pools",),
    "public-control-plane": ("describe",),
    "kcc-object-wedged": ("kcc",),
    "configsync-reconciler-stalled": ("configsync", "workloads"),
    "lb-world-open": ("services",),
    "webhook-backend-unreachable": ("webhooks", "services", "endpointslices"),
    SERVICEENTRY_HOST_COLLISION_SLUG: ("serviceentries",),
    WEBHOOK_CA_BUNDLE_EXPIRED_SLUG: ("webhooks",),
    WI_GSA_BINDING_UNVERIFIABLE_SLUG: ("serviceaccounts", "describe", "projects"),
    KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG: ("kcc", "node_pools"),
}

# The category Config Connector registers across every CRD it installs.
# `kcc_health.read_objects` finds the kinds in it through discovery and then
# lists each kind in parallel, because `kubectl get gcp -A` lists the ~230 kinds one after
# another, too slowly through the credential proxy.
KCC_CATEGORY = "gcp"
# The command `kcc-object-wedged` records as its evidence: one read a person
# can run that returns the objects the collector's parallel read returned.
KCC_REPRODUCER_ARGV = ("kubectl", "get", KCC_CATEGORY, "-A", "-o", "json")

DEFAULT_SERVICE_ACCOUNT = "default"

# The four Autopilot CRDs that can lift the admission rules
# `_COMPLIANCE_AUTOPILOT_NOT_APPLICABLE` rests on.
AUTOPILOT_ALLOWLIST_KINDS = (
    "workloadallowlists.auto.gke.io",
    "allowlistsynchronizers.auto.gke.io",
    "allowlistedworkloads.auto.gke.io",
    "allowlistedv2workloads.auto.gke.io",
)

# The one read in this file that does not fit `DEFAULT_TIMEOUT_S`, because the
# Config Connector read is not one list call: it is now the time limit of the
# whole `kcc_health.read_objects` read (discovery and one list per kind, in
# parallel), not of one `kubectl` process. The history below is of the
# category read it replaced. `kubectl` expands `gcp` to every CRD
# carrying the category -- 221 of them on this fleet's hub -- and issues a list
# against each, so the cost scales with how much of Config Connector is
# installed rather than with how many objects exist. Measured from the agent
# pod against an idle hub holding 19 objects: 10-14 seconds.
#
# That fits inside 60 comfortably, which is why the check looked fine until it
# ran for real. The collector sweeps `max_workers` clusters at once, and the
# fifteen without Config Connector answer this read in about a tenth of a
# second, so the hub is the only one that is still working when the rest of
# its wave are hammering the same pod -- and on 2026-09-06, the first day
# the check was live, it went past 60 and was recorded as inapplicable. The
# check has never once executed against the only cluster it can apply to.
#
# 240 is four times the default and roughly twenty times the idle read. It is
# affordable because it is one read on one cluster: the other fifteen fail
# fast, so the worst case adds minutes to a sweep that already runs for half an
# hour, and only when something is genuinely wrong.
KCC_READ_TIMEOUT_S = 240

# §1's three node-facing checks Autopilot's admission controller rules out
# for in-scope workloads, with the SOP's own canonical reasons verbatim. On
# an Autopilot cluster these must never appear in the manifest's `commands`
# -- an agent that copies `commands` verbatim into `checks_run` (§2's
# instruction for every other check) and *also* follows §1's instruction to
# record these in `checks_not_applicable` would name the same slug in both
# lists, which the validator rejects.
#
# Each reason is scoped two ways on purpose, because the earlier wording
# ("privileged containers are rejected at admission and cannot exist here")
# was false on both counts. Privileged containers, host namespaces and
# hostPath mounts all run on this fleet's Autopilot clusters today -- they
# are Google's own system add-ons in kube-system, which S1 and S3 suppress,
# so "in-scope workloads" rather than a claim about the cluster. And
# admission rejecting them is a policy a WorkloadAllowlist can lift
# (`autogke-disallow-privilege`, `autogke-no-write-mode-hostpath`, GKE >=
# 1.32.0-gke.1000000), so the trailing clause is a fact the collector reads
# for -- see `autopilot_allowlists` -- rather than one it assumes.
_COMPLIANCE_AUTOPILOT_NOT_APPLICABLE: tuple[tuple[str, str], ...] = (
    (
        "privileged-container",
        "GKE Autopilot: admission rejects privileged: true and the SYS_ADMIN capability for "
        "in-scope workloads, and this cluster carries no WorkloadAllowlist that would exempt one.",
    ),
    (
        "host-namespace",
        "GKE Autopilot: admission rejects hostPID/hostIPC/hostNetwork for in-scope workloads, "
        "and this cluster carries no WorkloadAllowlist that would exempt one.",
    ),
    (
        "hostpath-mount",
        "GKE Autopilot: admission rejects write-mode hostPath for in-scope workloads and allows "
        "read access under /var/log alone, and this cluster carries no WorkloadAllowlist "
        "that would exempt one.",
    ),
)


def _configsync_disposition(
    runs: list[tuple[str, dict | None, Run]],
    workload_read: tuple[str, Run] | None = None,
) -> tuple[str, dict]:
    """One answer for §2.17's two reads of the sync kinds. `workload_read` is
    the stream's workload dump, command and result: the reconciler pods come
    from it, so where a sync object exists the record names it as well.

    Returns `(reason, record)`: an `Undetermined:` reason when any read failed
    for a cause other than the API server not serving the kind (that read
    cleared nothing, so the check did not run); a not-applicable reason when
    every kind is unserved or the served kinds hold no objects; else an empty
    reason and one `commands` record over the served reads, pasteable as one
    line. The record carries `rc` 0, which is what `cross_check_manifest`
    reads as the check having run; the unserved kind's non-zero exit is the
    cluster's shape, not a failure of the read that did happen.
    """
    served = [(cmd, result) for cmd, parsed, result in runs if parsed is not None]
    for cmd, parsed, result in runs:
        if parsed is not None:
            continue
        kind = cmd.split(" get ", 1)[-1].split(" ", 1)[0]
        if result.rc == TIMEOUT_RC:
            return (
                f"{UNDETERMINED_PREFIX} `kubectl get {kind} -A` did not finish within "
                f"{DEFAULT_TIMEOUT_S}s and was killed, so whether Config Sync is installed "
                "here -- and whether anything it syncs is stalled -- was not established. "
                "This check cleared nothing on this cluster.",
                {},
            )
        if result.rc != 0 and RESOURCE_TYPE_ABSENT_MARKER in result.stderr:
            continue
        stderr = result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        detail = (
            f"exited {result.rc} without saying the kind is unserved ({stderr})"
            if result.rc != 0
            else "exited 0 but returned output this collector could not read as a list of objects"
        )
        return (
            f"{UNDETERMINED_PREFIX} `kubectl get {kind} -A` {detail}, so whether Config "
            "Sync is installed here -- and whether anything it syncs is stalled -- was "
            "not established. This check cleared nothing on this cluster.",
            {},
        )
    if not served:
        return (
            "Config Sync is not installed on this cluster: `kubectl get` answered that "
            f"the server serves neither {CONFIGSYNC_SYNC_KINDS[0]} nor "
            f"{CONFIGSYNC_SYNC_KINDS[1]}. Nothing here is reconciled by Config Sync.",
            {},
        )
    if not any((parsed or {}).get("items") for _, parsed, _ in runs if parsed is not None):
        return (
            "Config Sync is installed on this cluster -- its sync kinds are served -- but "
            "it declares no RootSync or RepoSync, so there is nothing whose "
            "reconciliation could stall.",
            {},
        )
    if workload_read is not None:
        served.append(workload_read)
    combined = Run(
        [],
        0,
        "".join(result.stdout for _, result in served),
        "",
        sum(result.duration_s for _, result in served),
    )
    return "", _record("; ".join(cmd for cmd, _ in served), combined)


def _serviceentry_objects(listed: dict | None) -> list[dict] | None:
    """The paged list's items cut to the namespace, name and spec the check
    reads, or `None` when the read failed or an item is not an object or
    carries a `spec` that is not one. An absent or null `spec` reads as `{}`."""
    if listed is None:
        return None
    items = []
    for item in listed.get("items") or []:
        if not isinstance(item, dict):
            return None
        spec = item.get("spec")
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            return None
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        items.append({
            "metadata": {"namespace": str(metadata.get("namespace") or ""), "name": str(metadata.get("name") or "")},
            "spec": spec,
        })
    return items


def _serviceentry_absent(result: Run) -> bool:
    """True when a failed page is the API server's 404 for the collection."""
    return result.rc not in (0, TIMEOUT_RC) and SERVICEENTRY_ABSENT_MARKER in result.stderr


def _read_serviceentries(paged: Callable[[str], tuple[dict | None, Run]]) -> tuple[dict | None, Run, str]:
    """§2.19's read: each of `SERVICEENTRY_RESOURCES` in turn through `paged`,
    moving to the next only when the API server answered 404. Returns the
    parsed list (or `None`), the `Run` of the last read and the resource it
    read, so a 404 on the last one means every version answered 404."""
    for resource in SERVICEENTRY_RESOURCES:
        parsed, result = paged(resource)
        if parsed is not None or not _serviceentry_absent(result):
            break
    return parsed, result, resource


def _serviceentry_disposition(items: list[dict] | None, result: Run) -> str:
    """§2.19's read, as `_configsync_disposition` reads §2.17's: an `Undetermined:`
    reason when the read failed for a cause other than the kind being unserved,
    a not-applicable reason when it is unserved or holds no objects, else empty."""
    if items is not None:
        if items:
            return ""
        return (
            "Istio's ServiceEntry kind is served on this cluster but no namespace "
            "declares one, so there is no host two declarations could share."
        )
    page = failed_page_text(result.argv)
    if result.rc == TIMEOUT_RC:
        return (
            f"{UNDETERMINED_PREFIX} `{page}` did not finish within "
            f"{DEFAULT_TIMEOUT_S}s and was killed, so whether any host is declared twice "
            "was not established. This check cleared nothing on this cluster."
        )
    if _serviceentry_absent(result):
        return (
            "Istio is not installed on this cluster: the API server answered 404 for "
            f"{SERVICEENTRY_KIND} on both v1 and v1beta1. No ServiceEntry routes anything here."
        )
    stderr = result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
    detail = (
        f"exited {result.rc} without a 404 for the kind ({stderr})"
        if result.rc != 0
        else f"exited 0 but returned output this collector could not read as a list of objects ({stderr})"
    )
    return (
        f"{UNDETERMINED_PREFIX} `{page}` {detail}, so whether "
        "any host is declared twice was not established. This check cleared nothing on "
        "this cluster."
    )


def _build_fleet_node_pool_index(
    clusters: list[dict],
) -> dict[tuple[str, str, str], tuple[list[dict], str]]:
    """Index `(project, location, name) -> (node_pools, listing_command)` from
    the `clusters list` records already collected during fleet enumeration."""
    index: dict[tuple[str, str, str], tuple[list[dict], str]] = {}
    for c in clusters:
        result, _ = listed_node_pools(c)
        if result is None:
            continue
        try:
            pools = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        if isinstance(pools, list):
            key = (str(c.get("project") or ""), str(c.get("location") or ""), str(c.get("name") or ""))
            index[key] = (pools, shlex.join(result.argv))
    return index


def _populate_kcc_cfs_quota_context(
    context: dict,
    commands: dict[str, dict],
    *,
    cluster: dict,
    kubeconfig: Path,
    kcc_read: kcc_health.KccRead,
    kcc_reason: str,
    kcc_started: float,
    fleet_node_pools: dict[tuple[str, str, str], tuple[list[dict], str]] | None,
    run: RunFn,
) -> None:
    """Populate `context["kcc_node_pool_effective"]` and the disposition
    (`commands`, `not_applicable`, or `unevaluated`) for §2.22
    `kcc-kubelet-cfs-quota-drift`."""
    context["kcc_node_pool_effective"] = []
    if kcc_reason.startswith(UNDETERMINED_PREFIX):
        context.setdefault("unevaluated", {})[KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG] = kcc_reason
        return
    if kcc_read.status == kcc_health.READ_ABSENT:
        context.setdefault("not_applicable", {})[KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG] = kcc_reason
        return

    kcc_objects = [i for i in context.get("kcc_objects") or [] if isinstance(i, dict)]
    kcc_node_pools = [i for i in kcc_objects if i.get("kind") == KCC_CONTAINER_NODE_POOL_KIND]
    if not kcc_node_pools:
        context.setdefault("not_applicable", {})[KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG] = (
            "Config Connector is installed on this cluster, but it declares no "
            f"{KCC_CONTAINER_NODE_POOL_KIND} resources, so there is no declared-versus-effective "
            "node-pool CPU quota enforcement setting to compare."
        )
        return

    ns_projects = _kcc_namespace_project_map(context.get("namespaces") or [])
    kcc_clusters = _kcc_cluster_index(kcc_objects, ns_projects)
    current_key = (
        str(cluster.get("project") or ""),
        str(cluster.get("location") or ""),
        str(cluster.get("name") or ""),
    )
    current_pools = context.get("node_pools") or []
    current_pools_cmd = (commands.get("legacy-metadata") or {}).get("command", "")
    kcc_reproducer = f"KUBECONFIG={kubeconfig} {shlex.join(KCC_NODE_POOL_REPRODUCER_ARGV)}"

    describe_cache: dict[tuple[str, str, str, str], tuple[dict | None, str, str]] = {}
    gke_commands_used: list[str] = []
    effective_entries: list[dict] = []
    unread_reason = ""

    for item in kcc_node_pools:
        target_project, target_location, target_cluster, target_pool = _resolve_kcc_node_pool_target(
            item, kcc_clusters, ns_projects
        )
        if not _kcc_node_pool_target_valid(target_project, target_location, target_cluster, target_pool):
            ready = _kcc_ready_condition(item)
            if (
                ready is not None
                and str(ready.get("status")) == "False"
                and str(ready.get("reason") or "").strip() == KCC_DEPENDENCY_NOT_FOUND_REASON
            ):
                continue
            item_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            item_ns = str(item_meta.get("namespace") or "")
            item_name = str(item_meta.get("name") or "") or "unnamed"
            item_label = f"{item_ns}/{item_name}" if item_ns else item_name
            unread_reason = (
                f"{UNDETERMINED_PREFIX} {KCC_CONTAINER_NODE_POOL_KIND} {item_label} did not "
                "resolve to a valid target GCP project, location, cluster, and node pool, so effective "
                "GKE CPU quota enforcement was not established. This check cleared nothing on this cluster."
            )
            break

        gke_pool: dict | None = None
        gke_cmd = ""
        lookup_key = (target_project, target_location, target_cluster)
        if fleet_node_pools and lookup_key in fleet_node_pools:
            pools_list, list_cmd = fleet_node_pools[lookup_key]
            gke_cmd = list_cmd
            gke_pool = next(
                (p for p in pools_list if isinstance(p, dict) and p.get("name") == target_pool),
                None,
            )
        elif lookup_key == current_key:
            gke_cmd = current_pools_cmd
            gke_pool = next(
                (p for p in current_pools if isinstance(p, dict) and p.get("name") == target_pool),
                None,
            )
        else:
            cache_key = (target_project, target_location, target_cluster, target_pool)
            if cache_key not in describe_cache:
                # No `--` before the pool: the broker's command policy reads
                # `--` as an unknown flag and refuses the command. The target
                # regexes above, which refuse a "-"-led name, are the defence.
                describe_argv = [
                    "gcloud", "container", "node-pools", "describe", target_pool,
                    "--cluster", target_cluster, "--location", target_location,
                    "--project", target_project, "--format", "json",
                ]
                parsed_pool, desc_run = run_and_gate(describe_argv, kubeconfig, run=run)
                cmd_str = shlex.join(describe_argv)
                if parsed_pool is not None and isinstance(parsed_pool, dict):
                    describe_cache[cache_key] = (parsed_pool, cmd_str, "")
                elif desc_run.rc != 0 and any(m in desc_run.stderr for m in KCC_GKE_NOT_FOUND_MARKERS):
                    describe_cache[cache_key] = (None, cmd_str, "")
                else:
                    target_ref = target_name(target_project, target_location, target_cluster)
                    describe_cache[cache_key] = (
                        None,
                        cmd_str,
                        f"{UNDETERMINED_PREFIX} could not read live GKE node-pool settings for "
                        f"{KCC_CONTAINER_NODE_POOL_KIND} {target_pool} in {target_ref}, so effective "
                        "CPU quota enforcement was not established. This check cleared nothing on this cluster.",
                    )
            gke_pool, gke_cmd, err = describe_cache[cache_key]
            if err:
                unread_reason = err
                break

        if gke_cmd and gke_cmd not in gke_commands_used:
            gke_commands_used.append(gke_cmd)
        if gke_pool is not None:
            combined = f"{kcc_reproducer}{KCC_CFS_QUOTA_COMMAND_JOIN}{gke_cmd}" if gke_cmd else kcc_reproducer
            effective_entries.append(
                {
                    "item": item,
                    "project": target_project,
                    "location": target_location,
                    "cluster": target_cluster,
                    "pool": target_pool,
                    "gke_pool": gke_pool,
                    "command": combined,
                }
            )

    if unread_reason:
        context.setdefault("unevaluated", {})[KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG] = unread_reason
        return

    context["kcc_node_pool_effective"] = effective_entries
    cmd_parts = [kcc_reproducer]
    for gke_cmd in sorted(gke_commands_used):
        candidate_chain = KCC_CFS_QUOTA_COMMAND_JOIN.join([*cmd_parts, gke_cmd])
        if len(candidate_chain) > KCC_CFS_QUOTA_MAX_COMMAND_CHARS:
            break
        cmd_parts.append(gke_cmd)
    commands[KCC_KUBELET_CFS_QUOTA_DRIFT_SLUG] = {
        "command": KCC_CFS_QUOTA_COMMAND_JOIN.join(cmd_parts),
        "rc": 0,
        "duration_s": round(time.monotonic() - kcc_started, 2),
    }


def _collect_compliance(
    cluster: dict,
    kubeconfig: Path,
    checks: tuple[CheckSpec, ...],
    *,
    run: RunFn,
    wi_project_cache: _WiProjectDescribeCache | None = None,
    fleet_node_pools: dict[tuple[str, str, str], tuple[list[dict], str]] | None = None,
) -> CollectedContext:
    name, project, location = cluster["name"], cluster["project"], cluster["location"]
    commands: dict[str, dict] = {}
    # `cluster_name` is here for the two cluster-scoped checks, whose object is
    # the cluster itself and which are handed nothing else that names it.
    context: dict = {"workloads": [], "cluster_name": name}

    def gated(argv: list[str]) -> tuple[dict | list | None, Run]:
        return run_and_gate(argv, kubeconfig, run=run)

    def paged(kinds: str) -> tuple[dict | None, Run]:
        return paged_and_gate(kinds, kubeconfig, run=run)

    def paged_text(kinds: str) -> str:
        return paged_command_text(kinds.split(","), kubeconfig=kubeconfig)

    # Every collection below is gate-checked independently, and a gate
    # failure raises immediately — this stream fails the whole cluster
    # closed on any missing input, the same as a single-dump stream, per
    # `GateFailure`'s own docstring. The built-in kinds are read in pages,
    # one kind at a time; the CRD and category reads further down keep their
    # one-shot shape, since an absent CRD is their ordinary answer.
    parsed, result = paged(COMPLIANCE_DUMP_KINDS)
    if parsed is None:
        raise GateFailure(f"workload dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    context["workloads"] = normalize_compliance_workloads(parsed)
    # Raw, from the same dump: `netpol-missing`'s exposure test asks whether a
    # namespace runs pods, which is not the same question as whether it holds
    # anything this audit is allowed to name.
    # Live pods only, as the name promises: a namespace holding nothing but a
    # finished Job pod exposes nothing, which `_is_live_pod` already says.
    context["pod_namespaces"] = {
        (i.get("metadata") or {}).get("namespace", "")
        for i in parsed.get("items", []) or []
        if i.get("kind") == "Pod" and _is_live_pod({"phase": (i.get("status") or {}).get("phase")})
    }
    # The same pods again, with the labels kept. "Does this namespace hold a
    # NetworkPolicy" and "is this pod selected by one" are different questions,
    # and only the labels can answer the second. The owner refs answer a third:
    # which object a reader is supposed to go and fix, since a pod name is a
    # hash away from stable and a label value names nothing at all. `images`
    # answers a fourth, for §2.13: the digest a floating tag resolved to at the
    # last pull, which is the one value that turns "pin this image" from a
    # request the reviewer has to research into a diff that changes no bytes.
    context["pods"] = [
        {
            "ns": (i.get("metadata") or {}).get("namespace", ""),
            "name": (i.get("metadata") or {}).get("name", ""),
            "labels": (i.get("metadata") or {}).get("labels") or {},
            "phase": (i.get("status") or {}).get("phase", ""),
            "owners": _controller_refs(i.get("metadata") or {}),
            "images": _running_digests(i),
            "image_refs": _pod_image_refs(i),
        }
        for i in parsed.get("items", []) or []
        if i.get("kind") == "Pod"
    ]
    # And once more, whole, for §2.17: the reconciler pods of Config Sync, by
    # the label that names the sync object each one serves. Their container
    # statuses say what a sync object cannot (`_configsync_oom_loop`).
    context["configsync_reconciler_pods"] = [
        i
        for i in parsed.get("items", []) or []
        if i.get("kind") == "Pod"
        and (i.get("metadata") or {}).get("namespace") == CONFIGSYNC_RECONCILER_NAMESPACE
        and CONFIGSYNC_SYNC_KIND_LABEL in ((i.get("metadata") or {}).get("labels") or {})
    ]
    workload_read = (paged_text(COMPLIANCE_DUMP_KINDS), result)
    workload_record = _record(*workload_read)
    for spec in checks:
        if spec.slug not in _COMPLIANCE_CHECK_SOURCES:
            commands[spec.slug] = workload_record

    parsed, result = paged(RBAC_DUMP_KINDS)
    if parsed is None:
        raise GateFailure(f"RBAC dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    items = parsed.get("items", [])
    context["roles"] = [i for i in items if i.get("kind") in ("ClusterRole", "Role")]
    context["clusterrolebindings"] = [i for i in items if i.get("kind") == "ClusterRoleBinding"]
    context["rolebindings"] = [i for i in items if i.get("kind") == "RoleBinding"]
    record = _record(paged_text(RBAC_DUMP_KINDS), result)
    for slug in ("cluster-admin-binding", "wildcard-rbac", "anonymous-rbac-binding"):
        commands[slug] = record

    parsed, result = paged(NETPOL_DUMP_KINDS)
    if parsed is None:
        raise GateFailure(f"NetworkPolicy/Namespace dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    items = parsed.get("items", [])
    context["networkpolicies"] = [i for i in items if i.get("kind") == "NetworkPolicy"]
    context["namespaces"] = [i for i in items if i.get("kind") == "Namespace"]
    commands["netpol-missing"] = _record(paged_text(NETPOL_DUMP_KINDS), result)

    # Gated like the reads above rather than treated as optional: every cluster
    # has a Services API, so a failure here is a broken read and not an absent
    # feature, and `check_lb_world_open` reading an empty list would report a
    # cluster clean on a collection it never saw.
    parsed, result = paged(SERVICE_DUMP_KINDS)
    if parsed is None:
        raise GateFailure(f"Service dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    context["services"] = parsed.get("items", []) or []
    commands["lb-world-open"] = _record(paged_text(SERVICE_DUMP_KINDS), result)

    # §2.18 and §2.20's best-effort reads, like `ccnp` below: both APIs exist
    # on every cluster, but an identity that cannot list webhook configurations
    # or EndpointSlices must not cost the cluster its other checks. §2.20 reads
    # the webhook configurations alone (with stdlib X.509 parsing), so an
    # EndpointSlice failure or a missing sibling readiness module leaves §2.18
    # `Undetermined` while §2.20 still runs.
    context["webhook_configurations"], context["endpointslices"] = [], []
    webhook_reads: list[tuple[str, dict | None, Run]] = []
    for kinds in (WEBHOOK_DUMP_KINDS, ENDPOINTSLICE_DUMP_KINDS):
        parsed, result = paged(kinds)
        webhook_reads.append((kinds, parsed, result))
    webhook_cfg_parsed, webhook_cfg_result = webhook_reads[0][1], webhook_reads[0][2]
    if webhook_cfg_parsed is None:
        stderr = webhook_cfg_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        context.setdefault("unevaluated", {})[WEBHOOK_CA_BUNDLE_EXPIRED_SLUG] = (
            f"{UNDETERMINED_PREFIX} `kubectl get {WEBHOOK_DUMP_KINDS}` exited {webhook_cfg_result.rc} ({stderr}), so "
            "whether an admission webhook's CA bundle certificate has expired or expires within 30 days was not "
            "established. This check cleared nothing on this cluster."
        )
    else:
        context["webhook_configurations"] = webhook_cfg_parsed.get("items", []) or []
        commands[WEBHOOK_CA_BUNDLE_EXPIRED_SLUG] = _record(paged_text(WEBHOOK_DUMP_KINDS), webhook_cfg_result)
    webhook_reason = ""
    for kinds, parsed, result in webhook_reads:
        if parsed is None:
            stderr = result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
            webhook_reason = (
                f"{UNDETERMINED_PREFIX} `kubectl get {kinds}` exited {result.rc} ({stderr}), so "
                "whether a fail-closed webhook has a reachable backend was not established. "
                "This check cleared nothing on this cluster."
            )
            break
    if not webhook_reason:
        try:
            _upgrade_readiness()
        except ImportError as exc:
            webhook_reason = (
                f"{UNDETERMINED_PREFIX} the readiness module this check reads its predicate from "
                f"could not be imported ({exc}), so no webhook was judged. This check cleared "
                "nothing on this cluster."
            )
    if webhook_reason:
        context.setdefault("unevaluated", {})[WEBHOOK_BACKEND_UNREACHABLE_SLUG] = webhook_reason
    else:
        context["endpointslices"] = webhook_reads[1][1].get("items", []) or []
        commands[WEBHOOK_BACKEND_UNREACHABLE_SLUG] = _record(
            "; ".join(paged_text(kinds) for kinds, _, _ in webhook_reads),
            Run(
                [],
                0,
                "".join(result.stdout for _, _, result in webhook_reads),
                "",
                sum(result.duration_s for _, _, result in webhook_reads),
            ),
        )

    # A deliberate exception to "every read above raises": Dataplane V2's
    # `ClusterNetworkPolicy` CRD (§2.6's Do-NOT-flag case, `kubectl get ccnp
    # -o name`) is not installed on every cluster, so a failure here almost
    # always means "this cluster has no such CRD," not "this input is
    # missing." Gating the whole cluster closed on that would fail every
    # compliance-audit run on a cluster without the CRD -- worse than the
    # false positive it exists to suppress. Absence reads as zero
    # ClusterNetworkPolicies, the same posture as before this read existed.
    ccnp_argv = ["kubectl", "get", "ccnp", "-A", "-o", "json"]
    ccnp_parsed, ccnp_result = run_and_gate(ccnp_argv, kubeconfig, run=run)
    context["cluster_network_policies"] = [i for i in (ccnp_parsed or {}).get("items", [])] if ccnp_parsed else []
    # Only the API server's own "not served" answer is absence. A forbidden or
    # timed-out read on a Dataplane V2 cluster would otherwise report every
    # namespace a cluster-wide policy covers, and resolve them on the next
    # good read.
    if ccnp_parsed is None and RESOURCE_TYPE_ABSENT_MARKER not in ccnp_result.stderr:
        stderr = ccnp_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        context.setdefault("unevaluated", {})["netpol-missing"] = (
            f"{UNDETERMINED_PREFIX} `kubectl get ccnp -A` exited {ccnp_result.rc} "
            f"without saying the type is unserved ({stderr}), so whether a "
            "cluster-wide policy covers these namespaces was not established. "
            "This check cleared nothing on this cluster."
        )

    # Ungated for the reason `ccnp` above is: Config Connector is installed on
    # the hub that reconciles the fleet's GCP resources and on nothing else, so
    # a failure here means "this cluster does not run KCC" on fifteen of this
    # fleet's sixteen clusters. Gating would fail every one of them closed on
    # the absence of a CRD they are not supposed to have. Absence is reported
    # as an inapplicable check rather than as a clean one -- a cluster with no
    # Config Connector has not cleared anything.
    # `kcc_health.read_objects`, the one Config Connector read the collectors
    # share: discovery (`kubectl api-resources`, no RBAC needed) finds the
    # Config Connector kinds, then each kind is listed in pages, in parallel,
    # with no more than `kcc_health.proxy_slots()` (the broker's sweep width)
    # in flight in the process. `kubectl get gcp -A` does the same requests one
    # after another, and through the credential proxy they took longer than
    # `KCC_READ_TIMEOUT_S` on the hub. The whole read still ends inside that
    # time.
    kcc_started = time.monotonic()
    kcc_read = kcc_health.read_objects(kubeconfig, run=run, deadline=kcc_started + KCC_READ_TIMEOUT_S)
    context["kcc_objects"] = list(kcc_read.items)
    # The same read, as the manifest entry's `kcc_unready` or `kcc_unread`
    # key, so `finish` can say when a fix edits a declaration Config Connector
    # does not apply. No second read.
    context["kcc_health"] = kcc_health.read_fields(kcc_read)
    # An object with no project annotation takes its namespace's; the
    # namespaces are already in the context from the NetworkPolicy read.
    kcc_health.fill_namespace_projects(context["kcc_health"].get(kcc_health.UNREADY_FIELD) or [], context.get("namespaces") or [])
    # Each outcome of the read gets the reason that is true of it. Only "no
    # Config Connector kind served here" means the check does not apply; a timeout, a
    # refused list or an unreadable answer is a read that did not happen, and
    # the cluster most likely to produce one is the hub the check exists for.
    kcc_reason = ""
    if kcc_read.status == kcc_health.READ_LISTED and not context["kcc_objects"]:
        kcc_reason = (
            f"Config Connector is installed on this cluster -- its {kcc_read.kinds} kind(s) "
            "were listed -- but it declares no GCP resources, so there is nothing whose "
            "reconciliation could stall."
        )
    elif kcc_read.status == kcc_health.READ_TIMED_OUT:
        kcc_reason = (
            f"Undetermined: the Config Connector read did not finish within "
            f"{KCC_READ_TIMEOUT_S}s ({kcc_read.detail}), so whether Config "
            "Connector is installed here -- and whether anything it owns is "
            "stalled -- was not established. This check cleared nothing on "
            "this cluster."
        )
    elif kcc_read.status == kcc_health.READ_ABSENT:
        kcc_reason = (
            "Config Connector is not installed on this cluster: its API "
            "discovery serves no Config Connector kind in the "
            f"`{KCC_CATEGORY}` category. Nothing here declares a GCP resource. "
            "This fleet runs one Config Connector, on the hub cluster."
        )
    elif kcc_read.status == kcc_health.READ_FAILED:
        kcc_reason = (
            f"Undetermined: the Config Connector read failed ({kcc_read.detail}), "
            "so whether Config Connector is installed here -- and whether "
            "anything it owns is stalled -- was not established. This check "
            "cleared nothing on this cluster."
        )
    elif kcc_read.status == kcc_health.READ_UNREADABLE:
        kcc_reason = (
            f"Undetermined: the Config Connector read returned output this "
            f"collector could not read as a list of objects ({kcc_read.detail}), "
            "so whether Config Connector is installed here -- and whether "
            "anything it owns is stalled -- was not established. This check "
            "cleared nothing on this cluster."
        )
    if kcc_reason.startswith(UNDETERMINED_PREFIX):
        # Not `not_applicable`: that list leaves the coverage denominator, so
        # a read that timed out on the hub would publish as complete and let
        # `finish` resolve every open finding this check filed there.
        context.setdefault("unevaluated", {})["kcc-object-wedged"] = kcc_reason
    elif kcc_reason:
        context.setdefault("not_applicable", {})["kcc-object-wedged"] = kcc_reason
    else:
        # The record is the finding's `evidence.command`, so it is a command a
        # reader can run: the category read, which returns the same objects,
        # though slowly on a hub (the SOP's §2.12 says so). The collector made
        # the read in parallel steps (`kcc_health.read_objects`), so no single
        # command produced its output, and the record carries no output digest.
        commands["kcc-object-wedged"] = {
            "command": f"KUBECONFIG={kubeconfig} {shlex.join(KCC_REPRODUCER_ARGV)}",
            "rc": 0,
            "duration_s": round(time.monotonic() - kcc_started, 2),
        }

    # Config Sync's sync objects, for §2.17. Ungated like the `gcp` read above
    # and for the same reason: most clusters do not run Config Sync, and an
    # absent CRD is the normal answer, not a failed collection. One read per
    # kind; `_configsync_disposition` folds the two into one answer.
    configsync_runs: list[tuple[str, dict | None, Run]] = []
    context["configsync_objects"] = []
    for kind in CONFIGSYNC_SYNC_KINDS:
        argv = ["kubectl", "get", kind, "-A", "-o", "json"]
        parsed, result = run_and_gate(argv, kubeconfig, run=run)
        configsync_runs.append((f"KUBECONFIG={kubeconfig} {shlex.join(argv)}", parsed, result))
        if parsed is not None:
            context["configsync_objects"].extend((parsed or {}).get("items") or [])
    # The reconciler pods are already in hand, from the workload dump at the
    # top of this function, so the record names that read after the sync
    # reads. There is a record only where a sync object exists.
    configsync_reason, configsync_record = _configsync_disposition(configsync_runs, workload_read)
    if configsync_reason.startswith(UNDETERMINED_PREFIX):
        context.setdefault("unevaluated", {})["configsync-reconciler-stalled"] = configsync_reason
    elif configsync_reason:
        context.setdefault("not_applicable", {})["configsync-reconciler-stalled"] = configsync_reason
    else:
        commands["configsync-reconciler-stalled"] = configsync_record

    # Istio's ServiceEntries, for §2.19. Ungated like the Config Sync reads
    # above and for the same reason: most clusters run no mesh, and an unserved
    # kind is their ordinary answer. Paged, v1 then v1beta1
    # (SERVICEENTRY_RESOURCES says why); a failed or cut page reads as
    # Undetermined rather than as a shorter list.
    serviceentry_parsed, result, serviceentry_resource = _read_serviceentries(paged)
    serviceentry_items = _serviceentry_objects(serviceentry_parsed)
    if serviceentry_parsed is not None and serviceentry_items is None:
        result = result._replace(rc=0, stderr=SERVICEENTRY_NOT_AN_OBJECT_TEXT)
    # The full objects are not kept past the cut: the sweep's threads share one
    # process, and a large mesh's annotations and status would stay alive in it.
    del serviceentry_parsed
    serviceentry_reason = _serviceentry_disposition(serviceentry_items, result)
    if serviceentry_reason.startswith(UNDETERMINED_PREFIX):
        context.setdefault("unevaluated", {})[SERVICEENTRY_HOST_COLLISION_SLUG] = serviceentry_reason
    elif serviceentry_reason:
        context.setdefault("not_applicable", {})[SERVICEENTRY_HOST_COLLISION_SLUG] = serviceentry_reason
    else:
        context["serviceentries"] = serviceentry_items
        commands[SERVICEENTRY_HOST_COLLISION_SLUG] = _record(paged_text(serviceentry_resource), result)

    # Every ServiceAccount, not only `default`: §2.14 looks up the one each
    # workload names, and a read narrowed to `default` left it nothing to find
    # -- every named account read as absent, so the check returned no hits on
    # any cluster while its command recorded a clean run.
    parsed, sa_result = paged(SERVICEACCOUNT_DUMP_KINDS)
    if parsed is None:
        raise GateFailure(f"ServiceAccount dump gate failed (rc={sa_result.rc}): {sa_result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    context["serviceaccounts"] = parsed.get("items", [])
    sa_record = _record(paged_text(SERVICEACCOUNT_DUMP_KINDS), sa_result)
    commands["default-sa-automount"] = sa_record
    commands["unbound-sa-automount"] = sa_record
    sa_note, sa_set_aside = _unbound_sa_set_aside(context)
    if sa_note:
        context["notes"] = sa_note
        context[_SET_ASIDE_KEY] = sa_set_aside

    describe_argv = [
        "gcloud", "container", "clusters", "describe", name, "--location", location, "--project", project,
        "--format", "json(workloadIdentityConfig,privateClusterConfig,masterAuthorizedNetworksConfig,"
        "controlPlaneEndpointsConfig,nodePools[].name,nodePools[].config.workloadMetadataConfig)",
    ]
    parsed, result = gated(describe_argv)
    if parsed is None:
        raise GateFailure(f"cluster describe gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    context["cluster_describe"] = parsed
    describe_command = shlex.join(describe_argv)
    describe_record = _record(describe_command, result)
    for slug in ("workload-identity-off", "public-control-plane"):
        commands[slug] = describe_record

    # §2.19 `wi-gsa-iam-binding-unverifiable` (arm A): one `gcloud projects describe`
    # per unique project named by an in-scope ServiceAccount's Workload Identity
    # annotation when Workload Identity is enabled on the cluster, deduplicated
    # across the sweep. Only an explicit target-project refusal (`WI_PROJECT_REFUSED`)
    # is the positive observation that this install cannot read the project to
    # vouch for its binding; any timeout, broker/auth/429/5xx error, or consumer
    # `SERVICE_DISABLED` (`WI_PROJECT_UNREAD`) leaves §2.19 `Undetermined` here.
    context[WI_SA_COMMAND_KEY] = sa_record["command"]
    wi_pool = ((parsed.get("workloadIdentityConfig") or {}).get("workloadPool") or "").strip()
    wi_annotated = _in_scope_annotated_serviceaccounts(context["serviceaccounts"]) if wi_pool else []
    wi_projects = sorted({gsa_project for _, _, _, _, gsa_project in wi_annotated})
    project_cache = wi_project_cache if wi_project_cache is not None else _WiProjectDescribeCache()
    wi_project_runs: dict[str, tuple[str, Run]] = {}
    wi_unread_reason = ""
    for gsa_project in wi_projects:
        cmd_text, proj_run = project_cache.describe(gsa_project, run=run)
        verdict = _classify_wi_project_describe(proj_run)
        if verdict == WI_PROJECT_UNREAD:
            if proj_run.rc == TIMEOUT_RC:
                wi_unread_reason = (
                    f"{UNDETERMINED_PREFIX} `{cmd_text}` did not finish within "
                    f"{DEFAULT_TIMEOUT_S}s and was killed, so whether project {gsa_project!r} "
                    "is readable by this install was not established. This check cleared "
                    "nothing on this cluster."
                )
            else:
                err_detail = proj_run.stderr.strip()[:ERROR_EXCERPT_CHARS]
                detail_clause = f" ({err_detail})" if err_detail else ""
                wi_unread_reason = (
                    f"{UNDETERMINED_PREFIX} `{cmd_text}` failed without a target-project "
                    f"refusal (rc={proj_run.rc}{detail_clause}), so whether project "
                    f"{gsa_project!r} is readable by this install was not established. "
                    "This check cleared nothing on this cluster."
                )
            break
        wi_project_runs[gsa_project] = (cmd_text, proj_run)
    if wi_unread_reason:
        context.setdefault("unevaluated", {})[WI_GSA_BINDING_UNVERIFIABLE_SLUG] = wi_unread_reason
        context[WI_PROJECT_RUNS_KEY] = {}
    else:
        context[WI_PROJECT_RUNS_KEY] = wi_project_runs
        if wi_project_runs:
            wi_command_parts = [sa_record["command"]]
            for _, (cmd_text, _) in sorted(wi_project_runs.items()):
                candidate_chain = WI_COMMAND_JOIN.join([*wi_command_parts, cmd_text])
                if len(candidate_chain) > WI_MAX_COMMAND_CHARS:
                    break
                wi_command_parts.append(cmd_text)
            commands[WI_GSA_BINDING_UNVERIFIABLE_SLUG] = _record(
                WI_COMMAND_JOIN.join(wi_command_parts),
                Run(
                    [],
                    0,
                    sa_result.stdout
                    + "".join(
                        f"\n{proj}:{proj_run.rc}:{proj_run.stdout}"
                        for proj, (_, proj_run) in sorted(wi_project_runs.items())
                    ),
                    "",
                    sa_result.duration_s + sum(proj_run.duration_s for _, proj_run in wi_project_runs.values()),
                ),
            )
        elif wi_pool:
            commands[WI_GSA_BINDING_UNVERIFIABLE_SLUG] = sa_record
        else:
            commands[WI_GSA_BINDING_UNVERIFIABLE_SLUG] = describe_record

    # Not attempted on Autopilot, where the API refuses it outright:
    # `node-pools list` answers HTTP 400 "Autopilot node pools cannot be
    # accessed or modified". Gating on that read anyway threw the whole
    # cluster away for the single check it backs. The table was simply
    # unreachable: the gate raises here, `collect_cluster` returns
    # `gate-failed`, and the not-applicable block that would have said so
    # never runs. Three of this fleet's four clusters were Autopilot, so every
    # daily `compliance-audit` collected one cluster and gate-failed the rest
    # -- eleven checks per cluster that had already succeeded, discarded on
    # the twelfth.
    #
    # The refusal is one API surface being closed, not the node pools being
    # absent, and the fix for the gate failure used to be to declare
    # `legacy-metadata` inapplicable -- publishing "no user-managed node
    # pools to carry a metadata setting" for a cluster that has five pools,
    # each carrying `config.metadata` and `config.workloadMetadataConfig`,
    # readable through the `clusters describe` above. That cost real coverage:
    # every Autopilot pool reports the compliant `GKE_METADATA`, so the check
    # does not fail to apply, it runs and passes, and saying otherwise
    # published an enforced control as unverified. Worse, the "run the
    # detection anyway and withhold the declaration if it fires" guard in
    # `collect_cluster` was structurally dead for this one slug: with
    # `node_pools` hardcoded empty, `check_legacy_metadata` returned no hits
    # by construction on every Autopilot cluster forever, so nothing could
    # ever falsify the reason. Take the pools from the describe projection
    # instead, and record that describe as the command behind the check.
    if cluster.get("autopilot"):
        context["node_pools"] = context["cluster_describe"].get("nodePools") or []
        commands["legacy-metadata"] = describe_record
    else:
        # The listing's pools when it carried them, recorded against the
        # discovery command that returned them; else the cluster's own read.
        result, unlisted = listed_node_pools(cluster)
        if result is not None:
            parsed = json.loads(result.stdout)
            node_pools_command = shlex.join(result.argv)
        else:
            log(f"{cluster.get('target', name)}: {unlisted}; reading node-pools list")
            node_pools_argv = ["gcloud", "container", "node-pools", "list", "--cluster", name, "--location", location, "--project", project, "--format", "json"]
            parsed, result = gated(node_pools_argv)
            node_pools_command = shlex.join(node_pools_argv)
        if parsed is None:
            raise GateFailure(f"node-pools list gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
        context["node_pools"] = parsed if isinstance(parsed, list) else []
        commands["legacy-metadata"] = _record(node_pools_command, result)

    # §2.22 `kcc-kubelet-cfs-quota-drift`: compares declared Config Connector
    # `ContainerNodePool` specs (already listed in `kcc_objects`) against
    # effective GKE `nodePools[].config.kubeletConfig.cpuCfsQuota` (from the
    # fleet listing index, this cluster's node pools, or a fallback describe).
    _populate_kcc_cfs_quota_context(
        context,
        commands,
        cluster=cluster,
        kubeconfig=kubeconfig,
        kcc_read=kcc_read,
        kcc_reason=kcc_reason,
        kcc_started=kcc_started,
        fleet_node_pools=fleet_node_pools,
        run=run,
    )

    # Whether the three admission premises `_COMPLIANCE_AUTOPILOT_NOT_APPLICABLE`
    # rests on are still intact on this cluster. They hold only while nothing
    # lifts them, and Google documents two things that do: a customer-authored
    # `WorkloadAllowlist` naming `autogke-disallow-privilege` or
    # `autogke-no-write-mode-hostpath` (GKE >= 1.32.0-gke.1000000), and a
    # partner allowlist synchronised in (>= 1.32.2-gke.1652000). With one
    # installed, a privileged or hostPath workload is admissible and the three
    # checks are checks that ran and found nothing, not checks the cluster's
    # shape rules out -- so read for it rather than assert its absence in a
    # reason string an operator is meant to trust.
    #
    # One read per type, not one multi-type read: kubectl resolves every type
    # before listing any, so a cluster serving three of the four CRDs would
    # fail the combined read outright. A type the server does not serve is the
    # answer (none of that kind); any other failure leaves the allowlist state
    # unknown, and `collect_cluster` then declares nothing, because each reason
    # asserts no allowlist exists.
    if cluster.get("autopilot"):
        allowlists: list[str] = []
        unread: list[str] = []
        for kind in AUTOPILOT_ALLOWLIST_KINDS:
            parsed, result = run_and_gate(["kubectl", "get", kind, "-o", "json"], kubeconfig, run=run)
            if parsed is not None:
                allowlists.extend(
                    f"{i.get('kind') or '?'}/{(i.get('metadata') or {}).get('name', '')}"
                    for i in parsed.get("items", []) or []
                )
            elif not (result.rc != 0 and RESOURCE_TYPE_ABSENT_MARKER in result.stderr):
                unread.append(kind)
        context["autopilot_allowlists"] = allowlists
        context["autopilot_allowlists_unread"] = unread

    return CollectedContext(context, context["workloads"], commands)


def _collect_ai_security(cluster: dict, kubeconfig: Path, checks: tuple[CheckSpec, ...], *, run: RunFn) -> CollectedContext:
    """Two dumps, the ones the SOP's §2 fallback issues by hand: the workload
    dump backs every `workload`-kind check, the Service dump backs
    `inference-endpoint-public` alone. Either failing fails the whole
    cluster closed, the same trade-off compliance-audit's several
    independent reads accept."""
    parsed, result = paged_and_gate(COMPLIANCE_DUMP_KINDS, kubeconfig, run=run)
    if parsed is None:
        raise GateFailure(f"workload dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    ai_workloads = normalize_ai_workloads(parsed)
    workload_record = _record(paged_command_text(COMPLIANCE_DUMP_KINDS.split(","), kubeconfig=kubeconfig), result)

    svc_parsed, svc_result = paged_and_gate(SERVICE_DUMP_KINDS, kubeconfig, run=run)
    if svc_parsed is None:
        raise GateFailure(f"service dump gate failed (rc={svc_result.rc}): {svc_result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    svc_record = _record(paged_command_text(SERVICE_DUMP_KINDS.split(","), kubeconfig=kubeconfig), svc_result)

    context = {"ai_workloads": ai_workloads, "services": svc_parsed.get("items", [])}
    commands = {
        spec.slug: (svc_record if spec.slug == "inference-endpoint-public" else workload_record) for spec in checks
    }
    return CollectedContext(context, ai_workloads, commands)


_COLLECTORS: dict[str, Callable[..., CollectedContext]] = {
    "obtainability-audit": _collect_obtainability,
    "compliance-audit": _collect_compliance,
    "ai-security-audit": _collect_ai_security,
}


# Why a target's per-workload checks had nothing to examine, per stream. Each
# stream filters the same dump differently -- obtainability reads templates and
# drops Pods, compliance reads resolved pod specs and keeps unowned ones,
# ai-security keeps only what `_is_ai_workload` matches -- so "empty" means a
# different thing in each and one sentence for all three would be false for two
# of them.
# Cluster-kind checks that match against `collected.workloads`, so an empty
# workload set leaves them nothing to examine exactly as it does a workload
# check: a PDB is only graded against the workload it covers, and an HPA's
# floor or scale-down behavior only against the workload it scales. Compliance's two
# automount checks iterate the workload set too. `netpol-missing` does not: it
# reads `pod_namespaces`, every namespace holding a live Pod, so it still has
# something to examine on a cluster whose workloads are all out of scope.
_WORKLOAD_ANCHORED_CLUSTER_CHECKS = frozenset({
    "blocking-pdb", "pdb-overlapping", "hpa-floors-at-one", HPA_AGGRESSIVE_SCALEDOWN_SLUG,
    "default-sa-automount", "unbound-sa-automount",
})

_EMPTY_SCOPE_REASON: dict[str, str] = {
    "obtainability-audit": (
        "No workload on this cluster is in scope: every Deployment, StatefulSet "
        "and DaemonSet the dump returned is in a system namespace, "
        "addon-managed, owned by another object, opted out, or scaled to zero. "
        "This check examined nothing here, which is not the same as finding nothing."
    ),
    "compliance-audit": (
        "No workload on this cluster is in scope: every Deployment, StatefulSet, "
        "DaemonSet, CronJob and unowned Pod the dump returned is in a system "
        "namespace, addon-managed, or a GKE component. This check examined nothing "
        "here, which is not the same as finding nothing."
    ),
}

# `ai-security-audit` is deliberately absent, and the omission is the whole
# reason this is a table rather than a constant. What separates it from the two
# above is *what the empty set is empty of*. Obtainability and compliance drop
# workloads that exist and could carry the defect -- a system namespace, an
# addon, an owned Pod, one scaled to zero -- so "no finding" there is an
# unexamined absence and the reason says so. ai-security's filter is the
# subject definition itself: with no AI workload on the cluster there is no
# object a public inference endpoint or a writable weights mount could be true
# of. "Six checks ran and matched nothing" is a verdict about the cluster, not
# a gap in the audit, and §1 of the SOP says the same in the instruction it
# calls the most important in that section.
#
# An earlier version of this comment argued the omission mechanically instead,
# and every step of it was wrong: it claimed all six checks take an AI workload
# so an empty scope leaves `commands` empty, forcing a `limitations` note and
# pinning the stream `partial` forever. `inference-endpoint-public` is
# `"cluster"`-kind, so `commands` keeps an entry and `checks_run` is never
# empty; the arm below writes `checks_not_applicable`, which is not
# `limitations`; and `checks_not_applicable` leaves the coverage denominator
# without producing a gap, so it could not
# make a run `partial` even if it did fire. Do not re-derive the omission from
# that chain -- it does not hold, and the argument above does not need it.
#
# The real exposure is upstream, in `_is_ai_workload`: a model server under an
# image name `AI_MODEL_IMAGE_RE` does not list, serving on CPU so no
# accelerator limit gives it away, is invisible to this stream and reported as
# a clean cluster. That is a discriminator false negative, not a bookkeeping
# one, and no entry in this table would catch it.
#
# `AI_PROVIDER_CREDENTIAL_ENV_RE` is the answer to part of that, and only part.
# It admits a workload on a mark no allowlist has to keep up with -- holding a
# named provider credential -- which covers the unlisted runtime that pulls from
# Hugging Face or calls a hosted provider, and put this fleet's `litellm` in
# scope for the first time. What it still cannot see is a model server that
# neither matches a listed image nor holds a credential: one serving weights
# baked into its own image, on CPU, anonymously. Judge a "clean cluster" verdict
# from this stream against that shape before believing it.


def workload_declarations(root: Path) -> dict[tuple[str, str, str, str], set[str]]:
    """Index the Kubernetes objects a GitOps clone declares, by cluster tree.

    Maps `(cluster, kind, namespace, metadata.name)` to the set of
    clone-relative paths declaring it — a set, because two files claiming one
    object is the ambiguity `declaration_for` refuses to resolve rather than
    guessing between.

    This is `audit_report.kcc_declarations` for workload objects, and it exists
    for the reason that one gives: "parsed rather than grepped, deliberately".
    Config Connector resources got that treatment; the Kubernetes objects every
    other stream flags did not, and their SOPs still tell the *model* to run
    `grep -rl "name: <object>"` once per finding and decide for itself. It does
    not decide consistently. On 2026-09-06 the live fleet carried 116 findings
    in which `Deployment/waste-unsized` was `kind: manifest` with a correct
    path under `unsized-workload` and `kind: manual` -- "no pull request is
    possible" -- under `probes-liveness`, `no-requests` and `no-memory-limit`,
    which are the same object in the same file. Fourteen findings were `manual`
    on objects this index resolves.

    Config Connector resources are skipped, not overlooked: `kcc_declarations`
    already indexes them, keyed by the GCP resource name that `spec.resourceID`
    can override, and a `Cluster/<name>` finding must keep resolving through
    that table rather than through this one.

    Returns `{}` when PyYAML is absent or the clone is unreadable, which leaves
    every candidate unannotated and the SOP's grep as the only answer -- the
    behaviour that shipped before this existed.
    """
    try:
        import yaml  # noqa: PLC0415 -- optional; absence disables the annotation
    except ImportError:
        return {}

    index: dict[tuple[str, str, str, str], set[str]] = {}
    try:
        paths = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    except OSError:
        return {}
    for path in paths:
        # `.git` holds packed objects, not manifests, and rglob walks into it.
        if GIT_DIR_NAME in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            # A file this collector cannot parse is one it cannot make a claim
            # about. Skipping leaves those findings unannotated.
            continue
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        parts = relative.parts
        # Only a file under `clusters/<name>/` is applied to a known cluster.
        # Anything else -- `gcp/`, `bootstrap/`, the repo root -- is either a
        # Config Connector resource this index skips or hub infrastructure no
        # per-cluster finding should resolve to, so it is indexed under no
        # cluster and can never match: `declaration_for` requires the cluster.
        if len(parts) <= GITOPS_CLUSTER_TREE_DEPTH or parts[0] != GITOPS_CLUSTER_TREE_ROOT:
            continue
        cluster = parts[1]
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            api = str(doc.get("apiVersion") or "")
            kind = str(doc.get("kind") or "")
            if not kind or KCC_API_GROUP_SUFFIX in api:
                continue
            meta = doc.get("metadata")
            if not isinstance(meta, dict):
                continue
            name = str(meta.get("name") or "")
            namespace = str(meta.get("namespace") or "")
            if not name or not namespace:
                continue
            index.setdefault((cluster, kind, namespace, name), set()).add(str(relative))
    return index


def declaration_for(
    index: dict[tuple[str, str, str, str], set[str]],
    cluster: str,
    namespace: str,
    obj: str,
) -> dict | None:
    """Where the GitOps repo declares one candidate's object, or `None`.

    `None` means unannotated — no claim either way — and is what an absent
    index, an object outside `Kind/name` form, or a genuine miss all return.
    A hit carries `path` (the declaration itself, for a remediation that
    *changes* the object) and `directory` (its parent, for one that *creates* a
    sibling beside it, as a new PDB or NetworkPolicy does).

    The match is exact on all four of cluster, kind, namespace and name. Every
    looser arm was measured against the live fleet's 116 findings first and
    matched nothing the exact arm had not already matched, so the fallbacks
    that would have made this kind-blind or cluster-blind -- the two failure
    modes every SOP warns the model's `grep` has -- buy nothing and are not
    here. A namespaced object resolved into another cluster's tree fails that
    tree's sync, which is worse than resolving nothing.
    """
    kind, _, name = obj.partition("/")
    if not kind or not name or not cluster or not namespace:
        return None
    paths = index.get((cluster, kind, namespace, name))
    if not paths or len(paths) > 1:
        # Two files declaring one object is a duplicate resource id that Argo
        # and Config Sync both reject; picking one would name the wrong file
        # half the time. Say nothing and let the SOP's `manual` branch hold.
        return None
    path = next(iter(paths))
    parent = str(Path(path).parent)
    return {"path": path, "directory": parent}


def _argocd_chart_source(spec: dict) -> dict | None:
    """The one chart source on an Argo CD Application, with its field path.

    An Application sources either a git path or a chart, and only a chart is a
    Helm release. `spec.source.chart` absent is therefore the discriminator
    that keeps this off the plain-manifest Applications an ordinary GitOps repo
    is mostly made of -- including the `workloads-<cluster>` ones here, whose
    objects `workload_declarations` already resolves to their own YAML.

    Multi-source Applications (`spec.sources`) carry the chart in one entry, so
    the returned `field` records which: an edit has to name `sources[2].helm`,
    not `source.helm`. Two chart entries is an ambiguity with no right answer
    and returns None, the way `declaration_for` treats two declaring files.
    """
    single = spec.get("source")
    if isinstance(single, dict) and single.get("chart"):
        return {"source": single, "field": "spec.source"}
    sources = spec.get("sources")
    if not isinstance(sources, list):
        return None
    charts = [
        {"source": entry, "field": f"spec.sources[{position}]"}
        for position, entry in enumerate(sources)
        if isinstance(entry, dict) and entry.get("chart")
    ]
    return charts[0] if len(charts) == 1 else None


def _argocd_kustomize_source(spec: dict, root: Path) -> dict | None:
    """The one Kustomize source on an Argo CD Application, with its field path.

    Reached only where `_argocd_chart_source` found no chart, and answers the
    case its docstring sets aside. A plain directory of manifests is resolved
    by `workload_declarations`, which finds the object's own YAML -- but an
    overlay over a *remote* base renders objects no file in the repo declares,
    so that lookup finds nothing and the finding falls to `manual`. It is the
    same hole a chart put a workload in, and as common: `resources:` pointing
    at a tagged base in another repository is an ordinary way to run a fleet.

    A `kustomization.yaml` at `spec.source.path` is the discriminator, checked
    against the clone rather than against `spec.source.kustomize`, which Argo
    CD infers from that same file and most Applications therefore omit. Where
    the base *is* local, the object has its own manifest, and the
    `"declaration" not in candidate` guard in `_emit` keeps that direct edit
    ahead of a patch here.

    Multi-source and two-source ambiguity follow `_argocd_chart_source`.
    """

    def rooted(entry: object) -> bool:
        if not isinstance(entry, dict) or entry.get("chart"):
            return False
        path = str(entry.get("path") or "").strip()
        if not path or path.startswith("/") or ".." in Path(path).parts:
            return False
        try:
            directory = root / path
            return any((directory / name).is_file() for name in KUSTOMIZATION_FILE_NAMES)
        except OSError:
            return False

    single = spec.get("source")
    if rooted(single):
        return {"source": single, "field": "spec.source"}
    sources = spec.get("sources")
    if not isinstance(sources, list):
        return None
    overlays = [
        {"source": entry, "field": f"spec.sources[{position}]"}
        for position, entry in enumerate(sources)
        if rooted(entry)
    ]
    return overlays[0] if len(overlays) == 1 else None


def _argocd_values_field(source: dict, field: str) -> str:
    """Where a values override belongs on one Argo CD chart source.

    Names the block already in the file when there is one, so an override joins
    it rather than sitting beside a second block Argo CD would ignore --
    `values` and `valuesObject` are mutually exclusive and Argo rejects an
    Application carrying both.
    """
    helm = source.get("helm")
    if isinstance(helm, dict) and isinstance(helm.get(ARGOCD_VALUES_STRING_FIELD), str):
        return f"{field}.helm.{ARGOCD_VALUES_STRING_FIELD}"
    return f"{field}.helm.{ARGOCD_VALUES_OBJECT_FIELD}"


def release_declarations(root: Path) -> dict[tuple, dict]:
    """Index the renderers a GitOps clone installs, by destination cluster.

    The companion `workload_declarations` above resolves a workload to the file
    declaring *that object*. A workload a chart renders has no such file: the
    repo declares the release, and the object exists only after Helm expands
    the chart. That is the single largest reason a finding cannot open a pull
    request. Of the 53 findings in the 2026-09-07 obtainability run, 48 were
    `manual`, and the reason most of them gave was that the workload "is not
    declared in this repository" -- true of Argo CD's own Deployments, of
    cert-manager, and of the kube-agents chart's `litellm`. It is true of most
    workloads in most real fleets, because most real fleets install charts.
    A Kustomize overlay over a base in another repository leaves the object
    equally undeclared, and is resolved here for the same reason.

    Maps a key to a record naming the declaration and what it renders. Two key
    shapes, because the reconcilers mark their objects differently and
    `release_of` reads both:

    - `(cluster, RELEASE_KEY_APPLICATION, application_name)` -- an Argo CD
      `Application`, sourcing either a chart or a Kustomize overlay, found
      from a tracking id.
    - `(cluster, RELEASE_KEY_RELEASE, release_namespace, release_name)` -- a
      Flux `HelmRelease`, or that same Argo CD Application under the release
      coordinates it installs, found from the `meta.helm.sh` annotation pair.
      Helm only: Kustomize output carries no such annotation.

    Each record carries a `renderer` of `RENDERER_HELM` or `RENDERER_KUSTOMIZE`
    saying how `values_field` is written -- a values mapping the chart reads by
    key, or a list of patches Kustomize applies to a matched object.

    Resolving the cluster is the part that differs from `workload_declarations`,
    which reads it off the path. An Argo CD Application names its own
    destination and may live anywhere in the repo -- `bootstrap/`, `apps/`, a
    flat root -- so the path convention would miss it entirely. Where the
    destination is a `server` URL rather than a `name`, the Argo cluster
    registration Secrets carry the mapping, and a first pass builds it.
    A `HelmRelease` names no cluster at all, Flux being per-cluster, so that
    one does fall back to the `clusters/<name>/` convention.

    `ApplicationSet` is deliberately not indexed. Its generated Applications
    have templated names and destinations this cannot evaluate without
    reimplementing the generators, and guessing which cluster a generated
    Application lands on is exactly the cluster-blind failure mode
    `declaration_for` refuses. A fleet installing charts through an
    ApplicationSet keeps the `manual` verdict it has today.

    Returns `{}` when PyYAML is absent, the clone is unreadable, or a
    content-mode mirror carries MIRROR_RELEASES_WITHHELD_MARKER, which is the
    behaviour that shipped before this existed.
    """
    if (root / MIRROR_RELEASES_WITHHELD_MARKER).exists():
        return {}
    try:
        import yaml  # noqa: PLC0415 -- optional; absence disables the annotation
    except ImportError:
        return {}

    try:
        paths = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    except OSError:
        return {}

    documents: list[tuple[str, tuple[str, ...], dict]] = []
    for path in paths:
        if GIT_DIR_NAME in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            continue
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind"):
                documents.append((str(relative), relative.parts, doc))

    # Pass 1: the two lookups an Application or a HelmRelease resolves through.
    servers: dict[str, str] = {}
    repositories: dict[tuple[str, str], str] = {}
    for _, _, doc in documents:
        kind = str(doc.get("kind") or "")
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        if kind == "Secret":
            labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
            if labels.get(ARGOCD_CLUSTER_SECRET_LABEL) != ARGOCD_CLUSTER_SECRET_VALUE:
                continue
            # `stringData` is what a committed registration uses; `data` is
            # base64 and a committed one would be a leaked credential, so only
            # the plaintext form is read.
            entry = doc.get("stringData")
            if not isinstance(entry, dict):
                continue
            server = str(entry.get("server") or "").strip()
            cluster = str(entry.get("name") or "").strip()
            if server and cluster:
                servers[server] = cluster
        elif kind == FLUX_HELM_REPOSITORY_KIND:
            repo_spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
            url = str(repo_spec.get("url") or "").strip()
            name = str(meta.get("name") or "")
            namespace = str(meta.get("namespace") or "")
            if url and name:
                repositories[(namespace, name)] = url

    index: dict[tuple, dict] = {}
    ambiguous: set[tuple] = set()

    def record(key: tuple, entry: dict) -> None:
        existing = index.get(key)
        if existing is not None and existing != entry:
            # Two declarations for one release. Same reasoning as
            # `declaration_for`: naming one would name the wrong file half the
            # time, so name neither.
            ambiguous.add(key)
            return
        index[key] = entry

    # Pass 2: the declarations themselves.
    for relative, parts, doc in documents:
        kind = str(doc.get("kind") or "")
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
        name = str(meta.get("name") or "")
        if not name:
            continue
        if kind == ARGOCD_APPLICATION_KIND:
            chart = _argocd_chart_source(spec)
            overlay = _argocd_kustomize_source(spec, root) if chart is None else None
            if chart is None and overlay is None:
                continue
            found = chart or overlay
            source, field = found["source"], found["field"]
            destination = spec.get("destination") if isinstance(spec.get("destination"), dict) else {}
            cluster = str(destination.get("name") or "").strip()
            if not cluster:
                server = str(destination.get("server") or "").strip()
                # The in-cluster destination is whichever cluster Argo CD runs
                # on, which this index has no way to name. Skip rather than
                # resolve a finding into the wrong tree.
                if server and server != ARGOCD_IN_CLUSTER_SERVER:
                    cluster = servers.get(server, "")
            if not cluster:
                continue
            release_namespace = str(destination.get("namespace") or "").strip()
            helm = source.get("helm") if isinstance(source.get("helm"), dict) else {}
            entry = {
                "path": relative,
                "kind": ARGOCD_APPLICATION_KIND,
                "renderer": RENDERER_HELM if chart else RENDERER_KUSTOMIZE,
                "chart": str(source.get("chart") or source.get("path") or ""),
                "repo": str(source.get("repoURL") or ""),
                "version": str(source.get("targetRevision") or ""),
                "values_field": (
                    _argocd_values_field(source, field)
                    if chart
                    else f"{field}.{RENDERER_KUSTOMIZE}.{ARGOCD_KUSTOMIZE_PATCHES_FIELD}"
                ),
            }
            record((cluster, RELEASE_KEY_APPLICATION, name), entry)
            release_name = str(helm.get("releaseName") or "").strip() or name
            # Only a chart install leaves the `meta.helm.sh` pair behind, so
            # only a chart is worth the second key. Kustomize output carries
            # the tracking id alone, which the Application key above already
            # answers.
            if chart and release_namespace:
                record((cluster, RELEASE_KEY_RELEASE, release_namespace, release_name), entry)
            # A local Kustomize root is also an answer to "where does a new
            # object for this namespace go", which no other key gives. A chart
            # is not: its directory is in another repository, and the values
            # override that reaches an *existing* object cannot create one.
            if overlay and release_namespace and entry["chart"]:
                record((cluster, RELEASE_KEY_NAMESPACE, release_namespace), entry)
        elif kind == FLUX_HELM_RELEASE_KIND:
            # Flux is installed per-cluster, so the path convention is the only
            # cluster signal a HelmRelease carries.
            if len(parts) <= GITOPS_CLUSTER_TREE_DEPTH or parts[0] != GITOPS_CLUSTER_TREE_ROOT:
                continue
            cluster = parts[1]
            namespace = str(meta.get("namespace") or "")
            # A scalar or a list where the chart template goes is a malformed
            # document, and one malformed file must not crash the whole run
            # before the manifest prints. Skip it; `sourceRef` is guarded alike.
            # An absent `chart` is the `chartRef` form, which still indexes, on
            # an empty chart, for the values field it names.
            chart = spec.get("chart") if spec.get("chart") is not None else {}
            chart_spec = chart.get("spec") if isinstance(chart, dict) and chart.get("spec") is not None else {}
            if not isinstance(chart, dict) or not isinstance(chart_spec, dict):
                continue
            source_ref = chart_spec.get("sourceRef") if isinstance(chart_spec.get("sourceRef"), dict) else {}
            repo_namespace = str(source_ref.get("namespace") or namespace)
            repo_name = str(source_ref.get("name") or "")
            release_namespace = str(spec.get("targetNamespace") or namespace)
            release_name = str(spec.get("releaseName") or "").strip() or name
            if not release_namespace:
                continue
            entry = {
                "path": relative,
                "kind": FLUX_HELM_RELEASE_KIND,
                "renderer": RENDERER_HELM,
                "chart": str(chart_spec.get("chart") or ""),
                "repo": repositories.get((repo_namespace, repo_name), ""),
                "version": str(chart_spec.get("version") or ""),
                "values_field": f"spec.{FLUX_VALUES_FIELD}",
            }
            record((cluster, RELEASE_KEY_RELEASE, release_namespace, release_name), entry)

    for key in ambiguous:
        index.pop(key, None)
    return index


def release_declaration_for(
    index: dict[tuple, dict],
    cluster: str,
    release: dict | None,
) -> dict | None:
    """Where the GitOps repo declares one candidate's chart release, or `None`.

    `None` is no claim either way, exactly as in `declaration_for`: an empty
    index, a workload no chart installs, a release installed by a `helm
    install` nothing in the repo records, or an ApplicationSet this does not
    index all return it, and the SOP's `manual` branch holds.

    The Argo CD Application name is tried first. It is the more specific of the
    two keys -- one Application, named outright by the tracking id the object
    carries -- where the release coordinates could in principle be shared by
    two Applications installing into one namespace.
    """
    if not index or not cluster or not release:
        return None
    application = str(release.get("application") or "")
    if application:
        entry = index.get((cluster, RELEASE_KEY_APPLICATION, application))
        if entry:
            return entry
    name = str(release.get("name") or "")
    namespace = str(release.get("namespace") or "")
    if name and namespace:
        entry = index.get((cluster, RELEASE_KEY_RELEASE, namespace, name))
        if entry:
            return entry
    return None


def _projects_restrict_namespaces(root: Path | None) -> bool:
    """Whether any Argo CD AppProject in the clone whitelists namespaces.

    True withdraws `namespace_directories`' `cluster` arm, whose whole claim is
    that a directory applied to a cluster may carry an object for any namespace
    on it. An AppProject's `destinations[].namespace` is what makes that false,
    and Argo CD refuses the object at sync rather than applying it.

    Deliberately blunt: one restrictive project anywhere withdraws the arm
    everywhere, because this collector parses chart and overlay sources only
    and so cannot say which project owns the plain-directory Application whose
    directory the arm names. Unreadable or unparseable is treated as
    restrictive, which costs findings rather than opening wrong pull requests.
    """
    if root is None:
        return False
    try:
        import yaml  # noqa: PLC0415 -- optional; absence disables the annotation
    except ImportError:
        return True
    try:
        paths = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    except OSError:
        return True
    for path in paths:
        if GIT_DIR_NAME in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        if ARGOCD_APPPROJECT_KIND not in text:
            continue
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            return True
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") != ARGOCD_APPPROJECT_KIND:
                continue
            spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
            destinations = spec.get(ARGOCD_DESTINATIONS_FIELD)
            if not isinstance(destinations, list):
                # A project with no destinations permits nothing at all, which
                # is a restriction rather than the absence of one.
                return True
            for destination in destinations:
                if not isinstance(destination, dict):
                    return True
                if str(destination.get("namespace") or "") != ARGOCD_DESTINATION_WILDCARD:
                    return True
    return False


def _kustomize_roots(releases: dict[tuple, dict]) -> dict[str, set[str]]:
    """Per cluster, the local directories Argo CD renders through Kustomize.

    A directory `release_declarations` recorded as a Kustomize root is not a
    directory objects are applied *from*, even though every manifest in it
    parses and `workload_declarations` indexes each one under its own cluster.
    Kustomize builds what the kustomization lists, so a file dropped in renders
    only once `resources:` names it, which a one-file remediation cannot also
    add -- so the SOPs make a fix landing there `kind: manual`.

    Keyed by cluster, because that is the destination of the Application the
    root belongs to, and every key `release_declarations` writes leads with it.
    """
    roots: dict[str, set[str]] = {}
    for key, entry in (releases or {}).items():
        if not key or entry.get("renderer") != RENDERER_KUSTOMIZE:
            continue
        path = str(entry.get("chart") or "").strip()
        if path:
            roots.setdefault(str(key[0]), set()).add(str(Path(path)))
    return roots


def _plainly_applied(directories: set[str], roots: set[str]) -> set[str]:
    """`directories`, minus each one a Kustomize root at or above it renders."""
    kept: set[str] = set()
    for directory in directories:
        path = Path(directory)
        if any(path == Path(entry) or Path(entry) in path.parents for entry in roots):
            continue
        kept.add(directory)
    return kept


def namespace_directories(
    declarations: dict[tuple[str, str, str, str], set[str]],
    releases: dict[tuple, dict],
    root: Path | None = None,
) -> dict[tuple[str, str], dict]:
    """Where a *new* object for one cluster's namespace belongs in the clone.

    The two indexes above both answer "where is this object declared", and a
    finding whose fix is an edit needs nothing more. A finding whose fix is a
    new object needs the other question answered — `netpol-missing` writes a
    NetworkPolicy that does not exist yet, `default-sa-automount` a
    ServiceAccount — and neither index answers it, because the object they
    would look up is the one that is missing.

    So the model is left to decide, and its reasoning is wrong in a way that
    reads as careful. From the 2026-09-07 obtainability run, on a namespace
    this function resolves: "No file in this repository declares an applied
    object in namespace podinfo-kustomize -- only the ArgoCD Application
    sources that install a chart/overlay into it, which is not a sibling under
    SOP section 3's rule." Every clause of that is true and the conclusion is
    false. `clusters/spot-capacity-test/kustomize/podinfo/` is a Kustomize root
    *in this repository* that the Application renders into that namespace;
    `_argocd_kustomize_source` proved it is one, against the clone, before the
    finding was written. The collector knew and the model did not.

    Two shapes, in precedence order:

    - `NAMESPACE_DIRECTORY_SIBLING` — the one directory holding declarations
      already applied to that cluster and namespace. This is the SOP's own
      sibling rule, computed from the parsed index rather than grepped, and it
      wins where both apply: a directory of plain manifests is applied as it
      stands, so a file added to it needs no wiring at all.
    - `NAMESPACE_DIRECTORY_OVERLAY` — the local Kustomize root an Argo CD
      Application renders into the namespace. A file added here renders only
      once the `resources:` list names it, which a one-file remediation cannot
      also add, so the SOPs make such a fix `kind: manual`.
    - `NAMESPACE_DIRECTORY_CLUSTER` — the one directory in the clone declaring
      objects applied to that *cluster*, whatever their namespace, stored under
      `NAMESPACE_KEY_ANY` for the caller to fall back to. This is the arm with
      the yield, and the reason is that the namespaces a finding lands in are
      mostly not ones the repo declares into: on 2026-09-07 the manual findings
      here sat in `argocd`, `cert-manager` and `kubeagents-system`, none of
      which any file names, while the cluster each of them runs on has a
      directory Argo CD applies wholesale. A NetworkPolicy for `cert-manager`
      goes there — that is where a NetworkPolicy for someone else's chart
      belongs anyway, rather than in a fork of the chart.

      Two things have to hold, and both are checked rather than assumed. The
      directory has to be unambiguous, as in the other arms. And no AppProject
      may whitelist namespaces, since that is what turns "applied to the
      cluster" into "applied to these namespaces on it"; see
      `_projects_restrict_namespaces`, which is deliberately blunt about it. A
      remediation using this arm has to set `metadata.namespace` explicitly:
      the Application's own destination namespace, where it has one, is only
      the default for objects that declare none.

      Unambiguous is counted over the directories objects are applied *from*,
      which is not every directory holding a manifest: a Kustomize root is
      indexed like any other and renders only what its kustomization lists, so
      counting it makes a cluster ambiguous that has exactly one plain-apply
      tree. That was not hypothetical either. On 2026-09-07 the clone held five
      such directories across four clusters and this arm resolved three of
      them; the cluster it skipped was `spot-capacity-test`, whose second
      directory is the `clusters/spot-capacity-test/kustomize/podinfo` overlay
      that the merged `no-pdb` remediation had just added. `_kustomize_roots`
      is the exclusion, and it takes the root's subdirectories with it, since a
      manifest one level down inside an overlay is no more applied as it stands
      than one at the top.

    Two directories declaring into one namespace is the ambiguity
    `declaration_for` refuses, and is refused here for the same reason: naming
    one would name the wrong one about half the time. Absent means unresolved,
    never "nowhere" — the SOP's grep is still the answer then.

    Nothing resolves from a mirror carrying MIRROR_RELEASES_WITHHELD_MARKER.
    Every arm leans on what that marker withholds: `_kustomize_roots` reads the
    release index, and without it a directory inside an overlay reads as a
    plain `sibling`, which is the never-rendering pull request above; and the
    missing file may be the AppProject that withdraws the `cluster` arm.
    Nor does anything for a cluster MIRROR_CLUSTERS_WITHHELD_MARKER names: its
    tree left the mirror, so the sibling arm that would have won there cannot,
    and an overlay elsewhere would answer in its place.
    """
    if root is not None and (root / MIRROR_RELEASES_WITHHELD_MARKER).exists():
        return {}
    withheld = _withheld_clusters(root)
    resolved: dict[tuple[str, str], dict] = {}
    directories: dict[tuple[str, str], set[str]] = {}
    per_cluster: dict[str, set[str]] = {}
    for (cluster, _kind, namespace, _name), paths in (declarations or {}).items():
        for path in paths:
            parent = str(Path(path).parent)
            directories.setdefault((cluster, namespace), set()).add(parent)
            per_cluster.setdefault(cluster, set()).add(parent)
    rendered = _kustomize_roots(releases)
    for key, found in directories.items():
        # A directory inside a Kustomize root is not a sibling: a file added
        # there renders only once `resources:` names it. Left to the overlay
        # arm below, or unresolved, rather than answered as needing no wiring.
        if len(found) == 1 and _plainly_applied(found, rendered.get(key[0]) or set()):
            resolved[key] = {
                "path": next(iter(found)),
                "source": NAMESPACE_DIRECTORY_SIBLING,
            }
    for key, entry in (releases or {}).items():
        if len(key) != NAMESPACE_KEY_WIDTH or key[1] != RELEASE_KEY_NAMESPACE:
            continue
        cluster, namespace = key[0], key[2]
        if (cluster, namespace) in resolved:
            continue
        resolved[(cluster, namespace)] = {
            "path": entry["chart"],
            "source": NAMESPACE_DIRECTORY_OVERLAY,
            "declaration": entry["path"],
        }
    if not _projects_restrict_namespaces(root):
        for cluster, found in per_cluster.items():
            applied = _plainly_applied(found, rendered.get(cluster) or set())
            if len(applied) != 1:
                continue
            resolved[(cluster, NAMESPACE_KEY_ANY)] = {
                "path": next(iter(applied)),
                "source": NAMESPACE_DIRECTORY_CLUSTER,
            }
    return {key: entry for key, entry in resolved.items() if key[0] not in withheld}


def _withheld_clusters(root: Path | None) -> set[str]:
    """The clusters MIRROR_CLUSTERS_WITHHELD_MARKER names under `root`."""
    if root is None:
        return set()
    try:
        # One name per line: a directory name may hold a space.
        return set((root / MIRROR_CLUSTERS_WITHHELD_MARKER).read_text(encoding="utf-8").splitlines())
    except OSError:
        return set()


def collect_cluster(
    cluster: dict,
    audit_id: str = "obtainability-audit",
    checks: tuple[CheckSpec, ...] | None = None,
    *,
    run: RunFn = default_run,
    collected: CollectedContext | None = None,
    declarations: dict[tuple[str, str, str, str], set[str]] | None = None,
    releases: dict[tuple, dict] | None = None,
    namespaces: dict[tuple[str, str], dict] | None = None,
    wi_project_cache: _WiProjectDescribeCache | None = None,
    fleet_node_pools: dict[tuple[str, str, str], tuple[list[dict], str]] | None = None,
    monitoring_session=None,
    boot_disk_cache: _BootDiskMonitoringCache | None = None,
) -> dict:
    """One manifest `clusters[]` entry: every enumerated cluster gets
    one, whatever happened — `outcome` says which of the three shapes it is.
    """
    if checks is None:
        checks = OBTAINABILITY_CHECKS
    name, project, location = cluster["name"], cluster["project"], cluster["location"]
    # `name` is what gcloud and the GitOps tree call the cluster; `target` is
    # what the manifest does, and so every candidate's `cluster`.
    target = cluster.get("target") or target_name(project, location, name)
    autopilot = bool(cluster.get("autopilot"))
    if collected is None:
        kubeconfig, cred_run = fetch_credentials(project, name, location, run=run)
        if cred_run.rc != 0:
            return {
                "name": target, "project": project, "location": location,
                "autopilot": autopilot,
                "outcome": OUTCOME_UNREACHABLE,
                "error": f"get-credentials rc={cred_run.rc}: {cred_run.stderr.strip()[:ERROR_EXCERPT_CHARS]}",
            }

        try:
            collector_kwargs: dict[str, object] = {"run": run}
            if wi_project_cache is not None and audit_id == COMPLIANCE_AUDIT_ID:
                collector_kwargs[WI_CACHE_KWARG] = wi_project_cache
            if fleet_node_pools is not None and audit_id == COMPLIANCE_AUDIT_ID:
                collector_kwargs[FLEET_NODE_POOLS_KWARG] = fleet_node_pools
            if monitoring_session is not None and audit_id == OBTAINABILITY_AUDIT_ID:
                collector_kwargs[MONITORING_SESSION_KWARG] = monitoring_session
            if boot_disk_cache is not None and audit_id == OBTAINABILITY_AUDIT_ID:
                collector_kwargs[BOOT_DISK_CACHE_KWARG] = boot_disk_cache
            collected = _COLLECTORS[audit_id](cluster, kubeconfig, checks, **collector_kwargs)
        except GateFailure as exc:
            return {
                "name": target, "project": project, "location": location,
                "autopilot": autopilot,
                "outcome": OUTCOME_GATE_FAILED,
                "error": str(exc),
            }

    def emit(spec: CheckSpec, hit: dict, default_namespace: str, workload: dict | None = None) -> dict:
        severity = hit.get("severity") or spec.severity
        # Same override `severity` already has, for the same reason: a check
        # whose arms differ in what they prove cannot state one consequence for
        # all of them, and the arm is only known where the hit is built.
        impact = hit.get("impact") or spec.impact
        # Which arm fired is an observation, not prose, and only the hit knows
        # it. Flagged so `adopt_arm_impact` can hold the model to this sentence
        # the way `adopt_collector_evidence` holds it to the excerpt -- and so
        # a later run cannot carry a stale arm sentence forward over a
        # corrected one. The `spec.impact` default is deliberately *not*
        # flagged: there the model's object-specific rewrite is usually the
        # better sentence, naming the quota or the cluster the constant cannot.
        arm_specific = bool(hit.get("impact"))
        if severity == spec.severity and cluster.get("autopilot") and spec.autopilot_severity:
            severity = spec.autopilot_severity
            impact = f"{impact} (Autopilot: severity downgraded — the platform sets requests and limits at admission.)"
        excerpt = hit["excerpt"]
        if workload and workload.get("suspended"):
            excerpt += _SUSPENDED_CRONJOB_NOTE
        if workload and workload.get("scaled_to_zero"):
            excerpt += _scaled_to_zero_note(workload["kind"])
        emitted = {
            "check": spec.slug,
            "cluster": target,
            "namespace": hit.get("namespace", default_namespace),
            "object": hit["object"],
            "severity": severity,
            "excerpt": excerpt,
            "impact": impact,
            "needs_triage": TRIAGE_BY_SLUG.get(spec.slug),
        }
        if arm_specific:
            emitted["impact_authoritative"] = True
        if isinstance(hit.get("command"), str) and hit["command"].strip():
            emitted["command"] = hit["command"].strip()
        if isinstance(hit.get("pod_selector"), dict):
            emitted["pod_selector"] = hit["pod_selector"]
        if isinstance(hit.get("namespace_pdbs"), list):
            emitted["namespace_pdbs"] = hit["namespace_pdbs"]
        if hit.get("pod_selector_withheld"):
            emitted["pod_selector_withheld"] = hit["pod_selector_withheld"]
        if hit.get("single_compute_class"):
            emitted["single_compute_class"] = hit["single_compute_class"]
        # Where the GitOps repo declares this object, when it does. Absent
        # means unannotated, never "no declaration exists": the index is empty
        # without `--workspace` or when content mode could not copy the whole
        # repository, and the SOP's own grep is still the answer then. See
        # `workload_declarations` and `indexed_workspace`.
        if declarations:
            declaration = declaration_for(declarations, name, emitted["namespace"], hit["object"])
            if declaration:
                emitted["declaration"] = declaration
        # Where the repo declares the *release* that renders this object, for
        # the workloads a chart installs and no file declares directly. Only
        # when the object itself is undeclared: a workload with its own
        # manifest is edited there, and a values override for it would be a
        # second, weaker expression of the same fix. See `release_declarations`.
        if releases and "declaration" not in emitted:
            release = (workload or {}).get("release") or hit.get("release")
            resolved = release_declaration_for(releases, name, release)
            if resolved:
                emitted["release_declaration"] = resolved
        # Where a *new* object for this namespace would go, which is a
        # different question from either of the two above and the only one a
        # create-an-object remediation can use. Attached whatever else
        # resolved: an object with its own file still needs somewhere to put a
        # NetworkPolicy that has none. See `namespace_directories`.
        if namespaces:
            directory = namespaces.get((name, emitted["namespace"])) or namespaces.get(
                (name, NAMESPACE_KEY_ANY)
            )
            if directory:
                emitted["namespace_directory"] = directory
        # What reasserts this object's spec, where something does. A workload
        # check gets it off the workload record; a cluster check has to put it
        # on the hit itself, because `workload` is None there and only the
        # check knows which of its inputs `hit["object"]` names.
        #
        # This used to be workload-only, on the premise that "a cluster-scoped
        # hit has no object whose spec a controller could be holding". That is
        # false for most cluster checks -- `inference-endpoint-public`
        # names a Service, `blocking-pdb` a PodDisruptionBudget,
        # `hpa-cannot-scale` an HPA, the RBAC checks a binding or a role,
        # the two admission-webhook checks a webhook configuration,
        # and `default-sa-automount` a workload it reached without iterating
        # `collected.workloads`. Cluster-scoped means the check runs once per
        # cluster, not that its findings name the cluster. The one that cost:
        # `inference-endpoint-public` on `Service/ai-inference-unsafe`, a manual
        # finding telling the owner to choose a fix, on an object the Argo CD
        # Application `workloads-adamparco-gitops` holds. The four checks left
        # out name a GKE cluster, a node pool, or -- `netpol-missing` -- a
        # Namespace whose fix is a NetworkPolicy that does not exist yet, where
        # "a change applied by hand is reverted" would be false.
        reconciler = (workload or {}).get("reconciler") or hit.get("reconciler")
        if reconciler:
            emitted["reconciler"] = reconciler
        return emitted

    candidates = []
    for spec in checks:
        if spec.kind == "workload":
            for workload in collected.workloads:
                hit = spec.run(workload, collected.context)
                if hit is not None:
                    candidates.append(emit(spec, hit, workload["ns"], workload))
        else:
            for hit in spec.run(collected.context):
                candidates.append(emit(spec, hit, hit.get("namespace", "")))

    # A check whose own read failed ran against nothing. Its candidates, if
    # any, rest on the missing input, and a `commands` entry would let
    # `cross_check_manifest` corroborate it as run and clean.
    unevaluated = collected.context.get("unevaluated") or {}
    candidates = [c for c in candidates if c["check"] not in unevaluated]
    not_applicable_slugs: set[str] = set(unevaluated)
    checks_not_applicable: list[dict] = []
    if audit_id == "compliance-audit" and cluster.get("autopilot"):
        applicable = {spec.slug for spec in checks}
        # A check that found something plainly applied. Each reason below
        # asserts admission rejects the shape for in-scope workloads, so a
        # candidate is that premise being wrong on this cluster -- a preview
        # channel, a workload predating the conversion, an exemption Google
        # granted -- and the manifest must not say both. Declaring it
        # inapplicable while carrying its candidate is the incoherence the
        # `commands` filter already avoids, and it resolves the wrong way: the
        # finding is real and the claim about the cluster's shape is not.
        #
        # Every slug in the table is backed by a detection fed the real
        # workload dump, so this guard has something to guard for each of
        # them. It did not always: `legacy-metadata` was in the table while
        # `_collect_compliance` handed `check_legacy_metadata` a hardcoded
        # empty `node_pools`, so it returned no hits by construction and could
        # never falsify its own reason. Keep that property -- a slug added
        # here whose detection cannot see real input silently disarms this.
        found = {c["check"] for c in candidates}
        # The second way each premise fails. Every reason ends by saying this
        # cluster carries no WorkloadAllowlist, and an allowlist is exactly
        # what lifts the admission rule the rest of the sentence rests on --
        # so one existing makes all three declarations false at once, whether
        # or not any check fired. `_collect_compliance` reads for them; the
        # three then report as checks that ran, which they did.
        allowlists = collected.context.get("autopilot_allowlists") or []
        unread = collected.context.get("autopilot_allowlists_unread") or []
        if allowlists:
            print(
                f"[collect] {project}/{name}: {len(allowlists)} Autopilot workload "
                f"allowlist object(s) present ({', '.join(sorted(allowlists)[:3])}); "
                f"admission can be exempted here, so §1's node-facing checks are "
                f"reported as checks that ran rather than declared inapplicable",
                file=sys.stderr,
            )
        elif unread:
            print(
                f"[collect] {project}/{name}: could not read {', '.join(unread)}; "
                f"whether an allowlist exempts admission here is unknown, so §1's "
                f"node-facing checks are reported as checks that ran rather than "
                f"declared inapplicable",
                file=sys.stderr,
            )
        # One candidate falsifies all three: each reason rests on the same
        # admission rule, and a workload that got past it for one shape says
        # the rule is not holding here.
        trio_found = sorted(found & {slug for slug, _ in _COMPLIANCE_AUTOPILOT_NOT_APPLICABLE})
        if trio_found:
            print(
                f"[collect] {project}/{name}: {', '.join(trio_found)} produced candidates "
                f"on Autopilot, so admission is not holding here; §1's node-facing "
                f"checks are reported as checks that ran",
                file=sys.stderr,
            )
        for slug, reason in _COMPLIANCE_AUTOPILOT_NOT_APPLICABLE:
            if slug not in applicable or allowlists or unread or trio_found:
                continue
            not_applicable_slugs.add(slug)
            checks_not_applicable.append({"check": slug, "reason": reason})

    if not collected.workloads and audit_id in _EMPTY_SCOPE_REASON:
        # Nothing survived S1-S5, so every per-workload check on this target
        # examined an empty set. Reporting those as checks that ran is what
        # the 2026-09-05 obtainability run did on 12 of 16 clusters: the
        # document said 11 checks on 16 targets with nothing inapplicable and
        # no limitation, which reads as fourteen healthy clusters when twelve
        # of them were never in scope at all. A check with nothing to examine
        # has not cleared anything, and the manifest is the only place that
        # distinction still exists -- by publish time a clean cluster and an
        # empty one are the same absence of candidates.
        #
        # `outcome` is already "collected", so the dump succeeded; this is the
        # scope being empty, not the read failing. Cluster-scoped checks are
        # untouched, bar the ones `_WORKLOAD_ANCHORED_CLUSTER_CHECKS` names
        # because they walk the workload set: an HPA pointing at a workload
        # that no longer exists, a public control plane, a cluster-admin
        # binding are all still true of a cluster running nothing.
        reason = _EMPTY_SCOPE_REASON[audit_id]
        for spec in checks:
            if spec.slug in not_applicable_slugs:
                continue
            # 3.27 reads `kube-system` past S1 on a Standard cluster. On
            # Autopilot S1 binds it whole, so there it examined this same
            # empty set.
            anchored = spec.slug in _WORKLOAD_ANCHORED_CLUSTER_CHECKS or (
                spec.slug == NETWORK_DAEMONSET_MISSING_TOLERATION_SLUG and bool(cluster.get("autopilot"))
            )
            if spec.kind != "workload" and not anchored:
                continue
            not_applicable_slugs.add(spec.slug)
            checks_not_applicable.append({"check": spec.slug, "reason": reason})

    # A check the collector itself established has nothing to examine here,
    # from a read it made. The two blocks above infer inapplicability from a
    # property of the cluster (Autopilot) or of the scope (no workloads); this
    # one carries a fact only the read knows -- that the CRD is absent, or
    # installed and empty. Same coherence guard as the Autopilot block, and for
    # the same reason: a manifest must never both declare a check inapplicable
    # and carry its candidates.
    found = {c["check"] for c in candidates}
    applicable = {spec.slug for spec in checks}
    for slug, reason in sorted((collected.context.get("not_applicable") or {}).items()):
        if slug not in applicable or slug in not_applicable_slugs:
            continue
        if slug in found:
            print(
                f"[collect] {project}/{name}: {slug} was declared inapplicable by the "
                f"collector but produced candidates here; reporting it as a check that ran",
                file=sys.stderr,
            )
            continue
        not_applicable_slugs.add(slug)
        checks_not_applicable.append({"check": slug, "reason": reason})

    result = {
        "name": target, "project": project, "location": location,
        "autopilot": autopilot,
        "outcome": OUTCOME_COLLECTED,
        "commands": [{"check": spec.slug, **collected.commands[spec.slug]} for spec in checks if spec.slug not in not_applicable_slugs],
        "candidates": candidates,
    }
    if checks_not_applicable:
        result["checks_not_applicable"] = checks_not_applicable
    if collected.context.get("notes"):
        result["notes"] = collected.context["notes"]
    if collected.context.get(_SET_ASIDE_KEY):
        result[_SET_ASIDE_KEY] = collected.context[_SET_ASIDE_KEY]
    # Only the compliance context builder reads `gcp`, so only its entries
    # carry these keys.
    result.update(collected.context.get("kcc_health") or {})
    if unevaluated:
        result["checks_unevaluated"] = [
            {"check": slug, "reason": reason} for slug, reason in sorted(unevaluated.items())
        ]
    return result


def crashed_entry(cluster: dict, exc: BaseException) -> dict:
    """A `clusters[]` entry for a worker that raised something unmodelled.

    `future.result()` re-raises, so one unhandled exception on one cluster
    aborts `collect_fleet` — and every SOP invokes this collector as
    `collect.py … > manifest_<audit>.json`, so by then the shell has already
    truncated the file. The run loses the whole fleet to one bad object
    instead of one cluster, and the operator sees an empty manifest rather
    than a reason. `gate-failed` is the shape the document already carries for
    "enumerated, could not be read": the validator counts it as a scope loss
    and the remaining clusters still publish.
    """
    print(
        f"[collect] {cluster.get('project', '?')}/{cluster.get('name', '?')}: "
        f"collector raised {type(exc).__name__}: {exc}",
        file=sys.stderr,
    )
    return {
        "name": cluster.get("target")
        or target_name(cluster.get("project", ""), cluster.get("location", ""), cluster.get("name", "?")),
        "project": cluster.get("project", "?"),
        "location": cluster.get("location", "?"),
        "autopilot": bool(cluster.get("autopilot")),
        "outcome": OUTCOME_GATE_FAILED,
        "error": f"collector raised {type(exc).__name__}: {exc}"[:ERROR_EXCERPT_CHARS],
    }


def summary_line(manifest: dict) -> str:
    """The one line the shell shows after stdout went to the manifest file.

    The manifest runs to thousands of lines and each cluster's candidates sit
    below its `commands`, so a run that reads the head sees commands only. One
    did exactly that: it copied `commands` into `checks_run`, wrote an empty
    `findings`, and published a clean audit over a fleet the collector had
    flagged. `fleet_drift.candidate_summary` prints the same fact for the same
    reason; unlike drift's, every check here is mechanical, so there is no
    hand exclusion to name.
    """
    clusters = manifest.get("clusters") or []
    collected = [c for c in clusters if c.get("outcome") == OUTCOME_COLLECTED]
    by_check: dict[str, int] = {}
    for cluster in collected:
        for candidate in cluster.get("candidates") or []:
            check = candidate.get("check", "?")
            by_check[check] = by_check.get(check, 0) + 1
    head = (
        f"{len(collected)} cluster(s) collected, {len(clusters) - len(collected)} "
        f"other target(s); {sum(by_check.values())} candidate(s) to report"
    )
    if not by_check:
        return head
    counts = "; ".join(f"{check}: {n}" for check, n in sorted(by_check.items()))
    return (
        f"{head} -- {counts}. Each one under `clusters[].candidates` is a "
        "finding for the document, not only what `commands` shows"
    )


def collect_fleet(
    audit_id: str,
    project: str | None = None,
    *,
    run: RunFn = default_run,
    max_workers: int | None = None,
    workspace: Path | None = None,
    monitoring_session=None,
) -> dict:
    max_workers = max_workers or broker_admission.sweep_width()
    checks = CHECK_TABLES.get(audit_id)
    if not checks:
        raise ValueError(f"no check table for {audit_id!r} yet — see this file's module docstring")

    started_at = time.strftime(TIMESTAMP_FORMAT, time.gmtime())
    discovery = discover_fleet(project, run=run)

    clusters: list[dict] = []
    not_running: list[dict] = []
    failed_projects: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        listings = {pool.submit(enumerate_clusters, p, run=run): p for p in discovery.projects}
        for future in as_completed(listings):
            listed_project = listings[future]
            try:
                running, stopped, error = future.result()
            except Exception as exc:  # noqa: BLE001 — see crashed_entry
                log(f"{listed_project}: enumeration raised {type(exc).__name__}: {exc}")
                running, stopped, error = [], [], f"enumeration raised {type(exc).__name__}: {exc}"
            clusters.extend(running)
            not_running.extend(stopped)
            # Not `elif`: a partial listing returns clusters *and* an error.
            if error:
                failed_projects[listed_project] = error[:ERROR_EXCERPT_CHARS]
    # The pool finishes projects in any order; the manifest should not.
    clusters.sort(key=lambda c: c["target"])
    not_running.sort(key=lambda e: e["name"])

    # Built once for the whole fleet, before the pool: every cluster's
    # candidates resolve against the same clone, and walking it per cluster
    # would read the same tree sixteen times to get the same answer.
    declarations = workload_declarations(workspace) if workspace else {}
    releases = release_declarations(workspace) if workspace else {}
    namespaces = namespace_directories(declarations, releases, workspace)

    # The shared kubeconfig directory, made usable once before the pool
    # opens: the first wave's threads would otherwise race one another's
    # move-aside of a directory another uid left, and the losers would log
    # the race as a refusal. `fetch_credentials` then finds it this run's
    # and clears a stale file alone.
    if clusters:
        shared_note = usable_kubeconfig_dir(KUBECONFIG_DIR)
        if shared_note:
            log(f"{KUBECONFIG_DIR}: {shared_note}")

    wi_project_cache = _WiProjectDescribeCache() if audit_id == COMPLIANCE_AUDIT_ID else None
    fleet_node_pools = _build_fleet_node_pool_index(clusters) if audit_id == COMPLIANCE_AUDIT_ID else None
    boot_disk_cache = (
        _BootDiskMonitoringCache(session=monitoring_session)
        if audit_id == OBTAINABILITY_AUDIT_ID
        else None
    )
    results = [None] * len(clusters)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(
                collect_cluster,
                cluster,
                audit_id,
                checks,
                run=run,
                declarations=declarations,
                releases=releases,
                namespaces=namespaces,
                wi_project_cache=wi_project_cache,
                fleet_node_pools=fleet_node_pools,
                monitoring_session=monitoring_session,
                boot_disk_cache=boot_disk_cache,
            ): index
            for index, cluster in enumerate(clusters)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # noqa: BLE001 — see crashed_entry
                results[index] = crashed_entry(clusters[index], exc)

    # A project whose `clusters list` failed contributed no clusters and, with
    # no entry of its own, no evidence of that either -- the manifest would
    # read exactly like a fleet that never had them. A `gate-failed` target is
    # what makes `cross_check_manifest` require the document to account for it.
    entries = results + not_running
    entries += [
        {
            "name": f"{PROJECT_TARGET_PREFIX}{failed}",
            "project": failed,
            "location": "global",
            "outcome": OUTCOME_GATE_FAILED,
            "error": error,
        }
        for failed, error in sorted(failed_projects.items())
    ]
    # The same one rung up: a `projects list` that failed, or a `--project`
    # that skipped it, took the other projects' names with it.
    if discovery.partial:
        entries.append(
            {
                "name": UNENUMERATED_PROJECTS_TARGET,
                "project": "",
                "location": "global",
                "outcome": OUTCOME_GATE_FAILED,
                "error": discovery.partial[:ERROR_EXCERPT_CHARS],
            }
        )

    manifest = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": audit_id,
        "started_at": started_at,
        "finished_at": time.strftime(TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": entries,
    }
    if discovery.error:
        # The SOP's zero-cluster rule tells the worker what an empty fleet with
        # this key set means: do not publish, report the failure.
        manifest["error"] = discovery.error
    elif failed_projects and not clusters and not not_running:
        # Discovery named projects and the run read no cluster from any of
        # them. The SOP redirects stdout into the manifest without checking
        # the exit status, so this key, not `main`'s return code, is what
        # stops the run.
        first, error = sorted(failed_projects.items())[0]
        manifest["error"] = (
            f"no cluster could be read: {len(failed_projects)} of "
            f"{len(discovery.projects)} project(s) in scope failed `clusters list` "
            f"and the rest held none; {first}: {error}"
        )[:ERROR_EXCERPT_CHARS]
    return manifest


def _import_platform_script(name: str):
    """Import one of the platform scripts the broker path needs, or None.

    Lazy, and only on the content-mode path: a directory-mode run needs
    nothing outside this skill's own scripts beyond `fleet_scope_args`, which
    every mode imports at load because every mode parses the scope flags, and
    must not start depending on the rest being importable.
    """
    import importlib  # noqa: PLC0415 -- lazy with the rest of the broker path

    for directory in _platform_script_dirs():
        if directory not in sys.path:
            sys.path.append(directory)
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def broker_repo(workspace: Path) -> str | None:
    """The repository a content-mode scratch workspace stands in for, or None.

    None for a clone -- it carries `.git` and the indexes walk it directly --
    and for a directory no lease holds, which is walked as it is (a local run,
    an exported tree). `UNRESOLVED_REPO` where it cannot tell which
    repository, or whether a lease holds the directory at all: the content-mode
    case gone wrong, which says so and annotates nothing.
    """
    if (workspace / GIT_DIR_NAME).exists():
        return None
    gitops_workspace = _import_platform_script("gitops_workspace")
    if gitops_workspace is None:
        log(
            f"WARNING: {workspace} is not a clone and the lease helper is not importable, "
            "so it cannot be read through the broker; no candidate will carry a declaration"
        )
        return UNRESOLVED_REPO
    holder = gitops_workspace.lease_holder(workspace)
    if holder is None:
        return None
    # The `owner__name` directory under the holder first, as
    # `gitops_workspace.resolve_repo` reads it: one holder can lease more
    # than one repository, and the marker names whichever was leased last.
    try:
        parts = workspace.resolve().relative_to(holder.resolve()).parts
    except ValueError:
        parts = ()
    owner, _, name = parts[0].partition(REPO_DIR_SEPARATOR) if parts else ("", "", "")
    if owner and name:
        return f"{owner}/{name}"
    record = gitops_workspace.read_lease(holder)
    repo = str((record or {}).get("repo") or "").strip()
    if not repo:
        log(
            f"WARNING: {workspace} is leased but neither its directory nor the lease "
            "marker names a repository; no candidate will carry a declaration"
        )
        return UNRESOLVED_REPO
    return repo


def _mirrored(path: str) -> bool:
    name = Path(path).name
    return name.endswith(MIRROR_SUFFIXES) or name in KUSTOMIZATION_FILE_NAMES


def _cluster_tree(path: str) -> str | None:
    """The cluster whose `clusters/<name>/` tree holds `path`, or None.

    The same convention `workload_declarations` reads a cluster off."""
    parts = PurePosixPath(path).parts
    if len(parts) > GITOPS_CLUSTER_TREE_DEPTH and parts[0] == GITOPS_CLUSTER_TREE_ROOT:
        return parts[1]
    return None


def broker_mirror(repo: str, dest: Path, snapshot: Callable | None = None) -> bool:
    """Copy one revision of `repo` out of the credential broker into `dest`.

    Content mode's counterpart of the clone `workload_declarations`,
    `release_declarations` and `namespace_directories` walk. Without it, a
    content-mode run hands them an empty scratch directory and no candidate
    carries `declaration` or `namespace_directory`, so the model falls back to
    its own search and a fix the collector could have placed becomes
    `kind: manual`.

    `dest` is absent or empty, and is a private temporary directory, never the
    remediation workspace: `finish` publishes every file in that, and a
    mirrored manifest written there would be proposed as a fix.

    The broker's `snapshot` sends every file of the revision, with the links
    that stay inside the tree, so the indexes read the mirror as they read a
    clone. Every region they index is whole. A region missing files would index
    an object declared twice as declared once, and `declaration_for` would then
    name one of the two files instead of refusing -- a wrong path, which is
    worse than the absent one the SOPs already handle. So a refused snapshot (a
    tree over the broker's ceiling, a name it will not write), more YAML than
    MIRROR_MAX_FILES, or a failed write returns False, the caller does not
    index `dest`, and the run proceeds as it did before this existed.

    The snapshot leaves out a link it will not follow (out of the tree,
    through another link, into `.git`) and a directory laid out as a bare
    repository, and names each under `skipped`. A YAML-named link, a bare
    layout, and a YAML-named file link that the drop below leaves with no
    target could each have held a declaration: under `clusters/<c>/` it drops
    that cluster's YAML from the mirror, because `workload_declarations` keys
    by that path. Any entry left out could have held a release, since the
    snapshot does not say whether a link was to a file or to a directory an
    Application names: it leaves MIRROR_RELEASES_WITHHELD_MARKER, because an
    Argo CD Application can live anywhere and target any cluster, and then no
    candidate carries `release_declaration` or `namespace_directory`. A link
    that already had no target in the repository costs nothing: a clone reads
    it the same way. A dropped tree keeps its directory links, which no walk
    enters. The other clusters keep their `declaration`, and each entry is
    logged with what it cost.
    """
    if snapshot is None:
        client = _import_platform_script("vcs_client")
        if client is None:
            log(f"WARNING: no broker client to read {repo} with; no candidate will carry a declaration")
            return False
        snapshot = client.snapshot
    if not os.environ.get(CREDENTIAL_PROXY_URL_ENV, "").strip():
        log(f"WARNING: {CREDENTIAL_PROXY_URL_ENV} is unset, so {repo} cannot be read; no candidate will carry a declaration")
        return False
    try:
        answer = snapshot(repo, into=dest, max_bytes=MIRROR_MAX_BYTES)
    except Exception as exc:  # noqa: BLE001 -- the annotation is optional; the run is not
        code = getattr(exc, "code", None)
        knob = ""
        if code == SNAPSHOT_TOO_LARGE_CODE:
            knob = f"; the size limits are the broker's {BROKER_MAX_SNAPSHOT_BYTES_ENV} and this collector's MIRROR_MAX_BYTES ({MIRROR_MAX_BYTES} bytes)"
        elif code == CLONE_TOO_LARGE_CODE:
            knob = f"; raise {BROKER_MAX_CLONE_BYTES_ENV} on the broker to mirror it"
        log(f"WARNING: could not read {repo} through the broker ({exc}){knob}; no candidate will carry a declaration")
        return False
    left_out = {
        str(entry.get("path") or ""): str(entry.get("reason") or "")
        for entry in answer.get("skipped") or []
        if isinstance(entry, dict)
    }
    withheld = {
        path for path, reason in left_out.items() if _mirrored(path) or reason.startswith(BARE_LAYOUT_SKIPPED_PREFIX)
    }
    releasing = set(left_out)
    # A path one level past the entry, so a skipped directory at
    # `clusters/<name>` names its cluster as a file under it would.
    clusters = {_cluster_tree(f"{path}/-") for path in withheld} - {None}
    mirrored = 0
    try:
        # Links the repository itself leaves with no target, which a clone
        # reads the same way; only the ones the drop below breaks are charged.
        # A link into an entry the snapshot left out has a target in a clone,
        # so it is not one of these, and the loop charges it.
        broken = set()
        root = dest.resolve()
        for directory, _subdirs, names in os.walk(dest):
            for name in names:
                path = Path(directory, name)
                if not (_mirrored(name) and path.is_symlink() and not path.exists()):
                    continue
                try:
                    target = path.resolve().relative_to(root).as_posix()
                except ValueError:
                    target = None
                if target is not None and any(
                    target == entry or target.startswith(entry + "/") for entry in left_out if entry
                ):
                    continue
                broken.add(path.relative_to(dest).as_posix())
        # Repeated, because dropping a tree can leave a file link elsewhere
        # with no target, and that link's own region is then partial too. A
        # directory link is in `subdirs` and is not entered; a file link is in
        # `names` and goes with its tree like any file.
        while True:
            yaml = [
                Path(directory, name)
                for directory, _subdirs, names in os.walk(dest)
                for name in names
                if _mirrored(name)
            ]
            for path in yaml:
                if _cluster_tree(path.relative_to(dest).as_posix()) in clusters:
                    path.unlink()
            dangling = {
                path.relative_to(dest).as_posix()
                for path in yaml
                if path.is_symlink() and not path.exists()
            } - withheld - broken
            left_out.update((path, DANGLING_LINK_REASON) for path in dangling)
            withheld |= dangling
            releasing |= dangling
            added = {_cluster_tree(path) for path in dangling} - {None} - clusters
            if not added:
                break
            clusters |= added
        mirrored = sum(
            1 for directory, _subdirs, names in os.walk(dest) for name in names if _mirrored(name) and Path(directory, name).is_file()
        )
        if releasing:
            (dest / MIRROR_RELEASES_WITHHELD_MARKER).parent.mkdir(parents=True, exist_ok=True)
            (dest / MIRROR_RELEASES_WITHHELD_MARKER).touch()
        if clusters:
            (dest / MIRROR_CLUSTERS_WITHHELD_MARKER).parent.mkdir(parents=True, exist_ok=True)
            (dest / MIRROR_CLUSTERS_WITHHELD_MARKER).write_text(
                "".join(f"{c}\n" for c in sorted(clusters)), encoding="utf-8"
            )
    except OSError as exc:
        # `dest` now holds part of the tree; False tells the caller not to index it.
        log(f"WARNING: could not prepare {repo}'s mirror ({exc}); no candidate will carry a declaration")
        return False
    if mirrored > MIRROR_MAX_FILES:
        log(
            f"WARNING: {repo} holds more YAML than the collector mirrors ({MIRROR_MAX_FILES} files); "
            "no candidate will carry a declaration"
        )
        return False
    for path in sorted(releasing):
        region = _cluster_tree(f"{path}/-") if path in withheld else None
        costs = [f"no candidate on cluster {region} will carry a declaration"] if region else []
        costs.append("no candidate will carry a release_declaration or namespace_directory")
        what = (
            f"{path} in {repo} links to a file the mirror dropped"
            if left_out[path] == DANGLING_LINK_REASON
            else f"the broker left {path} out of {repo}'s snapshot ({left_out[path]})"
        )
        log(f"WARNING: {what}; " + ", and ".join(costs))
    log(f"mirrored {mirrored} YAML file(s) of {repo} at {answer.get('revision')} from the broker")
    return True


@contextlib.contextmanager
def indexed_workspace(workspace: Path | None) -> Iterator[Path | None]:
    """The directory the declaration indexes walk for `--workspace`.

    A clone, or a directory no lease holds, as it is. A content-mode scratch
    workspace stands in for a repository the broker holds, so one revision of
    that repository is mirrored into a private directory for the duration,
    and None -- nothing indexed -- when the mirror fails: the scratch
    workspace itself is never walked, because after an `audit_report.py
    fetch` it holds an arbitrary part of the tree, and `broker_mirror` says
    why a partial region is worse than none. `fleet_waste.py` uses this too, so the two collectors cannot
    disagree about which tree they read.
    """
    repo = broker_repo(workspace) if workspace is not None else None
    if repo is None:
        yield workspace
        return
    if repo == UNRESOLVED_REPO:
        yield None
        return
    import tempfile  # noqa: PLC0415 -- only the content-mode path needs it

    try:
        holder = tempfile.TemporaryDirectory(prefix=MIRROR_DIR_PREFIX)
    except OSError as exc:
        # The annotation is optional; the run is not.
        log(
            f"WARNING: cannot make a directory to mirror {repo} into ({exc}); "
            "no candidate will carry a declaration"
        )
        yield None
        return
    with holder as mirror:
        tree = Path(mirror) / MIRROR_TREE_NAME
        yield tree if broker_mirror(repo, tree) else None


# The suffix of the temporary file `--out` writes beside its target before the
# rename, so a reader of the directory can tell a half-written manifest apart.
MANIFEST_TEMP_SUFFIX = ".partial"
# What `open(..., "w")` would create before the umask.
MANIFEST_FILE_MODE = 0o666


def write_manifest_atomically(path: Path, text: str) -> None:
    """Write `text` to `path` so a reader sees the whole manifest or none of it.

    A temporary file in the same directory, flushed to disk, then renamed over
    `path`: a collector killed part-way -- a terminal timeout, a second run
    started beside the first -- leaves the previous file or no file, never two
    documents spliced into one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=MANIFEST_TEMP_SUFFIX)
    # `mkstemp` makes the file 0600; the manifest is read by whoever runs
    # `finish`, so it gets the mode a plain write would have.
    umask = os.umask(0)
    os.umask(umask)
    os.chmod(temporary, MANIFEST_FILE_MODE & ~umask)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("audit", choices=sorted(CHECK_TABLES))
    parser.add_argument(
        "--project",
        help=(
            "single project to audit (on an install with a declared scope, one the fleet_scope tool lists, passed with "
            "its collector_args); omit to sweep --scope-projects when given, else the active project and every "
            "project `gcloud projects list` returns"
        ),
    )
    fleet_scope_args.add_scope_arguments(parser)
    parser.add_argument(
        "--cluster",
        type=cluster_arg,
        help=(
            "with --project, audit only this cluster, as <location>/<name>; the project's other clusters "
            "are dropped before any is read, and a cluster the project doesn't list is refused"
        ),
    )
    parser.add_argument(
        "--workspace",
        help=(
            "the GitOps workspace `audit_report.py start` made -- a clone, or in "
            "content mode the scratch directory, whose repository is then read "
            "through the broker -- so each candidate carries where the "
            "repository declares its object; omit and no candidate is annotated"
        ),
    )
    parser.add_argument(
        "--out",
        help=(
            "write the manifest to this path, atomically, rather than to stdout; "
            "stdout then carries only the one-line summary"
        ),
    )
    args = parser.parse_args(argv)
    if args.cluster is not None and not args.project:
        parser.error("--cluster needs --project: a cluster is named within one project")
    global only_cluster
    only_cluster = args.cluster
    declared_scope.set(args.scope_projects, args.scope_unread, args.scope_exclude_clusters)
    workspace = Path(args.workspace) if args.workspace else None
    if workspace is not None and not workspace.is_dir():
        # Loud, and not fatal. A typo here would otherwise annotate nothing and
        # read exactly like a repository that declares none of the fleet, which
        # is the answer that sends every finding to `manual`.
        print(
            f"collect.py: --workspace {str(workspace)!r} is not a directory; "
            "no candidate will carry a declaration",
            file=sys.stderr,
        )
        workspace = None
    with indexed_workspace(workspace) as indexed:
        manifest = collect_fleet(args.audit, args.project, workspace=indexed)
    if args.out:
        write_manifest_atomically(Path(args.out), json.dumps(manifest, indent=2) + "\n")
        print(summary_line(manifest))
    else:
        print(json.dumps(manifest, indent=2))
    log(summary_line(manifest))
    if manifest.get("error"):
        # The manifest is still written -- to `--out`, or to a stdout the shell
        # has already redirected -- but a run that found nothing to audit is a
        # failed run.
        log(f"WARNING: {manifest['error']}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
